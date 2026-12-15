# 桌面端 UI 证据（YS-03 / YS-04，2026-12-14）

一条命令在**真实 WebView2 窗口**里跑首次使用与岗位页三态，抓图覆盖
`docs/screenshots/ui-audit-2026-12-14/` 下的占位图。

```bash
python scripts/ui_evidence.py            # 构建前端 → 起真窗口 → 抓图 → 清理
python scripts/ui_evidence.py --keep     # 保留隔离目录排查
python scripts/ui_evidence.py --no-build # 复用 server/static（仍起真窗口）
```

跑一次约 40 秒（含 `npm run build`），退出码 0 = 全部截图与断言都通过。
需要装好 pywebview 的解释器（本机 `D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe`）。

## 为什么不是无头浏览器 / 组件级产物

见 `docs/engineering/desktop-ui-verification.md`：WebView2 的缓存、字体、DPI 与
无头 Chrome 不同。R1 的截图是 vite lib build 出来的组件级产物，不含 Header、
任务标签栏和真窗口尺寸；这里的每张图都是 `run_gui.py` 起的主界面本身。

## 数据隔离

脚本在启动窗口**之前**把三个环境变量都指向 `D:/tmp/bh-evidence-*`：

| 变量 | 作用 |
|---|---|
| `BOSS_DATA_DIR` | `config.yaml` / `output/` / `profiles/` |
| `BOSS_APPDATA_DIR` | `secrets.dat` / 简历 / 附件 |
| `APPDATA` | pywebview 的 localStorage 与 WebView2 缓存（不隔离的话「首次使用」标记会沿用上一次运行） |

假数据只用 `zhangsan@example.com` / `张三` / `C:/Users/demo/...`，公司名带「（虚构）」。
假配置里还放了一条假简历（`C:/Users/demo/resume.md`，标签「示例简历A」），
好让目标卡能显示「简历 resume.md」——路径在隔离机器上不存在也没关系，行上会标
`exists:false`，要证明的只是「简历随目标存下来了」。
不真实采集、不投递、不发邮件；启动前只杀监听 8848 / 9333 的旧实例（单实例锁是
会话级命名 mutex，不杀新窗口起不来）。

**清理**：成功后脚本 `rmtree` 自己建的 `D:/tmp/bh-evidence-*`；`--keep` 或失败时保留，
并打印 `ui_evidence.log` / `gui.log` / `page-text.txt` 的位置。绝不清理其他目录。

## 覆盖的图与断言

| 文件 | 工单 | 脚本里的断言 |
|---|---|---|
| `ys-03-risk-notice.png` | YS-03 | 首次启动先弹「使用边界与风险」，正文含「半自动」 |
| `ys-03-wizard.png` | YS-03 | 接受后是「想找什么岗位」+「岗位（必填）」+「城市（选填）」，不出现「已登录成功」 |
| `ys-04-empty.png` | YS-04 | 读取成功且无文件 →「这个平台还没有岗位」+「去找岗位」；不出现「读取失败 / 连接中断 / 筛选无匹配」 |
| `ys-04-offline.png` | YS-04 | CDP `Network.emulateNetworkConditions(offline)` 后点「刷新」→「连接中断，本次未能刷新」+「重新读取」；不出现任何「没有岗位」式结论 |
| `ys-04-login.png` | YS-04 | 未登录 → 弹窗里恰好**一个**「已登录，继续」；岗位页提示条降级为纯说明（R1 的双层重复已修）；不出现「已保存 / 已启动 / 已登录成功」 |
| `ys-06-review.png` | YS-06 | 复核队列读到假岗位（列表与详情都是示例公司、示例邮箱）；可选，失败只记录不冒充 |
| `ys-10-goal-card.png` | YS-10 | 操作页顶部有目标卡片：当前目标 / 岗位 / 城市 / 平台 / 工作方式 / 简历 / 状态 / 版本 1，旁有「编辑」「暂停」；不出现「目标读取失败」 |
| `ys-10-confirm-version.png` | YS-10 | 改城市杭州→上海后点「保存」→ 弹「确认修改硬条件」，差异 `城市 杭州 → 上海` + 「将产生版本 2（当前 1）。取消不写库。」；不出现「目标未保存」 |

登录等待的**状态**是用 CDP 注入 Pinia store（`ensureTask` + `pendingAction`）造出来的，
因为真跑一次登录失效必须连目标站点、发真实请求——违反「零外发」。注入之后走的仍是
真实的 `ActionDialog` / `JobsPage` 组件和真实 WebView2 渲染；图里不含真实账号。

## YS-10 的接口口径：现在是**真接口**联调，桩只是兜底

目标接口 `/api/goals` 已经随 `legion/charlie-r3` 合进主分支，所以 YS-10 这两张图
**走的是真接口**：卡片上的「将当前条件保存为目标」发真 `POST /api/goals`，写进隔离
目录的 `workspace.sqlite3`，再从真 `GET /api/goals` 读回渲染。脚本开头会探一次：

```python
# scripts/ui_evidence.py: goals_api_ready()
GET http://127.0.0.1:8848/api/goals      # 只读探测，3 秒超时，不改任何状态
```

日志会明确写走的是哪条路，复核时看这一行就能判定证据性质：

```text
[16:34:03] [state] /api/goals 就绪：走真实接口（点卡片上的「将当前条件保存为目标」）
```

**桩回退**只在后端未合并时发生（比如单独 checkout 前端分支跑证据）：那时日志是
`/api/goals 未就绪（后端未合并）：改为 window.fetch 桩，仅验证前端渲染`，
那种情况下这两张图**不是联调证据**，只能说明渲染。桩与真后端的语义必须一致：
`hard_conditions` 在桩里也是**整对象替换**（`body.hard_conditions ?? current.hard_conditions`），
不许比后端宽松——R3 的桩写的是浅合并，正好把「只改城市丢字段」这个 bug 盖住了。

页面本身是 `v-show` 保活的，GoalCard 只在启动时取一次数，所以脚本走界面上真有的两个
入口（读失败时的「重新读取」、无目标时的「将当前条件保存为目标」），不靠切页重挂载。

## R2 遗留：断网时顶栏还写「已连接」

R2 的 `ys-04-offline.png` 里页面说「连接中断」，顶栏却写「已连接」——两个「连接」
说的不是一回事，短标签读起来像在反驳错误提示。现在：

- `engine.backendConnected = _wsConnected && !_backendDown`；`api.ts` 的 fetch 封装
  统一走 `reachableFetch`，**网络层失败**就把 `_backendDown` 置真，拿到响应（哪怕 4xx）置回。
  只信 WS 会骗人：断网时 WS 往往还挂着，页面已经读不到数据了。
- 文案换成「本地服务已连接 / 未连接」，主语写死；`title` 说明它不代表能连上招聘网站。
- `scripts/ui_evidence.py` 的断网态现在会断言这行字自报主语，否则直接失败。
  重拍后的 `ys-04-offline.png` 顶栏是「本地服务未连接」，与页面提示一致。
- 行为测试：`tests/test_ys10_ui_goal_card.py`
  `test_connection_indicator_names_local_backend`（文案与 title）、
  `test_indicator_flips_when_a_real_request_cannot_reach_backend`（走真实 `api` 封装，
  fetch 抛错即改口，恢复后改回）。

## 实际输出（2026-12-14 R4 复拍，exit 0）

```text
[16:33:28] 隔离目录：D:\tmp\bh-evidence-r4
[16:33:28] 截图目录：…\docs\screenshots\ui-audit-2026-12-14
[16:33:29] [build] npm run build（webui → server/static）
[16:33:43] [build] ok → server/static
[16:33:43] 启动：D:\桌面\AI项目\boss-helper\.venv\Scripts\python.exe run_gui.py
[16:33:48] [ok] CDP 已就绪，WebView2 页面已加载
[shot] ys-03-risk-notice.png
[16:33:52] [state] 风险告知已接受，应出现首次向导
[shot] ys-03-wizard.png
[16:33:54] [state] 岗位页：空列表
[shot] ys-04-empty.png
[16:33:55] [state] 岗位页：断网刷新
[shot] ys-04-offline.png
[16:33:59] [state] 假岗位已写入并读取成功
[16:33:59] [state] 未登录等待（注入 store 状态，走真实组件渲染，不启动真实任务）
[shot] ys-04-login.png
[16:34:02] [state] 复核队列
[shot] ys-06-review.png
[16:34:03] [state] /api/goals 就绪：走真实接口（点卡片上的「将当前条件保存为目标」）
[shot] ys-10-goal-card.png       ← 当前目标「前端开发 / 杭州 / 版本 1 / 简历 resume.md」
[shot] ys-10-confirm-version.png ← 「城市 杭州 → 上海」「将产生版本 2（当前 1）」
[16:34:07] [done] 截图：ys-03-risk-notice.png, ys-03-wizard.png, ys-04-empty.png,
           ys-04-login.png, ys-04-offline.png, ys-06-review.png,
           ys-10-confirm-version.png, ys-10-goal-card.png
```

同一个隔离目录里的真库（`data/workspace.sqlite3`）能核到这一步真的写进去了：

```bash
python - <<'EOF'
import sqlite3, json
c = sqlite3.connect('D:/tmp/bh-evidence-r4/data/workspace.sqlite3')
print([dict(zip(('hard_conditions','resume_path','version'), r))
       for r in c.execute('select hard_conditions, resume_path, version from goals')])
EOF
# → hard_conditions = {"city":"杭州","platform":"boss","work_mode":"keyword"},
#   resume_path = C:/Users/demo/resume.md, version = 1
```

一次失败要记下来：首跑在 `ys-04-empty` 断言处遇上 `WebSocketTimeoutException:
Connection timed out`（CDP 连接 30 秒无响应），但 `page-text.txt` 里页面文案其实是对的
——是窗口被系统挂起那一帧的偶发，重跑同一条命令就过了。看到这个异常先重跑一次，
别急着判断前端坏了。

## 上一次输出（R3 复拍，桩渲染，留档对照）

```text
[15:50:51] 隔离目录：D:/tmp/bh-evidence-1214-155051
[15:50:51] [build] npm run build（webui → server/static）
[15:51:10] [build] ok → server/static
[15:51:15] [ok] CDP 已就绪，WebView2 页面已加载
[shot] ys-03-risk-notice.png
[shot] ys-03-wizard.png
[shot] ys-04-empty.png
[shot] ys-04-offline.png        ← 顶栏现在是「本地服务未连接」
[shot] ys-04-login.png
[shot] ys-06-review.png
[15:51:31] [state] /api/goals 未就绪（后端未合并）：改为 window.fetch 桩，仅验证前端渲染
[shot] ys-10-goal-card.png
[shot] ys-10-confirm-version.png
[15:51:35] [done] 截图：ys-03-risk-notice.png, ys-03-wizard.png, ys-04-empty.png,
           ys-04-login.png, ys-04-offline.png, ys-06-review.png,
           ys-10-confirm-version.png, ys-10-goal-card.png
```

## 踩到并修掉的坑

1. **`run_gui.py --build` 在本仓库走不通**。它 `npm run build` 之后还
   `copytree(webui/dist)`，但 `webui/vite.config.ts` 的 `outDir` 是 `../server/static`，
   没有 `webui/dist` → `FileNotFoundError`，窗口根本不启动（实测 `gui.log`）。
   脚本改为自己 `npm run build` 后以 prod 模式启动 `run_gui.py`。
2. **`Page.captureScreenshot` 会抓到没有弹窗的旧帧**。第一次跑出来的
   `ys-03-risk-notice.png` 里只有主界面：DOM 里弹窗已经在了（`innerText` 能读到），
   但后台窗口的合成帧还没更新。现在每张图前 `Page.bringToFront` + 等两帧
   `requestAnimationFrame`，弹窗状态还会额外校验可见弹窗的 `opacity === 1`。
3. **GBK 控制台下 `print` 会把真正的失败原因吃掉**。第一次跑 YS-10 时断言失败，
   但 `log()` 里的 `print(line)` 先抛 `UnicodeEncodeError`（'ⓘ' 之类打不出来），
   屏幕上只剩一段 traceback，看不到「等不到「当前目标」」这句。现在打印失败降级成
   ASCII，日志文件里仍是完整中文；跑脚本建议 `PYTHONIOENCODING=utf-8`。
   注意**不要**设 `PYTHONUTF8=1`：`_listening_pids` 用 `text=True` 读 `netstat` 的中文
   输出会解码失败，连带杀旧实例这一步直接崩。

## 已知缺口

- `ys-05-duplicate-start.png` 未拍：要出现「本平台正在采集 / 填充」的占用冲突，
  必须有真实（或桩）后端任务在跑，而本脚本不启动任何任务。占用规则的行为证据在
  `docs/evidence/ys-05-occupancy.md` + `scripts/check_ys05.py`；真实窗口下的
  `TaskTabs` 文案仍需一次带任务的手工验证。
- 登录等待是状态注入，不是真登录失效链路；CDP 注入点写在 `state_login()` 里。
- 图里右下角「使用边界与风险 · 了解详情」浮在「导出 CSV」上方（见岗位页截图），
  是既有布局问题，不在 YS-03/04 范围内。

## 组件级证据（YS-12-C，2026-12-14）：待确认列表 / 全部暂停

本组两张图**不是**真桌面端：走 vite lib build + Playwright 加载 `ReviewPage.vue`，
`approvalApi` / `controlApi` / `reviewApi` / `emailApi` 全部是**桩**，
`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录，不启后端、不联网、不发送。

| 图 | 内容 | 接口 |
|---|---|---|
| `ys-12-approvals.png` | 待确认按目标（task_id）分组；一条完整可确认（收件人/抄送/密送/主题/正文/附件名+大小），一条信息不全被禁用，一条已过期 | 桩（`approvalApi.list`） |
| `ys-12-pause.png` | 已全部暂停 + 状态条 + 「暂停期间点确认也会被拦下（PAUSED）」提示 | 桩（`controlApi.get/pauseAll`） |

重拍：

```bash
YS12_CAPTURE=1 python scripts/run_tests.py \
  tests.test_ys12_approvals_ui.TestApprovalsUi.test_capture_screenshots_when_requested -v
```

**同一次交付里还有真接口证据**（不是图，是断言）：`tests/test_ys12_approvals_ui.py`
的 `TestApprovalsRealHttpSmoke` 直接跑 `server.app.app`（TestClient），覆盖
`GET /api/approvals` / `POST /api/approvals` / `decide` / `GET|POST /api/control*`
的字段形状与错误码。图的局限：真接口当前**不回传 `op` / `preview`**，
所以真服下的卡片一律落到「信息不全 → 禁用确认」分支；完整邮件详情的渲染
只有桩能演示，等后端补预览字段后重拍一张真接口截图。

YS-09 的联调复核同样不在图里：`tests/test_ys09_real_api_smoke.py` 用真后端走
inspect→stage→activate→route→rollback，结论见 `docs/tickets/YS-09.md`。

## 2026-12-15 全流程真机走查（1600×990，真实 WebView2）

命令：`PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/ui_evidence.py`（隔离目录，
不碰真实 `%APPDATA%`；假目标 `前端开发 / 杭州`、假岗位、假 key）。一条流程依次走：
风险告知 → 向导 → 空列表/断网/未登录 → 复核 → 目标卡与硬条件确认 → 首页 → 操作页 →
岗位 → 工作台 → 设置（AI 预算）。

新增真窗口截图（均在 `docs/screenshots/ui-audit-2026-12-14/`）：

| 文件 | 工单 | 断言 |
|---|---|---|
| `ys-20-home.png` | YS-20 | 首页：目标 `前端开发 v1`；「未配置模型，手动结果仍可用」；推荐岗位/待确认/进展三区 |
| `ys-19-operation.png` | YS-19 | 目标卡 + 求职策略三档（均衡推荐选中）+ 执行计划空态 + 目标偏好「当前目标 前端开发」 |
| `ys-23-jobs-discovery.png` | YS-23 | 岗位页「找新岗位 / 查已有岗位」两入口与条件表单 |
| `ys-27-workbench.png` | YS-27 | 工作台：当前页全选 / 选择全部匹配 / 四个批量动作；明写「不批量授权发送」 |
| `ys-16-settings-budget.png` | YS-16 | 设置 → AI 模型 + AI 预算（授权默认不勾选、未授权不会调用） |

**走查发现并修掉**：操作页的求职策略 / 执行计划 / 目标偏好三个面板在 `v-show` 里只挂载时
读一次；目标在目标卡里新建/升版后它们仍停在「还没有目标」。现在 `GoalCard` 保存成功与
`ChatDrawer` 对话确认都广播 `boss:goal-saved`，四个面板（目标卡/首页/策略/计划/偏好）都订阅
并重读，事件回归见 `tests/test_ys21_chat_ui.py`（含 `GoalSavedRefreshWiringTest`）。
