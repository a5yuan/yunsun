# YS-13 调度证据（A 切片）

日期：2026-12-14 · 分支 `legion/delta-r6` · 离线假时钟，不联网、不启动浏览器、
不执行任何真实外部动作。

## 隔离与命令

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys13-scheduler/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys13-scheduler/appdata \
python -m pytest tests/test_ys13_scheduler.py -q
```

最近一次结果：

```text
............                                                             [100%]
12 passed
```

用例覆盖：优先级 + 借用 + 下一整点；同平台串行 / 跨平台并行；目标暂停、
全局暂停、控制行缺失；缺策略 / 目标版本变化；队列项幂等；并发唤醒只派一次；
重启不重复；接管删除队列项、作废审批、rev 冲突、重复接管幂等；API 路由；
旧库升级。

同一分支全量回归：

```text
1025 passed, 49 skipped, 132 subtests passed in 70.46s (0:01:10)
```

## 时序：甲 9 / 乙 3，各 2 次

假时钟 `now=1800000000`（UTC 整点）。甲 `g1` 一条任务 `t1`；乙 `g2` 四条任务
`t2..t5`，分别放在 `p2..p5`，避免同平台占用掩盖配额判断。

```text
WAKE1 {"dispatched": [{"charged_to": "g1", "goal_id": "g1", "platform": "p1", "reason": "own_quota", "seq": 1, "task_id": "t1"}, {"charged_to": "g2", "goal_id": "g2", "platform": "p2", "reason": "own_quota", "seq": 1, "task_id": "t2"}, {"charged_to": "g2", "goal_id": "g2", "platform": "p3", "reason": "own_quota", "seq": 1, "task_id": "t3"}, {"charged_to": "g1", "goal_id": "g2", "platform": "p4", "reason": "borrow_idle", "seq": 1, "task_id": "t4"}], "paused": false, "reason": "manual", "waiting": [{"goal_id": "g2", "platform": "p5", "reason": "quota_exhausted", "task_id": "t5"}], "window_start": 1800000000}
```

读法：

- 甲优先级 9，先派 `t1`；
- 甲只有一条任务，乙随后用自己两次额度派 `t2`、`t3`；
- 乙第三次（`t4`）从本窗口没有就绪工作的甲借 1 次，`charged_to=g1`；
- 乙第四次（`t5`）已经借过 1 次，等待下一整点，原因 `quota_exhausted`。

## 账本与队列真实输出

```text
SELECT goal_id, window_start, used, borrowed FROM dispatch_charges ORDER BY goal_id
   {'goal_id': 'g1', 'window_start': 1800000000, 'used': 2, 'borrowed': 0}
   {'goal_id': 'g2', 'window_start': 1800000000, 'used': 2, 'borrowed': 1}
SELECT task_id, platform, state, charged_to FROM dispatch_queue ORDER BY task_id
   {'task_id': 't1', 'platform': 'p1', 'state': 'dispatched', 'charged_to': 'g1'}
   {'task_id': 't2', 'platform': 'p2', 'state': 'dispatched', 'charged_to': 'g2'}
   {'task_id': 't3', 'platform': 'p3', 'state': 'dispatched', 'charged_to': 'g2'}
   {'task_id': 't4', 'platform': 'p4', 'state': 'dispatched', 'charged_to': 'g1'}
   {'task_id': 't5', 'platform': 'p5', 'state': 'queued', 'charged_to': None}
SELECT id, state, rev FROM tasks ORDER BY id
   {'id': 't1', 'state': 'running', 'rev': 1}
   {'id': 't2', 'state': 'running', 'rev': 1}
   {'id': 't3', 'state': 'running', 'rev': 1}
   {'id': 't4', 'state': 'running', 'rev': 1}
   {'id': 't5', 'state': 'queued', 'rev': 0}
SELECT task_id, seq, state, attempts FROM task_steps ORDER BY task_id
   {'task_id': 't1', 'seq': 1, 'state': 'running', 'attempts': 1}
   {'task_id': 't2', 'seq': 1, 'state': 'running', 'attempts': 1}
   {'task_id': 't3', 'seq': 1, 'state': 'running', 'attempts': 1}
   {'task_id': 't4', 'seq': 1, 'state': 'running', 'attempts': 1}
   {'task_id': 't5', 'seq': 1, 'state': 'pending', 'attempts': 0}
```

下一整点 `1800003600`，新窗口账本为空，`t5` 用自己的额度启动：

```text
WAKE2 {"dispatched": [{"charged_to": "g2", "goal_id": "g2", "platform": "p5", "reason": "own_quota", "seq": 1, "task_id": "t5"}], "paused": false, "reason": "manual", "waiting": [], "window_start": 1800003600}
```

## 接管真实输出

`t1` 已入队，`a1` 是绑定 `(t1, seq=1)` 的 pending 审批。执行
`TaskService.takeover("t1", 0)`：

```text
ENQUEUE {"charged_to": null, "enqueued_at": 1800000000, "goal_id": "g1", "id": "dq-07719fda7a7c44ef", "platform": "p1", "state": "queued", "task_id": "t1"}
TAKEOVER {"completed": [], "draining": true, "id": "t1", "next": 1, "owner": "manual", "rev": 1, "state": "draining", "updated_at": 1800000000}
SELECT task_id,state,charged_to FROM dispatch_queue ORDER BY task_id
SELECT id,status FROM approvals
   {'id': 'a1', 'status': 'invalid'}
SELECT actor,action,subject,decision,detail_json FROM audit_events
   {'actor': 'manual', 'action': 'task.takeover', 'subject': 't1', 'decision': 'manual', 'detail_json': '{"task_id":"t1","previous_rev":0,"rev":1,"draining":true}'}
```

接管后再次唤醒，只派另一个目标的 `t2`；`t1` 不会被重新派发：

```text
WAKE {"dispatched": [{"charged_to": "g2", "goal_id": "g2", "platform": "p2", "reason": "own_quota", "seq": 1, "task_id": "t2"}], "paused": false, "reason": "manual", "waiting": [], "window_start": 1800000000}
```

## 其他验收点

- 同平台串行 / 跨平台并行：`t1` 与 `t3` 一次唤醒同时派发；同平台 `t2`
  返回 `platform_busy`，平台占用保持 `t1`。
- 目标暂停：任务仍进队列用于解释原因，唤醒返回 `goal_paused`，不启动步骤。
- 全局暂停 / 控制行缺失：返回 `paused_global`，派发为空；缺行按暂停处理。
- 并发唤醒：两个线程同时 `wake`，只有一个事务能派单；任务 rev=1、
  步骤 attempts=1，没有第二份调用。
- 重启：新 `Scheduler` + 空 `Occupancy` 再次唤醒，已 `running` 的任务不重复
  派发，账本不重置。
- 策略缺失 / 目标版本变化：分别返回 `policy_missing` 与
  `goal_version_changed`，不猜测新版本。

## 工单执行记录

- 迁移：`src/storage/migrations/0009_scheduler.sql`（编号锁定 0009）。
- 服务：`src/scheduler.py`；接管：`src/task_service.py:takeover`。
- 路由：`server/app.py` 调度段 + 接管路由，均先于静态目录挂载。
- 测试：`tests/test_ys13_scheduler.py`，12 条离线用例全部通过。
- 文档：`docs/subsystems/scheduler.md`、`docs/subsystems/task-service.md`、
  `docs/tickets/YS-13.md`。
- 未做：真实自动轮询、GUI 目标列表、真实外部动作（工单边界明确不做）。
