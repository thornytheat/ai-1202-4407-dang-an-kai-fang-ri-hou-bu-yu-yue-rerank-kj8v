> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 档案开放日候补预约重排

档案馆活动排班员提交档案开放日候补预约，服务返回兼顾馆区分布和报名截止的候补名单。每条建议带有效版本、检索来源和观测状态。候补不进入修复动线或已锁定参观名单。

在“只推荐场次”的检索链路之外，`group_seating` 提供**团体真实留位与改场仲裁**：从原入口 `/api/visit/group/*`（及 `/api/group/*`）提交团体申请，凭 `request_id` 回执回读团体当前场次；同批/并发争抢最后一组座位时最多一团留成；改场后迟到的旧世代撤单不会释放新场留位；已通知入场团体锁定不得改场；新单触发的挪位受步数预算约束，找不到有界闭合计划时裁定不挪位并进入候补。规则与回执字段见 [团体留位与改场仲裁](docs/GROUP_SEATING.md)。

```sh
export PYTHONPATH=src
python3 -m archivevisit group demo          # 回放完整叙事：抢座、挪位、迟到撤单、通知锁定
python3 -m archivevisit --db state/group.sqlite3 group board   # 查看座位板（需先 setup）
```

## 本地运行

```sh
export PYTHONPATH=src
python3 -m archivevisit demo
python3 -m archivevisit demo --dirty
python3 -m unittest
pytest -q
```

`demo --dirty` 使用独立的临时库，先查询登记册，再签发含错误行的增量、变更限制与观测值，最后展示变化前后的结果与拒绝原因。

## 查询与发布

```sh
python3 -m archivevisit seed
python3 -m archivevisit visit '开放档案日' --request-id local-example
python3 -m archivevisit versions
python3 -m archivevisit serve --seed
```

`--input` 可以读取由 `working_register.json` 的 `query` 对象另存的请求。`load` 接收登记、签发、恢复、词典、限制和观测 JSON。

## Compose

```sh
docker compose up --build -d
curl -fsS http://127.0.0.1:18206/healthz
curl -fsS http://127.0.0.1:18206/routes
docker compose exec app python3 -m archivevisit demo --dirty
docker compose exec app python3 -m unittest
docker compose down
```

使用 `POST /api/visit` 提交查询，`GET /api/visit/receipt?request_id=…` 回读判断，`POST /api/visit/feedback` 记反馈。变更接口需要 `SEARCH_OPERATOR_KEY`。通过 `SEARCH_READER_KEYS` 配置可读取授权条目的身份。两项均由环境注入。查询与管理的字段字典见 [接口与运行数据](docs/SPEC.md)。

## 团体留位与改场仲裁

```sh
# 一键回放样本叙事（独立临时库，输出每一步裁定与回执）
PYTHONPATH=src python3 -m archivevisit group demo

# 或在持久库上逐步操作：准备 {"sessions": [...], "groups": [...]} 板文档后 setup
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group setup board.json
# 同批两团同时争最后一组座位（文档为 {"applications":[...]}）
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group batch race.json
# 单个团体留位 / 凭回执查当前场次 / 通知锁定 / 撤单 / 看板
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group apply new.json
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group receipt G-NEW
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group notify notice.json
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group cancel cancel.json
PYTHONPATH=src python3 -m archivevisit --db state/group.sqlite3 group board
```

HTTP 同名端点挂在同一服务上：`POST /api/group/{setup,apply,batch,cancel,notify}`、
`GET /api/group/receipt?request_id=…`、`GET /api/group/board`，并在原入口前缀
`/api/visit/group/*` 下提供同一组路由；`GET /routes` 可查全量。回执的
`decision.ruling`（`direct`/`relocated`/`waitlisted`/`rejected`）、`decision.moves`、
`current_session` 与撤单 `outcome` 写清本次实际留位与挪位结果。样本叙事
`sample_data/group_open_day.json` 覆盖抢最后一组座位、改场后迟到撤单、通知锁定与
有界挪位裁定；规则细节、并发保证与算法见 [团体留位与改场仲裁](docs/GROUP_SEATING.md)，
回归用例见 `tests/test_group_seating.py`。

