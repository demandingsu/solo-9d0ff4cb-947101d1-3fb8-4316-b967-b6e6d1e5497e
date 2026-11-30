"""SQLite 连接管理与建表脚本。"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS batches (
        id            INTEGER PRIMARY KEY,
        batch_no      TEXT NOT NULL UNIQUE,
        note          TEXT,
        state_version INTEGER NOT NULL DEFAULT 1,
        created_at    TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bodies (
        id          INTEGER PRIMARY KEY,
        batch_id    INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
        piece_no    TEXT NOT NULL,
        min_caliber REAL NOT NULL,
        max_caliber REAL NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(batch_id, piece_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lids (
        id        INTEGER PRIMARY KEY,
        batch_id  INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
        piece_no  TEXT NOT NULL,
        caliber   REAL NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(batch_id, piece_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS exclusions (
        id         INTEGER PRIMARY KEY,
        batch_id   INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
        body_id    INTEGER NOT NULL REFERENCES bodies(id) ON DELETE CASCADE,
        lid_id     INTEGER NOT NULL REFERENCES lids(id) ON DELETE CASCADE,
        attempt_id INTEGER,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(batch_id, body_id, lid_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS matched_sets (
        id         INTEGER PRIMARY KEY,
        batch_id   INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
        body_id    INTEGER NOT NULL UNIQUE REFERENCES bodies(id) ON DELETE CASCADE,
        lid_id     INTEGER NOT NULL UNIQUE REFERENCES lids(id) ON DELETE CASCADE,
        attempt_id INTEGER,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attempts (
        id               INTEGER PRIMARY KEY,
        batch_id         INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
        body_piece_no    TEXT NOT NULL,
        lid_piece_no     TEXT NOT NULL,
        fit_ok           INTEGER NOT NULL,
        outcome          TEXT NOT NULL,
        reason_code      TEXT,
        reason           TEXT,
        expected_version INTEGER,
        observed_version INTEGER NOT NULL,
        max_sets_before  INTEGER,
        max_sets_if_done INTEGER,
        receipt_version  INTEGER,
        created_at       TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
]

# 回执格式版本：旧版流水没有该列（读出为 NULL），新版成功排除会写入 2。
# 新增列而不是改写旧行，既能保留旧流水原样，又能在任意一次重启后区分新旧回执。
RECEIPT_VERSION = 2


def get_db_path() -> str:
    return os.environ.get("TEAPOT_DB", "data/teapot.db")


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（每次请求一个），并打开 WAL 与外键。"""
    path = db_path or get_db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    # isolation_level=None：关闭隐式事务，由写操作显式 BEGIN IMMEDIATE 控制
    conn = sqlite3.connect(
        path, timeout=30, check_same_thread=False, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    # autocommit 模式下 DDL 直接生效，无需显式事务
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)
    _migrate_attempts_receipt_version(conn)


def _migrate_attempts_receipt_version(conn: sqlite3.Connection) -> None:
    """给旧库补上 receipt_version 列；旧行保持 NULL，不做任何回填。

    这样旧版写入的成功排除流水原样留在库里，查询时据 NULL 标记
    “排除后套数未知”，重启后依然可区分。
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
    if "receipt_version" not in columns:
        try:
            conn.execute("ALTER TABLE attempts ADD COLUMN receipt_version INTEGER")
        except sqlite3.OperationalError as exc:
            # 多进程同时首次升级时可能已被另一进程加上
            if "duplicate column" not in str(exc).lower():
                raise


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：请求级连接。

    autocommit 模式下普通 SELECT 不会持有长事务快照，每次读都能看到
    其他连接已提交的最新已入账状态；写操作则显式 BEGIN IMMEDIATE。
    """
    conn = connect()
    try:
        init_db(conn)
        yield conn
    finally:
        conn.close()
