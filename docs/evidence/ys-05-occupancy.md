# YS-05 证据：平台占用登记与采集 / 独立填充互斥

日期：2026-12-14 · 分支 `legion/charlie-r1` · 环境：Windows 11 / Python 3.13.12

## 隔离与边界

```bash
export BOSS_DATA_DIR=D:/tmp/bh-charlie-data
export BOSS_APPDATA_DIR=D:/tmp/bh-charlie-appdata
export TRACELINK_ENABLED=0
```

- 全部读写落在上面两个临时目录，不碰真实 `%APPDATA%` / `config.yaml` / 登录态。
- **接口证据使用服务层桩**：`scripts/check_ys05.py --serve` 只替换
  `run_collection`（按 stop 等待，zhaopin 立即抛异常）与 `dispatch`
  （保持运行态），HTTP 路由、`Session`、占用登记表都走真实代码。
  不启动浏览器、不向目标站点发请求。真实浏览器 / 采集行为不在本证据范围。
- 端口 8765，取完证据后进程已停止。

## 1. 行为测试（真实输出）

```bash
.venv/Scripts/python.exe -m unittest tests.test_ys05_occupancy -v
```

```text
test_collector_reads_its_own_params_snapshot ... ok
test_runtime_exception_releases_after_cleanup ... ok
test_same_platform_second_start_rejected_but_other_platform_accepted ... ok
test_start_failure_releases_immediately ... ok
test_collect_and_fill_block_each_other_on_same_platform ... ok
test_fill_snapshots_browser_type_at_request_time ... ok
test_running_fill_blocks_same_platform_collect_but_not_other_platform ... ok
test_cross_platform_holders_are_independent ... ok
test_double_click_only_one_owner_wins ... ok
test_rebind_keeps_holder_until_final_release ... ok
test_release_by_owner_id_never_removes_new_holder ... ok

Ran 11 tests in 0.494s

OK
```

回归（相关既有套件）：

```text
Ran 61 tests in 0.648s
OK
```

覆盖 `tests.test_session`、`tests.test_app_platforms`、`tests.test_ai_platform`、
`tests.test_email_send_api`、`tests.test_focus_greet_platform`。
`tests.test_manual_baseline`（YS-02 离线基线）：`Ran 5 tests ... OK`。

## 2. 自检脚本

```bash
.venv/Scripts/python.exe scripts/check_ys05.py
```

```text
PASS registry: 双击唯一赢家 / 跨平台并行 / 按持有者释放
PASS collect: 同平台第二次拒绝 / 跨平台两路受理
PASS fill: 同平台被采集拦住 / 跨平台受理
PASS release: 用户停止 / 运行异常后都能重新启动
ALL PASS (in-process)
```

## 3. 接口证据（curl，服务层桩）

启动：

```bash
BOSS_DATA_DIR=... BOSS_APPDATA_DIR=... TRACELINK_ENABLED=0 \
  .venv/Scripts/python.exe scripts/check_ys05.py --serve --seconds 90
# READY http://127.0.0.1:8765 (stub run_collection/dispatch, 90s)
```

### 3.1 同平台第二次启动被拒、跨平台两路都受理

```bash
curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"boss","count":2}'
# {"ok":true,"task_id":"c43734299317"}

curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"boss","count":2}'
# {"ok":false,"error":"BOSS 直聘正在采集，结束后再试"}

curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"xhs","count":2}'
# {"ok":true,"task_id":"c80d7e96c6af"}
```

### 3.2 采集与独立填充双向互斥、跨平台不受影响

```bash
# BOSS 采集中 -> 同平台填充被拒
curl -s -X POST http://127.0.0.1:8765/api/ai/fill \
  -H 'Content-Type: application/json' -d '{"platform":"boss","file":"demo.json"}'
# {"ok":false,"error":"BOSS 直聘正在采集，结束后再试"}

# 停掉小红书采集，等线程退出释放
curl -s -X POST "http://127.0.0.1:8765/api/stop?task_id=c80d7e96c6af"
# {"ok":true}

# BOSS 仍在采，小红书填充受理（跨平台）
curl -s -X POST http://127.0.0.1:8765/api/ai/fill \
  -H 'Content-Type: application/json' -d '{"platform":"xhs","file":"demo.json"}'
# {"ok":true,"total":1,"task_id":"fill-2fc6dbc12a"}

# 小红书填集中 -> 同平台启动被拒（反向抢占）
curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"xhs","count":2}'
# {"ok":false,"error":"小红书正在填充，结束后再试"}
```

### 3.3 运行异常后释放

```bash
curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"zhaopin","count":1}'
# {"ok":true,"task_id":"0ca76ce90843"}

sleep 1
curl -s "http://127.0.0.1:8765/api/status?task_id=0ca76ce90843"
# {"task_id":"0ca76ce90843","running":true,"state":"error",
#  "progress":{"done":0,"total":0,"stats":{}},"pending_action":null,
#  "failed_stage":"collect"}
# 注：running 是会话级值（此时 BOSS 仍在跑），该任务 state 已是 error。

curl -s -X POST http://127.0.0.1:8765/api/start \
  -H 'Content-Type: application/json' -d '{"site":"zhaopin","count":1}'
# {"ok":true,"task_id":"30666e277506"}   <- 异常退出后占用已释放，可重新启动
```

### 3.4 活跃任务未受影响

```bash
curl -s "http://127.0.0.1:8765/api/status?task_id=c43734299317"
# {"task_id":"c43734299317","running":true,"state":"running", ...}
```

## 未覆盖 / 风险

- 桩不覆盖真实浏览器：`/api/focus`、`/api/greet` 的短期占用只验证了登记表
  语义，真实 CDP 前台操作未在本次证据中重复跑。
- 采集线程退出用 `Session.running_for` 轮询（200ms）检测，最坏晚 200ms 放行；
  这是 `server/session.py` 不暴露线程句柄下的折中，未修改该文件。
- 邮件批量发送也占平台（`kind=email`），但本次只跑 `tests.test_email_send_api`，
  未单独做 curl 证据。
