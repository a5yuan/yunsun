# 子系统：工作台 SQLite 存储

## 职责

- `src/storage/workspace_store.py`：在 `BOSS_DATA_DIR` 对应的数据根下管理
  `workspace.sqlite3` 的首次建库、版本迁移、升级前在线备份和恢复。
- `src/storage/migrations/NNN_*.sql`：发行包内的有序迁移清单。
- `scripts/check_ys08.py`：`prepare` / `status` / `restore` 三个 CLI 入口。

不负责：岗位/复核等业务表设计（YS-09 另立工单）、岗位导入、
配置/密钥/登录资料/简历原件的存储、统计 JSONL 的恢复。目标表
（`goals` / `goal_versions`）由 YS-10 的 `0002_goals.sql` 建立，读写入口见
[goals.md](goals.md)。工作台库只是新的 SQLite 事实存储入口，不改变旧用例的
写入方（ADR-0020 决策 10、13）。

## 不变量

- **数据根唯一**：库路径只由 `src.app_paths.data_root()` 决定，库名固定
  `workspace.sqlite3`。CLI/GUI 不能指定任意数据库路径，也不能传入 SQL。
- **迁移只来自发行包**：清单按 `NNN_*.sql` 的数字前缀排序；编号允许跳号，
  但重复编号、未知编号、缺少前置版本、脚本摘要变化一律停止。
- **版本一行**：每个版本在 `schema_migrations` 只允许一行；
  `checksum` 是脚本字节的 SHA-256 小写 hex，`applied_at` 是 UTC Unix 整数秒。
- **空库才补建**：库里已有业务表却没有版本记录时返回 `UNTRACKED_SCHEMA`，
  不补签、不擅自迁移。
- **升级前必须备份**：用 SQLite 在线备份 API 生成独立快照，并做
  `integrity_check`、`foreign_key_check` 和版本核对；备份失败不升级。
- **一批一个写事务**：逐条 `execute` 迁移语句，不用可能提前提交的
  `executescript`；失败回滚整批。
- **提交后失败可回退**：提交后校验失败时关闭连接、隔离故障库，并按已验证
  快照恢复；损坏快照绝不覆盖当前库。
- **敏感数据不入库**：配置、密钥、登录资料、简历原件不读取、不复制进
  `.sqlite3` 或 `backups/`。

## 依赖方向

```
scripts/check_ys08.py / 将来的 GUI 启动器
        ↓
src.storage.workspace_store
        ↓
src.app_paths + Python 标准库（sqlite3 / hashlib / json / pathlib）
```

`workspace_store` 不 import `server.*`，也不 import `src.config`，避免启动期
读写用户配置。需要追踪时由调用方处理。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/storage/workspace_store.py` | `WorkspaceStore.prepare()` / `status()` / `restore()`，锁、迁移、备份、恢复 |
| `src/storage/migrations/0001_workspace_baseline.sql` | 只创建 `schema_migrations`，不建业务表 |
| `src/storage/migrations/0002_goals.sql` | YS-10：`goals` 与 `goal_versions`（硬条件历史） |
| `scripts/check_ys08.py` | `prepare` / `status` / `restore <backup_id> [--force]` |
| `tests/test_ys08_workspace_store.py` | 空库、并发、故障注入、恢复与哨兵测试 |

## 目录与状态

```text
<BOSS_DATA_DIR>/
  workspace.sqlite3
  workspace.lock                 # 跨进程独占锁；不删除，避免 unlink 竞态
  backups/
    <backup_id>.sqlite3          # SQLite 在线备份快照
    <backup_id>.json             # backup_id / sha256 / created_at / versions
  workspace.sqlite3.failed-*     # 提交后校验失败的故障库（隔离保留）
  workspace.sqlite3.pre-restore-*# CLI 恢复前隔离的当前库（恢复失败会放回）
```

`prepare()` 返回：

- `state=ready`：`applied` 是本批版本；首次建库带 `created=true`，
  没有升级时 `backup_id=null`。
- `state=restored`：提交后校验失败但快照恢复成功；带
  `error=POST_COMMIT_CHECK_FAILED`、`backup_id`、`isolated`、
  `restored_versions`，`writable=true`。
- `state=error`：带稳定 `error` 码和 `detail`，`writable=false`。

常见错误码：`UNTRACKED_SCHEMA`、`UNKNOWN_VERSION`、`CHECKSUM_MISMATCH`、
`MISSING_MIGRATION`、`BACKUP_FAILED`、`BACKUP_CORRUPT`、`MIGRATION_FAILED`、
`DB_INTEGRITY_FAILED`、`DB_VERSION_CHECK_FAILED`、`POST_COMMIT_CHECK_FAILED`、
`RESTORE_FAILED`、`RESTORE_REQUIRES_FORCE`、`LOCK_TIMEOUT`、`DB_BUSY`。

## 升级与恢复流程

1. 取 `<data_root>/workspace.lock` 的跨进程独占锁（默认等 15 秒）。
2. 读取迁移清单并计算摘要；空库在**同目录临时文件**完成建库、迁移、
   完整性校验后再 `os.replace` 发布。
3. 已有库先校验 `schema_migrations` 结构、已登记版本、摘要和前缀关系；
   没有待执行脚本时只做完整性检查，不重复备份。
4. 有待执行脚本时先备份，再 `BEGIN IMMEDIATE`，逐条执行并按版本插入记录，
   提交前做外键检查、提交后做完整性和版本检查。
5. 提交后检查失败：隔离当前库，重新核对快照摘要与完整性后原子恢复；
   快照损坏则返回 `BACKUP_CORRUPT`，保留隔离文件，不覆盖。
6. `restore` 是显式动作：默认拒绝覆盖快照之后新增的版本或写入，必须
   `--force` 才能覆盖；恢复失败会把隔离的当前库放回。

## 已知陷阱

- **不要用文件拷贝代替 SQLite 在线备份**：主文件在写事务中可能不自洽，
  必须走 `sqlite3.Connection.backup()`。
- **不要用 `executescript` 执行迁移**：它会提前提交，破坏“整批一个事务”。
- **同一秒的升级也算“快照之后有写入”**：`applied_at` 是整数秒，
  `restore` 用 `>=` 判断，保守地要求 `--force`。
- **快照之后的业务写入也要 `--force`**：备份元数据记录源库
  `source_mtime_ns`，当前库文件更新过就拒绝直接覆盖。
- **崩溃恢复边界**：`schema_migrations` 和完整性检查就是持久化状态；每次
  `prepare()` 都会重新校验，失败时 `writable=false`。同一次 `prepare()` 内的
  提交后校验失败会自动隔离并恢复；若进程在提交后、校验前崩溃，下次启动会
  拒绝写入，需人工 `restore` 最近快照（当前没有单独的阶段标记文件）。
- **锁文件不能删**：另一个进程可能正持有已被删除文件的句柄；删除会造成
  两个进程各自锁住不同 inode。
- **`status` 是只读 URI**：若库有热日志需要恢复，只读打开可能失败；此时
  先运行 `prepare` 或带写权限打开完成恢复。
- **`0001` 故意不建业务表**：`goals` / `jobs` 的结构由 YS-10、YS-09 决定，
  本单只登记版本，避免抢设计。

## 测试方式

```powershell
# 定向回归（16 条）
& "D:\桌面\AI项目\boss-helper\.venv\Scripts\python.exe" scripts/run_tests.py tests.test_ys08_workspace_store -v

# 隔离目录下的 CLI 演练
$env:BOSS_DATA_DIR='D:\tmp\bh-delta-r2-evidence\data'
$env:BOSS_APPDATA_DIR='D:\tmp\bh-delta-r2-evidence\appdata'
python scripts/check_ys08.py prepare
python scripts/check_ys08.py status
python scripts/check_ys08.py prepare
```

测试全部使用临时迁移清单和假数据，不真实联网、不真实发送。故障注入覆盖
备份失败、第二条 DDL 失败、提交后校验失败、损坏快照和 `UNTRACKED_SCHEMA`。
