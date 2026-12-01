"""Business logic: recusal, re-assignment jobs, claim / submit / dispatch."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .db import connect, txn
from .solver import Assignment, Reviewer, SolverInput, solve


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- helpers

def _next_order_no(conn) -> str:
    """New numbers come from a monotonic high-water mark; returned old numbers
    stay in the pool and are never reissued (换人发新号，旧号退回)."""
    row = conn.execute(
        "SELECT MAX(CAST(SUBSTR(no, 5) AS INTEGER)) AS hi"
        " FROM order_numbers WHERE no LIKE 'ORD-%'"
    ).fetchone()
    high = row["hi"] or 0
    return f"ORD-{high + 1:03d}"


def _load_solver_input(conn) -> SolverInput:
    needed = {
        r["id"]: r["reviews_needed"]
        for r in conn.execute("SELECT id, reviews_needed FROM manuscripts").fetchall()
    }
    reviewers = [
        Reviewer(id=r["id"], quota=r["quota"])
        for r in conn.execute("SELECT id, quota FROM reviewers ORDER BY id").fetchall()
    ]
    forbidden = {
        (r["reviewer_id"], r["manuscript_id"])
        for r in conn.execute("SELECT reviewer_id, manuscript_id FROM forbidden_pairs").fetchall()
    }
    assignments = [
        Assignment(
            order_no=r["order_no"],
            manuscript_id=r["manuscript_id"],
            reviewer_id=r["reviewer_id"],
            status=r["status"],
        )
        for r in conn.execute(
            "SELECT order_no, manuscript_id, reviewer_id, status FROM assignments"
        ).fetchall()
    ]
    return SolverInput(
        reviews_needed=needed,
        reviewers=reviewers,
        forbidden=forbidden,
        assignments=assignments,
    )


# ------------------------------------------------------------- recusal

def register_recusal(reviewer_id: str, manuscript_id: str, reason: str = "") -> Dict[str, Any]:
    """Register a conflict and immediately void every active order of that pair.

    Already-submitted reviews are voided as well and no longer count toward the
    manuscript.  Every other order (claimed / submitted / pending) is kept.
    """
    with txn() as conn:
        if conn.execute("SELECT 1 FROM reviewers WHERE id = ?", (reviewer_id,)).fetchone() is None:
            raise LookupError(f"reviewer {reviewer_id} not found")
        if conn.execute("SELECT 1 FROM manuscripts WHERE id = ?", (manuscript_id,)).fetchone() is None:
            raise LookupError(f"manuscript {manuscript_id} not found")

        ts = now()
        conn.execute(
            "INSERT OR IGNORE INTO forbidden_pairs(reviewer_id, manuscript_id, reason, created_at)"
            " VALUES (?, ?, ?, ?)",
            (reviewer_id, manuscript_id, reason, ts),
        )
        rows = conn.execute(
            "SELECT order_no FROM assignments"
            " WHERE reviewer_id = ? AND manuscript_id = ?"
            " AND status IN ('pending', 'claimed', 'submitted')",
            (reviewer_id, manuscript_id),
        ).fetchall()
        voided = [r["order_no"] for r in rows]
        for no in voided:
            conn.execute(
                "UPDATE assignments SET status = 'void', updated_at = ? WHERE order_no = ?",
                (ts, no),
            )
            conn.execute(
                "UPDATE order_numbers SET status = 'returned' WHERE no = ?", (no,)
            )
        cur = conn.execute(
            "INSERT INTO recusals(reviewer_id, manuscript_id, reason, voided_order_nos, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (reviewer_id, manuscript_id, reason, ",".join(voided), ts),
        )
        recusal_id = cur.lastrowid
        return {
            "recusal_id": recusal_id,
            "reviewer_id": reviewer_id,
            "manuscript_id": manuscript_id,
            "voided_order_nos": voided,
            "message": "回避已登记，相关派单立即作废；其余派单保留",
        }


# ------------------------------------------------------- re-assignment job

def create_job(delay_ms: int = 0) -> int:
    with txn() as conn:
        running = conn.execute(
            "SELECT 1 FROM reassignment_jobs WHERE status = 'running'"
        ).fetchone()
        if running is not None:
            raise RuntimeError("another re-assignment job is already running")
        baseline = [
            r["no"] for r in conn.execute(
                "SELECT no FROM order_numbers WHERE status = 'returned'"
            ).fetchall()
        ]
        cur = conn.execute(
            "INSERT INTO reassignment_jobs(status, delay_ms, returned_baseline_json, created_at)"
            " VALUES ('running', ?, ?, ?)",
            (max(0, int(delay_ms)), json.dumps(baseline), now()),
        )
        return cur.lastrowid


def run_job(job_id: int) -> None:
    """Background execution.

    The snapshot is taken *before* the (simulated) solving time, but the plan
    is computed again inside the apply transaction from the current state, so
    orders claimed while solving are preserved exactly as required.
    """
    conn = connect()
    try:
        row = conn.execute(
            "SELECT delay_ms FROM reassignment_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        delay_ms = row["delay_ms"] if row else 0
        # snapshot for the report; not used for the final plan
        snapshot = _load_solver_input(conn)
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
    finally:
        conn.close()

    try:
        with txn() as conn:
            data = _load_solver_input(conn)  # current state, post-delay
            result = solve(data)
            ts = now()
            new_orders: List[Dict[str, str]] = []
            for rep in result.replacements:
                no = _next_order_no(conn)
                conn.execute(
                    "INSERT INTO assignments(order_no, manuscript_id, reviewer_id, status, kind, job_id, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'pending', 'replacement', ?, ?, ?)",
                    (no, rep.manuscript_id, rep.reviewer_id, job_id, ts, ts),
                )
                conn.execute(
                    "INSERT INTO order_numbers(no, status, assignment_id, created_at)"
                    " VALUES (?, 'in_use', NULL, ?)",
                    (no, ts),
                )
                new_orders.append(
                    {"order_no": no, "manuscript_id": rep.manuscript_id, "reviewer_id": rep.reviewer_id}
                )
            # orders whose numbers returned *during this job* (e.g. a recusal
            # registered while solving): baseline numbers are excluded
            job_row = conn.execute(
                "SELECT returned_baseline_json FROM reassignment_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            baseline = set(json.loads(job_row["returned_baseline_json"] or "[]"))
            returned = [
                r["no"]
                for r in conn.execute(
                    "SELECT no FROM order_numbers WHERE status = 'returned' ORDER BY no"
                ).fetchall()
                if r["no"] not in baseline
            ]
            report = {
                "job_id": job_id,
                "snapshot_active_orders": len(
                    [a for a in snapshot.assignments if a.status in ("pending", "claimed", "submitted")]
                ),
                "active_before": result.active_before,
                "active_after": result.active_after,
                "kept_order_nos": result.kept_order_nos,
                "new_orders": new_orders,
                "returned_order_nos": returned,
                "shortages": result.shortages,
                "shortage_total": sum(result.shortages.values()),
            }
            conn.execute(
                "UPDATE reassignment_jobs SET status = 'done', report_json = ?, finished_at = ? WHERE id = ?",
                (json.dumps(report, ensure_ascii=False), ts, job_id),
            )
    except Exception as exc:  # pragma: no cover - defensive
        with txn() as conn:
            conn.execute(
                "UPDATE reassignment_jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                (repr(exc), now(), job_id),
            )


def get_job(job_id: int) -> Optional[Dict[str, Any]]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id, status, delay_ms, report_json, error, created_at, finished_at"
            " FROM reassignment_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["report"] = json.loads(out.pop("report_json")) if out["report_json"] else None
        return out
    finally:
        conn.close()


# ----------------------------------------------------- claim / submit / add

def claim_order(order_no: str) -> Dict[str, Any]:
    with txn() as conn:
        row = conn.execute(
            "SELECT id, status, reviewer_id FROM assignments WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            raise LookupError(f"order {order_no} not found")
        if row["status"] != "pending":
            raise ValueError(f"order {order_no} is {row['status']}, only pending orders can be claimed")
        used = conn.execute(
            "SELECT COUNT(*) AS c FROM assignments"
            " WHERE reviewer_id = ? AND status IN ('pending', 'claimed', 'submitted')",
            (row["reviewer_id"],),
        ).fetchone()["c"]
        quota = conn.execute("SELECT quota FROM reviewers WHERE id = ?", (row["reviewer_id"],)).fetchone()["quota"]
        if used >= quota:
            raise ValueError(f"reviewer {row['reviewer_id']} reached the batch quota ({quota})")
        conn.execute(
            "UPDATE assignments SET status = 'claimed', updated_at = ? WHERE id = ?",
            (now(), row["id"]),
        )
        return {"order_no": order_no, "status": "claimed", "reviewer_id": row["reviewer_id"]}


def submit_order(order_no: str) -> Dict[str, Any]:
    with txn() as conn:
        row = conn.execute("SELECT id, status FROM assignments WHERE order_no = ?", (order_no,)).fetchone()
        if row is None:
            raise LookupError(f"order {order_no} not found")
        if row["status"] != "claimed":
            raise ValueError(f"order {order_no} is {row['status']}, only claimed orders can be submitted")
        conn.execute(
            "UPDATE assignments SET status = 'submitted', updated_at = ? WHERE id = ?",
            (now(), row["id"]),
        )
        return {"order_no": order_no, "status": "submitted"}


def dispatch_order(manuscript_id: str, reviewer_id: str) -> Dict[str, Any]:
    """Admin helper: add an original pending dispatch (also used by tests)."""
    with txn() as conn:
        if conn.execute("SELECT 1 FROM manuscripts WHERE id = ?", (manuscript_id,)).fetchone() is None:
            raise LookupError(f"manuscript {manuscript_id} not found")
        if conn.execute("SELECT 1 FROM reviewers WHERE id = ?", (reviewer_id,)).fetchone() is None:
            raise LookupError(f"reviewer {reviewer_id} not found")
        if conn.execute(
            "SELECT 1 FROM forbidden_pairs WHERE reviewer_id = ? AND manuscript_id = ?",
            (reviewer_id, manuscript_id),
        ).fetchone():
            raise ValueError(f"({reviewer_id}, {manuscript_id}) is a forbidden pair")
        dup = conn.execute(
            "SELECT 1 FROM assignments WHERE manuscript_id = ? AND reviewer_id = ?"
            " AND status IN ('pending', 'claimed', 'submitted')",
            (manuscript_id, reviewer_id),
        ).fetchone()
        if dup:
            raise ValueError(f"{reviewer_id} already has an active order for {manuscript_id}")
        used = conn.execute(
            "SELECT COUNT(*) AS c FROM assignments"
            " WHERE reviewer_id = ? AND status IN ('pending', 'claimed', 'submitted')",
            (reviewer_id,),
        ).fetchone()["c"]
        quota = conn.execute("SELECT quota FROM reviewers WHERE id = ?", (reviewer_id,)).fetchone()["quota"]
        if used >= quota:
            raise ValueError(f"reviewer {reviewer_id} reached the batch quota ({quota})")
        no = _next_order_no(conn)
        ts = now()
        conn.execute(
            "INSERT INTO assignments(order_no, manuscript_id, reviewer_id, status, kind, created_at, updated_at)"
            " VALUES (?, ?, ?, 'pending', 'original', ?, ?)",
            (no, manuscript_id, reviewer_id, ts, ts),
        )
        conn.execute(
            "INSERT INTO order_numbers(no, status, assignment_id, created_at) VALUES (?, 'in_use', NULL, ?)",
            (no, ts),
        )
        return {"order_no": no, "manuscript_id": manuscript_id, "reviewer_id": reviewer_id, "status": "pending"}


def update_reviewer_quota(reviewer_id: str, quota: int) -> Dict[str, Any]:
    if quota < 0:
        raise ValueError("quota must be >= 0")
    with txn() as conn:
        row = conn.execute("SELECT id FROM reviewers WHERE id = ?", (reviewer_id,)).fetchone()
        if row is None:
            raise LookupError(f"reviewer {reviewer_id} not found")
        conn.execute("UPDATE reviewers SET quota = ? WHERE id = ?", (quota, reviewer_id))
        return {"reviewer_id": reviewer_id, "quota": quota}


def reset_database() -> Dict[str, Any]:
    """Wipe and re-seed the single batch (admin helper for demos/tests)."""
    from .seed import seed as run_seed

    with txn() as conn:
        for table in (
            "receipts", "votes", "tally_results", "ballot_voters", "ballots",
            "recusals", "reassignment_jobs", "assignments", "order_numbers",
            "forbidden_pairs", "reviewers", "manuscripts", "batches",
        ):
            conn.execute(f"DELETE FROM {table}")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            conn.execute("DELETE FROM sqlite_sequence")
    run_seed()
    return {"status": "reseeded"}


# ----------------------------------------------------------------- views

def batch_status() -> Dict[str, Any]:
    conn = connect()
    try:
        manuscripts = [dict(r) for r in conn.execute(
            "SELECT id, title, reviews_needed FROM manuscripts ORDER BY id"
        ).fetchall()]
        reviewers = [dict(r) for r in conn.execute(
            "SELECT id, name, quota FROM reviewers ORDER BY id"
        ).fetchall()]
        assignments = [dict(r) for r in conn.execute(
            "SELECT order_no, manuscript_id, reviewer_id, status, kind, job_id, updated_at"
            " FROM assignments ORDER BY order_no"
        ).fetchall()]
        forbidden = [dict(r) for r in conn.execute(
            "SELECT reviewer_id, manuscript_id, reason, created_at FROM forbidden_pairs ORDER BY manuscript_id, reviewer_id"
        ).fetchall()]
        numbers = [dict(r) for r in conn.execute(
            "SELECT no, status FROM order_numbers ORDER BY no"
        ).fetchall()]
    finally:
        conn.close()

    active_by_ms: Dict[str, List[Dict[str, str]]] = {m["id"]: [] for m in manuscripts}
    for a in assignments:
        if a["status"] in ("pending", "claimed", "submitted"):
            active_by_ms[a["manuscript_id"]].append(
                {"order_no": a["order_no"], "reviewer_id": a["reviewer_id"], "status": a["status"]}
            )
    for m in manuscripts:
        m["active_orders"] = sorted(active_by_ms[m["id"]], key=lambda x: x["order_no"])
        m["missing"] = max(0, m["reviews_needed"] - len(m["active_orders"]))

    for r in reviewers:
        r["active_orders"] = sum(
            1 for a in assignments
            if a["reviewer_id"] == r["id"] and a["status"] in ("pending", "claimed", "submitted")
        )

    return {
        "manuscripts": manuscripts,
        "reviewers": reviewers,
        "assignments": assignments,
        "forbidden_pairs": forbidden,
        "order_numbers": numbers,
        "total_missing": sum(m["missing"] for m in manuscripts),
    }
