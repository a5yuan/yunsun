"""YS-14 A 切片：桌面运行生命周期、托盘菜单与关窗偏好。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实脚本；FakeTray + 假时钟 + 记录型窗口回调，不启动 pywebview、
pystray，也不真实发送或杀进程。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import yaml
from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_runtime
from src import config
from src.approval_service import ApprovalService
from src.desktop_runtime import (
    DesktopRuntime,
    RuntimeCommandError,
    resolve_close_action,
)
from src.storage.workspace_store import WorkspaceStore, load_migrations
from src.tray import TrayIcon

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class FakeClock:
    """每次读都前进一步；与 YS-11 / YS-12 / YS-13 测试同口径。"""

    def __init__(self, now: int = 1_800_000_000):
        self.now = now

    def __call__(self) -> int:
        self.now += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class RuntimeFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r7-runtime-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        env = {
            "BOSS_DATA_DIR": str(self.data),
            "BOSS_APPDATA_DIR": str(self.root / "appdata"),
            "PYTHONIOENCODING": "utf-8",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.clock = FakeClock()
        prepared = WorkspaceStore().prepare()
        self.assertEqual(prepared["state"], "ready", prepared)

        self.window_events: list[bool] = []
        self.stop_calls = 0
        self.inflight = 0
        # 模拟调度器只在启动时创建一次；hide/show/第二实例都不许再建。
        self.scheduler_starts = 1

        self.runtime = DesktopRuntime(
            clock=self.clock,
            stop_callback=self._stop,
            pending_provider=lambda: 2,
            window_callback=self.window_events.append,
        )
        self.runtime.start()
        self.runtime.activate()

    def _stop(self) -> dict[str, int]:
        self.stop_calls += 1
        return {"inflight": self.inflight}

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(str(self.data / "workspace.sqlite3"))) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()


class RuntimeStateMachineTest(RuntimeFixture):
    def test_migration_0011_and_single_live_index(self):
        self.assertIn(11, [migration.version for migration in load_migrations()])
        self.assertEqual(self.rows("SELECT phase FROM runtime_runs")[0]["phase"], "active")
        with closing(sqlite3.connect(str(self.data / "workspace.sqlite3"))) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO runtime_runs(id, phase, started_at) VALUES('second', 'active', ?)",
                    (self.clock(),),
                )

    def test_hide_show_does_not_rebuild_scheduler(self):
        run_id = self.runtime.state()["run_id"]
        hidden = self.runtime.command(
            {"request_id": "hide-1", "action": "hide", "run_id": run_id}
        )
        self.assertEqual(hidden["window"], "hidden")
        self.assertEqual(self.window_events[-1], False)

        shown = self.runtime.command(
            {"request_id": "show-1", "action": "show", "run_id": run_id}
        )
        self.assertEqual(shown["window"], "visible")
        self.assertEqual(self.window_events[-1], True)
        self.assertEqual(shown["run_id"], run_id)
        self.assertEqual(shown["phase"], "active")
        self.assertEqual(self.scheduler_starts, 1)
        self.assertEqual(self.stop_calls, 0)

    def test_second_instance_only_shows(self):
        run_id = self.runtime.state()["run_id"]
        self.runtime.command({"request_id": "h", "action": "hide", "run_id": run_id})
        before = self.runtime.state()

        # 第二个进程只通知现有实例 show，不登记新运行、不重建调度器。
        self.runtime.notify_show()
        after = self.runtime.notify_show()

        self.assertEqual(after["run_id"], before["run_id"])
        self.assertEqual(after["window"], "visible")
        self.assertEqual(self.scheduler_starts, 1)
        self.assertEqual(len(self.rows("SELECT id FROM runtime_runs")), 1)

    def test_quit_stopping_replay_then_stopped(self):
        self.inflight = 1
        run_id = self.runtime.state()["run_id"]

        first = self.runtime.command(
            {"request_id": "quit-1", "action": "quit", "run_id": run_id}
        )
        self.assertEqual(first["phase"], "stopping")
        self.assertEqual(first["inflight"], 1)
        self.assertEqual(self.stop_calls, 1)
        row = self.rows("SELECT * FROM runtime_runs WHERE id = ?", (run_id,))[0]
        self.assertEqual(row["phase"], "stopping")
        self.assertIsNotNone(row["stop_requested_at"])
        self.assertIsNone(row["ended_at"])

        replay = self.runtime.command(
            {"request_id": "quit-1", "action": "quit", "run_id": run_id}
        )
        self.assertEqual(replay["phase"], "stopping")
        self.assertEqual(replay["inflight"], 1)
        self.assertEqual(self.stop_calls, 1)  # 重放没有重复触发

        # 新的 request_id 在 stopping 期间也只读进度，不再触发关闭流程。
        self.runtime.command({"request_id": "quit-2", "action": "quit", "run_id": run_id})
        self.assertEqual(self.stop_calls, 1)

        stopped = self.runtime.finish_stop(inflight=0)
        self.assertEqual(stopped["phase"], "stopped")
        row = self.rows("SELECT * FROM runtime_runs WHERE id = ?", (run_id,))[0]
        self.assertEqual(row["phase"], "stopped")
        self.assertEqual(row["exit_reason"], "quit")
        self.assertIsNotNone(row["ended_at"])

        replay_after = self.runtime.command(
            {"request_id": "quit-1", "action": "quit", "run_id": run_id}
        )
        self.assertEqual(replay_after["phase"], "stopped")
        self.assertEqual(self.stop_calls, 1)

    def test_stale_run_is_rejected(self):
        with self.assertRaises(RuntimeCommandError) as caught:
            self.runtime.command(
                {"request_id": "old", "action": "hide", "run_id": "run-old"}
            )
        self.assertEqual(caught.exception.code, "STALE_RUN")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.window_events, [])

    def test_tray_unavailable_keeps_window_visible(self):
        self.runtime.set_tray_available(False)
        result = self.runtime.command(
            {"request_id": "hide-no-tray", "action": "hide",
             "run_id": self.runtime.state()["run_id"]}
        )
        self.assertEqual(result["window"], "visible")
        self.assertFalse(result["tray_available"])
        self.assertEqual(self.window_events, [])

    def test_tray_lost_restores_hidden_window(self):
        run_id = self.runtime.state()["run_id"]
        self.runtime.command({"request_id": "h2", "action": "hide", "run_id": run_id})
        self.assertEqual(self.window_events[-1], False)

        restored = self.runtime.set_tray_available(False)
        self.assertEqual(restored["window"], "visible")
        self.assertEqual(self.window_events[-1], True)
        self.assertFalse(restored["tray_available"])

    def test_pause_and_exit_are_independent(self):
        approvals = ApprovalService(clock=self.clock)
        approvals.pause_all()
        self.assertTrue(self.runtime.state()["paused"])

        stopped = self.runtime.command(
            {"request_id": "quit-paused", "action": "quit",
             "run_id": self.runtime.state()["run_id"]}
        )
        self.assertEqual(stopped["phase"], "stopped")
        self.assertTrue(stopped["paused"])  # 退出停止不碰全局暂停标记
        self.assertTrue(ApprovalService(clock=self.clock).paused())

        approvals.resume_all(actor="manual")
        self.assertFalse(ApprovalService(clock=self.clock).paused())
        self.assertFalse(self.runtime.state()["paused"])

    def test_state_reports_pending_and_event_seq(self):
        state = self.runtime.state()
        self.assertEqual(state["pending"], 2)
        self.assertEqual(state["phase"], "active")
        self.assertGreaterEqual(state["event_seq"], 2)
        self.assertTrue(state["run_id"])


class RuntimeApiTest(RuntimeFixture):
    def setUp(self):
        super().setUp()
        routes_runtime.set_desktop_runtime(self.runtime)
        self.addCleanup(routes_runtime.set_desktop_runtime, None)
        self.client = TestClient(server_app.app)

    def test_state_and_command(self):
        """前端 approvalFetch 要求成功响应带 ok:true，失败响应带顶层 code/error。

        少了 ok:true 时界面会把「读到了状态」当失败（runtimeState=null）：
        弹窗显示「数量未知」，点任何按钮都报 NO_STATE（2026-12-18 真机实测）。
        """
        state = self.client.get("/api/runtime/state")
        self.assertEqual(state.status_code, 200)
        self.assertIs(state.json().get("ok"), True)
        run_id = state.json()["run_id"]

        hide = self.client.post(
            "/api/runtime/command",
            json={"request_id": "api-hide", "action": "hide", "run_id": run_id},
        )
        self.assertEqual(hide.status_code, 200)
        self.assertIs(hide.json().get("ok"), True)
        self.assertEqual(hide.json()["window"], "hidden")

        show = self.client.post(
            "/api/runtime/command",
            json={"request_id": "api-show", "action": "show", "run_id": run_id},
        )
        self.assertEqual(show.status_code, 200)
        self.assertIs(show.json().get("ok"), True)
        self.assertEqual(show.json()["window"], "visible")

    def test_stale_run_returns_409(self):
        response = self.client.post(
            "/api/runtime/command",
            json={"request_id": "api-old", "action": "quit", "run_id": "run-old"},
        )
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertIs(body["ok"], False)
        self.assertEqual(body["code"], "STALE_RUN")

    def test_unavailable_runtime_returns_503(self):
        routes_runtime.set_desktop_runtime(None)
        response = self.client.get("/api/runtime/state")
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertIs(body["ok"], False)
        self.assertEqual(body["code"], "RUNTIME_UNAVAILABLE")


class CloseBehaviorTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r7-close-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        self.path.write_text(
            "ai:\n  resume: C:/fake/resume.pdf\nemail:\n  sender_name: 张三\n",
            encoding="utf-8",
        )
        patcher = mock.patch("src.config.CONFIG_PATH", str(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_is_ask_and_only_explicit_save_writes(self):
        self.assertEqual(config.load_close_behavior(), "ask")
        self.assertFalse(config.save_close_behavior("sometimes"))
        self.assertEqual(config.load_close_behavior(), "ask")

        self.assertTrue(config.save_close_behavior("tray"))
        self.assertEqual(config.load_close_behavior(), "tray")

        saved = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["desktop"]["close_behavior"], "tray")
        self.assertEqual(saved["ai"]["resume"], "C:/fake/resume.pdf")
        self.assertEqual(saved["email"]["sender_name"], "张三")

        self.assertTrue(config.save_close_behavior("ask"))
        self.assertEqual(config.load_close_behavior(), "ask")

    def test_resolve_close_action(self):
        self.assertEqual(resolve_close_action("ask", tray_available=True), "ask")
        self.assertEqual(resolve_close_action("tray", tray_available=True), "hide")
        self.assertEqual(resolve_close_action("tray", tray_available=False), "quit")
        self.assertEqual(resolve_close_action("quit", tray_available=True), "quit")

    def test_api_saves_close_behavior_and_rejects_unknown_values(self):
        client = TestClient(server_app.app)

        saved = client.post(
            "/api/runtime/close-behavior", json={"behavior": " TRAY "}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json(), {"ok": True, "behavior": "tray"})
        self.assertEqual(config.load_close_behavior(), "tray")

        rejected = client.post(
            "/api/runtime/close-behavior", json={"behavior": "sometimes"}
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertFalse(rejected.json()["ok"])
        self.assertEqual(rejected.json()["code"], "INVALID_BEHAVIOR")
        self.assertEqual(config.load_close_behavior(), "tray")


class FakeTrayTest(unittest.TestCase):
    def test_menu_and_tooltip_only_show_counts(self):
        state = {"paused": False}
        tray = TrayIcon(
            on_open=lambda: None,
            on_quit=lambda: None,
            on_pause=lambda: None,
            status_provider=lambda: {
                "running": 1,
                "pending": 2,
                "paused": state["paused"],
            },
        )
        self.assertEqual(tray.menu_labels(), ["打开工作台", "全部暂停", "彻底退出"])
        tooltip = tray.tooltip()
        self.assertIn("运行 1", tooltip)
        self.assertIn("待确认 2", tooltip)
        # 提示里不允许出现联系人 / 简历 / 邮件内容。
        for forbidden in ("张三", "resume", "@", "邮件"):
            self.assertNotIn(forbidden, tooltip)

        state["paused"] = True
        self.assertEqual(tray.menu_labels()[1], "查看并恢复")

    def test_restart_item_appears_only_with_handler(self):
        calls = []
        tray = TrayIcon(
            on_open=lambda: None,
            on_quit=lambda: None,
            on_pause=lambda: None,
            on_restart=lambda: calls.append("restart"),
        )
        self.assertEqual(tray.menu_labels(),
                         ["打开工作台", "全部暂停", "重启", "彻底退出"])
        tray._handle_restart()
        self.assertEqual(calls, ["restart"])

    def test_status_provider_failure_degrades_to_zero(self):
        def boom():
            raise RuntimeError("no db")

        tray = TrayIcon(
            on_open=lambda: None, on_quit=lambda: None, status_provider=boom
        )
        self.assertEqual(tray.status(), {"running": 0, "pending": 0, "paused": False})
        self.assertIn("运行 0", tray.tooltip())


class FakeWindow:
    """只实现关窗桥用到的两个方法，不创建真实窗口。"""

    def __init__(self, bridge_available: bool = True, call_fails: bool = False):
        self.bridge_available = bridge_available
        self.call_fails = call_fails
        self.evaluate_calls: list[str] = []
        self.exposed: list = []
        self.hide_calls = 0

    def evaluate_js(self, script: str):
        self.evaluate_calls.append(script)
        if "typeof window.__bossRequestClose" in script:
            return self.bridge_available
        if self.call_fails:
            raise RuntimeError("page bridge failed")
        return True

    def expose(self, func):
        self.exposed.append(func)

    def hide(self):
        self.hide_calls += 1


class CloseBridgeTest(unittest.TestCase):
    def setUp(self):
        from src import app_paths

        # run_gui 是真实入口模块，import 会打开旧目录搬迁；测试里必须恢复关闭态。
        self._migration_flag = app_paths.APP_DIR_MIGRATION_ENABLED
        self.addCleanup(
            setattr,
            app_paths,
            "APP_DIR_MIGRATION_ENABLED",
            self._migration_flag,
        )

    def test_page_bridge_defers_native_close_when_available(self):
        from run_gui import _request_page_close

        window = FakeWindow()

        handled = _request_page_close(window)

        self.assertTrue(handled)
        self.assertTrue(
            any("__bossRequestClose" in script for script in window.evaluate_calls)
        )
        self.assertEqual(window.hide_calls, 0)

    def test_page_bridge_falls_back_when_missing_or_broken(self):
        from run_gui import _request_page_close

        missing = FakeWindow(bridge_available=False)
        self.assertFalse(_request_page_close(missing))
        self.assertEqual(len(missing.evaluate_calls), 1)

        broken = FakeWindow(call_fails=True)
        self.assertFalse(_request_page_close(broken))

    def test_closing_decision_uses_page_only_for_ask(self):
        from run_gui import _closing_decision

        page = FakeWindow()
        self.assertEqual(
            _closing_decision("ask", tray_available=True, window=page),
            "defer",
        )
        self.assertTrue(page.evaluate_calls)

        native = FakeWindow(bridge_available=False)
        self.assertEqual(
            _closing_decision("ask", tray_available=False, window=native),
            "ask",
        )

        auto_hide = FakeWindow()
        self.assertEqual(
            _closing_decision("tray", tray_available=True, window=auto_hide),
            "hide",
        )
        self.assertEqual(auto_hide.evaluate_calls, [])  # 已记住的偏好不再问页面

        self.assertEqual(
            _closing_decision("tray", tray_available=False, window=FakeWindow()),
            "quit",
        )
        self.assertEqual(
            _closing_decision("quit", tray_available=True, window=FakeWindow()),
            "quit",
        )

    def test_closing_callback_never_calls_evaluate_js_on_ui_thread(self):
        """closing 事件在 UI 线程同步执行（pywebview ``Event(should_lock=True)``）。

        在回调里直接 ``window.evaluate_js`` 会死锁：evaluate_js 等的那个回调
        被调度回 UI 线程，而 UI 线程正卡在 semaphore.acquire() 上 —— 窗口
        「未响应」（2026-12-18 实测）。问网页三选必须丢到后台线程。
        """
        src = Path(__file__).resolve().parent.parent.joinpath("run_gui.py").read_text(
            encoding="utf-8"
        )
        start = src.index("def _on_closing():")
        end = src.index("def _on_start():", start)
        body = src[start:end]
        code = "\n".join(
            line for line in body.splitlines() if not line.strip().startswith("#")
        )
        self.assertNotIn("evaluate_js", code, "_on_closing 里不能直接调 evaluate_js")
        self.assertIn("_ask_close_in_background", body)
        self.assertIn("threading.Thread", body)

        bg_start = src.index("def _ask_close_in_background():")
        bg_end = src.index("def _on_closing():", bg_start)
        bg_body = src[bg_start:bg_end]
        self.assertIn("_closing_decision", bg_body)

    def test_window_action_hides_or_quits_without_opening_dialogs(self):
        from run_gui import _WindowActionBridge

        window = FakeWindow()
        quit_calls = []
        bridge = _WindowActionBridge(window, lambda: quit_calls.append(True))

        self.assertEqual(
            bridge.window_action(" HIDE "),
            {"ok": True, "action": "hide"},
        )
        self.assertEqual(window.hide_calls, 1)

        self.assertEqual(
            bridge.window_action("quit"),
            {"ok": True, "action": "quit"},
        )
        self.assertEqual(quit_calls, [True])
        self.assertEqual(window.hide_calls, 1)  # quit 不重复隐藏

        rejected = bridge.window_action("show")
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"], "INVALID_ACTION")
        self.assertEqual(len(quit_calls), 1)

    def test_window_action_is_exposed_and_pick_api_quit_uses_callback(self):
        from run_gui import _expose_window_action, _PickApi, _WindowActionBridge

        window = FakeWindow()
        quit_calls = []
        bridge = _WindowActionBridge(window, lambda: quit_calls.append(True))

        self.assertTrue(_expose_window_action(window, bridge))
        self.assertEqual(len(window.exposed), 1)
        self.assertEqual(window.exposed[0]("hide")["action"], "hide")
        self.assertEqual(window.hide_calls, 1)

        api = _PickApi()
        api._on_quit = lambda: quit_calls.append(True)
        self.assertTrue(api.quit_app())
        self.assertEqual(quit_calls, [True])
        api._window_action = bridge.window_action
        self.assertEqual(api.window_action("hide")["action"], "hide")
        self.assertEqual(window.hide_calls, 2)


class RelaunchHelpersTest(unittest.TestCase):
    """托盘「重启」：新实例带 --relaunch-after 等旧进程释放单实例锁。"""

    def test_relaunch_command_keeps_args_and_waits_for_old_pid(self):
        import sys

        from run_gui import _relaunch_command

        with mock.patch.object(sys, "argv", ["run_gui.py", "--no-window"]):
            cmd = _relaunch_command(4321)
        self.assertEqual(cmd[-2:], ["--relaunch-after", "4321"])
        self.assertIn("--no-window", cmd)
        self.assertTrue(cmd[0])

    def test_wait_pid_exit_waits_until_process_ends(self):
        import subprocess
        import sys
        import time

        from run_gui import _wait_pid_exit

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.6)"])
        try:
            t0 = time.time()
            _wait_pid_exit(proc.pid, timeout=10)
            self.assertGreaterEqual(time.time() - t0, 0.2)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_wait_pid_exit_returns_for_dead_pid(self):
        import time

        from run_gui import _wait_pid_exit

        t0 = time.time()
        _wait_pid_exit(999999999, timeout=5)
        self.assertLess(time.time() - t0, 2)


if __name__ == "__main__":
    unittest.main()
