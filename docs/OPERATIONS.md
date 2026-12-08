# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。
容器内 CLI 和 HTTP 共享同一卷上的 SQLite 文件。

## 备份内容对照

`inspect-snapshot` 只核对单份备份的摘要、完整性与行数；判断同一批账簿两次
检查之间内容是否变化，使用对照入口：

```sh
python3 -m service --db state/service.sqlite3 compare-snapshots \
  state/backup-01.sqlite3 state/backup-02.sqlite3
python3 -m service inspect-snapshot state/backup-02.sqlite3 --against state/backup-01.sqlite3
```

两份备份按**业务内容**对照（当前发布版次的 `published_record` 与暂存稿
`packet_mutation`），不比较文件字节，因此重新导出的同内容备份不会误报。
输出只有一个权威结论：`verdict` 为 `unchanged`（未变）或 `changed`（已变），
并附 `verdict_text`。已变时 `first_affected` 给出排序最前的受影响对象：
`kind=published_record` 时 `id` 为发布记录（账簿表）标识；
`kind=staging_draft` 时给出 `packet`、`position` 与 `record`。
`published_changes`、`staging_changes` 列出全部分层差异（超过 500 条时
`differences_truncated=true`，计数仍精确）。

内容口径是系统裁定并持久化的策略，可用 `--scope` 选择：

| scope | 含义 | 对应诉求 |
| --- | --- | --- |
| `published`（默认） | 仅当前发布版次的发布记录计入内容；未生效暂存不触发变更 | 审计组 |
| `all` | 发布记录与已受理暂存稿都计入，暂存变动即已变 | 档案组 |
| `staging` | 仅对照暂存稿 | 档案专项 |

无论哪种口径，暂存层变动都会出现在 `staging_changes` 中。每条结论记录
`scope`、`policy` 与 `content_policy`，旧结论可随时回查：

```sh
python3 -m service --db state/service.sqlite3 backup-comparisons            # 本批次分页
python3 -m service --db state/service.sqlite3 backup-comparisons --current  # 当前结论
python3 -m service --db state/service.sqlite3 backup-comparisons --id <id>   # 单条旧结论
python3 -m service --db state/service.sqlite3 switch-comparison <id>         # 切换当前结论
```

对照台账建在 `--db` 指向的服务库中（`backup_comparison` 与
`backup_comparison_current` 表），CLI 与 HTTP 动作
`compare-backup-snapshots`、`backup-comparison-history`、
`switch-backup-comparison` 共用。同一对照的键由两侧文件 SHA-256、口径与
内容摘要派生；也可用 `--comparison-id` 指定幂等键。重试同一对照返回原结论且
不新增记录；同一标识绑定不同检查会得到 409 `comparison_reused`。新结论插入
与批次当前指针切换在同一事务提交，切换失败（例如指向不存在的结论返回 404
`comparison_unknown`，或事务内错误）整体回滚，批次保留旧版当前结论。

性能边界：12 张账簿的批次，两次完整对照（含打开并校验两份备份）在常规容器
内为毫秒级，验收要求 1 秒以内返回。对照只读取备份文件（`mode=ro&immutable=1`
并执行 `PRAGMA quick_check`），不会修改备份。
