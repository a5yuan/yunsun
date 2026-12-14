# YS-09-A 历史检查与候选导入：证据

日期：2026-12-14
分支：`legion/delta-r4`
隔离目录：`D:/tmp/bh-delta-r4-evidence-run`
说明：只用假岗位（`enc-1` / `enc-2`、甲公司/乙公司）和假 `tracking.json`，
未启动浏览器、未联网、未发送任何消息。`BOSS_DATA_DIR` 与
`BOSS_APPDATA_DIR` 均指向上述临时目录。

## 1. 扫描与双次 stage

源文件：

```text
output/boss/jobs_2026-12-01.json   # enc-1 后端工程师、enc-2 数据工程师
output/boss/tracking.json          # enc-1=applied，enc-2=new
```

命令（一次性临时脚本，未入库；可复现的自动化版本见
`tests/test_ys09_history_migration.py`，运行时注入隔离目录）：

```powershell
$env:BOSS_DATA_DIR='D:/tmp/bh-delta-r4-evidence-run/data'
$env:BOSS_APPDATA_DIR='D:/tmp/bh-delta-r4-evidence-run/appdata'
python run_evidence.py
```

输出：

```text
inspect#1 {"batch_id": "b560b51de4e81bd7f", "can_switch": false, "diffs": 2, "files": ["output/boss/jobs_2026-12-01.json", "output/boss/tracking.json"], "jobs": 2, "platforms": [{"files": 1, "jobs": 2, "platform": "boss"}], "unrecognized": 0}
stage#1 {"batch_id": "b560b51de4e81bd7f", "jobs": 2, "occurrences": 2, "staged": ["output/boss/jobs_2026-12-01.json", "output/boss/tracking.json"]}
db#1 {"occurrences": [["output/boss/jobs_2026-12-01.json", 0], ["output/boss/jobs_2026-12-01.json", 1]], "reviews": [["boss", "enc-1", 0, 1], ["boss", "enc-2", 0, 0]], "versions": [1, 2, 3]}
stage#2 {"jobs": 2, "occurrences": 2}
db#2 {"occurrences": [["output/boss/jobs_2026-12-01.json", 0], ["output/boss/jobs_2026-12-01.json", 1]], "reviews": [["boss", "enc-1", 0, 1], ["boss", "enc-2", 0, 0]], "versions": [1, 2, 3]}
inspect#2 {"batch_id": "b560b51de4e81bd7f", "can_switch": true, "diffs": 0, "jobs": 2, "unrecognized": 0}
```

`db#1` / `db#2` 是去掉 `updated_at` 后的候选区快照：两次 stage 的岗位、
文件位置和 `drafted/submitted` 完全一致。首次 inspect 时候选区为空，
`diffs=2` 是两个待导入岗位，因此 `can_switch=false`；stage 后差异归零。
`schema_migrations` 已登记 `1/2/3`，`0003_history.sql` 由
`WorkspaceStore.prepare()` 正常应用。

## 2. 交换提交标记：总数不变仍阻断

把 `enc-1` 从 `applied` 改成 `new`、`enc-2` 从 `new` 改成 `applied`，
提交总数仍是 1：

```text
inspect#swap {"batch_id": "b543073e07448e14a", "can_switch": false, "diffs": [{"field": "submitted", "platform": "boss", "source": 0, "source_id": "enc-1", "target": 1}, {"field": "submitted", "platform": "boss", "source": 1, "source_id": "enc-2", "target": 0}], "jobs": 2}
```

批次号随 `tracking.json` 内容变化，两个岗位各产生一条 `submitted`
差异；`can_switch` 被阻断，没有按总数相等放行。

## 3. 源文件未被改动

```text
source_files {"jobs_exists": true, "tracking_exists": true, "jobs_hash_unchanged_after_stage": true, "tracking_hash_changed_only_for_manual_swap": true, "tracking_hash_unchanged_after_stage": true}
```

inspect 和 stage 都没有写、删源文件；`tracking.json` 的散列只在人工执行
交换步骤时变化。

## 4. 两条路由

用 `TestClient` 在同一隔离根下走接口（一次性临时脚本，未入库；
`BOSS_DATA_DIR=D:/tmp/bh-delta-r4-evidence-run/data-routes`）：

```text
GET /api/history/inspect 200 {"batch_id": "b1c88303e06900d2b", "can_switch": false, "checked_at": 1797243118, "diffs": [{"field": "job", "platform": "boss", "source": "present", "source_id": "enc-1", "target": "missing"}, {"field": "job", "platform": "boss", "source": "present", "source_id": "enc-2", "target": "missing"}], "files": ["output/boss/jobs_2026-12-01.json", "output/boss/tracking.json"], "jobs": 2, "platforms": [{"files": 1, "jobs": 2, "platform": "boss"}], "unrecognized": [], "writer": "legacy"}
POST /api/history/stage 200 {"jobs": 2, "ok": true, "staged": ["output/boss/jobs_2026-12-01.json", "output/boss/tracking.json"]}
GET /api/history/inspect (after stage) 200 {"can_switch": true, "diffs": 0, "jobs": 2}
POST /api/history/stage (stale) 409 {"detail": "源文件在检查后发生变化，请重新检查历史", "error": "SOURCE_CHANGED", "ok": false}
```

旧 `/review`、`/api/results`、`/api/tracking` 的响应未改；本次只新增
`GET /api/history/inspect` 和 `POST /api/history/stage`。

## 5. 自动化回归

```powershell
scripts/run_tests.py tests.test_ys09_history_migration -v
```

结果：11 条全绿。覆盖同批两遍同数、重复 occurrence 去重、跨平台同 ID
不串、只 `security_id` 进待核实、源文件未删、差异阻断、stale batch、
缺失复核行按差异处理、孤立 tracking 阻断，以及两条路由的响应。

## 6. 边界

- `activate` / `rollback` / 跨进程单写锁属于 YS-09-B（Echo R2），本切片未实现。
- `stage` 只写 `jobs` / `job_occurrences` / `job_reviews` 候选区；不写
  `history_route`，不切换写入方。
- 首次 inspect 的候选区为空，故 `can_switch=false`；stage 后重新 inspect
  才会通过。前端不应把首次扫描的「待导入岗位」当成冲突差异展示。
