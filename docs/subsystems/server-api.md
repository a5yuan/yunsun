# 子系统：服务、会话与桌面启动器

## 职责

- `server/app.py`：FastAPI REST + WebSocket + 静态前端托管 + `/review` 页面。
- `server/session.py`：任务注册表，每个 `task_id` 一个 daemon 线程跑 `run_collection`。
- `server/tracer.py`：TraceLink 单例与 Receiver 配置。
- `run_gui.py`：进程编排（uvicorn 子线程、Vite、pywebview 窗口、端口发现、启动日志）。
- `webui/`：Vue 3 + Vite + Pinia 前端。

不负责采集算法和 CDP 细节。

## 不变量

- **同一平台同一时刻只有一个采集任务**：`Session.running_for(platform)` 为真时 `start` 抛 `RuntimeError`；不同平台可以并存。
- **引擎与 UI 只通过 `GuiController.events` 队列通信**；WS 每 0.15s 把所有 controller 的队列 drain 一遍，每条事件追加 `task_id`。
- **任务结束后从 `tasks` 移除**，controller 留在 `_terminal` 里 300 秒（最多 8 条），供前端轮询收尾。
- **API 失败返回 `{ok: false, error}`**，不把 traceback 直接抛给前端。
- **dev 模式**：Vite 代理 `/api`、`/ws`、`/review`、`/__debug_log`、`/__debug_panel` 到后端；**prod 模式**：`server/static/` 挂在 `/`。
- **`/review` 不依赖 Vue 构建产物**，直接返回 `server/review.html`。
- **GUI 模式没有控制台**：stdout / stderr 必须重定向到 `startup.log`。

## 依赖方向

```
run_gui.py → server.app (uvicorn) → server.session → src.collector
server.app → src.config, src.core.cities, src.runtime, src.tracking, src.core.browser
webui → /api, /ws（HTTP/WS，不 import Python）
```

`server.app` 在模块底部延迟 import `src.tracking`；新增重模块时沿用延迟 import，避免启动变慢 / 循环依赖。

## 关键文件

| 文件 | 作用 |
|---|---|
| `server/app.py` | 全部 REST / WS 路由、`/review`、静态托管 |
| `server/session.py` | `Session` 单例、启动 / 停止 / 暂停 / ack |
| `server/tracer.py` | TraceLink 配置（scope、endpoint、开关） |
| `run_gui.py` | 模式选择、端口、Vite、pywebview、`--stop` |
| `webui/src/api.ts` | 前端 API 封装与类型 |
| `webui/src/stores/engine.ts` | Pinia 引擎状态、WS 事件处理、参数持久化；`resultRead.phase` 是岗位读取的三态来源 |
| `webui/src/composables/useJobsReadState.ts` | 岗位页状态派生（读失败 / 真空列表 / 未登录 → 文案 + 下一步），纯函数 |
| `webui/src/components/JobsStateNotice.vue` | 上面那份状态的渲染壳，不自己拼文案 |
| `webui/src/composables/useLoginContinue.ts` | 「已登录，继续」的核对流程，`ActionDialog` 与岗位页共用 |
| `webui/src/components/GoalCard.vue` | 目标卡片（ADR-0020 / YS-10）：当前目标、版本、暂停；改硬条件先列差异再确认 |
| `webui/src/components/ConnectionIndicator.vue` | 顶栏连接指示：说清是「本地服务」，且 HTTP 请求失败就改口 |
| `webui/vite.config.ts` | dev 代理与 build 输出到 `server/static` |

## 目标卡片（YS-10 前端口径）

- **放操作页顶部**，不新增导航页。有目标显示 岗位 / 城市 / 平台 / 状态 / 版本；
  没有目标就是一句「本次为手动模式，可保存为目标」，**不自动补建、不弹补填向导**。
- **改硬条件（岗位 / 城市 / 平台 / 工作方式）先确认**：客户端先摆「旧值 → 新值」和
  「将产生版本 N+1」，用户点确认才发 `PATCH {confirm:true}`；取消只关确认框，输入原样留着，
  一个写请求都不发。服务端如果仍然回 `NEED_CONFIRM`，用它的 `changed` / `next_version`
  回到同一个确认框，不当成保存失败。
- **成功只写一次**：用返回的 `goal` 同步卡片，不再补一次 GET / PATCH。
- **失败不谎称已保存**：保存 / 暂停失败保留原状态与输入，摆出错误和「重试暂停」。
- 首次引导确认条件后 `POST /api/goals` 建目标；建失败不阻断开始，只摆一条可见提示，
  且重试启动不会建第二个目标。
- 接口未合并时联调口径见 `docs/evidence/ui-evidence.md`（截图脚本临时用 `fetch` 桩，
  日志里写明，不冒充联调）。

## 顶栏连接指示

`engine.backendConnected = _wsConnected && !_backendDown`。只信 WS 会骗人：断网时 WS
往往还挂着，页面已经读不到数据。`api.ts` 的四个 fetch 封装都经 `reachableFetch`，
网络层失败就把 `_backendDown` 置真，下一次拿到响应（哪怕 4xx）再置回。
文案写「本地服务已连接 / 未连接」，不再用裸的「已连接」——它不代表能连上招聘网站。

## 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/platforms` | 已注册平台（`name` + `display_name`），默认平台排第一；导入 `src/adapters` 下的模块触发自注册，不按平台名写分支 |
| GET / POST | `/api/config` | 浏览器路径、输出目录 |
| GET / POST | `/api/start-params` | 运行参数持久化（白名单，含 `speed`: `slow` / `normal` / `fast`、`site` 平台）。**按平台分段存**：`config.yaml` 的 `start_params` 是 `{boss: {...}, xhs: {...}, ...}`；GET/POST 用 query `platform` 指定平台，GET 不传用默认平台，POST 缺省时回退到 body 里的 `platform` / `site`。旧单段格式读到时按 `site` 迁移一次 |
| POST | `/api/start-params/reset` | 重置某平台为默认（query `platform`，不传用默认平台） |
| GET / POST | `/api/goals` | 目标列表 / 创建；字段见 [goals.md](goals.md)。旧用户没有目标时返回空数组，不强制补填，也不读写 `config.yaml` |
| PATCH | `/api/goals/{id}` | 编辑目标；硬条件变化不带 `confirm:true` 返回 `NEED_CONFIRM`，确认后 `version+1`；暂停/恢复不改版本；未知 id 404 |
| GET | `/api/goals/{id}/versions` | 硬条件历史（版本倒序） |
| GET | `/api/cities` | 城市列表（缓存优先） |
| POST | `/api/cities/refresh` | 页内 fetch `city.json` |
| GET | `/api/library/jobs` | 历史岗位检索：`q` / `status` / `platform` / `limit` / `cursor`，返回 `{ok, items, total, next_cursor}`；非法 cursor → 400 `BAD_CURSOR` |
| GET | `/api/library/jobs/{job_id}` | 历史岗位最小详情：快照字段 + `snapshot_at` + `source` + 共享提交事实；无快照 404 `NOT_FOUND` |
| GET | `/api/runtime/state` | 桌面运行状态快照；未注入运行时返回 503 `RUNTIME_UNAVAILABLE` |
| POST | `/api/runtime/command` | `hide` / `show` / `quit`；旧 `run_id` → 409 `STALE_RUN`，同一 `request_id` 重放只读进度 |
| POST | `/api/runtime/close-behavior` | 保存关窗偏好 `{behavior: ask/tray/quit}`，只写 `desktop.close_behavior`；非法值 400 `INVALID_BEHAVIOR` |
| POST | `/api/start` / `stop` / `pause` / `resume` | 任务控制；start 返回 `task_id`（`site` 或别名 `platform` 指定平台），其余可用 `task_id` 指定目标任务，缺省为当前任务 |
| GET | `/api/status` | 运行状态、进度、待办动作、`failed_stage`（`collect` / `screen` / `fill` / `null`，供前端「重试」只重跑失败段）；可用 `task_id` 查指定任务 |
| POST | `/api/ack` | 用户完成扫码 / 确认；可用 `task_id` 指定目标任务 |
| GET | `/api/results` | 最新（或指定日期）岗位 JSON；`platform` 指定平台输出目录，不传时沿用 `output_dir` / 默认平台。无文件时 `{"jobs":[],"file":null,"files":[]}`；读文件出错时**另带 `read_error:true`**，前端据此显示「读取失败」而不是空列表 |
| WS | `/ws` | 日志 / 进度 / 状态 / need_action 事件流；连接时先推所有任务快照（快照事件带 `task_id` 与 `platform`），之后一条连接转发所有平台 |
| GET / POST | `/api/tracking` | 投递状态；可用 `platform`（读为查询参数，写为 body 字段）指定平台，缺省为默认平台 |
| POST | `/api/focus` | 浏览器定位，并默认点击「立即沟通」打开聊天窗；`platform` 指定平台，不传时用岗位记录 / 默认平台 |
| POST | `/api/greet` | 填招呼语；`platform` 同上 |
| GET / POST | `/api/goals` | 目标列表 / 新建目标（契约见 `work/legion/charlie-ys10.md`）。前端 `api.getGoals` / `createGoal` **不抛 HTTP 错误**，`{ok:false}` 由调用方按 `code` 分流 |
| PATCH | `/api/goals/{id}` | 改目标（`status` 暂停 / 继续、`title` / `city` / `query` / `work_mode` / `hard_conditions`）。改硬条件不带 `confirm:true` 时返回 `{ok:false, code:"NEED_CONFIRM", changed, current_version, next_version}` —— **不是失败**，前端拿它回确认框 |
| GET | `/api/goals/{id}/versions` | 版本快照列表 |
| GET | `/review` | 复核队列页面 |
| GET | `/api/ai/plan` | 读某个采集文件对应的 AI 计划（`exists=false` 表示还没筛过）；`platform` 指定平台输出目录 |
| POST | `/api/ai/screen` | 跑 AI 筛选并生成 `ai_plan_*.json`（采集运行中拒绝）；`platform` 同上 |
| POST | `/api/ai/greeting` | 保存单条招呼语的编辑；`platform` 同上 |
| POST | `/api/ai/fill` | 后台线程批量填充（点沟通 + 填字，不发送），返回 `task_id`；`platform` 指定平台，缺省默认平台。**同平台**采集在跑或已有填充时拒绝，不同平台可并行 |
| GET | `/api/ai/fill/status` | 批量填充进度与日志；可用 `task_id`（跨平台按 id 查）或 `platform`（取该平台最近一次） |
| POST | `/api/ai/resume/upload` | 弹系统对话框选 PDF：复制进用户目录、抽文本、加进简历库；抽不出文字返回 `needs_text` |
| POST | `/api/ai/resume/text` | 手填简历文本（扫描件的兜底），写到同名 `.txt` |
| GET | `/api/ai/config` | 当前生效的 AI 配置：`provider / base_url / model / has_key / source / ack_privacy`。**不返回 key** |
| PUT | `/api/ai/config` | 保存配置到加密存储；`api_key` 空串=不改，`clear_key: true` 才清空；未确认隐私返回 400 |
| POST | `/api/ai/test` | 1 token 的 chat 探活，返回 `latency_ms`；401/网络错误仍是 HTTP 200，用 `error_type` 区分 |
| GET | `/api/ai/models` | 拉服务商的 `/models` 列表；拉不到返回空数组 + HTTP 200，不返 500 |
| GET | `/api/email/settings` | 邮件配置：邮箱 / 显示名 / 服务器 / `has_password` / `source` / `env_override` / 两个附件槽位。**不返回授权码** |
| POST | `/api/email/settings` | 保存邮件配置：授权码进加密存储，其余进 `config.yaml`；服务器为空时按域名推导；保存后按需测连（测不通也照样保存） |
| POST | `/api/email/test` | 登录一次 SMTP 验证凭据；`credential` / `network` / `config_missing` 三档 |
| POST | `/api/email/attachment/pick` | 弹系统文件对话框选演示视频 / 展示图，校验后**复制**到附件目录；取消返回 `cancelled: true` |
| POST | `/api/email/attachment/remove` | 移除附件：删副本 + 清配置里的路径，只动附件目录内的文件 |
| GET | `/api/update/check` | 查 GitHub Releases 最新版本；失败也回 HTTP 200，用 `ok` / `error` 表达。超时 5 秒 |
| POST | `/api/update/apply` | 后台线程下载 + SHA256 校验 + 生成 updater；源码模式 / 非 Windows / 任务运行中一律拒绝。起完 updater 后主进程 `os._exit(0)` |
| GET | `/api/update/status` | 更新进度：`running / stage / done / total / version / error`（`stage`: checking / downloading / applying / restarting / error） |
| GET / DELETE | `/__debug_log` | 调试日志读写 |
| GET / POST | `/api/debug/*` | 调试开关、scope、面板 |

## 岗位页读取状态（YS-04）

岗位页（`JobsPage.vue` → `ResultTable.vue`）只允许出现**一种**结论，判定集中在
`useJobsReadState.ts::deriveJobsReadState`，组件不许自己写空态文案。

| kind | 触发条件 | 用户看到的下一步 |
|---|---|---|
| `login` | `engine.pendingAction.kind === 'login'` 且任务在跑 | 「已登录，继续」→ `useLoginContinue` |
| `loading` | `resultRead.phase === 'loading'` | 无按钮；旧列表保留并标注「下面是上次结果」 |
| `offline` | 请求抛 `TypeError` 且 `navigator.onLine === false` | 「重新读取」，只重发同一次读取 |
| `failed` | `read_error:true` / 响应形状不对 / 其它异常 | 同上，文案只说「读取失败」，不推断断网 |
| `no-collection` | 读取成功、0 条、没有任何 `jobs_*.json` | 「去找岗位」→ 操作面板 |
| `file-empty` | 读取成功、文件在、0 条 | 「重新读取」提示换文件 |
| `filtered-out` | 读到 >0 条但被本地筛选挡光 | 「清除筛选」，求职意图不动 |
| `ready` | 有可显示的行 | — |

不变量：

- **读失败绝不渲染成「没有岗位」**：空表格行已删除，空态文案只有提示条一份。
- **重试不吃输入**：`retryRead()` 只带 `platform` 和上次的 `date`（选中的文件），
  关键词 / 薪资 / chip 都在组件状态里，一个都不清。
- **未登录不等于已启动**：`POST /api/ack` 只是回执，`useLoginContinue` 发之前和发之后
  各问一次 `/api/status`；仍 `pending_action.kind === 'login'` 就保留提示，不改口。

## 已知陷阱

- **WS 是轮询式 drain**：两个客户端同时连接会互相抢事件；不要假设多标签页都能收到完整日志。
- **同步路由会占线程池**：`/api/focus`、`/api/greet` 内部同步操作浏览器（含 `time.sleep`），并发请求会排队。
- **`_with_browser` 在采集运行时直接拒绝**：这是有意的，不要改成并发连接同一个浏览器。
- **终态记录只保留 300 秒**：`/api/status` 在这段时间内仍返回最后一次进度和 state，前端据此显示"已停止"。
- **`current_task_id` 指向最后一次 `start` 的任务**：不传 `task_id` 的 status / stop 走的仍是它；多平台并行时前端必须按 `task_id` 取状态。
- **快照只推活任务**：有活任务时，终态任务不会出现在连接快照里；已停止的标签页刷新后会消失，活页面里仍保留。快照不带日志，刷新后日志从空开始。
- **`/api/platforms` 有进程内缓存**：新装或删掉平台目录后要重启服务才会刷新列表。
- **状态按 `task_id` 索引**：`/api/focus`、`/api/greet` 只在同平台任务运行时拒绝，不会因为别的平台任务在跑就拒绝。
- **并行锁按平台拆**：`api_ai_fill` 用 `session.running_for(platform)`（同平台才互斥），`_ai_fills` 是 `{platform: {fill_id: state}}`，「批量填充已在运行」只在同平台内成立；`session.running` 只留给真正关心全部任务的场景（如退出前检查）。
- **运行参数按平台分段**：`start_params` 是平台 -> 参数字典。新增平台不需要改这里的读写，`load_start_params(platform)` / `save_start_params(params, platform)` 只碰对应平台段，别的平台原样保留。
- **`StaticFiles` 挂在 `/`**：新增路由必须在 mount 之前注册，否则会被静态托管吞掉；`/review` 就是靠这一点在 mount 之前注册的。
- **Vite 构建 `outDir` 是 `../server/static`**：`build_exe.py` 又拷 `webui/dist`，两处产物要一致。
- **端口**：dev 模式自动找空闲端口并写 `.env.local`；prod 固定 `BOSS_BACKEND_PORT`。
- **自动更新只在打包版成立**：源码模式没有可替换的 exe，`/api/update/apply` 直接拒绝。换包是 `robocopy /MIR` 覆盖整个安装目录，所以用户数据必须已经在 `%APPDATA%`（`src/app_paths.py`）；这也是 ADR-0014 把数据搬出 exe 目录的原因。
- **`/api/update/apply` 会结束进程**：起完 updater 后后台线程 `os._exit(0)`（不是 `sys.exit`），uvicorn 的关闭钩子不会跑。调用前已经确认没有采集 / 填充任务在跑。

## 测试方式

```bash
python run_gui.py --dev --no-window
curl http://127.0.0.1:8848/api/status
curl http://127.0.0.1:8848/api/results
```

前端改动：`npm --prefix webui run build`（含 `vue-tsc --noEmit`）。

岗位页三态的行为回归（真跑 Vue 组件 + Pinia，vite lib build + Playwright，不连后端）：

```bash
python -m pytest tests/test_ys04_ui_states.py -q
```

重拍 R1 占位截图：`YS04_SHOTS=1 python -m pytest tests/test_ys04_ui_states.py -q -k Screenshots`
（写 `docs/screenshots/ui-audit-2026-12-14/ys-04-*.png`；跑 GUI / 截图前必须设
`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`，见 AGENTS.md「测试数据隔离」）。
