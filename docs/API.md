# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 备份对照动作

备份对照的 CLI 入口见[运维说明](OPERATIONS.md#备份内容对照)；HTTP/`call` 暴露同一套
台账逻辑，路径参数为备份文件在服务端文件系统上的路径：

- `POST /v1/actions/compare-backup-snapshots`：入参 `left`/`right`（或
  `first`/`second`）两个快照路径，可选 `scope`（`published` 默认 / `all` /
  `staging`）、`batch`（默认 `default`）、`comparison_id`（幂等键）、
  `switch`（默认 `true`）。返回唯一 `verdict`（`unchanged`/`changed`）、
  `verdict_text`（`未变`/`已变`）、`first_affected`（首个受影响的
  `published_record` 或 `staging_draft`）、分层差异与 `comparison_id`；
  重试同一对照时 `created=false`、`replayed=true` 且不新增台账记录。
- `POST /v1/actions/backup-comparison-history`：`{"batch":"…"}` 分页返回旧结论
  （`after`/`limit`）；`{"id":"<comparison_id>"}` 回查单条完整结论；
  `{"current":true}` 返回该批次当前结论。
- `POST /v1/actions/switch-backup-comparison`：`{"batch":"…","comparison_id":"…"}`
  切换批次当前结论；标识不存在时返回 404 `comparison_unknown`，原当前版本不变。

快照文件不可读或未通过 SQLite 校验时返回 422 `snapshot_unavailable`；
显式对照标识绑定不同检查时返回 409 `comparison_reused`。
