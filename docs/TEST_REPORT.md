# 自测与实测报告

环境：Linux 6.8 / Python 3.11.2 / FastAPI 0.115.6 / Pydantic 2.10.4 / uvicorn 0.34.0。
当前沙箱未安装 Docker 二进制（非 root，无法安装），Dockerfile 与 docker-compose.yml
已按标准 uvicorn 镜像编写，容器路径用本地 uvicorn 等价命令实测
（`python -m uvicorn app.main:app --host 127.0.0.1 --port 8011`）。

## 1. 自动化测试

命令：`.venv/bin/python -I -m pytest tests/ -v`
结果：**29 passed**（原有 10 项预复制 + 新增 19 项 PCI 直通复位）

### 1.1 预复制回归（test_engine.py，10 项）

| 用例 | 覆盖点 | 结果 |
| --- | --- | --- |
| test_feasible_plan_round_by_round | 初始规划可切换，逐轮队列/用量/截断标记 | PASSED |
| test_dirtied_page_even_if_sent_returns_to_pending | 当轮改写传过也算待传、重传占额度、无解原因 | PASSED |
| test_pre_copy_cap_breach_blocks_switch | 预复制总量超限撤下建议 | PASSED |
| test_infeasible_after_actuals_convergence | 实传后收敛性/停机上限无解 | PASSED |
| test_infeasible_after_actuals_pre_copy_cap | 实传后预复制额度无解 | PASSED |
| test_replan_can_move_switch_round_later | 实绩重排使建议切换轮次后移 | PASSED |
| test_validation_errors | 重复页、未知页、超额、缺号、非 FIFO 前缀校验 | PASSED |
| test_api_full_flow_feasible | API 创建→登记→重排→确认切换全流程 | PASSED |
| test_api_flow_withdrawn_after_bad_actuals | API 实传后无解、撤下、拒绝确认 | PASSED |
| test_api_validation_and_404 | 422/400/404 错误路径 | PASSED |

### 1.2 PCI 直通复位（test_passthrough.py，19 项）

测试拓扑（创建时由 `passthrough_devices` 录入）：

| 设备 | 总线 | 初始绑定 | 单独复位 | 总线复位波及 |
| --- | --- | --- | --- | --- |
| 0000:3b:00.0 | 0000:3b | drill-vm | 是 | 00.0/00.1/00.2 |
| 0000:3b:00.1 | 0000:3b | drill-vm | 是 | 默认同总线三台 |
| 0000:3b:00.2 | 0000:3b | 空闲 | 是 | 默认同总线三台 |
| 0000:5e:00.0 | 0000:5e | drill-vm | 否 | 默认同总线两台 |
| 0000:5e:00.1 | 0000:5e | drill-vm | 是 | 默认同总线两台 |

| 用例 | 覆盖点 | 结果 |
| --- | --- | --- |
| test_create_records_devices_and_scope | 录入设备/绑定/波及范围默认值 | PASSED |
| test_create_validation_rejects（4 参数） | 重复设备、波及清单跨总线/缺自身、多台模拟故障 | PASSED |
| test_drill_without_devices_has_null_passthrough | 未录入设备时 `passthrough=null`，设备接口 409 | PASSED |
| test_unbind_then_bind_requires_successful_reset | 解绑 → 未复位绑定 409 → 复位成功 → 绑定 200 | PASSED |
| test_unbind_rejects_non_drill_vm_and_unbound | 空闲设备/未知设备解绑被拒 | PASSED |
| test_bus_reset_requires_all_affected_unbound | 波及设备被借出后总线复位不执行 | PASSED |
| test_individual_reset_unsupported_uses_bus_reset | 不支持 FLR → 提示改用总线复位，总线复位成功后可分配 | PASSED |
| test_simulated_fault_partial_failure_then_reallocate | 部分失败、成功设备可分配、失败设备拦截、回执明细 | PASSED |
| test_fault_device_must_be_unbound_to_receive_its_own_reset | 故障设备仍绑定时按“未解绑”而非“故障”处理 | PASSED |
| test_reset_requires_drill_vm_used_device | 未解绑设备 / 非演练设备不能被选为复位对象 | PASSED |
| test_batch_unbind_is_atomic | 批量解绑整体校验，混入空闲设备时一台都不解绑 | PASSED |
| test_reset_requires_committed_switch | 未确认切换禁止复位，commit 后可复位 | PASSED |
| test_bind_rejected_while_reset_in_progress | 逻辑层：复位窗口内绑定同总线空闲设备 409，窗口后成功 | PASSED |
| test_api_reset_in_progress_returns_409 | HTTP 并发：复位窗口内 bind 同总线空闲设备 → 409 | PASSED |
| test_receipt_history_and_unknown_device | 回执历史、`last_reset_receipt_id`、未知设备回执 | PASSED |
| test_reset_request_validation | 空操作/非法复位类型/空绑定目标/空解绑清单/重复解绑 → 422 | PASSED |

## 2. 实测：真实 uvicorn + HTTP 全流程（5 设备，`simulate_fault=0000:5e:00.1`）

### 2.1 创建与提交

- `POST /drills`（内置 5 设备）→ 201，`status=planned`，
  `switch_after_round=3`（预复制建议仍为第 3 轮）。
- `simulated_fault_device=0000:5e:00.1`，
  `simulated_fault_reason=演练指定模拟故障设备 0000:5e:00.1：任何波及它的复位都会按失败处理`。
- `summary: total=5, bound_to_drill_vm=4, unbound_from_drill_vm=0`。

### 2.2 复位前置条件

| 请求 | 实测结果 |
| --- | --- |
| 未 commit 直接 reset | 409 `switch_not_committed` |
| commit 后、未解绑就 reset `3b:00.0` | 200，回执 `all_failed`，`affected_device_bound`，`reset_attempted=false` |
| 批量解绑 `device_ids=[3b:00.0, 3b:00.1]`、`[5e:00.0, 5e:00.1]` | 2 × 200，4 台 `bound_to` 均变为 `null` |
| 复位前 bind `3b:00.0` | 409 `reset_required` |

### 2.3 部分失败回执

重置 `3b:00.0`（单设备）+ `5e:00.0`（总线，波及故障设备 `5e:00.1`）：

```json
{
  "status": "partial_failure",
  "affected_devices": ["0000:3b:00.0", "0000:5e:00.0", "0000:5e:00.1"],
  "not_reset": [
    {"device_id": "0000:5e:00.0", "reasons": [{"code": "simulated_fault", "...": "..."}]},
    {"device_id": "0000:5e:00.1", "reasons": [{"code": "simulated_fault", "...": "..."}]}
  ],
  "operations": [
    {"sequence": 1, "requested_device": "0000:3b:00.0", "reset_type": "device",
     "status": "success", "reset_attempted": true, "affected_devices": ["0000:3b:00.0"], "reasons": []},
    {"sequence": 2, "requested_device": "0000:5e:00.0", "reset_type": "bus",
     "status": "failed", "reset_attempted": true,
     "affected_devices": ["0000:5e:00.0", "0000:5e:00.1"],
     "reasons": [{"code": "simulated_fault", "devices": ["0000:5e:00.0", "0000:5e:00.1"]}]}
  ]
}
```

### 2.4 部分失败后的重新分配

| 请求 | 实测结果 |
| --- | --- |
| bind `3b:00.0 -> replacement-vm`（复位成功） | 200，`bound_to=replacement-vm`，`reset_status=succeeded` |
| bind `5e:00.0 -> replacement-vm`（复位失败） | 409 `reset_required`，`reset_status=failed` |
| 再对 `5e:00.0` 发总线复位 | `all_failed`，`reset_attempted=true`，`simulated_fault`（成功发出但硬件失败） |
| `GET /receipts` | 2 条，对应成功/失败两种复位结果（最终一轮演示为 `all_succeeded` + `all_failed`） |
| `summary` | `unbound_from_drill_vm=3, reset_succeeded=1, reset_failed=2` |

### 2.5 复位期间绑定同总线空闲设备（并发实测）

新演练（`simulate_reset_ms=800`，3 台 3b 设备），commit 后解绑 `00.0/00.1`，
后台发起 `00.0` 的总线复位，150ms 后前台 `bind 0000:3b:00.2 -> other-vm`：

| 阶段 | 实测结果 |
| --- | --- |
| 复位窗口内（轮询状态） | `00.0/00.1/00.2` 三台均 `reset_in_progress=true` |
| 窗口内 bind 同总线空闲 `3b:00.2` | **409 `reset_in_progress`**（不是阻塞等待） |
| 窗口结束 | 回执 `all_succeeded`，波及三台 |
| 复位成功后 bind `3b:00.2` | 200 |

实现方式：复位线程进入窗口时置 `reset_in_progress`，模拟耗时期间**不持锁**，
绑定时持锁检查 `reset_in_progress` 即返回 409；`finally` 中清标记，保证异常也释放窗口。

## 3. 错误路径实测

| 请求 | 状态码 | 响应要点 |
| --- | --- | --- |
| 预复制：第 4 轮实传 4 页（> 每轮 3 页） | 400 | 超过每轮可传页数上限（重传也占额度） |
| 预复制：跳号登记第 9 轮 | 400 | 必须从第 1 轮连续登记 |
| 预复制：传输未登记页 PX | 400 | 包含未登记的内存页 |
| 预复制：capacity_per_round=0 | 422 | Pydantic 入参校验 |
| 设备：重复 device_id | 400 `duplicate_device_id` | 创建时拒绝 |
| 设备：总线复位波及清单缺自身/跨总线/未登记 | 400 `invalid_bus_reset_scope` | 创建时拒绝 |
| 设备：两台 `simulate_fault` | 400 `multiple_fault_devices` | 创建时拒绝 |
| 设备：空解绑目标 / 空绑定目标 | 422 | Pydantic 校验 |
| 设备：解绑非演练绑定/空闲设备 | 409 `not_drill_vm_device` / `not_bound` | |
| 设备：已绑定再绑定 | 409 `already_bound` | |
| 设备：复位类型非法 | 422 | `reset_type` 仅 device/bus |
| 设备：未知设备发起复位 | 200 `all_failed` + `unknown_device` | 回执中汇总，便于批量结果可读 |
| 设备：演练未录入设备 | 409 | 无设备拓扑 |
| GET /docs、/openapi.json | 200 | 10 条路径、请求示例正常 |

## 4. 开发过程中修正的口径问题

1. **“未复位原因”粒度**：初版把失败操作的整组波及设备都列入 `not_reset`；
   实际总线复位因一台设备被借出而拒绝时，其余已解绑设备不该被标记为“未复位”。
   改为按 `reason.devices`（具体受影响设备）归档，回执只列出真正受阻的设备。
2. **复位与切换的先后**：需求是“确认切换后”才能复位，初版 create 后即可 reset；
   补上 `switch_not_committed`（409）门禁，并新增对应用例。
3. **复位窗口的锁粒度**：若在持有拓扑锁时 `sleep` 模拟耗时，并发绑定会阻塞到
   复位结束，无法验证“操作结束前不能绑定”。改为窗口内不持锁、只靠
   `reset_in_progress` 标记拒绝，`test_api_reset_in_progress_returns_409` 实测 409。
4. **空设备演练的响应模型**：`passthrough` 在未录入设备时为 `null`，但设备查询
   接口的响应模型不允许 null，改为统一返回 409（演练没有设备拓扑）。

## 5. 未完成项 / 限制

- 沙箱无 Docker，**未实际执行 `docker compose up`**；Dockerfile/compose 仅静态核对，
  需在有 Docker 的环境执行一次验收。`docker-compose.yml` 未改动，仍映射 8000。
- 会话与设备状态均为**进程内内存**，重启丢失；多副本部署时需外部存储与分布式锁。
- 复位为**本地模拟**，不调用真实 sysfs/`virsh`；`simulate_reset_ms` 仅用于演示节奏。
  总线复位波及范围完全以录入的 `bus_reset_affected` 为准，不自动探测。
- 单进程内用 `threading.RLock` 串行化状态变更；多 worker（如 `--workers > 1`）下
  锁不跨进程，生产需改为数据库行锁或 Redis 锁。
- 无鉴权、无分页；定位为值班辅助/演练演示。
- 故障设备只能在创建演练时指定一次，暂不支持中途切换故障目标。
- 设备清单创建后不可增删；需重新创建演练。
