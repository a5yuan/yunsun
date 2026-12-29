# 子系统：CDP 浏览器控制

## 职责

`src/core/browser.py` 负责启动 / 复用 Chrome / Edge、通过 HTTP `/json` 发现标签页、建立 CDP WebSocket、发送命令、提取返回值、把窗口带到前台。

它**不负责**页面里执行什么逻辑——那是 `src/js/` 和 `collector.py` 的事。

## 不变量

- 常规数据读取只用 `Runtime.evaluate`；另有 `Page.bringToFront`（前台化）、`Input.dispatchMouseEvent`（`native_click`）和 `Network.getAllCookies`（只读 cookie，用于读页面 JS 看不到的 httpOnly 登录凭证，不需要 `Network.enable`）。不 enable 任何 CDP Domain。
- `send_cdp` 必须有整体 deadline；每 2 秒切片 `recv` 以响应 `stop_check`。**分片超时不是失败，继续等。**
- `connect_ws` 成功后 `settimeout(None)`；命令期间临时设置切片超时，`finally` 恢复。
- `disconnect()` 只关 WebSocket，不关浏览器；`close()` 仅在 `_owns_browser` 时杀进程。
- 标签页选择只考虑 `type == "page"`；`shared_worker` 的 URL 也可能含 `geek-chat`，必须排除。
- 端口文件写入失败不影响主流程。
- **真实前台段必须串行**：`bring_to_front` + 坐标点击 + 真实按键 + blur 会抢进程级窗口焦点，
  这一段必须在同一个 `src/focus_lock.foreground()` 段内完成；采集侧的纯 CDP / JS 读取与点击
  不持锁，否则会拖慢并发采集。填字后读长度、点会话后判断输入框就绪属于同一次前台事务，留在锁内。

## 依赖方向

```
src.collector / server.app / src.core.cities
        → src.core.browser
src.core.browser → src.config, requests, websocket-client, src.utils.window
src.core.browser → server.tracer（仅函数内延迟 import）
src.adapters.boss / src.utils.chat_input / src.ai.dispatch → src.focus_lock
```

不得 import `collector` / `extractor`。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/core/browser.py` | `BrowserManager`：连接、启动、发现页面、CDP 收发、前台化 |
| `src/config.py` | 浏览器路径 / 端口文件 / profile 目录 |
| `src/utils/window.py` | Win32 前台化兜底 |
| `src/focus_lock.py` | 进程级前台锁，串行化需要真实窗口焦点的操作 |
| `.cdp_port_{platform}_{browser}` | 最近一次使用的调试端口；BOSS 兼容旧 `.cdp_port_{browser}` |

## 已知陷阱

- **端口文件过期**：`try_connect_existing` 先读本平台端口文件；只有默认平台失败后才会扫 9222–9229，二级平台禁止扫描，避免接到别的浏览器上。旧文件不会自动删，不要假设它一定有效。
- **导航后 WebSocket 失效**：页面跳转会销毁 target，原 WS 的响应永远不来；`send_cdp` 超时后由调用方重连。
- **2 秒切片异常**：`WebSocketTimeoutException` 必须与整体 deadline 区分（55e1d30）。
- **标签页归属与评分都在适配器**：`BossAdapter.owns_url` 过滤 zhipin 页面，`pick_target` 再打分（`/web/geek/` +5、`jobs` +2、登录页 −8）；`BrowserManager.list_pages` 只做 `/json` 拉取，不认任何平台。新增页面类型时更新评分，否则可能连到登录页。
- **启动后的端口校验**：`launch` 用 `/json/version` 确认端口活着，collector 再用 `owns_url` + `webSocketDebuggerUrl` 确认有本平台页面；没有就关掉进程退出，不带着错误端口继续。
- **`bring_to_front` 双保险，且以「真到前台」为准**：CDP `Page.bringToFront` 对被遮住的窗口不生效，补 Win32
  `focus_chrome_window`：判据是 `GetForegroundWindow() == hwnd`，`SetForegroundWindow` 受 Windows 前台锁定
  会**静默失败**，这时走「`SW_MINIMIZE` → `SW_RESTORE`」让系统激活该窗口（实测唯一稳定生效）。返回值就是
  是否真的在前台，调用方要认这个返回值。最大化窗口不能直接调 `SW_RESTORE`（会缩回启动尺寸）。
- **窗口被挡住时 CDP 点击会被丢掉**：页面 `document.visibilityState === 'hidden'` 时
  `Input.dispatchMouseEvent` 直接不送达（页面收不到 click，**没有任何报错**），现象就是「点了没反应」。
  所以凡「合成点击 + 假设生效」的流程都必须验证**效果**（URL/状态变了没），不能拿下游症状当失败原因。
  `native_click` 的 `mousePressed` 要带 `buttons: 1`（鼠标键位掩码），否则 pointer 事件里 `e.buttons` 是 0。
- **`get_value` 会自动 `json.loads` 字符串**：JS 返回值是 JSON 字符串时，调用方拿到的是 dict，不要再 `json.loads` 一次。

## 测试方式

```bash
# 确认端口和标签页
cat .cdp_port_boss_chrome
curl http://127.0.0.1:<port>/json
```

或在 Python 里：

```python
from src.core.browser import BrowserManager
bm = BrowserManager.quick_connect("chrome")
print(bm.evaluate("document.title"))
bm.disconnect()
```
