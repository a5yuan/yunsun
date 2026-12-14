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

登录等待的**状态**是用 CDP 注入 Pinia store（`ensureTask` + `pendingAction`）造出来的，
因为真跑一次登录失效必须连目标站点、发真实请求——违反「零外发」。注入之后走的仍是
真实的 `ActionDialog` / `JobsPage` 组件和真实 WebView2 渲染；图里不含真实账号。

## 实际输出（2026-12-14，exit 0）

```text
[15:26:25] 隔离目录：D:/tmp/bh-evidence-final2
[15:26:25] [build] npm run build（webui → server/static）
[15:26:40] [build] ok → server/static
[15:26:45] [ok] CDP 已就绪，WebView2 页面已加载
[shot] ys-03-risk-notice.png
[shot] ys-03-wizard.png
[shot] ys-04-empty.png
[shot] ys-04-offline.png
[shot] ys-04-login.png
[shot] ys-06-review.png
[15:27:01] [done] 截图：ys-03-risk-notice.png, ys-03-wizard.png, ys-04-empty.png,
           ys-04-login.png, ys-04-offline.png, ys-06-review.png
```

## 踩到并修掉的两个坑

1. **`run_gui.py --build` 在本仓库走不通**。它 `npm run build` 之后还
   `copytree(webui/dist)`，但 `webui/vite.config.ts` 的 `outDir` 是 `../server/static`，
   没有 `webui/dist` → `FileNotFoundError`，窗口根本不启动（实测 `gui.log`）。
   脚本改为自己 `npm run build` 后以 prod 模式启动 `run_gui.py`。
2. **`Page.captureScreenshot` 会抓到没有弹窗的旧帧**。第一次跑出来的
   `ys-03-risk-notice.png` 里只有主界面：DOM 里弹窗已经在了（`innerText` 能读到），
   但后台窗口的合成帧还没更新。现在每张图前 `Page.bringToFront` + 等两帧
   `requestAnimationFrame`，弹窗状态还会额外校验可见弹窗的 `opacity === 1`。

## 已知缺口

- `ys-05-duplicate-start.png` 未拍：要出现「本平台正在采集 / 填充」的占用冲突，
  必须有真实（或桩）后端任务在跑，而本脚本不启动任何任务。占用规则的行为证据在
  `docs/evidence/ys-05-occupancy.md` + `scripts/check_ys05.py`；真实窗口下的
  `TaskTabs` 文案仍需一次带任务的手工验证。
- 登录等待是状态注入，不是真登录失效链路；CDP 注入点写在 `state_login()` 里。
- 图里右下角「使用边界与风险 · 了解详情」浮在「导出 CSV」上方（见岗位页截图），
  是既有布局问题，不在 YS-03/04 范围内。
