# 自测与实测报告

环境：Linux 6.8 / Python 3.11.2 / FastAPI 0.115.6 / Pydantic 2.10.4 / uvicorn 0.34.0。
当前沙箱未安装 Docker 二进制（非 root，无法安装），Dockerfile 与 docker-compose.yml
已按标准 uvicorn 镜像编写，容器路径用本地 uvicorn 等价命令实测。

## 1. 自动化测试

命令：`.venv/bin/python -I -m pytest tests/ -v`
结果：**10 passed**（逐项如下）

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

## 2. 实测场景一：可切换（5 页 / 4 轮，可传 3 页/轮，预复制上限 14，停机上限 1）

输入：页 `P1..P5`；预计改写
R1 `[P1,P2]`、R2 `[P3,P4]`、R3 `[P2]`、R4 `[P1]`。

真实 uvicorn 服务 `POST /drills` 返回的逐轮轨迹：

| 轮 | 传输页 | 改写页 | 轮末待传（=停机补传页） | 累计预复制用量 |
| --- | --- | --- | --- | --- |
| 1 | P1,P2,P3 | P1,P2 | P4,P5,P1,P2（4 页） | 3 |
| 2 | P4,P5,P1 | P3,P4 | P2,P3,P4（3 页，P3/P4 传净后重新变脏入队） | 6 |
| 3 | P2,P3,P4 | P2 | **P2（1 页）** | 9 |
| 4 | P2 | P1 | P1（1 页，P2 重传、P1 新脏入队） | 10 |

- 建议：**第 3 轮结束后切换**（最早同时满足累计 9 ≤ 14、补传 1 ≤ 1）。
- 第 3 轮切换时停机补传页：`[P2]`，预复制用量 9 页。
- 登记 R1 实绩（传 P1,P2,P3；改写 P1,P2）后重排：R1 标记 `is_actual=true`，
  建议保持第 3 轮，`status=active`；`POST /commit` 后 `status=committed`，
  再登记实绩返回 409。

## 3. 实测场景二：实传后无解（同配置，连续三轮全量改脏）

实绩登记：

| 轮 | 实际传输 | 实际改写 | 轮末待传 | 累计用量 |
| --- | --- | --- | --- | --- |
| 1 | P1,P2,P3 | P1,P2,P3 | P4,P5,P1,P2,P3（5 页） | 3 |
| 2 | P4,P5,P1 | P4,P5,P1 | P2,P3,P4,P5,P1（5 页） | 6 |
| 3 | P2,P3,P4 | P2,P3,P4 | P5,P1,P2,P3,P4（5 页） | 9 |
| 4（模拟） | P5,P1,P2 | P1 | P3,P4,P1（3 页） | 12 |

第三次登记后实测响应：

```
status: withdrawn
feasible: false | switch_after_round: null
limit_reasons: [stop_copy_cap_exceeded, no_convergence]
末轮待传: [P3, P4, P1] | 预复制累计用量: 12
POST /commit -> 409 当前没有可行切换建议，无法确认切换
```

限制说明：剩余轮次内待传队列始终压不到停机补传上限 1 页以内
（`no_convergence`），最后一轮结束仍有 3 页待传
（`stop_copy_cap_exceeded`）；本场景预复制用量 12 未超 14，
因此不报 `pre_copy_cap_exceeded`。

预复制额度无解另有单元测试覆盖：初始 R1 即可切换的配置，
实绩连续重传后模拟轮累计达 6 > 上限 5，返回 `pre_copy_cap_exceeded`。

## 4. 错误路径实测

| 请求 | 状态码 | 响应要点 |
| --- | --- | --- |
| 第 4 轮实传 4 页（> 每轮 3 页） | 400 | 超过每轮可传页数上限（重传也占额度） |
| 跳号登记第 9 轮 | 400 | 必须从第 1 轮连续登记，不能缺号或重复 |
| 传输未登记页 PX | 400 | 包含未登记的内存页 |
| capacity_per_round=0 | 422 | Pydantic 入参校验 |
| GET 不存在的演练 | 404 | 演练不存在 |
| withdrawn 状态调 commit | 409 | 无可行切换建议 |
| committed 状态再登记 | 409 | 演练已确认切换 |
| GET /docs、/openapi.json | 200 | 交互文档与 schema 正常 |

## 5. 开发过程中修正的两个口径问题

1. 初版只把“本轮传过又改脏”的页放回队列，漏掉了**已传干净后重新变脏**的页，
   已修正为：轮末待传 = 本轮未传走的页 + 全部当轮改写页（按登记顺序去重）。
2. 初版在后续轮次突破预复制上限时，仍会用更早轮次给出切换建议；已修正为
   可行轮次只在“首次超限之前”选取，超限即额度路径无解。

## 6. 未完成项 / 限制

- 沙箱无 Docker，**未实际执行 `docker compose up`**；Dockerfile/compose
  仅做了静态核对，需在有 Docker 的环境执行一次验收。
- 会话存储为**进程内字典**，重启丢失、未做多实例共享；生产需替换为 Redis/DB。
- 无鉴权、无分页、无并发锁；演练为值班辅助工具，定位为单用户演示。
- 预计改写计划在剩余轮次模拟中保持不变，不支持滚动更新预计值。
- 页面传输顺序固定 FIFO，未实现优先级/加权选页策略。
