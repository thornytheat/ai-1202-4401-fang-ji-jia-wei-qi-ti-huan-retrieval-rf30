# 纺机夹纬器替换检索接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与机型，`needle_gap` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`needle_gap`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 mm，在没有可用观测时使用。磨损公差、直替原件和通用件按规则校核。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

## 检索与在线特征

主通道采用BM25 倒排，只统计可见且通过准入的目录。第二候选来源为 `part_tokens`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `gap_mm`，包含 `identifier, field, sampled, received, schema, unit, value, origin`。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 mm，第 1 版的 寸 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。按采样时间及来源稳定选择最近快照。

## 签发与反馈

`part_numbers` 是最终列表，`selection` 是给织造厂机修领班的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。

## 补件单、余量与仲裁（M8）

补件单请求字段为 `order_id`（别名 `slip_id/order_no/request_id/单号`，缺省生成）、`subject`、`identifier`（单一料号，别名 `part_number/material/料号`）、`quantity`（别名 `amount/数量`）、`urgent`（别名 `emergency/急修`）、`priority`（`priority>=urgent_priority_threshold` 亦视为急修）、`expires_at`（绝对时刻，必须晚于请求时刻；缺省 `now+replenish_hold_ttl`）、`recommendations`（字符串或 `{identifier,qualified,reason,title,source}`）、`query`（完整检索请求）或扁平 `text/needle_gap/district/category/at`，以及 `items` 明细形态。同 `order_id` 同摘要重试返回原签发快照，参数不同返回 `order_conflict`(409)。

库存文档 `POST /api/admin/stock`（CLI `stock`）接受 `rows:[{identifier,on_hand,qualified,note}]`、`stock` 或 `balances:{identifier:qty}`。余量口径：`available = on_hand - reserved`，`reserved` 为所有行 `allocated-picked-released-preempted` 之和；签发占位立即扣减 `available`，实领确认立即扣 `on_hand` 并核销占位，撤单/超期只把未领占位计入 `released` 退回。

实领确认 `POST /api/replenishment/pickups` 字段 `confirmation_id`（别名 `confirm_id/action_id/确认号`，缺省生成）、`order_id`、`items:[{line_no|identifier,quantity}]`（或顶层单明细）。同一确认号同摘要只生效一次，异内容 `confirmation_conflict`；超占位 `pickup_exceeds_placeholder`；已撤单/超期单确认返回 `order_closed`。撤单 `POST /api/replenishment/cancellations` 与超期 `POST /api/replenishment/expire`（`expires_at<=now`，回读惰性扫描）只退回未领件。

凑量顺序为主料号直替（`direct_balance`）→ 显式合格推荐 → 检索入口准入与兼容校核后的推荐（`qualified_recommendation`）。免费余量耗尽且新单急修时进入仲裁：按确定性最弱占位顺序把既有未领占位裁定 `transfer` 给急修（`urgent_repair_preempts_hold`）；非急修、同级或更高优先级急修、临期保护窗口内占位一律 `retain`（`non_urgent_hold_retained`、`urgent_claim_stronger_retained`、`imminent_pickup_protected`）。补件结果逐行给出 `role/allocated_quantity/claimable_quantity/basis_code/basis/contributions`，顶层给出 `outcome`（`claim_issued/shortage_reported`）、`status`（`issued/short/partial_picked/picked/cancelled/expired/reallocated`）、`shortage_quantity`、`arbitrations`（含每笔 `decisions` 依据）与 `basis_summary`。所有写操作在 `BEGIN IMMEDIATE` 事务内完成，并发不超卖。实现与用例见 [REPLENISHMENT.md](REPLENISHMENT.md) 与 `tests/test_replenishment.py`。
