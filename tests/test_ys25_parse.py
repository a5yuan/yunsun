"""YS-25：自然语言解析预览、手动回退与搜索/保存分离。

全部离线：网关注入桩，工作台使用临时 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_discovery, routes_nl
from src.discovery_service import DiscoveryService
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, GatewayError, ModelGateway
from src.nl_parse_service import (
    NLParseService,
    ParseError,
    validate_parse_output,
)

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class StubGateway:
    """记录网关注入内容，按队列返回固定结果或异常。"""

    def __init__(self, outcomes=None, *, delay: float = 0.0):
        self.outcomes = list(outcomes or [])
        self.delay = delay
        self.calls: list[dict] = []

    def invoke(self, request):
        self.calls.append(json.loads(json.dumps(request, ensure_ascii=False)))
        if self.delay:
            time.sleep(self.delay)
        outcome = self.outcomes.pop(0) if self.outcomes else {
            "state": "settled",
            "result": {
                "query": "Python",
                "city": "深圳",
                "min_monthly_cny": 20000,
                "exclusions": ["外包"],
                "unresolved": [],
            },
        }
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class MutableClock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


def _conditions(**overrides):
    value = {
        "query": "Python",
        "city": "深圳",
        "min_monthly_cny": 20000,
        "exclusions": ["外包"],
        "unresolved": [],
    }
    value.update(overrides)
    return value


class ParseServiceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r15-ys25-"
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
        self.goals = GoalService()

    def _seed_goal(self):
        return self.goals.create({
            "title": "后端开发",
            "platform": "boss",
            "query": "Python",
        })

    def test_parse_preview_does_not_search_save_or_send_resume(self):
        goal = self._seed_goal()
        versions_before = self.goals.versions(goal["id"])
        gateway = StubGateway()
        service = NLParseService(gateway=gateway, goal_service=self.goals)

        with mock.patch.object(
            DiscoveryService, "start", side_effect=AssertionError("parse 不得触发检索")
        ):
            result = service.parse("深圳 Python，月薪至少两万，不考虑外包")

        self.assertEqual(result["status"], "parsed")
        self.assertEqual(result["query"], "Python")
        self.assertEqual(result["city"], "深圳")
        self.assertEqual(result["min_monthly_cny"], 20000)
        self.assertEqual(result["exclusions"], ["外包"])
        self.assertEqual(result["unresolved"], [])
        self.assertTrue(result["preview_id"].startswith("nlp-"))
        self.assertEqual(len(gateway.calls), 1)
        call = gateway.calls[0]
        self.assertEqual(call["capability"], "parse")
        self.assertEqual(call["goalId"], goal["id"])
        self.assertEqual(call["version"], goal["version"])
        self.assertEqual(call["resumeVersion"], "none")
        payload_text = json.dumps(call["payload"], ensure_ascii=False).lower()
        self.assertNotIn("resume", payload_text)
        self.assertNotIn("简历", payload_text)
        self.assertEqual(self.goals.list(), [goal])
        self.assertEqual(self.goals.versions(goal["id"]), versions_before)
        self.assertEqual(self.goals.get(goal["id"]), goal)

    def test_real_gateway_invokes_parse_capability_without_resume(self):
        goal = self._seed_goal()
        provider = FakeProvider(
            "mockA",
            "m1",
            output=_conditions(),
            usage={"outputUnits": 60},
        )
        gateway = ModelGateway(provider_factory=lambda _name, _config: provider)
        gateway.authorize({
            "providers": {
                "mockA": {
                    "model": "m1",
                    "capabilities": ["parse"],
                    "inputMicroPer1k": 0,
                    "outputMicroPer1k": 1000,
                }
            },
            "routes": {"primary": "mockA"},
            "authorized": {"mockA": True},
            "limits": {
                "dailyMicro": 100_000,
                "monthlyMicro": 100_000,
                "goalMicro": 100_000,
            },
        })
        service = NLParseService(gateway=gateway, goal_service=self.goals)

        result = service.parse("深圳 Python，月薪至少两万，不考虑外包")

        self.assertEqual(result["query"], "Python")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(
            provider.calls[0]["messages"][-1]["content"],
            "深圳 Python，月薪至少两万，不考虑外包",
        )
        self.assertEqual(gateway.usage()["day"]["settledMicro"], 60)
        self.assertEqual(self.goals.list(), [goal])

    def test_unclear_salary_period_is_not_guessed(self):
        gateway = StubGateway([{
            "state": "settled",
            "result": _conditions(
                query="", city="", min_monthly_cny=25000, exclusions=[]
            ),
        }])
        service = NLParseService(gateway=gateway, goal_service=self.goals)

        result = service.parse("25以上")

        self.assertIsNone(result["min_monthly_cny"])
        self.assertIn("min_monthly_cny", result["unresolved"])

        validated = validate_parse_output(
            "25以上",
            _conditions(query="", city="", min_monthly_cny=25, exclusions=[]),
        )
        self.assertIsNone(validated["min_monthly_cny"])
        self.assertIn("min_monthly_cny", validated["unresolved"])

        month_without_scale = validate_parse_output(
            "月薪25以上",
            _conditions(query="", city="", min_monthly_cny=25000, exclusions=[]),
        )
        self.assertIsNone(month_without_scale["min_monthly_cny"])
        self.assertIn("min_monthly_cny", month_without_scale["unresolved"])

    def test_timeout_and_budget_failure_fall_back_to_manual(self):
        slow = NLParseService(
            gateway=StubGateway(delay=0.2),
            goal_service=self.goals,
            timeout=0.02,
        )
        timed_out = slow.parse("深圳 Python，月薪至少两万")
        self.assertEqual(timed_out["code"], "MANUAL_FALLBACK")
        self.assertEqual(timed_out["status"], "manual_fallback")
        self.assertEqual(timed_out["reason"], "TIMEOUT")
        self.assertIsNone(timed_out["preview_id"])

        over_budget = NLParseService(
            gateway=StubGateway([
                GatewayError("INSUFFICIENT", "日额度不足", status_code=402)
            ]),
            goal_service=self.goals,
        )
        fallback = over_budget.parse("深圳 Python，月薪至少两万")
        self.assertTrue(fallback["fallback"])
        self.assertEqual(fallback["code"], "MANUAL_FALLBACK")
        self.assertEqual(fallback["reason"], "INSUFFICIENT")

    def test_whitelist_and_amount_limits_are_enforced(self):
        service = NLParseService(
            gateway=StubGateway([
                {"state": "settled", "result": {**_conditions(), "secret": "x"}},
                {"state": "settled", "result": _conditions(min_monthly_cny=0)},
                {
                    "state": "settled",
                    "result": _conditions(min_monthly_cny=1_000_001),
                },
            ]),
            goal_service=self.goals,
        )
        with self.assertRaises(ParseError) as ctx:
            service.parse("深圳 Python，月薪至少两万")
        self.assertEqual(ctx.exception.code, "INVALID_OUTPUT")
        for _ in range(2):
            with self.assertRaises(ParseError) as amount_ctx:
                service.parse("深圳 Python，月薪至少两万")
            self.assertEqual(amount_ctx.exception.code, "INVALID_AMOUNT")

    def test_preview_ttl_and_cancel_only_touch_memory(self):
        goal = self._seed_goal()
        before = self.goals.list()
        clock = MutableClock()
        service = NLParseService(
            gateway=StubGateway(),
            goal_service=self.goals,
            clock=clock,
            preview_ttl=30,
        )
        parsed = service.parse("深圳 Python，月薪至少两万")
        preview_id = parsed["preview_id"]
        self.assertIsNotNone(service.get_preview(preview_id))
        self.assertEqual(self.goals.list(), before)

        clock.value += 31
        self.assertIsNone(service.get_preview(preview_id))

        second = service.parse("深圳 Python，月薪至少两万")
        self.assertTrue(service.cancel_preview(second["preview_id"]))
        self.assertFalse(service.cancel_preview(second["preview_id"]))
        self.assertEqual(self.goals.list(), [goal])

    def test_disabling_parse_does_not_change_existing_goal(self):
        goal = self._seed_goal()
        service = NLParseService(gateway=StubGateway(), goal_service=self.goals)
        service.set_enabled(False)

        result = service.parse("深圳 Python，月薪至少两万")

        self.assertEqual(result["code"], "MANUAL_FALLBACK")
        self.assertEqual(result["reason"], "PARSE_DISABLED")
        self.assertEqual(self.goals.list(), [goal])


class ParseRouteTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r15-ys25-route-"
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

        original_goal = server_app._goal_service
        server_app._goal_service = GoalService()
        self.addCleanup(setattr, server_app, "_goal_service", original_goal)
        original_parse = routes_nl.get_nl_parse_service()
        self.addCleanup(routes_nl.set_nl_parse_service, original_parse)
        original_discovery = routes_discovery.get_discovery_service()
        self.addCleanup(routes_discovery.set_discovery_service, original_discovery)
        self.client = TestClient(server_app.app)

    def _setup_parse(self):
        calls: list[dict] = []

        def runner(task):
            calls.append(task)
            return {"status": "ok", "results": []}

        routes_discovery.set_discovery_service(DiscoveryService(runner=runner))
        parse_service = NLParseService(
            gateway=StubGateway(), goal_service=server_app._goal_service
        )
        routes_nl.set_nl_parse_service(parse_service)
        before_goals = server_app._goal_service.list()
        parsed = self.client.post(
            "/api/discovery/parse",
            json={"text": "深圳 Python，月薪至少两万，不考虑外包"},
        )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        body = parsed.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["query"], "Python")
        self.assertEqual(calls, [])
        self.assertEqual(server_app._goal_service.list(), before_goals)
        return calls, parse_service, body

    def test_parse_only_does_not_search_or_save(self):
        seed = server_app._goal_service.create(
            {"title": "已有目标", "platform": "boss", "query": "旧"}
        )
        calls, _service, _body = self._setup_parse()
        # 已有目标原样保留，解析不得新建或改动目标。
        self.assertEqual(calls, [])
        self.assertEqual(server_app._goal_service.list(), [seed])
        self.assertEqual(server_app._goal_service.get(seed["id"]), seed)

    def test_search_only_does_not_create_or_modify_goal(self):
        seed = server_app._goal_service.create(
            {"title": "已有目标", "platform": "boss", "query": "旧"}
        )
        calls, _service, body = self._setup_parse()
        searched = self.client.post(
            "/api/discovery/search",
            json={
                "query": body["query"],
                "city": body["city"],
                "platforms": ["boss"],
                "min_monthly_cny": body["min_monthly_cny"],
            },
        )
        self.assertEqual(searched.status_code, 200, searched.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(server_app._goal_service.list()), 1)
        self.assertEqual(server_app._goal_service.get(seed["id"]), seed)

    def test_save_only_does_not_trigger_search(self):
        calls, _service, body = self._setup_parse()
        payload = {
            "request_id": "ys25-save-only",
            "title": "Python 后端",
            "platform": "boss",
            "query": body["query"],
            "city": body["city"],
            "hard_conditions": {
                "min_monthly_cny": body["min_monthly_cny"],
                "exclusions": body["exclusions"],
            },
        }
        saved = self.client.post("/api/goals", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["ok"], saved.json())
        self.assertEqual(len(server_app._goal_service.list()), 1)
        self.assertEqual(calls, [], "保存目标不得自动触发检索")
        # 同一请求标识双击/重放只建一个目标。
        replay = self.client.post("/api/goals", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json().get("replayed"))
        self.assertEqual(saved.json()["goal"]["id"], replay.json()["goal"]["id"])
        self.assertEqual(len(server_app._goal_service.list()), 1)
        self.assertEqual(calls, [])

    def test_parse_then_search_or_save_stay_separate(self):
        calls, _service, body = self._setup_parse()
        searched = self.client.post(
            "/api/discovery/search",
            json={
                "query": body["query"],
                "city": body["city"],
                "platforms": ["boss"],
                "min_monthly_cny": body["min_monthly_cny"],
            },
        )
        self.assertEqual(searched.status_code, 200, searched.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(server_app._goal_service.list(), [])

        saved = self.client.post(
            "/api/goals",
            json={
                "request_id": "ys25-save-once",
                "title": "Python 后端",
                "platform": "boss",
                "query": body["query"],
                "city": body["city"],
                "hard_conditions": {
                    "min_monthly_cny": body["min_monthly_cny"],
                    "exclusions": body["exclusions"],
                },
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["ok"], saved.json())
        self.assertEqual(len(server_app._goal_service.list()), 1)
        self.assertEqual(len(calls), 1, "保存目标不得自动触发检索")

    def test_goal_request_id_is_idempotent_and_rejects_conflict(self):
        payload = {
            "request_id": "ys25-double-click",
            "title": "Python 后端",
            "platform": "boss",
            "query": "Python",
        }
        first = self.client.post("/api/goals", json=payload)
        second = self.client.post("/api/goals", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()["goal"]["id"], second.json()["goal"]["id"])
        self.assertTrue(second.json().get("replayed"))
        self.assertEqual(len(server_app._goal_service.list()), 1)

        conflict = self.client.post(
            "/api/goals", json={**payload, "title": "另一个目标"}
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "REQUEST_CONFLICT")
        self.assertEqual(len(server_app._goal_service.list()), 1)

    def test_route_status_and_cancel_preview(self):
        seed = server_app._goal_service.create(
            {"title": "已有目标", "platform": "boss", "query": "旧"}
        )
        calls: list[dict] = []

        def runner(task):
            calls.append(task)
            return {"status": "ok", "results": []}

        routes_discovery.set_discovery_service(DiscoveryService(runner=runner))
        routes_nl.set_nl_parse_service(
            NLParseService(
                gateway=StubGateway(), goal_service=server_app._goal_service
            )
        )
        status = self.client.get("/api/discovery/parse/status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.json(), {"ok": True, "enabled": True, "capability": "parse"})

        parsed = self.client.post(
            "/api/discovery/parse", json={"text": "深圳 Python，月薪至少两万"}
        ).json()
        cancelled = self.client.delete(
            f"/api/discovery/parse/{parsed['preview_id']}"
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertTrue(cancelled.json()["cancelled"])
        # 取消预览不检索、不建目标、不改已有目标。
        self.assertEqual(calls, [])
        self.assertEqual(server_app._goal_service.list(), [seed])
        self.assertEqual(server_app._goal_service.get(seed["id"]), seed)
        # 已取消的预览不能再次取消。
        again = self.client.delete(f"/api/discovery/parse/{parsed['preview_id']}")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertFalse(again.json()["cancelled"])

    def test_invalid_parse_input_uses_error_contract(self):
        response = self.client.post("/api/discovery/parse", json={"text": "   "})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(response.json()["code"], "INVALID_FIELD")


if __name__ == "__main__":
    unittest.main()
