# YS-15-A 证据：分目标评估与申请占用

日期：2026-12-14
分支：`legion/charlie-r6`（base `feat/yunsun-workspace`）

## 隔离环境

```text
BOSS_DATA_DIR=<临时目录>/data
BOSS_APPDATA_DIR=<临时目录>/appdata
```

只用假岗位 `job-evidence-*`、假目标与 `channel="mock"` 计数桩，不触发真实
浏览器、邮件或投递。下面的输出由一段临时脚本（位于仓库外 `D:/tmp`）在
隔离目录运行；同一条路径由 `tests/test_ys15_evaluations.py` 覆盖。

## 迁移与建表

```text
WORKSPACE ready applied [1, 2, 3, 4, 5, 7, 8]
VERSIONS [1, 2, 3, 4, 5, 7, 8] NEW_TABLES ['application_claims', 'evaluations']
```

0007 只新增 `evaluations` 与 `application_claims`，不修改既有表。全新库按
`[1..5,7,8]` 执行成功；历史岗位默认未评估。

> **编号协调风险（需合并前决策）**：若旧库只按 base 清单应用过
> `[1,2,3,4,5,8]`，再加入 0007 时迁移器会以 `MISSING_MIGRATION` 拒绝启动
> （已用隔离库复现）。全新安装/测试不受影响。修复要么在
> `workspace_store._check_recorded` 支持补插低编号迁移，要么把 0006/0007
> 统一改到 0009+；本切片按派单锁定 0007，未改迁移器。

## 两目标评分独立

```text
SAVE_A {"id": "eval-039d...", "job_id": "job-evidence-1", "goal_id": "goal-44f4...", "goal_version": 1, "score": 91, "reasons": ["城市符合"], "evaluated_at": 1797246718}
SAVE_B {"id": "eval-54e4...", "job_id": "job-evidence-1", "goal_id": "goal-dc49...", "goal_version": 1, "score": 48, "reasons": ["缺少远程说明"], "evaluated_at": 1797246718}
SAVE_A_UPDATE {"id": "eval-039d...", "goal_id": "goal-44f4...", "score": 95, "reasons": ["城市符合", "薪资符合"], ...}
LIST_BEFORE {"submitted": false, "evaluations": [
  {"goal_id": "goal-44f4...", "goal_version": 1, "score": 95, "reasons": ["城市符合", "薪资符合"]},
  {"goal_id": "goal-dc49...", "goal_version": 1, "score": 48, "reasons": ["缺少远程说明"]}]}
```

改 A 的 91 → 95 后 B 仍是 48；未评估的目标不出现，不补零分。

## 并发申请（核心记录）

两个线程同时从两个目标申请同一岗位，`executor` 内 `sleep(0.2)` 并计数：

```text
CONCURRENT_OUTCOMES {
  "goal-44f4...": {"code": "ALREADY_CLAIMED", "state": "pending", "claim_id": "claim-3f20...", "submitted": false},
  "goal-dc49...": {"state": "submitted", "goal_id": "goal-dc49...", "claim_id": "claim-3f20...", "channel": "mock"}}
EXECUTOR_CALLS 1
LIST_AFTER {"submitted": true, "evaluations": [95, 48]}
```

- 只有一个线程拿到占用并调用通道，另一个看到 `pending` 被拒。
- 成功后 `job_reviews.submitted=1`、占用行删除；岗位级读取两边都是
  `submitted: true`。
- 新进程重启再申请：

```text
RESTART_CLAIM ALREADY_CLAIMED {"state": "submitted", "submitted": true}
```

## 超时 / 结果未知

```text
TIMEOUT_CLAIM {"job_id": "job-evidence-2", "state": "unknown", "channel": "mock", ...}
TIMEOUT_RETRY ALREADY_CLAIMED {"state": "unknown", "claim_id": "claim-a0f8...", "submitted": false}
TIMEOUT_LIST {"evaluations": [], "job_id": "job-evidence-2", "submitted": false}
```

通道抛 `TimeoutError` 后占用保留为 `unknown`，`submitted` 仍是 0，但重试和
重启都被拒绝；必须人工核实，不按时间解锁。

## HTTP 路由

用 FastAPI `TestClient`（等价 ASGI 请求，不启动桌面窗口）：

```text
HTTP_POST_EVAL 200 {"ok": true, "evaluation": {"goal_id": "goal-44f4...", "score": 88, "reasons": ["接口复核"], ...}}
HTTP_GET_EVALS 200 {"ok": true, "submitted": true, "evaluations": [88, 48]}
HTTP_POST_CLAIM 409 {"ok": false, "error": "当前版本未接入真实投递通道", "code": "CHANNEL_DISABLED"}
```

服务启动后的等价 curl：

```bash
curl -s http://127.0.0.1:8000/api/jobs/job-evidence-1/evaluations
curl -s -X POST http://127.0.0.1:8000/api/jobs/job-evidence-1/evaluations \
  -H 'Content-Type: application/json' \
  -d '{"goal_id":"goal-44f4...","goal_version":1,"score":88,"reasons":["接口复核"]}'
curl -s -X POST http://127.0.0.1:8000/api/jobs/job-evidence-1/claims \
  -H 'Content-Type: application/json' \
  -d '{"goal_id":"goal-44f4...","goal_version":1,"channel":"email"}'
```

## 测试

```bash
python scripts/run_tests.py tests.test_ys15_evaluations -v
```

```text
Ran 11 tests in 1.380s
OK
合计 11 个用例（不含子进程模块），全绿
```

覆盖：双目标独立、改一条不影响另一条；缺岗位/缺目标/暂停/过期；非法分数与
理由；迟到评分不覆盖新版本；复核行缺失；并发两目标只调一次；成功后共享
`submitted` 与重启拒绝；超时转 `unknown` 且拒绝重试；暂停后历史可读但
`save`/`claim` 被拒；跨平台同名不合并；HTTP 三个路由与 `CHANNEL_DISABLED`。

相关回归：

```bash
python scripts/run_tests.py tests.test_ys08_workspace_store tests.test_ys10_goals_api \
  tests.test_ys10_acceptance tests.test_ys12_approvals
```

```text
Ran 54 tests in 13.858s
OK
```

## 回退

本切片没有单独做业务回退演练：它只新增两张表，停用评分不删除评估历史，
也不影响 `job_reviews.submitted` 的共享防重；迁移事务失败由
`WorkspaceStore` 先备份再整体回滚（YS-08 已有测试覆盖）。由于上面的编号
问题，本次无法在旧库上构造一次真实的 0007 升级 + 备份，回退演练并入统一
的编号修复后补做。
