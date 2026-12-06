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

## 规则口径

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

## 目录结构

```
app/
  engine.py            纯算法引擎（规划、实绩回放重排、校验），不依赖 Web
  main.py              FastAPI 路由、Pydantic 模型、内存会话存储
tests/test_engine.py   10 个自测：算法规则 + API 全流程（含两类无解）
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

## 实绩登记校验（400）

- 轮次必须从 1 开始连续登记，不能缺号、重复；
- 实际传输页必须是当前待传队列的 **FIFO 队首连续前缀**；
- 实际传输页数不得超过每轮可传页数（重传也占额度）；
- 页号必须已在创建时登记，改写/传输列表内部不得重复。

## 实测结果

见 [docs/TEST_REPORT.md](docs/TEST_REPORT.md)。
