# 档案开放日候补预约重排接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与参观主题，`party_size` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`party_size`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 h，在没有可用观测时使用。候补不进入修复动线或已锁定参观名单。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

## 检索与在线特征

主通道采用BM25L 长文修正，只统计可见且通过准入的目录。第二候选来源为 `dispatch_tags`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `wait_hours`，包含 `identifier, field, sampled, received, schema, unit, value, origin`。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 h，第 1 版的 min 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。按近三次有效观测的衰减权重平滑，版本兼容后再汇总。

## 签发与反馈

`visit_waitlist` 是最终列表，`selection` 是给档案馆活动排班员的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。

## 团体留位与改场仲裁（group_seating）

检索链路只推荐场次、不锁定席位；团体真实留位由 `archivevisit.group_seating` 承担，与查询服务同进程、同数据库文件（`gs_` 前缀表）。完整规则见 [GROUP_SEATING.md](GROUP_SEATING.md)。

- 入口：`POST /api/group/{setup,apply,batch,cancel,notify}`、`GET /api/group/receipt?request_id=…`、`GET /api/group/board`；同一组路由也挂在原入口前缀 `/api/visit/group/*` 下。CLI 为 `python3 -m archivevisit group {setup,apply,batch,receipt,cancel,notify,board,demo}`。
- 申请文档：`request_id`（幂等键，同号同载荷重试返回 `duplicate` 回执，异载荷 409 `request_conflict`）、`group_id`、`party_size`（正整数）、`choices`（场次 id 有序列表，省略=全部场次）、`submitted_at`（Unix 秒）。批次文档为 `{"applications":[…]}`，在一个 `BEGIN IMMEDIATE` 事务内按 `(submitted_at, 批内位置)` 排序裁决，整批原子。
- 回执：`status` 取 `waiting|held|notified|cancelled|rejected`；`current_session` 为团体当前场次与归属 `epoch`；`waitlist_positions` 给出各可去场次的候补位置；`decision` 含 `ruling`（`direct|relocated|waitlisted|rejected`）、`reason`、`moves[]`（`request_id,from_session,to_session,epoch`）与诊断 `details`；`assignment_history` 只追加。回读始终反映当前归属。
- 撤单文档带 `cancel_id`（幂等）、`request_id` 与可选 `epoch/session_id`（所指归属）。记录指向旧世代/旧场次时结果为 `ignored_stale_assignment`，不释放当前新场留位；匹配当前归属才 `applied` 并释放，随后按 FIFO 直接递补该场候补。通知文档带 `notice_id`，`held → notified` 后团体锁定，挪位搜索不得移动 `notified` 团体。
- 挪位计划为有界闭合 BFS：只移动 `held` 团体，落点须在其 `choices` 内且容量足够，步数不超过 `configs/policy.json` 的 `group_arbitration.max_relocation_moves`（默认 3）。找不到安全计划或预算不足时裁定 `waitlisted` 且不执行任何改场，原因码为 `no_safe_relocation_plan|rearrangement_chain_too_long|locked_or_rooted_blocker`。

