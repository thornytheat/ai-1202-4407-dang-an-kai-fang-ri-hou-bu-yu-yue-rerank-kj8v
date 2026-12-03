# 团体开放日留位与改场仲裁（group_seating）

> 对应需求：开放日候补原先只“推荐场次”（检索/名单链路，见 [SPEC.md](SPEC.md)），
> 不锁定席位。本模块从同一业务入口为**团体**提供真实留位、回执回读、
> 并发争抢裁决、改场与迟到撤单处理、通知锁定和有界挪位裁定。
>
> 参考叙事脚本：[`sample_data/group_open_day.json`](../sample_data/group_open_day.json)，
> 一键回放：`PYTHONPATH=src python3 -m archivevisit group demo`。
> 回归测试：[`tests/test_group_seating.py`](../tests/test_group_seating.py)（22 个用例）。

## 1. 业务规则与系统保证

| 值班诉求 | 系统机制 | 关键落点 |
|---|---|---|
| 从原入口给团体留位 | 复用 `VisitDesk`/HTTP 服务与 CLI，新增 `/api/visit/group/*` 原入口前缀与 `/api/group/*` 同名路由；申请在 SQLite 写事务内完成容量核算与落账 | `group_seating/service.py` |
| 凭回执查团体现在排到哪一场 | 回执以 `request_id` 为主键，每次回读都从当前账册重建 `current_session`、`epoch`、候补位置与事件结果；改场后回执反映新归属 | `contracts.py::receipt_view`、`desk.receipt` 等价路径 `GroupSeatDesk.receipt` |
| 两团同时争最后一组座位，最多一团留成 | 单申请走 `BEGIN IMMEDIATE` 串行化，先提交者占用；同批申请在一个事务内按 `(submitted_at, 批内位置)` 稳定排序依次裁决；容量按已占座位实时计算，无超卖 | `store.py`、`arbitration.py::arbitrate`、`service.py::apply_batch` |
| 改场后晚到的撤单不能放掉新场留位 | 每次归属有单调 `epoch` 与场次；撤单记录携带其所指 `epoch/session_id`，与当前世代不符即 `ignored_stale_assignment`，只登记事件、不动席位 | `service.py::_handle_cancel/_cancel_target_matches` |
| 已通知入场的团体不得被改场 | `notify` 后状态为 `notified`；挪位搜索只选取 `held` 团体，`notified` 永不进入移动候选，也不计入可释放缺口 | `arbitration.py::find_plan`、`service.py::notify` |
| 新来团体只能去满员场/候补里还有别的场次 | 申请按团体 `choices` 偏好序先找直接空位；全部满员时进入每个可去场次的 FIFO 候补队列，回执给出各场 `waitlist_positions` | `arbitration.py::arbitrate`、`contracts.py` |
| 怕一张新单带动一串改场 | 挪位只接受**有界、闭合**计划：BFS 求最少步数，步数 ≤ `group_arbitration.max_relocation_moves`（默认 3），搜索状态 ≤ `search_state_cap`；每个被移动团体只能去自己可去且当时有空位的场次；越预算或根因是锁定/扎根阻挡时裁定 `waitlisted`，不执行任何改场 | `arbitration.py::find_plan`、`configs/policy.json` |
| 回执写清实际留位结果 | 回执含 `status/status_label/seats_reserved/current_session/waitlist_positions/decision(含 ruling,reason,moves)/assignment_history/events`；撤单响应含 `outcome` 与递补名单 | `contracts.py` |

撤单释放后的候补递补只做目标场的**直接 FIFO 递补**（队首放不下则停止，不跳号），
不再发起第二轮改场链，避免“一张撤单带动一串改场”的反向连锁。

## 2. 领域模型

- **Session（场次）**：`session_id, title, capacity(座位总数), order, start_at`。
- **Group（团体）**：`request_id`（回执/幂等键）、`group_id`、`party_size`（人数）、
  `choices`（可去场次有序列表，空表示按板顺序接受全部场次）、`submitted_at`、
  `seq`（账册单调序号）、`status`、`session_id`、`epoch`。
- **状态机**：
  `waiting`（候补）→ `held`（已留位未通知）→ `notified`（已通知入场，锁定）；
  `held/notified/waiting` → `cancelled`；人数超过所有场次容量 → `rejected`。
  `held` 可被仲裁 `move` 到另一可去场次，`epoch` 加一并追加 `Assignment`；
  `waiting` 可因撤单释放而 `promote` 为 `held`。
- **Assignment（归属世代）**：`(epoch, session_id, kind=apply|promote|move|seed, reason, at, from_session)`，
  以 `(request_id, epoch)` 唯一，只追加。
- **Event（撤单/通知记录）**：以 `cancel_id/notice_id` 为主键幂等，保存处理结果
  （`applied / ignored_stale_assignment / already_cancelled / notified / already_notified`）。

持久化表：`gs_sessions, gs_groups, gs_assignments, gs_waitlist, gs_events, gs_meta`，
与主登记册共用同一个 SQLite 文件（表名 `gs_` 前缀），WAL 模式。

## 3. 裁决算法（`arbitration.arbitrate`）

输入一块已装载的 `Board` 与一个 `Application`，返回 `Decision` 并原地演进 Board：

1. **超大团体**：`party_size > max(capacity)` → `ruling=rejected, reason=party_exceeds_session_capacity`。
2. **直接留位**：按 `choices` 顺序找第一个 `remaining(session) >= party_size` 的场次；
   命中即建 `held` 归属（epoch 1，kind=`apply`），`ruling=direct`，**不改任何既有团体**。
3. **有界挪位搜索**：对每个偏好目标场 `T` 调用 `find_plan`：
   - BFS（按稳定键 `(源场 order, 团体排序键, 目标场 order, session_id, request_id)` 扩展）
     寻找执行序列最短的合法移动链；
   - 一条边 `g: S→D` 合法当且仅当 `g.status == held`、本计划内未移动过、
     `D ∈ g.choices`、`D ≠ S`、`D ≠ T`（不向目标场回填）、且模拟容量下 `D` 容得下 `g`；
   - 目标条件：模拟后 `remaining(T) >= party_size`；
   - 深度上限 `max_moves`、状态上限 `state_cap`，访问状态按临时落点去重。
   - 找到计划：按执行顺序逐条 `_apply_move`（被移动团体 epoch+1、追加 `move` 归属），
     新团体在 `T` 留位，`ruling=relocated, reason=bounded_rearrangement`，
     `decision.moves` 写明每团 `from→to` 与新 epoch。
   - 失败诊断区分根因：目标场内已通知团体 + 只认本场的扎根团体导致可迁出座位不足
     → `locked_or_rooted_blocker`；搜索被预算截断 → `rearrangement_chain_too_long`；
     其余 → `no_safe_relocation_plan`。
4. **裁定不挪位**：所有目标场均无计划 → 新团体 `waiting`，加入其全部可去场次队列，
   回执 `queue_positions` 给出每场位置；`ruling=waitlisted`，原因取偏好序最前目标场的诊断码。

并发正确性：单个 `apply` 与 `apply_batch` 都在 `BEGIN IMMEDIATE` 事务内完成
“读板—裁决—全量落账”；线程/进程并发时写锁串行，后到事务读到已提交的最新容量。
批处理先校验全部文档与幂等冲突，再按到达键排序裁决，最后统一组装回执；
任一文档非法则整批回滚。

## 4. 接口

### 4.1 CLI（`PYTHONPATH=src python3 -m archivevisit [--db PATH] group <op> input…`）

```sh
python3 -m archivevisit group demo                 # 临时库回放完整叙事，打印逐步骤 JSON
python3 -m archivevisit --db state/group.sqlite3 group setup board.json
python3 -m archivevisit --db state/group.sqlite3 group batch race.json
python3 -m archivevisit --db state/group.sqlite3 group apply new.json
python3 -m archivevisit --db state/group.sqlite3 group receipt G-NEW
python3 -m archivevisit --db state/group.sqlite3 group notify notice.json
python3 -m archivevisit --db state/group.sqlite3 group cancel cancel.json
python3 -m archivevisit --db state/group.sqlite3 group board
```

`board.json` 形如 `{"sessions":[...],"groups":[...]}`；`race.json` 形如
`{"applications":[申请文档,...]}`；申请文档字段：
`request_id, group_id, party_size, choices[], submitted_at`（`choices` 可省略=全部场次）。

### 4.2 HTTP（与检索服务同一进程，默认读者凭据；未配置密钥时为匿名 `reader`）

| 方法与路径 | 文档 | 说明 |
|---|---|---|
| `POST /api/group/setup`（亦见 `POST /api/visit/group/setup` 外的其余同名前缀） | board | 初始化座位板（库非空时 409 `group_book_initialized`） |
| `POST /api/group/apply` 与 `POST /api/visit/group/apply` | application | 单个团体留位，返回回执 |
| `POST /api/group/batch` 与 `POST /api/visit/group/batch` | `{"applications":[...]}` | 同时到达的一批，原子裁决 |
| `GET  /api/group/receipt?request_id=…` 与 `GET /api/visit/group/receipt` | — | 回读团体当前场次/状态 |
| `POST /api/group/cancel` 与 `POST /api/visit/group/cancel` | cancel | 撤单/迟到旧记录 |
| `POST /api/group/notify` 与 `POST /api/visit/group/notify` | notify | 通知入场并锁定 |
| `GET  /api/group/board` | — | 场次容量、在场团体与候补排序 |

错误响应沿用 `{"error": code, "detail": …}` 与既有 HTTP 状态码约定
（校验失败 422、冲突 409、未知资源 404）。`GET /routes` 列出全部团体路由。

### 4.3 Python API

```python
from archivevisit.group_seating import GroupSeatDesk, run_scenario, load_group_scenario

desk = GroupSeatDesk('state/group.sqlite3', settings, clock=lambda: now)
desk.setup({'sessions': [{'session_id': 'A', 'capacity': 6}], 'groups': []})
receipt = desk.apply({'request_id': 'G1', 'group_id': '甲团', 'party_size': 2,
                      'choices': ['A'], 'submitted_at': 1780001000})
assert receipt['status'] == 'held'
print(receipt['current_session'], receipt['decision']['moves'])
print(desk.receipt('G1'))          # 改场/撤单后始终是“现在”的归属
```

纯引擎也可脱离数据库使用：`Board.empty(sessions)` + `arbitrate(board, application, policy, now)`。
预算通过 `configs/policy.json` 的 `group_arbitration` 调节，或直接构造 `ArbitrationPolicy(max_moves=…, state_cap=…)`。

## 5. 叙事脚本的预期裁定（`sample_data/group_open_day.json`）

1. 一号场 A（6 座）已有通知锁定的红领巾团（2）与只认 A 的晨光中学团（2），仅剩 2 座；
   竞逐一团/二团（各 2 人、同时间、只认 A）同批到达 → **R1 留成 A（随后通知锁定），R2 候补 A 第 1**。
2. 实验小学团（2 人，只认已满的三号场 C=4：科协社团 + 地方志馆团）新单到达；
   C 内科协社团可去 B 且 B 有空 → 系统裁定**挪位 1 步**：科协社团 `C(epoch1)→B(epoch2)`，
   实验团留 C；回执 `decision.moves` 写明该改场。
3. 指向科协社团旧归属 `epoch=1/C` 的迟到撤单到达 → **忽略**（`ignored_stale_assignment`），
   B 场 2 座留位不动。
4. 地方志馆团当前归属 `epoch=1/C` 的真实撤单生效 → 释放 C，候补的社区学院团 FIFO 递补进 C。
5. 对照新单机关事务团只认 A；A 被两个已通知团体与一个只认 A 的团体占满，
   可迁出座位为 0 → 系统裁定**不挪位**（`locked_or_rooted_blocker`），机关事务团候补 A 第 2。

`tests/test_group_seating.py::TestNarrativeScenario` 对以上全部结果做断言；
`TestLastBlockRace` 含四线程并发争抢的不超卖验证；`TestHttpAndCliEntry` 覆盖
HTTP 双前缀与 CLI 子进程。
