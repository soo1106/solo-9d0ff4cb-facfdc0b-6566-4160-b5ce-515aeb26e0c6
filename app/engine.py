"""预复制（pre-copy）演练核心算法。

规则（与需求逐条对应）：

1. 每轮按 ``capacity`` 的可传页数上限，从待传队列头部取页传输。
2. 当轮被改写（dirty）的页，即使本轮已经传过，仍然回到待传队列——
   “当轮改写过的页，传过也算待传”；已传干净、不在队列中的页若被改写，
   同样作为新脏页重新入队。
3. 每轮实际/计划传输的页都计入预复制累计用量，重传同样占额度
   （累计量按“传输次数”计，而不是按去重页数计）。
4. 停机补传量 = 某轮结束后仍处于待传状态的页数。
5. 切换建议取最早满足两个上限的轮次：
   累计预复制用量 <= ``pre_copy_cap`` 且 停机补传页数 <= ``stop_copy_cap``。
6. 按实绩重排时，已发生轮次用实际数据回放，剩余轮次沿用预计改写计划
   继续模拟；排不出可行轮次就撤下切换建议并给出受限原因。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

# 受限原因常量
LIMIT_PRE_COPY_CAP = "pre_copy_cap_exceeded"
LIMIT_STOP_COPY_CAP = "stop_copy_cap_exceeded"
LIMIT_NO_CONVERGENCE = "no_convergence"

LIMIT_TEXT = {
    LIMIT_PRE_COPY_CAP: "预复制累计用量超过页数上限，后续轮次只会继续增加",
    LIMIT_STOP_COPY_CAP: "到达最后一轮后待传页数仍超过停机补传上限",
    LIMIT_NO_CONVERGENCE: "剩余轮次内待传队列无法收敛（改写持续覆盖传输成果）",
}


class DrillValidationError(ValueError):
    """演练输入或实绩登记数据不合法。"""


@dataclass
class RoundView:
    """一轮的计划或实绩视图。"""

    round: int
    pending_before: list[str]
    dirty_pages: list[str]
    transferred_pages: list[str]
    capacity_capped: bool  # 待传页数是否超过当轮可传页数（发生截断）
    pending_after: list[str]
    stop_copy_pages: list[str]
    stop_copy_count: int
    cumulative_transferred: int
    is_actual: bool = False


@dataclass
class PlanResult:
    """一次完整规划/重排的结果。"""

    feasible: bool
    switch_after_round: int | None
    rounds: list[RoundView]
    pre_copy_used: int
    pre_copy_cap: int
    stop_copy_cap: int
    capacity: int
    limit_reasons: list[str] = field(default_factory=list)
    note: str = ""


def _check_page_list(pages: Iterable[str], known: set[str], label: str) -> list[str]:
    pages = list(pages)
    if len(pages) != len(set(pages)):
        raise DrillValidationError(f"{label}中存在重复页号")
    unknown = [p for p in pages if p not in known]
    if unknown:
        raise DrillValidationError(f"{label}包含未登记的内存页: {unknown}")
    return pages


def validate_config(
    pages: list[str],
    expected_dirty: list[list[str]],
    capacity: int,
    pre_copy_cap: int,
    stop_copy_cap: int,
) -> None:
    if not pages:
        raise DrillValidationError("至少需要录入一个内存页")
    if len(pages) != len(set(pages)):
        raise DrillValidationError("内存页号存在重复")
    if capacity < 1:
        raise DrillValidationError("每轮可传页数必须 >= 1")
    if pre_copy_cap < 1:
        raise DrillValidationError("预复制总量上限必须 >= 1")
    if stop_copy_cap < 0:
        raise DrillValidationError("停机补传量上限必须 >= 0")
    if not expected_dirty:
        raise DrillValidationError("至少需要给出一轮的预计改写页")
    known = set(pages)
    for idx, dirty in enumerate(expected_dirty, start=1):
        _check_page_list(dirty, known, f"第{idx}轮预计改写页")


def _simulate_round(
    pending: list[str],
    dirty: list[str],
    capacity: int,
    cumulative: int,
    round_no: int,
    is_actual: bool,
    transferred_override: list[str] | None = None,
) -> tuple[RoundView, list[str], int]:
    """推演一轮，返回 (轮视图, 新待传队列, 新累计用量)。"""
    if transferred_override is None:
        transferred = pending[:capacity]
    else:
        transferred = transferred_override
    sent_set = set(transferred)
    capped = len(pending) > capacity

    cumulative += len(transferred)
    # 待传队列 = 本轮未传走的页 + 所有当轮改写页。
    # 改写页既包含“传过又改脏”的页（传过也算待传），也包含此前已传干净、
    # 本轮重新变脏的页；按改写登记顺序去重后追加到队尾，保证 FIFO 可复现。
    unsent = [p for p in pending if p not in sent_set]
    seen: set[str] = set(unsent)
    requeued: list[str] = []
    for page in dirty:
        if page not in seen:
            seen.add(page)
            requeued.append(page)
    pending_after = unsent + requeued

    view = RoundView(
        round=round_no,
        pending_before=list(pending),
        dirty_pages=list(dirty),
        transferred_pages=list(transferred),
        capacity_capped=capped,
        pending_after=list(pending_after),
        stop_copy_pages=list(pending_after),
        stop_copy_count=len(pending_after),
        cumulative_transferred=cumulative,
        is_actual=is_actual,
    )
    return view, pending_after, cumulative


def _build_result(
    rounds: list[RoundView],
    capacity: int,
    pre_copy_cap: int,
    stop_copy_cap: int,
    actual_rounds: int = 0,
) -> PlanResult:
    switch_round: int | None = None
    reasons: list[str] = []

    # 切换只能在“已经结束的轮次”之后：实绩轮或已模拟到的轮次。
    # 累计预复制用量单调不减，一旦某轮超限，该轮及之后的轮次都不能再切换，
    # 因此可行轮次只从首次超限之前的轮次里找最早满足两个上限者。
    first_breach: int | None = None
    for view in rounds:
        if view.cumulative_transferred > pre_copy_cap:
            first_breach = view.round
            break
        if (
            switch_round is None
            and view.cumulative_transferred <= pre_copy_cap
            and view.stop_copy_count <= stop_copy_cap
        ):
            switch_round = view.round

    if switch_round is None:
        if first_breach is not None:
            reasons.append(LIMIT_PRE_COPY_CAP)
        last = rounds[-1]
        if last.stop_copy_count > stop_copy_cap:
            reasons.append(LIMIT_STOP_COPY_CAP)
        # 末轮仍有待传页、且不是被预复制额度提前卡死，才属于收敛性/轮次不足
        if first_breach is None and last.stop_copy_count > 0:
            reasons.append(LIMIT_NO_CONVERGENCE)

    cumulative = rounds[-1].cumulative_transferred if rounds else 0
    return PlanResult(
        feasible=switch_round is not None,
        switch_after_round=switch_round,
        rounds=rounds,
        pre_copy_used=cumulative,
        pre_copy_cap=pre_copy_cap,
        stop_copy_cap=stop_copy_cap,
        capacity=capacity,
        limit_reasons=reasons,
        note=(
            f"前 {actual_rounds} 轮为实绩登记，其余为按预计改写量模拟"
            if actual_rounds
            else "全部轮次按预计改写量模拟"
        ),
    )


def plan(
    pages: list[str],
    expected_dirty: list[list[str]],
    capacity: int,
    pre_copy_cap: int,
    stop_copy_cap: int,
) -> PlanResult:
    """初始预复制规划：逐轮模拟全部预计轮次并给出切换建议。"""
    validate_config(pages, expected_dirty, capacity, pre_copy_cap, stop_copy_cap)
    pending = list(pages)
    cumulative = 0
    rounds: list[RoundView] = []
    for idx, dirty in enumerate(expected_dirty, start=1):
        view, pending, cumulative = _simulate_round(
            pending, dirty, capacity, cumulative, idx, is_actual=False
        )
        rounds.append(view)
    return _build_result(rounds, capacity, pre_copy_cap, stop_copy_cap)


def replay_and_replan(
    pages: list[str],
    expected_dirty: list[list[str]],
    capacity: int,
    pre_copy_cap: int,
    stop_copy_cap: int,
    actuals: list[dict],
) -> PlanResult:
    """按实绩回放已发生轮次，再对剩余轮次模拟并重排切换建议。

    actuals 元素: {"round": int, "transferred_pages": [...], "dirty_pages": [...]}
    必须按轮次 1..N 连续登记。
    """
    validate_config(pages, expected_dirty, capacity, pre_copy_cap, stop_copy_cap)
    known = set(pages)
    if not actuals:
        raise DrillValidationError("没有可用于重排的实绩轮次")

    expected_numbers = sorted(int(a["round"]) for a in actuals)
    if expected_numbers != list(range(1, len(actuals) + 1)):
        raise DrillValidationError("实绩轮次必须从第 1 轮开始连续登记，不能缺号或重复")

    by_round = {int(a["round"]): a for a in actuals}
    max_rounds = len(expected_dirty)
    if len(actuals) > max_rounds:
        raise DrillValidationError(f"实绩轮次超过计划总轮次 {max_rounds}")

    pending = list(pages)
    cumulative = 0
    rounds: list[RoundView] = []

    for round_no in range(1, len(actuals) + 1):
        entry = by_round[round_no]
        transferred = _check_page_list(
            entry["transferred_pages"], known, f"第{round_no}轮实际传输页"
        )
        dirty = _check_page_list(
            entry["dirty_pages"], known, f"第{round_no}轮实际改写页"
        )
        not_pending = [p for p in transferred if p not in set(pending)]
        if not_pending:
            raise DrillValidationError(
                f"第{round_no}轮实际传输了不在待传队列中的页: {not_pending}"
            )
        # 计划传输严格取待传队列队首，实绩必须是队首前缀，保证 FIFO 可复现
        if transferred != pending[: len(transferred)]:
            raise DrillValidationError(
                f"第{round_no}轮实际传输页必须是待传队列队首的连续前缀，"
                f"当前待传队列: {pending}，实际传输: {transferred}"
            )
        if len(transferred) > capacity:
            raise DrillValidationError(
                f"第{round_no}轮实际传输 {len(transferred)} 页，"
                f"超过每轮可传页数上限 {capacity}（重传也占额度）"
            )
        view, pending, cumulative = _simulate_round(
            pending,
            dirty,
            capacity,
            cumulative,
            round_no,
            is_actual=True,
            transferred_override=transferred,
        )
        rounds.append(view)

    # 剩余轮次：沿用预计改写计划
    for round_no in range(len(actuals) + 1, max_rounds + 1):
        dirty = expected_dirty[round_no - 1]
        view, pending, cumulative = _simulate_round(
            pending, dirty, capacity, cumulative, round_no, is_actual=False
        )
        rounds.append(view)

    return _build_result(
        rounds,
        capacity,
        pre_copy_cap,
        stop_copy_cap,
        actual_rounds=len(actuals),
    )
