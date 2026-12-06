"""FastAPI 预复制演练服务。

接口一览（/docs 可交互演示）：
- POST /drills               创建演练并给出初始切换建议（可同时录入 PCI 直通设备）
- GET  /drills               列出全部演练
- GET  /drills/{id}          查看单个演练（含逐轮视图与切换建议）
- POST /drills/{id}/rounds   登记一轮实际传输/改写页并立即重排
- POST /drills/{id}/commit   确认按当前建议执行停机切换
- GET  /drills/{id}/passthrough          查看源宿主机设备、绑定与复位状态
- POST /drills/{id}/passthrough/unbind   解绑演练虚拟机使用的设备
- POST /drills/{id}/passthrough/bind     把设备重新分配到新使用方
- POST /drills/{id}/passthrough/reset    对已解绑设备发起单设备/总线复位
- GET  /drills/{id}/receipts             查看历史复位回执
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, model_validator

from .engine import (
    LIMIT_TEXT,
    DrillValidationError,
    PlanResult,
    RoundView,
    plan,
    replay_and_replan,
)
from .passthrough import (
    DRILL_VM,
    HostTopology,
    PassthroughError,
    ResetReceipt,
)

app = FastAPI(
    title="虚拟机预复制停机切换演练",
    version="1.1.0",
    description=(
        "录入内存页、每轮预计改写页和每轮可传页数，设定预复制总量与停机补传"
        "页数上限，逐轮输出切换建议、各轮传输页、预复制用量与停机待补页。"
        "当轮改写过的页即使传过也回到待传队列；重传同样占用额度。"
        "另提供 PCI 直通设备的本地模拟：录入源宿主机设备、绑定关系、"
        "单设备/总线复位波及范围，支持解绑、绑定与复位回执。"
    ),
)


# ---------- 请求模型 ----------


class PassthroughDeviceSpec(BaseModel):
    device_id: str = Field(..., description="PCI 设备号，例如 0000:3b:00.0")
    bus_id: str = Field(..., description="所属 PCI 总线，例如 0000:3b")
    bound_to: str | None = Field(
        default=None,
        description="当前绑定使用方；drill-vm 表示演练虚拟机，None 表示空闲",
    )
    individually_resettable: bool = Field(
        default=False, description="是否支持单设备复位（例如 FLR）"
    )
    bus_reset_affected: list[str] | None = Field(
        default=None,
        description="总线复位波及的设备；省略时默认同总线全部设备",
    )
    simulate_fault: bool = Field(
        default=False, description="模拟故障设备（整场演练最多一台）；波及它的复位按失败处理"
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "device_id": "0000:3b:00.0",
                    "bus_id": "0000:3b",
                    "bound_to": "drill-vm",
                    "individually_resettable": True,
                    "bus_reset_affected": ["0000:3b:00.0", "0000:3b:00.1"],
                }
            ]
        }
    }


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
    passthrough_devices: list[PassthroughDeviceSpec] = Field(
        default_factory=list,
        description="源宿主机 PCI 直通设备清单；留空则本演练不含直通设备复位",
    )
    simulate_reset_ms: int = Field(
        default=200,
        ge=0,
        le=5000,
        description="模拟每次硬件复位耗时（毫秒），仅用于演练节奏",
    )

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
                    "simulate_reset_ms": 200,
                    "passthrough_devices": [
                        {
                            "device_id": "0000:3b:00.0",
                            "bus_id": "0000:3b",
                            "bound_to": "drill-vm",
                            "individually_resettable": True,
                            "bus_reset_affected": [
                                "0000:3b:00.0",
                                "0000:3b:00.1",
                                "0000:3b:00.2",
                            ],
                        },
                        {
                            "device_id": "0000:3b:00.1",
                            "bus_id": "0000:3b",
                            "bound_to": "drill-vm",
                            "individually_resettable": True,
                        },
                        {
                            "device_id": "0000:3b:00.2",
                            "bus_id": "0000:3b",
                            "bound_to": None,
                            "individually_resettable": True,
                        },
                        {
                            "device_id": "0000:5e:00.0",
                            "bus_id": "0000:5e",
                            "bound_to": "drill-vm",
                            "individually_resettable": False,
                        },
                        {
                            "device_id": "0000:5e:00.1",
                            "bus_id": "0000:5e",
                            "bound_to": "drill-vm",
                            "individually_resettable": True,
                            "simulate_fault": True,
                        },
                    ],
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


class UnbindRequest(BaseModel):
    device_id: str | None = Field(
        default=None, description="要解绑的设备号；与 device_ids 二选一"
    )
    device_ids: list[str] | None = Field(
        default=None, description="批量解绑的设备号；与 device_id 二选一，任一失败则全部不生效"
    )

    @model_validator(mode="after")
    def _check_targets(self) -> "UnbindRequest":
        ids = list(self.device_ids or [])
        if self.device_id is not None:
            ids.append(self.device_id)
        if not ids:
            raise ValueError("device_id 与 device_ids 至少提供一个")
        if len(ids) != len(set(ids)):
            raise ValueError("解绑清单中存在重复设备号")
        return self

    model_config = {
        "json_schema_extra": {
            "examples": [{"device_id": "0000:3b:00.0"}]
        }
    }


class BindRequest(BaseModel):
    device_id: str = Field(..., description="要重新分配的设备号")
    bound_to: str = Field(..., min_length=1, description="新使用方；drill-vm 表示交还演练虚拟机")

    model_config = {
        "json_schema_extra": {
            "examples": [{"device_id": "0000:3b:00.0", "bound_to": "replacement-vm"}]
        }
    }


class ResetOperation(BaseModel):
    device_id: str = Field(..., description="发起复位的设备（须为演练虚拟机使用且已解绑）")
    reset_type: Literal["device", "bus"] = Field(
        ..., description="device=仅复位该设备；bus=总线复位，波及 bus_reset_affected"
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"device_id": "0000:3b:00.0", "reset_type": "device"},
                {"device_id": "0000:5e:00.0", "reset_type": "bus"},
            ]
        }
    }


class ResetRequest(BaseModel):
    operations: list[ResetOperation] = Field(
        ..., min_length=1, description="待执行的复位操作；逐项独立判定，不因一项失败而中断"
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "operations": [
                        {"device_id": "0000:3b:00.0", "reset_type": "device"},
                        {"device_id": "0000:5e:00.0", "reset_type": "bus"},
                    ]
                }
            ]
        }
    }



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


class DeviceStateOut(BaseModel):
    device_id: str
    bus_id: str
    bound_to: str | None
    individually_resettable: bool
    bus_reset_affected: list[str]
    used_by_drill_vm: bool
    simulate_fault: bool
    reset_status: Literal["succeeded", "failed"] | None
    reset_in_progress: bool
    last_reset_receipt_id: str | None


class PassthroughSummary(BaseModel):
    total: int = Field(description="设备总数")
    bound_to_drill_vm: int = Field(description="当前绑定在演练虚拟机的设备数")
    unbound_from_drill_vm: int = Field(description="演练虚拟机用过、当前已解绑的设备数")
    reset_succeeded: int = Field(description="最近一次复位结果为成功的设备数")
    reset_failed: int = Field(description="最近一次复位结果为失败的设备数")
    reset_in_progress: int = Field(description="正处于复位窗口的设备数")


class PassthroughOut(BaseModel):
    drill_id: str
    drill_vm: str
    simulated_fault_device: str | None
    simulated_fault_reason: str | None
    summary: PassthroughSummary
    devices: list[DeviceStateOut]


class ResetReasonOut(BaseModel):
    code: str
    message: str
    devices: list[str]


class ResetOperationOut(BaseModel):
    sequence: int
    requested_device: str
    reset_type: Literal["device", "bus"]
    status: Literal["success", "failed"]
    reset_attempted: bool
    affected_devices: list[str]
    reasons: list[ResetReasonOut]


class NotResetOut(BaseModel):
    device_id: str
    reasons: list[ResetReasonOut]


class ReceiptOut(BaseModel):
    receipt_id: str
    drill_id: str
    status: Literal["all_succeeded", "partial_failure", "all_failed"]
    simulated_fault_device: str | None
    affected_devices: list[str]
    not_reset: list[NotResetOut]
    operations: list[ResetOperationOut]


class DrillOut(BaseModel):
    id: str
    name: str
    status: Literal["planned", "active", "committed", "withdrawn"]
    actual_round_count: int
    config: DrillCreate
    latest_plan: PlanOut
    passthrough: PassthroughOut | None = Field(
        default=None, description="PCI 直通设备状态；创建时未录入设备则为 null"
    )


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


def _passthrough_out(drill: dict) -> PassthroughOut | None:
    topology: HostTopology | None = drill.get("topology")
    if topology is None:
        return None
    fault = topology.fault_device_id
    return PassthroughOut(
        drill_id=drill["id"],
        drill_vm=DRILL_VM,
        simulated_fault_device=fault,
        simulated_fault_reason=(
            f"演练指定模拟故障设备 {fault}：任何波及它的复位都会按失败处理"
            if fault
            else None
        ),
        summary=topology.summary(),
        devices=topology.snapshot(),
    )


def _serialize_drill(drill: dict) -> DrillOut:
    return DrillOut(
        id=drill["id"],
        name=drill["name"],
        status=drill["status"],
        actual_round_count=len(drill["actuals"]),
        config=drill["config"],
        latest_plan=_serialize_plan(drill["latest_plan"], drill["config"]),
        passthrough=_passthrough_out(drill),
    )


def _get_topology(drill: dict) -> HostTopology:
    topology: HostTopology | None = drill.get("topology")
    if topology is None:
        raise HTTPException(
            status_code=409, detail="该演练创建时未录入 PCI 直通设备，无设备可操作"
        )
    return topology


def _to_http(exc: PassthroughError) -> HTTPException:
    detail = {"code": exc.code, "message": str(exc)}
    if exc.devices:
        detail["devices"] = exc.devices
    return HTTPException(status_code=exc.status_code, detail=detail)


def _serialize_receipt(receipt: ResetReceipt) -> ReceiptOut:
    return ReceiptOut.model_validate(receipt.to_dict())


# ---------- 路由 ----------


@app.post("/drills", response_model=DrillOut, status_code=201, tags=["演练"])
def create_drill(config: DrillCreate) -> DrillOut:
    """创建演练：录入页/预计改写/可传页数与两个上限，返回初始切换建议。

    可同时录入源宿主机 PCI 直通设备；``simulate_fault`` 最多指定一台故障设备。
    """
    result = _run_initial(config)
    topology: HostTopology | None = None
    if config.passthrough_devices:
        try:
            topology = HostTopology.from_specs(
                [spec.model_dump() for spec in config.passthrough_devices]
            )
        except PassthroughError as exc:
            raise _to_http(exc) from exc
    drill = {
        "id": uuid.uuid4().hex[:12],
        "name": config.name,
        "status": "planned" if result.feasible else "withdrawn",
        "config": config,
        "actuals": [],
        "latest_plan": result,
        "topology": topology,
        "receipts": [],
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


@app.get(
    "/drills/{drill_id}/passthrough",
    response_model=PassthroughOut,
    tags=["PCI 直通设备"],
)
def get_passthrough(drill_id: str) -> PassthroughOut:
    """查看源宿主机全部直通设备：所属总线、绑定方、复位能力、波及范围与复位状态。"""
    drill = STORE.get(drill_id)
    _get_topology(drill)
    return _passthrough_out(drill)


@app.post(
    "/drills/{drill_id}/passthrough/unbind",
    response_model=PassthroughOut,
    tags=["PCI 直通设备"],
)
def unbind_device(drill_id: str, request: UnbindRequest) -> PassthroughOut:
    """从演练虚拟机解绑一台或多台设备。

    批量解绑先整体校验再一次性生效；解绑后必须复位成功才能重新绑定。
    """
    drill = STORE.get(drill_id)
    topology = _get_topology(drill)
    ids = ([request.device_id] if request.device_id is not None else []) + list(
        request.device_ids or []
    )
    try:
        topology.unbind_batch(ids)
    except PassthroughError as exc:
        raise _to_http(exc) from exc
    return _passthrough_out(drill)


@app.post(
    "/drills/{drill_id}/passthrough/bind",
    response_model=PassthroughOut,
    tags=["PCI 直通设备"],
)
def bind_device(drill_id: str, request: BindRequest) -> PassthroughOut:
    """把空闲设备重新分配给使用方。

    从演练虚拟机解绑的设备，只有在复位成功后才允许重新绑定；
    设备处于复位窗口（reset_in_progress）时一律拒绝。
    """
    drill = STORE.get(drill_id)
    topology = _get_topology(drill)
    try:
        topology.bind(request.device_id, request.bound_to)
    except PassthroughError as exc:
        raise _to_http(exc) from exc
    return _passthrough_out(drill)


@app.post(
    "/drills/{drill_id}/passthrough/reset",
    response_model=ReceiptOut,
    tags=["PCI 直通设备"],
)
def reset_devices(drill_id: str, request: ResetRequest) -> ReceiptOut:
    """对演练虚拟机使用且已解绑的设备发起复位，返回逐项回执。

    - 仅在 `POST /drills/{id}/commit` 确认切换后才可发起（演练已切走）。
    - 单设备复位只波及该设备；总线复位波及录入的 ``bus_reset_affected``。
    - 任一被波及设备未解绑，该项复位不执行。
    - 复位窗口内所有波及设备不可绑定（并发绑定请求返回 409）。
    - 波及模拟故障设备的复位按失败处理；其余项继续执行，便于观察部分失败。
    """
    drill = STORE.get(drill_id)
    if drill["status"] != "committed":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "switch_not_committed",
                "message": "请先确认停机切换（POST /drills/{id}/commit），再发起设备复位",
            },
        )
    topology = _get_topology(drill)
    operations = [op.model_dump() for op in request.operations]
    receipt_id = "R-" + uuid.uuid4().hex[:10]
    receipt = topology.reset(
        drill_id=drill_id,
        receipt_id=receipt_id,
        operations=operations,
        simulate_reset_ms=drill["config"].simulate_reset_ms,
    )
    drill["receipts"].append(receipt)
    return _serialize_receipt(receipt)


@app.get(
    "/drills/{drill_id}/receipts",
    response_model=list[ReceiptOut],
    tags=["PCI 直通设备"],
)
def list_receipts(drill_id: str) -> list[ReceiptOut]:
    """列出该演练全部复位回执。"""
    drill = STORE.get(drill_id)
    return [_serialize_receipt(receipt) for receipt in drill["receipts"]]


@app.get("/", tags=["健康检查"])
def root() -> dict:
    return {"service": "pre-copy-drill", "docs": "/docs"}
