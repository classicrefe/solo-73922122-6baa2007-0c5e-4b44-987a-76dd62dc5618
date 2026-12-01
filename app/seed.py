"""Sample batch seed data (idempotent)."""
from __future__ import annotations

from datetime import datetime, timezone

from .db import connect


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SEED = {
    "batch": ("B1", "2026 秋季匿名审稿批次"),
    "manuscripts": [
        ("M1", "基于流网络的评审分配算法"),
        ("M2", "开放获取出版的成本结构"),
        ("M3", "双盲评审中的身份泄露渠道"),
        ("M4", "大模型辅助审稿的偏差研究"),
        ("M5", "审稿人推荐系统综述"),
    ],
    # reviewer id, name, per-batch active-order quota
    "reviewers": [
        ("R1", "张教授", 3),
        ("R2", "李教授", 2),
        ("R3", "王教授", 3),
        ("R4", "赵教授", 3),
    ],
    # order_no, manuscript, reviewer, initial status, kind
    "assignments": [
        ("ORD-001", "M1", "R1", "submitted", "original"),
        ("ORD-002", "M1", "R2", "claimed", "original"),
        ("ORD-003", "M2", "R1", "claimed", "original"),
        ("ORD-004", "M2", "R3", "pending", "original"),
        ("ORD-005", "M3", "R2", "pending", "original"),
        ("ORD-006", "M3", "R4", "pending", "original"),
        ("ORD-007", "M4", "R3", "pending", "original"),
        ("ORD-008", "M4", "R4", "pending", "original"),
        ("ORD-009", "M5", "R1", "pending", "original"),
        ("ORD-010", "M5", "R3", "pending", "original"),
    ],
    "forbidden": [
        # R1 reviewed M2 for a related venue: already conflicted
        ("R1", "M2", "历史合作"),
    ],
}


def seed() -> None:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT 1 FROM batches WHERE id = ?", (SEED["batch"][0],)).fetchone()
        if existing:
            conn.execute("ROLLBACK")
            return
        now = _now()
        conn.execute("INSERT INTO batches(id, title, created_at) VALUES (?, ?, ?)",
                     (SEED["batch"][0], SEED["batch"][1], now))
        conn.executemany(
            "INSERT INTO manuscripts(id, title, reviews_needed) VALUES (?, ?, 2)",
            SEED["manuscripts"],
        )
        conn.executemany(
            "INSERT INTO reviewers(id, name, quota) VALUES (?, ?, ?)",
            SEED["reviewers"],
        )
        conn.executemany(
            "INSERT INTO forbidden_pairs(reviewer_id, manuscript_id, reason, created_at)"
            " VALUES (?, ?, ?, ?)",
            [(r, m, reason, now) for r, m, reason in SEED["forbidden"]],
        )
        for no, m, r, status, kind in SEED["assignments"]:
            conn.execute(
                "INSERT INTO assignments(order_no, manuscript_id, reviewer_id, status, kind, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (no, m, r, status, kind, now, now),
            )
            conn.execute(
                "INSERT INTO order_numbers(no, status, assignment_id, created_at) VALUES (?, 'in_use', NULL, ?)",
                (no, now),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
