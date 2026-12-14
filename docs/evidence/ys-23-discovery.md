# YS-23-A 证据：多平台检索后端（BOSS 关键词 + 失败隔离）

- 日期：2026-12-14
- 分支：`legion/charlie-r8`（worktree `../boss-helper-charlie`，主仓只读）
- 范围：服务层 + 四个路由 + 离线测试。不启动浏览器、不接第二个真实来源、
  不改前端、不做模型筛选。
- 测试数据隔离：所有命令都先把 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向
  `D:/tmp/bh-charlie-r8-evidence/` 下的临时目录，未读取真实 `%APPDATA%`。

## 1. 自动化测试

命令：

```bash
cd ../boss-helper-charlie
.venv/Scripts/python.exe scripts/run_tests.py -v tests.test_ys23_discovery
```

真实输出（末尾）：

```text
test_route_errors ... ok
test_route_start_get_retry_cancel ... ok
test_cancel_only_stops_one_source ... ok
test_invalid_conditions_and_unknown_search ... ok
test_manual_route_without_query_does_not_call_runner ... ok
test_new_keyword_search_does_not_mix_old_results ... ok
test_one_source_ok_one_login_required_keeps_results ... ok
test_platform_occupancy_only_fails_that_source ... ok
test_retry_only_failed_or_login_required_sources ... ok
test_runner_exception_only_fails_that_source ... ok
test_unsupported_conditions_are_listed_one_by_one ... ok

Ran 11 tests in 0.144s

OK
合计 11 个用例（不含子进程模块），全绿
```

回归（`app.py` 增加了 include，跑相邻路由与平台目录用例）：

```text
tests.test_ys23_discovery tests.test_app_platforms
tests.test_ys06_review_service tests.test_ys14_runtime
Ran 57 tests in 1.614s
OK
```

## 2. 桩 runner 直接调用服务层

脚本：`D:/tmp/bh-charlie-r8-evidence/stub_direct.py`（隔离目录内，不在仓库）。
boss 返回成功 2 条岗位，xhs 返回未登录。

`start` 真实输出：

```json
{
  "search_id": "search-000001",
  "query": "Python",
  "sources": [
    {
      "platform": "boss",
      "task_id": "disc-c0f150bcc3df",
      "status": "ok",
      "route": "keyword",
      "unsupported": [],
      "message": "",
      "error": "",
      "code": "",
      "file": "jobs_evidence_demo.json",
      "result_count": 2
    },
    {
      "platform": "xhs",
      "task_id": "disc-1e1fc3936b55",
      "status": "login_required",
      "route": "keyword",
      "unsupported": ["city"],
      "message": "小红书登录态失效，请先登录",
      "error": "LOGIN_REQUIRED",
      "code": "",
      "file": null,
      "result_count": 0
    }
  ]
}
```

`wait` 取回的结果（节选）：boss 的 2 条保留并带 `platform` 归属；xhs
未登录不贡献结果：

```json
{
  "search_id": "search-000001",
  "results": [
    {"security_id": "demo-boss-1", "title": "Python 后端", "salary": "20-30K", "platform": "boss"},
    {"security_id": "demo-boss-2", "title": "Python 数据", "salary": "25-35K", "platform": "boss"}
  ]
}
```

生产默认 runner（不启动浏览器）真实输出：

```json
{
  "search_id": "search-000001",
  "query": "Python",
  "sources": [
    {
      "platform": "boss",
      "task_id": "disc-c08599389bfb",
      "status": "manual_required",
      "route": "keyword",
      "unsupported": [],
      "message": "BOSS 直聘：自动检索尚未接通：请在平台页面手动搜索并选好结果，再到原有采集入口采集；本接口不会自动打开浏览器",
      "error": "",
      "code": "",
      "file": null,
      "result_count": 0
    }
  ]
}
```

## 3. 路由 curl

服务用 `D:/tmp/bh-charlie-r8-evidence/serve_stub.py` 启动，注入桩 runner；
命令见同目录 `run_curls.sh`。隔离环境变量与上面相同。

### 3.1 逐来源返回，一成功一未登录

```bash
curl -sS -X POST http://127.0.0.1:8123/api/discovery/search \
  -H 'Content-Type: application/json' --data-binary @search1.json
# {"query":"Python","city":"深圳","platforms":["boss","xhs"]}
```

```json
{"ok":true,"search_id":"search-000001","query":"Python","sources":[
  {"platform":"boss","task_id":"disc-a4475f81e344","status":"ok","route":"keyword","unsupported":[],"file":"jobs_evidence_boss.json","result_count":1},
  {"platform":"xhs","task_id":"disc-603a5dd79d36","status":"login_required","route":"keyword","unsupported":["city"],"message":"小红书登录态失效，请先登录","error":"LOGIN_REQUIRED","result_count":0}
]}
HTTP 200
```

GET 同一 `search_id` 返回本次来源结果（boss 1 条，xhs 空）：

```json
{"ok":true,"search_id":"search-000001","sources":[
  {"platform":"boss","status":"ok","result_count":1,"results":[{"security_id":"demo-boss-1","title":"Python 后端"}]},
  {"platform":"xhs","status":"login_required","result_count":0,"results":[]}
],"results":[{"security_id":"demo-boss-1","title":"Python 后端","platform":"boss"}]}
```

### 3.2 只重试失败来源

```bash
curl -sS -X POST http://127.0.0.1:8123/api/discovery/search/search-000001/retry \
  -H 'Content-Type: application/json' --data-binary @retry1.json
# {"platforms":["xhs"]}
```

```json
{"ok":true,"search_id":"search-000001","retried":["xhs"],"sources":[
  {"platform":"boss","status":"ok","result_count":1},
  {"platform":"xhs","status":"ok","result_count":1}
]}
HTTP 200
```

boss 没有被重新调用（`retried` 只有 xhs），成功来源的 1 条结果保留。

### 3.3 取消只停一个来源

第二次检索 `{"query":"Go","platforms":["zhaopin","boss"]}`，zhaopin 的桩
runner 阻塞等待取消，boss 立即成功。GET 时 zhaopin 为 `running`：

```json
{"ok":true,"search_id":"search-000002","sources":[
  {"platform":"zhaopin","status":"running","result_count":0},
  {"platform":"boss","status":"ok","result_count":1}
]}
HTTP 200
```

```bash
curl -sS -X POST http://127.0.0.1:8123/api/discovery/search/search-000002/cancel \
  -H 'Content-Type: application/json' --data-binary @cancel2.json
# {"platform":"zhaopin"}
```

```json
{"ok":true,"search_id":"search-000002","cancelled":["zhaopin"],"sources":[
  {"platform":"zhaopin","status":"cancelled","message":"已取消本次来源检索"},
  {"platform":"boss","status":"ok","result_count":1}
]}
HTTP 200
```

### 3.4 切换关键词不混入旧结果

`search-000001`（Python）与 `search-000002`（Go）各自只返回自己的来源结果；
GET `search-000001` 时 `conditions.query` 仍是 `Python`，不含 Go 来源。

### 3.5 unsupported 逐项返回

```bash
curl -sS -X POST http://127.0.0.1:8123/api/discovery/search \
  -H 'Content-Type: application/json' --data-binary @search3.json
# {"query":"AI 招聘","city":"深圳","platforms":["xhs"],
#  "min_monthly_cny":20000,"max_monthly_cny":40000,
#  "job_type":"全职","degrees":["本科"],"experience":["3-5年"]}
```

```json
{"ok":true,"search_id":"search-000003","sources":[
  {"platform":"xhs","status":"ok","unsupported":["city","min_monthly_cny","max_monthly_cny","job_type","degrees","experience"],"result_count":1}
]}
HTTP 200
```

### 3.6 未知 search_id

```text
GET /api/discovery/search/search-999999
{"ok":false,"error":"没有检索 search-999999","code":"SEARCH_NOT_FOUND"}
HTTP 404
```

## 4. 工单验收映射

| 工单要求 | 测试 |
|---|---|
| 一来源成功一来源未登录，其余结果保留 | `test_one_source_ok_one_login_required_keeps_results` |
| 一来源异常不影响其他来源 | `test_runner_exception_only_fails_that_source` |
| 只重试失败来源 | `test_retry_only_failed_or_login_required_sources` |
| 切换关键词旧 search_id 结果不混入 | `test_new_keyword_search_does_not_mix_old_results` |
| 取消只停一个来源 | `test_cancel_only_stops_one_source` + curl 3.3 |
| 同一平台占用只影响该来源 | `test_platform_occupancy_only_fails_that_source` |
| unsupported 逐项返回 | `test_unsupported_conditions_are_listed_one_by_one` + curl 3.5 |
| 无 query 走手动路线、不自动搜索 | `test_manual_route_without_query_does_not_call_runner` |
| 路由 start/get/retry/cancel + 404 | `test_route_start_get_retry_cancel`、`test_route_errors` |

## 5. 工单执行记录

- 新增 `src/discovery_service.py`：`start / retry / cancel / results / status /
  wait`；进程内单调 `search_id`；来源状态机；runner 注入；平台能力与
  `unsupported`；`Occupancy` 接入。
- 新增 `server/routes_discovery.py`：`POST /api/discovery/search`、
  `GET /api/discovery/search/{id}`、`POST .../retry`、`POST .../cancel`。
- `server/app.py`：只增加 import 与 `include_router`。
- 新增 `tests/test_ys23_discovery.py`：10 个离线用例。
- 新增 `docs/subsystems/discovery.md`。
- 未做（按工单边界）：第二个真实来源适配、真实浏览器采集、前端 UI（Echo
  R2）、模型筛选。生产 runner 仍返回 `manual_required`，等后续切片接通。
- 遗留风险：检索会话只在进程内，重启即丢；真实采集接入前，路由对关键词
  来源只会给出手动路线提示。
