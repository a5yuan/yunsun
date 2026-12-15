# YS-20 证据：首页快照服务（只读）

日期：2026-12-15  
分支：`legion/charlie-r15`（base `feat/yunsun-workspace`）  
范围：`WorkspaceService.snapshot` + `GET /api/workspace/snapshot`，不含前端
首页（Echo R2）、YS-21 对话、YS-22 专家。

## 隔离环境

```text
BOSS_DATA_DIR=<临时目录>/data
BOSS_APPDATA_DIR=<临时目录>/appdata
```

临时目录由 `tempfile.TemporaryDirectory(dir="D:/tmp", prefix="bh-charlie-r15-ys20-ev-")`
创建；`WorkspaceStore().prepare()` 应用全部发行包迁移：

```text
PREPARE ready [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
```

假数据（全部本地、无真实用户信息）：

```text
goal      后端工程师 / boss / 杭州 / 硬条件 degree=本科，version=1
j-rec     测试工程师       boss  updated_at=1800000300  评估(当前版本,91) + goal_plans p1 引用
j-manual-goal 手动岗位     boss  updated_at=1800000200  评估(当前版本,70)，未被计划引用
j-manual-unbound 未归类手动岗位 boss updated_at=1800000400  无任何目标评估
t-manual  manual 任务（goal_id NULL） 2 步，第 1 步 done，state=paused
approval  t-manual seq=2 pending，op={"kind":"send_mail","to":["hr@example.com"],"reason":"核对草稿"}
```

`goal_plans` 行：`p1(goal_id, version=1, state=running, steps=[{"id":"s1","skill":"job.match","jobId":"j-rec"}])`。
时钟固定 `1800000000`，网关未配置，所有 `FakeProvider.calls == []`。

## 手动视图输出（`goalId` 为空）

```json
{"asOf": 1800000000, "assistant": false, "errors": [], "goalId": null,
 "jobs": [
   {"company": "青屿科技", "drafted": false, "evaluatedAt": null,
    "jobId": "j-manual-unbound", "platform": "boss", "reasons": [],
    "score": null, "source": "manual", "status": "new",
    "submitted": false, "title": "未归类手动岗位", "updatedAt": 1800000400}
 ],
 "pending": [
   {"action": "send_mail", "approvalId": "a686c4ebea72b47a5",
    "createdAt": 1800000000, "expired": false, "expiresAt": 1800000900,
    "reason": "核对草稿", "seq": 2, "target": "hr@example.com",
    "taskId": "t-manual"}
 ],
 "progress": [
   {"blockedReason": null, "done": 1, "owner": "manual",
    "state": "paused", "taskId": "t-manual", "total": 2,
    "updatedAt": 1800000500}
 ],
 "version": null}
```

有目标评估的 `j-rec` / `j-manual-goal` 不出现在手动视图；目标任务的审批与
进展也不串进来。

## 目标视图输出（`goalId=g1&version=1`）

```json
{"asOf": 1800000000, "assistant": false, "errors": [],
 "goalId": "goal-0c48c2dc6a9e40d9",
 "jobs": [
   {"company": "青屿科技", "drafted": false, "evaluatedAt": 1797304711,
    "jobId": "j-rec", "platform": "boss",
    "reasons": [{"kind": "match", "matched": true, "text": "工作地杭州符合目标城市"}],
    "score": 91, "source": "assistant", "status": "new",
    "submitted": false, "title": "测试工程师", "updatedAt": 1800000300},
   {"company": "青屿科技", "drafted": false, "evaluatedAt": 1797304711,
    "jobId": "j-manual-goal", "platform": "boss", "reasons": ["手动保存评分"],
    "score": 70, "source": "manual", "status": "new",
    "submitted": false, "title": "手动岗位", "updatedAt": 1800000200}
 ],
 "pending": [], "progress": [], "version": 1}
```

`j-rec` 被当前版本计划步骤引用 → `source="assistant"`；`j-manual-goal` 有当前
评估但未被计划引用 → `source="manual"`。排序 `updatedAt DESC, jobId DESC`。

## 版本不符（`version=2` 请求当前 version=1）

```json
{"asOf": 1800000000, "assistant": false, "errors": [],
 "goalId": "goal-0c48c2dc6a9e40d9", "version": 1,
 "jobs": [ ...同上，仅当前版本评估... ],
 "pending": [], "progress": []}
```

返回最新 `version` 并按最新版本取数；不返回旧版本评估。单元测试
`test_version_mismatch_returns_latest_version_without_old_data` 覆盖升版后
旧评估被排除、返回 version=2。

## 自动化测试

```bash
python -m pytest tests/test_ys20_workspace.py -q
# 13 passed in 6.77s
python -m pytest tests/test_ys20_workspace.py tests/test_no_real_pii.py -q
# 15 passed in 8.28s
```

覆盖：空库、零模型调用（FakeProvider 0 次）、助手开关默认 false / 授权后
true / 撤权回 false、手动视图不串目标、当前版本评估限定与 source 标注、
版本不符回最新、三区 limit 与稳定倒序、游标绑定目标/分区、单区失败进
`errors` 且 HTTP 200、审批过期标记、HTTP 校验错误码与缺失目标 404。
