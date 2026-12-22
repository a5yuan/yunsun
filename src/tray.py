"""系统托盘（pystray）。

关窗口后的入口都在这里：双击/「打开窗口」把桌面窗口叫回来，
「全部暂停 / 查看并恢复」切换派发开关，「彻底退出」才真正结束进程。
pystray 用独立线程跑，不和 pywebview 抢主线程循环。

托盘提示只放运行状态和待确认数量，**不放联系人、简历、邮件内容**。
"""
from __future__ import annotations

import os
import sys

APP_TITLE = "云隼"


def _find_icon_path() -> str:
    """yunsun.ico 在源码模式位于项目根；打包后若被复制到 _internal 也认。"""
    candidates = []
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
        candidates.append(os.path.join(base, "yunsun.ico"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                                       "yunsun.ico"))
    else:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(project_root, "yunsun.ico"))

    for path in candidates:
        if os.path.exists(path):
            return path
    return ""


def _load_icon_image():
    """优先用 yunsun.ico；打包后图标只嵌在 exe 里时画一个同色系占位图。"""
    from PIL import Image, ImageDraw

    icon_path = _find_icon_path()
    if icon_path:
        return Image.open(icon_path)

    image = Image.new("RGBA", (64, 64), (37, 99, 235, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((6, 6, 58, 58), radius=12, fill=(37, 99, 235, 255))
    draw.text((20, 18), "B", fill=(255, 255, 255, 255))
    return image


class TrayIcon:
    def __init__(
        self,
        on_open,
        on_quit,
        on_pause=None,
        status_provider=None,
        title: str = APP_TITLE,
        on_restart=None,
    ):
        self._on_open = on_open
        self._on_quit = on_quit
        self._on_pause = on_pause
        self._on_restart = on_restart
        self._status_provider = status_provider
        self._title = title
        self._icon = None

    @property
    def started(self) -> bool:
        return self._icon is not None

    # ── 可测试的纯展示逻辑（不依赖 pystray）──────────────────────────────

    def status(self) -> dict:
        """归一化状态；失败按 0 运行 / 0 待确认处理，不抛给托盘线程。"""
        raw = {}
        if self._status_provider is not None:
            try:
                raw = self._status_provider() or {}
            except Exception as exc:  # noqa: BLE001 - 提示信息失败不能拖垮托盘
                print(f"[tray] 读取运行状态失败: {exc}")
        try:
            running = max(0, int(raw.get("running", 0) or 0))
            pending = max(0, int(raw.get("pending", 0) or 0))
        except (TypeError, ValueError):
            running, pending = 0, 0
        return {"running": running, "pending": pending, "paused": bool(raw.get("paused"))}

    def tooltip(self) -> str:
        """只显示运行数 + 待确认数；不含任何联系人 / 简历 / 邮件内容。"""
        status = self.status()
        return f"{self._title} · 运行 {status['running']} · 待确认 {status['pending']}"

    def pause_label(self) -> str:
        return "查看并恢复" if self.status()["paused"] else "全部暂停"

    def menu_labels(self) -> list[str]:
        labels = ["打开工作台", self.pause_label()]
        if self._on_restart is not None:
            labels.append("重启")
        labels.append("彻底退出")
        return labels

    def refresh(self) -> None:
        """状态变化后刷新 tooltip；菜单文字在打开时按 pause_label 重算。"""
        if self._icon is not None:
            try:
                self._icon.title = self.tooltip()
            except Exception:
                pass

    # ── pystray 生命周期 ─────────────────────────────────────────────────

    def start(self) -> bool:
        try:
            import pystray
        except Exception as exc:  # noqa: BLE001 - 没有托盘也要能继续用窗口
            print(f"[tray] pystray 不可用，跳过托盘: {exc}")
            return False

        pause_available = self._on_pause is not None
        try:
            items = [
                pystray.MenuItem("打开工作台", self._handle_open, default=True),
                pystray.MenuItem(
                    lambda item: self.pause_label(),
                    self._handle_pause,
                    enabled=pause_available,
                ),
            ]
            if self._on_restart is not None:
                items.append(pystray.MenuItem("重启", self._handle_restart))
            items.append(pystray.Menu.SEPARATOR)
            items.append(pystray.MenuItem("彻底退出", self._handle_quit))
            menu = pystray.Menu(*items)
            self._icon = pystray.Icon(
                "yunsun", _load_icon_image(), self.tooltip(), menu
            )
            # run_detached：主线程归 pywebview，托盘循环自己起线程
            self._icon.run_detached()
        except Exception as exc:  # noqa: BLE001 - 托盘失败不应拖垮应用
            print(f"[tray] 托盘启动失败: {exc}")
            self._icon = None
            return False

        print("[tray] 托盘已启动")
        return True

    def notify(self, message: str) -> None:
        """气泡提示。失败静默（系统可能禁用了通知）。"""
        if self._icon is None:
            return
        try:
            self._icon.notify(message, self._title)
        except Exception:
            pass

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        if icon is None:
            return
        try:
            icon.stop()
        except Exception:
            pass

    # pystray 菜单回调签名是 (icon, item)，这里不关心参数
    def _handle_open(self, *_args) -> None:
        try:
            self._on_open()
        except Exception as exc:  # noqa: BLE001 - 回调在 pystray 线程里，不能抛
            print(f"[tray] 打开窗口失败: {exc}")

    def _handle_pause(self, *_args) -> None:
        if self._on_pause is None:
            return
        try:
            self._on_pause()
            self.refresh()
        except Exception as exc:  # noqa: BLE001 - 同上
            print(f"[tray] 切换暂停失败: {exc}")

    def _handle_restart(self, *_args) -> None:
        if self._on_restart is None:
            return
        try:
            self._on_restart()
        except Exception as exc:  # noqa: BLE001 - 同上
            print(f"[tray] 重启失败: {exc}")

    def _handle_quit(self, *_args) -> None:
        try:
            self._on_quit()
        except Exception as exc:  # noqa: BLE001 - 同上
            print(f"[tray] 退出失败: {exc}")
