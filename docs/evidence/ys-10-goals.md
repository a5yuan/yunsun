# YS-10 目标增改暂停与版本化：证据

日期：2026-12-14
分支：`legion/charlie-r3`
隔离目录：`D:/tmp/bh-charlie-r3-evidence/data`、`D:/tmp/bh-charlie-r3-evidence/appdata`
说明：所有请求都是假数据（`C:/Users/demo/...`），未启动采集、未发送任何消息。

## 1. 启动隔离服务

```bash
BOSS_DATA_DIR=D:/tmp/bh-charlie-r3-evidence/data \
BOSS_APPDATA_DIR=D:/tmp/bh-charlie-r3-evidence/appdata \
.venv/Scripts/python.exe -m uvicorn server.app:app --host 127.0.0.1 --port 8761
```

Windows 下含中文的 JSON 用文件传入（`--data-binary @file`），避免 curl
命令行参数被系统代码页转码。空库启动后第一次 `GET` 会经
`WorkspaceStore.prepare()` 建库并应用 `0001`、`0002` 两个迁移。

## 2. 创建两个同平台、不同简历的目标

```bash
curl -s http://127.0.0.1:8761/api/goals
# {"ok":true,"goals":[]}

curl -s -X POST http://127.0.0.1:8761/api/goals \
  -H "Content-Type: application/json" --data-binary @goal1.json
# {"ok":true,"goal":{"id":"goal-6f12777ceef54ab7","title":"前端开发","platform":"boss",
#   "city":"杭州","query":"前端开发","work_mode":"keyword_search",
#   "resume_path":"C:/Users/demo/resume-frontend.pdf",
#   "hard_conditions":{"city":"杭州"},"status":"active","version":1,
#   "created_at":1797234137,"updated_at":1797234137}}

curl -s -X POST http://127.0.0.1:8761/api/goals \
  -H "Content-Type: application/json" --data-binary @goal2.json
# {"ok":true,"goal":{"id":"goal-a665549f78ad43a7","title":"后端开发","platform":"boss",
#   "city":"上海","query":"后端开发","work_mode":"keyword_search",
#   "resume_path":"C:/Users/demo/resume-backend.pdf",
#   "hard_conditions":{"city":"上海"},"status":"active","version":1,
#   "created_at":1797234146,"updated_at":1797234146}}

curl -s http://127.0.0.1:8761/api/goals
# {"ok":true,"goals":[ ...前端目标... , ...后端目标... ]}
```

两个目标同为 `platform=boss`，`resume_path` 各自独立，互不覆盖。

## 3. 改硬条件：先确认，后增版

```bash
curl -s -X PATCH http://127.0.0.1:8761/api/goals/goal-6f12777ceef54ab7 \
  -H "Content-Type: application/json" --data-binary '{"hard_conditions":{"city":"上海"}}'
# {"ok":false,"error":"修改硬条件需要确认","code":"NEED_CONFIRM",
#  "changed":["city"],"diff":[{"key":"city","from":"杭州","to":"上海"}],
#  "current_version":1,"next_version":2}

curl -s http://127.0.0.1:8761/api/goals/goal-6f12777ceef54ab7/versions
# {"ok":true,"versions":[{"version":1,"hard_conditions":{"city":"杭州"},
#   "created_at":1797234137}]}

curl -s -X PATCH http://127.0.0.1:8761/api/goals/goal-6f12777ceef54ab7 \
  -H "Content-Type: application/json" \
  --data-binary '{"hard_conditions":{"city":"上海"},"confirm":true}'
# {"ok":true,"goal":{... "hard_conditions":{"city":"上海"},"version":2, ...}}

curl -s http://127.0.0.1:8761/api/goals/goal-6f12777ceef54ab7/versions
# {"ok":true,"versions":[
#   {"version":2,"hard_conditions":{"city":"上海"},"created_at":1797234183},
#   {"version":1,"hard_conditions":{"city":"杭州"},"created_at":1797234137}]}
```

未带 `confirm:true` 时没有任何写入：版本仍为 1，`/versions` 只有一条。
确认后版本升到 2，旧值保留在 `goal_versions`。

## 4. 暂停 / 恢复不改版本

```bash
curl -s -X PATCH .../api/goals/goal-6f12777ceef54ab7 \
  -H "Content-Type: application/json" --data-binary '{"status":"paused"}'
# {"ok":true,"goal":{... "status":"paused","version":2, ...}}

curl -s -X PATCH .../api/goals/goal-6f12777ceef54ab7 \
  -H "Content-Type: application/json" --data-binary '{"status":"active"}'
# {"ok":true,"goal":{... "status":"active","version":2, ...}}
```

暂停与恢复前后 `version` 都是 2，`/versions` 仍是两条。

## 5. 重启后读回

杀掉 uvicorn 进程，用同一组 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 重新启动：

```bash
curl -s http://127.0.0.1:8761/api/goals
# {"ok":true,"goals":[
#   {"id":"goal-6f12777ceef54ab7", ... "hard_conditions":{"city":"上海"},
#    "status":"active","version":2, "created_at":1797234137, "updated_at":1797234196},
#   {"id":"goal-a665549f78ad43a7", ... "hard_conditions":{"city":"上海"},
#    "status":"active","version":1, "created_at":1797234146, "updated_at":1797234146}]}

curl -s http://127.0.0.1:8761/api/goals/goal-6f12777ceef54ab7/versions
# {"ok":true,"versions":[
#   {"version":2,"hard_conditions":{"city":"上海"},"created_at":1797234183},
#   {"version":1,"hard_conditions":{"city":"杭州"},"created_at":1797234137}]}
```

SQLite 核对（只读）：

```text
schema_migrations: [(1, '17f2a24d6ac1', 1797234128), (2, '35f1e8e19e03', 1797234128)]
goal_versions:
  ('goal-6f12777ceef54ab7', 1, '{"city":"杭州"}')
  ('goal-6f12777ceef54ab7', 2, '{"city":"上海"}')
  ('goal-a665549f78ad43a7', 1, '{"city":"上海"}')
```

`0002` 已登记，目标、平台、简历引用、暂停状态与两版硬条件在进程重启后完整保留。

## 6. 错误路径

```bash
curl -i -X PATCH http://127.0.0.1:8761/api/goals/goal-missing \
  -H "Content-Type: application/json" --data-binary '{"status":"paused"}'
# HTTP 404
# {"ok":false,"error":"目标不存在","code":"NOT_FOUND"}

curl -i -X POST http://127.0.0.1:8761/api/goals \
  -H "Content-Type: application/json" --data-binary '{"platform":"boss"}'
# HTTP 400
# {"ok":false,"error":"title 不能为空","code":"INVALID_FIELD"}
```

## 结论

- 契约中的 4 个路由全部可用，响应保持 `{ok, ...}`；
- 两个目标共享同一平台、各自简历互不覆盖；
- 硬条件未确认不写库，确认后 `version+1` 且旧值可查；
- 暂停/恢复不改版本；进程重启后目标与版本仍从 SQLite 读回；
- 未知 id 返回 404，缺字段返回 400，`/api/start-params` 行为未改动。

自动化回归：`scripts/run_tests.py tests.test_ys10_goals_api -v` → 11 条全绿。
