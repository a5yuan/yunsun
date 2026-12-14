# 子系统：审批与全局暂停（approval_service）

## 职责

- `src/approval_service.py`：外部动作的申请（`request`）、人工决定（`decide`）、
  一次性消费（`consume`）、全局暂停（`pause_all` / `resume_all`）与审计。
- `src/storage/migrations/0005_approvals.sql`：`approvals`、`dispatch_control`、
  `audit_events` 三张表与 `approval_live` 部分唯一索引。
- `server/app.py` 审批段：`/api/approvals*` 与 `/api/control*` 六条路由。

不负责：GUI 审批页（Echo R3）、真实邮件发送、任务调度（YS-13）、执行器重试。
本切片不提供 `POST /consume` 路由：执行器在通过权限核对后直接调用
`ApprovalService.consume`，避免外部动作被 HTTP 层绕过条件更新。

## 不变量

- **内容指纹覆盖全部动作字段**：`op` 按固定顶层字段序（`CANONICAL_FIELD_ORDER`）
  和嵌套键升序编码为 UTF-8 JSON，再取 SHA-256。相同内容的不同键序得到同一
  digest；改收件人、附件摘要/大小或正文都会得到新 digest。不得只比较文件路径。
- **内容变更立即作废旧审批**：同一 `(task_id, seq)` 再次 `request` 且 digest
  或 `draft_rev` 不同，旧的 `pending`/`approved` 记录转为 `invalid`，再建新
  `pending`。`approval_live` 部分唯一索引兜底「同一任务步骤最多一条活审批」。
- **只有可信用户能决定**：`decide(actor=...)` 与 `resume_all(actor=...)` 只接受
  `manual`；助手传入 `assistant` 返回 `403 FORBIDDEN` 并写一条拒绝审计，审批
  状态不变。`request` 允许 `assistant`（助手只能申请）。
- **消费恰好一次**：`consume` 的条件 UPDATE 同时校验 `status='approved'`、
  digest、`draft_rev`、`expires_at > now` 和控制行 `paused=0`，必须恰好命中
  一行；并发重复消费至多一个成功，其余返回 `409 ALREADY_CONSUMED`。
- **过期惰性落盘**：`pending` 或 `approved` 记录在 `decide` / `consume` 时发现
  超过 `expires_at`，先把状态写为 `expired` 并提交，再返回 `410 EXPIRED`；
  不会因为抛出异常把过期标记回滚。
- **暂停失败关闭**：`dispatch_control` 缺 `global` 行时按暂停处理，`consume`
  返回 `409 PAUSED`，`resume_all` 返回 `503 CONTROL_MISSING`。暂停写在库里，
  重启后仍生效；`pause_all` 允许助手（紧急刹车），`resume_all` 不允许。
- **审计不留正文**：`audit_events.detail_json` 只写任务、步骤、draft_rev、
  digest、状态等摘要；收件人、主题、正文、附件名不得进入审计。
- **时间统一 UTC Unix 整数秒**；默认有效期 15 分钟（`APPROVAL_TTL_SECONDS`）。
- **经 YS-08 入口建库**：首次读写前调用 `WorkspaceStore.prepare()`，不自行
  指定数据库路径或 SQL 文件。

## 状态机

```text
request ──> pending ──decide(approve)──> approved ──consume──> consumed
               │                            │
               │ decide(reject)             └─ 再 request 新内容 ─> invalid
               ▼
           rejected

pending / approved ── 超过 expires_at 后首次 decide/consume ──> expired
```

- `rejected`、`invalid`、`expired`、`consumed` 都是终态，不能再次决定。
- `consumed_at` 仅在 `consumed` 时非空；`decided_at` 在 `approved` / `rejected` /
  `consumed` 时非空，被作废的 `invalid` 记录保留原决定时间。

## API 契约

| 方法与路径 | 请求 | 成功响应 |
|---|---|---|
| `GET /api/approvals?task_id=` | 可选任务过滤 | `{ok:true, approvals:[...]}` |
| `POST /api/approvals` | `{task_id, seq, draft_rev, op, actor?}` | `{ok:true, approval}` |
| `POST /api/approvals/{id}/decide` | `{decision, draft_rev, actor?}` | `{ok:true, approval}` |
| `GET /api/control` | — | `{ok:true, paused}` |
| `POST /api/control/pause_all` | `{}` | `{ok:true, paused:true}` |
| `POST /api/control/resume_all` | `{}` | `{ok:true, paused:false}` |

`approval` 字段：`id`、`task_id`、`seq`、`draft_rev`、`digest`、`status`、
`expires_at`、`decided_at`、`decided_by`、`consumed_at`、`created_at`。
`op` 只在申请时提交，响应不回传正文；GUI 需要的预览应在 R3 从权威草稿读取。

错误响应统一 `{ok:false, error:<文案>, code:<稳定错误码>, ...}`：

| code | HTTP | 含义 |
|---|---|---|
| `INVALID_REQUEST` / `INVALID_FIELD` | 400 | 请求体或字段不合法 |
| `NOT_FOUND` | 404 | 审批记录或任务步骤不存在 |
| `FORBIDDEN` | 403 | 助手尝试批准/拒绝/解除暂停 |
| `DRAFT_CHANGED` | 409 | 草稿修订号不一致 |
| `DIGEST_CHANGED` | 409 | 内容摘要不一致（内容已变更或摘要被篡改） |
| `ALREADY_DECIDED` / `ALREADY_CONSUMED` | 409 | 已决定 / 已消费 |
| `NOT_APPROVED` | 409 | 未批准（含 rejected / invalid / pending） |
| `PAUSED` | 409 | 全局暂停中，暂不执行外部动作 |
| `CONFLICT` | 409 | 预检查后状态被并发改变 |
| `EXPIRED` | 410 | 审批过期，需要重新预览 |
| `CONTROL_MISSING` | 503 | 控制行缺失，拒绝解除暂停 |
| `WORKSPACE_NOT_READY` | 503 | 工作台库不可用 |

## 审计

每次 `request`、`decide`、`consume`、`pause_all`、`resume_all` 及过期/作废
都在**同一事务**写 `audit_events`：

| action | 触发 |
|---|---|
| `approval.requested` | 新建待审 |
| `approval.approved` / `approval.rejected` | 人工决定 |
| `approval.decide_denied` / `control.resume_denied` | 助手越权尝试 |
| `approval.invalidated` | 新内容使旧记录作废 |
| `approval.expired` | 惰性发现过期 |
| `approval.consumed` | 执行器消费成功 |
| `control.pause_all` / `control.resume_all` | 全局暂停切换 |

按 `ORDER BY at, id` 可还原完整时序。`detail_json` 白名单式地只记录摘要。

## 依赖方向

```
server/app.py → src/approval_service.py → src/storage/workspace_store.py → src/app_paths.py
```

`approval_service` 不导入 `server/`、任务执行器、采集器、AI 或浏览器模块；
与 `task_service` 只共享数据库文件，不共享实现（事务代码刻意各自独立，
避免跨工单耦合）。迁移编号 `0005` 已锁定，不得改名，否则发行包校验和失败。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/approval_service.py` | 规范化 JSON、digest、状态转换、全局暂停与审计 |
| `src/storage/migrations/0005_approvals.sql` | 三张表、活审批唯一索引 |
| `server/app.py` | 文件末尾审批段，先于静态目录挂载注册 |
| `tests/test_ys12_approvals.py` | 24 条离线用例：服务层 + API + 并发 + 重启 + 迁移升级 |

## 已知陷阱

- 路由必须注册在 `app.mount("/", StaticFiles(...))` **之前**。
- 事务内「先写过期标记再 `raise`」会连同审计一起回滚；过期/拒绝路径必须
  在事务提交后再抛错（`decide` / `consume` 已按此实现）。
- `request` 的幂等只对「同 digest + 同 draft_rev + 仍 pending」成立；内容变了
  就是新审批，旧记录作废而不是覆盖。
- Windows 命令行 curl 会把中文参数转成 ANSI，HTTP 证据必须用 UTF-8 载荷文件
  配 `--data-binary`（见 `docs/evidence/ys-12-approvals.md`）。
- 助手任务必须有 `goal_id`（YS-11 约束）；审批本身只校验 `(task_id, seq)` 存在。

## 测试方式

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys12-approvals/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys12-approvals/appdata \
python -m pytest tests/test_ys12_approvals.py -q
```

真实 HTTP 证据见 `docs/evidence/ys-12-approvals.md`（隔离目录 + curl 全流程 +
并发消费 + 重启后暂停仍生效 + 审计时序）。
