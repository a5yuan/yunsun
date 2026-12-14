# YS-14 A 切片证据：运行生命周期与托盘

日期：2026-12-14 · 分支 `legion/charlie-r7`（基于 `feat/yunsun-workspace`，主仓只读）。

本切片交付迁移 `0011_runtime.sql`、`DesktopRuntime` 状态机、运行时命令路由、
关窗偏好与托盘菜单接线，以及 16 条离线测试。十秒强制终止、强关机矩阵、
真实托盘自动点击与 YS-14-B 恢复矩阵不在范围内。

## 1. 隔离环境

```bash
mkdir -p D:/tmp/bh-ys14-evidence/{data,appdata,scripts}
BOSS_DATA_DIR=D:/tmp/bh-ys14-evidence/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys14-evidence/appdata \
python D:/tmp/bh-ys14-evidence/scripts/runtime_evidence.py D:/tmp/bh-ys14-evidence
```

全部为假数据：无联系人、简历或邮件内容；未读写真实 `%APPDATA%`，未启动
浏览器，未真实发送，也未杀任何进程（`stop_callback` 只记录调用）。

## 2. 状态机 + FakeTray 日志（真实输出）

```text
prepared: ready
start: {"event_seq": 1, "paused": false, "pending": 2, "phase": "starting", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
activate: {"event_seq": 2, "paused": false, "pending": 2, "phase": "active", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
FakeTray menu: ["打开工作台", "全部暂停", "彻底退出"]
FakeTray tooltip: 云隼 · 运行 1 · 待确认 2
hide: {"event_seq": 3, "paused": false, "pending": 2, "phase": "active", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "hidden"}
show: {"event_seq": 4, "paused": false, "pending": 2, "phase": "active", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
window_events after hide/show: ["hide", "show"]
quit#1: {"event_seq": 5, "inflight": 1, "paused": false, "pending": 2, "phase": "stopping", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
quit#1 replay: {"event_seq": 5, "inflight": 1, "paused": false, "pending": 2, "phase": "stopping", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
quit#2 new request: {"event_seq": 5, "inflight": 1, "paused": false, "pending": 2, "phase": "stopping", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
stop_callback calls: 1
FakeTray log: ["stop_callback -> inflight=1 (协作停止，不杀进程)"]
stale: {"code": "STALE_RUN", "message": "运行编号已过期，请刷新状态", "status": 409}
finish_stop: {"event_seq": 6, "paused": false, "pending": 2, "phase": "stopped", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
quit replay after stopped: {"event_seq": 6, "inflight": 0, "paused": false, "pending": 2, "phase": "stopped", "run_id": "79aa0d2519df4dd898d7fd9a4b05778c", "tray_available": true, "window": "visible"}
runtime_runs: [{"id": "79aa0d2519df4dd898d7fd9a4b05778c", "phase": "stopped", "started_at": 1800000001, "stop_requested_at": 1800000002, "ended_at": 1800000003, "exit_reason": "quit"}]
close_behavior default: ask
save_close_behavior('tray'): True
close_behavior after explicit remember: tray
```

要点：

- hide/show 前后 `run_id` 与调度器计数不变（测试用 `scheduler_starts=1` 锁定）。
- quit 首次返回 `stopping/inflight=1`；重放和新的 `request_id` 都只读进度，
  `stop_callback calls` 保持 1。
- 旧 run_id 在状态机层抛 `STALE_RUN`（409）。
- 运行事实落库：`stop_requested_at` 与 `ended_at` 按 UTC 整数秒写入。

## 3. 真实 HTTP 接口（uvicorn + curl）

```bash
BOSS_DATA_DIR=D:/tmp/bh-ys14-evidence/data \
BOSS_APPDATA_DIR=D:/tmp/bh-ys14-evidence/appdata \
python D:/tmp/bh-ys14-evidence/scripts/serve_evidence.py   # 127.0.0.1:8794
```

`serve_evidence.py` 先注入一个已 `start()+activate()` 的 `DesktopRuntime`
（`stop_callback` 返回 `inflight=1`，pending=2），再启动真实 uvicorn。

```text
$ curl http://127.0.0.1:8794/api/runtime/state
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"active","window":"visible","paused":false,"pending":2,"event_seq":2,"tray_available":true}
HTTP 200

$ curl -X POST .../api/runtime/command --data-binary @hide.json
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"active","window":"hidden","paused":false,"pending":2,"event_seq":3,"tray_available":true}
HTTP 200

$ curl -X POST .../api/runtime/command --data-binary @show.json
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"active","window":"visible","paused":false,"pending":2,"event_seq":4,"tray_available":true}
HTTP 200

$ curl -X POST .../api/runtime/command --data-binary @quit.json
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"stopping","window":"visible","paused":false,"pending":2,"event_seq":5,"tray_available":true,"inflight":1}
HTTP 200

# 同一 request_id 重放：不重复触发停止流程
$ curl -X POST .../api/runtime/command --data-binary @quit.json
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"stopping","window":"visible","paused":false,"pending":2,"event_seq":5,"tray_available":true,"inflight":1}
HTTP 200

$ curl -X POST .../api/runtime/command --data-binary @stale.json
{"detail":{"code":"STALE_RUN","message":"运行编号已过期，请刷新状态"}}
HTTP 409

$ curl http://127.0.0.1:8794/api/runtime/state
{"run_id":"98c49197455a4e889beae565deaeb792","phase":"stopping","window":"visible","paused":false,"pending":2,"event_seq":5,"tray_available":true}
HTTP 200
```

## 4. 测试与静态检查

```text
$ python -m pytest tests/test_ys14_runtime.py -q
16 passed in 3.81s

$ python -m pytest tests/test_config_no_partial_overwrite.py \
    tests/test_start_params_platform.py tests/test_ys12_approvals.py \
    tests/test_ys13_scheduler.py tests/test_ys10_goals_api.py -q
63 passed in 11.43s

$ python -m ruff check run_gui.py src/desktop_runtime.py src/tray.py \
    src/config.py server/routes_runtime.py server/app.py tests/test_ys14_runtime.py
All checks passed!
```

## 5. 未做（按切片边界）

- 十秒强制终止 / 杀进程核对、强关机矩阵、真实托盘自动点击。
- YS-14-B 的完整恢复矩阵（手动暂停、已接管、过期审批、未知外部结果重启复核）。
- 真实托盘截图由 Echo / 人工补，不作为本切片门槛。
- 设置页把关窗偏好改回 `ask` 的 UI（`save_close_behavior("ask")` 已可用）。

## R2 关窗桥证据（2026-12-14，`legion/delta-r8`）

隔离目录：`tempfile.mkdtemp(dir="D:/tmp", prefix="bh-delta-r8-evidence-")`；
`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向该目录，`src.config.CONFIG_PATH`
在测试内临时改写。没有启动 pywebview、没有真实关窗或杀进程。

### 偏好端点（真实 TestClient HTTP）

```text
CLOSE_BEHAVIOR 200 {"ok": true, "behavior": "tray"}
CONFIG_AFTER ai: |   resume: C:/fake/resume.pdf | desktop: |   close_behavior: tray |
CLOSE_BEHAVIOR_BAD 400 {"ok": false, "code": "INVALID_BEHAVIOR",
                        "error": "behavior 只允许 ask / tray / quit"}
```

`desktop.close_behavior` 单独写回，原有 `ai.resume` 段保留；非法值不改文件。

### FakeWindow 关窗桥

`tests/test_ys14_runtime.py` 的 `CloseBridgeTest` 用记录型 FakeWindow：

```text
page bridge available  -> _request_page_close() = True
                          evaluate_js 调用了 window.__bossRequestClose()
                          window.hide() 次数 = 0（交给网页三选）

page bridge missing    -> _request_page_close() = False（只做一次 typeof 检测）
page bridge raises     -> _request_page_close() = False（回退原生三选）

window_action("hide")  -> {"ok": true, "action": "hide"}，window.hide() 1 次
window_action("quit")  -> {"ok": true, "action": "quit"}，退出回调 1 次
window_action("show")  -> {"ok": false, "error": "INVALID_ACTION"}，无副作用
window.expose          -> 暴露 1 个 window_action，可直接调用
_PickApi.quit_app()    -> 触发退出回调 1 次
```

真实 `_on_closing` 的顺序是：`tray` / `quit` 偏好直接生效；`ask` 先试网页桥，
成功即返回 `False`，失败才弹原生 MessageBox。因此不会出现两套三选同时弹。

### 回归

```bash
python scripts/run_tests.py tests.test_ys14_runtime -v
# Ran 22 tests ... OK

python scripts/run_tests.py
# Ran 1082 tests ... OK (skipped=15)

python -m ruff check run_gui.py server/routes_runtime.py \
  tests/test_ys14_runtime.py
# All checks passed!
```

未做：真实 pywebview 窗口自动点击、托盘菜单截图；仍需
`scripts/desktop_shot.py` 在独立数据目录下人工复拍。
