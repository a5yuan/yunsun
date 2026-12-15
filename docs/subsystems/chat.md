# 子系统：上下文对话（chat）

## 职责

- `src/chat_service.py`：`ChatService.preview / confirm / cancel / subscribe`，
  生成目标变更候选预览、签发短期预览凭据、原子提交确认与幂等回执。
- `src/storage/migrations/0017_chat_receipts.sql`：`goal_change_receipts`
  只存成功回执（`request_id` / `preview_id` / `goal_id` / `payload_hash` /
  `base_version` / `saved_version` / `saved_at`，`CHECK(saved_version =
  base_version + 1)`）。
- `server/routes_chat.py`：`POST /api/chat/preview` 与
  `POST /api/goals/{id}/confirm`；`server/app.py` include 一行。

**不负责**：前端对话抽屉与交互（Echo R3）、真实模型调用、平台动作审批、
计划生成与调度（YS-19）、目标日常编辑（仍走 `/api/goals`）。

## 不变量

- **对话不能直接改库**：`preview` 只读目标与所选岗位，调用
  `ModelGateway.invoke(capability="chat")` 后把候选 patch 放在内存预览凭据里；
  不写 `goals` / `goal_versions` / `goal_plans` / `goal_change_receipts` /
  `audit_events`，也不批准任何平台动作。
- **只取所选岗位允许字段**：模型 payload 的 `job` 经 `JOB_ALLOWED_FIELDS`
  白名单投影（title/company/salary/location/city/experience/degree/skills/
  welfare/industry/company_stage/company_scale/company_intro/jd），不拼同页
  其他岗位、整段历史或简历；目标侧不含 `resume_path`。联系方式、招聘者、
  原链接、内部标识不进请求。
- **目标访问权与岗位关联**：目标必须存在且请求 `version` 等于当前版本
  （否则 409 `VERSION_CONFLICT`）；岗位必须存在，且若已通过 `evaluations`
  绑定目标，则必须包含当前目标（否则 409 `JOB_GOAL_MISMATCH`）。未归类岗位
  可讨论目标。
- **字段校验同手动页**：模型输出的 patch 只允许 `title / city / query /
  work_mode / hard_conditions`，复用 `goal_service` 的文本与硬条件规范化；
  未知字段（如 `status`、`resume_path`、`cities`）或空标题直接 400
  `INVALID_PATCH`，不生成凭据。
- **预览凭据短期且绑定会话**：签发 `previewId`（5 分钟 TTL，UTC 整数秒），
  绑定会话、目标、基线版本、最终 patch 摘要与过期时间；同一会话 + 目标新签发
  时旧凭据立即失效。编辑后调用 `/api/chat/preview`（带 `previewId` + `patch`）
  由服务端重新签发，不重复调用模型；被取代的旧凭据记为 stale，持旧凭据确认
  409 `PREVIEW_STALE`；无效或已取消的凭据 409 `PREVIEW_INVALID`。
- **取消零业务写入**：`cancel` 只清内存草稿与预览凭据，不打开数据库；预览与
  取消阶段 `goals` / `goal_versions` / `goal_plans` / `goal_search_strategy` /
  `goal_change_receipts` / `audit_events` 均不得新增或修改。
- **确认幂等**：写事务 `BEGIN IMMEDIATE` 先查 `goal_change_receipts`
  （`request_id` 或 `preview_id`）。同 request + 同目标 + 同 preview + 同
  `payload_hash` 返回原 `{goalId, savedVersion}`；不同内容 / 不同标识 / 已被
  其他请求确认分别返回 409 `IDEMPOTENCY_CONFLICT` / `PREVIEW_CONFLICT`。
  双击与断线重放只升一版。
- **确认前校验**：凭据未过期（过期 410 `PREVIEW_EXPIRED`）、会话 / 目标匹配、
  最终 patch 摘要与预览一致（否则 409 `PREVIEW_PATCH_MISMATCH`）、
  `expectedVersion` 与当前目标版本均等于基线版本（否则 409
  `VERSION_CONFLICT` + `current_version`）。
- **原子提交**：同一事务完成硬条件升版、`goal_versions` 追加、活动
  `goal_plans` 全部标 `obsolete`、策略版本继承（缺行 `balanced`）、
  `goals` 更新、回执写入与 `audit_events` 追加（actor=`chat`，
  action=`goal.confirm`，detail 只记编号 / 版本 / 变更键 / 摘要，不含正文）。
  任一失败整体回滚。
- **硬条件必须实际变化**：回执约束 `saved_version = base_version + 1`，因此
  内容无变化返回 400 `NO_CHANGE`，仅改非硬字段返回 400 `NO_VERSION_BUMP`，
  均零写入。硬条件变化同时可带 `title/city/query/work_mode`。
- **通知不阻塞提交**：提交成功后通知进程内订阅者（`subscribe`）；订阅者异常
  只记 warning，不回滚已提交结果；同一目标旧版本通知不覆盖新版本。通知丢失
  后重新加载目标、版本历史与首页快照，三处版本与硬条件一致。

## 状态与流程

```text
preview(goalId, version, jobId?, message)
  │ 校验目标/版本/岗位关联 → 投影白名单 → 网关 chat
  ▼
previewId（内存凭据：session, goal, baseVersion, patchHash, expiresAt）
  ├─ 编辑：POST /api/chat/preview {previewId, patch} → 新 previewId，旧失效
  ├─ 取消：cancel() → 仅清内存，零写库
  └─ 确认：POST /api/goals/{id}/confirm {previewId, requestId, expectedVersion, patch}
        写事务：查回执 → 校验凭据/版本/摘要 → 升版 + 旧计划 obsolete
                + 策略继承 + 回执 + 审计 → COMMIT → 通知订阅者
        重放同 request → 返回原 {goalId, savedVersion}
```

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/chat/preview` | `goalId` / `version` / `jobId?` / `message` / `sessionId?`；编辑重签发带 `previewId` + `patch`。返回 `{ok, previewId, before, patch, expiresAt, changed, hardChange, requiresConfirm, stopsActivePlans}` |
| POST | `/api/goals/{id}/confirm` | `previewId` / `requestId` / `expectedVersion?` / `patch?` / `goalId?` / `sessionId?`。成功返回 `{ok, goalId, savedVersion}`；省略 `patch` 时使用预览内容 |

错误统一 `{ok:false, code, error, ...extra}`：`GOAL_NOT_FOUND` 404、
`JOB_NOT_FOUND` 404、`JOB_GOAL_MISMATCH` 409、`VERSION_CONFLICT` 409、
`PREVIEW_INVALID` / `PREVIEW_STALE` / `PREVIEW_SESSION_MISMATCH` /
`PREVIEW_GOAL_MISMATCH` / `PREVIEW_PATCH_MISMATCH` / `PREVIEW_CONFLICT` /
`IDEMPOTENCY_CONFLICT` 409、
`PREVIEW_EXPIRED` 410、`INVALID_PATCH` / `NO_CHANGE` / `NO_VERSION_BUMP` 400、
`MODEL_UNKNOWN` / `INVALID_OUTPUT` 502，网关错误码（如 `UNAUTHORIZED` 403、
`VERSION_MISMATCH` 409）原样透出。

## 数据

```sql
CREATE TABLE goal_change_receipts (
    request_id TEXT PRIMARY KEY, preview_id TEXT UNIQUE,
    goal_id TEXT REFERENCES goals(id), payload_hash TEXT,
    base_version INTEGER, saved_version INTEGER, saved_at INTEGER,
    CHECK(saved_version = base_version + 1)
);
```

审计复用 `audit_events`（0005），模型调用账本复用 `model_charges`（0014）；
预览凭据只在进程内存，不落库。时间统一 UTC 整数秒。

## 依赖方向

```
server/routes_chat.py
    ↓
src/chat_service.py
    ├── src/goal_service.py（字段校验 / 查询 / 版本规则）
    ├── src/library_service.py（所选岗位单份快照）
    ├── src/model_gateway.py（capability="chat" 预占结算）
    └── src/storage/workspace_store.py → src/app_paths.py
```

`chat_service` 不 import `server.*`；默认网关 `cache_limit=0`，避免相同
payload 命中旧候选预览。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/chat_service.py` | `ChatService` 预览 / 重签发 / 取消 / 确认 / 订阅 |
| `src/storage/migrations/0017_chat_receipts.sql` | 成功回执表与 CHECK |
| `server/routes_chat.py` | 两个对话 HTTP 路由 |
| `tests/test_ys21_chat.py` | 迁移、白名单、零写、重放、过期冲突、三处一致、HTTP |
| `docs/evidence/ys-21-chat.md` | curl 证据、字段投影、备份恢复演练 |

## 已知陷阱

- **不要放宽 patch 白名单**：模型输出不是可信输入，不能接受 `status` /
  `resume_path` / 任意键；字段规范化复用 `goal_service`，避免绕过手动页校验。
- **不要用预览 patch 直接调 `GoalService.patch` 后再写回执**：两次事务会
  在双击 / 断线时重复升版或留下无回执的版本；确认必须在同一 `BEGIN IMMEDIATE`
  事务内完成目标升版、旧计划废弃、策略继承、回执与审计。
- **回执列名是 `saved_at`**，按工单 SQL；不是 `created_at`。
- **非硬字段单独变更不走对话确认**：不会产生新版本，与回执 CHECK 冲突；
  需要改标题 / 城市等请走手动页或与硬条件一起提交。
- **通知失败不回滚**：订阅者断线时以重新加载三处视图为准；不要把业务写入
  放在通知回调里。
