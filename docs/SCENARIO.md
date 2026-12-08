# 地方钱庄账簿复币记账符号的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`interpret-ledger-notation` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-ledger-table` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `activate-ledger-table` | `version` |
| 4 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 5 | `capture-ledger-reading` | `case`、`created` |
| 6 | `flag-evidence` | `incident_sequence` |
| 7 | `interpret-ledger-notation` | `outcome` |
| 8 | `replay-observation` | `result_changed`、`live_outcome` |
| 9 | `review-observation` | HTTP 409 |
| 10 | `clear-evidence` | `incident_sequence` |
| 11 | `stage-ledger-table` | `packet`、`accepted`、`rejected` |
| 12 | `activate-ledger-table` | `version` |
| 13 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 14 | `restore-ledger-table` | `version`、`restored_from` |
| 15 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 16 | `review-observation` | `verdict`、`ordinal` |
