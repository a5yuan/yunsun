# 子系统：首页快照（workspace）

## 职责

- `src/workspace_service.py`：`WorkspaceService.snapshot`，首页只读聚合。
- `server/routes_workspace.py`：`GET /api/workspace/snapshot` HTTP 薄包装。
- 不负责：前端首页（Echo R2）、YS-21 对话、YS-22 专家、任何模型调用 /
  任务恢复 / 平台访问。

## 不变量

- **只读、零副作用**：SQLite 以 `mode=ro` 打开，一个 `BEGIN` 读事务覆盖
  岗位 / 待确认 / 进展三个区，读取同一快照。不调用
  `ModelGateway.invoke`，不调用 `TaskService.scan/advance`，不碰浏览器。
- **手动视图不串目标**：`goalId` 为空时只返回未绑定任何目标评估的岗位
  （`source="manual"`）、`tasks.goal_id IS NULL` 的任务及其审批；不内连接
  `goal_plans` / `plan_runs`。
- **目标视图按当前版本**：岗位来自 `evaluations` 中 `goal_id` 与
  `goal_version` 同时匹配当前目标的记录；评估不跨目标、不跨版本复用。
  任务按 `tasks.goal_id + goal_version` 过滤；审批通过任务归属过滤。
- **`source` 语义**：目标视图里岗位被当前目标版本的 `goal_plans.steps_json`
  引用过为 `assistant`（智能推荐），否则为 `manual`（手动评估）；手动视图
  恒为 `manual`。只读真实数据，不猜。
- **版本不符回最新版本**：请求 `version` 与目标当前版本不一致时，响应里
  `version` 是当前最新版本，三区按最新版本取数，不拼接旧版本的评估 / 任务；
  前端比较版本后整页重载。`version` 缺省表示只看最新。
- **稳定排序与分页**：三区各自 `limit`（1–100，默认 20），按
  `updated_at DESC, id DESC`（审批用 `created_at`）倒序；可选
  `jobsCursor` / `pendingCursor` / `progressCursor` 是 URL-safe base64 JSON，
  绑定分区、目标（手动视图为空串）、版本、排序时间和稳定标识，不匹配返回
  `400 BAD_CURSOR`。版本冲突响应忽略旧游标。
- **单区失败隔离**：每个区在独立 `SAVEPOINT` 内读取；某区抛异常只回滚该区，
  `errors` 追加 `{section, code:"RETRYABLE", retryable:true, message}`，其余
  区照常返回，HTTP 仍是 200。
- **助手开关不弹配置**：`assistant` 只在网关存在已授权且配置了 model 的
  主/备路由时为 `true`；未配置、未授权或读配置失败一律 `false`。
- **待确认不沿用旧授权**：只列 `approvals.status='pending'`；超过
  `expires_at` 的行保留并标 `expired=true`，前端显示已失效。
- **草稿不计投递**：岗位 `status` 派生顺序仍为
  `submitted → unknown → pending → drafted → new`。

## 接口

服务层：

```python
WorkspaceService(clock=..., gateway=...).snapshot(
    goal_id=None, version=None, limit=20, cursors=None
)
# -> {goalId, version, asOf, assistant, jobs, pending, progress, errors}
```

HTTP（`server/routes_workspace.py`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/workspace/snapshot?goalId=&version=&limit=` | 首页快照；可附带 `jobsCursor` / `pendingCursor` / `progressCursor` |

成功直接返回快照对象（字段以工单示例为准）：

```json
{
  "goalId": "g1",
  "version": 3,
  "asOf": 1797206400,
  "assistant": false,
  "jobs": [
    {"jobId": "j1", "source": "manual", "title": "测试工程师",
     "platform": "boss", "company": "青屿科技", "score": 80,
     "reasons": [], "status": "submitted", "submitted": true,
     "drafted": false, "updatedAt": 1797200000, "evaluatedAt": 1797200000}
  ],
  "pending": [
    {"approvalId": "a1", "taskId": "t1", "reason": "核对草稿",
     "target": "hr@example.com", "action": "send_mail", "seq": 2,
     "createdAt": 1797200000, "expiresAt": 1797200900, "expired": false}
  ],
  "progress": [
    {"taskId": "t1", "done": 2, "total": 3, "state": "paused",
     "owner": "manual", "blockedReason": null, "updatedAt": 1797200000}
  ],
  "errors": []
}
```

`asOf` 与所有时间是 UTC 整数秒。请求层错误沿用
`{ok:false, code, error}`：`BAD_LIMIT` / `BAD_VERSION` / `BAD_CURSOR`
（400）、`GOAL_NOT_FOUND`（404；目标已删除时前端回选择页）。
`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。

## 依赖方向

```text
server/app.py
    ↓ include_router
server/routes_workspace.py
    ↓
src/workspace_service.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py
src/model_gateway.py（只读 gateway_config；不 invoke）
```

`workspace_service` 不 import `server.*`，不写业务表，不访问平台。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/workspace_service.py` | 首页快照只读聚合与分区错误隔离 |
| `server/routes_workspace.py` | `/api/workspace/snapshot` 参数解析与错误码映射 |
| `tests/test_ys20_workspace.py` | 零模型调用、手动视图隔离、版本、排序、游标、单区错误、HTTP 契约 |
| `docs/evidence/ys-20-workspace.md` | 隔离假数据与真实响应输出 |
| `docs/tickets/YS-20.md` | 工单与执行记录 |

## 已知陷阱

- **手动视图不等于查全部岗位**：有任意目标评估的岗位不会出现在手动视图；
  想回到目标视图必须带 `goalId`。
- **审批 `reason` 来自 `op_json`**：没有显式 `reason` 时退回动作名，前端不要
  解析中文文案；审批正文不回传。
- **`errors` 是数组不是对象**：前端按 `section` 定位失败区，单区失败时其余
  区仍可渲染，不要整页报错。
- **当前响应不返回下一页游标**：本切片只实现游标消费与绑定校验；前端若需
  多页游标输出需在 R2 联调时补充（不改已验证的顶层字段）。
