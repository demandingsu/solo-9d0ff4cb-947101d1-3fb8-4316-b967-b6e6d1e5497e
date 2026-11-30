"""核心配盖算法：基于二分图最大匹配（Kuhn 增广路算法）。

- 壶身与盖构成二分图两侧；
- 当盖的实测口径落在壶身可接受口径范围内、且该对未被排除、双方均未成套时连边；
- 最大匹配数即“余件能配出的最多套数”，匹配边即对应的一种最优配对；
- 试合登记前用 :func:`can_match_together` 判定“这对加上余件仍能配出原先的最多套数”。
"""
from __future__ import annotations

from dataclasses import dataclass

# 口径为浮点数，比较时留一个极小容差
EPS = 1e-9


@dataclass(frozen=True)
class Body:
    id: int
    piece_no: str
    min_caliber: float
    max_caliber: float


@dataclass(frozen=True)
class Lid:
    id: int
    piece_no: str
    caliber: float


def caliber_fits(body: Body, lid: Lid) -> bool:
    """盖的实测口径是否落在壶身可接受范围（含端点）。"""
    return body.min_caliber - EPS <= lid.caliber <= body.max_caliber + EPS


def build_adjacency(
    bodies: list[Body],
    lids: list[Lid],
    excluded_pairs: set[tuple[int, int]],
    matched_body_ids: set[int],
    matched_lid_ids: set[int],
) -> dict[int, list[int]]:
    """构造余件二分图：邻接表 key 为壶身 id，value 为可配盖 id 列表。

    已成套的壶身/盖、被排除的配对都不参与余件匹配。
    """
    free_lids = sorted((lid for lid in lids if lid.id not in matched_lid_ids), key=lambda x: x.piece_no)
    adjacency: dict[int, list[int]] = {}
    for body in sorted(bodies, key=lambda x: x.piece_no):
        if body.id in matched_body_ids:
            continue
        neighbors = [
            lid.id
            for lid in free_lids
            if (body.id, lid.id) not in excluded_pairs and caliber_fits(body, lid)
        ]
        adjacency[body.id] = neighbors
    return adjacency


def _kuhn(
    body_id: int,
    adjacency: dict[int, list[int]],
    lid_to_body: dict[int, int],
    seen: set[int],
) -> bool:
    """从一个壶身出发寻找增广路。"""
    for lid_id in adjacency.get(body_id, []):
        if lid_id in seen:
            continue
        seen.add(lid_id)
        if lid_id not in lid_to_body or _kuhn(lid_to_body[lid_id], adjacency, lid_to_body, seen):
            lid_to_body[lid_id] = body_id
            return True
    return False


def maximum_matching(
    adjacency: dict[int, list[int]],
) -> tuple[int, dict[int, int]]:
    """返回 (最大匹配边数, 匹配字典 {lid_id: body_id})。

    壶身按 piece_no 排序后依次增广，保证结果稳定可复现。
    """
    lid_to_body: dict[int, int] = {}
    for body_id in adjacency:
        seen: set[int] = set()
        _kuhn(body_id, adjacency, lid_to_body, seen)
    return len(lid_to_body), lid_to_body


def maximum_matching_pairs(
    bodies: list[Body],
    lids: list[Lid],
    excluded_pairs: set[tuple[int, int]],
    matched_body_ids: set[int],
    matched_lid_ids: set[int],
) -> tuple[int, list[tuple[int, int]]]:
    """便捷封装：直接给出最大套数与 (body_id, lid_id) 配对列表。"""
    adjacency = build_adjacency(
        bodies, lids, excluded_pairs, matched_body_ids, matched_lid_ids
    )
    size, lid_to_body = maximum_matching(adjacency)
    pairs = sorted((body_id, lid_id) for lid_id, body_id in lid_to_body.items())
    return size, pairs


def max_sets_without_pair(
    bodies: list[Body],
    lids: list[Lid],
    excluded_pairs: set[tuple[int, int]],
    matched_body_ids: set[int],
    matched_lid_ids: set[int],
    body_id: int,
    lid_id: int,
) -> tuple[int, int]:
    """计算“仅排除指定一对”前后的余件最多套数。

    与试合不同，试不合排除一对后两件仍是余件，只是它们之间不再连边；
    因此返回 (排除前 M, 仅排除该对后 M')。调用方须保证该对当前是余件图上
    的合法边（口径相合、未排除、双方未成套）。
    """
    adjacency = build_adjacency(
        bodies, lids, excluded_pairs, matched_body_ids, matched_lid_ids
    )
    before, _ = maximum_matching(adjacency)
    # 只拿掉这一条边；两件本身仍是余件，还能各自配别的件
    residual_adjacency = {
        bid: [other_lid for other_lid in neighbors if (bid, other_lid) != (body_id, lid_id)]
        for bid, neighbors in adjacency.items()
    }
    after, _ = maximum_matching(residual_adjacency)
    return before, after


def can_match_together(
    bodies: list[Body],
    lids: list[Lid],
    excluded_pairs: set[tuple[int, int]],
    matched_body_ids: set[int],
    matched_lid_ids: set[int],
    body_id: int,
    lid_id: int,
) -> tuple[bool, int, int, list[tuple[int, int]]]:
    """判定指定壶身与盖能否登记成套。

    规则：先求余件最大匹配数 M；再把这一对“锁定”（从余件中拿走），
    对剩余余件求最大匹配 M'。当且仅当 1 + M' == M 时，该对属于某个
    最优匹配，登记后仍能配出原先的最多套数。

    返回 (是否可登记, M, 1+M', 锁定后剩余余件的配对)。
    若该对本身已被排除或其中一件已成套，则直接判定不可登记。
    """
    adjacency = build_adjacency(
        bodies, lids, excluded_pairs, matched_body_ids, matched_lid_ids
    )
    max_before, _ = maximum_matching(adjacency)

    if (
        body_id in matched_body_ids
        or lid_id in matched_lid_ids
        or (body_id, lid_id) in excluded_pairs
        or lid_id not in adjacency.get(body_id, [])
    ):
        # 该对不是余件图上的合法边：锁定后不可能保持原最大套数
        residual_adjacency = {
            bid: [lid for lid in neighbors if lid != lid_id]
            for bid, neighbors in adjacency.items()
            if bid != body_id
        }
        residual_size, residual_lid_to_body = maximum_matching(residual_adjacency)
        residual_pairs = sorted(
            (b, lid) for lid, b in residual_lid_to_body.items()
        )
        return False, max_before, 1 + residual_size, residual_pairs

    residual_adjacency = {
        bid: [lid for lid in neighbors if lid != lid_id]
        for bid, neighbors in adjacency.items()
        if bid != body_id
    }
    residual_size, residual_lid_to_body = maximum_matching(residual_adjacency)
    max_if_done = 1 + residual_size
    residual_pairs = sorted(
        (b, lid) for lid, b in residual_lid_to_body.items()
    )
    return max_if_done == max_before, max_before, max_if_done, residual_pairs
