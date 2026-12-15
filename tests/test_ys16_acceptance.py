"""YS-16 独立验收：预算并发、回退、缓存、未知占用、账本脱敏与迁移。

全部离线运行：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向 ``D:/tmp`` 下的
独立目录，供应商只使用 :class:`FakeProvider`，不读取真实凭据，也不发起网络请求。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src.goal_service import GoalService
from src.model_gateway import (
    FakeProvider,
    GatewayError,
    ModelGateway,
    ProviderUnavailable,
)
from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000  # 2027-01-15 08:00:00 UTC
PRICE = {"inputMicroPer1k": 0, "outputMicroPer1k": 1000}

LEGACY_MIGRATIONS = (
    "0001_workspace_baseline.sql",
    "0002_goals.sql",
    "0003_history.sql",
    "0004_tasks.sql",
    "0005_approvals.sql",
    "0008_history_route_platform.sql",
    "0009_scheduler.sql",
    "0010_evaluations.sql",
    "0011_runtime.sql",
    "0012_library.sql",
    "0013_workbench.sql",
)
TARGET_MIGRATIONS = ("0014_model_charges.sql", "0015_preference_history.sql")
SOURCE_MIGRATIONS = Path(workspace_store.MIGRATIONS_DIR)


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class GatewayAcceptanceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r12-ys16-"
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
        self.primary = FakeProvider("primary", "m1", usage={"outputUnits": 60})
        self.fallback = FakeProvider("fallback", "m2", usage={"outputUnits": 60})
        self.gateway = self.make_gateway()

    def make_gateway(
        self,
        *,
        clock: Clock | None = None,
        primary: FakeProvider | None = None,
        fallback: FakeProvider | None = None,
        daily: int = 100_000,
        monthly: int = 100_000,
        goal: int = 100_000,
        fallback_authorized: bool = False,
    ) -> ModelGateway:
        providers = {
            "primary": primary or self.primary,
            "fallback": fallback or self.fallback,
        }
        gateway = ModelGateway(
            clock=clock or self.clock,
            provider_factory=lambda name, _config: providers[name],
        )
        gateway.authorize({
            "providers": {
                "primary": {
                    "model": "m1",
                    "capabilities": ["match"],
                    **PRICE,
                },
                "fallback": {
                    "model": "m2",
                    "capabilities": ["match"],
                    **PRICE,
                },
            },
            "routes": {"primary": "primary", "fallback": "fallback"},
            "authorized": {
                "primary": True,
                "fallback": fallback_authorized,
            },
            "limits": {
                "dailyMicro": daily,
                "monthlyMicro": monthly,
                "goalMicro": goal,
            },
            "goalLimits": {},
        })
        return gateway

    def request(
        self,
        request_id: str = "r1",
        *,
        payload: dict | None = None,
        resume: str = "cv1",
        prompt: str = "p1",
    ) -> dict:
        return {
            "requestId": request_id,
            "goalId": self.goal["id"],
            "version": 1,
            "capability": "match",
            "resumeVersion": resume,
            "promptVersion": prompt,
            "maxOutput": 100,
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

    def test_each_period_budget_allows_one_of_two_concurrent_requests(self):
        for limit_name, limits in (
            ("day", {"daily": 100, "monthly": 100_000, "goal": 100_000}),
            ("month", {"daily": 100_000, "monthly": 100, "goal": 100_000}),
            ("goal", {"daily": 100_000, "monthly": 100_000, "goal": 100}),
        ):
            with self.subTest(limit=limit_name):
                self.clear_charges()
                primary = FakeProvider(
                    "primary", "m1", usage={"outputUnits": 60}, delay=0.1
                )
                gateway = self.make_gateway(primary=primary, **limits)
                barrier = threading.Barrier(2)
                results: list[dict] = []
                errors: list[GatewayError] = []
                lock = threading.Lock()

                def invoke(request_id: str) -> None:
                    barrier.wait()
                    try:
                        result = gateway.invoke(self.request(request_id))
                    except GatewayError as exc:
                        with lock:
                            errors.append(exc)
                    else:
                        with lock:
                            results.append(result)

                threads = [
                    threading.Thread(target=invoke, args=(f"req-{limit_name}-{index}",))
                    for index in (1, 2)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=20)

                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(len(results), 1)
                self.assertEqual(len(primary.calls), 1)
                self.assertEqual(len(errors), 1)
                self.assertEqual(errors[0].code, "INSUFFICIENT")
                self.assertEqual(errors[0].extra["limit"], limit_name)
                self.assertGreater(errors[0].extra["shortfallMicro"], 0)
                self.assertEqual(
                    [row["state"] for row in self.rows(
                        "SELECT state FROM model_charges"
                    )],
                    ["settled"],
                )

    def test_unauthorized_fallback_stays_idle_until_authorized(self):
        primary = FakeProvider(
            "primary",
            "m1",
            error=ProviderUnavailable("明确未计费"),
            usage={"outputUnits": 60},
        )
        fallback = FakeProvider("fallback", "m2", usage={"outputUnits": 60})
        gateway = self.make_gateway(
            primary=primary,
            fallback=fallback,
            fallback_authorized=False,
        )

        with self.assertRaises(GatewayError) as caught:
            gateway.invoke(self.request())

        self.assertEqual(caught.exception.code, "PROVIDER_UNAVAILABLE")
        self.assertEqual(fallback.calls, [])
        self.assertEqual(
            [row["state"] for row in self.rows(
                "SELECT state FROM model_charges ORDER BY attempt"
            )],
            ["released"],
        )

        gateway.authorize({"authorized": {"fallback": True}})
        result = gateway.invoke(self.request())

        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["provider"], "fallback")
        self.assertEqual(len(fallback.calls), 1)
        self.assertEqual(
            [row["state"] for row in self.rows(
                "SELECT state FROM model_charges ORDER BY attempt"
            )],
            ["released", "released", "settled"],
        )

    def test_resume_and_prompt_version_changes_miss_cache(self):
        gateway = self.make_gateway()
        first = gateway.invoke(self.request("r1"))
        cached = gateway.invoke(self.request("r2"))
        after_resume = gateway.invoke(self.request("r3", resume="cv2"))
        after_prompt = gateway.invoke(self.request("r4", prompt="p2"))

        self.assertFalse(first["cached"])
        self.assertTrue(cached["cached"])
        self.assertFalse(after_resume["cached"])
        self.assertFalse(after_prompt["cached"])
        self.assertEqual(len(self.primary.calls), 3)

    def test_timeout_hold_survives_restart_without_second_call(self):
        primary = FakeProvider(
            "primary",
            "m1",
            error=TimeoutError("模拟超时"),
            usage={"outputUnits": 60},
        )
        gateway = self.make_gateway(primary=primary)
        first = gateway.invoke(self.request())

        self.assertEqual(first["state"], "unknown")
        restarted = self.make_gateway(primary=primary)
        second = restarted.invoke(self.request())

        self.assertEqual(second["state"], "unknown")
        self.assertEqual(len(primary.calls), 1)
        row = self.rows("SELECT state, held, actual FROM model_charges")[0]
        self.assertEqual((row["state"], row["held"], row["actual"]), ("unknown", 100, None))
        usage = restarted.usage()
        self.assertEqual(usage["day"]["heldMicro"], 100)
        self.assertEqual(usage["day"]["settledMicro"], 0)

    def test_cross_month_settlement_uses_reservation_period_once(self):
        month_end = int(datetime(2027, 3, 1, tzinfo=timezone.utc).timestamp()) - 5
        clock = Clock(month_end)
        primary = FakeProvider("primary", "m1", usage={"outputUnits": 60})
        primary.on_call = lambda: clock.advance(10)
        gateway = self.make_gateway(clock=clock, primary=primary)

        result = gateway.invoke(self.request())

        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["actualMicro"], 60)
        row = self.rows("SELECT started_at FROM model_charges")[0]
        self.assertLess(
            row["started_at"],
            int(datetime(2027, 3, 1, tzinfo=timezone.utc).timestamp()),
        )
        self.assertEqual(gateway.usage()["month"]["settledMicro"], 0)

        repeated = gateway.settle("r1", 1, 999)
        self.assertEqual(repeated["state"], "settled")
        self.assertEqual(repeated["actualMicro"], 60)
        self.assertEqual(len(primary.calls), 1)

    def test_ledger_contains_neither_key_nor_resume_nor_prompt_body(self):
        key_marker = "SENTINEL-KEY-8f3a"
        resume_marker = "SENTINEL-RESUME-2d7c"
        prompt_marker = "SENTINEL-PROMPT-6b1e"
        gateway = self.make_gateway()

        result = gateway.invoke(self.request(payload={
            "prompt": prompt_marker,
            "resume": resume_marker,
            "apiKey": key_marker,
        }))

        self.assertEqual(result["state"], "settled")
        row = self.rows("SELECT * FROM model_charges")[0]
        stored = " ".join(str(value) for value in tuple(row))
        for marker in (key_marker, resume_marker, prompt_marker):
            self.assertNotIn(marker, stored)
        self.assertEqual(len(row["input_hash"]), 64)
        int(row["input_hash"], 16)


class MigrationAcceptanceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r12-migrations-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.migrations = self.root / "migrations"
        self.migrations.mkdir()
        env = {
            "BOSS_DATA_DIR": str(self.data),
            "BOSS_APPDATA_DIR": str(self.root / "appdata"),
            "PYTHONIOENCODING": "utf-8",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            workspace_store, "MIGRATIONS_DIR", self.migrations
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = self.data / "workspace.sqlite3"

    def copy_migrations(self, names: tuple[str, ...]) -> None:
        for name in names:
            shutil.copyfile(SOURCE_MIGRATIONS / name, self.migrations / name)

    def versions(self) -> list[int]:
        with closing(sqlite3.connect(self.db)) as connection:
            return [
                int(row[0])
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]

    def tables(self) -> set[str]:
        with closing(sqlite3.connect(self.db)) as connection:
            return {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }

    def goal_title(self, goal_id: str) -> str:
        with closing(sqlite3.connect(self.db)) as connection:
            row = connection.execute(
                "SELECT title FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        self.assertIsNotNone(row)
        return str(row[0])

    def test_fresh_database_applies_0014_and_0015_in_packaged_order(self):
        self.copy_migrations(LEGACY_MIGRATIONS + TARGET_MIGRATIONS)
        result = WorkspaceStore().prepare()

        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            self.versions(),
            [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15],
        )
        self.assertTrue({"model_charges", "preference_history"}.issubset(self.tables()))

    def test_legacy_database_appends_0014_and_0015_without_losing_goal(self):
        self.copy_migrations(LEGACY_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13])
        goal = GoalService().create({"title": "保留的旧目标", "platform": "boss"})

        self.copy_migrations(TARGET_MIGRATIONS)
        upgraded = WorkspaceStore().prepare()

        self.assertEqual(upgraded["state"], "ready", upgraded)
        self.assertEqual(upgraded["applied"], [14, 15])
        self.assertIsNotNone(upgraded["backup_id"])
        self.assertEqual(
            self.versions(),
            [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15],
        )
        self.assertTrue({"model_charges", "preference_history"}.issubset(self.tables()))
        self.assertEqual(self.goal_title(goal["id"]), "保留的旧目标")

    def test_failed_post_commit_check_restores_backup_and_keeps_version_13(self):
        self.copy_migrations(LEGACY_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        goal = GoalService().create({"title": "回退后仍存在", "platform": "boss"})
        self.copy_migrations(TARGET_MIGRATIONS)

        with mock.patch.object(
            workspace_store.WorkspaceStore,
            "_validate_after_commit",
            side_effect=workspace_store.StoreError(
                "DB_INTEGRITY_FAILED", "独立验收注入"
            ),
        ):
            failed = WorkspaceStore().prepare()

        self.assertEqual(failed["state"], "restored", failed)
        self.assertEqual(failed["error"], "POST_COMMIT_CHECK_FAILED")
        self.assertIsNotNone(failed["backup_id"])
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13])
        self.assertNotIn("model_charges", self.tables())
        self.assertNotIn("preference_history", self.tables())
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")
        self.assertEqual(
            len(list((self.data / "backups").glob("*.sqlite3"))),
            1,
        )
        self.assertEqual(len(list(self.data.glob("workspace.sqlite3.failed-*"))), 1)

        retried = WorkspaceStore().prepare()
        self.assertEqual(retried["state"], "ready", retried)
        self.assertEqual(retried["applied"], [14, 15])
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")


if __name__ == "__main__":
    unittest.main()
