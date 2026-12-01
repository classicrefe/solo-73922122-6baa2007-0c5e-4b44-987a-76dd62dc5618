"""SQLite access layer.

The service works on a single review batch.  Every endpoint opens a short
lived connection; WAL mode lets the background re-assignment job hold an
immediate (write) transaction while reviewers keep claiming/returning orders.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get("REVIEW_DB_PATH", os.path.join(os.getcwd(), "data", "reviews.db"))

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS batches (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manuscripts (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    reviews_needed INTEGER NOT NULL DEFAULT 2
);

CREATE TABLE IF NOT EXISTS reviewers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    -- maximum number of *active* orders this reviewer may hold in the batch
    quota       INTEGER NOT NULL CHECK (quota >= 0)
);

-- recusal / conflict: (reviewer, manuscript) must never be paired
CREATE TABLE IF NOT EXISTS forbidden_pairs (
    reviewer_id   TEXT NOT NULL REFERENCES reviewers(id),
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    reason        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    PRIMARY KEY (reviewer_id, manuscript_id)
);

CREATE TABLE IF NOT EXISTS order_numbers (
    no           TEXT PRIMARY KEY,
    -- available | in_use | returned
    status       TEXT NOT NULL DEFAULT 'in_use',
    assignment_id INTEGER,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no      TEXT NOT NULL UNIQUE,
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    reviewer_id   TEXT NOT NULL REFERENCES reviewers(id),
    -- pending  = 未领 (original dispatch, not yet picked up)
    -- claimed  = 已领
    -- submitted= 已交回
    -- void     = 作废 (recusal void, or replaced during re-assignment)
    status        TEXT NOT NULL DEFAULT 'pending',
    -- original  = 原派单 | replacement = 补派单
    kind          TEXT NOT NULL DEFAULT 'original',
    -- id of the re-assignment job that created / voided this row
    job_id        INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (manuscript_id, reviewer_id)
);

-- a manuscript must never get two active orders for the same reviewer
CREATE UNIQUE INDEX IF NOT EXISTS idx_assignments_active_pair
    ON assignments(manuscript_id, reviewer_id)
    WHERE status IN ('pending', 'claimed', 'submitted');

CREATE TABLE IF NOT EXISTS recusals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reviewer_id   TEXT NOT NULL,
    manuscript_id TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    voided_order_nos TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reassignment_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    status      TEXT NOT NULL DEFAULT 'running', -- running | done | failed
    delay_ms    INTEGER NOT NULL DEFAULT 0,
    returned_baseline_json TEXT NOT NULL DEFAULT '[]',
    report_json TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);

-- ---------------------------------------------------------------- ballots
-- 终审不记名表决：每稿一场，主持人从本批评阅人中选定投票人并发投票码。

CREATE TABLE IF NOT EXISTS ballots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    manuscript_id TEXT NOT NULL UNIQUE REFERENCES manuscripts(id),
    -- open = 收票中（可投可改） | tallied = 已开票（停收票）
    status        TEXT NOT NULL DEFAULT 'open',
    created_at    TEXT NOT NULL,
    tallied_at    TEXT
);

-- 投票人名单：评阅人 <-> 投票码。只记录"谁领了码"，永不含选项。
CREATE TABLE IF NOT EXISTS ballot_voters (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ballot_id   INTEGER NOT NULL REFERENCES ballots(id),
    reviewer_id TEXT NOT NULL,
    code        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    UNIQUE (ballot_id, reviewer_id)
);

-- 当前有效票（改投即覆盖，每 voter 一行）。开票时整表删除，
-- 因此开票后库中不再存在 投票人/投票码 -> 选项 的任何记录。
CREATE TABLE IF NOT EXISTS votes (
    ballot_id  INTEGER NOT NULL REFERENCES ballots(id),
    voter_id   INTEGER NOT NULL REFERENCES ballot_voters(id),
    choice     TEXT NOT NULL CHECK (choice IN ('agree', 'disagree')),
    receipt    TEXT NOT NULL UNIQUE,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ballot_id, voter_id)
);

-- 回执台账：每次投票（含改投）发一张。开票时统一结算 counted 并
-- 清空 voter_id / choice，之后凭回执只能查"是否计入"。
CREATE TABLE IF NOT EXISTS receipts (
    receipt    TEXT PRIMARY KEY,
    ballot_id  INTEGER NOT NULL REFERENCES ballots(id),
    voter_id   INTEGER,           -- 开票时清空
    choice     TEXT,              -- 开票时清空
    -- NULL = 未开票；1 = 已计入；0 = 未计入（被替换的票、回避者的票）
    counted    INTEGER,
    created_at TEXT NOT NULL
);

-- 开票结果：与"清票"在同一事务内落库，重试开票直接回读此行。
CREATE TABLE IF NOT EXISTS tally_results (
    ballot_id     INTEGER PRIMARY KEY REFERENCES ballots(id),
    manuscript_id TEXT NOT NULL,
    agree         INTEGER NOT NULL,
    disagree      INTEGER NOT NULL,
    eligible      INTEGER NOT NULL,  -- 开票落库时的未回避人数
    counted       INTEGER NOT NULL,  -- 实际计入的票数
    conclusion    TEXT NOT NULL,     -- recommend_accept | recommend_reject
    tallied_at    TEXT NOT NULL
);
"""

# Column added after the first schema cut; applied on startup when missing.
MIGRATIONS = (
    "ALTER TABLE reassignment_jobs ADD COLUMN returned_baseline_json TEXT NOT NULL DEFAULT '[]'",
)


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reassignment_jobs)").fetchall()}
        if "returned_baseline_json" not in cols:
            conn.execute(MIGRATIONS[0])
    finally:
        conn.close()


@contextmanager
def txn() -> Iterator[sqlite3.Connection]:
    """Immediate write transaction (acquires the WAL write lock up front)."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
