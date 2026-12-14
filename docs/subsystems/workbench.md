# 子系统：批量工作台（workbench）

## 职责

- `src/workbench_service.py`：冻结批量请求、逐项校验与内部结果落库、五桶看板。
- `src/storage/migrations/0013_workbench.sql`：批次头、逐项明细、收藏关系。
- `server/routes_workbench.py`：HTTP 薄包装，只做参数解析与错误码映射。

**不负责**：真实邮件 / 站内投递、批量授权、前端多选与确认框（Echo R11）、
权威复核状态迁移（仍归 YS-06）、把草稿变成提交。`enqueue` 只写工作台标记，
不调用任何发送通道，也不创建 `application_claims`。

数据只写 `workspace.sqlite3`；表结构必须经 `WorkspaceStore.prepare()` 应用，
不绕开 YS-08 的锁、备份与版本校验。

## 不变量

- **提交事实只认 `job_reviews.submitted=1`**。`prepare` 只写 `drafted=1`；
  `enqueue` 不写 `job_reviews`，也不改 `submitted`。
- **逐项校验顺序固定**：岗位存在 → 已提交 → `application_claims` 占用
  （`pending` 优先于 `unknown`）→ 动作幂等 → 执行。已投、占用中、结果未知
  的岗位不会被再次执行任何动作。
- **整批一个写事务**：`BEGIN IMMEDIATE` 内先写批次头再逐项处理。并发同号
  请求只有一个能写头；另一个在锁释放后看到已有头，按 `replayed=true` 只读
  明细。批次头与明细同时提交，不会留下「有头无明细」的半批。
- **同号幂等、异内容冲突**：`request_id` 相同且 `(action, 排序后的 job_ids)`
  与冻结值完全一致时回放；任一不同返回 `409 REQUEST_CONFLICT`。同一集合
  以不同提交顺序重发仍算同一请求。
- **五桶互斥**：按流程最靠后的状态归类，顺序为已投递 → 待核实 → 待投递 →
  待准备 → 待复核。`pending` 占用正在执行中，不属于任何桶，避免看板引导
  重复入队；它只能等结果或走 YS-15 的核实流程。
- **看板顺序与 YS-24 一致**：`jobs.updated_at DESC, jobs.id DESC`；游标是
  `(updated_at, id)` 的 URL-safe base64，严格小于、不重不漏。
- **工作台表不建 `jobs` 外键**：明细是「请求当时要处理哪些岗位」的审计记录。
  未知岗位必须能落 `failed/NOT_FOUND`；YS-09 重新 stage 会
  `DELETE FROM jobs`，外键会阻断切换或级联抹掉明细。岗位存在性始终在服务层
  以 `jobs` 表实时校验。
- **`review` 只是工作台内部标记**：`workbench_items` 中
  `action='review' AND result='done'` 才算一次复核；不写 `review_json`，
  不碰 `tracking.json`。权威复核仍归 YS-06。
- **`reason` 永远是稳定短码**：成功 `REVIEWED` / `FAVORITED` / `DRAFTED` /
  `ENQUEUED`；跳过 `ALREADY_SUBMITTED` / `CLAIM_PENDING` /
  `NEEDS_VERIFICATION` / `ALREADY_REVIEWED` / `ALREADY_FAVORITE` /
  `ALREADY_DRAFTED` / `ALREADY_ENQUEUED`；失败 `NOT_FOUND`。前端按短码
  翻译，不解析中文文案。

## 依赖方向

```
server/routes_workbench.py → src/workbench_service.py → src/storage/workspace_store.py
                                                      → src/app_paths.py
```

`src/` 不 import `server.*`。工作台服务不 import `review_service` /
`evaluation_service` / 邮件发送模块：复核与占用只读数据库事实，写动作只碰
本服务的表和 `job_reviews.drafted`。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/workbench_service.py` | 批次校验、幂等回放、逐项动作、五桶看板 |
| `src/storage/migrations/0013_workbench.sql` | `workbench_batches` / `workbench_items` / `job_favorites` |
| `server/routes_workbench.py` | `/api/workbench/*` 路由 |
| `tests/test_ys27_workbench.py` | 100 项验收、幂等、冲突、零发送、看板、并发 |

## 接口

服务层：

```python
WorkbenchService().submit_batch(request_id, job_ids, action)
# -> {"replayed": bool, "batch": {...}}
WorkbenchService().get_batch(request_id)
# -> batch
WorkbenchService().board(bucket="", limit=30, cursor=None)
# -> {"bucket", "items", "total", "next_cursor", "counts"}
WorkbenchService().add_favorite(job_id) / remove_favorite(job_id)
```

`action` 只允许 `review` / `favorite` / `prepare` / `enqueue`；`job_ids`
非空、去空白后不得重复、最多 500 个；`request_id` 非空且不超过 128 字符。
`bucket` 只允许 `review` / `prepare` / `enqueue` / `verify` / `submitted`，
空值返回各桶计数、`items` 为空。

`batch` 形状：

```json
{
  "request_id": "b1",
  "action": "enqueue",
  "job_ids": ["j1", "j2"],
  "created_at": 1800000000,
  "state": "partial",
  "counts": {"total": 2, "done": 1, "skipped": 1, "failed": 0},
  "items": [
    {"job_id": "j1", "result": "done", "reason": "ENQUEUED", "updated_at": 1800000000},
    {"job_id": "j2", "result": "skipped", "reason": "ALREADY_SUBMITTED", "updated_at": 1800000000}
  ]
}
```

`state` 由计数派生：全部 `done` 为 `done`；有成功也有跳过 / 失败为
`partial`；全跳过为 `skipped`；无成功且有失败为 `failed`。

HTTP 层（`server/routes_workbench.py`）：

| 方法 | 路径 | 返回 |
|---|---|---|
| POST | `/api/workbench/batches` | `{ok, replayed, batch}` |
| GET | `/api/workbench/batches/{request_id}` | `{ok, batch}`（不存在 404） |
| GET | `/api/workbench/board?bucket=&limit=&cursor=` | `{ok, bucket, items, total, next_cursor, counts}` |
| POST | `/api/workbench/favorites/{job_id}` | `{ok, job_id, favorited, created}` |
| DELETE | `/api/workbench/favorites/{job_id}` | `{ok, job_id, favorited, removed}` |

错误码：`INVALID_FIELD` / `INVALID_ACTION` / `INVALID_LIMIT` /
`INVALID_CURSOR` / `INVALID_BUCKET` / `DUPLICATE_JOB_ID`（400）、
`REQUEST_CONFLICT`（409）、`NOT_FOUND`（404）、`DB_ERROR` /
`FOREIGN_KEYS_OFF`（500）、`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。
HTTP 把输入类错误映射为 `BAD_REQUEST` / `BAD_ACTION` / `BAD_LIMIT` /
`BAD_CURSOR` / `BAD_BUCKET`；其余短码原样返回。

## 数据

```sql
CREATE TABLE workbench_batches (
    request_id TEXT PRIMARY KEY,
    action TEXT CHECK(action IN ('review','favorite','prepare','enqueue')),
    job_ids_json TEXT CHECK(json_valid(job_ids_json) AND json_type(job_ids_json)='array'),
    created_at INTEGER NOT NULL
);

CREATE TABLE workbench_items (
    request_id TEXT NOT NULL REFERENCES workbench_batches(request_id) ON DELETE CASCADE,
    job_id TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('pending','done','skipped','failed')),
    reason TEXT,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (request_id, job_id)
);

CREATE TABLE job_favorites (
    job_id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL
);
```

看板查询只读 `jobs` / `job_reviews` / `application_claims` /
`job_company_index` / `workbench_items` / `job_favorites`，不修改任何业务表。
`counts` 由一条 `SUM(CASE ...)` 聚合查询得出，分页在同一个只读事务内。

## 已知陷阱

- **`enqueue` 不会把岗位送进「待投递」桶**：待投递的条件是
  `drafted=1 AND submitted=0 AND 无未决占用`。要让岗位出现在待投递，先
  `prepare` 写草稿，再 `enqueue` 记标记；单独 `enqueue` 只留下
  `enqueued=true` 的内部痕迹。
- **复核行缺失**（`job_reviews` 无该岗位）按「未提交、未草稿」处理，
  `prepare` 会补建一行。历史导入正常情况下每个岗位都有一行；缺失不当作
  已提交，也不阻断收藏 / 复核 / 入队。
- **工作台不清理孤儿收藏**：`stage` 删除岗位后 `job_favorites` 可能留下
  旧 job_id；看板只 JOIN 现有的 `jobs`，孤儿行不影响展示，重新导入同一
  稳定 ID 时收藏自然恢复。
- **`job_ids_json` 保存排序后的 ID 列表**：回放比较 `(action, 排序后的
  job_ids)`。同一集合换了提交顺序仍回放；集合少一个 / 多一个 / 换一个才
  是冲突。

## 测试方式

```bash
python -m pytest tests/test_ys27_workbench.py -q
```

覆盖：0013 迁移只应用一次、100 项含 10 已投 / 5 待核实 → `done=85,
skipped=15`、回放不新增行、同号异内容 409、未知岗位 `failed/NOT_FOUND`
落库、`CLAIM_PENDING`、输入上限、`prepare` 只写草稿、`enqueue` / `prepare`
零外部发送且不创建占用、收藏幂等与直连接口、`review` 不碰权威复核、
五桶计数 / 分页 / 顺序 / 非法参数、并发同号只写一个批次头。
