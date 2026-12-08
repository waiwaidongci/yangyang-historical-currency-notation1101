# yangyang-historical-currency-notation

地方钱庄账簿复币记账符号进入服务后，由历史账册币制缩记释义流程输出按账簿时地定位的币制缩记候选。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/demo.sqlite3 compare-snapshots state/backup-a.sqlite3 state/backup-b.sqlite3
python3 -m service --db state/demo.sqlite3 backup-comparisons --current
python3 -m service --db state/demo.sqlite3 backup-comparisons --id <comparison_id>
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

### 备份对照结论

`compare-snapshots LEFT RIGHT` 对两份独立备份做**内容对照**而不是比较文件字节：两次检查只给出一个唯一结论 `verdict`（`unchanged`/`changed`，并附中文 `verdict_text` 为 `未变`/`已变`）。已变时 `first_affected` 指明排序上首个受影响的 `published_record`（发布记录）或 `staging_draft`（暂存稿），完整分层差异见 `published_changes` 与 `staging_changes`。同批 12 张账簿的两次对照在本机为毫秒级，预算要求 1 秒内返回。

对照结论写入 `--db` 同库的 `backup_comparison` 表，旧结论可用 `backup-comparisons` 或动作 `backup-comparison-history` 回查；同一对照（由两份快照摘要与口径派生的键，或 `--comparison-id`）重试只返回原结论（`created: false`、`replayed: true`），不新增记录。新结论与批次当前指针（`backup_comparison_current`）在同一事务内切换，切换失败整体回滚、保留旧版；也可用 `switch-comparison <id>` 显式切换，指向不存在的结论返回 404 且当前版本不变。

内容口径由系统定夺并随每条结论持久化（`scope`/`policy`/`content_policy`）：

- `published`（**系统默认裁定，审计组口径**）：只把当前发布版次的 `published_record` 算作内容；未生效暂存稿不触发变更，但暂存层变动仍列在 `staging_changes` 中供档案追溯。
- `all`（档案组口径）：已受理的暂存稿（`intake`/`packet_mutation`）与发布记录一起计入，暂存稿变动会使结论变为 `changed` 并指明该暂存稿。
- `staging`：只对照暂存稿。

`inspect-snapshot FILE --against OTHER`（亦接受 `--compare` 等别名）是现有校验入口上的对照快捷方式，等价于默认口径的 `compare-snapshots`，且仍先执行 `--sha256` 与完整性校验。HTTP 与 `call` 另提供 `compare-backup-snapshots`、`backup-comparison-history`、`switch-backup-comparison` 三个动作。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19802/health
docker compose down
```

Compose 默认绑定本机端口 19802，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  backup_compare.py  两份备份的内容对照、唯一结论与结论台账
  domain/           持久化业务状态、约束和计算
    decisions.py       Capture the operator's observed result and safely replay current evidence.
    journal.py         Prepare evidence packets and append immutable publication events.
    postings.py        Build structured posting keys incrementally from admitted evidence mutations.
    semantics.py       Resolve predecimal accounting expressions within the ledger's own currency rules.
    withdrawals.py     Maintain corrective incident overlays separately from immutable releases.
    workflow.py        Wire publication, operator review and online evidence retrieval.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)
