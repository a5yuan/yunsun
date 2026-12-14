# YS-11 A 切片证据：任务底座与检查点

日期：2026-12-14 · 分支 `legion/charlie-r4` · 提交见工单执行记录。

本切片只做任务底座：迁移 `0004_tasks.sql`、`TaskService` 的
`start / pause / resume / snapshot / scan`、五个最小路由与离线测试。
外部动作审批（YS-12）、调度（YS-13）、真实执行器与 GUI 进度页不在范围内。

## 1. 隔离环境

所有验证都指向临时目录，未读写真实 `%APPDATA%` 或项目 `output/`：

```bash
mkdir -p D:/tmp/bh-ys11-evidence/data D:/tmp/bh-ys11-evidence/appdata
cd D:/桌面/AI项目/boss-helper-charlie
BOSS_DATA_DIR=D:/tmp/bh-ys11-evidence/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys11-evidence/appdata \
python -m uvicorn server.app:app --host 127.0.0.1 --port 8791 --log-level warning
```

## 2. 创建 / 幂等 / 409（真实 curl）

```text
$ curl -X POST http://127.0.0.1:8791/api/tasks -H 'Content-Type: application/json' \
  -d '{"id":"t1","goal_id":"g-demo","goal_version":1,"platform":"boss","owner":"assistant","steps":[{"action":"collect"},{"action":"screen"}]}'
{"ok":true,"task":{"id":"t1","rev":0,"state":"running","completed":[],"next":1,"updated_at":1797242881}}
HTTP 200

# 同 id 同输入：原样返回，rev 不变
$ curl ... 同一请求体
{"ok":true,"task":{"id":"t1","rev":0,"state":"running","completed":[],"next":1,"updated_at":1797242881}}
HTTP 200

# 同 id 异输入
$ curl ... -d '{"id":"t1","goal_id":"g-demo","goal_version":1,"platform":"boss","owner":"assistant","steps":[{"action":"collect"}]}'
{"ok":false,"error":"任务编号已存在且输入不同","code":"INPUT_CHANGED","current_rev":0,"state":"running"}
HTTP 409

# 同平台第二个任务
$ curl ... -d '{"id":"t2","platform":"boss","owner":"manual","steps":[{"action":"collect"}]}'
{"ok":false,"error":"平台 boss 正被任务 t1 占用","code":"PLATFORM_BUSY","holder":{"platform":"boss","task_id":"t1","kind":"task"}}
HTTP 409

$ curl http://127.0.0.1:8791/api/tasks
{"ok":true,"tasks":[{"id":"t1","rev":0,"state":"running","completed":[],"next":1,"updated_at":1797242881}]}
HTTP 200
```

## 3. 暂停先落盘

```text
$ curl -X POST http://127.0.0.1:8791/api/tasks/t1/pause \
  -H 'Content-Type: application/json' -d '{"rev":0}'
{"ok":true,"task":{"id":"t1","rev":1,"state":"paused","completed":[],"next":1,"updated_at":1797242891}}
HTTP 200

# 返回之后直接读库（不经服务内存）
$ python -c "...select id,state,rev from tasks..."
tasks [('t1', 'paused', 1)]
steps [(1, 'collect', 'running', 1), (2, 'screen', 'pending', 0)]
versions [(1,), (2,), (4,)]
```

第 1 步仍是 `running`，表示「本步正在收尾」，没有谎称已撤销；
任务状态与 rev 已先落盘，此时推进下一步会被 `TASK_NOT_RUNNING` 拒绝
（见 `tests/test_ys11_tasks.py::test_pause_persists_before_return_and_blocks_next_step`）。

## 4. 重启扫描不自动继续

停掉 uvicorn（同一数据目录）后重新启动，再查：

```text
$ curl http://127.0.0.1:8791/api/tasks
{"ok":true,"tasks":[{"id":"t1","rev":1,"state":"paused","completed":[],"next":1,"updated_at":1797242891}]}
HTTP 200

$ curl -X POST http://127.0.0.1:8791/api/tasks/t1/resume \
  -H 'Content-Type: application/json' -d '{"rev":0}'
{"ok":false,"error":"任务已被其他操作修改，请刷新后重试","code":"REV_CONFLICT","current_rev":1}
HTTP 409

$ curl -X POST http://127.0.0.1:8791/api/tasks/t1/resume \
  -H 'Content-Type: application/json' -d '{"rev":1}'
{"ok":true,"task":{"id":"t1","rev":2,"state":"running","completed":[],"next":1,"updated_at":1797242921}}
HTTP 200

$ curl http://127.0.0.1:8791/api/tasks/t1
{"ok":true,"task":{"id":"t1","rev":2,"state":"running","completed":[],"next":1,"updated_at":1797242921}}
HTTP 200
```

重启后的 `scan` 只读回快照：任务仍是 `paused`、rev 未变、没有后台线程
继续执行；恢复必须显式带当前 rev 调用 `resume`。

## 5. 离线测试

```text
$ python -m pytest tests/test_ys11_tasks.py -q
................                                                         [100%]
16 passed in 2.70s

$ python -m pytest tests/test_ys11_tasks.py tests/test_ys10_goals_api.py \
    tests/test_ys08_workspace_store.py tests/test_ys05_occupancy.py tests/test_ys01_baseline.py -q
.........................................................                [100%]
57 passed in 8.44s

$ python -m ruff check src/task_service.py server/app.py tests/test_ys11_tasks.py tests/test_ys10_goals_api.py
All checks passed!
```

覆盖：同 id 同输入幂等、同 id 异输入 409、rev 冲突、暂停落盘后拒绝推进、
唯一索引拒绝第二个 running 步骤、重启 scan 不自动跑、完成/失败释放占用、
同平台互斥/异平台并行、旧库（0001/0002）升级到 0004。

## 6. 已知边界

- `task_steps` 的 `attempts` 在本切片只记录「步骤启动次数」；重试退避、
  外部结果核实、目标版本/权限复核留给 YS-11 B 与 YS-12/13。
- `TaskService.advance()` / `finish()` 是内部检查点接口，尚无 HTTP 路由；
  本切片不调用任何适配器，不产生对外动作。
- 任务输入指纹目前是「任务头 + 动作顺序」；步骤级参数引用（`input_json`）
  与操作注册表风险判定在 B 切片补齐。
