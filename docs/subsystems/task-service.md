# 子系统：任务服务（task_service）

## 职责

- `src/task_service.py`：任务的创建（幂等）、暂停/恢复、步骤检查点、快照与扫描、
  用户接管（`takeover`）。
- `src/storage/migrations/0004_tasks.sql`：`tasks`（任务头）与 `task_steps`（步骤序列）。
- `server/app.py` 末尾任务段：`GET/POST /api/tasks`、`GET /api/tasks/{id}`、
  `POST /api/tasks/{id}/pause`、`POST /api/tasks/{id}/resume`、
  `POST /api/tasks/{id}/takeover`。

不负责：调用适配器、调度、重试退避、外部动作审批、结果核实和 GUI 进度页。
任务描述「一次执行」，计划固定目标版本与步骤顺序；它不等于目标，也不等于
一次对外操作（ADR-0020 决策 09、15）。

## 不变量

- **幂等按输入判定**：同 `id` 同输入返回原任务，不新建、不改 rev；
  同 `id` 异输入返回 `409 INPUT_CHANGED`。输入指纹 = 任务头
  （`goal_id` / `goal_version` / `platform` / `owner`）+ 步骤动作顺序。
- **平台互斥走共享占用表**：`start` / `resume` 用
  `Occupancy.acquire(platform, task_id, "task")`；冲突返回 `409 PLATFORM_BUSY`。
  `done` / `failed` / `paused` 都释放占用，跨平台互不阻塞。
- **暂停先落盘**：`pause` 在事务提交后才返回；返回前数据库已是 `paused`。
  暂停后 `advance` 返回 `409 TASK_NOT_RUNNING`，不会偷偷推进下一步。
- **接管原子切归属**：`takeover(task_id, rev)` 在同一事务里把
  `owner` 改为 `manual`、`state` 改为 `draining`、`rev+1`，删除
  `dispatch_queue` 行，把该任务的 `pending` / `approved` 审批改为 `invalid`，
  并写 `audit_events`。不释放平台占用：用户可能正在同一浏览器收尾。
  重复接管返回现状；其他操作改过 rev 时返回 `409 REV_CONFLICT`。
- **修订号是乐观锁**：`pause` / `resume` / `advance` 的条件更新必须恰好命中
  一行；不匹配返回 `409 REV_CONFLICT` 和 `current_rev`。
- **同一任务最多一个 running 步骤**：迁移里的部分唯一索引
  `one_running_step` 兜底；暂停时在途步骤保持 `running`，表示「本步正在收尾」，
  不声称已撤销。
- **重启只读**：`scan()` 只返回 `done` / `failed` 之外的任务快照，不恢复执行、
  不重新占平台；恢复必须由调用方显式 `resume(id, rev)`。
- **经 YS-08 入口建库**：首次读写前调用 `WorkspaceStore.prepare()`；服务不自行
  指定数据库路径或 SQL 文件。
- **时间统一 UTC Unix 整数秒**；`created_at` 建任务时固定，`updated_at` 每次
  成功写操作更新。

## 状态

```text
start ──> running (rev=0, 第 1 步 running)
            │ pause(rev)              │ advance 最后一步 / finish
            ▼                        ▼
         paused (rev+1)          done | failed (rev+1)
            │ resume(rev)            （释放占用）
            ▼
         running (rev+1)

takeover(rev) ──> draining (rev+1, owner=manual)
                    （删队列项、作废未消费审批；不释放占用；
                      不能 resume，也不会被调度器再次派发）
```

`queued` 由调度器消费，`draining` 由 `takeover` 产生；`blocked` 仍预留。

## 快照契约

```json
{"id":"t1","rev":4,"state":"paused","owner":"assistant","draining":false,
 "completed":[1],"next":2,"updated_at":1800000000}
```

- `completed`：已提交步骤的 `seq` 升序；
- `next`：第一个非 `done` 步骤，全部完成时为 `null`；
- `owner`：`manual` 或 `assistant`；`draining`：是否已由用户接管；
- `GET /api/tasks` 用 `scan()`：只列未完成任务，按 `updated_at` 倒序。

错误响应统一 `{"ok":false,"error":<文案>,"code":<稳定错误码>,...}`：

| code | HTTP | 含义 |
|---|---|---|
| `INVALID_REQUEST` / `INVALID_FIELD` | 400 | 请求体或字段不合法 |
| `NOT_FOUND` | 404 | 任务不存在 |
| `INPUT_CHANGED` | 409 | 同 id 但输入不同 |
| `REV_CONFLICT` | 409 | 预期修订号已过期 |
| `PLATFORM_BUSY` | 409 | 平台被其他任务占用 |
| `TASK_NOT_RUNNING` / `TASK_NOT_PAUSED` / `TASK_FINISHED` | 409 | 当前状态不允许该操作 |
| `NOT_ASSISTANT_TASK` | 409 | 只有助手任务可以接管 |
| `NO_RUNNING_STEP` / `NO_PENDING_STEP` | 409 | 步骤序列被并发修改 |
| `WORKSPACE_NOT_READY` | 503 | 工作台库不可用 |

## 依赖方向

```
server/app.py → src/task_service.py → src/occupancy.py
                                   → src/storage/workspace_store.py → src/app_paths.py
```

`task_service` 不导入 `server/`、采集器、AI 或浏览器模块。迁移编号 `0004`
已锁定；`0003` 留给并行工单，编号允许跳号（`load_migrations` 支持）。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/task_service.py` | `TaskService`、`TaskError`、输入规范化与检查点事务 |
| `src/storage/migrations/0004_tasks.sql` | 两张表、部分唯一索引、恢复索引 |
| `server/app.py` | 文件末尾任务段，先于静态目录挂载注册 |
| `tests/test_ys11_tasks.py` | 16 条离线用例：服务层 + API + 旧库升级 |
| `tests/test_ys13_scheduler.py` | 接管与调度联动：rev 冲突、审批作废、重启不重复 |

## 已知陷阱

- 路由必须注册在 `app.mount("/", StaticFiles(...))` **之前**，否则被静态
  挂载吞掉。
- 幂等比较只看任务头和动作顺序：只改步骤里的 `kind` 不会触发
  `INPUT_CHANGED`。风险分类应由操作注册表判定（B 切片），不能信任传入值。
- `resume` 的占用检查在写事务之外先做一次，事务内复查 rev；两步之间被抢占
  时返回 `PLATFORM_BUSY` 或 `REV_CONFLICT`，都不会留下半恢复状态。
- `draining` 状态由 `0009_scheduler.sql` 重建 `tasks` / `task_steps` 后加入；
  不要改回 `paused`，否则会丢失「已由用户接管」的归属事实。
- 接管后 `pause` 只返回现状，不改写状态；`resume` / `advance` 都会拒绝。
- 不要用 `executescript` 应用迁移（见 `workspace_store.split_sql_statements`）。

## 测试方式

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys11-tasks/data BOSS_APPDATA_DIR=D:/tmp/bh-ys11-tasks/appdata \
python -m pytest tests/test_ys11_tasks.py -q
```

真实 HTTP 证据见 `docs/evidence/ys-11-tasks.md`（隔离目录 + curl 全流程 + 重启扫描）。
