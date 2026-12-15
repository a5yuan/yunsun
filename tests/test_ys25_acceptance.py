"""YS-25 独立验收：解析预览、手动回退与搜索/保存分离。

只经 HTTP 路由与注入网关断言工单要求的外部行为，不依赖 ``NLParseService``
内部字段或某一种实现写法。全部离线：数据落在 ``D:/tmp`` 下的
``bh-delta-r16-*`` 临时目录，检索 runner 与模型网关都是记录型桩，不联网、
不读真实密钥、不触碰真实用户数据。
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_discovery, routes_nl
from src.discovery_service import DiscoveryService
from src.goal_service import GoalService
from src.model_gateway import GatewayError
from src.nl_parse_service import NLParseService
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class StubGateway:
    """记录解析请求，按队列返回固定结果或异常。"""

    def __init__(self, outcomes=None, *, delay: float = 0.0):
        self.outcomes = list(outcomes or [])
        self.delay = delay
        self.calls: list[dict] = []

    def invoke(self, request):
        self.calls.append(json.loads(json.dumps(request, ensure_ascii=False)))
        if self.delay:
            time.sleep(self.delay)
        outcome = (
            self.outcomes.pop(0)
            if self.outcomes
            else {
                "state": "settled",
                "result": {
                    "query": "Python",
                    "city": "深圳",
                    "min_monthly_cny": 20000,
                    "exclusions": ["外包"],
                    "unresolved": [],
                },
            }
        )
        if isinstance(outcome, BaseException):
            raise outcome
        return copy.deepcopy(outcome)


class ParseAcceptanceBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r16-ys25-accept-"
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

        prepared = WorkspaceStore().prepare()
        self.assertEqual(prepared["state"], "ready", prepared)
        self.db = self.data / "workspace.sqlite3"
        self.goals = GoalService()
        original_goals = server_app._goal_service
        server_app._goal_service = self.goals
        self.addCleanup(setattr, server_app, "_goal_service", original_goals)

        self.discovery_calls: list[dict] = []
        self.discovery = DiscoveryService(runner=self.runner)
        original_discovery = routes_discovery.get_discovery_service()
        routes_discovery.set_discovery_service(self.discovery)
        self.addCleanup(routes_discovery.set_discovery_service, original_discovery)

        self.gateway = StubGateway()
        self.parse_service = NLParseService(
            gateway=self.gateway, goal_service=self.goals
        )
        original_parse = routes_nl.get_nl_parse_service()
        routes_nl.set_nl_parse_service(self.parse_service)
        self.addCleanup(routes_nl.set_nl_parse_service, original_parse)
        self.client = TestClient(server_app.app)

    def runner(self, task):
        self.discovery_calls.append(dict(task))
        return {"status": "ok", "results": []}

    def use_service(self, service: NLParseService) -> NLParseService:
        self.parse_service = service
        routes_nl.set_nl_parse_service(service)
        return service

    def parse_http(self, text: str):
        return self.client.post("/api/discovery/parse", json={"text": text})

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def counts(self) -> dict[str, int]:
        with closing(self.connect()) as connection:
            tables = (
                "goals",
                "goal_versions",
                "goal_plans",
                "goal_change_receipts",
                "tasks",
            )
            return {
                table: int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in tables
            }

    def db_bytes_contain(self, marker: str) -> bool:
        return marker.encode("utf-8") in self.db.read_bytes()

    # ── YS-25 验收 ────────────────────────────────────────────────────────

    def test_parse_does_not_launch_discovery_or_write_goals(self):
        before = self.counts()
        response = self.parse_http(
            "深圳 Python，月薪至少两万，不考虑外包 SENTINEL-ORIGINAL-TEXT"
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["status"], "parsed")
        self.assertEqual(body["query"], "Python")
        self.assertTrue(body["preview_id"])
        self.assertEqual(self.discovery_calls, [])
        self.assertEqual(self.counts(), before)
        self.assertEqual(before["goals"], 0)
        self.assertFalse(self.db_bytes_contain("SENTINEL-ORIGINAL-TEXT"))

        self.assertEqual(len(self.gateway.calls), 1)
        request = self.gateway.calls[0]
        self.assertEqual(request["capability"], "parse")
        messages = request["payload"]["messages"]
        self.assertEqual(
            messages[-1]["content"],
            "深圳 Python，月薪至少两万，不考虑外包 SENTINEL-ORIGINAL-TEXT",
        )
        self.assertNotIn("resume_path", json.dumps(request["payload"]))

    def test_salary_without_unit_enters_unresolved_without_guessing(self):
        self.use_service(
            NLParseService(
                gateway=StubGateway(
                    [
                        {
                            "state": "settled",
                            "result": {
                                "query": "",
                                "city": "",
                                "min_monthly_cny": 25000,
                                "exclusions": [],
                                "unresolved": [],
                            },
                        },
                        {
                            "state": "settled",
                            "result": {
                                "query": "",
                                "city": "",
                                "min_monthly_cny": 25,
                                "exclusions": [],
                                "unresolved": [],
                            },
                        },
                    ]
                ),
                goal_service=self.goals,
            )
        )
        before = self.counts()
        for _ in range(2):
            response = self.parse_http("25以上")
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertTrue(body["ok"], body)
            self.assertIsNone(body["min_monthly_cny"])
            self.assertIn("min_monthly_cny", body["unresolved"])
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.discovery_calls, [])

    def test_timeout_and_over_budget_return_manual_fallback(self):
        self.use_service(
            NLParseService(
                gateway=StubGateway(delay=0.2),
                goal_service=self.goals,
                timeout=0.02,
            )
        )
        before = self.counts()
        timed_out = self.parse_http("深圳 Python，月薪至少两万")
        self.assertEqual(timed_out.status_code, 200, timed_out.text)
        body = timed_out.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["code"], "MANUAL_FALLBACK")
        self.assertEqual(body["status"], "manual_fallback")
        self.assertTrue(body["fallback"])
        self.assertIsNone(body["preview_id"])
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.discovery_calls, [])

        self.use_service(
            NLParseService(
                gateway=StubGateway(
                    [
                        GatewayError(
                            "INSUFFICIENT", "日额度不足", status_code=402
                        )
                    ]
                ),
                goal_service=self.goals,
            )
        )
        over_budget = self.parse_http("深圳 Python，月薪至少两万")
        self.assertEqual(over_budget.status_code, 200, over_budget.text)
        body = over_budget.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["code"], "MANUAL_FALLBACK")
        self.assertEqual(body["reason"], "INSUFFICIENT")
        self.assertTrue(body["fallback"])
        self.assertIsNone(body["preview_id"])
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.discovery_calls, [])

    def test_only_search_only_save_and_cancel_stay_separate(self):
        parsed_response = self.parse_http("深圳 Python，月薪至少两万，不考虑外包")
        self.assertEqual(parsed_response.status_code, 200, parsed_response.text)
        parsed = parsed_response.json()
        self.assertTrue(parsed["ok"], parsed)

        # 只搜不存：确认搜索只启动 discovery，不新增目标。
        before_search = self.counts()
        searched = self.client.post(
            "/api/discovery/search",
            json={
                "query": parsed["query"],
                "city": parsed["city"],
                "platforms": ["boss"],
                "min_monthly_cny": parsed["min_monthly_cny"],
            },
        )
        self.assertEqual(searched.status_code, 200, searched.text)
        searched_body = searched.json()
        self.assertTrue(searched_body["ok"], searched_body)
        waited = self.discovery.wait(searched_body["search_id"], timeout=5)
        self.assertEqual(waited["search_id"], searched_body["search_id"])
        self.assertEqual(len(self.discovery_calls), 1)
        self.assertEqual(self.counts()["goals"], before_search["goals"])

        # 只存不搜：保存目标不触发检索；同 request_id 双击只落一行。
        before_save = self.counts()
        save_payload = {
            "request_id": "ys25-accept-save-once",
            "title": "Python 后端",
            "platform": "boss",
            "query": parsed["query"],
            "city": parsed["city"],
            "hard_conditions": {
                "min_monthly_cny": parsed["min_monthly_cny"],
                "exclusions": parsed["exclusions"],
            },
        }
        saved = self.client.post("/api/goals", json=save_payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["ok"], saved.json())
        self.assertEqual(self.counts()["goals"], before_save["goals"] + 1)
        self.assertEqual(
            len(self.discovery_calls), 1, "保存目标不得触发检索"
        )
        replay = self.client.post("/api/goals", json=save_payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json().get("replayed"))
        self.assertEqual(
            replay.json()["goal"]["id"], saved.json()["goal"]["id"]
        )
        self.assertEqual(self.counts()["goals"], before_save["goals"] + 1)
        conflict = self.client.post(
            "/api/goals", json={**save_payload, "title": "另一个目标"}
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertFalse(conflict.json()["ok"])
        self.assertEqual(self.counts()["goals"], before_save["goals"] + 1)

        # 取消预览：只清内存，零写。
        second_preview = self.parse_http("上海 Java，月薪两万").json()
        self.assertTrue(second_preview["ok"], second_preview)
        before_cancel = self.counts()
        cancelled = self.client.delete(
            f"/api/discovery/parse/{second_preview['preview_id']}"
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertTrue(cancelled.json()["cancelled"])
        self.assertEqual(self.counts(), before_cancel)
        again = self.client.delete(
            f"/api/discovery/parse/{second_preview['preview_id']}"
        )
        self.assertFalse(again.json()["cancelled"])
        self.assertEqual(self.counts(), before_cancel)
        self.assertEqual(len(self.discovery_calls), 1)

    def test_disabling_parse_does_not_affect_existing_goals(self):
        created = self.client.post(
            "/api/goals",
            json={
                "request_id": "ys25-disable-target",
                "title": "已存目标",
                "platform": "boss",
                "query": "Python",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        goal = created.json()["goal"]

        before = self.counts()
        self.parse_service.set_enabled(False)
        status = self.client.get("/api/discovery/parse/status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertFalse(status.json()["enabled"])
        calls_before = len(self.gateway.calls)
        disabled = self.parse_http("深圳 Python，月薪至少两万")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        body = disabled.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["code"], "MANUAL_FALLBACK")
        self.assertEqual(body["reason"], "PARSE_DISABLED")
        self.assertIsNone(body["preview_id"])
        self.assertEqual(len(self.gateway.calls), calls_before)
        self.assertEqual(self.discovery_calls, [])
        self.assertEqual(self.counts(), before)

        listed = self.client.get("/api/goals")
        self.assertEqual(listed.status_code, 200, listed.text)
        stored = next(
            item for item in listed.json()["goals"] if item["id"] == goal["id"]
        )
        self.assertEqual(stored["title"], "已存目标")
        versions = self.client.get(f"/api/goals/{goal['id']}/versions")
        self.assertEqual(versions.status_code, 200, versions.text)
        self.assertEqual(len(versions.json()["versions"]), 1)


if __name__ == "__main__":
    unittest.main()
