"""Windows 窗口焦点辅助：CDP 的 bringToFront 在部分情况下不生效，用 Win32 兜底。

**前台不等于能点**：窗口被别的窗口挡住时，Chromium 把页面标成
`document.visibilityState === 'hidden'`，CDP 的 `Input.dispatchMouseEvent`
会被直接丢弃（页面收不到 click）——没有任何报错，现象就是「点了没反应」。
所以这里不只是「调一下 SetForegroundWindow」，而是**确认窗口真的到了前台**
（`GetForegroundWindow() == hwnd`），不是就换一种能成的方式再做一次。
"""
import ctypes
import sys
import time

# 平台 -> 窗口标题关键词。切前台只能认自己平台的窗口：多平台并行时抢错窗口，
# 后续坐标点击会落到另一个平台的页面上。未知平台退回 BOSS（旧行为）。
PLATFORM_WINDOW_HINTS = {
    "boss": ("BOSS直聘", "zhipin", "BOSS"),
    "xhs": ("小红书", "xiaohongshu", "RED"),
    "zhaopin": ("智联", "zhaopin"),
}


def window_hints(platform: str | None) -> tuple[str, ...]:
    """平台对应的窗口标题关键词。"""
    name = (platform or "boss").strip().lower()
    return PLATFORM_WINDOW_HINTS.get(name, PLATFORM_WINDOW_HINTS["boss"])


if sys.platform == "win32":
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    SW_MINIMIZE = 6
    SW_RESTORE = 9

    def is_foreground(hwnd) -> bool:
        """窗口是否真的在前台（被挡住/在后台时 Chromium 会把页面标 hidden，点击被丢）。"""
        return _user32.GetForegroundWindow() == hwnd

    def _title(hwnd) -> str:
        n = _user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value

    def focus_chrome_window(hints=("BOSS直聘", "zhipin", "BOSS")) -> bool:
        found = []

        def _cb(hwnd, _lparam):
            if not _user32.IsWindowVisible(hwnd):
                return True
            t = _title(hwnd)
            if not t:
                return True
            low = t.lower()
            if any(h.lower() in low for h in hints):
                found.append(hwnd)
                return False
            return True

        _user32.EnumWindows(_EnumWindowsProc(_cb), 0)
        if not found:
            return False
        hwnd = found[0]

        if is_foreground(hwnd):
            return True

        # 只有最小化时才还原；对最大化窗口调 SW_RESTORE 会把它缩回启动时的尺寸
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, SW_RESTORE)
        _user32.SetForegroundWindow(hwnd)
        if is_foreground(hwnd):
            return True

        # SetForegroundWindow 受「前台锁定」限制：调用方不是前台进程时它会**静默失败**，
        # 窗口还在后面挡着 → 页面 hidden → 点击被丢。绕法是「最小化再还原」：
        # 还原动作本身由系统激活该窗口，实测这是唯一稳定生效的一条。
        _user32.ShowWindow(hwnd, SW_MINIMIZE)
        time.sleep(0.05)
        _user32.ShowWindow(hwnd, SW_RESTORE)
        _user32.SetForegroundWindow(hwnd)
        return is_foreground(hwnd)

else:
    def focus_chrome_window(hints=("BOSS",)) -> bool:
        return False
