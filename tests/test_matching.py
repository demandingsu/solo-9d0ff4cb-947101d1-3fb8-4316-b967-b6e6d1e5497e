"""核心配盖算法单元测试（不经过 HTTP / 数据库）。"""
from __future__ import annotations

from app.matching import (
    Body,
    Lid,
    build_adjacency,
    caliber_fits,
    can_match_together,
    maximum_matching_pairs,
)


def make_bodies(specs: list[tuple[str, float, float]]) -> list[Body]:
    return [Body(i + 1, p, lo, hi) for i, (p, lo, hi) in enumerate(specs)]


def make_lids(specs: list[tuple[str, float]]) -> list[Lid]:
    return [Lid(i + 1, p, c) for i, (p, c) in enumerate(specs)]


def test_caliber_fits_inclusive_endpoints() -> None:
    body = Body(1, "B1", 8.0, 9.0)
    assert caliber_fits(body, Lid(1, "L1", 8.0))
    assert caliber_fits(body, Lid(2, "L2", 9.0))
    assert caliber_fits(body, Lid(3, "L3", 8.5))
    assert not caliber_fits(body, Lid(4, "L4", 7.99))
    assert not caliber_fits(body, Lid(5, "L5", 9.01))


def test_maximum_matching_basic() -> None:
    # B1 可配 L1/L2，B2 只可配 L2 —— 最大 2 套，且 B2 必须拿 L2
    bodies = make_bodies([("B1", 8.0, 9.0), ("B2", 8.5, 8.6)])
    lids = make_lids([("L1", 8.2), ("L2", 8.55)])
    size, pairs = maximum_matching_pairs(bodies, lids, set(), set(), set())
    assert size == 2
    pair_map = dict(pairs)
    assert pair_map[2] == 2  # B2 -> L2
    assert pair_map[1] == 1  # B1 -> L1


def test_excluded_pair_still_allows_full_matching() -> None:
    bodies = make_bodies([("B1", 8.0, 9.0), ("B2", 8.0, 9.0)])
    lids = make_lids([("L1", 8.2), ("L2", 8.3)])
    # 排除 B1-L1 后仍可配 2 套（B1-L2, B2-L1）
    size, pairs = maximum_matching_pairs(
        bodies, lids, {(1, 1)}, set(), set()
    )
    assert size == 2
    assert set(pairs) == {(1, 2), (2, 1)}


def test_excluded_pair_reduces_matching() -> None:
    # 两个壶身都只接受一个盖，排除该边后对应壶身无法配
    bodies = make_bodies([("B1", 8.0, 8.1), ("B2", 9.0, 9.1)])
    lids = make_lids([("L1", 8.05), ("L2", 9.05)])
    size, pairs = maximum_matching_pairs(
        bodies, lids, {(1, 1)}, set(), set()
    )
    assert size == 1
    assert pairs == [(2, 2)]


def test_matched_pieces_removed_from_graph() -> None:
    bodies = make_bodies([("B1", 8.0, 9.0), ("B2", 8.0, 9.0)])
    lids = make_lids([("L1", 8.2), ("L2", 8.3)])
    # B1/L1 已成套，余件只剩 B2 + L2
    adjacency = build_adjacency(bodies, lids, set(), {1}, {1})
    assert 1 not in adjacency
    assert adjacency[2] == [2]
    size, pairs = maximum_matching_pairs(bodies, lids, set(), {1}, {1})
    assert size == 1
    assert pairs == [(2, 2)]


def test_can_match_together_allows_edge_in_some_max_matching() -> None:
    # 经典场景：B1 可配 L1/L2，B2 只可配 L1
    bodies = make_bodies([("B1", 8.0, 9.0), ("B2", 8.0, 8.2)])
    lids = make_lids([("L1", 8.1), ("L2", 8.9)])
    ok, before, after, residual = can_match_together(
        bodies, lids, set(), set(), set(), 1, 2
    )
    assert before == 2
    assert ok is True  # B1-L2 属于某个最优匹配
    assert after == 2
    assert residual == [(2, 1)]

    # B1-L1 也属于某个最优匹配（B2 改配不了别的……实际上 B2 只配 L1，
    # 所以 B1-L1 不属于最优匹配，应被拒绝）
    ok2, before2, after2, _ = can_match_together(
        bodies, lids, set(), set(), set(), 1, 1
    )
    assert before2 == 2
    assert ok2 is False
    assert after2 == 1  # 锁定 B1-L1 后 B2 无盖可配


def test_can_match_together_with_existing_sets_and_exclusions() -> None:
    bodies = make_bodies(
        [("B1", 8.0, 9.0), ("B2", 8.0, 9.0), ("B3", 8.0, 9.0)]
    )
    lids = make_lids([("L1", 8.1), ("L2", 8.2), ("L3", 8.3)])
    # B1-L1 已成套；B2-L2 已排除。余件 B2/B3 对 L2/L3，最大 2 套
    ok, before, after, residual = can_match_together(
        bodies, lids, {(2, 2)}, {1}, {1}, 2, 3
    )
    assert before == 2
    assert ok is True
    assert after == 2
    assert residual == [(3, 2)]

    # B2-L2 被排除，根本不在图里 -> 该对不可登记；
    # 注意“锁定”一条不存在的边不会拿走任何余件，剩余最大匹配仍是 2
    ok2, before2, after2, _ = can_match_together(
        bodies, lids, {(2, 2)}, {1}, {1}, 2, 2
    )
    assert ok2 is False
    assert before2 == 2
    assert after2 == 2


def test_empty_inventory() -> None:
    size, pairs = maximum_matching_pairs([], [], set(), set(), set())
    assert size == 0
    assert pairs == []


def test_max_sets_without_pair_counts_both_sides_of_exclusion() -> None:
    from app.matching import max_sets_without_pair

    # 唯一能配成的一对：B1 只接受 L1，B2 只接受 L2；排除 B1-L1 后只剩 1 套
    bodies = make_bodies([("B1", 8.0, 8.1), ("B2", 9.0, 9.1)])
    lids = make_lids([("L1", 8.05), ("L2", 9.05)])
    before, after = max_sets_without_pair(bodies, lids, set(), set(), set(), 1, 1)
    assert before == 2
    assert after == 1

    # 冗余边：排除 B1-L1 后仍能配 2 套（B1-L2, B2-L1）
    bodies2 = make_bodies([("B1", 8.0, 9.0), ("B2", 8.0, 9.0)])
    lids2 = make_lids([("L1", 8.2), ("L2", 8.3)])
    assert max_sets_without_pair(bodies2, lids2, set(), set(), set(), 1, 1) == (2, 2)

    # 已成套的件不在余件图上：排除后的计算也不把它们算回来（余件只剩 B2）
    assert max_sets_without_pair(bodies2, lids2, set(), {1}, {1}, 2, 1) == (1, 1)
