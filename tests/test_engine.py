"""核心算法单元测试 + FastAPI 端到端自测。

覆盖：
1. 初始规划即可切换的完整逐轮结果；
2. 初始可行、登记实绩后无解，切换建议被撤下并给出受限原因
   （收敛性/停机上限、预复制额度两种无解路径）；
3. “当轮改写过的页，传过也算待传”与重传占额度；
4. 预复制上限、连续登记等校验；
5. API 全流程（创建 -> 登记 -> 重排 -> 确认/拒绝确认）。
"""

import pytest
from fastapi.testclient import TestClient

from app.engine import (
    LIMIT_NO_CONVERGENCE,
    LIMIT_PRE_COPY_CAP,
    LIMIT_STOP_COPY_CAP,
    DrillValidationError,
    plan,
    replay_and_replan,
)
from app.main import app

client = TestClient(app)

# ---------- 场景一：初始规划即可切换 ----------


def test_feasible_plan_round_by_round():
    result = plan(
        pages=["P1", "P2", "P3", "P4", "P5"],
        expected_dirty=[["P1", "P2"], ["P3", "P4"], ["P2"], ["P1"]],
        capacity=3,
        pre_copy_cap=14,
        stop_copy_cap=1,
    )
    r1, r2, r3, r4 = result.rounds

    # 第 1 轮：全量传前 3 页，P1/P2 当轮改写（传过也算待传）回到队尾
    assert r1.transferred_pages == ["P1", "P2", "P3"]
    assert r1.pending_after == ["P4", "P5", "P1", "P2"]
    assert r1.cumulative_transferred == 3
    assert r1.stop_copy_count == 4
    assert r1.capacity_capped is True

    # 第 2 轮：传 P4/P5/P1；P3/P4 改写——P3/P4 已传干净，重新入队
    assert r2.transferred_pages == ["P4", "P5", "P1"]
    assert r2.pending_after == ["P2", "P3", "P4"]
    assert r2.cumulative_transferred == 6

    # 第 3 轮：传 P2/P3/P4；P2 传过又被改写，回到队尾
    assert r3.transferred_pages == ["P2", "P3", "P4"]
    assert r3.pending_after == ["P2"]
    assert r3.cumulative_transferred == 9

    # 最早可行点：第 3 轮结束，停机补传 1 页，满足两个上限
    assert result.feasible is True
    assert result.switch_after_round == 3

    # 第 4 轮仍按计划模拟：传 P2；P1 已干净但被改写，作为新脏页入队
    assert r4.transferred_pages == ["P2"]
    assert r4.pending_after == ["P1"]
    assert r4.cumulative_transferred == 10  # 预复制用量含重传
    assert result.pre_copy_used == 10
    assert result.limit_reasons == []


def test_dirtied_page_even_if_sent_returns_to_pending():
    """单页当轮传输且当轮改写：必须回到待传队列，且用量照计。"""
    result = plan(
        pages=["P1"],
        expected_dirty=[["P1"], ["P1"]],
        capacity=1,
        pre_copy_cap=5,
        stop_copy_cap=0,
    )
    assert result.rounds[0].transferred_pages == ["P1"]
    assert result.rounds[0].pending_after == ["P1"]
    assert result.rounds[0].cumulative_transferred == 1
    assert result.rounds[1].cumulative_transferred == 2  # 重传占额度
    # 队列始终无法清空 -> 撤下建议，收敛性 + 停机上限两条原因
    assert result.feasible is False
    assert result.switch_after_round is None
    assert LIMIT_NO_CONVERGENCE in result.limit_reasons
    assert LIMIT_STOP_COPY_CAP in result.limit_reasons


def test_pre_copy_cap_breach_blocks_switch():
    """重传把累计用量顶过预复制上限：撤下建议并标明预复制额度限制。

    前两轮停机补传页数均不达标，第 3 轮累计 6 > 预复制上限 5，
    此后额度只增不减，切换建议被撤下，受限原因包含预复制额度。
    """
    result = plan(
        pages=["P1", "P2", "P3"],
        expected_dirty=[["P1", "P2", "P3"], ["P1", "P2", "P3"], ["P1"]],
        capacity=2,
        pre_copy_cap=5,
        stop_copy_cap=1,
    )
    assert result.pre_copy_used == 6
    assert result.feasible is False
    assert result.switch_after_round is None
    assert LIMIT_PRE_COPY_CAP in result.limit_reasons


# ---------- 场景二：初始可行，实传后无解 ----------


def test_infeasible_after_actuals_convergence():
    """初始第 3 轮可切换；实绩中干净页反复改脏，剩余轮次无法收敛。"""
    kwargs = dict(
        pages=["P1", "P2", "P3", "P4", "P5"],
        expected_dirty=[["P1", "P2"], ["P3", "P4"], ["P2"], ["P1"]],
        capacity=3,
        pre_copy_cap=14,
        stop_copy_cap=1,
    )
    initial = plan(**kwargs)
    assert initial.feasible is True
    assert initial.switch_after_round == 3

    # 实绩：连续三轮把当轮传输的页全部改脏，队列始终压不下去
    result = replay_and_replan(
        **kwargs,
        actuals=[
            {
                "round": 1,
                "transferred_pages": ["P1", "P2", "P3"],
                "dirty_pages": ["P1", "P2", "P3"],
            },
            {
                "round": 2,
                "transferred_pages": ["P4", "P5", "P1"],
                "dirty_pages": ["P4", "P5", "P1"],
            },
            {
                "round": 3,
                "transferred_pages": ["P2", "P3", "P4"],
                "dirty_pages": ["P2", "P3", "P4"],
            },
        ],
    )
    assert [r.is_actual for r in result.rounds] == [True, True, True, False]
    r1 = result.rounds[0]
    assert r1.pending_after == ["P4", "P5", "P1", "P2", "P3"]
    assert r1.cumulative_transferred == 3

    # 最后一轮（模拟）结束仍有 3 页待传，全程无可行轮次
    assert result.feasible is False
    assert result.switch_after_round is None
    assert result.rounds[-1].stop_copy_count == 3
    assert result.rounds[-1].cumulative_transferred == 12
    assert LIMIT_STOP_COPY_CAP in result.limit_reasons
    assert LIMIT_NO_CONVERGENCE in result.limit_reasons
    assert LIMIT_PRE_COPY_CAP not in result.limit_reasons


def test_infeasible_after_actuals_pre_copy_cap():
    """初始第 1 轮即可切换；实绩连续重传把累计用量顶过预复制上限。"""
    kwargs = dict(
        pages=["P1", "P2", "P3"],
        expected_dirty=[["P1"], ["P2"], ["P3"]],
        capacity=2,
        pre_copy_cap=5,
        stop_copy_cap=2,
    )
    initial = plan(**kwargs)
    # 初始：R1 传 P1/P2，P1 回队 -> [P3, P1]，累计 2，满足两个上限
    assert initial.feasible is True
    assert initial.switch_after_round == 1

    result = replay_and_replan(
        **kwargs,
        actuals=[
            # R1 实传前 2 页且全部改脏 -> 待传 [P3, P1, P2]
            {"round": 1, "transferred_pages": ["P1", "P2"], "dirty_pages": ["P1", "P2"]},
            # R2 按队首传 P3/P1（重传 P1，占额度），三页全脏 -> [P2, P3, P1]，
            # 累计 4 未超额度但待传 3 页 > 停机上限 2；剩余 R3 模拟后累计将达 6
            {"round": 2, "transferred_pages": ["P3", "P1"], "dirty_pages": ["P3", "P1", "P2"]},
        ],
    )
    assert [r.is_actual for r in result.rounds] == [True, True, False]
    # 实绩两轮均不满足停机上限，唯一的剩余轮次又突破预复制额度 -> 无解
    assert result.feasible is False
    assert result.switch_after_round is None
    assert result.pre_copy_used == 6
    assert LIMIT_PRE_COPY_CAP in result.limit_reasons


def test_replan_can_move_switch_round_later():
    """实绩后仍可行时，建议切换轮次可随实绩重排（而非固定初始值）。"""
    kwargs = dict(
        pages=["P1", "P2", "P3", "P4"],
        expected_dirty=[["P1"], ["P1"], ["P1"], ["P1"]],
        capacity=2,
        pre_copy_cap=10,
        stop_copy_cap=1,
    )
    initial = plan(**kwargs)
    # 初始轨迹：
    # R1 [P1,P2,P3,P4] 传 P1,P2；P1 回队 -> [P3,P4,P1]
    # R2 传 P3,P4 -> [P1]，首次满足停机补传 <= 1
    assert initial.switch_after_round == 2

    result = replay_and_replan(
        **kwargs,
        actuals=[
            # R1 实绩更差：P1/P2 都改脏 -> [P3, P4, P1, P2]
            {"round": 1, "transferred_pages": ["P1", "P2"], "dirty_pages": ["P1", "P2"]}
        ],
    )
    assert result.feasible is True
    # 重排后：R2 结束剩 [P1,P2]（2 页，不满足），R3 结束剩 [P1]，故推迟到第 3 轮
    assert result.switch_after_round == 3
    assert result.rounds[0].is_actual is True
    assert result.rounds[1].is_actual is False


def test_validation_errors():
    with pytest.raises(DrillValidationError):
        plan(
            pages=["P1", "P1"],
            expected_dirty=[[]],
            capacity=1,
            pre_copy_cap=1,
            stop_copy_cap=0,
        )
    with pytest.raises(DrillValidationError):
        plan(
            pages=["P1"],
            expected_dirty=[["PX"]],
            capacity=1,
            pre_copy_cap=1,
            stop_copy_cap=0,
        )

    kwargs = dict(
        pages=["P1", "P2"],
        expected_dirty=[["P1"], ["P2"]],
        capacity=1,
        pre_copy_cap=5,
        stop_copy_cap=0,
    )
    # 实传页数超过当轮额度（重传也占额度）
    with pytest.raises(DrillValidationError):
        replay_and_replan(
            **kwargs,
            actuals=[
                {"round": 1, "transferred_pages": ["P1", "P2"], "dirty_pages": []}
            ],
        )
    # 轮次不连续
    with pytest.raises(DrillValidationError):
        replay_and_replan(
            **kwargs,
            actuals=[
                {"round": 2, "transferred_pages": ["P1"], "dirty_pages": []}
            ],
        )
    # 传输了不在待传队列中的页（首轮待传为 [P1, P2]，P2 之后才轮到）
    with pytest.raises(DrillValidationError):
        replay_and_replan(
            **kwargs,
            actuals=[
                {"round": 1, "transferred_pages": ["P2"], "dirty_pages": []}
            ],
        )
    # 改写页重复登记
    with pytest.raises(DrillValidationError):
        replay_and_replan(
            **kwargs,
            actuals=[
                {"round": 1, "transferred_pages": ["P1"], "dirty_pages": ["P1", "P1"]}
            ],
        )


# ---------- API 端到端 ----------


CONFIG = {
    "name": "API 演练",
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


def test_api_full_flow_feasible():
    resp = client.post("/drills", json=CONFIG)
    assert resp.status_code == 201
    drill = resp.json()
    assert drill["status"] == "planned"
    assert drill["latest_plan"]["switch_after_round"] == 3
    assert drill["latest_plan"]["rounds"][2]["transferred_pages"] == [
        "P2",
        "P3",
        "P4",
    ]
    drill_id = drill["id"]

    # 按计划登记第 1 轮实绩，重排后仍可行
    resp = client.post(
        f"/drills/{drill_id}/rounds",
        json={
            "round": 1,
            "transferred_pages": ["P1", "P2", "P3"],
            "dirty_pages": ["P1", "P2"],
        },
    )
    assert resp.status_code == 200
    drill = resp.json()
    assert drill["status"] == "active"
    assert drill["actual_round_count"] == 1
    assert drill["latest_plan"]["feasible"] is True
    assert drill["latest_plan"]["rounds"][0]["is_actual"] is True

    # 缺号登记被拒
    resp = client.post(
        f"/drills/{drill_id}/rounds",
        json={"round": 3, "transferred_pages": ["P4"], "dirty_pages": []},
    )
    assert resp.status_code == 400

    # 确认切换
    resp = client.post(f"/drills/{drill_id}/commit")
    assert resp.status_code == 200
    assert resp.json()["status"] == "committed"

    # 已确认后不能再登记
    resp = client.post(
        f"/drills/{drill_id}/rounds",
        json={"round": 2, "transferred_pages": ["P4"], "dirty_pages": []},
    )
    assert resp.status_code == 409


def test_api_flow_withdrawn_after_bad_actuals():
    resp = client.post("/drills", json=CONFIG)
    drill = resp.json()
    drill_id = drill["id"]
    assert drill["latest_plan"]["feasible"] is True

    # 连续三轮把当轮传输的页全部改脏：前两轮重排仍可行（active），
    # 第三轮后剩余轮次收敛不了，建议被撤下
    rounds_actual = [
        (["P1", "P2", "P3"], ["P1", "P2", "P3"]),
        (["P4", "P5", "P1"], ["P4", "P5", "P1"]),
        (["P2", "P3", "P4"], ["P2", "P3", "P4"]),
    ]
    for idx, (sent, dirty) in enumerate(rounds_actual, start=1):
        resp = client.post(
            f"/drills/{drill_id}/rounds",
            json={"round": idx, "transferred_pages": sent, "dirty_pages": dirty},
        )
        assert resp.status_code == 200
    drill = resp.json()
    assert drill["status"] == "withdrawn"
    assert drill["actual_round_count"] == 3
    assert drill["latest_plan"]["feasible"] is False
    codes = {item["code"] for item in drill["latest_plan"]["limit_reasons"]}
    assert LIMIT_STOP_COPY_CAP in codes
    assert LIMIT_NO_CONVERGENCE in codes
    assert LIMIT_PRE_COPY_CAP not in codes

    # 无可行建议时确认切换被拒
    resp = client.post(f"/drills/{drill_id}/commit")
    assert resp.status_code == 409

    # 列表接口能看到该演练
    listed = client.get("/drills").json()
    assert any(item["id"] == drill_id for item in listed)


def test_api_validation_and_404():
    bad = dict(CONFIG)
    bad["capacity_per_round"] = 0
    assert client.post("/drills", json=bad).status_code == 422

    assert client.get("/drills/nope").status_code == 404

    resp = client.post("/drills", json=CONFIG)
    drill_id = resp.json()["id"]
    # 传输未登记的页
    resp = client.post(
        f"/drills/{drill_id}/rounds",
        json={
            "round": 1,
            "transferred_pages": ["P1", "P2", "PX"],
            "dirty_pages": [],
        },
    )
    assert resp.status_code == 400
