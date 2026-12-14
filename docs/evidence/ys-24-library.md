# YS-24-A 证据：历史岗位检索底座

日期：2026-12-14  
分支：`legion/delta-r7`（base `feat/yunsun-workspace`）  
范围：服务层（迁移 + `LibraryService` + 回填钩子），不含 HTTP / 前端。

## 隔离环境

```text
BOSS_DATA_DIR=<临时目录>/data
BOSS_APPDATA_DIR=<临时目录>/appdata
```

使用 `tempfile.mkdtemp(dir="D:/tmp", prefix="bh-ys24-evidence-")` 创建独立
目录。全部岗位、公司、复核与占用都是假数据：

```text
job-ev-1  boss  Python 后端工程师  青屿科技     updated_at=1800000300  submitted=1
job-ev-2  boss  数据工程师         Acme 数据    updated_at=1800000200  drafted=1
job-ev-3  xhs   Python 后端工程师  青屿科技     updated_at=1800000200  claim=unknown
job-ev-4  boss  运营              （空公司）    updated_at=1800000100
job-ev-5  boss  后端实习生        青屿科技     updated_at=1800000300
```

`job-ev-1` 有两份 occurrence（两个来源文件），用于验证重复来源不重复返回。
没有读取任何真实 `%APPDATA%` 凭据、配置或用户岗位。

## 迁移

```text
VERSIONS [1, 2, 3, 4, 5, 8, 9, 10, 12]
PREPARE {'state': 'ready', 'applied': [1, 2, 3, 4, 5, 8, 9, 10, 12], ...}
```

0012 只新增 `job_company_index` 与查询索引，并从已有
`job_occurrences.fields_json` 回填公司名；不修改 `jobs` / `job_reviews`。

```text
INDEX [('job-ev-1', '青屿科技'), ('job-ev-2', 'Acme 数据'),
       ('job-ev-3', '青屿科技'), ('job-ev-5', '青屿科技')]
```

`job-ev-4` 的 company 为空，不写投影行；读取时按空字符串返回，不猜公司名。

## 查询输出

第一页 `limit=3`：同一 `updated_at` 用 `id DESC` 破平；`total` 是过滤后的全量，
不是当前页长度。

```json
{"items": [
  {"job_id": "job-ev-5", "platform": "boss", "title": "后端实习生",
   "company": "青屿科技", "updated_at": 1800000300,
   "submitted": false, "drafted": false, "claim_state": null, "status": "new"},
  {"job_id": "job-ev-1", "platform": "boss", "title": "Python 后端工程师",
   "company": "青屿科技", "updated_at": 1800000300,
   "submitted": true, "drafted": false, "claim_state": null, "status": "submitted"},
  {"job_id": "job-ev-3", "platform": "xhs", "title": "Python 后端工程师",
   "company": "青屿科技", "updated_at": 1800000200,
   "submitted": false, "drafted": false, "claim_state": "unknown", "status": "unknown"}
 ], "total": 5,
 "next_cursor": "eyJpZCI6ImpvYi1ldi0zIiwidXBkYXRlZF9hdCI6MTgwMDAwMDIwMH0"}
```

第二页带上游标，没有重漏：

```json
{"items": [
  {"job_id": "job-ev-2", "platform": "boss", "title": "数据工程师",
   "company": "Acme 数据", "updated_at": 1800000200,
   "submitted": false, "drafted": true, "claim_state": null, "status": "drafted"},
  {"job_id": "job-ev-4", "platform": "boss", "title": "运营",
   "company": "", "updated_at": 1800000100,
   "submitted": false, "drafted": false, "claim_state": null, "status": "new"}
 ], "total": 5, "next_cursor": null}
```

关键词去首尾空格并匹配公司名（`q=" 青屿 "`，大小写不敏感只影响 ASCII；
中文按原样子串匹配）；`job-ev-1` 虽有重复 occurrence，只返回一次：

```json
{"items": [job-ev-5, job-ev-1, job-ev-3], "total": 3, "next_cursor": null}
```

状态过滤：

```text
SUBMITTED  {"items": [job-ev-1], "total": 1}
DRAFTED    {"items": [job-ev-2], "total": 1}   # 只有草稿，不算已投
UNKNOWN    {"items": [job-ev-3], "total": 1}   # claim_state=unknown，单列
PLATFORM_XHS {"items": [job-ev-3], "total": 1} # 同名 boss 岗位不合并
```

## 详情

`detail("job-ev-1")` 返回最早的一份快照，并标明来源：

```json
{
  "title": "Python 后端工程师", "company": "青屿科技",
  "collected_at": "2026-12-14 10:00",
  "job_id": "job-ev-1", "platform": "boss", "source_id": "job-ev-1",
  "updated_at": 1800000300, "snapshot_at": "2026-12-14 10:00",
  "source": {"file": "output/boss/jobs_2026-12-14.json", "row_no": 0},
  "submitted": true, "drafted": false, "claim_state": null, "status": "submitted"
}
```

没有快照的岗位：

```text
DETAIL_MISSING NOT_FOUND
```

## 测试

```bash
python scripts/run_tests.py tests.test_ys24_library -v
```

```text
Ran 14 tests in 1.139s
OK
合计 14 个用例（不含子进程模块），全绿
```

覆盖：同 `updated_at` 用 id 破平；翻页无重漏；重复来源只返回一个岗位；仅草稿
不算已投；`unknown` 单列且不混入草稿/已投；同名不同平台不合并；过滤变更重置
游标；空结果 `total=0`；标题/公司大小写与去空格；详情快照与 `NOT_FOUND`；
无效游标报错；0012 从旧库回填；stage/activate 后投影跟着权威快照走。

相关回归：

```bash
python scripts/run_tests.py tests.test_ys09_history_migration tests.test_ys09_switch -v
# Ran 26 tests ... OK

python scripts/run_tests.py tests.test_ys08_workspace_store \
  tests.test_ys15_evaluations tests.test_ys10_goals_api -v
# Ran 40 tests ... OK

python -m ruff check src/library_service.py src/history_migration.py \
  tests/test_ys24_library.py
# All checks passed!
```

## 回退

本切片只新增 `job_company_index` 与索引，不修改既有业务列；停用检索时直接不调用
`LibraryService` 即可，复核列表仍按原路径工作。投影异常时按 YS-09 的规则从
`job_occurrences.fields_json` 重建，不删除岗位或复核事实。迁移事务失败由
`WorkspaceStore` 先备份再整体回滚（YS-08 已有覆盖）。

## R2 HTTP 路由证据（2026-12-14，`legion/delta-r8`）

隔离目录：`tempfile.mkdtemp(dir="D:/tmp", prefix="bh-delta-r8-evidence-")`；
`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 均指向该目录。假数据只有 4 个岗位
（英文标题 / 公司，避免终端编码干扰），没有联系人、简历或真实凭据。

### 迁移

```text
PREPARED {"state": "ready", "applied": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12]}
```

### 列表与游标

```text
PAGE1 200 {"ok": true, "items": [
  {"job_id": "job-ev-1", "platform": "boss", "title": "Python Backend Engineer",
   "company": "Qingyu Tech", "updated_at": 1800000300, "submitted": true,
   "drafted": false, "claim_state": null, "status": "submitted"},
  {"job_id": "job-ev-3", "platform": "xhs", "title": "Python Backend Engineer",
   "company": "Qingyu Tech", "updated_at": 1800000200, "submitted": false,
   "drafted": false, "claim_state": "unknown", "status": "unknown"}
 ], "total": 4,
 "next_cursor": "eyJpZCI6ImpvYi1ldi0zIiwidXBkYXRlZF9hdCI6MTgwMDAwMDIwMH0"}

PAGE2 200 {"ok": true, "items": [
  {"job_id": "job-ev-2", "platform": "boss", "title": "Data Engineer",
   "company": "Acme Data", "updated_at": 1800000200, "submitted": false,
   "drafted": true, "claim_state": null, "status": "drafted"},
  {"job_id": "job-ev-4", "platform": "boss", "title": "Operations",
   "company": "", "updated_at": 1800000100, "submitted": false,
   "drafted": false, "claim_state": null, "status": "new"}
 ], "total": 4, "next_cursor": null}
```

同一 `updated_at` 按 `id DESC` 破平，两页合起来无重漏；请求里带
`ignored=yes` 没有影响结果。`status=submitted` 只返回 1 条，
`status=drafted` 只返回草稿 1 条，`unknown` 保留原 `claim_state`。

### 错误与详情

```text
BAD_CURSOR 400 {"ok": false, "error": "cursor 不是有效的分页位置", "code": "BAD_CURSOR"}

DETAIL 200 {"ok": true, "job": {
  "title": "Python Backend Engineer", "company": "Qingyu Tech",
  "salary": "20-30K", "collected_at": "2026-12-14 10:00",
  "job_id": "job-ev-1", "platform": "boss", "source_id": "job-ev-1",
  "updated_at": 1800000300, "snapshot_at": "2026-12-14 10:00",
  "source": {"file": "output/boss/jobs_2026-12-14.json", "row_no": 0},
  "submitted": true, "drafted": false, "claim_state": null, "status": "submitted"
}}

MISSING 404 {"ok": false, "error": "岗位不存在", "code": "NOT_FOUND"}
```

对应测试：`tests/test_ys24_library_api.py`（8 条）与
`tests/test_ys24_migrations.py`（旧库追加 0011 / 0012）。全量回归
`python scripts/run_tests.py`：1082 passed，15 skipped。
