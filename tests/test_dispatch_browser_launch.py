"""填充开始前浏览器不见了：要自己按登录态重新拉起，而不是整批报「没有可连接的浏览器」。

背景（2026-12-30 10:02）：09:59 采集完、10:02 开始填充时 BOSS 浏览器（端口 54348）
已经没了，dispatch 只会去连现成端口 → 36 条一条没填就整批失败。
"""
import unittest
from unittest import mock

from src.ai import dispatch as d

PAGE = {"type": "page", "url": "https://www.zhipin.com/web/geek/job",
        "webSocketDebuggerUrl": "ws://127.0.0.1:54321/devtools/page/1"}


def _fake_bm(launch_ok=True, pages=None):
    bm = mock.Mock()
    bm.port = 54321
    bm.launch.return_value = launch_ok
    bm.list_pages.return_value = [PAGE] if pages is None else pages
    bm.connect_ws.return_value = True
    return bm


class TestOpenBrowserRelaunch(unittest.TestCase):
    def test_launches_when_no_browser_on_any_port(self):
        bm = _fake_bm()
        logs = []
        with mock.patch.object(d, "_connect_one",
                               side_effect=d._NoBrowserError("没有可连接的 edge")), \
                mock.patch.object(d, "BrowserManager", return_value=bm), \
                mock.patch.object(d, "get_config", return_value={}):
            out = d.open_browser("edge", "boss", log=logs.append)
        self.assertIs(out, bm)
        bm.launch.assert_called_once()
        bm.connect_ws.assert_called_once_with(PAGE["webSocketDebuggerUrl"])
        self.assertTrue(any("重新启动" in line for line in logs),
                        "要让用户知道浏览器是被重新拉起来的")

    def test_existing_browser_without_target_page_does_not_launch(self):
        """浏览器在、只是没有 zhipin 页面：不能在人家旁边再开一个实例。"""
        with mock.patch.object(d, "_connect_one",
                               side_effect=d.DispatchError("edge 里没有 zhipin.com 页面")), \
                mock.patch.object(d, "BrowserManager") as bm_cls:
            with self.assertRaises(d.DispatchError) as ctx:
                d.open_browser("edge", "boss", log=lambda _m: None)
        self.assertIn("没有可连接的浏览器", str(ctx.exception))
        bm_cls.assert_not_called()

    def test_launch_failure_reports_start_error(self):
        bm = _fake_bm(launch_ok=False)
        with mock.patch.object(d, "_connect_one",
                               side_effect=d._NoBrowserError("没有可连接的 edge")), \
                mock.patch.object(d, "BrowserManager", return_value=bm), \
                mock.patch.object(d, "get_config", return_value={}):
            with self.assertRaises(d.DispatchError) as ctx:
                d.open_browser("edge", "boss", log=lambda _m: None)
        self.assertIn("启动失败", str(ctx.exception))
        bm.connect_ws.assert_not_called()

    def test_launched_browser_without_platform_page_reports_it(self):
        bm = _fake_bm(pages=[])
        ticks = iter(range(0, 10000))
        with mock.patch.object(d, "_connect_one",
                               side_effect=d._NoBrowserError("没有可连接的 edge")), \
                mock.patch.object(d, "BrowserManager", return_value=bm) as bm_cls, \
                mock.patch.object(d, "get_config", return_value={}), \
                mock.patch.object(d.time, "sleep"), \
                mock.patch.object(d.time, "time", side_effect=lambda: next(ticks)):
            with self.assertRaises(d.DispatchError) as ctx:
                d.open_browser("edge", "boss", log=lambda _m: None)
        self.assertIn("没出现 zhipin.com 页面", str(ctx.exception))
        self.assertEqual(bm.launch.call_count, 2, "edge / chrome 各试一次")
        bm.connect_ws.assert_not_called()
        self.assertEqual(bm_cls.call_count, 2)

    def test_connect_success_never_launches(self):
        live = _fake_bm()
        with mock.patch.object(d, "_connect_one", return_value=live), \
                mock.patch.object(d, "BrowserManager") as bm_cls:
            out = d.open_browser("edge", "boss", log=lambda _m: None)
        self.assertIs(out, live)
        bm_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
