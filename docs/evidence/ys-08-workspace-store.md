# YS-08 工作台 SQLite 初始化、迁移与备份：证据

日期：2026-12-14
分支：`legion/delta-r2`
隔离目录：`D:/tmp/bh-delta-r2-evidence`、`D:/tmp/bh-delta-r2-drill`

## 1. 空库建库 + 重复启动

```powershell
$env:BOSS_DATA_DIR='D:\tmp\bh-delta-r2-evidence\data'
$env:BOSS_APPDATA_DIR='D:\tmp\bh-delta-r2-evidence\appdata'
python scripts/check_ys08.py prepare
python scripts/check_ys08.py status
python scripts/check_ys08.py prepare
```

真实输出（节选）：

```json
--- prepare #1 ---
{
  "state": "ready",
  "applied": [1],
  "backup_id": null,
  "checked_at": 1797232749,
  "writable": true,
  "db_path": "D:\\tmp\\bh-delta-r2-evidence\\data\\workspace.sqlite3",
  "created": true
}
--- status ---
{
  "state": "ready",
  "db_path": "D:\\tmp\\bh-delta-r2-evidence\\data\\workspace.sqlite3",
  "checked_at": 1797232749,
  "versions": [1],
  "pending": [],
  "backups": []
}
--- prepare #2 ---
{
  "state": "ready",
  "applied": [],
  "backup_id": null,
  "checked_at": 1797232750,
  "writable": true,
  "db_path": "D:\\tmp\\bh-delta-r2-evidence\\data\\workspace.sqlite3"
}
```

数据库核对：

```text
[[1, 64, "integer", 1797232749]]
[('ok',)]
[]
```

含义：每个版本只一行；checksum 长度 64；`applied_at` 是整数秒；
`integrity_check` 为 `ok`，`foreign_key_check` 无输出。

## 2. 故障注入与回退演练

演练脚本（临时目录，不提交仓库）依次制造四类故障：

1. 备份目录被普通文件占住 → 备份失败，不升级；
2. 修复后升级到 v2 → 生成快照；
3. 篡改快照字节 → 恢复被拒绝，当前库字节不变；
4. 提交后校验失败 → 隔离故障库、按快照恢复、再次启动可继续升级。

真实输出：

```json
{
  "fresh": {"state": "ready", "applied": [1], "backup_id": null, "writable": true},
  "backup_failure": {
    "state": {
      "state": "error",
      "applied": [],
      "backup_id": null,
      "writable": false,
      "error": "BACKUP_FAILED",
      "detail": "无法创建备份目录: [WinError 183] 当文件已存在时，无法创建该文件。: 'D:\\\\tmp\\\\bh-delta-r2-drill\\\\run-0kfkg7px\\\\data\\\\backups'"
    },
    "versions": [1],
    "rows": ["keep-me"]
  },
  "upgrade": {"state": "ready", "applied": [2], "backup_id": "20261214T071950Z-c79ca9ae46e3", "writable": true},
  "upgrade_state": {"versions": [1, 2], "rows": ["keep-me"]},
  "corrupt_restore": {
    "state": "error",
    "writable": false,
    "error": "BACKUP_CORRUPT",
    "detail": "快照摘要不一致"
  },
  "corrupt_db_unchanged": true,
  "post_commit_failure": {
    "state": "restored",
    "backup_id": "20261214T071950Z-0014f0ce887a",
    "writable": true,
    "error": "POST_COMMIT_CHECK_FAILED",
    "detail": "DB_INTEGRITY_FAILED: drill",
    "isolated": "D:\\tmp\\bh-delta-r2-drill\\run-0kfkg7px\\data\\workspace.sqlite3.failed-20261214T071950Z-d363d927",
    "restored_versions": [1, 2]
  },
  "after_restore": {
    "versions": [1, 2],
    "rows": ["keep-me"],
    "isolated": ["workspace.sqlite3.failed-20261214T071950Z-d363d927"]
  },
  "retry": {"state": "ready", "applied": [3], "backup_id": "20261214T071950Z-33a47c7f347e", "writable": true},
  "retry_state": {"versions": [1, 2, 3], "rows": ["keep-me"]}
}
```

结论：

- 备份失败时版本仍是 `[1]`，业务行 `keep-me` 未受影响；
- 篡改快照返回 `BACKUP_CORRUPT`，`corrupt_db_unchanged=true`；
- 提交后校验失败时恢复点为 v2，故障库以 `.failed-*` 隔离保留；
- 恢复后再次 `prepare()` 能继续应用 v3，业务行仍在。

## 3. 自动化回归

```powershell
& "D:\桌面\AI项目\boss-helper\.venv\Scripts\python.exe" scripts/run_tests.py tests.test_ys08_workspace_store -v
```

真实结果：

```text
Ran 16 tests in 4.369s
OK
合计 16 个用例（不含子进程模块），全绿
```

覆盖点与用例对照：

| 工单验收点 | 用例 |
|---|---|
| 空库启动两次，每版本一行 | `test_empty_db_prepare_twice_keeps_one_row_per_version` |
| 两进程并发，每版本只登记一次 | `test_two_processes_register_each_version_once` |
| 备份失败不升级 | `test_backup_failure_leaves_old_version_and_rows` |
| 第二条 DDL 失败整批回滚 | `test_second_ddl_failure_rolls_back_whole_batch` |
| 提交后校验失败隔离并恢复 | `test_post_commit_check_failure_isolates_and_restores_backup` |
| 损坏快照拒绝覆盖 | `test_corrupt_backup_restore_is_refused_without_touching_db` |
| 假配置/凭据哨兵不入库、不入备份 | `test_fake_config_and_credentials_never_enter_db_or_backup` |
| 已有业务表无版本记录 | `test_existing_business_table_without_versions_is_untracked` |
| 摘要变化 / 未知版本停止 | `test_changed_migration_checksum_stops_before_upgrade`、`test_unknown_recorded_version_stops` |
| CLI `prepare` / `status` / `restore` | `test_cli_prepare_and_status`、`test_cli_restore_roundtrip` |
| 快照后业务写入需 `--force` | `test_restore_rejects_business_write_after_backup` |

全量回归：

```text
Ran 932 tests in 54.817s
OK (skipped=10)
[node --test] 158 个 JS 用例通过
[单独子进程] tests.test_update_api
合计 932 个用例（不含子进程模块），全绿
```

备注：新 base 的 `tests/test_ys06_review_service.py` 依赖 `httpx2`，但仓库
`pyproject.toml` / `requirements.txt` 未声明；本次验证在 venv 里安装
`httpx2==2.18.1` 后通过。该问题不属于 YS-08 改动。

语法检查：

```text
python -m compileall -q src server main.py run_gui.py scripts/check_ys08.py
EXITCODE=0
```

## 4. 隔离说明

所有命令都先设置：

```powershell
$env:BOSS_DATA_DIR='D:\tmp\bh-delta-r2-*'
$env:BOSS_APPDATA_DIR='D:\tmp\bh-delta-r2-*'
```

测试内使用 `tempfile.TemporaryDirectory(dir="D:/tmp", prefix="bh-delta-r2-test-")`，
假数据使用 `SENTINEL-YS08-7f4c1d` / `keep-me`，未读取真实
`%APPDATA%`、未联网、未发送。
