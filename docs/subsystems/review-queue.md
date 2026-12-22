# 子系统：复核队列与投递跟踪

## 职责

把采集结果变成可逐条处理的队列：Vue 复核页（`webui/src/pages/ReviewPage.vue`）+ `src/tracking.py`（状态库）+ `server/app.py` 的 `/api/tracking`、`/api/focus`、`/api/greet`、`/api/email/*`。

不负责采集；它只读 `jobs_*.json`，并在浏览器里定位 / 填招呼语；邮件通道（小红书）走预览与发送，闸门规则见 `docs/subsystems/email-send.md`。

入口：桌面端左侧导航「复核」页（`useNav` 切页，页面常驻）。`server/review.html` 是旧独立版，仍保留在 `/review` 供对照，验收后删除。页面顶部可切换历史采集文件。

页面按平台 `delivery_channel` 切动作：`chat`（BOSS）显示「批量填 / 定位并沟通 / 填招呼语」，`email`（小红书）显示「发送所选邮件 N」和「邮件预览」，不出现站内沟通动作。
邮件通道的发送要操作人在列表左侧**手动勾选**（ADR-0024）：AI 计划的 `planned` 不再自动进待发队列，勾选里没邮箱的跳过并提示；切平台 / 切文件清空勾选。
「邮件预览」按钮常驻顶部工具栏（不藏在「筛选」折叠面板里）；**已投**的岗位勾选框禁用、不进「发送所选邮件」，后端 `/api/email/send` 也会把已投岗位跳过（`already_applied`）——复核页重新采到前几天的同一批笔记时不会重复发信。

## 不变量

- **主键是 `encryptJobId`**：`track_key` 和前端 `keyOf` 都是 `encrypt_job_id || security_id`。`securityId` 每次页面加载都会变，不能单独持久化（55e1d30）。
- **状态机**：`new → shortlisted / skipped / applied`，合法值由 `VALID_STATUS` 约束；未知状态抛 `ValueError`。
- **`tracking.json` 原子写**：`tmp + os.replace`；路径为 `output/{platform}/tracking.json`（BOSS 为 `output/boss/tracking.json`）。首次使用时从旧 `output/tracking.json` 复制一次。`os.replace` 失败（Windows 读句柄占用）会清理 tmp 并抛 `TrackingError`，接口返回 `{ok:false,error}`，不让线程崩。
- **focus 顺序**：先按 `security_id` 在当前页面点卡片；点不到才用 `encrypt_job_id` 打开 `job_detail/<eid>.html`。
- **focus 默认打开沟通窗**：定位成功后调用 `src/js/click_chat.js` 点「立即沟通 / 继续沟通」，只点按钮、不发送任何消息；按钮找不到时返回 `chat.ok=false`，不影响定位本身。请求体传 `open_chat=false` 可关闭。
- **greet 只填不发送**：把文本写进最后一个可见 `textarea` / `contenteditable`，发送留给人工。
- **同平台采集运行时拒绝浏览器操作**：`_with_browser` 用 `session.running_for(platform)` 判断，只拒绝该平台的任务，别的平台在跑不影响。
- **focus / greet 按平台执行**：请求体可带 `platform`，优先于岗位记录的 `platform`；不传时行为不变。浏览器连接、标签页归属和卡片点击都取该平台的适配器。目标平台浏览器没启动时返回「<平台> 尚未启动，先跑一次采集」。
- **页面默认读最新文件，可切换历史文件**：`/api/results` 不带参数时取排序后的第一个 `jobs_*.json`；带 `date=<文件名>` 时取匹配文件。

## 服务边界（YS-06）

历史读取与复核写入已收进 `src/review_service.py`，路由只做参数校验和响应包装：

| 服务函数 | 旧路由 | 说明 |
|---|---|---|
| `list_results(platform, date=None, output_dir=None)` | `GET /api/results` | 平台解析、文件选择、`read_error` 判定都在服务里；`date` 未命中仍取最新文件 |
| `list_tracking(platform)` | `GET /api/tracking` | 直接返回键到记录的映射 |
| `set_tracking(platform, security_id, encrypt_job_id, status, note)` | `POST /api/tracking` | `track_key` 主键、状态校验、写盘失败都收敛为 `{ok:false,error}` |

- 服务不依赖 HTTP / WebSocket / 窗口 / 模型；助手停掉后脚本或测试仍可直接调用。
- 历史岗位只读 `jobs_*.json`；复核状态只经 `get_runtime(platform).tracker` 读写，复用 runtime 的锁，不双写。
- 不触发沟通 / 发送，`drafted` 不转 `submitted`。
- 路由保留旧字段与状态码：`jobs/file/files`、`ok/record/error`；未知平台在 `/api/results` 仍先 `_require_platform` 再进服务（避免 `load_config` 建垃圾目录）。

## 历史导入与切换（YS-09）

旧 `jobs_*.json` / `tracking.json` 到工作台候选区的入口。A 切片负责检查和
候选写入；B 切片负责切换、回退、取消导入和旧写入方闸门。写入方按平台
记录在 `history_route(platform, writer, batch_id, activated_at)`，一个平台
同一时刻只有一个权威写入方。

| 入口 | 响应 |
|---|---|
| `GET /api/history/inspect` | `{ok:true, report}`；`report` 含 `batch_id`、`checked_at`、`writer`、`platforms`、`files`、`jobs`、`unrecognized`、`diffs`、`can_switch` |
| `POST /api/history/stage {batch_id}` | `{ok:true, staged, jobs}`；`staged` 是相对文件路径列表 |
| `POST /api/history/activate {batch_id}` | `{ok:true, route}`；`route` 含 `writer`、`batch_id`、`activated_at`、`platforms` |
| `POST /api/history/rollback {platform}` | `{ok:true, route}`；`route` 是该平台单条路由 |
| `GET /api/history/route?platform=` | `{ok:true, route}`；没有路由时 `writer=legacy`、`batch_id=null` |
| `POST /api/history/discard {batch_id}` | `{ok:true, discarded, occurrences}`；只删该批候选 |

失败返回 `{ok:false, error, detail?}`。源文件在 inspect 后变化时返回 409
`SOURCE_CHANGED`；候选区仍有差异时 `activate` 返回 409 `DIFF_BLOCKED`；
已切换或回退过的数据返回 409 `ALREADY_ACTIVE` / `ROLLBACK_PROTECTED`。

- **inspect 只读**：只扫描 `output/{platform}/jobs_*.json` 与
  `output/{platform}/tracking.json`，不建库、不写库、不删源文件。
  BOSS 根级 `output/tracking.json` 仅在 `output/boss/tracking.json` 不存在时
  作为旧兼容入口读取一次，避免把已复制的记录算两遍。
- **批次号**：按相对路径排序，结合每个文件内容的 SHA-256 生成；任何源文件
  内容变化都会得到新批次，旧 `batch_id` 不能再 stage。
- **稳定键**：BOSS 用 `encrypt_job_id`。只有易变 `security_id` 的条目进
  `unrecognized` 待核实，不猜、不导入；孤立 tracking 项、未知状态和损坏
  文件同样阻断 `can_switch`。
- **stage 幂等**：经 `WorkspaceStore.prepare()` 应用 `0003_history.sql` 与
  `0008_history_route_platform.sql`，在一个 `BEGIN IMMEDIATE` 事务里整体
  替换 `jobs` / `job_occurrences` / `job_reviews` 候选区，重复 stage 同一批
  的岗位数、出现次数和状态一致。`job_occurrences.batch_id` 记录候选批次，
  `discard` 只按这个标记删；任何路由行存在后 stage 拒绝覆盖。
- **activate**：在跨进程 `workspace.lock` 内重新 `inspect()`，批次对不上返回
  `SOURCE_CHANGED`，`can_switch=false` 返回 `DIFF_BLOCKED`；同一事务给批次
  涉及的每个平台写 `writer='sqlite'`。同平台重复 activate 返回
  `ALREADY_ACTIVE`，不会产生第二个写入方。
- **rollback**：只把 `history_route.writer` 改回 `legacy`，保留
  `jobs` / `job_occurrences` / `job_reviews` 里的新记录；重启后路由仍在。
  回退后旧写入方恢复，但 stage / discard 拒绝覆盖这批保留下来的数据。
- **单写闸门**：`review_service.set_tracking` 在写 `tracking.json` 前持锁
  复查路由；`writer='sqlite'` 时返回 `{ok:false, error:"WRITER_LEGACY_DISABLED"}`，
  不双写。`list_tracking` 仍返回旧状态库，服务层读不受影响。
- **discard**：只删 `job_occurrences.batch_id` 等于目标批次的行，再清掉没有
  occurrence 的 `jobs` / `job_reviews`；不删源文件，也不删已切换/回退的数据。
- **状态映射**：`shortlisted → drafted=1`，`applied → submitted=1`，
  `new/skipped → 0/0`；草稿不折算成提交。`review_json` 只保留
  `status/note/updated_at/reply_*` 白名单字段。
- **首次检查不通过**：候选区为空时 `diffs` 是所有待导入岗位，
  `can_switch=false`；stage 后重新 inspect 才会归零。前端不要把首次扫描的
  「待导入」当成冲突差异展示。

## 依赖方向

```
webui/src/pages/ReviewPage.vue
  → webui/src/utils/reviewApi.ts
  → /api/results, /api/tracking, /api/focus, /api/greet,
    /api/ai/plan, /api/ai/screen, /api/ai/fill, /api/ai/greeting,
    /api/email/preview, /api/email/send, /api/email/status, /api/email/settings,
    /api/history/inspect, /api/history/stage, /api/history/activate,
    /api/history/rollback, /api/history/route, /api/history/discard
server/review.html → 同一批接口（旧版，待删除）
server/app.py → src.review_service, src.runtime, src.tracking, src.core.browser,
                src.utils.browser_behavior, src.config, src.history_migration
src.review_service → src.config, src.runtime, src.tracking, src.history_migration
                     （server.tracer 仅在函数内延迟 import）
src.history_migration → src.app_paths, src.storage.workspace_store, src.tracking
src.tracking → src.config（延迟 import）
```

`src/review_service.py`、`src/history_migration.py` 与 `src/tracking.py` 都不依赖
FastAPI / 浏览器。

## 关键文件

| 文件 | 作用 |
|---|---|
| `webui/src/pages/ReviewPage.vue` | 复核页：筛选、快捷键、详情、动作、AI、邮件发送 |
| `webui/src/pages/review/` | 列表 / 详情子组件与 `helpers.ts`（纯逻辑，对齐旧页） |
| `webui/src/utils/reviewApi.ts` | 复核页接口封装与类型 |
| `server/review.html` | 旧独立复核页（仍可用，验收后删除） |
| `src/tracking.py` | `Tracker`：读 / 写 `tracking.json` |
| `src/review_service.py` | 历史读取 / 复核状态的服务层（YS-06），不依赖 HTTP |
| `src/history_migration.py` | YS-09：检查、候选区导入、activate / rollback / discard 与路由 |
| `src/storage/migrations/0003_history.sql` | YS-09-A：`jobs` / `job_occurrences` / `job_reviews` / 初始路由表 |
| `src/storage/migrations/0008_history_route_platform.sql` | YS-09-B：路由改按 `platform`，occurrence 增加 `batch_id` |
| `server/app.py` | `track_key`、`_job_files`、`_find_job`、`_with_browser`、`/api/focus`、`/api/greet` |
| `src/adapters/boss.py` | `click_card`：Vue 点击优先，DOM 兜底（`/api/focus` 调用） |
| `output/{platform}/tracking.json` | 状态库（不入库），BOSS 为 `output/boss/tracking.json` |

## 快捷键

`↑/↓` 或 `j/k` 移动，`A` 已投，`L` 收藏，`S` 跳过，`Enter` 定位并点「立即沟通」，`G` 填招呼语。输入框聚焦时不触发。

## 已知陷阱

- **AI 筛选、计划与批量填都按平台**：`/api/ai/plan`、`/api/ai/screen`、`/api/ai/greeting`、`/api/ai/fill` 接受 `platform`，计划文件写在 `output/{platform}/ai_plan_*.json`；复核页在非默认平台也可用「AI 筛选」「AI 批量填」。
- **`src/ai/dispatch.py` 仍只认 BOSS 页面**：批量填连接浏览器后找 `zhipin.com` 标签页并打开 BOSS 详情地址，非 BOSS 平台会报「没有可连接的浏览器」。计划会从正确平台读取，浏览器执行尚未平台化。
- **`_find_job` 只查默认平台输出目录**：非默认平台的岗位查不到记录，`/api/greet` 的默认招呼语会退化成「这个岗位」；显式传 `text` 不受影响。`/api/focus` 里点不到卡片时的 URL 回退仍拼 BOSS 详情地址，非 BOSS 平台不要依赖这条回退。
- **旧数据缺 `encrypt_job_id`**：只能在同一页面会话内用 `security_id` 定位，刷新后失效；前端会显示"无ID / 旧数据"提示，重新采集可修复。
- **URL 回退会离开列表页**：`job_detail/<eid>.html` 打开后，原搜索结果页状态丢失；需要回列表时用浏览器后退。
- **`prefer_chat=True`**：`/api/greet` 优先连最后一个 URL 含 `chat` 的 `type=page` 标签；没有聊天页时退回普通 BOSS 页，可能找不到输入框。
- **「立即沟通」可能开新标签页**：`/api/focus` 的点击发生在原标签页，新聊天页由 `prefer_chat=True` 的 `/api/greet` 接管；若平台改成新开标签，按 `G` 前不要手动关掉聊天页。
- **`shared_worker` 陷阱**：它的 URL 也可能含 `geek-chat`，`_with_browser` 已用 `type == "page"` 排除；新增页面选择逻辑时别退回去。
- **默认招呼语**用岗位 `title` + 前两个 `skills`；改模板时保持"只填不发送"。
- **状态按 ID 存**：同一岗位在不同 `jobs_*.json` 里重复出现时，状态会共享（这是期望行为）；切换文件不会重置状态。
- **历史文件切换只影响列表**：`/api/tracking` 始终返回全局状态库；`/api/focus`、`/api/greet` 会在所有采集文件里查找岗位。

## 测试方式

1. 跑一次采集，确认 `output/jobs_*.json` 有 `encrypt_job_id`。
2. 打开桌面端，点左侧导航「复核」；旧版对照页仍在 `http://127.0.0.1:8848/review`。
3. 用顶部文件下拉切换历史文件，确认列表和统计随之变化。
4. 依次按 `A` / `L` / `S`，刷新页面确认状态仍在。
5. 按 `Enter`：卡片在页面上应点击并切前台；不在页面上应打开详情页；两种情况都应继续点「立即沟通」并打开聊天窗。
6. 按 `G`：浏览器聊天输入框出现招呼语，未自动发送。
7. 重启后端，确认 `/api/tracking` 仍返回之前的状态。
