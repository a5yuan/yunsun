"""切前台按平台走：多平台并行时不能抢错窗口。

判据：
- ``bring_to_front`` 传给 ``focus_chrome_window`` 的 hints 随平台变化；
- 平台从显式参数或 ``config["platform"]`` 取，取不到时退回 BOSS；
- 找不到匹配窗口时返回 False 且不调用任何「抢窗口」动作（不乱抢）。
"""
import sys
import unittest
from unittest import mock

from src.core.browser import BrowserManager
from src.utils import window


class TestHintsFollowPlatform(unittest.TestCase):
    def _call(self, platform, config=None):
        bm = BrowserManager(config=config or {})
        bm.send_cdp = mock.Mock()
        with mock.patch("src.utils.window.focus_chrome_window",
                        return_value=True) as focus:
            bm.bring_to_front(platform)
        return focus.call_args.args[0]

    def test_explicit_platform_selects_its_hints(self):
        self.assertEqual(self._call("boss"), ("BOSS直聘", "zhipin", "BOSS"))
        self.assertEqual(self._call("xhs"), ("小红书", "xiaohongshu", "RED"))
        self.assertEqual(self._call("zhaopin"), ("智联", "zhaopin"))

    def test_config_platform_used_when_arg_missing(self):
        """适配器调用不带参，平台从 BrowserManager 的 config 里取。"""
        self.assertEqual(
            self._call(None, {"platform": "xhs"}),
            ("小红书", "xiaohongshu", "RED"),
        )

    def test_unknown_or_missing_platform_falls_back_to_boss(self):
        self.assertEqual(self._call(None), ("BOSS直聘", "zhipin", "BOSS"))
        self.assertEqual(self._call("mystery"), ("BOSS直聘", "zhipin", "BOSS"))


@unittest.skipUnless(sys.platform == "win32", "Win32 窗口枚举只在 Windows 上跑")
class TestNoRandomGrab(unittest.TestCase):
    """没有匹配窗口时不能抢任何一个：抢错窗口会让坐标点击落到别的平台。"""

    OTHER = 999   # 「当前在前台的是别的窗口」

    def _fake_user32(self, titles, *, set_foreground_works=True, foreground=None):
        """假 user32：``set_foreground_works=False`` 模拟 Windows 的前台锁定
        （SetForegroundWindow 静默失败，窗口还在后面 → 页面 hidden）。"""
        user32 = mock.Mock()
        user32.IsWindowVisible.return_value = True
        user32.IsIconic.return_value = False
        windows = {100 + i: t for i, t in enumerate(titles)}
        fg = {"hwnd": self.OTHER if foreground is None else foreground}

        def enum_windows(cb, lparam):
            for hwnd in windows:
                if not cb(hwnd, lparam):
                    break
            return True

        user32.EnumWindows.side_effect = enum_windows
        user32.GetWindowTextLengthW.side_effect = lambda hwnd: len(windows[hwnd])
        user32.GetWindowTextW.side_effect = (
            lambda hwnd, buf, n: setattr(buf, "value", windows[hwnd]))
        user32.GetForegroundWindow.side_effect = lambda: fg["hwnd"]

        if set_foreground_works:
            def set_fg(hwnd):
                # 仅当窗口没被最小化时 SetForegroundWindow 才生效（还原之后才成）
                if not user32.IsIconic(hwnd):
                    fg["hwnd"] = hwnd
                return True

            user32.SetForegroundWindow.side_effect = set_fg
        else:
            user32.SetForegroundWindow.side_effect = lambda hwnd: False
        return user32

    def _focus(self, user32, platform="xhs"):
        with mock.patch.object(window, "_user32", user32):
            return window.focus_chrome_window(window.window_hints(platform))

    def test_no_matching_window_returns_false_and_does_not_focus(self):
        user32 = self._fake_user32(["BOSS直聘 - Google Chrome", "微信"])
        self.assertFalse(self._focus(user32))
        user32.SetForegroundWindow.assert_not_called()
        user32.ShowWindow.assert_not_called()

    def test_matching_window_is_focused(self):
        user32 = self._fake_user32(["BOSS直聘 - Google Chrome", "小红书 - Google Chrome"])
        self.assertTrue(self._focus(user32))
        user32.SetForegroundWindow.assert_called_once_with(101)
        # 一次就成了，不需要再折腾窗口（不最小化、不还原）
        user32.ShowWindow.assert_not_called()

    def test_already_foreground_returns_true_without_any_call(self):
        user32 = self._fake_user32(["小红书 - Google Chrome"], foreground=100)
        self.assertTrue(self._focus(user32))
        user32.SetForegroundWindow.assert_not_called()
        user32.ShowWindow.assert_not_called()

    def test_falls_back_to_minimize_restore_when_setforeground_is_blocked(self):
        """前台锁定下 SetForegroundWindow 静默失败：必须靠「最小化→还原」把窗口
        真正激活，否则页面还是 hidden、坐标点击会被浏览器丢掉。"""
        user32 = self._fake_user32(
            ["BOSS直聘 - Google Chrome", "小红书 - Google Chrome"],
            set_foreground_works=False,
        )
        # 模拟：只有 ShowWindow(SW_RESTORE) 真的把它还原后，SetForegroundWindow 才生效
        restored = {"hwnd": None}

        def show_window(hwnd, cmd):
            if cmd == window.SW_RESTORE:
                restored["hwnd"] = hwnd
                user32.IsIconic.return_value = False
                fg["hwnd"] = hwnd   # 还原动作让系统激活该窗口（实测如此）
            elif cmd == window.SW_MINIMIZE:
                user32.IsIconic.return_value = True
            return True

        fg = {"hwnd": self.OTHER}
        user32.GetForegroundWindow.side_effect = lambda: fg["hwnd"]
        user32.ShowWindow.side_effect = show_window

        self.assertTrue(self._focus(user32))
        cmds = [c.args[1] for c in user32.ShowWindow.call_args_list]
        self.assertEqual(cmds, [window.SW_MINIMIZE, window.SW_RESTORE])

    def test_returns_false_when_window_can_not_be_activated(self):
        """怎么都到不了前台时返回 False，调用方才能知道「这时的点击靠不住」。"""
        user32 = self._fake_user32(["BOSS直聘 - Google Chrome"], set_foreground_works=False)
        user32.GetForegroundWindow.return_value = self.OTHER
        self.assertFalse(self._focus(user32, "boss"))


if __name__ == "__main__":
    unittest.main()
