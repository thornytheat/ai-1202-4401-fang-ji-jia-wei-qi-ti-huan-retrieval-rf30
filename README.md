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
