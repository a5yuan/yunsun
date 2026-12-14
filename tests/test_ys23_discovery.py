"""YS-23-A：多平台检索后端（服务层 + 路由）。

全部离线：不启动浏览器、不发网络请求。runner 用计数桩注入，模拟「一来源
成功、一来源未登录 / 失败 / 占用」，验证失败隔离、重试范围、search_id
隔离、单来源取消与 unsupported 逐项返回。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_discovery
from src.discovery_service import (
    DiscoveryError,
    DiscoveryService,
    normalize_conditions,
    unsupported_conditions,
)
from src.occupancy import Occupancy

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class Outcomes:
    """按平台返回预设结果；同一平台第二次调用可用第二条覆盖。"""

    def __init__(self, outcomes):
        self._outcomes = {k: list(v) for k, v in outcomes.items()}
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def __call__(self, task):
        with self.lock:
            self.calls.append(
                {
                    "platform": task["platform"],
                    "query": task["conditions"].get("query"),
                }
            )
            queue = self._outcomes[task["platform"]]
            outcome = queue[0] if len(queue) == 1 else queue.pop(0)
        if callable(outcome):
            return outcome(task)
        return dict(outcome)

    def platforms(self) -> list[str]:
        with self.lock:
            return [call["platform"] for call in self.calls]


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class DiscoveryServiceTest(unittest.TestCase):
    def setUp(self):
        self.service = DiscoveryService()

    def test_one_source_ok_one_login_required_keeps_results(self):
        runner = Outcomes(
            {
                "boss": [
                    {
                        "status": "ok",
                        "results": [
                            {"security_id": "s1", "title": "Python 后端"},
                            {"security_id": "s2", "title": "Python 数据"},
                        ],
                        "file": "jobs_evidence_boss.json",
                    }
                ],
                "xhs": [
                    {
                        "status": "login_required",
                        "message": "小红书登录态失效，请先登录",
                        "error": "LOGIN_REQUIRED",
                    }
                ],
            }
        )
        started = self.service.start(
            {"query": "Python", "city": "深圳", "platforms": ["boss", "xhs"]},
            runner=runner,
        )
        self.assertRegex(started["search_id"], r"^search-\d{6,}$")
        payload = self.service.wait(started["search_id"])

        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "ok")
        self.assertEqual(by_platform["boss"]["result_count"], 2)
        self.assertEqual(by_platform["boss"]["file"], "jobs_evidence_boss.json")
        self.assertEqual(by_platform["xhs"]["status"], "login_required")
        self.assertEqual(by_platform["xhs"]["error"], "LOGIN_REQUIRED")
        self.assertEqual(by_platform["xhs"]["results"], [])

        # 成功来源的结果保留，且带平台归属；未登录来源不贡献结果。
        self.assertEqual(len(payload["results"]), 2)
        self.assertTrue(all(job["platform"] == "boss" for job in payload["results"]))
        self.assertEqual(
            [job["security_id"] for job in payload["results"]], ["s1", "s2"]
        )

    def test_retry_only_failed_or_login_required_sources(self):
        runner = Outcomes(
            {
                "boss": [{"status": "ok", "results": [{"security_id": "b1"}]}],
                "xhs": [
                    {"status": "login_required", "message": "请先登录"},
                    {"status": "ok", "results": [{"security_id": "x1"}]},
                ],
            }
        )
        search_id = self.service.start(
            {"query": "Python", "platforms": ["boss", "xhs"]}, runner=runner
        )["search_id"]
        self.service.wait(search_id)
        self.assertEqual(sorted(runner.platforms()), ["boss", "xhs"])

        with runner.lock:
            runner.calls.clear()
        retried = self.service.retry(search_id, ["boss", "xhs"])
        self.assertEqual(retried["retried"], ["xhs"])
        payload = self.service.wait(search_id)
        self.assertEqual(runner.platforms(), ["xhs"])

        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "ok")
        self.assertEqual(by_platform["boss"]["result_count"], 1)
        self.assertEqual(by_platform["xhs"]["status"], "ok")
        self.assertEqual(by_platform["xhs"]["result_count"], 1)

    def test_new_keyword_search_does_not_mix_old_results(self):
        def runner(task):
            query = task["conditions"]["query"]
            return {
                "status": "ok",
                "results": [{"security_id": f"{query}-1", "title": query}],
            }

        first = self.service.start(
            {"query": "Python", "platforms": ["boss"]}, runner=runner
        )["search_id"]
        self.service.wait(first)
        second = self.service.start(
            {"query": "Go", "platforms": ["boss"]}, runner=runner
        )["search_id"]
        self.service.wait(second)

        self.assertLess(first, second)
        first_payload = self.service.results(first)
        second_payload = self.service.results(second)
        self.assertEqual([job["title"] for job in first_payload["results"]], ["Python"])
        self.assertEqual([job["title"] for job in second_payload["results"]], ["Go"])
        self.assertEqual(first_payload["conditions"]["query"], "Python")
        self.assertEqual(second_payload["conditions"]["query"], "Go")

    def test_cancel_only_stops_one_source(self):
        started = threading.Event()

        def slow_boss(task):
            started.set()
            task["cancel"].wait(2.0)
            return {"status": "ok", "results": [{"security_id": "late"}]}

        def fast_xhs(_task):
            return {"status": "ok", "results": [{"security_id": "x1"}]}

        search_id = self.service.start(
            {"query": "Python", "platforms": ["boss", "xhs"]},
            runner=lambda task: slow_boss(task) if task["platform"] == "boss"
            else fast_xhs(task),
        )["search_id"]
        self.assertTrue(started.wait(1.0), "boss 来源没有启动")

        cancelled = self.service.cancel(search_id, "boss")
        self.assertEqual(cancelled["cancelled"], ["boss"])
        payload = self.service.wait(search_id)

        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "cancelled")
        self.assertEqual(by_platform["boss"]["results"], [])
        self.assertEqual(by_platform["xhs"]["status"], "ok")
        self.assertEqual(by_platform["xhs"]["result_count"], 1)

        with self.assertRaises(DiscoveryError) as ctx:
            self.service.cancel(search_id, "zhaopin")
        self.assertEqual(ctx.exception.code, "SOURCE_NOT_FOUND")

    def test_platform_occupancy_only_fails_that_source(self):
        occupancy = Occupancy()
        service = DiscoveryService(occupancy=occupancy)
        conflict = occupancy.acquire("boss", "collect-other", "collect")
        self.assertIsNone(conflict)

        runner = Outcomes(
            {
                "boss": [{"status": "ok", "results": [{"security_id": "b1"}]}],
                "xhs": [{"status": "ok", "results": [{"security_id": "x1"}]}],
            }
        )
        search_id = service.start(
            {"query": "Python", "platforms": ["boss", "xhs"]}, runner=runner
        )["search_id"]
        payload = service.wait(search_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "failed")
        self.assertEqual(by_platform["boss"]["code"], "PLATFORM_OCCUPIED")
        self.assertEqual(by_platform["xhs"]["status"], "ok")
        self.assertEqual(runner.platforms(), ["xhs"])

        self.assertTrue(occupancy.release("boss", "collect-other"))
        retried = service.retry(search_id, ["boss"])
        self.assertEqual(retried["retried"], ["boss"])
        payload = service.wait(search_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "ok")
        self.assertEqual(by_platform["xhs"]["status"], "ok")

    def test_unsupported_conditions_are_listed_one_by_one(self):
        conditions = normalize_conditions(
            {
                "query": "AI 招聘",
                "city": "深圳",
                "platforms": ["boss", "xhs"],
                "min_monthly_cny": 20000,
                "max_monthly_cny": 40000,
                "job_type": "全职",
                "degrees": ["本科"],
                "experience": ["3-5年"],
            }
        )
        self.assertEqual(unsupported_conditions("boss", conditions), [])
        self.assertEqual(
            unsupported_conditions("xhs", conditions),
            ["city", "min_monthly_cny", "max_monthly_cny", "job_type", "degrees",
             "experience"],
        )

        runner = Outcomes({"xhs": [{"status": "ok", "results": []}]})
        search_id = self.service.start(conditions, runner=runner)["search_id"]
        payload = self.service.wait(search_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["xhs"]["unsupported"], [
            "city", "min_monthly_cny", "max_monthly_cny", "job_type", "degrees",
            "experience",
        ])
        # 不支持的条件如实列出，但来源仍按支持的关键词继续检索。
        self.assertEqual(by_platform["xhs"]["status"], "ok")

    def test_manual_route_without_query_does_not_call_runner(self):
        runner = Outcomes({"boss": [{"status": "ok", "results": []}]})
        search_id = self.service.start(
            {"query": "  ", "platforms": ["boss", "xhs"]}, runner=runner
        )["search_id"]
        payload = self.service.wait(search_id, timeout=0.1)
        self.assertEqual(runner.calls, [])
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "manual_required")
        self.assertEqual(by_platform["boss"]["route"], "manual")
        self.assertEqual(by_platform["xhs"]["status"], "manual_required")
        self.assertIn("关键词", by_platform["xhs"]["message"])

    def test_runner_exception_only_fails_that_source(self):
        def runner(task):
            if task["platform"] == "boss":
                raise RuntimeError("模拟来源异常")
            return {"status": "ok", "results": [{"security_id": "x1"}]}

        search_id = self.service.start(
            {"query": "Python", "platforms": ["boss", "xhs"]}, runner=runner
        )["search_id"]
        payload = self.service.wait(search_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "failed")
        self.assertIn("模拟来源异常", by_platform["boss"]["error"])
        self.assertEqual(by_platform["xhs"]["status"], "ok")
        self.assertEqual([job["security_id"] for job in payload["results"]], ["x1"])

    def test_invalid_conditions_and_unknown_search(self):
        with self.assertRaises(DiscoveryError) as ctx:
            self.service.start({"query": "Python", "platforms": ["nope"]})
        self.assertEqual(ctx.exception.code, "UNKNOWN_PLATFORM")

        with self.assertRaises(DiscoveryError) as ctx:
            normalize_conditions(
                {
                    "query": "Python",
                    "platforms": ["boss"],
                    "min_monthly_cny": 50000,
                    "max_monthly_cny": 20000,
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_CONDITIONS")

        with self.assertRaises(DiscoveryError) as ctx:
            self.service.results("search-999999")
        self.assertEqual(ctx.exception.code, "SEARCH_NOT_FOUND")
        self.assertEqual(ctx.exception.status_code, 404)


class DiscoveryRouteTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r8-ys23-"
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

        self.runner = Outcomes(
            {
                "boss": [{"status": "ok", "results": [{"security_id": "b1"}]}],
                "xhs": [
                    {"status": "login_required", "error": "LOGIN_REQUIRED"},
                    {"status": "ok", "results": [{"security_id": "x1"}]},
                ],
            }
        )
        self.service = DiscoveryService(runner=self.runner)
        original = routes_discovery.get_discovery_service()
        routes_discovery.set_discovery_service(self.service)
        self.addCleanup(routes_discovery.set_discovery_service, original)
        self.client = TestClient(server_app.app)

    def _terminal(self, search_id):
        response = self.client.get(f"/api/discovery/search/{search_id}")
        payload = response.json()
        if not payload.get("ok"):
            return None
        statuses = {item["status"] for item in payload["sources"]}
        return payload if not ({"queued", "running"} & statuses) else None

    def _wait_payload(self, search_id):
        ok = _wait_for(lambda: self._terminal(search_id) is not None)
        self.assertTrue(ok, self.client.get(f"/api/discovery/search/{search_id}").text)
        return self._terminal(search_id)

    def test_route_start_get_retry_cancel(self):
        response = self.client.post(
            "/api/discovery/search",
            json={"query": "Python", "city": "深圳", "platforms": ["boss", "xhs"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        started = response.json()
        self.assertTrue(started["ok"], started)
        search_id = started["search_id"]

        payload = self._wait_payload(search_id)
        self.assertTrue(payload["ok"], payload)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "ok")
        self.assertEqual(by_platform["xhs"]["status"], "login_required")
        self.assertEqual([job["security_id"] for job in payload["results"]], ["b1"])

        response = self.client.post(
            f"/api/discovery/search/{search_id}/retry", json={"platforms": ["xhs"]}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["retried"], ["xhs"])
        payload = self._wait_payload(search_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["xhs"]["status"], "ok")

        # 另一条检索用于取消：只停 boss，不影响同任务的 xhs。
        # 换一个慢 runner，保证取消发生在来源结束之前。
        cancel_started = threading.Event()

        def slow_runner(task):
            if task["platform"] == "boss":
                cancel_started.set()
                task["cancel"].wait(2.0)
            return {"status": "ok", "results": []}

        routes_discovery.set_discovery_service(DiscoveryService(runner=slow_runner))
        started = self.client.post(
            "/api/discovery/search",
            json={"query": "Go", "platforms": ["boss", "xhs"]},
        ).json()
        second_id = started["search_id"]
        self.assertTrue(cancel_started.wait(1.0), "取消用例的 boss 来源没有启动")
        # 等 xhs 先跑完，确认取消不会回写成功来源。
        _wait_for(
            lambda: {
                item["platform"]: item["status"]
                for item in self.client.get(
                    f"/api/discovery/search/{second_id}"
                ).json()["sources"]
            }.get("xhs") == "ok"
        )
        response = self.client.post(
            f"/api/discovery/search/{second_id}/cancel", json={"platform": "boss"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cancelled"], ["boss"])
        payload = self._wait_payload(second_id)
        by_platform = {item["platform"]: item for item in payload["sources"]}
        self.assertEqual(by_platform["boss"]["status"], "cancelled")
        self.assertEqual(by_platform["xhs"]["status"], "ok")

    def test_route_errors(self):
        response = self.client.post(
            "/api/discovery/search", json={"query": "Python", "platforms": ["nope"]}
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], "UNKNOWN_PLATFORM")

        response = self.client.get("/api/discovery/search/search-999999")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "SEARCH_NOT_FOUND")
        self.assertFalse(response.json()["ok"])


if __name__ == "__main__":
    unittest.main()
