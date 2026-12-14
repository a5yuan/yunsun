# YS-27-A 证据：批量工作台服务与路由

日期：2026-12-14  
分支：`legion/charlie-r10`（base `feat/yunsun-workspace`）  
范围：`0013_workbench.sql`、`src/workbench_service.py`、
`server/routes_workbench.py`、`server/app.py` 一行 include。前端批量多选
（Echo R11）与真实投递不在本切片。

## 隔离环境

```text
D:/tmp/bh-ys27-evidence-r10/data       → BOSS_DATA_DIR
D:/tmp/bh-ys27-evidence-r10/appdata    → BOSS_APPDATA_DIR
```

用 `WorkspaceStore().prepare()` 在临时目录应用真实迁移；岗位、目标、占用
全部是假数据（`job-ev-*` / `goal-ev-1` / `channel="mock"`），没有读取真实
`%APPDATA%` 的凭据、配置或用户岗位。种子脚本位于仓库外
`D:/tmp/ys27_seed_evidence.py`。

## 迁移与种子

```text
WORKSPACE ready APPLIED [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]
JOBS 100
SUBMITTED 10
UNKNOWN 5
CLEAN 85
```

0013 只新增 `workbench_batches` / `workbench_items` / `job_favorites`，
不修改既有表；重复 `prepare()` 不重复迁移（`tests/test_ys27_workbench.py`
断言 `applied == []`，`schema_migrations.version=13` 只有一行）。

## HTTP 证据

服务：

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys27-evidence-r10/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys27-evidence-r10/appdata \
python -m uvicorn server.app:app --host 127.0.0.1 --port 8897
```

`server.log` 只有正常的启动与访问日志，无 traceback。

### 100 项：85 成功 / 15 跳过

```bash
curl -s -H "Content-Type: application/json" \
  --data-binary @b100.json \
  http://127.0.0.1:8897/api/workbench/batches
```

```text
HTTP 200
ok True replayed False
state partial counts {'total': 100, 'done': 85, 'skipped': 15, 'failed': 0}
items 100
sample     [{"job_id": "job-ev-000", "result": "skipped", "reason": "ALREADY_SUBMITTED", ...},
            {"job_id": "job-ev-001", "result": "skipped", "reason": "ALREADY_SUBMITTED", ...}]
job-ev-010 {"job_id": "job-ev-010", "result": "skipped", "reason": "NEEDS_VERIFICATION", ...}
```

10 个已投岗位全部 `ALREADY_SUBMITTED`，5 个 `unknown` 占用全部
`NEEDS_VERIFICATION`；其余 85 个 `done/ENQUEUED`。

### 幂等回放

同 `request_id`、同 `(action, job_ids)` 再发一次：

```text
REPLAY HTTP 200
replayed True counts {'total': 100, 'done': 85, 'skipped': 15, 'failed': 0}
DB batches 1 items 100
submitted total 10 claims 5
```

回放不新增批次头，也不更新 100 条明细；`submitted` 与占用数量保持不变。
同一集合以相反顺序重发仍返回 `replayed=true`：冻结与比较都使用排序后的
`job_ids`，集合变化才是冲突（`tests/test_ys27_workbench.py` 覆盖）。

### 同号异内容 → 409

把最后一个 job_id 换成不存在的岗位后重发：

```text
{"ok":false,"error":"同一 request_id 已提交过不同的 action 或 job_ids","code":"REQUEST_CONFLICT"}
CONFLICT HTTP 409
```

### 未知岗位 → failed/NOT_FOUND

```json
{"ok": true, "replayed": false, "batch": {
  "request_id": "b-missing", "action": "favorite",
  "job_ids": ["job-ev-099", "job-missing"],
  "state": "partial",
  "counts": {"total": 2, "done": 1, "skipped": 0, "failed": 1},
  "items": [
    {"job_id": "job-ev-099", "result": "done", "reason": "FAVORITED", ...},
    {"job_id": "job-missing", "result": "failed", "reason": "NOT_FOUND", ...}
  ]}}
```

未知岗位的失败明细**落库**（`workbench_items` 不建 `jobs` 外键），回放
`GET /api/workbench/batches/b-missing` 仍能看到两项。

### 看板

```text
GET /api/workbench/board
{"ok":true,"bucket":"","items":[],"total":0,"next_cursor":null,
 "counts":{"review":85,"prepare":0,"enqueue":0,"verify":5,"submitted":10}}

GET /api/workbench/board?bucket=prepare&limit=3
{"ok":true,"bucket":"prepare","items":[
  {"job_id":"job-ev-022","platform":"boss","title":"假岗位 022","company":"",
   "updated_at":1800000022,"submitted":false,"drafted":false,"claim_state":null,
   "status":"new","favorited":false,"reviewed":true,"enqueued":true,
   "bucket":"prepare"}],
 "total":1,"next_cursor":null,
 "counts":{"review":82,"prepare":1,"enqueue":2,"verify":5,"submitted":10}}
```

- 只做 `enqueue` 不会把岗位移进「待投递」：待投递要求
  `drafted=1 AND submitted=0 AND 无未决占用`。所以 100 项入队后
  `review` 仍是 85。
- 对 `job-ev-020..022` 执行 `review` 后它们进入待准备；再对
  `job-ev-020/021` 执行 `prepare` 后进入待投递，待准备剩 `job-ev-022`。
- 五个桶 `82 + 1 + 2 + 5 + 10 = 100`，互斥且不重不漏；5 个 `unknown`
  占用只出现在待核实。

### 复核 / 准备草稿

```text
b-review  {"state":"done","counts":{"total":3,"done":3,...},
           "items":[{"job_id":"job-ev-020","result":"done","reason":"REVIEWED"},...]}
b-prepare {"state":"done","counts":{"total":2,"done":2,...},
           "items":[{"job_id":"job-ev-020","result":"done","reason":"DRAFTED"},...]}
```

`review` 只写 `workbench_items` 标记，不写 `job_reviews.review_json`；
`prepare` 只把 `job_reviews.drafted` 置 1，`submitted` 保持 0。重复执行
同一动作分别返回 `ALREADY_REVIEWED` / `ALREADY_DRAFTED`
（`tests/test_ys27_workbench.py` 覆盖）。

### 收藏直连接口

```text
POST   /api/workbench/favorites/job-ev-020 → {"ok":true,"job_id":"job-ev-020","favorited":true,"created":true}
DELETE /api/workbench/favorites/job-ev-020 → {"ok":true,"job_id":"job-ev-020","favorited":false,"removed":true}
POST   /api/workbench/favorites/job-absent → HTTP 404 {"ok":false,"error":"岗位不存在","code":"NOT_FOUND"}
```

取消收藏只删 `job_favorites` 关系，不删除岗位。

## 测试

```bash
python -m pytest tests/test_ys27_workbench.py -q
# 13 passed

python -m pytest tests/test_ys24_library_api.py tests/test_ys26_detail_api.py \
  tests/test_ys24_library.py tests/test_ys08_workspace_store.py -q
# 48 passed, 12 subtests passed

python -m ruff check src/workbench_service.py server/routes_workbench.py \
  server/app.py tests/test_ys27_workbench.py
# All checks passed!
```

覆盖：0013 只应用一次；100 项 → `done=85, skipped=15`；回放不新增行；
同号异内容 409；未知岗位 `failed/NOT_FOUND` 落库；`CLAIM_PENDING`；
输入上限与重复 ID；`prepare` 只写草稿；`enqueue` / `prepare` 零外部发送
（`smtplib.SMTP` 与 `server.app.send_mail` 一调用即失败，断言 0 次）且
不创建 `application_claims`；收藏幂等；`review` 不碰权威复核；五桶计数、
分页、排序与非法参数；并发同号只写一个批次头。

## 边界

- `enqueue` 只写工作台标记，不调用邮件 / 站内通道，不创建占用；真正的
  发送仍归后续投递切片。
- `review` 不是权威复核状态，YS-06 的 `job_reviews.review_json` 与
  `tracking.json` 未被修改。
- 前端多选、确认冻结、结果汇总 UI 由 Echo R11 接入；本切片只保证接口契约。
