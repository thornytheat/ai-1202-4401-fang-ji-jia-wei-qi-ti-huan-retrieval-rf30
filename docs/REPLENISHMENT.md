# 夹纬器停机补件单：余量可领、占位与并发仲裁（M8）

机修领班从夹纬器停机补件检索入口（`POST /api/spares` 的同一套准入/兼容校核）发起补件，
系统按仓库**可发余量**出一张补件单，写清每个料号的**可领数量与依据**。

## 业务规则与账本口径

每个料号维护三类数量（`GET /api/replenishment/balances`）：

| 字段 | 含义 |
|---|---|
| `on_hand` | 仓库账面实物余量；仓库确认实领时立即扣减 |
| `reserved`（`held`） | 已签发补件单上**未领占位**合计 = Σ(分配 − 已实领 − 已退回 − 被仲裁腾挪) |
| `available` | **可发余量** = `on_hand − reserved`，新单只能按此占位 |

生命周期与资金（件）流：

1. **签发**：按 `available` 分配并建立占位，`available` 立即下降；补件结果每行给出
   `allocated_quantity / claimable_quantity` 与 `basis_code + basis`。
2. **实领确认**：同一 `confirmation_id` 重试只生效一次（同号不同内容返回 `confirmation_conflict`）；
   确认后 `on_hand` 立即扣减、行 `picked_quantity` 增加、未领占位同步核销。
3. **撤单 / 超期**：只把每行**未领**的占位（`allocated − picked − released − preempted`）
   退回 `available`；已实领件不回退。超期扫描条件为 `expires_at <= now`（半开口径的到期侧），
   回读补件单时也会惰性扫描。
4. **凑量**：单一料号不足时，按“显式合格推荐 → 检索入口合格推荐排序”依次用各料号
   `available` 凑量，行角色为 `direct` / `qualified_substitute`；所有来源用尽仍不足时
   返回 `outcome=shortage_reported`、`status=short`（一件未分到）或 `issued`（部分凑齐），
   并给出 `shortage_quantity` 与逐来源缺口说明。
5. **并发仲裁**：两张单争最后一批件且免费余量耗尽时，系统在同一写事务内读取既有未领占位并裁定：
   - 新单**非急修**：无权动用原单占位，全部 `retain`（依据 `non_urgent_hold_retained`）；
   - 新单急修且优先级高于原单（原单为普通单，或同为急修但优先级更低）：按
     `(非急修优先, 优先级低优先, 签发早优先, 有效期长优先, 单号, 行号)` 的最弱占位顺序
     把所需件数裁定**腾给急修**（`transfer`，依据 `urgent_repair_preempts_hold`），
     原单行记 `preempted_quantity` 与 `placeholder_preempted` 事件，原单照旧可查；
   - 原单同为急修且优先级不低于新单、或占位距领取/超期窗口不足
     `arbitration_protection_window`（默认 300 秒）：保留原单
     （`urgent_claim_stronger_retained` / `imminent_pickup_protected`）。
   每笔裁定都写入买卖双方补件单的 `arbitrations` / `arbitration_adjustments` 与
   `basis_summary`，结果可追溯。

并发安全：所有补件写操作都在 SQLite `BEGIN IMMEDIATE` 事务内完成；建表用逐句
`CREATE TABLE IF NOT EXISTS`（不用会隐式提交事务的 `executescript`），
多线程并发签发由写锁串行化，保证不超卖、占位总量守恒。

## 入口

### Python（与现有 M1–M7 同一 `SparesDesk`）

```python
from loomclip.desk import SparesDesk
from loomclip.fixtures import load_settings

desk = SparesDesk('state/desk.sqlite3', load_settings(), clock=fixed_clock)
desk.manage('stock', {'rows': [{'identifier': 'spares-north', 'on_hand': 5, 'qualified': True}]})

slip = desk.replenish({
    'order_id': 'RP-0001',            # 补件单号；同号同参重试返回原单，异参 409 order_conflict
    'subject': '二排剑杆织机停机',
    'identifier': 'spares-north',     # 单一料号（也可用 part_number/料号）
    'quantity': 3,                    # 需求件数（也可用 amount/数量）
    'urgent': True,                   # 急修（也可用 emergency/急修；priority>=10 也视为急修）
    'priority': 20,
    'expires_at': 1780002200,         # 可选；缺省 now+replenish_hold_ttl(1800)
    'recommendations': ['spares-central', {'identifier': 'spares-west', 'qualified': True}],
    # 或直接给检索条件，复用检索入口的准入/磨损兼容校核得到合格推荐排序：
    # 'query': {'text': '剑杆夹头', 'needle_gap': 3.2, 'at': 1780000400}
}, 'mechanic-zhang')

ack = desk.confirm_pickup('warehouse-chen', {
    'confirmation_id': 'CFM-0001',    # 同号重试只生效一次
    'order_id': 'RP-0001',
    'items': [{'identifier': 'spares-north', 'quantity': 2}],
})
desk.cancel_replenishment('mechanic-zhang', {'order_id': 'RP-0001', 'reason': '机台修复'})
desk.expire_replenishment({})
desk.replenishment_order('reader', 'RP-0001')
desk.replenishment_balances('spares-north')
```

脱离检索台的轻量封装：`loomclip.replenishment.ReplenishmentDesk(path, settings, clock=...)`
（方法 `load_stock / issue / confirm_pickup / cancel / expire / order / balances / list_orders`）。
纯规则可单测：`loomclip.replenishment.allocation.plan_issue / allocate_free / adjudicate / build_sources`。
兼容命名：`loomclip.replenishment_slip` 包、`loomclip.replacement_slip.service.ReplenishmentSlipService`。

### HTTP

| 方法与路径 | 说明 |
|---|---|
| `POST /api/replenishment/orders`（别名 `/slips`、`/issue`） | 签发补件单 |
| `GET /api/replenishment/orders?order_id=…`（或 `/orders/<id>`） | 回读原单；不带 id 列单 |
| `POST /api/replenishment/pickups`（别名 `/confirm`） | 仓库确认实领（确认号幂等） |
| `POST /api/replenishment/cancellations`（别名 `/cancel`） | 撤单，退回未领占位 |
| `POST /api/replenishment/expire` | 超期扫描退回 |
| `GET /api/replenishment/balances?identifier=…` | 可发余量 |
| `POST /api/admin/stock`（需 `SEARCH_OPERATOR_KEY`） | 登记库存 |
| `POST /api/spares/replenish`、`POST /api/spares/pickup`、`POST /api/spares/cancel-order`、`GET /api/spares/replenishment?order_id=…` | 检索入口下的等价别名 |

鉴权与 `/api/spares` 一致：无 Authorization 时为匿名 `reader`，也可用
`SEARCH_READER_KEYS` 配置的读者令牌；管理库存走 operator 令牌。错误体沿用
`{"error": code, "detail": ...}`，常用码：`order_conflict`、`confirmation_conflict`、
`order_missing`(404)、`order_closed`、`pickup_exceeds_placeholder`、
`invalid_expiry`、`demand_required`、`stock_exhausted`。

### CLI

```sh
python3 -m loomclip replenish-demo          # 脚本化全流程走查（临时库、固定时钟）
python3 -m loomclip --db state/desk.sqlite3 stock sample_data/stock_register.json
python3 -m loomclip --db state/desk.sqlite3 replenish '剑杆夹头' --identifier spares-north \
    --quantity 3 --urgent --needle-gap 3.2 --request-id 不适用（用 --order-id）
python3 -m loomclip --db state/desk.sqlite3 replenish --input sample_data/replenish_request.json
python3 -m loomclip --db state/desk.sqlite3 pickup cfm.json
python3 -m loomclip --db state/desk.sqlite3 cancel-order RP-0001 --reason 机台修复
python3 -m loomclip --db state/desk.sqlite3 slip RP-0001
python3 -m loomclip --db state/desk.sqlite3 balances --identifier spares-north
python3 -m loomclip --db state/desk.sqlite3 expire
```

子命令别名：`replenishment/补件`、`confirm-pickup/实领`、`cancel/撤单`、
`order/补件单`、`余量`、`超期`、`库存`、`补件演示`。

## 补件结果关键字段

```json
{
  "order_id": "RP-0001", "status": "issued", "outcome": "claim_issued",
  "urgent": true, "priority": 20, "expires_at": 1780002200,
  "demand": {"identifier": "spares-north", "quantity": 4},
  "requested_quantity": 4, "allocated_quantity": 4, "claimable_quantity": 4,
  "shortage_quantity": 0,
  "lines": [
    {"line_no": 1, "identifier": "spares-north", "role": "arbitrated_transfer",
     "allocated_quantity": 3, "claimable_quantity": 3,
     "basis_code": "arbitration_transfer",
     "basis": "并发争用最后一批 … 裁定原单 RP-A 第 1 行的未领占位 3 件腾给本急修单",
     "contributions": [{"kind": "arbitration_transfer", "quantity": 3,
                        "ref_order_id": "RP-A", "ref_line_no": 1}]}
  ],
  "arbitrations": [{"identifier": "spares-north", "transferred": 3,
                    "decisions": [{"order_id": "RP-A", "action": "transfer",
                                   "basis_code": "urgent_repair_preempts_hold",
                                   "basis": "..."}]}],
  "balances": {"spares-north": {"on_hand": 3, "reserved": 3, "available": 0}},
  "basis_summary": ["第1行 spares-north 可领 3 件：…", "并发仲裁：…腾给急修单 …"]
}
```

## 测试

`tests/test_replenishment.py`（27 个用例）覆盖：签发占位与同号重试稳定、
实领立即扣账与确认号幂等/冲突、撤单只退未领、超期扫描与惰性过期、
合格推荐凑量、报缺、不合格候选剔除、中文字段别名、`items` 明细形态、
急修/普通/优先级/同优先级/临期保护五类仲裁裁定、纯仲裁排序、
检索入口端到端凑量、HTTP 全流程与别名、HTTP 双急修并发争用不变量、
8 线程并发签发不超卖（重复压测）、CLI 走查与子进程库存/补件闭环。
