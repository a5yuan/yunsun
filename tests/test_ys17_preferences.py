"""YS-17：结构化记忆与偏好。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包
内真实的 ``0015_preference_history.sql``；假时钟 + 假岗位，不调用模型、向量库
或任何外部服务。
"""
from __future__ import annotations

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
from server import routes_preferences
from src.goal_service import GoalService
from src.preference_service import (
    MONTH_SECONDS,
    PreferenceError,
    PreferenceService,
)
from src.storage.workspace_store import WorkspaceStore, load_migrations

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class FakeClock:
    """可精确控制时间；与 YS-17 的观察时间断言同口径。"""

    def __init__(self, now: int = 1_800_000_000):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class PreferenceBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r11-ys17-"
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

        self.db = self.data / "workspace.sqlite3"
        prepared = WorkspaceStore().prepare()
        self.assertEqual(prepared["state"], "ready", prepared)

        self.clock = FakeClock()
        self.goals = GoalService()
        self.goal = self.goals.create({"title": "后端工程师", "platform": "boss"})
        self.service = PreferenceService(clock=self.clock)
        self.job_id = "job-ys17-0001"
        self.add_job(self.job_id)

    def add_job(self, job_id: str) -> None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', ?, '后端工程师', ?)",
                (job_id, job_id, int(time.time())),
            )
            connection.commit()

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()

    def record(
        self,
        *,
        goal_id: str | None = None,
        feedback_id: str = "f1",
        key: str = "work_mode",
        value: str = "混合办公",
        confidence: float = 0.8,
        job_id: str | None = None,
        observed_at: int | None = None,
    ) -> dict:
        return self.service.record_feedback(
            goal_id or self.goal["id"],
            feedback_id,
            key,
            value,
            confidence,
            job_id=self.job_id if job_id is None else job_id,
            observed_at=observed_at,
        )

    def enable_learning(self) -> None:
        result = self.service.set_learning(True)
        self.assertTrue(result["learning"])


class PreferenceServiceTest(PreferenceBase):
    def test_migration_and_no_fulltext_dependency(self):
        versions = [migration.version for migration in load_migrations()]
        self.assertIn(15, versions)
        with closing(sqlite3.connect(self.db)) as connection:
            kind = connection.execute(
                "SELECT type FROM sqlite_master WHERE name = 'preference_history'"
            ).fetchone()[0]
            self.assertEqual(kind, "table")
            virtual = connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'"
            ).fetchall()
            self.assertEqual(virtual, [])
            index = connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND name = 'pref_lookup'"
            ).fetchone()
            self.assertIsNotNone(index)
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM preference_history "
                "WHERE goal_id = ? AND pref_key = ? ORDER BY observed_at",
                (self.goal["id"], "work_mode"),
            ).fetchall()
        self.assertTrue(
            any("pref_lookup" in str(row[-1]) for row in plan), plan
        )

    def test_learning_defaults_off(self):
        self.assertEqual(
            self.service.learning(), {"learning": False, "enabled_at": None}
        )

    def test_weight_decay_and_future_time(self):
        now = self.clock.now
        self.assertAlmostEqual(
            PreferenceService.weight(0.8, now, now + MONTH_SECONDS), 0.4, places=9
        )
        with self.assertRaises(PreferenceError) as future:
            PreferenceService.weight(0.8, now, now - 1)
        self.assertEqual(future.exception.code, "INVALID_TIME")
        with self.assertRaises(PreferenceError) as bad:
            PreferenceService.weight(1.2, now, now)
        self.assertEqual(bad.exception.code, "INVALID_FIELD")

    def test_record_feedback_evidence_and_idempotency(self):
        with self.assertRaises(PreferenceError) as disabled:
            self.record()
        self.assertEqual(disabled.exception.code, "LEARNING_DISABLED")
        self.assertEqual(self.rows("SELECT * FROM preference_history"), [])

        self.enable_learning()
        entry = self.record()
        self.assertEqual(entry["revision"], 1)
        self.assertEqual(entry["kind"], "inferred")
        self.assertEqual(entry["value"], "混合办公")
        self.assertEqual(entry["confidence"], 0.8)
        self.assertEqual(entry["observed_at"], self.clock.now)
        self.assertEqual(
            entry["source"],
            {"job_id": self.job_id, "feedback_id": "f1", "available": True},
        )
        listed = self.service.list(self.goal["id"])
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], entry["id"])

        repeated = self.record()
        self.assertEqual(repeated["id"], entry["id"])
        self.assertEqual(repeated["revision"], 1)
        self.assertEqual(
            self.rows(
                "SELECT COUNT(*) AS count FROM preference_history WHERE feedback_id = 'f1'"
            )[0]["count"],
            1,
        )

        confirmed = self.service.confirm(self.goal["id"], entry["id"], 1)
        self.assertEqual(confirmed["revision"], 2)
        repeated_after_confirm = self.record()
        self.assertEqual(repeated_after_confirm["revision"], 2)
        self.assertEqual(repeated_after_confirm["kind"], "confirmed")
        self.assertEqual(
            self.rows(
                "SELECT COUNT(*) AS count FROM preference_history WHERE feedback_id = 'f1'"
            )[0]["count"],
            2,
        )

        with self.assertRaises(PreferenceError) as changed:
            self.record(value="现场办公")
        self.assertEqual(changed.exception.code, "CONFLICT")
        self.assertEqual(changed.exception.extra["current_revision"], 2)

    def test_thirty_day_decay_and_low_weight(self):
        self.enable_learning()
        self.record(confidence=0.8)
        self.clock.advance(MONTH_SECONDS)
        entry = self.service.list(self.goal["id"])[0]
        self.assertAlmostEqual(entry["weight"], 0.4, places=9)
        self.assertTrue(entry["usable"])
        self.assertEqual(len(self.service.ranked(self.goal["id"])), 1)

        self.clock.advance(MONTH_SECONDS)
        entry = self.service.list(self.goal["id"])[0]
        self.assertAlmostEqual(entry["weight"], 0.2, places=9)

        self.clock.advance(31 * 86400)
        entry = self.service.list(self.goal["id"])[0]
        self.assertLess(entry["weight"], 0.1)
        self.assertFalse(entry["usable"])
        self.assertIn("LOW_WEIGHT", entry["blocked_by"])
        self.assertEqual(self.service.ranked(self.goal["id"]), [])

    def test_revision_conflict_keeps_input(self):
        self.enable_learning()
        entry = self.record()
        confirmed = self.service.confirm(self.goal["id"], entry["id"], 1)
        self.assertEqual(confirmed["revision"], 2)
        self.assertEqual(confirmed["kind"], "confirmed")

        with self.assertRaises(PreferenceError) as conflict:
            self.service.change(
                self.goal["id"], entry["id"], 1, "confirm", "远程办公"
            )
        self.assertEqual(conflict.exception.code, "CONFLICT")
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(conflict.exception.extra["current_revision"], 2)
        self.assertEqual(
            self.rows(
                "SELECT COUNT(*) AS count FROM preference_history WHERE entry_id = ?",
                (entry["id"],),
            )[0]["count"],
            2,
        )
        self.assertEqual(self.service.list(self.goal["id"])[0]["value"], "混合办公")

    def test_correct_and_revert_restore_previous(self):
        self.enable_learning()
        entry = self.record(value="远程办公")
        self.clock.advance(10)
        confirmed = self.service.confirm(
            self.goal["id"], entry["id"], 1, "混合办公"
        )
        self.assertEqual(confirmed["revision"], 2)
        self.assertEqual(confirmed["kind"], "confirmed")
        self.assertEqual(confirmed["observed_at"], self.clock.now)

        self.clock.advance(10)
        corrected = self.service.change(
            self.goal["id"], entry["id"], 2, "correct", "现场办公"
        )
        self.assertEqual(corrected["revision"], 3)
        self.assertEqual(corrected["value"], "现场办公")

        self.clock.advance(10)
        reverted = self.service.revert(self.goal["id"], entry["id"], 3)
        self.assertEqual(reverted["revision"], 4)
        self.assertEqual(reverted["value"], "混合办公")
        self.assertEqual(reverted["kind"], "confirmed")
        self.assertEqual(reverted["observed_at"], self.clock.now - 20)
        history = self.rows(
            "SELECT revision, pref_value, kind, observed_at "
            "FROM preference_history WHERE entry_id = ? ORDER BY revision",
            (entry["id"],),
        )
        self.assertEqual([row["revision"] for row in history], [1, 2, 3, 4])
        self.assertEqual(history[-1]["observed_at"], history[1]["observed_at"])

    def test_revert_first_revision_removes_entry(self):
        self.enable_learning()
        entry = self.record()
        result = self.service.revert(self.goal["id"], entry["id"], 1)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["mode"], "removed")
        self.assertEqual(self.service.list(self.goal["id"]), [])
        self.assertEqual(
            self.rows(
                "SELECT * FROM preference_history WHERE entry_id = ?", (entry["id"],)
            ),
            [],
        )

    def test_delete_is_soft_and_survives_restart(self):
        self.enable_learning()
        entry = self.record()
        result = self.service.delete(self.goal["id"], entry["id"], 1)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["mode"], "soft")
        self.assertEqual(result["revision"], 2)
        self.assertEqual(self.service.list(self.goal["id"]), [])

        history = self.rows(
            "SELECT revision, pref_value, confidence FROM preference_history "
            "WHERE entry_id = ? ORDER BY revision",
            (entry["id"],),
        )
        self.assertEqual([row["revision"] for row in history], [1, 2])
        self.assertEqual(history[-1]["pref_value"], "")
        self.assertEqual(history[-1]["confidence"], 0.0)

        restarted = PreferenceService(clock=self.clock)
        self.assertEqual(restarted.list(self.goal["id"]), [])
        with self.assertRaises(PreferenceError) as reused:
            restarted.record_feedback(
                self.goal["id"], "f1", "work_mode", "混合办公", 0.8,
                job_id=self.job_id,
            )
        self.assertEqual(reused.exception.code, "CONFLICT")
        self.assertTrue(reused.exception.extra["deleted"])

    def test_learning_off_rejects_late_feedback_and_keeps_confirmed(self):
        self.enable_learning()
        entry = self.record(feedback_id="f-confirmed")
        self.service.confirm(self.goal["id"], entry["id"], 1)
        self.record(feedback_id="f-inferred", value="远程办公")

        self.clock.advance(10)
        self.service.set_learning(False)
        listed = self.service.list(self.goal["id"])
        confirmed = next(item for item in listed if item["kind"] == "confirmed")
        inferred = next(item for item in listed if item["kind"] == "inferred")
        self.assertTrue(confirmed["usable"])
        self.assertFalse(inferred["usable"])
        self.assertIn("LEARNING_OFF", inferred["blocked_by"])

        with self.assertRaises(PreferenceError) as off:
            self.record(feedback_id="f-off", value="现场办公")
        self.assertEqual(off.exception.code, "LEARNING_DISABLED")

        self.clock.advance(10)
        enabled = self.service.set_learning(True)
        self.assertEqual(enabled["enabled_at"], self.clock.now)
        with self.assertRaises(PreferenceError) as late:
            self.record(
                feedback_id="f-late",
                value="混合办公",
                observed_at=self.clock.now - 5,
            )
        self.assertEqual(late.exception.code, "LEARNING_DISABLED")
        self.assertEqual(late.exception.extra["enabled_at"], self.clock.now)

        fresh = self.record(feedback_id="f-fresh", value="混合办公")
        self.assertEqual(fresh["kind"], "inferred")
        self.assertEqual(len(self.service.list(self.goal["id"])), 3)

        restarted = PreferenceService(clock=self.clock)
        self.assertTrue(restarted.learning()["learning"])

    def test_hard_condition_write_rejected(self):
        goal = self.goals.create(
            {
                "title": "现场岗位",
                "platform": "boss",
                "hard_conditions": {"city": "杭州"},
            }
        )
        self.enable_learning()
        with self.assertRaises(PreferenceError) as hard:
            self.record(goal_id=goal["id"], key="city", value="上海")
        self.assertEqual(hard.exception.code, "HARD_CONDITION")
        with self.assertRaises(PreferenceError) as unknown:
            self.record(goal_id=goal["id"], key="unknown_key", value="随便")
        self.assertEqual(unknown.exception.code, "HARD_CONDITION")

        entry = self.record(goal_id=goal["id"], key="work_mode", value="混合办公")
        updated = self.goals.patch(
            goal["id"],
            {
                "hard_conditions": {"city": "杭州", "work_mode": "现场"},
                "confirm": True,
            },
        )
        self.assertEqual(updated["version"], 2)
        with self.assertRaises(PreferenceError) as now_hard:
            self.service.change(
                goal["id"], entry["id"], 1, "confirm", "混合办公"
            )
        self.assertEqual(now_hard.exception.code, "HARD_CONDITION")
        listed = self.service.list(goal["id"])[0]
        self.assertFalse(listed["usable"])
        self.assertIn("HARD_CONDITION", listed["blocked_by"])

    def test_cross_goal_isolation_same_job(self):
        goal_a = self.goal
        goal_b = self.goals.create({"title": "数据工程师", "platform": "boss"})
        self.enable_learning()
        entry_a = self.record(goal_id=goal_a["id"], feedback_id="f-a", value="混合办公")
        entry_b = self.record(goal_id=goal_b["id"], feedback_id="f-b", value="现场办公")

        listed_a = self.service.list(goal_a["id"])
        listed_b = self.service.list(goal_b["id"])
        self.assertEqual(len(listed_a), 1)
        self.assertEqual(len(listed_b), 1)
        self.assertEqual(listed_a[0]["id"], entry_a["id"])
        self.assertEqual(listed_b[0]["id"], entry_b["id"])
        self.assertEqual(listed_a[0]["source"]["job_id"], self.job_id)
        self.assertEqual(listed_b[0]["source"]["job_id"], self.job_id)
        self.assertEqual(listed_a[0]["value"], "混合办公")
        self.assertEqual(listed_b[0]["value"], "现场办公")

        self.service.confirm(goal_a["id"], entry_a["id"], 1)
        self.assertEqual(self.service.list(goal_b["id"])[0]["kind"], "inferred")
        self.assertEqual(self.service.list(goal_b["id"])[0]["revision"], 1)

        # feedback_id 只在目标内幂等；同一岗位出现在两个目标时不会串写。
        shared_a = self.record(
            goal_id=goal_a["id"], feedback_id="f-shared", key="industry", value="互联网"
        )
        shared_b = self.record(
            goal_id=goal_b["id"], feedback_id="f-shared", key="industry", value="制造业"
        )
        self.assertNotEqual(shared_a["id"], shared_b["id"])
        self.assertEqual(
            [item["value"] for item in self.service.list(goal_a["id"]) if item["key"] == "industry"],
            ["互联网"],
        )
        self.assertEqual(
            [item["value"] for item in self.service.list(goal_b["id"]) if item["key"] == "industry"],
            ["制造业"],
        )

    def test_restart_preserves_current_revision(self):
        self.enable_learning()
        entry = self.record()
        self.service.confirm(self.goal["id"], entry["id"], 1, "混合办公")
        self.clock.advance(MONTH_SECONDS)

        restarted = PreferenceService(clock=self.clock)
        listed = restarted.list(self.goal["id"])
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["revision"], 2)
        self.assertEqual(listed[0]["kind"], "confirmed")
        self.assertEqual(listed[0]["value"], "混合办公")
        self.assertTrue(restarted.learning()["learning"])

    def test_source_unavailable_after_job_removed(self):
        self.enable_learning()
        self.record()
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("DELETE FROM jobs WHERE id = ?", (self.job_id,))
            connection.commit()
        entry = self.service.list(self.goal["id"])[0]
        self.assertFalse(entry["source"]["available"])
        self.assertFalse(entry["usable"])
        self.assertIn("SOURCE_UNAVAILABLE", entry["blocked_by"])


class PreferenceApiTest(PreferenceBase):
    def setUp(self):
        super().setUp()
        routes_preferences.set_preference_service(self.service)
        self.addCleanup(routes_preferences.set_preference_service, PreferenceService())
        self.client = TestClient(server_app.app)

    def test_preference_routes_and_revision_gate(self):
        missing = self.client.get("/api/goals/goal-absent/preferences")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")

        learning = self.client.post(
            "/api/preferences/learning", json={"learning": True}
        )
        self.assertEqual(learning.status_code, 200, learning.text)
        self.assertTrue(learning.json()["learning"])

        entry = self.record()
        listed = self.client.get(f"/api/goals/{self.goal['id']}/preferences")
        self.assertEqual(listed.status_code, 200, listed.text)
        body = listed.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["learning"])
        self.assertEqual(len(body["preferences"]), 1)
        self.assertEqual(body["preferences"][0]["id"], entry["id"])

        changed = self.client.post(
            f"/api/goals/{self.goal['id']}/preferences/change",
            json={"entry_id": entry["id"], "revision": 1, "op": "confirm"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["preference"]["revision"], 2)
        self.assertEqual(changed.json()["preference"]["kind"], "confirmed")

        stale = self.client.post(
            f"/api/goals/{self.goal['id']}/preferences/change",
            json={"entryId": entry["id"], "expectedRevision": 1, "op": "confirm"},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "CONFLICT")
        self.assertEqual(stale.json()["current_revision"], 2)

        invalid = self.client.post(
            f"/api/goals/{self.goal['id']}/preferences/change",
            json={"entry_id": entry["id"], "revision": 2, "op": "explode"},
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(invalid.json()["code"], "INVALID_OP")

        reverted = self.client.post(
            f"/api/goals/{self.goal['id']}/preferences/revert",
            json={"entryId": entry["id"], "expectedRevision": 2},
        )
        self.assertEqual(reverted.status_code, 200, reverted.text)
        self.assertEqual(reverted.json()["preference"]["revision"], 3)
        self.assertEqual(reverted.json()["preference"]["kind"], "inferred")

        deleted = self.client.post(
            f"/api/goals/{self.goal['id']}/preferences/delete",
            json={"entry_id": entry["id"], "revision": 3},
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["preference"]["deleted"])
        self.assertEqual(
            self.client.get(
                f"/api/goals/{self.goal['id']}/preferences"
            ).json()["preferences"],
            [],
        )

        off = self.client.post(
            "/api/preferences/learning", json={"enabled": False}
        )
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["learning"])


if __name__ == "__main__":
    unittest.main()
