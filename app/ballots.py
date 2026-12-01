"""终审不记名表决：发码、投票/改投、进度、开票、回执核对。

设计要点
--------
- 每稿一场表决（ballots），主持人从本批评阅人中选定投票人，每人一个投票码。
- 凭码投同意/反对；开票前可改投，每次投票都发一张**新**回执（旧回执作废待结算）。
- 收票进度只暴露两个数字：有效已投人数、未回避人数（不含任何选项信息）。
- 已登记对该稿回避的人：不能入选投票人，也不能投票；开票时以**落库那一刻**
  的回避名单为准，剔除回避者及其票。
- 开票是**一个事务**：统计 -> 写结果 -> 回执结算（计入/不计入）-> 删除 votes
  与 receipts 中的 投票人/投票码<->选项/回执 关联，要么全部生效要么全部回滚。
  失败时原票原样保留，仍可改投；重试开票直接返回首次落库的结果（幂等）。
- 结果与回执结算都持久化在 SQLite，重启后仍可查结果、核对回执。
"""
from __future__ import annotations

import secrets
from typing import Any, Dict, List

from .db import connect, txn
from .service import now

AGREE = "agree"
DISAGREE = "disagree"
CHOICES = (AGREE, DISAGREE)


def _new_code() -> str:
    return "VC-" + secrets.token_hex(4).upper()


def _new_receipt() -> str:
    return "RCPT-" + secrets.token_hex(8).upper()


def _get_ballot(conn, manuscript_id: str) -> Any:
    row = conn.execute(
        "SELECT id, manuscript_id, status, created_at, tallied_at"
        " FROM ballots WHERE manuscript_id = ?",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"ballot for manuscript {manuscript_id} not found")
    return row


def _recused_reviewer_ids(conn, manuscript_id: str) -> set:
    return {
        r["reviewer_id"]
        for r in conn.execute(
            "SELECT reviewer_id FROM forbidden_pairs WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchall()
    }


def _tally_result_dict(row: Any) -> Dict[str, Any]:
    return {
        "manuscript_id": row["manuscript_id"],
        "status": "tallied",
        "agree": row["agree"],
        "disagree": row["disagree"],
        "eligible": row["eligible"],
        "counted": row["counted"],
        "conclusion": row["conclusion"],
        "conclusion_label": "建议录用" if row["conclusion"] == "recommend_accept" else "不建议录用",
        "tallied_at": row["tallied_at"],
    }


# ------------------------------------------------------------------ create

def create_ballot(manuscript_id: str, reviewer_ids: List[str]) -> Dict[str, Any]:
    """主持人按稿号开立表决，并从本批评阅人中选定投票人、发放投票码。"""
    # 去重并保持顺序（名单语义是集合）
    seen: set = set()
    selected: List[str] = []
    for rid in reviewer_ids:
        if rid not in seen:
            seen.add(rid)
            selected.append(rid)
    if not selected:
        raise ValueError("voter list must not be empty")

    with txn() as conn:
        if conn.execute(
            "SELECT 1 FROM manuscripts WHERE id = ?", (manuscript_id,)
        ).fetchone() is None:
            raise LookupError(f"manuscript {manuscript_id} not found")
        if conn.execute(
            "SELECT 1 FROM ballots WHERE manuscript_id = ?", (manuscript_id,)
        ).fetchone() is not None:
            raise ValueError(f"ballot for manuscript {manuscript_id} already exists")

        known = {
            r["id"] for r in conn.execute("SELECT id FROM reviewers").fetchall()
        }
        unknown = [r for r in selected if r not in known]
        if unknown:
            raise LookupError(f"reviewer(s) not in this batch: {', '.join(unknown)}")

        recused = _recused_reviewer_ids(conn, manuscript_id)
        blocked = [r for r in selected if r in recused]
        if blocked:
            raise ValueError(
                f"reviewer(s) recused for {manuscript_id} cannot be voters: {', '.join(blocked)}"
            )

        ts = now()
        cur = conn.execute(
            "INSERT INTO ballots(manuscript_id, status, created_at) VALUES (?, 'open', ?)",
            (manuscript_id, ts),
        )
        ballot_id = cur.lastrowid
        voters = []
        for rid in selected:
            code = _new_code()
            conn.execute(
                "INSERT INTO ballot_voters(ballot_id, reviewer_id, code, created_at)"
                " VALUES (?, ?, ?, ?)",
                (ballot_id, rid, code, ts),
            )
            voters.append({"reviewer_id": rid, "code": code})
        return {
            "ballot_id": ballot_id,
            "manuscript_id": manuscript_id,
            "status": "open",
            "voters": voters,
            "message": "表决已开立，投票码请私下分发给对应投票人",
        }


# -------------------------------------------------------------------- vote

def cast_vote(manuscript_id: str, code: str, choice: str) -> Dict[str, Any]:
    """凭投票码投票或改投；每次成功投票都签发一张新回执。"""
    if choice not in CHOICES:
        raise ValueError(f"choice must be one of {CHOICES}")
    with txn() as conn:
        ballot = _get_ballot(conn, manuscript_id)
        if ballot["status"] != "open":
            raise ValueError(f"ballot for {manuscript_id} is tallied; voting is closed")
        voter = conn.execute(
            "SELECT id, reviewer_id FROM ballot_voters WHERE ballot_id = ? AND code = ?",
            (ballot["id"], code),
        ).fetchone()
        if voter is None:
            raise LookupError("invalid voting code for this manuscript")
        if voter["reviewer_id"] in _recused_reviewer_ids(conn, manuscript_id):
            raise ValueError(
                f"reviewer is recused for {manuscript_id} and cannot vote"
            )

        ts = now()
        receipt = _new_receipt()
        previous = conn.execute(
            "SELECT receipt FROM votes WHERE ballot_id = ? AND voter_id = ?",
            (ballot["id"], voter["id"]),
        ).fetchone()
        changed = previous is not None
        conn.execute(
            "INSERT INTO votes(ballot_id, voter_id, choice, receipt, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(ballot_id, voter_id)"
            " DO UPDATE SET choice = excluded.choice, receipt = excluded.receipt,"
            "               updated_at = excluded.updated_at",
            (ballot["id"], voter["id"], choice, receipt, ts),
        )
        conn.execute(
            "INSERT INTO receipts(receipt, ballot_id, voter_id, choice, counted, created_at)"
            " VALUES (?, ?, ?, ?, NULL, ?)",
            (receipt, ballot["id"], voter["id"], choice, ts),
        )
        return {
            "manuscript_id": manuscript_id,
            "receipt": receipt,
            "changed": changed,
            "message": "改投成功，旧回执作废" if changed else "投票成功",
        }


# ---------------------------------------------------------------- progress

def progress(manuscript_id: str) -> Dict[str, Any]:
    """收票进度：只报有效已投人数与未回避人数，不含任何选项信息。"""
    conn = connect()
    try:
        ballot = _get_ballot(conn, manuscript_id)
        eligible = conn.execute(
            "SELECT COUNT(*) AS c FROM ballot_voters"
            " WHERE ballot_id = ? AND reviewer_id NOT IN"
            "   (SELECT reviewer_id FROM forbidden_pairs WHERE manuscript_id = ?)",
            (ballot["id"], manuscript_id),
        ).fetchone()["c"]
        # 有效已投：未回避投票人的当前票（回避者的票开票时会被剔除，此处同样不计）
        cast = conn.execute(
            "SELECT COUNT(*) AS c FROM votes v"
            " JOIN ballot_voters bv ON bv.id = v.voter_id"
            " WHERE v.ballot_id = ? AND bv.reviewer_id NOT IN"
            "   (SELECT reviewer_id FROM forbidden_pairs WHERE manuscript_id = ?)",
            (ballot["id"], manuscript_id),
        ).fetchone()["c"]
        return {
            "manuscript_id": manuscript_id,
            "status": ballot["status"],
            "cast": cast,
            "eligible": eligible,
        }
    finally:
        conn.close()


# ------------------------------------------------------------------- tally

def tally(manuscript_id: str) -> Dict[str, Any]:
    """开票：统计 -> 写结果 -> 回执结算 -> 清除关联记录，一个事务生效。

    - 以落库时的回避名单为准，剔除回避者及其票；
    - 同意票严格超过未回避名单半数才建议录用；
    - 已开票则直接返回首次落库的结果（重试幂等）；
    - 事务内任何失败都会整体回滚：原票保留，之后仍可改投、可重试开票。
    """
    with txn() as conn:
        ballot = _get_ballot(conn, manuscript_id)
        if ballot["status"] == "tallied":
            row = conn.execute(
                "SELECT * FROM tally_results WHERE ballot_id = ?", (ballot["id"],)
            ).fetchone()
            return _tally_result_dict(row)

        recused = _recused_reviewer_ids(conn, manuscript_id)  # 落库这一刻的回避
        voters = conn.execute(
            "SELECT id, reviewer_id FROM ballot_voters WHERE ballot_id = ?",
            (ballot["id"],),
        ).fetchall()
        eligible_voter_ids = [v["id"] for v in voters if v["reviewer_id"] not in recused]
        eligible = len(eligible_voter_ids)

        votes = conn.execute(
            "SELECT voter_id, choice, receipt FROM votes WHERE ballot_id = ?",
            (ballot["id"],),
        ).fetchall()
        counted_votes = [v for v in votes if v["voter_id"] in set(eligible_voter_ids)]
        agree = sum(1 for v in counted_votes if v["choice"] == AGREE)
        disagree = sum(1 for v in counted_votes if v["choice"] == DISAGREE)
        conclusion = "recommend_accept" if agree * 2 > eligible else "recommend_reject"
        ts = now()

        # 回执结算：计入的（未回避者的当前票）记 1，其余（被替换的、回避者的）记 0；
        # 同时清空 voter_id / choice —— 库中不再存在 投票人/投票码 -> 选项/回执 的关联。
        counted_receipts = [v["receipt"] for v in counted_votes]
        conn.execute(
            "UPDATE receipts SET counted = 0, voter_id = NULL, choice = NULL"
            " WHERE ballot_id = ?",
            (ballot["id"],),
        )
        for receipt in counted_receipts:
            conn.execute(
                "UPDATE receipts SET counted = 1 WHERE receipt = ?", (receipt,)
            )
        conn.execute("DELETE FROM votes WHERE ballot_id = ?", (ballot["id"],))
        conn.execute(
            "INSERT INTO tally_results(ballot_id, manuscript_id, agree, disagree,"
            " eligible, counted, conclusion, tallied_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ballot["id"], manuscript_id, agree, disagree, eligible,
             len(counted_receipts), conclusion, ts),
        )
        conn.execute(
            "UPDATE ballots SET status = 'tallied', tallied_at = ? WHERE id = ?",
            (ts, ballot["id"]),
        )
        return {
            "manuscript_id": manuscript_id,
            "status": "tallied",
            "agree": agree,
            "disagree": disagree,
            "eligible": eligible,
            "counted": len(counted_receipts),
            "conclusion": conclusion,
            "conclusion_label": "建议录用" if conclusion == "recommend_accept" else "不建议录用",
            "tallied_at": ts,
        }


# ------------------------------------------------------------------ queries

def get_ballot(manuscript_id: str) -> Dict[str, Any]:
    """表决状态；已开票时附结果。永不返回投票码与选项明细。"""
    conn = connect()
    try:
        ballot = _get_ballot(conn, manuscript_id)
        if ballot["status"] == "tallied":
            row = conn.execute(
                "SELECT * FROM tally_results WHERE ballot_id = ?", (ballot["id"],)
            ).fetchone()
            return _tally_result_dict(row)
        return {
            "manuscript_id": manuscript_id,
            "status": "open",
            "created_at": ballot["created_at"],
        }
    finally:
        conn.close()


def verify_receipt(manuscript_id: str, receipt: str) -> Dict[str, Any]:
    """凭回执核对：只回答"是否计入"，不泄露选项与投票人。"""
    conn = connect()
    try:
        ballot = _get_ballot(conn, manuscript_id)
        row = conn.execute(
            "SELECT counted FROM receipts WHERE receipt = ? AND ballot_id = ?",
            (receipt, ballot["id"]),
        ).fetchone()
        if row is None:
            raise LookupError("receipt not found for this manuscript")
        if row["counted"] is None:
            return {"receipt": receipt, "counted": None, "message": "尚未开票，开票后可核对"}
        return {
            "receipt": receipt,
            "counted": bool(row["counted"]),
            "message": "该回执的票已计入" if row["counted"] else "该回执的票未计入（已被替换或投票人回避）",
        }
    finally:
        conn.close()
