> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 纺机夹纬器替换检索

织造厂机修领班提交夹纬器停机补件单，服务返回尺寸兼容的夹纬器替换料号。每条建议带有效版本、检索来源和观测状态。磨损公差、直替原件和通用件按规则校核。

## 本地运行

```sh
export PYTHONPATH=src
python3 -m loomclip demo
python3 -m loomclip demo --dirty
python3 -m unittest
pytest -q
```

`demo --dirty` 使用独立的临时库，先查询登记册，再签发含错误行的增量、变更限制与观测值，最后展示变化前后的结果与拒绝原因。

## 查询与发布

```sh
python3 -m loomclip seed
python3 -m loomclip spares '剑杆夹头' --request-id local-example
python3 -m loomclip versions
python3 -m loomclip serve --seed
```

`--input` 可以读取由 `working_register.json` 的 `query` 对象另存的请求。`load` 接收登记、签发、恢复、词典、限制和观测 JSON。

## Compose

```sh
docker compose up --build -d
curl -fsS http://127.0.0.1:18200/healthz
curl -fsS http://127.0.0.1:18200/routes
docker compose exec app python3 -m loomclip demo --dirty
docker compose exec app python3 -m unittest
docker compose down
```

使用 `POST /api/spares` 提交查询，`GET /api/spares/receipt?request_id=…` 回读判断，`POST /api/spares/feedback` 记反馈。变更接口需要 `SEARCH_OPERATOR_KEY`。通过 `SEARCH_READER_KEYS` 配置可读取授权条目的身份。两项均由环境注入。查询与管理的字段字典见 [接口与运行数据](docs/SPEC.md)。

## 停机补件单（余量分配与并发仲裁）

从同一检索入口的合格推荐出发，按仓库可发余量出补件单：签发即占位，仓库确认实领立即扣账，同确认号重试只生效一次，原单照旧可查；撤单或超期只退回未领占位；单一料号不足时按合格推荐料号凑量，凑不齐报缺；两张单并发争最后一批件时由系统按急修/优先级/临期规则裁定占位留在原单还是腾给急修，结果写清可领数量与依据。完整口径见 [补件单约定](docs/REPLENISHMENT.md)。

```sh
python3 -m loomclip replenish-demo                       # 全流程脚本走查（临时库）
python3 -m loomclip --db state/desk.sqlite3 stock sample_data/stock_register.json
python3 -m loomclip --db state/desk.sqlite3 replenish --input sample_data/replenish_request.json
python3 -m loomclip --db state/desk.sqlite3 slip RP-EXAMPLE-0001
```

HTTP 入口：`POST /api/replenishment/orders`、`GET /api/replenishment/orders?order_id=…`、`POST /api/replenishment/pickups`、`POST /api/replenishment/cancellations`、`POST /api/replenishment/expire`、`GET /api/replenishment/balances`，以及 `/api/spares/replenish` 等别名；库存登记走 `POST /api/admin/stock`（operator key）。

```sh
.venv/bin/python -m pytest -q tests/test_replenishment.py
```
