"""PCI 直通设备解绑/绑定/复位演练的状态机测试。

覆盖需求逐条：
1. 录入设备、绑定、单独复位能力与总线复位波及范围；
2. 解绑演练虚拟机设备，未复位成功不得重新分配；
3. 复位波及的设备必须全部解绑，否则整项不执行；
4. 指定一台模拟故障设备，波及它的复位按失败处理（含总线复位）；
5. 复位窗口内绑定同总线空闲设备被拒绝（并发自测）；
6. 部分失败后，成功设备可重新分配、失败设备仍被拦截；
7. 回执列出操作、波及设备与未复位原因；
8. 请求校验（重复设备、波及范围非法、多台故障设备等）。
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.passthrough import (
    DRILL_VM,
    HostTopology,
    PassthroughError,
    ResetReceipt,
)

client = TestClient(app)


# ---------- 设备清单夹具 ----------
# 总线 3b：3 台演练虚拟机设备（0.0/0.1 可单独复位，0.2 空闲但同总线）
# 总线 5e：2 台演练虚拟机设备（0.0 不支持单独复位，只能总线复位）


def device_specs(fault: str | None = None) -> list[dict]:
    specs = [
        {
            "device_id": "0000:3b:00.0",
            "bus_id": "0000:3b",
            "bound_to": DRILL_VM,
            "individually_resettable": True,
            "bus_reset_affected": ["0000:3b:00.0", "0000:3b:00.1", "0000:3b:00.2"],
        },
        {
            "device_id": "0000:3b:00.1",
            "bus_id": "0000:3b",
            "bound_to": DRILL_VM,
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
            "bound_to": DRILL_VM,
            "individually_resettable": False,
        },
        {
            "device_id": "0000:5e:00.1",
            "bus_id": "0000:5e",
            "bound_to": DRILL_VM,
            "individually_resettable": True,
        },
    ]
    if fault:
        for spec in specs:
            if spec["device_id"] == fault:
                spec["simulate_fault"] = True
    return specs


def make_drill(*, fault: str | None = None, reset_ms: int = 0) -> dict:
    payload = {
        "name": "PCI 复位演练",
        "pages": ["P1", "P2"],
        "expected_dirty_pages": [["P1"]],
        "capacity_per_round": 2,
        "pre_copy_page_cap": 4,
        "stop_copy_page_cap": 1,
        "passthrough_devices": device_specs(fault),
        "simulate_reset_ms": reset_ms,
    }
    resp = client.post("/drills", json=payload)
    assert resp.status_code == 201, resp.text
    drill = resp.json()
    # 复位要求演练已确认切换（虚拟机已切走）
    resp = client.post(f"/drills/{drill['id']}/commit")
    assert resp.status_code == 200, resp.text
    return drill


def topology(fault: str | None = None) -> HostTopology:
    return HostTopology.from_specs(device_specs(fault))


def devices_by_id(payload: dict) -> dict:
    return {d["device_id"]: d for d in payload["devices"]}


# ---------- 录入与校验 ----------


def test_create_records_devices_and_scope():
    drill = make_drill()
    passthrough = drill["passthrough"]
    devices = devices_by_id(passthrough)
    assert devices["0000:3b:00.0"]["bus_id"] == "0000:3b"
    assert devices["0000:3b:00.0"]["bound_to"] == DRILL_VM
    assert devices["0000:3b:00.0"]["individually_resettable"] is True
    # 省略 bus_reset_affected 时默认同总线全部设备
    assert devices["0000:3b:00.1"]["bus_reset_affected"] == [
        "0000:3b:00.0",
        "0000:3b:00.1",
        "0000:3b:00.2",
    ]
    assert passthrough["simulated_fault_device"] is None
    assert passthrough["summary"]["bound_to_drill_vm"] == 4


@pytest.mark.parametrize(
    "mutate, expected_code",
    [
        (lambda s: s.append(dict(s[0])), "duplicate_device_id"),
        (
            lambda s: s[0].__setitem__("bus_reset_affected", ["0000:3b:00.0", "0000:5e:00.0"]),
            "invalid_bus_reset_scope",
        ),
        (
            lambda s: s[0].__setitem__("bus_reset_affected", ["0000:3b:00.1"]),
            "invalid_bus_reset_scope",
        ),
        (
            lambda s: [s[0].__setitem__("simulate_fault", True), s[1].__setitem__("simulate_fault", True)],
            "multiple_fault_devices",
        ),
    ],
)
def test_create_validation_rejects(mutate, expected_code):
    specs = [dict(s) for s in device_specs()]
    mutate(specs)
    payload = {
        "pages": ["P1"],
        "expected_dirty_pages": [["P1"]],
        "capacity_per_round": 1,
        "pre_copy_page_cap": 1,
        "stop_copy_page_cap": 0,
        "passthrough_devices": specs,
    }
    resp = client.post("/drills", json=payload)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == expected_code


def test_drill_without_devices_has_null_passthrough():
    payload = {
        "pages": ["P1"],
        "expected_dirty_pages": [["P1"]],
        "capacity_per_round": 1,
        "pre_copy_page_cap": 1,
        "stop_copy_page_cap": 0,
    }
    resp = client.post("/drills", json=payload)
    assert resp.status_code == 201
    assert resp.json()["passthrough"] is None
    drill_id = resp.json()["id"]
    # 未录入设备的演练没有设备拓扑，设备接口统一返回 409
    resp = client.get(f"/drills/{drill_id}/passthrough")
    assert resp.status_code == 409


# ---------- 解绑 / 绑定 ----------


def test_unbind_then_bind_requires_successful_reset():
    drill = make_drill()
    drill_id = drill["id"]

    # 未解绑直接绑定已绑定的设备 -> 409
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.0", "bound_to": "replacement-vm"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "already_bound"

    # 解绑演练虚拟机设备
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:3b:00.0"}
    )
    assert resp.status_code == 200
    assert devices_by_id(resp.json())["0000:3b:00.0"]["bound_to"] is None

    # 未复位成功前重新分配 -> 409 reset_required
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.0", "bound_to": "replacement-vm"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "reset_required"

    # 单设备复位成功后可绑定
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    assert resp.status_code == 200
    receipt = resp.json()
    assert receipt["status"] == "all_succeeded"
    assert receipt["operations"][0]["affected_devices"] == ["0000:3b:00.0"]
    assert receipt["not_reset"] == []

    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.0", "bound_to": "replacement-vm"},
    )
    assert resp.status_code == 200
    assert devices_by_id(resp.json())["0000:3b:00.0"]["bound_to"] == "replacement-vm"


def test_unbind_rejects_non_drill_vm_and_unbound():
    drill = make_drill()
    drill_id = drill["id"]
    # 空闲设备不能“解绑”
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:3b:00.2"}
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "not_bound"
    # 未知设备 404
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:99:00.0"}
    )
    assert resp.status_code == 404


def test_bus_reset_requires_all_affected_unbound():
    drill = make_drill()
    drill_id = drill["id"]
    # 先解绑 3b 的两台演练设备；同总线的 0.2 本来就空闲
    for dev in ("0000:3b:00.0", "0000:3b:00.1"):
        resp = client.post(
            f"/drills/{drill_id}/passthrough/unbind", json={"device_id": dev}
        )
        assert resp.status_code == 200

    # 把 0.2 借给别的虚拟机，再发总线复位 -> 波及设备未解绑，整项不执行
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.2", "bound_to": "other-vm"},
    )
    assert resp.status_code == 200

    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "bus"}]},
    )
    assert resp.status_code == 200
    receipt = resp.json()
    assert receipt["status"] == "all_failed"
    op = receipt["operations"][0]
    assert op["reset_attempted"] is False
    assert op["affected_devices"] == ["0000:3b:00.0", "0000:3b:00.1", "0000:3b:00.2"]
    assert {r["code"] for r in op["reasons"]} == {"affected_device_bound"}
    assert receipt["not_reset"][0]["device_id"] == "0000:3b:00.2"


def test_individual_reset_unsupported_uses_bus_reset():
    drill = make_drill()
    drill_id = drill["id"]
    for dev in ("0000:5e:00.0", "0000:5e:00.1"):
        client.post(f"/drills/{drill_id}/passthrough/unbind", json={"device_id": dev})

    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:5e:00.0", "reset_type": "device"}]},
    )
    receipt = resp.json()
    assert receipt["operations"][0]["status"] == "failed"
    assert receipt["operations"][0]["reset_attempted"] is False
    assert {r["code"] for r in receipt["operations"][0]["reasons"]} == {
        "individual_reset_unsupported"
    }

    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:5e:00.0", "reset_type": "bus"}]},
    )
    receipt = resp.json()
    assert receipt["status"] == "all_succeeded"
    assert receipt["operations"][0]["affected_devices"] == ["0000:5e:00.0", "0000:5e:00.1"]
    # 总线复位成功后两台都可重新分配
    for dev in ("0000:5e:00.0", "0000:5e:00.1"):
        resp = client.post(
            f"/drills/{drill_id}/passthrough/bind",
            json={"device_id": dev, "bound_to": "replacement-vm"},
        )
        assert resp.status_code == 200, resp.text


# ---------- 模拟故障 / 部分失败 ----------


def test_simulated_fault_partial_failure_then_reallocate():
    drill = make_drill(fault="0000:5e:00.1", reset_ms=0)
    drill_id = drill["id"]
    # 解绑全部 4 台演练设备
    for dev in ("0000:3b:00.0", "0000:3b:00.1", "0000:5e:00.0", "0000:5e:00.1"):
        resp = client.post(f"/drills/{drill_id}/passthrough/unbind", json={"device_id": dev})
        assert resp.status_code == 200

    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={
            "operations": [
                {"device_id": "0000:3b:00.0", "reset_type": "device"},
                {"device_id": "0000:3b:00.1", "reset_type": "device"},
                {"device_id": "0000:5e:00.0", "reset_type": "bus"},
            ]
        },
    )
    assert resp.status_code == 200
    receipt = resp.json()
    assert receipt["status"] == "partial_failure"
    assert [op["status"] for op in receipt["operations"]] == [
        "success",
        "success",
        "failed",
    ]
    failed = receipt["operations"][2]
    assert failed["affected_devices"] == ["0000:5e:00.0", "0000:5e:00.1"]
    assert {r["code"] for r in failed["reasons"]} == {"simulated_fault"}
    # 回执的“未复位”列表只包含失败项波及的设备
    assert {item["device_id"] for item in receipt["not_reset"]} == {
        "0000:5e:00.0",
        "0000:5e:00.1",
    }
    # 各项波及设备并集
    assert receipt["affected_devices"] == [
        "0000:3b:00.0",
        "0000:3b:00.1",
        "0000:5e:00.0",
        "0000:5e:00.1",
    ]

    # 成功设备可重新分配
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.0", "bound_to": "replacement-vm"},
    )
    assert resp.status_code == 200
    # 失败设备仍被拦截
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:5e:00.0", "bound_to": "replacement-vm"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "reset_required"

    # 换一台不波及故障设备的复位（5e:00.0 只能总线复位，仍会波及故障设备）
    # -> 结果仍是失败；故障设备本身也必须解绑才能发起，检查拒绝路径
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:5e:00.0", "reset_type": "bus"}]},
    )
    again = resp.json()
    assert again["status"] == "all_failed"
    assert again["operations"][0]["reset_attempted"] is True  # 真执行了但硬件按失败
    assert {r["code"] for r in again["operations"][0]["reasons"]} == {"simulated_fault"}

    # 用同一台设备以单设备复位仍被拒绝（不支持单独复位），回执可读
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    # 3b:00.0 已重新绑定，复位前置条件要求已解绑 -> 未执行
    assert resp.json()["operations"][0]["status"] == "failed"


def test_fault_device_must_be_unbound_to_receive_its_own_reset():
    drill = make_drill(fault="0000:3b:00.1")
    drill_id = drill["id"]
    # 只解绑 3b:00.0，总线复位波及 00.1（仍在 drill-vm 绑定）-> 未执行而非故障失败
    client.post(f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:3b:00.0"})
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "bus"}]},
    )
    receipt = resp.json()
    assert receipt["operations"][0]["reset_attempted"] is False
    assert {r["code"] for r in receipt["operations"][0]["reasons"]} == {"affected_device_bound"}


def test_reset_requires_drill_vm_used_device():
    """未解绑（仍绑定在 drill-vm）的设备不能发起复位。"""
    drill = make_drill()
    drill_id = drill["id"]
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    receipt = resp.json()
    assert receipt["operations"][0]["status"] == "failed"
    # 设备仍绑定 -> affected_device_bound（复位波及未解绑设备）
    assert {r["code"] for r in receipt["operations"][0]["reasons"]} == {
        "affected_device_bound"
    }
    # 空闲且非演练设备的 3b:00.2 不能被选为复位对象
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.2", "reset_type": "device"}]},
    )
    receipt = resp.json()
    assert {r["code"] for r in receipt["operations"][0]["reasons"]} == {"drill_vm_only"}


# ---------- 复位窗口内并发绑定 ----------


def test_bind_rejected_while_reset_in_progress():
    """复位进行中（不持锁等待模拟耗时）绑定同总线空闲设备 -> 409 reset_in_progress。"""
    topo = topology()
    for dev in ("0000:3b:00.0", "0000:3b:00.1"):
        topo.unbind(dev)

    started = threading.Event()
    proceed = threading.Event()

    def sleeper(_seconds: float) -> None:
        started.set()
        # 阻塞复位线程，主线程在此期间尝试绑定同总线空闲设备 0000:3b:00.2
        assert proceed.wait(timeout=5)

    receipt_holder: dict = {}

    def run_reset() -> None:
        receipt_holder["receipt"] = topo.reset(
            drill_id="d1",
            receipt_id="R-1",
            operations=[{"device_id": "0000:3b:00.0", "reset_type": "bus"}],
            simulate_reset_ms=1000,
            sleeper=sleeper,
        )

    worker = threading.Thread(target=run_reset)
    worker.start()
    assert started.wait(timeout=5)

    # 复位窗口：所有波及设备（含同总线空闲的 3b:00.2）都不可绑定
    with pytest.raises(PassthroughError) as excinfo:
        topo.bind("0000:3b:00.2", "replacement-vm")
    assert excinfo.value.code == "reset_in_progress"
    assert excinfo.value.status_code == 409
    assert topo.snapshot()[2]["reset_in_progress"] is True

    proceed.set()
    worker.join(timeout=5)
    receipt: ResetReceipt = receipt_holder["receipt"]
    assert receipt.status == "all_succeeded"
    # 窗口结束、复位成功后才允许绑定
    topo.bind("0000:3b:00.2", "replacement-vm")
    assert topo.get_device("0000:3b:00.2").bound_to == "replacement-vm"


def test_api_reset_in_progress_returns_409():
    """通过 HTTP 在复位窗口内发起绑定，响应为 409。"""
    drill = make_drill(reset_ms=400)
    drill_id = drill["id"]
    for dev in ("0000:3b:00.0", "0000:3b:00.1"):
        client.post(f"/drills/{drill_id}/passthrough/unbind", json={"device_id": dev})

    result: dict = {}

    def run_reset() -> None:
        result["resp"] = client.post(
            f"/drills/{drill_id}/passthrough/reset",
            json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "bus"}]},
        )

    worker = threading.Thread(target=run_reset)
    worker.start()
    # 等设备进入复位窗口
    deadline = time.time() + 3
    while time.time() < deadline:
        state = devices_by_id(
            client.get(f"/drills/{drill_id}/passthrough").json()
        )
        if state["0000:3b:00.2"]["reset_in_progress"]:
            break
        time.sleep(0.01)
    else:  # pragma: no cover
        pytest.fail("复位窗口未进入")

    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.2", "bound_to": "other-vm"},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "reset_in_progress"

    worker.join(timeout=5)
    assert result["resp"].json()["status"] == "all_succeeded"
    # 复位成功后同总线空闲设备可以正常绑定
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.2", "bound_to": "other-vm"},
    )
    assert resp.status_code == 200


# ---------- 回执 / 校验 ----------


def test_receipt_history_and_unknown_device():
    drill = make_drill()
    drill_id = drill["id"]
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:3b:00.0"}
    )
    client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    receipts = client.get(f"/drills/{drill_id}/receipts").json()
    assert len(receipts) == 1
    assert receipts[0]["receipt_id"] == devices_by_id(
        client.get(f"/drills/{drill_id}/passthrough").json()
    )["0000:3b:00.0"]["last_reset_receipt_id"]

    # 不存在的设备：回执中给 unknown_device，不抛 4xx，便于汇总
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:99:00.0", "reset_type": "device"}]},
    )
    assert resp.status_code == 200
    receipt = resp.json()
    assert receipt["status"] == "all_failed"
    assert {r["code"] for r in receipt["operations"][0]["reasons"]} == {"unknown_device"}


def test_batch_unbind_is_atomic():
    """批量解绑先整体校验：清单里混入空闲设备时一台都不解绑。"""
    drill = make_drill()
    drill_id = drill["id"]
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind",
        json={"device_ids": ["0000:3b:00.0", "0000:3b:00.2"]},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "not_bound"
    assert resp.json()["detail"]["devices"] == ["0000:3b:00.2"]
    # 校验失败后 00.0 仍保持绑定
    state = devices_by_id(client.get(f"/drills/{drill_id}/passthrough").json())
    assert state["0000:3b:00.0"]["bound_to"] == DRILL_VM

    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind",
        json={"device_ids": ["0000:3b:00.0", "0000:3b:00.1"]},
    )
    assert resp.status_code == 200
    state = devices_by_id(resp.json())
    assert state["0000:3b:00.0"]["bound_to"] is None
    assert state["0000:3b:00.1"]["bound_to"] is None


def test_reset_requires_committed_switch():
    """未确认停机切换前不允许发起设备复位。"""
    drill = make_drill()
    drill_id = drill["id"]
    # 直接新建演练（不 commit）验证 409
    payload = {
        "pages": ["P1"],
        "expected_dirty_pages": [["P1"]],
        "capacity_per_round": 1,
        "pre_copy_page_cap": 1,
        "stop_copy_page_cap": 1,
        "passthrough_devices": device_specs(),
        "simulate_reset_ms": 0,
    }
    pending = client.post("/drills", json=payload).json()
    resp = client.post(
        f"/drills/{pending['id']}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "switch_not_committed"
    # 已确认切换的演练可以发起（先解绑）
    client.post(f"/drills/{drill_id}/passthrough/unbind", json={"device_id": "0000:3b:00.0"})
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "device"}]},
    )
    assert resp.status_code == 200


def test_reset_request_validation():
    drill = make_drill()
    drill_id = drill["id"]
    # 空操作列表 -> 422（Pydantic min_length）
    resp = client.post(f"/drills/{drill_id}/passthrough/reset", json={"operations": []})
    assert resp.status_code == 422
    # 非法复位类型 -> 422
    resp = client.post(
        f"/drills/{drill_id}/passthrough/reset",
        json={"operations": [{"device_id": "0000:3b:00.0", "reset_type": "slot"}]},
    )
    assert resp.status_code == 422
    # 空绑定目标 -> 422
    resp = client.post(
        f"/drills/{drill_id}/passthrough/bind",
        json={"device_id": "0000:3b:00.2", "bound_to": ""},
    )
    assert resp.status_code == 422
    # 解绑请求既不给 device_id 也不给 device_ids -> 422
    resp = client.post(f"/drills/{drill_id}/passthrough/unbind", json={})
    assert resp.status_code == 422
    # 解绑清单重复 -> 422
    resp = client.post(
        f"/drills/{drill_id}/passthrough/unbind",
        json={"device_ids": ["0000:3b:00.0", "0000:3b:00.0"]},
    )
    assert resp.status_code == 422
