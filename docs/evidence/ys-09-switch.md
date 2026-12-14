# YS-09-B 历史切换与单写锁：证据

日期：2026-12-14
分支：`legion/delta-r5`
隔离目录：`D:/tmp/bh-delta-r5-evidence-run`
说明：只用假岗位（`enc-1` / `enc-2`、甲公司）和假 `tracking.json`；
未启动浏览器、未联网、未发送任何消息。`BOSS_DATA_DIR` 与
`BOSS_APPDATA_DIR` 均指向上述临时目录。

## 1. 同批 stage 两遍、activate 一次

源文件：

```text
output/boss/jobs_2026-12-01.json   # enc-1 后端工程师、enc-2 数据工程师
output/boss/tracking.json          # enc-1=applied，enc-2=shortlisted
```

真实输出：

```text
inspect#1 {"batch_id": "b95fd8d0837e4ddd0", "can_switch": false, "diffs": 2, "jobs": 2}
stage#1 {"jobs": 2, "occurrences": 2}
stage#2 {"jobs": 2, "occurrences": 2, "same_occurrences": true}
inspect#2 {"batch_id": "b95fd8d0837e4ddd0", "can_switch": true, "diffs": 0, "jobs": 2}
activate {"activated_at": 1797245040, "batch_id": "b95fd8d0837e4ddd0", "platforms": ["boss"], "writer": "sqlite"}
activate#2 ALREADY_ACTIVE
route#boss {"activated_at": 1797245040, "batch_id": "b95fd8d0837e4ddd0", "platform": "boss", "writer": "sqlite"}
```

第二次 stage 的 `job_occurrences`（文件位置 + `batch_id`）与第一次完全相同；
activate 在同一事务里写 `history_route(platform='boss', writer='sqlite')`，
重复调用只得到 `ALREADY_ACTIVE`。

## 2. 切换后旧写入被拒，读仍可用

```text
legacy-write-after-switch {"ok": false, "error": "WRITER_LEGACY_DISABLED", "code": "WRITER_LEGACY_DISABLED"}
legacy-read {"enc-1": {"note": "已投", "status": "applied"}, "enc-2": {"note": "待投", "status": "shortlisted"}}
```

`set_tracking` 在写 `tracking.json` 前持 `workspace.lock` 复查路由；
`writer='sqlite'` 时直接返回错误码，不改写盘文件。`list_tracking` 仍能读旧
状态库，服务层读不因切换而中断。

## 3. rollback 保留切换后新增记录

activate 后直接向新表插入一条 `job-new / enc-new / submitted=1`，再执行
`rollback('boss')`：

```text
rollback {"activated_at": 1797245040, "batch_id": "b95fd8d0837e4ddd0", "platform": "boss", "writer": "legacy"}
kept-new-row [{"source_id": "enc-new", "submitted": 1}]
restart-route {"activated_at": 1797245040, "batch_id": "b95fd8d0837e4ddd0", "platform": "boss", "writer": "legacy"}
```

回退只改路由，不删 `jobs` / `job_occurrences` / `job_reviews`。新建
`HistoryMigration()` 实例仍读到 `legacy` 路由，证明路由不在内存里。
回退后 stage / discard 会被 `ROLLBACK_PROTECTED` / `ALREADY_ACTIVE` 挡住，
避免旧快照覆盖保留记录。

## 4. discard 只删候选，不删源文件

在另一个隔离根（`bh-delta-r5-evidence-run/discard`）stage 一条假岗位后取消：

```text
discard {"batch_id": "b577e8b7e82deeb26", "discarded": 1, "occurrences": 1}
discard-left {"jobs": 0, "occurrences": 0, "source_exists": true}
```

`discard` 按 `job_occurrences.batch_id` 删该批候选，再清没有 occurrence 的
`jobs` / `job_reviews`；`jobs_*.json` / `tracking.json` 保持原样。

## 5. 自动化回归

```powershell
scripts/run_tests.py tests.test_ys09_switch tests.test_ys09_history_migration -v
```

结果：26 条全绿（新增 15 条 + A 切片 11 条）。新增用例如下：

- 同批 stage 两遍后 activate，路由与 occurrence `batch_id` 正确。
- 交换两个岗位的提交标记：批次摘要变化，activate 返回 `SOURCE_CHANGED`。
- 候选区被直接改动：`can_switch=false`，activate 返回 `DIFF_BLOCKED`。
- stage 后源文件变化：activate 返回 `SOURCE_CHANGED`，不写路由。
- 两个线程同时 activate：恰好一个 `ok`、一个 `ALREADY_ACTIVE`，路由只有一行。
- 切换后 `set_tracking` 返回 `WRITER_LEGACY_DISABLED`，tracking 文件散列不变；
  `list_tracking` 仍可读；rollback 后旧写入恢复。
- rollback 保留切换后新增岗位/复核记录，重启后路由仍是 `legacy`。
- discard 只删候选，源文件保留；兼容 0008 之前没有 `batch_id` 的候选。
- 两个平台同一批 activate；rollback 只影响指定平台。
- 四条新 API 路由：activate / rollback / route / discard 的成功与 409 分支。
- `0008` 把旧单行路由迁到 `boss` 平台行，并给 occurrence 补 `batch_id`。

## 6. 边界

- 前端历史页还没接切换/回退/取消按钮，Echo R2 使用本切片定死的路由。
- `list_tracking` 仍读旧 `tracking.json`；B 切片只保证读可用，SQLite 权威读
  留给后续接线。
- 采集器等其他旧写入方尚未统一接入 `history_route`；本切片先封住复核
  服务的 `set_tracking` 路径。
