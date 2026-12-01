> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 巡演道具增量索引

巡演道具库管理员在处理跨剧场移库与撤回的巡演道具卡时，需要获得保留冻结单的在库道具检索代际。本服务包含样本登记、变更发布、查询裁决和运行回执，适合在本地进行班次重放。

## 运行演示

使用 Python 3.11。从项目根目录运行以下命令。

```sh
export PYTHONPATH=src
python3 -m propreturn demo
python3 -m propreturn demo --degraded
python3 -m unittest
```

第二条演示发布迟到修订、隔离坏行和撤回旧条目，输出前后决定、采用的版本和退化原因。演示使用临时目录。若环境已预置 pytest，可再运行 `pytest -q`。日常操作可用 `publish`、`hold`、`rollback`、`outcome`、`find-prop` 和 `citation` 子命令，参数接受 JSON 文件或标准输入。`citation` 复核提示单从道具卡摘出的句子：只认当前签发修订，修订对不上时按正文事实决定沿用（返回当前修订与当前文字）或拒签；同一摘录重试只回放原回执，代际变化后按新状态重新裁决。

## HTTP

```sh
docker compose up -d --build
curl -fsS http://127.0.0.1:18201/healthz
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/register.json http://127.0.0.1:18201/releases
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/request.json http://127.0.0.1:18201/find-prop
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/citation.json http://127.0.0.1:18201/citation
```

`GET /routes` 列出入口（含 `POST /citation`）。`citation` 请求携带 `at`、`document`、`version`（所持内容版本钉）、`revision`（提示单摘句对应的卡片修订）以及摘句 `quote` 或旧排版区间 `start/end`；成功返回当前 `revision`、当前正文 `quote` 与落点，修订跨版且摘句仍在当前正文中时 `status` 为 `carried`，正文已改写无法沿用时返回 409 `CITATION_NOT_CARRIABLE`，道具撤回、停办、冻结或扫描链不全时返回 404 `NO_CURRENT_CITATION`。两个本地 SQLite 数据库使用 WAL，容器将状态写入专用数据卷；宿主机端口仅监听本机。HTTP 面向受信任的运营调用方，角色声明由受信任的调用方提供，服务部署在受保护的本地网络中。调用方需先核验用户身份再传入相应角色。`GET /activity` 可查看代际和当天最近的决定编号。

- [接口契约](docs/SPEC.md)
- [模块与故障回归](docs/DEPTH.md)
