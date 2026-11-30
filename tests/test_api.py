"""API 集成测试：配盖查询、试配登记规则、旧单与并发回报。"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.database import get_db_path


@pytest.fixture()
def client(tmp_path) -> TestClient:
    """每个测试使用独立 SQLite 文件，并覆盖 app 的连接依赖。"""
    db_file = tmp_path / "test.db"
    from app import database
    from app.main import app

    def _override_get_conn():
        conn = database.connect(str(db_file))
        try:
            database.init_db(conn)
            yield conn
        finally:
            conn.close()

    app.dependency_overrides[database.get_conn] = _override_get_conn
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _seed_batch(client: TestClient, batch_no: str = "B2026-01") -> None:
    r = client.post("/batches", json={"batch_no": batch_no, "note": "演示批"})
    assert r.status_code == 200, r.text
    # 三个壶身：B1/B2/B3
    client.post(f"/batches/{batch_no}/bodies",
                json={"piece_no": "B1", "min_caliber": 8.0, "max_caliber": 9.0})
    client.post(f"/batches/{batch_no}/bodies",
                json={"piece_no": "B2", "min_caliber": 8.0, "max_caliber": 8.2})
    client.post(f"/batches/{batch_no}/bodies",
                json={"piece_no": "B3", "min_caliber": 8.8, "max_caliber": 9.2})
    # 三个盖：L1=8.1（B1/B2 可配），L2=8.9（B1/B3 可配），L3=8.15（B1/B2 可配）
    client.post(f"/batches/{batch_no}/lids", json={"piece_no": "L1", "caliber": 8.1})
    client.post(f"/batches/{batch_no}/lids", json={"piece_no": "L2", "caliber": 8.9})
    client.post(f"/batches/{batch_no}/lids", json={"piece_no": "L3", "caliber": 8.15})


# ---------- 录入与查询 ----------
def test_seed_and_duplicate_piece_rejected(client: TestClient) -> None:
    _seed_batch(client)
    r = client.post(
        "/batches/B2026-01/bodies",
        json={"piece_no": "B1", "min_caliber": 1, "max_caliber": 2},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason_code"] == "PIECE_EXISTS"


def test_invalid_caliber_range_rejected(client: TestClient) -> None:
    _seed_batch(client)
    r = client.post(
        "/batches/B2026-01/bodies",
        json={"piece_no": "BX", "min_caliber": 9.0, "max_caliber": 8.0},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason_code"] == "INVALID_CALIBER_RANGE"


def test_matching_returns_max_sets_and_pairs(client: TestClient) -> None:
    _seed_batch(client)
    r = client.get("/batches/B2026-01/matching")
    assert r.status_code == 200
    data = r.json()
    assert data["max_sets"] == 3
    assert len(data["pairs"]) == 3
    assert data["free_bodies"] == 3 and data["free_lids"] == 3
    assert data["state_version"] == 1
    # B3 只能配 L2，该边必须出现在最优配对里
    pair_map = {p["body_piece_no"]: p["lid_piece_no"] for p in data["pairs"]}
    assert pair_map["B3"] == "L2"


def test_batch_not_found(client: TestClient) -> None:
    r = client.get("/batches/NOPE/matching")
    assert r.status_code == 404


# ---------- 试不合：排除 ----------
def test_failed_fit_excludes_pair_but_pieces_remain_free(client: TestClient) -> None:
    _seed_batch(client)
    r = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": False},
    )
    assert r.status_code == 200
    out = r.json()
    assert out["outcome"] == "excluded"
    assert out["observed_version"] == 1

    # 状态版本递增；排除清单可见；两件仍为余件
    batch = client.get("/batches/B2026-01").json()
    assert batch["state_version"] == 2
    excl = client.get("/batches/B2026-01/exclusions").json()
    assert {"body_piece_no": "B2", "lid_piece_no": "L1"} in [
        {k: v for k, v in e.items() if k != "created_at"} for e in excl
    ]
    bodies = {b["piece_no"]: b for b in client.get("/batches/B2026-01/bodies").json()}
    lids = {l["piece_no"]: l for l in client.get("/batches/B2026-01/lids").json()}
    assert bodies["B2"]["is_matched"] is False
    assert lids["L1"]["is_matched"] is False

    # 重复登记同一排除对 -> 拒绝，且版本不变
    r2 = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": False},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["reason_code"] == "PAIR_EXCLUDED"
    assert client.get("/batches/B2026-01").json()["state_version"] == 2


def test_caliber_mismatch_rejected_without_state_change(client: TestClient) -> None:
    _seed_batch(client)
    # B3 接受 8.8~9.2，L1=8.1 不合
    r = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r.status_code == 409
    body = r.json()["detail"]
    assert body["reason_code"] == "CALIBER_MISMATCH"
    # 拒绝不改状态、不增版本
    assert client.get("/batches/B2026-01").json()["state_version"] == 1
    assert client.get("/batches/B2026-01/matching").json()["max_sets"] == 3


# ---------- 试合：成套规则 ----------
def test_successful_fit_matches_set_and_recomputes_max(client: TestClient) -> None:
    _seed_batch(client)
    # B3-L2 是唯一最优匹配必含边，登记成套
    r = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L2", "fit_ok": True},
    )
    assert r.status_code == 200
    out = r.json()
    assert out["outcome"] == "matched"
    assert out["max_sets_before"] == 3
    assert out["max_sets_if_done"] == 3

    snap = client.get("/batches/B2026-01/matching").json()
    assert snap["max_sets"] == 2  # 余件还能配 2 套
    assert len(snap["matched_sets"]) == 1
    assert snap["matched_sets"][0]["body_piece_no"] == "B3"
    assert snap["state_version"] == 2

    # 已成套的件再试配 -> 拒绝
    r2 = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["reason_code"] == "BODY_ALREADY_MATCHED"

    r3 = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L2", "fit_ok": True},
    )
    assert r3.status_code == 409
    assert r3.json()["detail"]["reason_code"] == "LID_ALREADY_MATCHED"


def test_fit_that_would_reduce_max_sets_is_rejected(client: TestClient) -> None:
    _seed_batch(client)
    # B2 只可配 L1/L3；若 B1 先锁定 L1，则 B2 只剩 L3，最大仍 3，B1-L1 属于最优匹配。
    # 构造会降低最大套数的场景：先把 L3 排除给 B2，再让 B1 锁 L1
    client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L3", "fit_ok": False},
    )
    # 此时 B2 只能配 L1。B1-L1 若成套，B2 将无盖 -> 最大套数从 3 降到 2
    r = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason_code"] == "WOULD_REDUCE_MAX_SETS"
    # 原记录保留：B1、L1 仍为余件，最大套数不变
    snap = client.get("/batches/B2026-01/matching").json()
    assert snap["max_sets"] == 3
    assert snap["free_bodies"] == 3 and snap["free_lids"] == 3

    # 但 B2-L1 登记成套应当成功（它属于最优匹配）
    r2 = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r2.status_code == 200
    assert r2.json()["outcome"] == "matched"


def test_attempt_log_keeps_rejections(client: TestClient) -> None:
    _seed_batch(client)
    client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L1", "fit_ok": True},
    )  # 拒绝：口径不合
    client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L2", "fit_ok": True},
    )  # 成套
    log = client.get("/batches/B2026-01/attempts").json()
    outcomes = [(a["outcome"], a["reason_code"]) for a in log]
    assert ("rejected", "CALIBER_MISMATCH") in outcomes
    assert ("matched", None) in outcomes


def test_missing_piece_returns_404_without_audit(client: TestClient) -> None:
    _seed_batch(client)
    r = client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "NO-BODY", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r.status_code == 404
    assert client.get("/batches/B2026-01/attempts").json() == []


# ---------- 旧单回报 ----------
def test_stale_expected_version_is_flagged_but_judged_on_latest(client: TestClient) -> None:
    _seed_batch(client)
    # 先登记一次成套，版本从 1 升到 2
    client.post(
        "/batches/B2026-01/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L2", "fit_ok": True},
    )
    # 旧单拿着版本 1 回报：B3-L2 已成套 -> 按最新状态拒绝，并标记 version_stale
    r = client.post(
        "/batches/B2026-01/attempts",
        json={
            "body_piece_no": "B3",
            "lid_piece_no": "L2",
            "fit_ok": True,
            "expected_version": 1,
        },
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason_code"] == "BODY_ALREADY_MATCHED"

    # 审计流水里能看到旧单被标记过期
    log = client.get("/batches/B2026-01/attempts").json()
    stale_entries = [a for a in log if a["expected_version"] == 1]
    assert len(stale_entries) == 1
    assert stale_entries[0]["version_stale"] is True
    assert stale_entries[0]["observed_version"] == 2

    # 旧单但内容在最新状态下仍合法 -> 正常入账，同时标记过期
    r2 = client.post(
        "/batches/B2026-01/attempts",
        json={
            "body_piece_no": "B2",
            "lid_piece_no": "L1",
            "fit_ok": True,
            "expected_version": 1,
        },
    )
    assert r2.status_code == 200
    assert r2.json()["version_stale"] is True
    assert r2.json()["outcome"] == "matched"


# ---------- 并发回报 ----------
def test_concurrent_attempts_are_serialized(client: TestClient) -> None:
    _seed_batch(client)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[dict] = []

    def worker(body: str) -> None:
        barrier.wait()  # 尽量同时发出
        r = client.post(
            "/batches/B2026-01/attempts",
            json={"body_piece_no": body, "lid_piece_no": "L1", "fit_ok": True},
        )
        if r.status_code == 200:
            results.append(r.json())
        else:
            errors.append(r.json()["detail"])

    t1 = threading.Thread(target=worker, args=("B1",))
    t2 = threading.Thread(target=worker, args=("B2",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # 同一盖 L1 只能被一个壶身成套；另一个按最新状态被拒绝
    assert len(results) == 1
    assert len(errors) == 1
    assert errors[0]["reason_code"] == "LID_ALREADY_MATCHED"
    snap = client.get("/batches/B2026-01/matching").json()
    assert len(snap["matched_sets"]) == 1
    # 两次回报都留下流水
    log = client.get("/batches/B2026-01/attempts").json()
    assert len(log) == 2
    assert {a["outcome"] for a in log} == {"matched", "rejected"}


def test_full_workflow_to_completion(client: TestClient) -> None:
    """端到端：排除、成套交替进行直到全部处理完。"""
    _seed_batch(client)
    batch = "B2026-01"
    # B2 与 L3 试不合 -> 排除
    r = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L3", "fit_ok": False},
    )
    assert r.json()["outcome"] == "excluded"
    # B2-L1 成套
    assert client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": True},
    ).json()["outcome"] == "matched"
    # B3-L2 成套
    assert client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L2", "fit_ok": True},
    ).json()["outcome"] == "matched"
    # 余件 B1 + L3（L3=8.15 落在 B1 的 8~9）-> 成套
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 1
    assert snap["pairs"][0]["body_piece_no"] == "B1"
    assert snap["pairs"][0]["lid_piece_no"] == "L3"
    assert client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L3", "fit_ok": True},
    ).json()["outcome"] == "matched"

    final = client.get(f"/batches/{batch}/matching").json()
    assert final["max_sets"] == 0
    assert final["free_bodies"] == 0 and final["free_lids"] == 0
    assert len(final["matched_sets"]) == 3
