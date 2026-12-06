"""PCI 直通设备解绑 / 绑定 / 复位演练（本地模拟）。

演练把源宿主机上的 PCI 直通设备建模为“设备 + 所属总线 + 当前绑定”：

- 设备可登记为演练虚拟机（``drill-vm``）、其它虚拟机或空闲（未绑定）状态；
- 每台设备可标记“支持单独复位”（例如 FLR），总线复位则按登记时录入的
  ``bus_reset_affected`` 波及同一条总线上的设备；
- 每次复位前，**所有被波及设备都必须处于未绑定状态**；复位进行期间这些
  设备会被标记为 ``reset_in_progress``，任何绑定请求都会被拒绝；
- 可指定一台设备模拟故障，只要某次复位的波及集合包含它，该次复位即失败；
- 从演练虚拟机解绑的设备只有在**复位成功后**才允许重新绑定（重新分配）。

模块本身不依赖 FastAPI，便于直接做状态机测试；并发保护用每个宿主机
拓扑自带的 ``threading.RLock``，复位模拟等待期间不持锁，因此值班员在
复位窗口内发起的绑定请求会立刻得到 409，而不是被阻塞。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

DRILL_VM = "drill-vm"

RESET_TYPE_DEVICE = "device"
RESET_TYPE_BUS = "bus"

RESET_SUCCEEDED = "succeeded"
RESET_FAILED = "failed"

# 回执状态
RECEIPT_ALL_SUCCESS = "all_succeeded"
RECEIPT_PARTIAL_FAILURE = "partial_failure"
RECEIPT_ALL_FAILED = "all_failed"

REASON_TEXT = {
    "duplicate_device_id": "设备号重复",
    "empty_device_list": "至少需要录入一台设备",
    "invalid_bus_reset_scope": "总线复位波及清单不合法",
    "multiple_fault_devices": "最多只能指定一台模拟故障设备",
    "empty_bound_to": "绑定目标不能为空字符串",
    "not_bound": "设备当前未绑定，无需解绑",
    "not_drill_vm_device": "只能解绑演练虚拟机绑定的设备",
    "already_bound": "设备已处于绑定状态，不能重复绑定",
    "reset_in_progress": "设备正在复位，操作结束前不能绑定",
    "reset_required": "从演练虚拟机解绑的设备必须先确认复位成功，才能重新分配",
    "unknown_device": "设备不在源宿主机清单中",
    "drill_vm_only": "只能选择演练虚拟机使用并已解绑的设备发起复位",
    "individual_reset_unsupported": "设备不支持单独复位，请改用总线复位",
    "affected_device_bound": "复位波及的设备中存在未解绑设备，本次复位未执行",
    "simulated_fault": "复位波及模拟故障设备，本次复位按失败处理",
    "invalid_reset_type": "复位类型必须是 device 或 bus",
}

REASON_STATUS = {
    "invalid_reset_type": 422,

    "duplicate_device_id": 400,
    "empty_device_list": 400,
    "invalid_bus_reset_scope": 400,
    "multiple_fault_devices": 400,
    "empty_bound_to": 422,
    "not_bound": 409,
    "not_drill_vm_device": 409,
    "already_bound": 409,
    "reset_in_progress": 409,
    "reset_required": 409,
}


class PassthroughError(ValueError):
    """宿主机设备状态机中的请求级错误。"""

    def __init__(self, code: str, message: str | None = None, status_code: int | None = None, devices: list[str] | None = None):
        self.code = code
        self.status_code = status_code or REASON_STATUS.get(code, 400)
        self.devices = devices or []
        super().__init__(message or REASON_TEXT[code])


@dataclass
class DeviceState:
    device_id: str
    bus_id: str
    bound_to: str | None
    individually_resettable: bool
    bus_reset_affected: list[str]
    used_by_drill_vm: bool
    simulate_fault: bool = False
    reset_status: str | None = None
    reset_in_progress: bool = False
    last_reset_receipt_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "bus_id": self.bus_id,
            "bound_to": self.bound_to,
            "individually_resettable": self.individually_resettable,
            "bus_reset_affected": list(self.bus_reset_affected),
            "used_by_drill_vm": self.used_by_drill_vm,
            "simulate_fault": self.simulate_fault,
            "reset_status": self.reset_status,
            "reset_in_progress": self.reset_in_progress,
            "last_reset_receipt_id": self.last_reset_receipt_id,
        }


@dataclass
class ResetReason:
    code: str
    message: str
    devices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "devices": list(self.devices)}


@dataclass
class ResetOperationResult:
    sequence: int
    requested_device: str
    reset_type: str
    status: str  # success / failed
    reset_attempted: bool
    affected_devices: list[str]
    reasons: list[ResetReason] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "sequence": self.sequence,
            "requested_device": self.requested_device,
            "reset_type": self.reset_type,
            "status": self.status,
            "reset_attempted": self.reset_attempted,
            "affected_devices": list(self.affected_devices),
            "reasons": [r.to_dict() for r in self.reasons],
        }


@dataclass
class NotResetDevice:
    device_id: str
    reasons: list[ResetReason]

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "reasons": [r.to_dict() for r in self.reasons],
        }


@dataclass
class ResetReceipt:
    receipt_id: str
    drill_id: str
    status: str
    simulated_fault_device: str | None
    operations: list[ResetOperationResult]
    affected_devices: list[str]
    not_reset: list[NotResetDevice]

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "drill_id": self.drill_id,
            "status": self.status,
            "simulated_fault_device": self.simulated_fault_device,
            "operations": [op.to_dict() for op in self.operations],
            "affected_devices": list(self.affected_devices),
            "not_reset": [item.to_dict() for item in self.not_reset],
        }


def _reason(code: str, devices: list[str] | None = None, message: str | None = None) -> ResetReason:
    return ResetReason(code=code, message=message or REASON_TEXT[code], devices=devices or [])


class HostTopology:
    """源宿主机设备清单及其绑定/复位状态。"""

    def __init__(self, devices: dict[str, DeviceState], fault_device_id: str | None):
        self.devices = devices
        self.fault_device_id = fault_device_id
        self.lock = threading.RLock()

    # ---------- 录入 ----------

    @classmethod
    def from_specs(cls, specs: list[dict]) -> "HostTopology":
        if not specs:
            raise PassthroughError("empty_device_list")

        ids = [str(spec["device_id"]) for spec in specs]
        if len(ids) != len(set(ids)):
            raise PassthroughError("duplicate_device_id")

        bus_members: dict[str, list[str]] = {}
        for spec in specs:
            bus_members.setdefault(str(spec["bus_id"]), []).append(str(spec["device_id"]))

        fault_devices = [str(spec["device_id"]) for spec in specs if spec.get("simulate_fault")]
        if len(fault_devices) > 1:
            raise PassthroughError(
                "multiple_fault_devices",
                "最多只能指定一台模拟故障设备，收到: " + ", ".join(fault_devices),
            )

        devices: dict[str, DeviceState] = {}
        for spec in specs:
            device_id = str(spec["device_id"])
            bus_id = str(spec["bus_id"])
            bound_to = spec.get("bound_to")
            if bound_to == "":
                raise PassthroughError("empty_bound_to")
            if bound_to is not None:
                bound_to = str(bound_to)

            scope = spec.get("bus_reset_affected")
            if scope is None:
                scope = list(bus_members[bus_id])
            scope = [str(item) for item in scope]
            if not scope or device_id not in scope:
                raise PassthroughError(
                    "invalid_bus_reset_scope",
                    f"设备 {device_id} 的总线复位波及清单必须包含自身",
                )
            unknown = [item for item in scope if item not in ids]
            if unknown:
                raise PassthroughError(
                    "invalid_bus_reset_scope",
                    f"设备 {device_id} 的总线复位波及清单包含未登记设备: {unknown}",
                )
            wrong_bus = [item for item in scope if item not in bus_members[bus_id]]
            if wrong_bus:
                raise PassthroughError(
                    "invalid_bus_reset_scope",
                    f"设备 {device_id} 的总线复位波及清单包含其它总线设备: {wrong_bus}",
                )

            devices[device_id] = DeviceState(
                device_id=device_id,
                bus_id=bus_id,
                bound_to=bound_to,
                individually_resettable=bool(spec.get("individually_resettable", False)),
                bus_reset_affected=scope,
                used_by_drill_vm=bound_to == DRILL_VM,
                simulate_fault=bool(spec.get("simulate_fault", False)),
            )

        return cls(devices, fault_device_id=fault_devices[0] if fault_devices else None)

    # ---------- 查询 ----------

    def get_device(self, device_id: str) -> DeviceState:
        device = self.devices.get(device_id)
        if device is None:
            raise PassthroughError("unknown_device", f"设备 {device_id} 不在源宿主机清单中", 404)
        return device

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [device.to_dict() for device in self.devices.values()]

    def summary(self) -> dict:
        with self.lock:
            items = list(self.devices.values())
            return {
                "total": len(items),
                "bound_to_drill_vm": sum(1 for d in items if d.bound_to == DRILL_VM),
                "unbound_from_drill_vm": sum(
                    1 for d in items if d.used_by_drill_vm and d.bound_to is None
                ),
                "reset_succeeded": sum(1 for d in items if d.reset_status == RESET_SUCCEEDED),
                "reset_failed": sum(1 for d in items if d.reset_status == RESET_FAILED),
                "reset_in_progress": sum(1 for d in items if d.reset_in_progress),
            }

    # ---------- 解绑 / 绑定 ----------

    def unbind(self, device_id: str) -> DeviceState:
        """解绑演练虚拟机使用的设备；解绑后必须复位成功才能重新绑定。"""
        with self.lock:
            device = self.get_device(device_id)
            if device.reset_in_progress:
                raise PassthroughError("reset_in_progress")
            if device.bound_to is None:
                raise PassthroughError("not_bound")
            if device.bound_to != DRILL_VM or not device.used_by_drill_vm:
                raise PassthroughError("not_drill_vm_device")
            device.bound_to = None
            # 新一次解绑需要新的成功复位回执，旧的复位结果不再生效
            device.reset_status = None
            device.last_reset_receipt_id = None
            return device

    def unbind_batch(self, device_ids: list[str]) -> list[DeviceState]:
        """批量解绑演练虚拟机设备。

        先整体检查每台设备是否可解绑，全部通过后再一次性生效——避免中途
        失败时出现“前面已解绑、后面没解绑”的半完成状态。
        """
        if not device_ids:
            raise PassthroughError("empty_device_list", "至少需要一台待解绑设备")
        if len(device_ids) != len(set(device_ids)):
            raise PassthroughError("duplicate_device_id", "解绑清单中存在重复设备号")
        with self.lock:
            devices = [self.get_device(device_id) for device_id in device_ids]
            for device in devices:
                if device.reset_in_progress:
                    raise PassthroughError("reset_in_progress", devices=[device.device_id])
                if device.bound_to is None:
                    raise PassthroughError("not_bound", devices=[device.device_id])
                if device.bound_to != DRILL_VM or not device.used_by_drill_vm:
                    raise PassthroughError("not_drill_vm_device", devices=[device.device_id])
            for device in devices:
                device.bound_to = None
                device.reset_status = None
                device.last_reset_receipt_id = None
            return devices

    def bind(self, device_id: str, bound_to: str) -> DeviceState:
        """把设备重新分配给某个使用方；演练虚拟机解绑的设备必须先复位成功。"""
        if not bound_to or not bound_to.strip():
            raise PassthroughError("empty_bound_to", "绑定目标不能为空字符串", 422)
        with self.lock:
            device = self.get_device(device_id)
            if device.reset_in_progress:
                raise PassthroughError("reset_in_progress")
            if device.bound_to is not None:
                raise PassthroughError("already_bound")
            if device.used_by_drill_vm and device.reset_status != RESET_SUCCEEDED:
                raise PassthroughError("reset_required")
            device.bound_to = bound_to.strip()
            return device

    # ---------- 复位 ----------

    def reset(
        self,
        drill_id: str,
        receipt_id: str,
        operations: list[dict],
        simulate_reset_ms: int = 0,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> ResetReceipt:
        """逐项执行复位并生成回执。

        ``operations`` 元素: ``{"device_id": str, "reset_type": "device"|"bus"}``。
        每项复位独立判定：一项失败不会中断后续项，便于演示部分失败后的重新分配。
        所有波及设备必须在复位开始时未绑定；复位期间标记 ``reset_in_progress``，
        绑定接口据此拒绝请求。
        """
        if not operations:
            raise PassthroughError("empty_device_list", "至少需要一项复位操作")

        results: list[ResetOperationResult] = []
        affected_union: list[str] = []
        not_reset_reasons: dict[str, list[ResetReason]] = {}

        for sequence, op in enumerate(operations, start=1):
            requested = str(op["device_id"])
            reset_type = str(op["reset_type"])
            result = self._reset_one(
                sequence=sequence,
                requested=requested,
                reset_type=reset_type,
                receipt_id=receipt_id,
                simulate_reset_ms=simulate_reset_ms,
                sleeper=sleeper,
            )
            results.append(result)
            for device_id in result.affected_devices:
                if device_id not in affected_union:
                    affected_union.append(device_id)
            if result.status != "success":
                # 未复位原因按“具体受影响的设备”归档：例如总线复位时只有
                # 仍被绑定的那台设备会被列入 not_reset，其余已解绑设备不受影响。
                for reason in result.reasons:
                    targets = reason.devices or result.affected_devices
                    for device_id in targets:
                        not_reset_reasons.setdefault(device_id, []).append(reason)

        success_count = sum(1 for item in results if item.status == "success")
        if success_count == len(results):
            receipt_status = RECEIPT_ALL_SUCCESS
        elif success_count == 0:
            receipt_status = RECEIPT_ALL_FAILED
        else:
            receipt_status = RECEIPT_PARTIAL_FAILURE

        return ResetReceipt(
            receipt_id=receipt_id,
            drill_id=drill_id,
            status=receipt_status,
            simulated_fault_device=self.fault_device_id,
            operations=results,
            affected_devices=affected_union,
            not_reset=[
                NotResetDevice(device_id=device_id, reasons=reasons)
                for device_id, reasons in not_reset_reasons.items()
            ],
        )

    def _reset_one(
        self,
        *,
        sequence: int,
        requested: str,
        reset_type: str,
        receipt_id: str,
        simulate_reset_ms: int,
        sleeper: Callable[[float], None],
    ) -> ResetOperationResult:
        with self.lock:
            device = self.devices.get(requested)
            if device is None:
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=[requested],
                    reasons=[_reason("unknown_device", [requested], f"设备 {requested} 不在源宿主机清单中")],
                )
            if not device.used_by_drill_vm:
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=[requested],
                    reasons=[_reason("drill_vm_only", [requested])],
                )

            if reset_type == RESET_TYPE_DEVICE:
                affected = [requested]
                if not device.individually_resettable:
                    return ResetOperationResult(
                        sequence=sequence,
                        requested_device=requested,
                        reset_type=reset_type,
                        status="failed",
                        reset_attempted=False,
                        affected_devices=affected,
                        reasons=[_reason("individual_reset_unsupported", affected)],
                    )
            elif reset_type == RESET_TYPE_BUS:
                affected = list(device.bus_reset_affected)
            else:  # 理论上由请求模型拦截，纯逻辑层仍给出可读回执
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=[requested],
                    reasons=[_reason("invalid_reset_type", [requested])],
                )

            if device.reset_in_progress:
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=affected,
                    reasons=[_reason("reset_in_progress", affected)],
                )

            bound = [
                item for item in affected
                if self.devices[item].bound_to is not None
            ]
            if bound:
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=affected,
                    reasons=[_reason("affected_device_bound", bound)],
                )

            busy = [item for item in affected if self.devices[item].reset_in_progress]
            if busy:
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="failed",
                    reset_attempted=False,
                    affected_devices=affected,
                    reasons=[_reason("reset_in_progress", busy)],
                )

            # 进入复位窗口：所有波及设备置为“复位中”，此后的绑定请求会被拒绝。
            for item in affected:
                self.devices[item].reset_in_progress = True

        try:
            # 模拟硬件复位耗时；不持锁，保证并发绑定请求能及时收到 409。
            if simulate_reset_ms > 0:
                sleeper(simulate_reset_ms / 1000.0)

            with self.lock:
                if self.fault_device_id is not None and self.fault_device_id in affected:
                    # 波及模拟故障设备 -> 整项复位按失败处理
                    for item in affected:
                        dev = self.devices[item]
                        dev.reset_status = RESET_FAILED
                        dev.last_reset_receipt_id = receipt_id
                    return ResetOperationResult(
                        sequence=sequence,
                        requested_device=requested,
                        reset_type=reset_type,
                        status="failed",
                        reset_attempted=True,
                        affected_devices=affected,
                        reasons=[
                            _reason(
                                "simulated_fault",
                                affected,
                                f"复位波及模拟故障设备 {self.fault_device_id}，整项按失败处理",
                            )
                        ],
                    )

                for item in affected:
                    dev = self.devices[item]
                    dev.reset_status = RESET_SUCCEEDED
                    dev.last_reset_receipt_id = receipt_id
                return ResetOperationResult(
                    sequence=sequence,
                    requested_device=requested,
                    reset_type=reset_type,
                    status="success",
                    reset_attempted=True,
                    affected_devices=affected,
                    reasons=[],
                )
        finally:
            with self.lock:
                for item in affected:
                    self.devices[item].reset_in_progress = False
