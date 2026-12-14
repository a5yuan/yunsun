"""YS-02：手动流程、平台并行与复核状态的离线回归基线。

目标不是改产品行为，而是把**现有可观察行为**钉住，区分「已具备」与
「待修偏差」：

1. 手动模式下两个平台标签各自保存参数、各自跑进度；暂停一个不影响另一个；
   ``running`` 是会话级值（还有别的平台在跑就为真）。
2. 复核队列：岗位来自平台输出目录，加入候选（``shortlisted``）并备注后，
   进程内 runtime 重建仍能从 ``tracking.json`` 读回。
3. 统计旁路：``drafted`` 事件不增加 ``submitted``，``submitted`` 作为正对照。
4. CLI ``main()`` 手动参数映射：``keyword_search=False``、空 ``query``，
   产物能被 ``/api/results`` 与 ``/api/tracking`` 看到。

隔离（AGENTS.md 硬约束）：

- 应用模块 import 之前先设 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``；
  每个用例再指向仓库内独立临时目录，结束即删。
- 不读真实 config / secrets；浏览器、模型、邮件出口一律替换成抛错的守卫，
  任何真实外发都会让用例失败，而不是悄悄连出去。
- 只用合成岗位（``zhangsan@example.com`` 风格），不调用真实平台。

未覆盖（按 YS-02 明确不写成成功断言）：

- CLI 没有复核子命令；手动模式只读当前页可见岗位。
- 「独立填充先启动」时与采集的反向互斥缺口归 YS-05。
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_ENV_KEYS = ("BOSS_DATA_DIR", "BOSS_APPDATA_DIR", "TRACELINK_ENABLED")
_ORIGINAL_ENV = {name: os.environ.get(name) for name in _ENV_KEYS}

# 临时数据放在仓库内的独立目录，方便失败时检查，也方便一次删干净。
_TEST_PARENT = os.path.join(_PROJECT_ROOT, "tests", ".manual-baseline-tmp")
os.makedirs(_TEST_PARENT, exist_ok=True)
_RUN_ROOT = tempfile.mkdtemp(prefix=f"run-{os.getpid()}-", dir=_TEST_PARENT)
_IMPORT_DATA_DIR = os.path.join(_RUN_ROOT, "import-data")
_IMPORT_APPDATA_DIR = os.path.join(_RUN_ROOT, "import-appdata")
os.environ["BOSS_DATA_DIR"] = _IMPORT_DATA_DIR
os.environ["BOSS_APPDATA_DIR"] = _IMPORT_APPDATA_DIR
os.environ["TRACELINK_ENABLED"] = "0"

_ORIGINAL_MIGRATION_FLAG = False
try:
    import requests
    import smtplib

    import yaml

    from server import app as server_app
    import server.session as session_module
    import server.tracer as tracer_module
    import src.collector as collector_module
    import src.core.browser as browser_module
    from src import app_paths, config
    import src.runtime as runtime_module
    from src.storage import events as event_store
    from src.tracking import Tracker

    _ORIGINAL_MIGRATION_FLAG = app_paths.APP_DIR_MIGRATION_ENABLED

    # main 的 import 会把 APP_DIR_MIGRATION_ENABLED 打开（真实启动语义）；
    # 基线里只用它的参数解析，不迁移任何真实目录，import 后恢复。
    import main as cli_main
finally:
    for _name, _value in _ORIGINAL_ENV.items():
        if _value is None:
            os.environ.pop(_name, None)
        else:
            os.environ[_name] = _value
    if "app_paths" in globals():
        app_paths.APP_DIR_MIGRATION_ENABLED = _ORIGINAL_MIGRATION_FLAG


def _remove_run_root() -> None:
    shutil.rmtree(_RUN_ROOT, ignore_errors=True)
    try:
        os.rmdir(_TEST_PARENT)  # 只在为空时成功
    except OSError:
        pass


atexit.register(_remove_run_root)


def tearDownModule() -> None:
    runtime_module._RUNTIMES.clear()
    server_app._platform_cache = None
    server_app._adapter_names_cache = None
    _remove_run_root()


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _NullTracer:
    """把 TraceLink 换成空实现；span 只执行被包住的函数。"""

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
    """替换 ``run_collection``：只发进度、等 stop，不碰浏览器。

    两个平台各有一个 started 事件，测试用它们确认任务真的进了运行态，
    避免只看到 ``Session.start`` 返回就断言。
    """

    def __init__(self, progress: dict[str, tuple[int, int]]):
        self.progress = progress
        self.calls: dict[str, dict] = {}
        self.started = {name: threading.Event() for name in progress}

    def __call__(self, **kwargs):
        site = kwargs.get("site") or config.DEFAULT_PLATFORM
        self.calls[site] = dict(kwargs)
        ctrl = kwargs["controller"]
        ctrl.status("running")
        done, total = self.progress.get(site, (0, kwargs.get("count", 0)))
        ctrl.progress(done, total, {"ok": done})
        self.started.setdefault(site, threading.Event()).set()
        while not ctrl.should_stop():
            time.sleep(0.01)
        ctrl.status("stopped")
        return {"json": None}


JOB_BOSS = {
    "security_id": "sid-demo-1",
    "encrypt_job_id": "enc-demo-1",
    "title": "后端工程师",
    "company": "甲公司",
    "salary": "20-30K",
    "location": "杭州·西湖区",
    "platform": "boss",
    "skills": ["Python"],
    "jd": "负责服务端开发。",
}

JOB_XHS = {
    "security_id": "sid-demo-2",
    "encrypt_job_id": "enc-demo-2",
    "title": "设计实习生",
    "company": "乙工作室",
    "salary": "面议",
    "location": "远程",
    "platform": "xhs",
    "skills": ["平面设计"],
    "jd": "负责活动视觉。",
}

JOB_CLI = {
    "security_id": "sid-cli-1",
    "encrypt_job_id": "enc-cli-1",
    "title": "运维工程师",
    "company": "丙公司",
    "salary": "18-25K",
    "location": "上海·浦东新区",
    "platform": "boss",
    "skills": ["Linux"],
    "jd": "负责基础设施。",
}


class ManualBaselineCase(unittest.TestCase):
    """每个用例一套独立数据目录 + 守卫过的外部依赖。"""

    def setUp(self):
        self.case_dir = tempfile.mkdtemp(prefix="case-", dir=_RUN_ROOT)
        self.data_dir = os.path.join(self.case_dir, "data")
        self.appdata_dir = os.path.join(self.case_dir, "appdata")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.appdata_dir, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(self.case_dir, ignore_errors=True))

        env_patch = mock.patch.dict(os.environ, {
            "BOSS_DATA_DIR": self.data_dir,
            "BOSS_APPDATA_DIR": self.appdata_dir,
            "TRACELINK_ENABLED": "0",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # 清掉可能从开发机继承的测试凭据；真实 secrets.dat 所在目录也已隔离。
        for key in [k for k in os.environ
                    if k.startswith(("BOSS_AI_", "BOSS_SMTP_"))]:
            os.environ.pop(key, None)

        self.config_path = os.path.join(self.data_dir, "config.yaml")
        config_patch = mock.patch.object(config, "CONFIG_PATH", self.config_path)
        config_patch.start()
        self.addCleanup(config_patch.stop)

        runtime_module._RUNTIMES.clear()
        self.addCleanup(runtime_module._RUNTIMES.clear)
        server_app._platform_cache = None
        server_app._adapter_names_cache = None
        self.addCleanup(setattr, server_app, "_platform_cache", None)
        self.addCleanup(setattr, server_app, "_adapter_names_cache", None)

        self.session = session_module.Session()
        session_patch = mock.patch.object(server_app, "session", self.session)
        session_patch.start()
        self.addCleanup(session_patch.stop)

        # trace 不落网络：app / session / GuiController 各持一份引用，分别替换。
        null_tracer = _NullTracer()
        for owner in (server_app, session_module, tracer_module):
            patcher = mock.patch.object(owner, "tracer", null_tracer)
            patcher.start()
            self.addCleanup(patcher.stop)

        # AI 后处理不应被触发；一旦触发就记下来，让用例能断言「没跑 AI」。
        self.ai_calls = []
        ai_patch = mock.patch.object(
            session_module, "ai_after_collect",
            side_effect=lambda *a, **k: self.ai_calls.append((a, k)))
        ai_patch.start()
        self.addCleanup(ai_patch.stop)

        self.forbidden_calls = []

        def forbid(what):
            def _raise(*args, **kwargs):
                self.forbidden_calls.append((what, args, kwargs))
                raise AssertionError(f"基线测试禁止真实外发: {what}")
            return _raise

        # 真实外发出口：HTTP（模型 / 更新 / CDP 探测）、SMTP、浏览器、发送闸门。
        for owner, name, what in (
            (requests, "post", "HTTP POST"),
            (requests, "get", "HTTP GET"),
            (requests, "request", "HTTP request"),
            (smtplib, "SMTP", "SMTP"),
            (smtplib, "SMTP_SSL", "SMTP_SSL"),
            (server_app, "send_mail", "send_mail"),
            (browser_module, "BrowserManager", "BrowserManager"),
            (collector_module, "BrowserManager", "collector BrowserManager"),
        ):
            patcher = mock.patch.object(owner, name, new=forbid(what))
            patcher.start()
            self.addCleanup(patcher.stop)

        self._task_ids: list[str] = []

    def tearDown(self):
        # patches 仍在：stop 期间 tracer / 守卫都还是替换后的实现。
        for task_id in self._task_ids:
            try:
                self.session.stop(task_id)
            except Exception:  # noqa: BLE001 - 清理失败不应掩盖原断言
                pass
        threads = [t.get("thread") for t in self.session.tasks.values()]
        for thread in threads:
            if thread is not None:
                thread.join(3)

    # -- 工具 -----------------------------------------------------------

    def _start(self, params: dict) -> str:
        result = server_app.api_start(server_app.StartParams(**params))
        self.assertTrue(result.get("ok"), result)
        task_id = result["task_id"]
        self._task_ids.append(task_id)
        return task_id

    def _output_dir(self, platform: str = "boss") -> str:
        return config.get_config("chrome", platform=platform)["output_dir"]

    def _write_jobs(self, jobs: list[dict], platform: str = "boss",
                    name: str = "jobs_2026-12-14_10-00-00.json") -> str:
        out = self._output_dir(platform)
        path = os.path.join(out, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(jobs, fh, ensure_ascii=False)
        return path

    def _assert_no_egress(self):
        self.assertEqual(self.forbidden_calls, [], "出现了真实外部调用")
        self.assertFalse(os.path.exists(os.path.join(self.appdata_dir, "secrets.dat")),
                         "隔离目录里不应有真实凭据")


class TestManualPlatformTabs(ManualBaselineCase):
    def test_two_platforms_keep_progress_and_pause_isolated(self):
        """对应 TaskTabs：boss 12 条手动跑着，再开 xhs 28 条关键词「设计」。"""
        self.assertTrue(server_app.api_save_start_params(
            {"count": 12, "site": "boss", "browser_type": "chrome",
             "keyword_search": False, "query": ""}, "boss")["ok"])
        self.assertTrue(server_app.api_save_start_params(
            {"count": 28, "site": "xhs", "browser_type": "chrome",
             "keyword_search": True, "query": "设计"}, "xhs")["ok"])

        runner = _BlockingRunner({"boss": (2, 12), "xhs": (5, 28)})
        with mock.patch.object(session_module, "run_collection", side_effect=runner):
            boss_id = self._start({"site": "boss", "count": 12,
                                   "keyword_search": False, "query": ""})
            self.assertTrue(runner.started["boss"].wait(3), "boss 任务未进入运行态")
            xhs_id = self._start({"site": "xhs", "count": 28,
                                  "keyword_search": True, "query": "设计"})
            self.assertTrue(runner.started["xhs"].wait(3), "xhs 任务未进入运行态")

            self.assertNotEqual(boss_id, xhs_id)
            self.assertEqual(len(boss_id), 12)
            # 参数真的透传到 run_collection，且平台之间不串
            self.assertEqual(runner.calls["boss"]["count"], 12)
            self.assertIs(runner.calls["boss"]["keyword_search"], False)
            self.assertEqual(runner.calls["boss"]["query"], "")
            self.assertEqual(runner.calls["xhs"]["count"], 28)
            self.assertIs(runner.calls["xhs"]["keyword_search"], True)
            self.assertEqual(runner.calls["xhs"]["query"], "设计")

            boss_status = server_app.api_status(task_id=boss_id)
            xhs_status = server_app.api_status(task_id=xhs_id)
            self.assertEqual(boss_status["state"], "running")
            self.assertEqual(xhs_status["state"], "running")
            self.assertEqual(boss_status["progress"], {"done": 2, "total": 12,
                                                       "stats": {"ok": 2}})
            self.assertEqual(xhs_status["progress"], {"done": 5, "total": 28,
                                                      "stats": {"ok": 5}})
            # running 是会话级值：任一任务活着就为真。
            self.assertTrue(boss_status["running"])
            self.assertTrue(xhs_status["running"])

            # 暂停 boss 不影响 xhs。
            self.assertTrue(server_app.api_pause(task_id=boss_id)["ok"])
            self.assertEqual(server_app.api_status(task_id=boss_id)["state"], "paused")
            self.assertEqual(server_app.api_status(task_id=xhs_id)["state"], "running")
            self.assertTrue(self.session.controller(boss_id).should_pause())
            self.assertFalse(self.session.controller(xhs_id).should_pause())

            # 模拟重开标签：逐项比对两个平台的参数，互不覆盖。
            boss_params = server_app.api_get_start_params("boss")
            xhs_params = server_app.api_get_start_params("xhs")
            self.assertEqual((boss_params["count"], boss_params["query"],
                              boss_params["keyword_search"]), (12, "", False))
            self.assertEqual((xhs_params["count"], xhs_params["query"],
                              xhs_params["keyword_search"]), (28, "设计", True))
            self.assertEqual(boss_params["site"], "boss")
            self.assertEqual(xhs_params["site"], "xhs")
            with open(self.config_path, "r", encoding="utf-8") as fh:
                raw = yaml.safe_load(fh)["start_params"]
            self.assertEqual(raw["boss"]["count"], 12)
            self.assertEqual(raw["boss"]["query"], "")
            self.assertEqual(raw["xhs"]["count"], 28)
            self.assertEqual(raw["xhs"]["query"], "设计")

            # 停 boss：xhs 仍活着，running 仍为真（会话级）。
            self.assertTrue(server_app.api_stop(task_id=boss_id)["ok"])
            self.assertTrue(_wait_for(lambda: boss_id not in self.session.tasks),
                            "boss 任务没有退出")
            boss_after = server_app.api_status(task_id=boss_id)
            self.assertEqual(boss_after["state"], "stopped")
            self.assertTrue(boss_after["running"], "running 应反映会话里还有 xhs")
            self.assertEqual(server_app.api_status(task_id=xhs_id)["state"], "running")

            self.assertTrue(server_app.api_stop(task_id=xhs_id)["ok"])
            self.assertTrue(_wait_for(lambda: xhs_id not in self.session.tasks),
                            "xhs 任务没有退出")
            self.assertFalse(server_app.api_status(task_id=xhs_id)["running"])

        self.assertEqual(self.ai_calls, [], "手动采集不应触发 AI 后处理")
        self._assert_no_egress()


class TestReviewBaseline(ManualBaselineCase):
    def test_candidate_note_survives_runtime_reload_and_results_are_platform_scoped(self):
        """对应 JobsPage 打开岗位 → 复核页加入候选并备注「待看」→ 刷新不丢。"""
        jobs_path = self._write_jobs([JOB_BOSS], "boss")
        xhs_path = self._write_jobs([JOB_XHS], "xhs",
                                    name="jobs_2026-12-14_10-05-00.json")
        results = server_app.api_results(platform="boss")
        self.assertEqual(results["file"], os.path.basename(jobs_path))
        self.assertEqual([j["encrypt_job_id"] for j in results["jobs"]],
                         ["enc-demo-1"])
        self.assertEqual(results["jobs"][0]["title"], "后端工程师")
        # 平台输出目录隔离：xhs 只看到自己的笔记，不能串到 boss 的岗位。
        xhs_results = server_app.api_results(platform="xhs")
        self.assertEqual(xhs_results["file"], os.path.basename(xhs_path))
        self.assertEqual([j["encrypt_job_id"] for j in xhs_results["jobs"]],
                         ["enc-demo-2"])

        saved = server_app.api_tracking_set(server_app.TrackBody(
            security_id="sid-demo-1", encrypt_job_id="enc-demo-1",
            status="shortlisted", note="待看", platform="boss"))
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["record"]["status"], "shortlisted")
        self.assertEqual(saved["record"]["note"], "待看")

        # 模拟刷新 / 后端 runtime 重建：状态必须从 tracking.json 读回，
        # 主键是跨会话稳定的 encrypt_job_id，不是会变的 security_id。
        runtime_module._RUNTIMES.clear()
        tracking = server_app.api_tracking(platform="boss")
        self.assertIn("enc-demo-1", tracking)
        self.assertNotIn("sid-demo-1", tracking)
        self.assertEqual(tracking["enc-demo-1"]["status"], "shortlisted")
        self.assertEqual(tracking["enc-demo-1"]["note"], "待看")

        tracking_path = config.get_config("chrome", platform="boss")["tracking_file"]
        self.assertTrue(tracking_path.startswith(self.data_dir))
        self.assertTrue(os.path.isfile(tracking_path))
        self.assertEqual(Tracker(path=tracking_path).get("enc-demo-1")["status"],
                         "shortlisted")

        # 刷新后岗位列表也还在（列表与状态分属两个文件）。
        self.assertEqual(server_app.api_results(platform="boss")["jobs"][0]["title"],
                         "后端工程师")
        self._assert_no_egress()

    def test_tracking_status_mapping_and_invalid_status(self):
        for i, (sid, status) in enumerate((
                ("sid-map-1", "shortlisted"),
                ("sid-map-2", "skipped"),
                ("sid-map-3", "applied"),
                ("sid-map-4", "new")), start=1):
            result = server_app.api_tracking_set(server_app.TrackBody(
                security_id=sid, encrypt_job_id=f"enc-map-{i}",
                status=status, platform="boss"))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["record"]["status"], status)

        tracking = server_app.api_tracking(platform="boss")
        self.assertEqual(
            {key: rec["status"] for key, rec in tracking.items()},
            {f"enc-map-{i}": status for i, status in enumerate(
                ("shortlisted", "skipped", "applied", "new"), start=1)})

        invalid = server_app.api_tracking_set(server_app.TrackBody(
            security_id="sid-map-1", encrypt_job_id="enc-map-1",
            status="done", platform="boss"))
        self.assertFalse(invalid["ok"])
        self.assertIn("非法状态", invalid["error"])
        # 非法状态不能改掉原记录。
        self.assertEqual(server_app.api_tracking(platform="boss")["enc-map-1"]["status"],
                         "shortlisted")
        self._assert_no_egress()


class TestStatsBaseline(ManualBaselineCase):
    def test_drafted_does_not_count_as_submitted(self):
        """ADR-0003：草稿对方收不到；submitted 只由确认送达的事件增加。"""
        baseline = server_app.api_stats(range="all", platform="boss")["totals"]
        self.assertEqual(baseline["submitted"], 0)
        self.assertEqual(baseline["drafted"], 0)

        event_store.record("apply", "boss", status="drafted",
                           job_id="enc-demo-1", company="甲公司",
                           title="后端工程师", duration_ms=1200)
        drafted = server_app.api_stats(range="all", platform="boss")["totals"]
        self.assertEqual(drafted["submitted"], baseline["submitted"])
        self.assertEqual(drafted["drafted"], 1)

        raw_path = event_store.event_path("boss")
        self.assertTrue(raw_path.startswith(self.data_dir))
        with open(raw_path, "r", encoding="utf-8") as fh:
            lines = [line for line in fh if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["status"], "drafted")

        # 正对照：submitted 事件必须让提交数 +1。
        event_store.record("apply", "boss", status="submitted",
                           job_id="enc-demo-1", company="甲公司",
                           title="后端工程师", duration_ms=1500)
        submitted = server_app.api_stats(range="all", platform="boss")["totals"]
        self.assertEqual(submitted["submitted"], 1)
        self.assertEqual(submitted["drafted"], 1)
        self._assert_no_egress()


class TestCliManualBaseline(ManualBaselineCase):
    def test_main_maps_manual_flags_and_artifact_is_reviewable(self):
        artifact = os.path.join(self._output_dir("boss"),
                                "jobs_2026-12-14_11-00-00.json")
        captured: dict = {}

        def fake_run_collection(**kwargs):
            captured.update(kwargs)
            with open(artifact, "w", encoding="utf-8") as fh:
                json.dump([JOB_CLI], fh, ensure_ascii=False)
            return {"json": artifact}

        argv = ["main.py", "-n", "12", "-b", "edge", "-t", "demo"]
        with mock.patch.object(cli_main, "run_collection",
                               side_effect=fake_run_collection), \
                mock.patch.object(sys, "argv", argv):
            cli_main.main()

        # CLI 手动路线：不主动搜索，只读当前页；这就是 YS-02 要锁住的契约。
        self.assertEqual(captured["count"], 12)
        self.assertEqual(captured["browser_type"], "edge")
        self.assertEqual(captured["tag"], "demo")
        self.assertIs(captured["keyword_search"], False)
        self.assertEqual(captured["query"], "")
        self.assertNotIn("site", captured, "CLI 手动模式不应指定平台")

        # 产物走默认平台输出目录，GUI 复核能直接读到。
        results = server_app.api_results()
        self.assertEqual(results["file"], os.path.basename(artifact))
        self.assertEqual(results["jobs"][0]["encrypt_job_id"], "enc-cli-1")
        saved = server_app.api_tracking_set(server_app.TrackBody(
            security_id="sid-cli-1", encrypt_job_id="enc-cli-1",
            status="shortlisted", note="待看", platform="boss"))
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(server_app.api_tracking(platform="boss")
                         ["enc-cli-1"]["note"], "待看")
        self._assert_no_egress()


if __name__ == "__main__":
    unittest.main()
