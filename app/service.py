"""业务服务层：库存录入、配盖查询、试配登记与并发控制。

并发模型
--------
所有写操作先取进程级可重入锁（FastAPI 同步端点在线程池中执行），
再用 ``BEGIN IMMEDIATE`` 开启事务并立即取得 SQLite 写锁，保证同一时刻
只有一个回报在判定与入账。旧单/并发回报一律以事务内读到的
**最新已入账状态** 重新判定，拒绝时只写审计记录、不改任何壶身/盖状态。
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any

from . import matching
from .database import RECEIPT_VERSION, init_db

# 进程内串行化所有写操作；多 worker 部署时再由 SQLite 写锁兜底
_write_lock = threading.RLock()


class ConflictError(Exception):
    """业务规则拒绝（HTTP 409）。状态本身保持不变。"""

    def __init__(
        self,
        reason_code: str,
        detail: str,
        state_version: int | None = None,
        receipt: dict[str, Any] | None = None,
    ):
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail
        self.state_version = state_version
        # 试配被拒绝时附带完整回报回执（含审计记录 id、版本等）
        self.receipt = receipt


class NotFoundError(Exception):
    """资源不存在（HTTP 404）。"""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


# ---------- 批次 ----------
def create_batch(conn: sqlite3.Connection, batch_no: str, note: str | None) -> sqlite3.Row:
    with _write_lock:
        init_db(conn)
        try:
            cur = conn.execute(
                "INSERT INTO batches (batch_no, note) VALUES (?, ?)",
                (batch_no, note),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ConflictError("BATCH_EXISTS", f"批次号 {batch_no!r} 已存在") from exc
        row = conn.execute("SELECT * FROM batches WHERE id = ?", (cur.lastrowid,)).fetchone()
        return row


def get_batch(conn: sqlite3.Connection, batch_no: str) -> sqlite3.Row:
    init_db(conn)
    row = conn.execute("SELECT * FROM batches WHERE batch_no = ?", (batch_no,)).fetchone()
    if row is None:
        raise NotFoundError(f"批次 {batch_no!r} 不存在")
    return row


def list_batches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    init_db(conn)
    return list(conn.execute("SELECT * FROM batches ORDER BY id"))


# ---------- 壶身 / 盖 录入 ----------
def add_body(
    conn: sqlite3.Connection,
    batch_id: int,
    piece_no: str,
    min_caliber: float,
    max_caliber: float,
) -> sqlite3.Row:
    if min_caliber > max_caliber + matching.EPS:
        raise ConflictError(
            "INVALID_CALIBER_RANGE",
            f"壶身 {piece_no!r} 的最小口径 {min_caliber} 不能大于最大口径 {max_caliber}",
        )
    with _write_lock:
        try:
            cur = conn.execute(
                "INSERT INTO bodies (batch_id, piece_no, min_caliber, max_caliber) "
                "VALUES (?, ?, ?, ?)",
                (batch_id, piece_no, min_caliber, max_caliber),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ConflictError(
                "PIECE_EXISTS", f"批次内壶身件号 {piece_no!r} 已存在"
            ) from exc
        return conn.execute("SELECT * FROM bodies WHERE id = ?", (cur.lastrowid,)).fetchone()


def add_lid(
    conn: sqlite3.Connection, batch_id: int, piece_no: str, caliber: float
) -> sqlite3.Row:
    with _write_lock:
        try:
            cur = conn.execute(
                "INSERT INTO lids (batch_id, piece_no, caliber) VALUES (?, ?, ?)",
                (batch_id, piece_no, caliber),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ConflictError(
                "PIECE_EXISTS", f"批次内盖件号 {piece_no!r} 已存在"
            ) from exc
        return conn.execute("SELECT * FROM lids WHERE id = ?", (cur.lastrowid,)).fetchone()


def list_bodies(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM bodies WHERE batch_id = ? ORDER BY piece_no", (batch_id,)
        )
    )


def list_lids(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM lids WHERE batch_id = ? ORDER BY piece_no", (batch_id,)
        )
    )


# ---------- 状态快照 ----------
def _load_snapshot(
    conn: sqlite3.Connection, batch_id: int
) -> dict[str, Any]:
    bodies = [
        matching.Body(r["id"], r["piece_no"], r["min_caliber"], r["max_caliber"])
        for r in list_bodies(conn, batch_id)
    ]
    lids = [
        matching.Lid(r["id"], r["piece_no"], r["caliber"])
        for r in list_lids(conn, batch_id)
    ]
    body_by_id = {b.id: b for b in bodies}
    lid_by_id = {l.id: l for l in lids}

    exclusion_rows = conn.execute(
        "SELECT body_id, lid_id FROM exclusions WHERE batch_id = ?", (batch_id,)
    ).fetchall()
    excluded_pairs = {(r["body_id"], r["lid_id"]) for r in exclusion_rows}

    set_rows = conn.execute(
        "SELECT body_id, lid_id FROM matched_sets WHERE batch_id = ?", (batch_id,)
    ).fetchall()
    matched_pairs = [(r["body_id"], r["lid_id"]) for r in set_rows]
    matched_body_ids = {b for b, _ in matched_pairs}
    matched_lid_ids = {l for _, l in matched_pairs}

    return {
        "bodies": bodies,
        "lids": lids,
        "body_by_id": body_by_id,
        "lid_by_id": lid_by_id,
        "excluded_pairs": excluded_pairs,
        "matched_pairs": matched_pairs,
        "matched_body_ids": matched_body_ids,
        "matched_lid_ids": matched_lid_ids,
    }


def _pair_out(body: matching.Body, lid: matching.Lid) -> dict[str, Any]:
    return {
        "body_piece_no": body.piece_no,
        "lid_piece_no": lid.piece_no,
        "body_caliber_range": f"{body.min_caliber}~{body.max_caliber}",
        "lid_caliber": lid.caliber,
    }


def get_matching_snapshot(conn: sqlite3.Connection, batch_no: str) -> dict[str, Any]:
    """查询：余件最大套数、一种最优配对、已成套清单与当前状态版本。"""
    batch = get_batch(conn, batch_no)
    snap = _load_snapshot(conn, batch["id"])
    max_sets, pairs = matching.maximum_matching_pairs(
        snap["bodies"],
        snap["lids"],
        snap["excluded_pairs"],
        snap["matched_body_ids"],
        snap["matched_lid_ids"],
    )
    return {
        "batch_no": batch["batch_no"],
        "state_version": batch["state_version"],
        "total_bodies": len(snap["bodies"]),
        "total_lids": len(snap["lids"]),
        "free_bodies": len(snap["bodies"]) - len(snap["matched_body_ids"]),
        "free_lids": len(snap["lids"]) - len(snap["matched_lid_ids"]),
        "max_sets": max_sets,
        "pairs": [
            _pair_out(snap["body_by_id"][bid], snap["lid_by_id"][lid])
            for bid, lid in pairs
        ],
        "matched_sets": [
            _pair_out(snap["body_by_id"][bid], snap["lid_by_id"][lid])
            for bid, lid in snap["matched_pairs"]
        ],
        "exclusion_count": len(snap["excluded_pairs"]),
    }


# ---------- 试配登记 ----------
def _insert_attempt(
    conn: sqlite3.Connection,
    batch_id: int,
    body_piece_no: str,
    lid_piece_no: str,
    fit_ok: bool,
    outcome: str,
    reason_code: str | None,
    reason: str | None,
    expected_version: int | None,
    observed_version: int,
    max_sets_before: int | None,
    max_sets_if_done: int | None,
    receipt_version: int | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO attempts (
            batch_id, body_piece_no, lid_piece_no, fit_ok, outcome,
            reason_code, reason, expected_version, observed_version,
            max_sets_before, max_sets_if_done, receipt_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            body_piece_no,
            lid_piece_no,
            1 if fit_ok else 0,
            outcome,
            reason_code,
            reason,
            expected_version,
            observed_version,
            max_sets_before,
            max_sets_if_done,
            receipt_version,
        ),
    )
    return cur.lastrowid


def register_attempt(
    conn: sqlite3.Connection,
    batch_no: str,
    body_piece_no: str,
    lid_piece_no: str,
    fit_ok: bool,
    expected_version: int | None,
) -> dict[str, Any]:
    """登记一次试配结果（试合/试不合），返回回报回执。

    整个判定与入账在锁 + 单事务内完成，保证按最新已入账状态串行处理。
    """
    with _write_lock:
        # 先确认批次/件号存在（这类输入错误不写审计）
        batch = get_batch(conn, batch_no)
        batch_id = batch["id"]
        body_row = conn.execute(
            "SELECT * FROM bodies WHERE batch_id = ? AND piece_no = ?",
            (batch_id, body_piece_no),
        ).fetchone()
        if body_row is None:
            raise NotFoundError(f"批次 {batch_no!r} 中没有壶身件号 {body_piece_no!r}")
        lid_row = conn.execute(
            "SELECT * FROM lids WHERE batch_id = ? AND piece_no = ?",
            (batch_id, lid_piece_no),
        ).fetchone()
        if lid_row is None:
            raise NotFoundError(f"批次 {batch_no!r} 中没有盖件号 {lid_piece_no!r}")

        body_id, lid_id = body_row["id"], lid_row["id"]
        body = matching.Body(
            body_id, body_row["piece_no"],
            body_row["min_caliber"], body_row["max_caliber"],
        )
        lid = matching.Lid(lid_id, lid_row["piece_no"], lid_row["caliber"])

        # 立即拿写锁，随后所有判断都基于事务内这份最新已入账快照
        conn.execute("BEGIN IMMEDIATE")
        try:
            version_row = conn.execute(
                "SELECT state_version FROM batches WHERE id = ?", (batch_id,)
            ).fetchone()
            observed_version = version_row["state_version"]
            stale = expected_version is not None and expected_version != observed_version

            snap = _load_snapshot(conn, batch_id)
            body_to_lid = {b: l for b, l in snap["matched_pairs"]}
            already_set = body_id in snap["matched_body_ids"]
            lid_used = lid_id in snap["matched_lid_ids"]
            excluded = (body_id, lid_id) in snap["excluded_pairs"]
            fits = matching.caliber_fits(body, lid)

            # ---- 拒绝分支：只写审计，不动任何壶身/盖/版本 ----
            def reject(code: str, detail: str, before: int | None = None,
                       after: int | None = None) -> dict[str, Any]:
                attempt_id = _insert_attempt(
                    conn, batch_id, body_piece_no, lid_piece_no, fit_ok,
                    "rejected", code, detail, expected_version,
                    observed_version, before, after,
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM attempts WHERE id = ?", (attempt_id,)
                ).fetchone()
                receipt = _attempt_out(row, batch_no, stale)
                raise ConflictError(code, detail, observed_version, receipt)

            if already_set:
                partner = snap["lid_by_id"][body_to_lid[body_id]]
                return reject(
                    "BODY_ALREADY_MATCHED",
                    f"壶身 {body_piece_no!r} 已与盖 {partner.piece_no!r} 成套，不能再试配",
                )
            if lid_used:
                return reject(
                    "LID_ALREADY_MATCHED",
                    f"盖 {lid_piece_no!r} 已成套，不能再试配",
                )
            if not fits:
                return reject(
                    "CALIBER_MISMATCH",
                    f"口径不合：壶身 {body_piece_no!r} 接受 "
                    f"{body.min_caliber}~{body.max_caliber}，盖 {lid_piece_no!r} 实测 {lid.caliber}",
                )
            if excluded:
                return reject(
                    "PAIR_EXCLUDED",
                    f"壶身 {body_piece_no!r} 与盖 {lid_piece_no!r} 此前试不合已被排除，两件仍可各自另配，但此对不再登记",
                )

            if not fit_ok:
                # 试不合：排除这一对，两件仍可各自另配。
                # 排除前套数按“仍是余件、仅少这一条边”的图计算；排除后套数
                # 按“这对真正出局”的图计算。两者与排除一同入账，之后补录
                # 新件或再登记试配都不会改写这条历史回执。
                max_before, max_after = matching.max_sets_without_pair(
                    snap["bodies"],
                    snap["lids"],
                    snap["excluded_pairs"],
                    snap["matched_body_ids"],
                    snap["matched_lid_ids"],
                    body_id,
                    lid_id,
                )
                cur = conn.execute(
                    "INSERT INTO exclusions (batch_id, body_id, lid_id) VALUES (?, ?, ?)",
                    (batch_id, body_id, lid_id),
                )
                exclusion_id = cur.lastrowid
                attempt_id = _insert_attempt(
                    conn, batch_id, body_piece_no, lid_piece_no, False,
                    "excluded", None,
                    f"试不合，已排除该对；排除前余件最多可配 {max_before} 套，"
                    f"仅排除该对后余件最多可配 {max_after} 套",
                    expected_version, observed_version, max_before, max_after,
                    RECEIPT_VERSION,
                )
                conn.execute(
                    "UPDATE exclusions SET attempt_id = ? WHERE id = ?",
                    (attempt_id, exclusion_id),
                )
                conn.execute(
                    "UPDATE batches SET state_version = state_version + 1 WHERE id = ?",
                    (batch_id,),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM attempts WHERE id = ?", (attempt_id,)
                ).fetchone()
                return _attempt_out(row, batch_no, stale)

            # 试合：只有这对加上余件仍能配出原先的最多套数才登记成套
            can_do, max_before, max_if_done, _ = matching.can_match_together(
                snap["bodies"],
                snap["lids"],
                snap["excluded_pairs"],
                snap["matched_body_ids"],
                snap["matched_lid_ids"],
                body_id,
                lid_id,
            )
            if not can_do:
                return reject(
                    "WOULD_REDUCE_MAX_SETS",
                    f"拒绝成套：锁定该对后最多只能配 {max_if_done} 套，"
                    f"少于当前余件最多套数 {max_before} 套；两件保持余件，可另选配对",
                    max_before,
                    max_if_done,
                )

            cur = conn.execute(
                "INSERT INTO matched_sets (batch_id, body_id, lid_id) VALUES (?, ?, ?)",
                (batch_id, body_id, lid_id),
            )
            set_id = cur.lastrowid
            attempt_id = _insert_attempt(
                conn, batch_id, body_piece_no, lid_piece_no, True,
                "matched", None,
                f"试合并登记成套；登记前余件最多 {max_before} 套，登记后余件最多 {max_if_done - 1} 套",
                expected_version, observed_version, max_before, max_if_done,
                RECEIPT_VERSION,
            )
            conn.execute(
                "UPDATE matched_sets SET attempt_id = ? WHERE id = ?",
                (attempt_id, set_id),
            )
            conn.execute(
                "UPDATE batches SET state_version = state_version + 1 WHERE id = ?",
                (batch_id,),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
            return _attempt_out(row, batch_no, stale)
        except Exception:
            conn.rollback()
            raise


def _attempt_out(row: sqlite3.Row, batch_no: str, stale: bool) -> dict[str, Any]:
    """即时回执：与查流水共用同一套输出逻辑，保证两次读取数字一致。"""
    return _ok_attempt_out(row, batch_no, stale)


def _ok_attempt_out(
    row: sqlite3.Row, batch_no: str, stale: bool
) -> dict[str, Any]:
    """成功回执（即时返回与事后查流水共用）。

    成功排除（excluded）沿用原回执字段：``max_sets_before`` = 排除前余件
    最多套数，``max_sets_if_done`` = 仅排除该对后余件最多套数。两者都是
    入账当时算好存下的，之后补录新件或再登记试配都不重算。

    旧版流水没有 ``receipt_version``，当时只记了排除前套数、没有记录排除后
    套数；查询时把 ``max_sets_if_done`` 标为未知（null），并在 ``reason``
    里说明原因，不拿今天的库存冒充当时的数字。
    """
    legacy_exclusion = (
        row["outcome"] == "excluded" and row["receipt_version"] is None
    )
    reason = row["reason"]
    if legacy_exclusion:
        reason = (
            f"{reason}（旧版回执：未记录仅排除该对后的余件最多套数，"
            "且事后库存可能已变化，无法追溯重算；max_sets_if_done 标记为未知）"
        )
    return {
        "id": row["id"],
        "batch_no": batch_no,
        "body_piece_no": row["body_piece_no"],
        "lid_piece_no": row["lid_piece_no"],
        "fit_ok": bool(row["fit_ok"]),
        "outcome": row["outcome"],
        "reason_code": row["reason_code"],
        "reason": reason,
        "expected_version": row["expected_version"],
        "observed_version": row["observed_version"],
        "version_stale": stale,
        "max_sets_before": row["max_sets_before"],
        "max_sets_if_done": None if legacy_exclusion else row["max_sets_if_done"],
        "created_at": row["created_at"],
    }


def list_attempts(conn: sqlite3.Connection, batch_no: str) -> list[dict[str, Any]]:
    """回报流水（含被拒绝的回报），按时间先后排列。

    每条回执都取其入账当时保存的套数；之后补录新件或再登记试配都不会改变
    历史回执。
    """
    batch = get_batch(conn, batch_no)
    rows = conn.execute(
        "SELECT * FROM attempts WHERE batch_id = ? ORDER BY id", (batch["id"],)
    ).fetchall()
    return [
        _ok_attempt_out(
            r,
            batch_no,
            r["expected_version"] is not None
            and r["expected_version"] != r["observed_version"],
        )
        for r in rows
    ]


def list_exclusions(conn: sqlite3.Connection, batch_no: str) -> list[dict[str, str]]:
    batch = get_batch(conn, batch_no)
    rows = conn.execute(
        """
        SELECT b.piece_no AS body_piece_no, l.piece_no AS lid_piece_no, e.created_at
        FROM exclusions e
        JOIN bodies b ON b.id = e.body_id
        JOIN lids l ON l.id = e.lid_id
        WHERE e.batch_id = ?
        ORDER BY e.id
        """,
        (batch["id"],),
    ).fetchall()
    return [dict(r) for r in rows]
