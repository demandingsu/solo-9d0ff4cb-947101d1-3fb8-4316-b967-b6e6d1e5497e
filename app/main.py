"""FastAPI 入口：陶壶配盖 API。

启动后访问：
- Swagger 演示页：/docs
- ReDoc：/redoc
"""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import RedirectResponse

from . import service
from .database import get_conn
from .schemas import (
    AttemptCreate,
    AttemptOut,
    BatchCreate,
    BatchOut,
    BodyCreate,
    BodyOut,
    ErrorOut,
    LidCreate,
    LidOut,
    MatchingResultOut,
    PairOut,
)

app = FastAPI(
    title="陶壶配盖 API",
    description=(
        "师傅烧制陶壶后的配盖登记服务：按批保存壶身与盖的件号与口径，"
        "用二分图最大匹配计算余件最多套数，并按规则登记试合/试不合结果。"
    ),
    version="1.0.0",
)


def _conflict(err: service.ConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "detail": err.detail,
            "reason_code": err.reason_code,
            "state_version": err.state_version,
        },
    )


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["系统"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------- 批次 ----------
@app.post(
    "/batches",
    response_model=BatchOut,
    tags=["批次"],
    summary="新建批次",
    responses={409: {"model": ErrorOut, "description": "批次号已存在"}},
)
def create_batch(payload: BatchCreate, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        return dict(service.create_batch(conn, payload.batch_no, payload.note))
    except service.ConflictError as exc:
        raise _conflict(exc) from exc


@app.get("/batches", response_model=list[BatchOut], tags=["批次"], summary="列出全部批次")
def list_batches(conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    return [dict(row) for row in service.list_batches(conn)]


@app.get(
    "/batches/{batch_no}",
    response_model=BatchOut,
    tags=["批次"],
    summary="查询批次（含当前状态版本）",
    responses={404: {"model": ErrorOut, "description": "批次不存在"}},
)
def get_batch(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        return dict(service.get_batch(conn, batch_no))
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


# ---------- 壶身录入 ----------
@app.post(
    "/batches/{batch_no}/bodies",
    response_model=BodyOut,
    tags=["壶身与盖录入"],
    summary="录入一个壶身（件号 + 可接受盖口径范围）",
    responses={
        404: {"model": ErrorOut, "description": "批次不存在"},
        409: {"model": ErrorOut, "description": "件号重复或口径范围非法"},
    },
)
def add_body(
    batch_no: str,
    payload: BodyCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> Any:
    try:
        batch = service.get_batch(conn, batch_no)
        row = service.add_body(
            conn, batch["id"], payload.piece_no, payload.min_caliber, payload.max_caliber
        )
        return _body_out(conn, row)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc
    except service.ConflictError as exc:
        raise _conflict(exc) from exc


@app.get(
    "/batches/{batch_no}/bodies",
    response_model=list[BodyOut],
    tags=["壶身与盖录入"],
    summary="列出批次内全部壶身（标注是否已成套）",
)
def list_bodies(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        batch = service.get_batch(conn, batch_no)
        return [_body_out(conn, row) for row in service.list_bodies(conn, batch["id"])]
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


# ---------- 盖录入 ----------
@app.post(
    "/batches/{batch_no}/lids",
    response_model=LidOut,
    tags=["壶身与盖录入"],
    summary="录入一个盖（件号 + 实测口径）",
    responses={
        404: {"model": ErrorOut, "description": "批次不存在"},
        409: {"model": ErrorOut, "description": "件号重复"},
    },
)
def add_lid(
    batch_no: str,
    payload: LidCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> Any:
    try:
        batch = service.get_batch(conn, batch_no)
        row = service.add_lid(conn, batch["id"], payload.piece_no, payload.caliber)
        return _lid_out(conn, row)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc
    except service.ConflictError as exc:
        raise _conflict(exc) from exc


@app.get(
    "/batches/{batch_no}/lids",
    response_model=list[LidOut],
    tags=["壶身与盖录入"],
    summary="列出批次内全部盖（标注是否已成套）",
)
def list_lids(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        batch = service.get_batch(conn, batch_no)
        return [_lid_out(conn, row) for row in service.list_lids(conn, batch["id"])]
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


# ---------- 配盖查询 ----------
@app.get(
    "/batches/{batch_no}/matching",
    response_model=MatchingResultOut,
    tags=["配盖查询"],
    summary="查询余件最多套数与对应配对（二分图最大匹配）",
)
def get_matching(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        return service.get_matching_snapshot(conn, batch_no)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


# ---------- 试配登记 ----------
@app.post(
    "/batches/{batch_no}/attempts",
    response_model=AttemptOut,
    tags=["试配登记"],
    summary="登记一次试配结果（试合成套 / 试不合排除）",
    description=(
        "服务端按最新已入账状态重新判定：\n\n"
        "1. 试不合（fit_ok=false）：口径相合且双方仍为余件时，排除这一对，两件仍可各自另配；\n"
        "2. 试合（fit_ok=true）：仅当这对加上余件仍能配出原先的最多套数时才登记成套，否则拒绝；\n"
        "3. 已成套、已排除、口径不合等一律拒绝，说明原因并保留原记录（件的状态不变）；\n"
        "4. 旧单/并发回报以最新版本判定，expected_version 过期时回执标记 version_stale。"
    ),
    responses={
        404: {"model": ErrorOut, "description": "批次或件号不存在"},
        409: {"model": ErrorOut, "description": "业务规则拒绝（原因见 reason_code）"},
    },
)
def register_attempt(
    batch_no: str,
    payload: AttemptCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> Any:
    try:
        return service.register_attempt(
            conn,
            batch_no,
            payload.body_piece_no,
            payload.lid_piece_no,
            payload.fit_ok,
            payload.expected_version,
        )
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc
    except service.ConflictError as exc:
        # 拒绝时把完整回报回执（含审计 id、版本、原因）放进 409 响应体
        body: dict[str, Any] = {
            "detail": exc.detail,
            "reason_code": exc.reason_code,
            "state_version": exc.state_version,
        }
        if exc.receipt is not None:
            body["receipt"] = exc.receipt
        raise HTTPException(status_code=409, detail=body) from exc


@app.get(
    "/batches/{batch_no}/attempts",
    response_model=list[AttemptOut],
    tags=["试配登记"],
    summary="试配回报流水（含被拒绝的回报及拒绝原因）",
)
def list_attempts(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        return service.list_attempts(conn, batch_no)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


@app.get(
    "/batches/{batch_no}/exclusions",
    tags=["试配登记"],
    summary="已排除配对清单",
)
def list_exclusions(batch_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    try:
        return service.list_exclusions(conn, batch_no)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


# ---------- 输出组装 ----------
def _body_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    set_row = conn.execute(
        """
        SELECT l.piece_no AS lid_piece_no
        FROM matched_sets s JOIN lids l ON l.id = s.lid_id
        WHERE s.body_id = ?
        """,
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "piece_no": row["piece_no"],
        "min_caliber": row["min_caliber"],
        "max_caliber": row["max_caliber"],
        "is_matched": set_row is not None,
        "matched_lid_piece_no": set_row["lid_piece_no"] if set_row else None,
    }


def _lid_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    set_row = conn.execute(
        """
        SELECT b.piece_no AS body_piece_no
        FROM matched_sets s JOIN bodies b ON b.id = s.body_id
        WHERE s.lid_id = ?
        """,
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "piece_no": row["piece_no"],
        "caliber": row["caliber"],
        "is_matched": set_row is not None,
        "matched_body_piece_no": set_row["body_piece_no"] if set_row else None,
    }
