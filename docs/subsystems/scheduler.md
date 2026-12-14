# 子系统：多目标调度（scheduler）

## 职责

- `src/scheduler.py`：`wake` 选任务并启动下一步、UTC 整点窗口配额、空闲配额让渡、
  平台占用、队列查询与策略更新。
- `src/storage/migrations/0009_scheduler.sql`：`goal_dispatch_policy`、
  `dispatch_queue`、`dispatch_charges`，并把 `tasks.state` 扩展到 `draining`。
- `server/app.py` 调度段：`POST /api/scheduler/wake`、`GET /api/scheduler/queue`、
  `PATCH /api/scheduler/policies/{goal_id}`；接管在任务段
  `POST /api/tasks/{task_id}/takeover`。

不负责：生成计划、调用适配器、真实自动轮询、GUI 目标列表、外部动作审批
（YS-12）和结果核实。调度器只处理已经存在的 `queued` 助手任务。

## 一次唤醒的生命周期

1. `wake(now?)` 把时间收敛为 UTC Unix 整数秒，窗口起点为
   `now - now % 3600`。
2. 取进程内唤醒锁并开 `BEGIN IMMEDIATE`；并发唤醒只有一个能写。
3. 读 `dispatch_control`。缺控制行按暂停处理，失败关闭。
4. 把 `tasks.state='queued'` 的助手任务补进 `dispatch_queue`；同 `task_id`
   唯一，重复唤醒不会生成第二项。暂停目标的任务也会补队列，用于返回等待原因。
5. 分类等待：全局暂停、目标暂停、策略缺失、目标版本变化、任务已不是
   `queued`、非助手任务。
6. 候选按 `priority` 降序、`last_dispatch_at` 升序、`enqueued_at` 升序、
   `task_id` 升序排序。每派一单就更新内存里的 `last_dispatch_at`，同级目标
   不会连续霸占。
7. 先用自己的窗口额度：`used < quota_per_window`。用尽后，若本目标
   `borrowed == 0` 且 `quota > 0`，可从「本窗口没有就绪任务、未暂停、
   `used < quota`、`borrowed == 0`」的 active 目标借 1 次，按出借目标
   `goal_id` 升序。借入记 `borrowed=1`，出借方的 `used` 加 1；借入方不能再
   出借（不能连环借）。
8. 取目标平台占用；同平台已有持有者时该任务等待，其他平台继续派。
9. 同一事务内启动下一个 `pending` 步骤：步骤 `running`、任务
   `running/rev+1`、队列项 `dispatched`、`charged_to`、账本和
   `last_dispatch_at` 一起提交。抢占失败或事务失败不扣次数，并释放本次已抢占
   的平台。
10. 事务提交后保留平台占用，直到任务推进到最后一步、结束或暂停时由
    `TaskService` 释放。

## 不变量

- **窗口**：UTC 整点小时，窗口内每个目标最多 `quota_per_window` 次自身额度；
  重试也计数。跨窗口不继承借用。
- **账本口径**：`dispatch_charges.used` 是本目标额度消耗（含出借给别人的次数），
  全局总启动次数 = `sum(used)`；`borrowed` 是本目标从别人借入的次数，借入方
  本窗口实际启动次数 = `used + borrowed`（最多多 1 次）。出借方的 `used`
  已包含被借走的次数，不要再把借入方的 `borrowed` 加到全局总数。
- **每窗口最多借 1 次**：借入方 `borrowed` 一旦为 1，本窗口不再借；零配额目标
  不能借入。
- **不能连环借**：`borrowed > 0` 的目标不能作为出借方。
- **同平台串行、跨平台并行**：平台占用用共享 `Occupancy`，键是平台名；
  不同平台互不阻塞。
- **队列幂等**：`dispatch_queue.task_id` 唯一；已 `dispatched` 的任务不会因
  重启或再次唤醒重新入队。
- **重启只读账本**：余额从 `dispatch_charges` 读，不重置已用次数；任务已是
  `running` 时不再派单。
- **暂停失败关闭**：`dispatch_control` 缺 `global` 行时按暂停处理。
- **策略缺失或版本变化不派**：返回等待原因，不猜测新版本。
- **时间统一 UTC Unix 整数秒**；`enqueued_at` / `window_start` /
  `last_dispatch_at` / `updated_at` 都是整数。
- **经 YS-08 入口建库**：首次读写前调用 `WorkspaceStore.prepare()`。

## 队列状态

```text
queued ──wake 启动步骤──> dispatched
   │
   └──任务已无 pending 步骤──> cancelled（同时任务置 done）

takeover ──删除队列项──> （无行；任务 owner=manual / state=draining）
```

`dispatch_queue` 保留历史行，便于核对；`GET /api/scheduler/queue` 默认返回
全部行及对应任务/目标状态。

## API 契约

| 方法与路径 | 请求 | 成功响应 |
|---|---|---|
| `POST /api/scheduler/wake` | `{now?, reason?}` | `{ok, dispatched, waiting, window_start, paused, reason}` |
| `GET /api/scheduler/queue` | — | `{ok, queue, policies, window_start}` |
| `PATCH /api/scheduler/policies/{goal_id}` | `{priority?, quota_per_window?}` | `{ok, policy}` |
| `POST /api/tasks/{task_id}/takeover` | `{rev}` | `{ok, task}` |

派发明细：`{task_id, goal_id, seq, platform, charged_to, reason}`，
`reason` 为 `own_quota` 或 `borrow_idle`。等待明细：
`{task_id, goal_id, platform, reason}`，原因包括 `paused_global`、
`goal_paused`、`policy_missing`、`goal_version_changed`、`platform_busy`、
`quota_exhausted`、`task_not_queued`、`not_assistant_task`、`not_selected`。

策略字段：`goal_id`、`priority`（0–9）、`quota_per_window`（≥0）、
`last_dispatch_at`、`updated_at`，并附带当前窗口的 `used` / `borrowed`。

错误响应统一 `{ok:false, error:<文案>, code:<稳定错误码>, ...}`：

| code | HTTP | 含义 |
|---|---|---|
| `INVALID_REQUEST` / `INVALID_FIELD` | 400 | 请求体、now、priority 或 quota 不合法 |
| `NOT_FOUND` | 404 | 目标或任务不存在 |
| `TASK_NOT_QUEUED` | 409 | 任务不是 queued，不能入队 |
| `NOT_ASSISTANT_TASK` | 409 | 不是助手任务 |
| `TASK_CHANGED` / `STEP_CHANGED` / `QUEUE_CHANGED` | 409 | 派发前被并发修改 |
| `STEP_RUNNING` | 409 | 任务已有在途步骤 |
| `DB_BUSY` | 503 | 数据库忙，调用方稍后有界重试 |
| `WORKSPACE_NOT_READY` | 503 | 工作台库不可用 |

## 接管（TaskService.takeover）

- 原子更新 `tasks.owner='manual'`、`tasks.state='draining'`、`rev+1`。
- 删除该任务的 `dispatch_queue` 行；旧的 `dispatched` 行也不会被重新放回。
- 把该任务 `pending` / `approved` 的审批改为 `invalid`；`consumed` 保留。
- 写 `audit_events(action='task.takeover')`，只记任务、修订号与 draining。
- 不释放平台占用：用户可能正在同一浏览器收尾，助手不能立刻复用该平台。
- 重复接管返回现状（即使传入的 rev 已过期）；其他操作改过 rev 时返回
  `409 REV_CONFLICT`。

## 迁移说明

0004 的 `tasks.state` CHECK 不含 `draining`。0009 在同一迁移事务内：

1. 备份 `tasks` / `task_steps`；
2. 删除 `task_steps`、`tasks`（`approvals` 的外键用
   `PRAGMA defer_foreign_keys=ON` 推迟到提交时检查）；
3. 用扩展后的 CHECK 重建两表并回填；
4. 重建 `one_running_step`、`tasks_recovery` 索引；
5. 创建三张调度表。

迁移编号锁定 0009，不得改名；`0010` 留给并行的评估工单。

## 依赖方向

```text
server/app.py → src/scheduler.py → src/occupancy.py
                                 → src/storage/workspace_store.py → src/app_paths.py
server/app.py → src/task_service.py（takeover）
```

`scheduler` 不导入 `server/`、采集器、AI、浏览器模块，也不导入
`task_service`；两者只共享数据库和占用表。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/scheduler.py` | 唤醒、候选排序、配额/借用、平台占用、队列与策略 |
| `src/storage/migrations/0009_scheduler.sql` | 三张调度表 + `draining` 状态重建 |
| `src/task_service.py` | `takeover`、快照中的 `owner` / `draining` |
| `server/app.py` | 调度路由与接管路由，均先于静态目录挂载 |
| `tests/test_ys13_scheduler.py` | 优先级/借用/窗口、串并行、暂停、并发、重启、接管、API、迁移 |

## 已知陷阱

- 路由必须注册在 `app.mount("/", StaticFiles(...))` 之前，否则被静态挂载吞掉。
- `wake` 在一个事务里派多单；任何一步失败都会整批回滚，已抢占的平台必须释放，
  不能留下幽灵占用。
- 借入方的 `used` 不因借入而增加，增加的是 `borrowed`；出借方的 `used` 增加。
  统计总启动次数时不能只看 `used`。
- 目标暂停时任务仍会进队列以便返回 `goal_paused`；不要因为看到队列行就认为
  它会被派发。
- 接管不能在 `TaskService` 里释放占用；释放会允许助手在同一平台另起任务。
- 迁移重建表时不要用 `executescript`，也不要在事务内切 `PRAGMA foreign_keys`；
  用 `defer_foreign_keys`。

## 测试方式

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys13-scheduler/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys13-scheduler/appdata \
python -m pytest tests/test_ys13_scheduler.py -q
```

真实输出见 `docs/evidence/ys-13-scheduler.md`（假时钟、队列、账本、接管与
下一窗口）。
