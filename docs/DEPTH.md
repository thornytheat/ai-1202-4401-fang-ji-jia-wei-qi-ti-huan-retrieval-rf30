# 纺机夹纬器替换检索的数据处理

- 领域 AI/ML / 搜索与推荐

## 功能模块

| 模块 | 操作 | 对外入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 词典与上下文 | 输入“剑杆夹头”，查找当前有效叫法“夹纬器”并保留位置。 | lexicon | `src/loomclip/gripper_terms/contracts.py` `src/loomclip/gripper_terms/phrases.py` `src/loomclip/gripper_terms/service.py` | `tests/test_gripper_terms.py` |
| M2 目录增量与签发 | 零件管理员隔离坏行，签发或恢复夹纬器停机补件单相关名册。 | stage、publish、restore | `src/loomclip/changeable_parts/contracts.py` `src/loomclip/changeable_parts/changes.py` `src/loomclip/changeable_parts/service.py` | `tests/test_changeable_parts.py` |
| M3 准入和限制 | 磨损公差、直替原件和通用件按规则校核。窗口与限制版本按请求时刻读取。 | restrictions | `src/loomclip/loom_compatibility/contracts.py` `src/loomclip/loom_compatibility/eligibility.py` `src/loomclip/loom_compatibility/service.py` | `tests/test_loom_compatibility.py` |
| M4 候选发现 | 在可见条目上构建倒排表，结合当前业务的第二个候选来源。 | spares | `src/loomclip/part_recall/contracts.py` `src/loomclip/part_recall/matching.py` `src/loomclip/part_recall/service.py` | `tests/test_part_recall.py` |
| M5 特征兼容 | 按采样和到达双时点读取磨损毫米，并提供明确的目录兜底。 | observations | `src/loomclip/wear_history/contracts.py` `src/loomclip/wear_history/history.py` `src/loomclip/wear_history/service.py` | `tests/test_wear_history.py` |
| M6 业务裁决 | 按照目录、匹配证据和实测信号编排尺寸兼容的夹纬器替换料号。 | spares | `src/loomclip/fit_shortlist/contracts.py` `src/loomclip/fit_shortlist/selection.py` `src/loomclip/fit_shortlist/service.py` | `tests/test_fit_shortlist.py` |
| M7 签发和回读 | 生成尺寸兼容的夹纬器替换料号的可追溯摘要，根据实时生效版本校验反馈与回读。 | receipt、feedback | `src/loomclip/replacement_slip/contracts.py` `src/loomclip/replacement_slip/audit.py` `src/loomclip/replacement_slip/service.py` | `tests/test_replacement_slip.py` |
| M8 补件单余量与仲裁 | 从检索入口出按余量可领的补件单；实领幂等扣账、撤单/超期退回未领占位、合格推荐凑量报缺、并发争用仲裁。 | replenish、pickup、cancel-order、expire、slip、balances、stock | `src/loomclip/replenishment/contracts.py` `src/loomclip/replenishment/store.py` `src/loomclip/replenishment/allocation.py` `src/loomclip/replenishment/service.py` `src/loomclip/replenishment/walkthrough.py` | `tests/test_replenishment.py` |

## 边界与回归验证

| 编号 | 场景 | 常见错误 | 处理方式 | 实现 | 用例 |
|---|---|---|---|---|---|
| TRAP-19 | 同一短语有多个词条 | 解析顺序左右最终词 | 显式优先级和稳定平局规则 | `src/loomclip/gripper_terms/service.py` | `tests/test_gripper_terms.py::TestGlossary::test_competing_rules_have_deterministic_priority` |
| TRAP-23 | 相邻窗口共用边界 | 边界时刻重复放行 | 按半开区间读取有效窗口 | `src/loomclip/loom_compatibility/eligibility.py` | `tests/test_loom_compatibility.py::TestEligibility::test_adjacent_windows_are_half_open` |
| TRAP-26 | 两位审核员准备同一版增量 | 迟到签发覆盖新目录 | 发布时比较目录世代 | `src/loomclip/changeable_parts/service.py` | `tests/test_changeable_parts.py::TestEdition::test_concurrent_review_cannot_overwrite_newer_generation` |
| TRAP-35 | 准入条件过滤全部候选 | 空候选仍计算相关性或回退旧结果 | 掩码后无结果直接返回原因 | `src/loomclip/part_recall/service.py` | `tests/test_service_entry.py::TestBusinessEntry::test_rollback_must_not_resurrect_suspended_result` |
| TRAP-42 | 特征已采集但请求时尚未交付 | 事后看到的读数改变历史顺序 | 同时检查采样与接收时刻 | `src/loomclip/wear_history/history.py` | `tests/test_wear_history.py::TestSignal::test_future_and_late_arrival_never_enter_early_decision` |
| TRAP-43 | 可见目录为空或没有相关条目 | 空集上错误打分 | 为全过滤与无召回分别编码 | `src/loomclip/part_recall/service.py` | `tests/test_part_recall.py::TestRecall::test_empty_corpus_and_zero_relevant_terms_are_distinct` |
| TRAP-45 | 混用全角标识、组合重音与符号 | 替换时偏移落在相邻词 | 每个词保留原文位置范围 | `src/loomclip/gripper_terms/phrases.py` | `tests/test_gripper_terms.py::TestGlossary::test_original_offsets_with_fullwidth_and_combining_mark` |
| TRAP-50 | 两个通道原始分数尺度不同 | 原始分值较大的路线盖过其他候选 | 按名次融合并用固定输入对账 | `src/loomclip/part_recall/matching.py` | `tests/test_part_recall.py::TestRecall::test_reciprocal_rank_resists_raw_score_scale` |
| TRAP-53 | 无关的长查询和当前请求混跑 | 跨请求状态影响当前分数 | 每个查询用自己的词集合与上下文 | `src/loomclip/part_recall/service.py` | `tests/test_part_recall.py::TestRecall::test_prior_query_does_not_change_scores_for_current_request` |
| TRAP-54 | 更新词典、目录或权限后继续使用旧回执 | 新版本仍返回旧候选或旧证据 | 为索引键和回执绑定上游版本 | `src/loomclip/replacement_slip/audit.py` | `tests/test_replacement_slip.py::TestReceipt::test_stale_receipt_rejected_even_on_repeat` |
| TRAP-55 | 同补件单号重复提交 | 重试重复占位、重复出单 | 单号+参数摘要幂等，异参 409，原单快照照旧回读 | `src/loomclip/replenishment/service.py` | `tests/test_replenishment.py::TestBalanceAndLifecycle::test_issue_claims_against_available_balance_and_retry_is_stable` |
| TRAP-56 | 同一实领确认号重试 | 重复扣账、库存超扣 | 确认号主键+内容摘要，重复返回 `duplicate` 且不二次扣减 | `src/loomclip/replenishment/service.py` | `tests/test_replenishment.py::TestBalanceAndLifecycle::test_pickup_deducts_stock_immediately_and_confirmation_retry_once` |
| TRAP-57 | 部分实领后撤单/超期 | 把已实领件也退回余量 | 只释放 `allocated-picked` 的未领占位，已领部分不回退 | `src/loomclip/replenishment/service.py` | `tests/test_replenishment.py::TestBalanceAndLifecycle::test_cancel_returns_only_unpicked_placeholder` |
| TRAP-58 | 主料号余量不足 | 直接报缺或跨尺度比较 | 按合格推荐顺序用可发余量凑量，候选须过准入/兼容，凑不齐给缺口 | `src/loomclip/replenishment/allocation.py` | `tests/test_replenishment.py::TestSubstitutionAndShortage::test_qualified_recommendations_fill_the_gap` |
| TRAP-59 | 两张单并发争最后一批 | 超卖、线程交错导致余量为负 | `BEGIN IMMEDIATE` 串行化 + 事务内逐句建表；写锁内完成分配 | `src/loomclip/replenishment/store.py` | `tests/test_replenishment.py::TestThreadedIssuanceNoOversell::test_many_concurrent_orders_serialize_without_oversell` |
| TRAP-60 | 急修与普通单争同一未领占位 | 先到先得挡住急修，或一律抢占破坏原单 | 确定性仲裁：急修+更高优先级可腾挪弱占位；非急修/同级急修/临期保护保留原单，逐笔写依据 | `src/loomclip/replenishment/allocation.py` | `tests/test_replenishment.py::TestArbitration::test_urgent_order_takes_unpicked_hold_from_normal_order` |
| TRAP-61 | 并发仲裁后原单状态与余量 | 原单被改写成新单或占位账不平 | 原单行记 `preempted_qty` 与事件，回读保留仲裁线索；占位总量守恒 | `src/loomclip/replenishment/service.py` | `tests/test_replenishment.py::TestReplenishmentHttp::test_http_concurrent_contention_keeps_invariants` |

版本、金额和数量均以响应中的来源数据复核。单候选倒排分数与解析式对账，放大一路分数后名次融合结果须保持稳定。补件单的数量、余量与仲裁结论同样以响应中的 `balances`、行数量和 `arbitrations.decisions` 对账。
