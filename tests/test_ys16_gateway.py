"""YS-16：模型网关与预算账本。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包
内真实的 ``0014_model_charges.sql``；供应商一律是 :class:`FakeProvider`，
不读真实密钥、不发任何外部请求。价格按「输出每 1k 微元 1000」配置，
``maxOutput=100`` 时一次预占正好 100 微元，额度断言可以直接读。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_ai_gateway
from src.goal_service import GoalService
from src.model_gateway import (
    FakeProvider,
    GatewayError,
    ModelGateway,
    ProviderUnavailable,
)
from src.storage.workspace_store import WorkspaceStore, load_migrations

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000  # 2027-01-15 08:00:00 UTC，月中，方便构造跨月场景
PRICE = {"inputMicroPer1k": 0, "outputMicroPer1k": 1000}


class Clock:
    """可推进的假时钟；与 YS-13 测试不同，默认不自动前进。"""

    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class GatewayFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r11-ys16-"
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

        self.db_path = self.data / "workspace.sqlite3"
        self.goal = GoalService().create({"title": "后端工程师", "platform": "boss"})
        self.clock = Clock()
        self.provider_a = FakeProvider("mockA", "m1", usage={"outputUnits": 60})
        self.provider_b = FakeProvider("mockB", "m2", usage={"outputUnits": 60})
        self.gateway = self.new_gateway()
        self.configure()

    def new_gateway(self, clock: Clock | None = None) -> ModelGateway:
        providers = {"mockA": self.provider_a, "mockB": self.provider_b}
        return ModelGateway(
            clock=clock or self.clock,
            provider_factory=lambda name, _config: providers[name],
        )

    def configure(
        self,
        gateway: ModelGateway | None = None,
        *,
        daily: int = 100_000,
        monthly: int = 100_000,
        goal: int = 100_000,
        fallback_authorized: bool = False,
        goal_limits: dict | None = None,
    ) -> None:
        (gateway or self.gateway).authorize({
            "providers": {
                "mockA": {"model": "m1", "capabilities": ["match"], **PRICE},
                "mockB": {"model": "m2", "capabilities": ["match"], **PRICE},
            },
            "routes": {"primary": "mockA", "fallback": "mockB"},
            "authorized": {"mockA": True, "mockB": fallback_authorized},
            "limits": {"dailyMicro": daily, "monthlyMicro": monthly, "goalMicro": goal},
            "goalLimits": goal_limits or {},
        })

    def request(
        self,
        request_id: str = "r1",
        *,
        payload: dict | None = None,
        max_output: int = 100,
        resume: str = "cv1",
        prompt: str = "p1",
        capability: str = "match",
        version: int = 1,
    ) -> dict:
        return {
            "requestId": request_id,
            "goalId": self.goal["id"],
            "version": version,
            "capability": capability,
            "resumeVersion": resume,
            "promptVersion": prompt,
            "maxOutput": max_output,
            "payload": {"prompt": "hello"} if payload is None else payload,
        }

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(str(self.db_path))) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()

    def clear_charges(self) -> None:
        with closing(sqlite3.connect(str(self.db_path))) as connection:
            connection.execute("DELETE FROM model_charges")
            connection.commit()

    def charge_states(self) -> list[str]:
        return [row["state"] for row in self.rows(
            "SELECT state FROM model_charges ORDER BY request_id, attempt"
        )]


class InvokeSuccessTest(GatewayFixture):
    def test_single_model_settles_and_returns_result(self):
        result = self.gateway.invoke(self.request(payload={"prompt": "hello"}))

        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["provider"], "mockA")
        self.assertEqual(result["model"], "m1")
        self.assertEqual(result["reservedMicro"], 100)
        self.assertEqual(result["actualMicro"], 60)
        self.assertFalse(result["cached"])
        self.assertEqual(result["result"], {"ok": True})
        self.assertEqual(len(self.provider_a.calls), 1)
        self.assertEqual(self.provider_b.calls, [])
        self.assertEqual(self.charge_states(), ["settled"])

        usage = self.gateway.usage()
        self.assertEqual(usage["day"]["settledMicro"], 60)
        self.assertEqual(usage["day"]["heldMicro"], 0)
        self.assertEqual(usage["month"]["settledMicro"], 60)

    def test_same_request_same_content_returns_existing_without_call(self):
        first = self.gateway.invoke(self.request("r1"))
        second = self.gateway.invoke(self.request("r1"))

        self.assertEqual(second["state"], first["state"])
        self.assertEqual(len(self.provider_a.calls), 1)
        self.assertEqual(len(self.rows("SELECT * FROM model_charges")), 1)

    def test_same_request_different_content_conflicts(self):
        self.gateway.invoke(self.request("r1", payload={"prompt": "hello"}))

        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request("r1", payload={"prompt": "different"}))

        self.assertEqual(caught.exception.code, "REQUEST_CONFLICT")
        self.assertEqual(len(self.provider_a.calls), 1)


class BudgetTest(GatewayFixture):
    def test_each_limit_allows_exactly_one_of_two_concurrent_requests(self):
        for name, limits in (
            ("day", {"daily": 100, "monthly": 100_000, "goal": 100_000}),
            ("month", {"daily": 100_000, "monthly": 100, "goal": 100_000}),
            ("goal", {"daily": 100_000, "monthly": 100_000, "goal": 100}),
        ):
            with self.subTest(limit=name):
                self.clear_charges()
                self.provider_a = FakeProvider(
                    "mockA", "m1", usage={"outputUnits": 60}, delay=0.1
                )
                self.gateway = self.new_gateway()
                self.configure(**limits)

                barrier = threading.Barrier(2)
                results: list[dict] = []
                errors: list[GatewayError] = []
                lock = threading.Lock()

                def worker(request_id: str) -> None:
                    barrier.wait()
                    try:
                        payload = self.gateway.invoke(self.request(request_id))
                    except GatewayError as exc:
                        with lock:
                            errors.append(exc)
                    else:
                        with lock:
                            results.append(payload)

                threads = [
                    threading.Thread(target=worker, args=(f"r-{name}-{index}",))
                    for index in (1, 2)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=20)

                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(len(results), 1)
                self.assertEqual(len(self.provider_a.calls), 1)
                self.assertEqual(len(errors), 1)
                self.assertEqual(errors[0].code, "INSUFFICIENT")
                self.assertEqual(errors[0].extra["limit"], name)
                self.assertGreater(errors[0].extra["shortfallMicro"], 0)
                if name != "goal":
                    self.assertIsNotNone(errors[0].extra["resetAt"])
                self.assertEqual(
                    [row["state"] for row in self.rows(
                        "SELECT state FROM model_charges"
                    )],
                    ["settled"],
                )

    def test_zero_limits_reject_without_any_call(self):
        self.configure(daily=0, monthly=0, goal=0)

        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request())

        self.assertEqual(caught.exception.code, "INSUFFICIENT")
        self.assertEqual(caught.exception.extra["limit"], "day")
        self.assertEqual(self.provider_a.calls, [])
        self.assertEqual(self.rows("SELECT * FROM model_charges"), [])

    def test_goal_version_mismatch_rejects_before_call(self):
        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request(version=2))

        self.assertEqual(caught.exception.code, "VERSION_MISMATCH")
        self.assertEqual(caught.exception.extra["currentVersion"], 1)
        self.assertEqual(self.provider_a.calls, [])


class FallbackTest(GatewayFixture):
    def test_unauthorized_fallback_has_zero_calls_and_reauthorize_represerves(self):
        self.provider_a.error = ProviderUnavailable("503 明确未计费")

        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request())

        self.assertEqual(caught.exception.code, "PROVIDER_UNAVAILABLE")
        self.assertEqual(self.provider_b.calls, [])
        self.assertEqual(self.charge_states(), ["released"])

        self.configure(fallback_authorized=True)
        result = self.gateway.invoke(self.request())

        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["provider"], "mockB")
        self.assertEqual(len(self.provider_b.calls), 1)
        self.assertEqual(self.charge_states(), ["released", "released", "settled"])


class CacheTest(GatewayFixture):
    def test_cache_hit_and_version_changes_miss(self):
        first = self.gateway.invoke(self.request("r1"))
        second = self.gateway.invoke(self.request("r2"))

        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["actualMicro"], 0)
        self.assertEqual(len(self.provider_a.calls), 1)

        self.gateway.invoke(self.request("r3", resume="cv2"))
        self.assertEqual(len(self.provider_a.calls), 2)

        self.gateway.invoke(self.request("r4", prompt="p2"))
        self.assertEqual(len(self.provider_a.calls), 3)

    def test_unauthorized_provider_never_serves_cache(self):
        self.gateway.invoke(self.request("r1"))
        self.configure(daily=100_000, monthly=100_000, goal=100_000)
        self.gateway.authorize({"authorized": {"mockA": False}})

        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request("r2"))

        self.assertEqual(caught.exception.code, "UNAUTHORIZED")
        self.assertEqual(len(self.provider_a.calls), 1)


class FailureAndRecoveryTest(GatewayFixture):
    def test_provider_error_becomes_unknown_and_is_not_retried(self):
        self.provider_a.error = TimeoutError("timed out")

        result = self.gateway.invoke(self.request())

        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["reservedMicro"], 100)
        self.assertIsNone(result["actualMicro"])
        self.assertEqual(len(self.provider_a.calls), 1)
        self.assertEqual(self.charge_states(), ["unknown"])

        again = self.gateway.invoke(self.request())
        self.assertEqual(again["state"], "unknown")
        self.assertEqual(len(self.provider_a.calls), 1)

        usage = self.gateway.usage()
        self.assertEqual(usage["day"]["heldMicro"], 100)
        self.assertEqual(usage["day"]["settledMicro"], 0)

    def test_restart_turns_held_into_unknown_and_keeps_reservation(self):
        with closing(sqlite3.connect(str(self.db_path))) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO model_charges("
                "request_id, attempt, goal_id, input_hash, provider, model, "
                "started_at, held, actual, state"
                ") VALUES('crashed', 1, ?, ?, 'mockA', 'm1', ?, 60, NULL, 'held')",
                (self.goal["id"], "a" * 64, T0 - 100),
            )
            connection.commit()

        restarted = self.new_gateway(clock=Clock(T0 + 50))
        usage = restarted.usage()

        row = self.rows("SELECT state, held FROM model_charges WHERE request_id='crashed'")[0]
        self.assertEqual((row["state"], row["held"]), ("unknown", 60))
        self.assertEqual(usage["day"]["heldMicro"], 60)

    def test_cross_month_delayed_settlement_uses_reservation_period(self):
        month_end = int(datetime(2027, 3, 1, tzinfo=timezone.utc).timestamp()) - 5
        clock = Clock(month_end)
        self.provider_a.on_call = lambda: clock.advance(10)  # 结算时已跨月
        gateway = self.new_gateway(clock=clock)
        self.configure(gateway)

        result = gateway.invoke(self.request())

        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["actualMicro"], 60)
        row = self.rows("SELECT started_at FROM model_charges")[0]
        self.assertLess(row["started_at"], int(datetime(
            2027, 3, 1, tzinfo=timezone.utc
        ).timestamp()))
        usage = gateway.usage()
        self.assertEqual(usage["month"]["settledMicro"], 0)

        # 重复回调：不改金额、不再外呼。
        again = gateway.settle("r1", 1, 999)
        self.assertEqual(again["state"], "settled")
        self.assertEqual(again["actualMicro"], 60)
        self.assertEqual(len(self.provider_a.calls), 1)

    def test_over_estimate_charges_actual_and_freezes_provider(self):
        self.provider_a.usage = {"outputUnits": 150}  # 实际 150 > 预占 100

        result = self.gateway.invoke(self.request())

        self.assertEqual(result["actualMicro"], 150)
        config = self.gateway.gateway_config()
        self.assertEqual(config["frozen"], ["mockA"])

        with self.assertRaises(GatewayError) as caught:
            self.gateway.invoke(self.request("r2", payload={"prompt": "other"}))
        self.assertEqual(caught.exception.code, "UNAUTHORIZED")


class LedgerPrivacyTest(GatewayFixture):
    def test_charges_table_stores_no_secret_resume_or_prompt_body(self):
        secret = "sk-SECRET-TOKEN-123456"
        resume_body = "简历正文-不应入库"
        prompt_body = "提示词正文-不应入库"
        result = self.gateway.invoke(self.request(
            payload={"prompt": prompt_body, "resume": resume_body, "apiKey": secret},
        ))
        self.assertEqual(result["state"], "settled")

        row = self.rows("SELECT * FROM model_charges")[0]
        flattened = " ".join(str(value) for value in tuple(row))
        for marker in (secret, resume_body, prompt_body):
            self.assertNotIn(marker, flattened)
        self.assertEqual(len(row["input_hash"]), 64)
        int(row["input_hash"], 16)  # 必须是十六进制摘要

    def test_authorize_never_returns_credentials(self):
        self.configure()
        config = self.gateway.gateway_config()
        flattened = json.dumps(config, ensure_ascii=False)
        self.assertNotIn("api_key", flattened)
        self.assertNotIn("apiKey", flattened)


class GatewayMigrationTest(unittest.TestCase):
    def test_fresh_database_has_model_charges_and_indexes(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r11-ys16-migration-"
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {
            "BOSS_DATA_DIR": str(root / "data"),
            "BOSS_APPDATA_DIR": str(root / "appdata"),
        }
        with mock.patch.dict(os.environ, env):
            result = WorkspaceStore().prepare()
            self.assertEqual(result["state"], "ready", result)
            self.assertIn(14, result["applied"])
            self.assertIn(14, [migration.version for migration in load_migrations()])

        with closing(
            sqlite3.connect(str(root / "data" / "workspace.sqlite3"))
        ) as connection:
            columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(model_charges)"
                )
            }
            indexes = {
                row[1] for row in connection.execute(
                    "PRAGMA index_list(model_charges)"
                )
            }
            self.assertTrue({
                "request_id", "attempt", "goal_id", "input_hash", "provider",
                "model", "started_at", "held", "actual", "state",
            }.issubset(columns))
            self.assertTrue({"charges_time", "charges_goal"}.issubset(indexes))

    def test_state_and_actual_must_agree(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r11-ys16-constraints-"
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {
            "BOSS_DATA_DIR": str(root / "data"),
            "BOSS_APPDATA_DIR": str(root / "appdata"),
        }
        with mock.patch.dict(os.environ, env):
            WorkspaceStore().prepare()
            with closing(
                sqlite3.connect(str(root / "data" / "workspace.sqlite3"))
            ) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute(
                    "INSERT INTO goals(id, title, platform, hard_conditions, "
                    "status, version, created_at, updated_at) "
                    "VALUES('g1', 'g1', 'p1', '{}', 'active', 1, 1, 1)"
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        "INSERT INTO model_charges(request_id, attempt, goal_id, "
                        "input_hash, provider, model, started_at, held, actual, state) "
                        "VALUES('r1', 1, 'g1', 'x', 'p', 'm', 1, 10, 10, 'held')"
                    )
                connection.rollback()


class GatewayApiTest(GatewayFixture):
    def setUp(self):
        super().setUp()
        self.configure()
        original = routes_ai_gateway.gateway
        routes_ai_gateway.gateway = self.gateway
        self.addCleanup(setattr, routes_ai_gateway, "gateway", original)
        self.client = TestClient(server_app.app)

    def test_get_put_gateway_and_usage(self):
        response = self.client.get("/api/ai/gateway")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["gateway"]["authorized"]["mockA"])
        self.assertNotIn("apiKey", json.dumps(body))

        updated = self.client.put(
            "/api/ai/gateway",
            json={"limits": {"dailyMicro": 5000}, "goalLimits": {self.goal["id"]: 700}},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        gateway_body = updated.json()["gateway"]
        self.assertEqual(gateway_body["limits"]["dailyMicro"], 5000)
        self.assertEqual(gateway_body["goalLimits"][self.goal["id"]], 700)

        self.gateway.invoke(self.request())
        usage = self.client.get("/api/ai/usage")
        self.assertEqual(usage.status_code, 200, usage.text)
        usage_body = usage.json()["usage"]
        self.assertEqual(usage_body["day"]["settledMicro"], 60)
        self.assertTrue(usage_body["utc"])
        self.assertEqual(usage_body["goals"][0]["goalId"], self.goal["id"])

        invalid = self.client.put(
            "/api/ai/gateway", json={"limits": {"dailyMicro": -1}}
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(invalid.json()["code"], "INVALID_FIELD")


if __name__ == "__main__":
    unittest.main()
