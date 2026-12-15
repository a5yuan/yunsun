# 计划子系统（YS-19）

一个主控为一个目标版本提出步骤，程序决定哪些步骤合法、何时运行以及如何
恢复。首版只从本地岗位产生推荐，不开启沟通、不提交申请、不启动常驻专家。

入口：`src/planner_service.py`；路由：`server/routes_plans.py`；迁移：
`src/storage/migrations/0016_plans.sql`；测试：`tests/test_ys19_planner.py`。

## 数据

```text
goal_plans  计划头：目标版本、事件 ID、步骤 JSON、状态、创建/到期时间
plan_runs   计划步骤 → 任务；按 (plan_id, step_id) 复用，已完成步骤不重跑
```

- `UNIQUE(goal_id, event_id)`：同一目标同一事件只建一份计划，重放返回原计划。
- `active_goal_plan` 部分唯一索引：`ready/running/paused` 每个目标最多一份。
- 所有时间为 UTC 整数秒；默认到期时间 24 小时。

## 事件

调度器投递 `{eventId, goalId, version, cause, candidates}`：

| 情况 | 行为 |
|---|---|
| `cause` 是 `plan_done` / `plan_completed` 等 | 忽略（本计划自身完成通知） |
| 同 `(goalId, eventId)` 已有计划 | 返回原计划，不再调用网关 |
| 无候选且 `cause` 不是 `start/due/feedback/upstream_completed/manual`，计划未到期 | 不调用网关 |
| 无活动计划且无新输入 | 空闲，不调用网关 |
| 新输入 / 到期 / 版本变化 | 废弃旧活动计划，生成新计划 |

`tick()` 只做空闲巡检，永不调用网关；到期重规划必须由调度器投递带候选的
`due` 事件完成。

## 生成与校验

`generate` 只把当前版本硬条件、授权候选摘要（岗位头 + 第一份快照）和
`PreferenceService.ranked` 返回的有效偏好交给网关的 `plan` 能力。请求 ID 由
`goalId + eventId` 决定，重放可命中网关缓存/已有账本行。

`validate` 在落库前整份校验：

1. 提案是对象，`goalId` 与事件一致，`version` 等于目标当前版本；
2. `steps` 非空且不超过 20 步；
3. 每步 `id` 唯一、`skill` 在技能目录（首版只允许 `job.match`）、`jobId`
   在本次授权候选内；
4. `after` 引用的步骤存在、不依赖自身、依赖图无环。

任一非法 → `INVALID_PLAN`，不建计划、不建任务、不写评估。提案解析失败同样
整次不执行；模型结果未知（`unknown`）也不落库，交人工核实。

## 执行

`run(plan_id)` 的边界：

- 执行前重读计划状态、目标状态与版本、全局暂停位、目标模型预算；预算未
  配置（上限为 0）不算耗尽。
- 每个步骤在写事务内创建 `tasks` 行和 `plan_runs` 行；已有 `plan_runs`
  的步骤直接跳过（`skipped: already_run`）。
- 技能走 `SkillRunner.run`，结果由 `EvaluationService.save` 落库，本服务
  不直接写评估表。
- 技能返回后再次核对计划与目标版本；已过期/已暂停则丢弃迟到结果。
- 技能返回 `STALE_GOAL` → 计划 `obsolete`；`PAUSED`/`GOAL_PAUSED` →
  `paused`；其他技能失败 → `failed`。
- 全部步骤完成 → `done`。进程中断后重跑会跳过已完成步骤。

## 状态机

```text
ready ──run──▶ running ──全部完成──▶ done
  │               │
  │               ├─pause/全局暂停/预算不足─▶ paused ──resume──▶ ready
  │               ├─版本变化/新事件────────▶ obsolete
  │               └─技能失败──────────────▶ failed
  └─pause──▶ paused
```

`done` / `failed` / `obsolete` 为终态，不能再运行；暂停只停止后续步骤，已
提交步骤保留。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/goals/{goal_id}/plans` | 计划历史，最新在前 |
| GET | `/api/plans/{plan_id}` | 单份计划（步骤、状态、任务映射） |
| POST | `/api/plans/{plan_id}/pause` | 暂停 |
| POST | `/api/plans/{plan_id}/resume` | 恢复为 `ready` |

失败统一 `{ok: false, code, error, ...extra}`；`404` 表示计划不存在。

## 失败与回退

- 网关 `PROVIDER_UNAVAILABLE`（明确未计费）最多再试一次；结果未知不重发。
- 预算读不到按暂停处理，不把「可用」当结论。
- 关闭主控停止派发，计划与历史保留，人工入口仍可查看/暂停/恢复。
- 版本变更与相同版本重规划都先废弃旧活动计划再原子替换。
