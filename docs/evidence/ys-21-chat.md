# YS-21 证据：上下文对话与可编辑目标卡片（后端）

日期：2026-12-15 · 分支：`legion/charlie-r16` · 基线：`feat/yunsun-workspace`

全部验证离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时隔离目录，迁移使用
发行包内真实的 `0017_chat_receipts.sql`；岗位、目标、简历路径均为假数据
（`C:/Users/demo/resume.md`、`13800000000`、`王经理` 等），模型为
`FakeProvider` 模拟，不调用真实模型、不发平台动作、不触碰真实用户目录。

## 1. 回归测试

```bash
python -m pytest tests/test_ys21_chat.py -q
# 17 passed in 6.61s

python -m pytest tests/test_ys10_goals_api.py tests/test_ys20_workspace.py \
  tests/test_ys24_library_api.py tests/test_ys28_strategy.py \
  tests/test_ys27_migrations.py -q
# 51 passed in 14.11s
```

覆盖（`tests/test_ys21_chat.py`）：

| 验收点 | 测试 |
|---|---|
| 0017 建表字段、`saved_version=base_version+1` CHECK、外键 | `MigrationTest.test_receipts_table_columns_check_and_fk` |
| 两个假岗位只有所选岗位允许字段进模型请求（无其他岗位 / 历史 / 简历 / 联系方式） | `PreviewTest.test_only_selected_job_allowed_fields_enter_model_request` |
| 预览与取消零业务写入，取消后旧凭据不可确认 | `PreviewTest.test_preview_and_cancel_leave_zero_business_writes` |
| 岗位存在与目标关联校验（错目标 409 / 不存在 404 / 未归类可讨论） | `PreviewTest.test_job_association_is_checked_before_model_call` |
| 编辑后重新签发，旧 previewId 失效 | `PreviewTest.test_edit_reissues_preview_and_invalidates_old` |
| 新签发取代旧凭据，旧凭据 409 `PREVIEW_STALE` 且零写入 | `PreviewTest.test_superseded_preview_is_stale_with_zero_writes` |
| 路由层预览 / 取消零业务写入 | `ChatApiTest.test_http_preview_and_cancel_leave_zero_business_writes` |
| 模型候选 patch 字段白名单 / 非法输出拒绝 | `PreviewTest.test_patch_whitelist_rejects_disallowed_or_invalid_fields` |
| 模型结果未知不签发预览、零业务写入 | `PreviewTest.test_model_unknown_does_not_issue_preview_or_write` |
| 双击 + 断线重放只升一版；同 request 不同内容 / 同 preview 不同 request 拒绝 | `ConfirmTest.test_double_click_and_replay_bump_only_one_version` |
| 旧计划 obsolete、策略继承、审计摘要、回执字段 | `ConfirmTest.test_confirm_obsoletes_old_plan_audits_and_writes_receipt` |
| 通知丢失后重新加载，目标页 / 版本历史 / 首页快照一致，旧版本不覆盖 | `ConfirmTest.test_notification_loss_then_reload_three_views_consistent` |
| 预览过期 410；手动页抢先保存后版本冲突 409 | `ConfirmTest.test_preview_expired_and_version_conflict_rejected` |
| 会话绑定与最终内容摘要校验 | `ConfirmTest.test_session_binding_and_patch_digest_are_enforced` |
| 内容无变化 / 仅非硬字段改动的拒绝与零写入 | `ConfirmTest.test_no_change_and_non_versioned_patch_do_not_write` |
| 确认不传 patch 使用预览内容；硬条件 + 标题同提交 | `ConfirmTest.test_confirm_without_patch_uses_preview_patch_and_supports_title` |
| 关闭对话入口后手动编辑与历史照常，已提交回执保留 | `ConfirmTest.test_manual_edit_and_receipt_survive_when_chat_closed` |
| HTTP 契约、编辑重签、旧凭据 409、重放、错误格式、目标不一致 | `ChatApiTest.test_preview_edit_confirm_http_contract_and_replay` / `test_http_error_shape_and_goal_mismatch` |

## 2. 真实 curl 证据（隔离数据目录 + 模拟模型）

隔离目录 `D:/tmp/ys21-curl/{data,app}`，先用真实迁移建库并写入假目标
`goal-5e781fcdf6c84730`、两个假岗位（`job-a` 带联系方式 / 招聘者 / 原链接等
非白名单字段，`job-b` 带 `UNIQUE-JD` 标记）与一条活动计划 `plan-old`。启动

```bash
BOSS_DATA_DIR='D:/tmp/ys21-curl/data' \
BOSS_APPDATA_DIR='D:/tmp/ys21-curl/app' \
python -m uvicorn serve:app --app-dir 'D:/tmp/ys21-curl' --port 8797
```

`serve.py` 只把路由服务换成 `ChatService(gateway=ModelGateway(provider_factory=
lambda -> FakeProvider(output=...)))`，仍是真实 FastAPI + uvicorn + HTTP。

真实 curl 输出：

```text
POST /api/chat/preview
{"goalId":"goal-5e781fcdf6c84730","version":1,"jobId":"job-a","message":"只看杭州"}
{"ok":true,"previewId":"p-356426c905f34d13","before":{"hard_conditions":{"city":"上海"}},"patch":{"hard_conditions":{"city":"杭州"}},"expiresAt":1800000300,"changed":true,"hardChange":true,"requiresConfirm":true,"stopsActivePlans":true}

POST /api/chat/preview（编辑后重新签发，旧 p-356... 失效）
{"goalId":"goal-5e781fcdf6c84730","version":1,"previewId":"p-356426c905f34d13","patch":{"hard_conditions":{"city":"杭州","degree":"本科"}}}
{"ok":true,"previewId":"p-523a6f038e9744e4","before":{"hard_conditions":{"city":"上海"}},"patch":{"hard_conditions":{"city":"杭州","degree":"本科"}},"expiresAt":1800000300,"changed":true,"hardChange":true,"requiresConfirm":true,"stopsActivePlans":true}

POST /api/goals/goal-5e781fcdf6c84730/confirm（拿旧凭据确认）
{"previewId":"p-356426c905f34d13","requestId":"r-http-old","goalId":"goal-5e781fcdf6c84730","expectedVersion":1,"patch":{"hard_conditions":{"city":"杭州"}}}
HTTP 409
{"ok":false,"error":"预览凭据无效或已被重新签发","code":"PREVIEW_INVALID"}

POST /api/goals/goal-5e781fcdf6c84730/confirm（新凭据确认）
{"previewId":"p-523a6f038e9744e4","requestId":"r-http","goalId":"goal-5e781fcdf6c84730","expectedVersion":1,"patch":{"hard_conditions":{"city":"杭州","degree":"本科"}}}
HTTP 200
{"ok":true,"goalId":"goal-5e781fcdf6c84730","savedVersion":2}

POST 同一确认请求重放（断线重放）
HTTP 200
{"ok":true,"goalId":"goal-5e781fcdf6c84730","savedVersion":2}

GET /api/goals
{"ok":true,"goals":[{"id":"goal-5e781fcdf6c84730","title":"后端工程师","platform":"boss","city":"上海","query":"后端","work_mode":null,"resume_path":"C:/Users/demo/resume.md","hard_conditions":{"city":"杭州","degree":"本科"},"status":"active","version":2,"created_at":1797306478,"updated_at":1800000000}]}

GET /api/goals/goal-5e781fcdf6c84730/versions
{"ok":true,"versions":[{"version":2,"hard_conditions":{"city":"杭州","degree":"本科"},"created_at":1800000000},{"version":1,"hard_conditions":{"city":"上海"},"created_at":1797306478}]}

GET /api/workspace/snapshot?goalId=goal-5e781fcdf6c84730&version=2
{"goalId":"goal-5e781fcdf6c84730","version":2,"asOf":1797306543,"assistant":true,"jobs":[],"pending":[],"progress":[],"errors":[]}
```

模拟模型实际收到的请求 payload（落盘核对，仅来自所选 `job-a`，不含
`job-b` / `UNIQUE-JD` / `13800000000` / `王经理` / `resume_path`）：

```json
{
  "task": "goal_change_preview",
  "message": "只看杭州",
  "goal": {
    "id": "goal-5e781fcdf6c84730",
    "title": "后端工程师",
    "platform": "boss",
    "city": "上海",
    "query": "后端",
    "work_mode": null,
    "hard_conditions": {"city": "上海"},
    "status": "active",
    "version": 1
  },
  "job": {
    "job_id": "job-a",
    "title": "Python 后端工程师",
    "company": "示例科技",
    "salary": "20-30K",
    "location": "上海",
    "skills": ["Python", "FastAPI"],
    "jd": "负责后端服务开发"
  }
}
```

服务已按任务停止；端口 8797 已关闭，临时目录已删除。

## 3. 迁移升级 / 备份恢复演练

隔离目录 `D:/tmp/ys21-drill`，先只用 `0017` 之前的迁移清单建库并创建目标，
再复制含 `0017_chat_receipts.sql` / `0018_strategy.sql` 的完整清单调用
`WorkspaceStore().prepare()`：

```text
old_state: ready versions: [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
upgrade_state: ready applied: [17, 18] backup: True
confirm: {'goalId': 'goal-eb74f30cd35b48fb', 'savedVersion': 2} goal_version: 2
restore_state: restored
reupgrade_state: ready applied: [17, 18]
goal_after_restore: 1 {'city': '上海'}
confirm_after_restore: {'goalId': 'goal-eb74f30cd35b48fb', 'savedVersion': 2}
```

结论：旧库升级只追加 0017/0018 并留下升级前备份；恢复备份回到确认前状态
（目标 v1、硬条件「上海」），再次 `prepare()` 重新应用 0017/0018，对话可继续
生成预览并确认到 v2，回执随新确认重新写入。

## 4. 关闭对话回归

`ConfirmTest.test_manual_edit_and_receipt_survive_when_chat_closed` 在确认后把
模型置为不可用（模拟停用 / 关闭对话入口）：新预览报错，手动 `GoalService.patch`
仍把目标从 v2 改到 v3，版本历史保留 v1/v2/v3，已提交回执与审计记录仍在。

## 5. R3 联调修补（2026-12-15，分支 `legion/charlie-r17`）

- 编辑或同会话同目标新签发时，旧 `previewId` 记入进程内 stale 表；持旧凭据
  确认返回 409 `PREVIEW_STALE`（不再与无效 / 已取消的 `PREVIEW_INVALID` 混用）。
- 回执重放校验 `expectedVersion`：同 `requestId` 不同 `patch` 或不同
  `expectedVersion` 返回 409 `IDEMPOTENCY_CONFLICT`；同请求同内容重放仍返回原
  `{goalId, savedVersion}`，且 `saved_version = base_version + 1`。
- 路由层补零写入断言：`POST /api/chat/preview` 与取消后六张业务表计数不变，
  取消后旧凭据确认报 `PREVIEW_INVALID`。

真实 curl（隔离 `D:/tmp/charlie-r17-curl/{data,app}`，模拟模型，端口 8798）：

```text
POST /api/chat/preview → p-685a3210fd324040（patch={"hard_conditions":{"city":"杭州"}}）
业务表计数：goals=1, goal_versions=1, goal_plans=0, goal_change_receipts=0, audit_events=0

POST /api/chat/preview（编辑重签发）→ p-e2bed9879b3b4135，旧 p-685... 取代

POST /api/goals/goal-2c550a25671e462a/confirm（旧凭据 p-685...）
HTTP 409 {"ok":false,"error":"预览凭据已被编辑后的新预览取代，请使用最新预览","code":"PREVIEW_STALE"}

POST /api/goals/goal-2c550a25671e462a/confirm（新凭据 p-e2be...）
HTTP 200 {"ok":true,"goalId":"goal-2c550a25671e462a","savedVersion":2}

POST 同请求同 payload 重放
HTTP 200 {"ok":true,"goalId":"goal-2c550a25671e462a","savedVersion":2}

POST 同 requestId 改 patch={"city":"宁波"}
HTTP 409 {"ok":false,"error":"相同 requestId 对应了不同内容或标识","code":"IDEMPOTENCY_CONFLICT"}

GET /api/goals → version=2, hard_conditions={"city":"杭州","degree":"本科"}
GET /api/goals/.../versions → [2, 1]
回执：('r-http', base_version=1, saved_version=2)，goal_change_receipts=1，audit_events=1
```

测试：`python -m pytest tests/test_ys21_chat.py tests/test_ys25_parse.py -q`
→ 33 passed；新增 `test_superseded_preview_is_stale_with_zero_writes`、
`test_http_preview_and_cancel_leave_zero_business_writes`，以及 HTTP 重放改内容
409 断言。

## 6. 边界与未做

- 前端对话抽屉、标签移除与迟到响应丢弃由 Echo R3 负责；本切片只做后端契约。
- 不调用真实模型；模型不可用时返回 403/502 错误，前端保留文本转手动编辑。
- 对话确认只提交硬条件实际变化的 patch（回执 CHECK `saved_version=base_version+1`）；
  仅改非硬字段或内容无变化分别返回 `NO_VERSION_BUMP` / `NO_CHANGE`，零写入。
- 工单示例 `patch:{"cities":[...]}` 为示意；实现按目标服务实际字段
  `hard_conditions` / `city` / `query` / `work_mode` / `title` 校验，未知字段拒绝。
- 回执列名按工单 SQL 为 `saved_at`（工作摘要里的 `created_at` 未采用）。
