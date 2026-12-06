# 虚拟机预复制停机切换演练（FastAPI）

宿主机检修前，值班员用本服务做一次虚拟机 **预复制（pre-copy）演练**：
录入内存页、每轮预计改写的页和每轮可传页数，设定**预复制总量**与
**停机补传量**的页数上限，服务逐轮给出——

- 建议在哪一轮结束后执行停机切换；
- 每轮传哪些页、哪些页当轮改写；
- 预复制累计用量（重传同样占额度）；
- 若在该轮切换，停机阶段还要补传哪些页、共多少页。

登记每轮**实际**传输/改写的页后，服务按实绩回放并从剩余轮次重新规划；
排不出可行轮次时自动撤下切换建议，并说明受限原因。

确认停机切换（虚拟机已切走）后，值班员还需**复位这台虚拟机用过的 PCI 直通设备**
才能把它们重新分配。服务内置同一套本地模拟 API：录入源宿主机的设备、所属总线、
当前绑定方、是否支持单独复位、总线复位分别波及哪些设备；支持解绑、绑定和复位，
并给出一份逐项回执（执行的操作、波及的设备、未复位原因）。

## 预复制规则口径

1. 每轮按 `capacity_per_round` 从待传队列 **FIFO 队首**取页传输。
2. 当轮改写过的页，**即使本轮已经传过也回到待传队列**（传过也算待传）；
   此前已传干净、不在队列中的页若被改写，同样作为新脏页重新入队。
3. 预复制累计用量按**传输次数**计，重传占额度，不按页去重。
4. 停机补传量 = 某轮结束后仍处于待传状态的页数。
5. 可行切换轮次 = 最早同时满足
   `累计预复制用量 <= pre_copy_page_cap` 且
   `停机补传页数 <= stop_copy_page_cap` 的轮次。
   累计用量单调不减，一旦某轮突破预复制上限，该轮及之后都不能再切换。
6. 实绩重排：已发生轮次用实际数据回放，剩余轮次沿用预计改写计划模拟；
   无解时返回受限原因：
   - `pre_copy_cap_exceeded`：预复制累计用量超限，后续只会继续增加；
   - `stop_copy_cap_exceeded`：最后一轮结束待传页数仍超过停机补传上限；
   - `no_convergence`：剩余轮次内待传队列无法收敛（改写持续覆盖传输成果）。

## PCI 直通设备模拟规则

1. 设备状态：`drill-vm`（演练虚拟机在用）/ 其它使用方 / `None`（空闲）。
   只有当前绑定在 `drill-vm` 的设备可以解绑；其它设备解绑返回 409。
   解绑可单台（`device_id`）或批量（`device_ids`）；批量先整体校验、全部通过才生效，
   任一台不可解绑则整批不生效，响应里列出具体设备。
2. 复位时机：**必须先 `POST /commit` 确认切换**，才能发起复位。
3. 复位对象只能是演练虚拟机使用过、且已解绑的设备。
4. 单设备复位只波及设备自身；需要 `individually_resettable=true`，否则回执中
   给出 `individual_reset_unsupported`，应改用总线复位。
5. 总线复位波及 `bus_reset_affected` 中登记的全部设备；确保与真实总线拓扑一致。
6. **复位前置条件**：本次复位波及的所有设备必须处于未绑定状态，否则该项复位
   不执行（`affected_device_bound`），`reset_attempted=false`。
7. **复位窗口**：复位执行期间，波及设备全部标记 `reset_in_progress`；
   此时任何绑定请求（包括绑定同总线的空闲设备）都返回 409
   （`reset_in_progress`），直到该次复位结束。
8. **模拟故障**：创建演练时最多指定一台 `simulate_fault` 设备。只要某次复位
   的波及集合包含它，该次复位就按失败处理（`simulated_fault`）；
   复位记录落为 `failed`，其余操作继续执行，回执状态为 `partial_failure`。
9. **重新分配门槛**：从演练虚拟机解绑的设备，只有 `reset_status=succeeded`
   才允许绑定（`bind`）；失败或尚未复位的设备返回 409 `reset_required`。
   重新解绑会清空复位结果，需要重新复位。
10. 回执 `status`：`all_succeeded` / `partial_failure` / `all_failed`；
    `not_reset` 按具体设备列出未复位原因。
11. 每次复位追加一条回执，`GET /drills/{id}/receipts` 可查历史；
    设备上的 `last_reset_receipt_id` 指向最近一次复位。

## 目录结构

```
app/
  engine.py            纯算法引擎（规划、实绩回放重排、校验），不依赖 Web
  passthrough.py       PCI 设备状态机（解绑/绑定/复位/回执），不依赖 Web
  main.py              FastAPI 路由、Pydantic 模型、内存会话存储
tests/test_engine.py   10 个预复制自测
tests/test_passthrough.py  19 个 PCI 复位自测（含并发复位窗口、批量原子解绑、部分失败重分配）
Dockerfile             uvicorn 镜像
docker-compose.yml     一键启动
requirements.txt
pytest.ini
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档
#   http://localhost:8000/docs
# 健康检查
curl http://localhost:8000/
```

`/docs` 页面可直接点开每个接口，请求体已内置示例（Try it out → Execute）。

## 本地（无 Docker）运行

```bash
python3 -m venv --without-pip .venv
# 若系统没有 pip：先 curl https://bootstrap.pypa.io/get-pip.py 引导安装
.venv/bin/python get-pip.py
.venv/bin/python -m pip install -r requirements.txt pytest httpx
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
.venv/bin/python -m pytest tests/ -v
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/drills` | 创建演练，返回初始逐轮规划与切换建议 |
| GET | `/drills` | 列出全部演练 |
| GET | `/drills/{id}` | 单个演练详情（逐轮视图、用量、建议、受限原因） |
| POST | `/drills/{id}/rounds` | 登记一轮实际传输/改写页并立即重排 |
| POST | `/drills/{id}/commit` | 确认按当前建议执行停机切换 |
| GET | `/drills/{id}/passthrough` | 查看设备、总线、绑定、复位能力与状态 |
| POST | `/drills/{id}/passthrough/unbind` | 从演练虚拟机解绑设备（单个或 `device_ids` 批量原子解绑） |
| POST | `/drills/{id}/passthrough/bind` | 把空闲设备重新分配给使用方 |
| POST | `/drills/{id}/passthrough/reset` | 对已解绑设备发起单设备/总线复位，返回回执 |
| GET | `/drills/{id}/receipts` | 该演练的历史复位回执 |
| GET | `/` | 健康检查 |

演练状态：`planned`（初始可行）/ `active`（实绩登记后仍可行）/
`withdrawn`（无解，建议已撤下）/ `committed`（已确认切换）。

### /docs 演示脚本（5 页 / 4 轮示例）

1. `POST /drills` 用默认示例创建：初始建议**第 3 轮结束后切换**，
   第 3 轮结束待传仅 `[P2]`（停机补传 1 页），累计预复制 9 页。
2. 复制返回的 `id`，调 `POST /drills/{id}/rounds` 登记第 1 轮实绩：
   `transferred_pages=["P1","P2","P3"], dirty_pages=["P1","P2"]`，
   返回中第 1 轮 `is_actual=true`，其余轮次仍为模拟，建议保持可行。
3. 无解演示：新建同配置演练，连续三轮把当轮传输的页全部登记为改写，
   第三次登记后 `status=withdrawn`，`limit_reasons` 给出
   `stop_copy_cap_exceeded` 与 `no_convergence`；此时调 `commit` 返回 409。

### /docs 演示脚本（PCI 直通设备复位）

`POST /drills` 的默认示例已内置 5 台设备，其中 `0000:5e:00.1`
标为 `simulate_fault=true`：

| 设备 | 总线 | 初始绑定 | 可单独复位 | 总线复位波及 |
| --- | --- | --- | --- | --- |
| 0000:3b:00.0 | 0000:3b | drill-vm | 是 | 00.0 / 00.1 / 00.2 |
| 0000:3b:00.1 | 0000:3b | drill-vm | 是 | 默认同总线三台 |
| 0000:3b:00.2 | 0000:3b | 空闲 | 是 | 默认同总线三台 |
| 0000:5e:00.0 | 0000:5e | drill-vm | 否（只能总线复位） | 默认同总线两台 |
| 0000:5e:00.1 | 0000:5e | drill-vm | 是 | 默认同总线两台 |

演示步骤（依次在 `/docs` 执行，路径中的 `{id}` 用创建返回的 `id`）：

1. `POST /drills` 直接创建（默认示例已把 `0000:5e:00.1` 标为模拟故障设备）。
2. 先 `POST /drills/{id}/passthrough/reset`：`409 switch_not_committed`——还没确认切换。
3. `POST /drills/{id}/commit` 确认切换（`status=committed`）。
4. `POST .../passthrough/unbind` 批量解绑 `0000:3b:00.0`、`0000:3b:00.1`
   （`{"device_ids":["0000:3b:00.0","0000:3b:00.1"]}`，一台不满足则全部不生效）；
   立即 `POST .../passthrough/bind` 同设备 → `409 reset_required`（未复位）。
5. `POST .../passthrough/reset`：`operations` 只填一台 `0000:3b:00.0`
   `reset_type=device` → `all_succeeded`，回执 `affected_devices=[0000:3b:00.0]`。
6. 再解绑 `0000:5e:00.0`、`0000:5e:00.1`。
7. 复位总线：`{"device_id":"0000:5e:00.0","reset_type":"bus"}` →
   `all_failed`，`reasons=[simulated_fault]`，回执 `not_reset` 列出两台 5e 设备。
8. 若先把 `0000:3b:00.2` 借给 `other-vm`（bind），再对 `0000:3b:00.0`
   发总线复位 → `all_failed`，`affected_device_bound`，`reset_attempted=false`。
9. 把 `0000:5e:00.1` 的 `simulate_fault` 去掉，新建演练重跑 6–7，可看到
   总线复位成功；随后 `bind 0000:5e:00.0 -> replacement-vm` 返回 200。
10. 复位窗口演示：创建时把 `simulate_reset_ms` 调到 2000，发起复位后立刻
    在另一个标签页 `bind` 同总线空闲设备 `0000:3b:00.2` → `409 reset_in_progress`。

## 实绩登记校验（400）

- 轮次必须从 1 开始连续登记，不能缺号、重复；
- 实际传输页必须是当前待传队列的 **FIFO 队首连续前缀**；
- 实际传输页数不得超过每轮可传页数（重传也占额度）；
- 页号必须已在创建时登记，改写/传输列表内部不得重复。

## 实测结果

见 [docs/TEST_REPORT.md](docs/TEST_REPORT.md)。
