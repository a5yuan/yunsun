# YS-19 证据：单主控生成计划与重规划

日期：2026-12-15 · 分支：`legion/charlie-r13` · 基线：`feat/yunsun-workspace`

全部验证离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录；模型网关用
`FakeProvider`，岗位与目标是假数据，技能执行器可替换为计数假实现。不读真实
密钥、不联网、不发平台动作。

## 1. 回归测试

```bash
python -m pytest tests/test_ys19_planner.py -q
# 19 passed in 4.20s

python -m pytest -q
# 1221 passed, 124 skipped, 150 subtests passed in 104.41s
```

覆盖（`tests/test_ys19_planner.py`）：

| 验收点 | 测试 |
|---|---|
| 迁移建表 + `active_goal_plan` 唯一索引 | `MigrationTest.test_tables_and_single_active_plan_index`（第二个活动计划触发 `IntegrityError`） |
| 空闲 tick / 无输入事件调用网关 0 次 | `IdleTest.test_idle_ticks_and_events_never_call_model`（20 次 tick + 20 个事件，`provider.calls == []`） |
| 活动计划未到期不重复查询 | `IdleTest.test_active_plan_before_due_does_not_requery`（30 次 tick 后供应商调用仍为 1） |
| 忽略本计划自身完成通知 | `IdleTest.test_own_completion_notification_is_ignored` |
| 同事件重放不重复建计划、不重复调用 | `EventTest.test_replayed_event_returns_same_plan_without_new_call` |
| 无候选的 start 不调用网关 | `EventTest.test_start_without_candidates_does_not_call_model` |
| 到期事件带候选时替换旧计划 | `EventTest.test_due_event_with_candidates_generates_replacement` |
| 新事件废弃旧活动计划 | `EventTest.test_new_event_obsoletes_previous_active_plan` |
| 目标硬条件升版同一事务废弃旧计划 | `EventTest.test_hard_condition_bump_obsoletes_active_plan_atomically`（v2 后旧计划立即 `obsolete`，v2 新事件生成新计划） |
| 过期事件版本在调用前拒绝 | `EventTest.test_stale_event_version_is_rejected_before_any_call` |
| 环路整份拒绝 | `ValidationTest.test_cycle_rejects_entire_proposal`（计划与任务均为 0 行） |
| 未注册技能整份拒绝 | `ValidationTest.test_unregistered_skill_rejects_entire_proposal` |
| 候选越权整份拒绝 | `ValidationTest.test_job_outside_authorized_candidates_rejected` |
| 非法 JSON 不落库 | `ValidationTest.test_malformed_output_rejected_without_plan` |
| 合法计划执行并解释推荐 | `RunTest.test_valid_plan_runs_and_explains_recommendation`（评分 90、理由带 `job.*` 依据、写一条评估） |
| 中断后已完成步骤不重跑 | `RunTest.test_interruption_does_not_rerun_completed_steps` |
| 版本变更后迟到结果丢弃、不产生评估 | `RunTest.test_version_change_discards_late_result` |
| 暂停后恢复从下一步继续 | `RunTest.test_pause_then_resume_continues_from_next_step` |
| HTTP 契约 | `RouteTest.test_list_get_pause_resume` / `test_missing_plan_returns_404` |

## 2. curl 证据（真实 HTTP）

隔离数据目录启动 `uvicorn server.app:app --port 8791`，预置一个 `ready`
计划（`goal-ee8e3b796b0240cf` / `plan-curl-demo`），真实 curl 输出：

```bash
curl -sS http://127.0.0.1:8791/api/goals/goal-ee8e3b796b0240cf/plans
# {"ok": true, "goal_id": "goal-ee8e3b796b0240cf",
#  "plans": [{"id": "plan-curl-demo", "state": "ready", "goalVersion": 1,
#             "steps": [{"id": "s1", "skill": "job.match", "jobId": "job-demo-1"}],
#             "rationale": "岗位位于目标城市", "runs": {}}]}

curl -sS http://127.0.0.1:8791/api/plans/plan-curl-demo
# {"ok": true, "state": "ready", "steps": 1, "rationale": "岗位位于目标城市"}

curl -sS -X POST http://127.0.0.1:8791/api/plans/plan-curl-demo/pause
# {"ok": true, "state": "paused"}

curl -sS -X POST http://127.0.0.1:8791/api/plans/plan-curl-demo/resume
# {"ok": true, "state": "ready"}

curl -sS -o /tmp/ys19_missing.json -w '%{http_code}\n' \
  http://127.0.0.1:8791/api/plans/plan-missing
# 404
# {"ok":false,"code":"NOT_FOUND","error":"计划不存在"}
```

服务已按 PID 停止，端口 8791 已关闭；临时数据目录已删除。

## 3. 迁移回退演练

在隔离目录建库 → 删除 `plan_runs` / `goal_plans` 与 `schema_migrations` 的
0016 记录 → 再次 `WorkspaceStore.prepare()`：

```text
prepare1: ready
versions: [14, 15, 16]
tables: ['goal_plans', 'plan_runs']
rollback: dropped tables + version 16 record
prepare2: ready
versions: [14, 15, 16]
tables: ['goal_plans', 'plan_runs']
```

回退后重新迁移成功，0016 之前的版本记录未被破坏。

## 4. 关键边界

- 空闲零调用不是概率断言：`tick()` 只读活动计划与到期时间，完全不触碰网关；
  `on_event` 无输入且未到期时同样直接返回。
- 生成只用当前版本：事件版本与 `goals.version` 不一致时在调用前拒绝；
  持久化事务内再核对一次，防止生成期间改目标。
- 整份拒绝：`validate` 在落库前检查全部步骤；任何一步非法都不会产生计划、
  任务或评估。
- 迟到结果：技能返回后重新核对计划状态与目标版本；过期即丢弃，且
  `EvaluationService.save` 自身在同一事务内复核版本，双保险。
- 目标升版：`GoalService.patch` 确认硬条件变化后，在同一写事务内把该目标
  `goal_plans` 中 `state IN ('ready','running','paused')` 的记录置为
  `obsolete`（`0016_plans.sql` 无 `updated_at` 列，故只改 `state`）；随后
  `_late_guard` 先核对目标版本再判 `obsolete`，迟到结果仍报 `stale_version`。
  P2 返工（2026-12-15）验证：`python -m pytest tests/test_ys19_planner.py -q`
  → 20 passed。
