# 子系统：桌面运行生命周期（desktop-runtime）

## 职责

- `src/desktop_runtime.py`：单实例桌面状态机。窗口显隐、显式退出、运行事实
  记录都在这里；**不 import pywebview / tk**，窗口动作、协作停止和待确认数量
  全部由桌面外壳注入回调。
- `src/storage/migrations/0011_runtime.sql`：`runtime_runs` 表与
  `runtime_single_live` 部分唯一索引（编号锁定 0011）。
- `server/routes_runtime.py`：`POST /api/runtime/command`、
  `GET /api/runtime/state`、`POST /api/runtime/close-behavior`。
  `server/app.py` 只做 `include_router`，运行实例由 `run_gui.py` 通过
  `set_desktop_runtime` 注入。
- `run_gui.py`：启动时 `start()` → `activate()`；关窗按 `close_behavior`
  （`ask` / `tray` / `quit`）走；网页桥可用时把三选交给
  `window.__bossRequestClose()`，原生三选只做 JS 不可用时的兜底；
  同时暴露 `window_action(action)` 与 `quit_app()`；托盘菜单与 tooltip 的接线。
- `src/tray.py`：菜单「打开工作台 / 全部暂停（已暂停时→查看并恢复）/
  重启 / 彻底退出」，tooltip 只放运行数与待确认数。
- 托盘「重启」：`run_gui._restart_app` 先以 `--relaunch-after <旧PID>` 拉起
  新实例（`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`，继承原启动参数），
  再走正常退出释放单实例锁；新实例在 `_main_impl` 里先 `_wait_pid_exit`
  等旧进程退出再 `SingleInstance().acquire()`。拉新实例失败只通知不退出。
- `src/config.py`：`load_close_behavior` / `save_close_behavior`，写
  `config.yaml` 的 `desktop.close_behavior`。

不负责：十秒强制终止与杀进程核对、强关机恢复矩阵、真实托盘自动点击、
YS-14-B 的完整恢复矩阵。这些按工单边界留给后续切片。

## 状态机

```text
start()                activate()              quit / stop_callback 完成
stopped ──► starting ──────────► active ──────────────► stopping ──► stopped
                                   ▲                        │
                                   │                        └──► interrupted（遗留记录）
                                   └── hide / show 只改 window，不改 phase
```

- `start()` 在**同一事务**里把所有未结束的 `runtime_runs` 标为 `interrupted`
  （`ended_at` 写入当前 UTC 整数秒），再登记新运行。查询不按
  `started_at <= now` 过滤：时钟回拨时未来时间的记录也必须被收口。
- `runtime_single_live` 用常量表达式唯一索引保证同一时刻最多一条未结束运行；
  进程锁之外再加一道数据库闸门。
- `quit` 首次进入 `stopping` 并写 `stop_requested_at`，调用注入的
  `stop_callback`；回调返回在途数，为 0 才落 `stopped`（写 `ended_at` 与
  `exit_reason=quit`）。结果不明（回调抛异常 / 返回非法值）按仍有在途处理，
  不谎报成功。

## 命令契约

```json
{"request_id": "r8", "action": "hide", "run_id": "run7"}
```

| 动作 | 行为 | 重复 / 重放 |
|---|---|---|
| `hide` | 只把 `window` 置 `hidden` 并应用回调；不重建队列或调度器 | 幂等 |
| `show` | 把 `window` 置 `visible`；第二实例只走这条 | 幂等 |
| `quit` | 首次进入 `stopping`，返回 `inflight`；在途由 `stop_callback` 协作停止 | 同一 `request_id` 只读当前进度，不再触发；`stopping` 期间新的 `request_id` 也不重复触发 |

返回字段：`{run_id, phase, window, paused, pending, event_seq, tray_available}`；
`quit` 额外带 `inflight`。

- `run_id` 与当前运行不一致（含尚未登记运行时的任意旧编号）→
  `RuntimeCommandError("STALE_RUN", status_code=409)`，路由返回 409。
- `paused` 每次都读 `dispatch_control.scope='global'`，缺行或读失败按已暂停
  处理（失败关闭）。它与退出停止是两件事：退出不会修改暂停标记。
- `tray_available=false` 时 `hide` 保持窗口可见并返回该标记——不允许无入口
  常驻。托盘在窗口隐藏期间丢失，`set_tray_available(False)` 会立刻恢复窗口。

## 关窗偏好

| 值 | 行为 |
|---|---|
| `ask`（默认） | 首次关窗弹三选一：留在托盘 / 彻底退出 / 取消，并单独询问是否记住 |
| `tray` | 有托盘就隐藏窗口；托盘不可用退化为彻底退出 |
| `quit` | 走显式退出流程 |

只有用户在「记住这次选择吗？」里点「是」才写 `config.yaml`；读配置失败时
拒绝写入，避免冲掉其他段。托盘菜单的暂停项在已暂停时显示「查看并恢复」；
tooltip 形如 `云隼 · 运行 1 · 待确认 2`，不含联系人、简历或邮件内容。

### 关窗偏好接口与网页桥（YS-14 R2）

```http
POST /api/runtime/close-behavior
Content-Type: application/json

{"behavior": "tray"}
```

成功返回 `{ok: true, behavior: "tray"}`；非法值返回 400
`{ok:false, code:"INVALID_BEHAVIOR"}`，写盘失败返回 500 `SAVE_FAILED`。
端点只调 `src.config.save_close_behavior`，不依赖桌面运行实例是否已注入。

关窗优先级：

1. `close_behavior=tray/quit`：按偏好直接隐藏或退出，不再弹三选。
2. `close_behavior=ask` 且网页桥可用：调用
   `window.__bossRequestClose()` 并取消本次原生关闭，由 `CloseDialog.vue`
   调 `POST /api/runtime/command` 完成 hide / quit。
3. 网页桥不存在或调用抛错：回退 Windows 原生三选。

网页侧可选调 `window.window_action("hide" | "quit")`：
`hide` 只隐藏窗口，`quit` 走既定的 `_quit_app` 收尾流程。
退出进度走完后，`App.vue` 调 `window.pywebview.api.quit_app()`，
由 `_PickApi.quit_app` 触发同一条退出流程，避免「后端已停但窗口不关」。

### 关窗回调不能在 UI 线程调 `evaluate_js`

pywebview 的 `window.events.closing` 是 `Event(should_lock=True)`：回调在
**UI 线程同步**执行。`window.evaluate_js` 内部 `semaphore.acquire()` 等的是
「被 `syncContextTaskScheduler` 调度回 UI 线程的 `ContinueWith` 回调」——
在 UI 线程上等它 = 自己等自己，**死锁 → 窗口「未响应」**（2026-12-18 实测：
点 X 必卡死，`Responding=False`）。

所以 `run_gui._on_closing` 在 `ask` 偏好下**不直接调 `_request_page_close`**：
先 `return False` 取消这次原生关闭，把「问网页三选」丢给后台线程
`_ask_close_in_background`（在后台线程里 `evaluate_js` 是正常路径）。
网页桥不可用时原生 MessageBox 回退也在该线程里弹。`tests/test_ys14_runtime.py`
的 `test_closing_callback_never_calls_evaluate_js_on_ui_thread` 是源码级守卫。

### 接口响应形状要跟 `approvalFetch` 对齐

`GET /api/runtime/state`、`POST /api/runtime/command` 的成功响应必须带
`ok: true`，失败响应是顶层 `{ok:false, code, error}`（不是 FastAPI 的
`{"detail": {...}}`）。前端 `approvalFetch` 只认 `data.ok === true`：少了
`ok` 就把「读到了状态」当失败（`runtimeState=null`，弹窗显示「数量未知」，
点任何按钮报 `NO_STATE`），错误码也只会显示 `HTTP_409` 而不是 `STALE_RUN`。
`state` 响应另带 `close_behavior`（配置值），给「设置 → 窗口」回显用。

## 验证

- `tests/test_ys14_runtime.py`：迁移与唯一索引、hide/show 不重建调度器、
  quit 重放、STALE_RUN、托盘不可用/丢失、暂停与退出独立、第二实例只 show、
  API 200/409/503、关窗偏好端点、FakeWindow 下的网页桥 / `window_action`
  分支、FakeTray 文案。
- 证据：`docs/evidence/ys-14-runtime.md`（状态机输出 + FakeTray 日志 +
  真实 uvicorn/curl）。
