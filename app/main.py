"""FastAPI 预复制演练服务。

接口一览（/docs 可交互演示）：
- POST /drills               创建演练并给出初始切换建议
- GET  /drills               列出全部演练
- GET  /drills/{id}          查看单个演练（含逐轮视图与切换建议）
- POST /drills/{id}/rounds   登记一轮实际传输/改写页并立即重排
- POST /drills/{id}/commit   确认按当前建议执行停机切换
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .engine import (
    LIMIT_TEXT,
    DrillValidationError,
    PlanResult,
    RoundView,
    plan,
    replay_and_replan,
)

app = FastAPI(
    title="虚拟机预复制停机切换演练",
    version="1.0.0",
    description=(
        "录入内存页、每轮预计改写页和每轮可传页数，设定预复制总量与停机补传"
        "页数上限，逐轮输出切换建议、各轮传输页、预复制用量与停机待补页。"
        "当轮改写过的页即使传过也回到待传队列；重传同样占用额度。"
    ),
)


# ---------- 请求模型 ----------


class DrillCreate(BaseModel):
    name: str = Field(default="未命名演练", description="演练名称")
    pages: list[str] = Field(
        ...,
        min_length=1,
        description="全部内存页页号，例如 [P1, P2, P3, P4, P5]",
    )
    expected_dirty_pages: list[list[str]] = Field(
        ...,
        min_length=1,
        description="每轮预计改写的页（外层长度即演练总轮数）",
    )
    capacity_per_round: int = Field(..., ge=1, description="每轮可传页数上限")
    pre_copy_page_cap: int = Field(..., ge=1, description="预复制总量页数上限（含重传）")
    stop_copy_page_cap: int = Field(..., ge=0, description="停机补传量页数上限")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "宿主机检修演练",
                    "pages": ["P1", "P2", "P3", "P4", "P5"],
                    "expected_dirty_pages": [
                        ["P1", "P2"],
                        ["P3", "P4"],
                        ["P2"],
                        ["P1"],
                    ],
                    "capacity_per_round": 3,
                    "pre_copy_page_cap": 14,
                    "stop_copy_page_cap": 1,
                }
            ]
        }
    }


class ActualRound(BaseModel):
    round: int = Field(..., ge=1, description="实绩轮次，从 1 开始连续登记")
    transferred_pages: list[str] = Field(
        ..., description="本轮实际传输的页（含重传，按传输顺序）"
    )
    dirty_pages: list[str] = Field(..., description="本轮实际改写的页")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "round": 1,
                    "transferred_pages": ["P1", "P2", "P3"],
                    "dirty_pages": ["P1", "P2"],
                }
            ]
        }
    }


# ---------- 响应模型 ----------


class RoundOut(BaseModel):
    round: int
    is_actual: bool
    pending_before: list[str]
    dirty_pages: list[str]
    transferred_pages: list[str]
    capacity_capped: bool
    pending_after: list[str]
    stop_copy_pages: list[str]
    stop_copy_count: int
    cumulative_transferred: int


class PlanOut(BaseModel):
    feasible: bool
    switch_after_round: int | None
    pre_copy_used: int
    pre_copy_cap: int
    stop_copy_cap: int
    capacity_per_round: int
    limit_reasons: list[dict[str, str]]
    note: str
    rounds: list[RoundOut]


class DrillOut(BaseModel):
    id: str
    name: str
    status: Literal["planned", "active", "committed", "withdrawn"]
    actual_round_count: int
    config: DrillCreate
    latest_plan: PlanOut


# ---------- 内存存储 ----------


class _Store:
    def __init__(self) -> None:
        self._items: dict[str, dict] = {}

    def add(self, drill: dict) -> None:
        self._items[drill["id"]] = drill

    def get(self, drill_id: str) -> dict:
        if drill_id not in self._items:
            raise HTTPException(status_code=404, detail=f"演练 {drill_id} 不存在")
        return self._items[drill_id]

    def list(self) -> list[dict]:
        return list(self._items.values())


STORE = _Store()


def _serialize_plan(result: PlanResult, config: DrillCreate) -> PlanOut:
    rounds: list[RoundOut] = []
    view: RoundView
    for view in result.rounds:
        rounds.append(
            RoundOut(
                round=view.round,
                is_actual=view.is_actual,
                pending_before=view.pending_before,
                dirty_pages=view.dirty_pages,
                transferred_pages=view.transferred_pages,
                capacity_capped=view.capacity_capped,
                pending_after=view.pending_after,
                stop_copy_pages=view.stop_copy_pages,
                stop_copy_count=view.stop_copy_count,
                cumulative_transferred=view.cumulative_transferred,
            )
        )
    return PlanOut(
        feasible=result.feasible,
        switch_after_round=result.switch_after_round,
        pre_copy_used=result.pre_copy_used,
        pre_copy_cap=result.pre_copy_cap,
        stop_copy_cap=result.stop_copy_cap,
        capacity_per_round=result.capacity,
        limit_reasons=[
            {"code": code, "message": LIMIT_TEXT[code]} for code in result.limit_reasons
        ],
        note=result.note,
        rounds=rounds,
    )


def _run_initial(config: DrillCreate) -> PlanResult:
    try:
        result = plan(
            pages=config.pages,
            expected_dirty=config.expected_dirty_pages,
            capacity=config.capacity_per_round,
            pre_copy_cap=config.pre_copy_page_cap,
            stop_copy_cap=config.stop_copy_page_cap,
        )
    except DrillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


def _serialize_drill(drill: dict) -> DrillOut:
    return DrillOut(
        id=drill["id"],
        name=drill["name"],
        status=drill["status"],
        actual_round_count=len(drill["actuals"]),
        config=drill["config"],
        latest_plan=_serialize_plan(drill["latest_plan"], drill["config"]),
    )


# ---------- 路由 ----------


@app.post("/drills", response_model=DrillOut, status_code=201, tags=["演练"])
def create_drill(config: DrillCreate) -> DrillOut:
    """创建演练：录入页/预计改写/可传页数与两个上限，返回初始切换建议。"""
    result = _run_initial(config)
    drill = {
        "id": uuid.uuid4().hex[:12],
        "name": config.name,
        "status": "planned" if result.feasible else "withdrawn",
        "config": config,
        "actuals": [],
        "latest_plan": result,
    }
    STORE.add(drill)
    return _serialize_drill(drill)


@app.get("/drills", response_model=list[DrillOut], tags=["演练"])
def list_drills() -> list[DrillOut]:
    """列出全部演练及其最新规划。"""
    return [_serialize_drill(d) for d in STORE.list()]


@app.get("/drills/{drill_id}", response_model=DrillOut, tags=["演练"])
def get_drill(drill_id: str) -> DrillOut:
    """查看单个演练的逐轮视图、用量与切换建议。"""
    return _serialize_drill(STORE.get(drill_id))


@app.post("/drills/{drill_id}/rounds", response_model=DrillOut, tags=["实绩登记与重排"])
def register_actual_round(drill_id: str, entry: ActualRound) -> DrillOut:
    """登记一轮实际传输/改写页，按实绩回放并从剩余轮次重排切换建议。

    - 实际传输页数超过每轮可传页数将被拒绝（重传也占额度）。
    - 若重排后排不出可行轮次，切换建议被撤下（status=withdrawn）并返回受限原因。
    """
    drill = STORE.get(drill_id)
    if drill["status"] == "committed":
        raise HTTPException(status_code=409, detail="演练已确认切换，不能再登记实绩")

    if entry.round != len(drill["actuals"]) + 1:
        raise HTTPException(
            status_code=400,
            detail=(
                f"下一个应登记第 {len(drill['actuals']) + 1} 轮，"
                f"收到第 {entry.round} 轮（必须连续登记，不能缺号或重复）"
            ),
        )

    actuals = drill["actuals"] + [entry.model_dump()]
    config: DrillCreate = drill["config"]
    try:
        result = replay_and_replan(
            pages=config.pages,
            expected_dirty=config.expected_dirty_pages,
            capacity=config.capacity_per_round,
            pre_copy_cap=config.pre_copy_page_cap,
            stop_copy_cap=config.stop_copy_page_cap,
            actuals=actuals,
        )
    except DrillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    drill["actuals"] = actuals
    drill["latest_plan"] = result
    drill["status"] = (
        "committed" if drill["status"] == "committed"
        else ("active" if result.feasible else "withdrawn")
    )
    return _serialize_drill(drill)


@app.post("/drills/{drill_id}/commit", response_model=DrillOut, tags=["实绩登记与重排"])
def commit_switch(drill_id: str) -> DrillOut:
    """确认按当前最新建议执行停机切换（仅当存在可行建议时）。"""
    drill = STORE.get(drill_id)
    plan_result: PlanResult = drill["latest_plan"]
    if not plan_result.feasible:
        raise HTTPException(
            status_code=409,
            detail="当前没有可行切换建议，无法确认切换；请查看 limit_reasons",
        )
    drill["status"] = "committed"
    return _serialize_drill(drill)


@app.get("/", tags=["健康检查"])
def root() -> dict:
    return {"service": "pre-copy-drill", "docs": "/docs"}
