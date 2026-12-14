"""YS-05：平台占用登记与采集 / 独立填充互斥。

行为断言，不绑具体实现：

- 同平台第二次启动被拒，跨平台两路都能受理；
- 采集与独立填充双向抢占都拦，且只拦同平台；
- 启动失败立即释放，运行异常退出后释放，旧清理不删新登记；
- 参数在任务启动时取快照，之后改别的平台 / 全局状态不影响运行中的任务。
"""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from server import app as server_app
from server.session import Session
from src.occupancy import Occupancy


# ── 服务层桩：不碰浏览器、不联网 ───────────────────────────────────────────

class _NullTracer:
    def start_scope(self, *_args, **_kwargs):
        pass

    def end_scope(self, *_args, **_kwargs):
        pass

    def entry(self, *_args, **_kwargs):
        pass

    def internal(self, *_args, **_kwargs):
        pass

    def span(self, *args, **kwargs):
        fn = kwargs.get("fn")
        if fn is None and len(args) >= 4:
            fn = args[3]
        return fn()


class _BlockingRunner:
    """替换 ``run_collection``：只发状态、等 stop，指定平台直接抛异常。"""

    def __init__(self, fail_sites=()):
        self.fail_sites = set(fail_sites)
        self.started: dict[str, threading.Event] = {}
        self.release = threading.Event()
        self.calls: dict[str, dict] = {}

    def __call__(self, **kwargs):
        site = kwargs.get("site") or "boss"
        self.calls[site] = dict(kwargs)
        ctrl = kwargs["controller"]
        if site in self.fail_sites:
            raise RuntimeError(f"模拟 {site} 启动失败")
        ctrl.status("running")
        self.started.setdefault(site, threading.Event()).set()
        while not self.release.is_set() and not ctrl.should_stop():
            time.sleep(0.01)
        ctrl.status("stopped")
        return {"json": None}


class _ApiCase(unittest.TestCase):
    """独立 Session + 独立登记表 + 服务层桩，绝不启动真实采集。"""

    def setUp(self):
        self.session = Session()
        self.occupancy = Occupancy()
        self.runner = _BlockingRunner(fail_sites=self.FAIL_SITES)

        for owner, name, value in (
            (server_app, "session", self.session),
            (server_app, "_occupancy", self.occupancy),
            (server_app, "tracer", _NullTracer()),
        ):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        import server.session as session_module
        import server.tracer as tracer_module
        for owner, name, value in (
            (session_module, "run_collection", self.runner),
            (session_module, "ai_after_collect", mock.Mock()),
            (session_module, "tracer", _NullTracer()),
            (tracer_module, "tracer", _NullTracer()),
        ):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.task_ids: list[str] = []

    FAIL_SITES: tuple[str, ...] = ()

    def tearDown(self):
        # 先让桩任务看到 stop，再放开屏障，最后 join，确保占用有机会释放。
        for task_id in self.task_ids:
            try:
                self.session.stop(task_id)
            except Exception:  # noqa: BLE001
                pass
        self.runner.release.set()
        threads = [task.get("thread") for task in self.session.tasks.values()]
        for thread in threads:
            if thread is not None:
                thread.join(3)
        self.occupancy.clear()

    def _start(self, site: str, **kwargs) -> dict:
        count = kwargs.pop("count", 1)
        result = server_app.api_start(
            server_app.StartParams(site=site, count=count, **kwargs))
        if result.get("ok"):
            self.task_ids.append(result["task_id"])
        return result

    @staticmethod
    def _wait(predicate, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()


class TestCollectorOccupancy(_ApiCase):
    def test_same_platform_second_start_rejected_but_other_platform_accepted(self):
        boss = self._start("boss")
        self.assertTrue(boss["ok"], boss)
        self.assertTrue(self.runner.started["boss"].wait(2))

        again = self._start("boss")
        self.assertFalse(again["ok"])
        self.assertIn("采集", again["error"])

        xhs = self._start("xhs")
        self.assertTrue(xhs["ok"], xhs)
        self.assertTrue(self.runner.started["xhs"].wait(2))
        # 两条都在跑：占用是按平台的，不是全局一把锁。
        self.assertTrue(self.session.running_for("boss"))
        self.assertTrue(self.session.running_for("xhs"))

    def test_start_failure_releases_immediately(self):
        with mock.patch.object(self.session, "start",
                               side_effect=RuntimeError("线程启动失败")):
            failed = self._start("boss")
        self.assertFalse(failed["ok"])
        self.assertIsNone(self.occupancy.holder("boss"))

        retry = self._start("boss")
        self.assertTrue(retry["ok"], retry)

    def test_runtime_exception_releases_after_cleanup(self):
        self.runner.fail_sites = {"zhaopin"}
        failed = self._start("zhaopin")
        self.assertTrue(failed["ok"])
        # 线程异常退出 -> Session 移入终态 -> 观察线程释放占用。
        self.assertTrue(self._wait(lambda: self.occupancy.holder("zhaopin") is None))
        retry = self._start("zhaopin")
        self.assertTrue(retry["ok"], retry)

    def test_collector_reads_its_own_params_snapshot(self):
        boss = self._start("boss", browser_type="chrome", count=3)
        xhs = self._start("xhs", browser_type="edge", count=7)
        self.assertEqual(self.session.params(boss["task_id"])["count"], 3)
        self.assertEqual(self.session.params(xhs["task_id"])["count"], 7)
        self.assertEqual(self.session.params(boss["task_id"])["browser_type"], "chrome")
        self.assertEqual(self.session.params(xhs["task_id"])["browser_type"], "edge")


class TestFillOccupancy(_ApiCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = self.tmp.name
        self.addCleanup(server_app._ai_fills.clear)
        self.addCleanup(server_app._latest_fill_ids.clear)
        server_app._ai_fills.clear()
        server_app._latest_fill_ids.clear()

    def _write_plan(self, platform: str) -> None:
        directory = os.path.join(self.out, platform)
        os.makedirs(directory, exist_ok=True)
        plan = {"summary": {}, "items": [{
            "encrypt_job_id": "e1", "security_id": "", "title": "测试岗位",
            "greeting": "您好", "status": "planned", "dispatch": "todo",
        }]}
        with open(os.path.join(directory, "ai_plan_demo.json"), "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False)

    def _patch_fill_deps(self, dispatch_fn):
        def fake_config(browser_type="chrome", platform=None):
            return {"output_dir": os.path.join(self.out, platform or "boss")}

        patches = [
            mock.patch.object(server_app, "get_config", side_effect=fake_config),
            mock.patch.object(server_app, "get_runtime",
                              return_value=mock.Mock(tracker=mock.Mock())),
            mock.patch("src.ai.dispatch.dispatch", side_effect=dispatch_fn),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _quick_dispatch(items, **kwargs):
        return {"ok": 0, "failed": 0, "skipped": 0, "total": len(items), "outcomes": []}

    def _wait_fill(self, task_id: str) -> dict:
        self.assertTrue(self._wait(
            lambda: (server_app._fill_state(task_id) or {}).get("finished")))
        return server_app._fill_state(task_id) or {}

    def test_collect_and_fill_block_each_other_on_same_platform(self):
        self._write_plan("boss")
        self._patch_fill_deps(self._quick_dispatch)
        boss = self._start("boss")
        self.assertTrue(boss["ok"])
        self.assertTrue(self.runner.started["boss"].wait(2))

        replay = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="boss"))
        self.assertFalse(replay["ok"])
        self.assertIn("采集", replay["error"])
        self.assertIsNotNone(self.occupancy.holder("boss"))

        # 停掉采集，等线程退出释放占用后填充才能进。
        self.session.stop(boss["task_id"])
        self.assertTrue(self._wait(lambda: self.occupancy.holder("boss") is None))
        fill = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="boss"))
        self.assertTrue(fill["ok"], fill)
        self._wait_fill(fill["task_id"])
        self.assertTrue(self._wait(lambda: self.occupancy.holder("boss") is None))

        # 填充结束后采集又能进。
        again = self._start("boss")
        self.assertTrue(again["ok"], again)

    def test_running_fill_blocks_same_platform_collect_but_not_other_platform(self):
        self._write_plan("boss")
        self._write_plan("xhs")
        gate = threading.Event()
        entered = threading.Event()

        def blocking_dispatch(items, **kwargs):
            entered.set()
            gate.wait(5)
            return {"ok": 0, "failed": 0, "skipped": 0,
                    "total": len(items), "outcomes": []}

        self._patch_fill_deps(blocking_dispatch)
        fill = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="boss"))
        self.assertTrue(fill["ok"], fill)
        self.assertTrue(entered.wait(2))

        blocked = self._start("boss")
        self.assertFalse(blocked["ok"])
        self.assertIn("填充", blocked["error"])

        # 跨平台不受影响：BOSS 在填，小红书照常采集。
        other = self._start("xhs")
        self.assertTrue(other["ok"], other)

        # 同一平台的独立填充也不能叠第二个。
        second_fill = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="boss"))
        self.assertFalse(second_fill["ok"])
        self.assertIn("填充", second_fill["error"])

        gate.set()
        self._wait_fill(fill["task_id"])

    def test_fill_snapshots_browser_type_at_request_time(self):
        self._write_plan("boss")
        captured: list[str] = []

        def cap_dispatch(items, **kwargs):
            captured.append(kwargs.get("browser_type"))
            return {"ok": 0, "failed": 0, "skipped": 0,
                    "total": len(items), "outcomes": []}

        self._patch_fill_deps(cap_dispatch)

        class ChangingSession:
            """第一次读到 chrome，之后都返回 edge：线程内再读就会串值。"""

            def __init__(self):
                self.calls = 0

            def running_for(self, _platform):
                return False

            def params(self, _task_id=None):
                self.calls += 1
                return {"browser_type": "chrome" if self.calls == 1 else "edge"}

        changing = ChangingSession()
        with mock.patch.object(server_app, "session", changing):
            result = server_app.api_ai_fill(server_app.AiFillBody(
                file="demo.json", platform="boss"))
            self.assertTrue(result["ok"], result)
            self._wait_fill(result["task_id"])

        self.assertEqual(changing.calls, 1, "任务线程不应再次读取全局参数")
        self.assertEqual(captured, ["chrome"])


class TestRegistry(unittest.TestCase):
    """登记表本身的并发语义，和 HTTP 层无关。"""

    def setUp(self):
        self.occupancy = Occupancy()
        self.addCleanup(self.occupancy.clear)

    def test_double_click_only_one_owner_wins(self):
        barrier = threading.Barrier(8)
        winners: list[str] = []
        conflicts: list[dict] = []
        lock = threading.Lock()

        def attempt(index):
            barrier.wait(2)
            task_id = f"t{index}"
            conflict = self.occupancy.acquire("boss", task_id, "collect")
            with lock:
                if conflict is None:
                    winners.append(task_id)
                else:
                    conflicts.append(conflict)

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)

        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), 7)
        self.assertEqual({c["platform"] for c in conflicts}, {"boss"})

    def test_cross_platform_holders_are_independent(self):
        self.assertIsNone(self.occupancy.acquire("boss", "b1", "collect"))
        self.assertIsNone(self.occupancy.acquire("xhs", "x1", "fill"))
        self.assertEqual(self.occupancy.holder("boss")["task_id"], "b1")
        self.assertEqual(self.occupancy.holder("xhs")["task_id"], "x1")

    def test_release_by_owner_id_never_removes_new_holder(self):
        self.assertIsNone(self.occupancy.acquire("boss", "old", "collect"))
        self.assertTrue(self.occupancy.release("boss", "old"))
        self.assertIsNone(self.occupancy.acquire("boss", "new", "fill"))
        # 旧任务迟到的清理必须删不掉新任务
        self.assertFalse(self.occupancy.release("boss", "old"))
        self.assertEqual(self.occupancy.holder("boss")["task_id"], "new")

    def test_rebind_keeps_holder_until_final_release(self):
        self.assertIsNone(self.occupancy.acquire("boss", "pending", "collect"))
        self.assertTrue(self.occupancy.rebind("boss", "pending", "final"))
        self.assertFalse(self.occupancy.release("boss", "pending"))
        self.assertEqual(self.occupancy.holder("boss")["task_id"], "final")
        self.assertTrue(self.occupancy.release("boss", "final"))
        self.assertIsNone(self.occupancy.holder("boss"))


if __name__ == "__main__":
    unittest.main()
