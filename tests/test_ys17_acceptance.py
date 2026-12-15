"""YS-17 独立验收：衰减、目标隔离、学习闸门、撤销/删除持久化与 list。

全部离线运行：临时工作台库、假时钟、假目标与假岗位，不调用模型，
也不读取真实 ``%APPDATA%``。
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

from src.goal_service import GoalService
from src.preference_service import (
    MONTH_SECONDS,
    PreferenceError,
    PreferenceService,
)
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class PreferenceAcceptanceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r12-ys17-"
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
        self.clock = Clock()
        self.goals = GoalService()
        self.goal = self.goals.create({"title": "后端工程师", "platform": "boss"})
        self.service = PreferenceService(clock=self.clock)
        self.job_id = "job-r12-001"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', ?, '后端工程师', ?)",
                (self.job_id, self.job_id, int(time.time())),
            )
            connection.commit()

    def enable_learning(self) -> None:
        self.assertTrue(self.service.set_learning(True)["learning"])

    def record(
        self,
        *,
        goal_id: str | None = None,
        feedback_id: str = "f1",
        key: str = "work_mode",
        value: str = "混合办公",
        confidence: float = 0.8,
        observed_at: int | None = None,
    ) -> dict:
        return self.service.record_feedback(
            goal_id or self.goal["id"],
            feedback_id,
            key,
            value,
            confidence,
            job_id=self.job_id,
            observed_at=observed_at,
        )

    def history_count(self) -> int:
        with closing(sqlite3.connect(self.db)) as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM preference_history"
            ).fetchone()[0])

    def test_thirty_day_half_life_and_future_feedback_rejection(self):
        self.enable_learning()
        entry = self.record(confidence=0.8)
        self.assertAlmostEqual(entry["weight"], 0.8, places=9)

        self.clock.advance(MONTH_SECONDS)
        weighed = self.service.list(self.goal["id"])[0]
        self.assertAlmostEqual(weighed["weight"], 0.4, places=9)
        self.assertTrue(weighed["usable"])

        before = self.history_count()
        with self.assertRaises(PreferenceError) as future:
            self.record(feedback_id="future", observed_at=self.clock.now + 1)
        self.assertEqual(future.exception.code, "INVALID_TIME")
        self.assertEqual(self.history_count(), before)

    def test_shared_job_preferences_are_isolated_by_goal(self):
        other = self.goals.create({"title": "数据工程师", "platform": "boss"})
        self.enable_learning()
        entry_a = self.record(
            feedback_id="shared-feedback",
            value="混合办公",
        )
        entry_b = self.record(
            goal_id=other["id"],
            feedback_id="shared-feedback",
            value="现场办公",
        )

        self.service.confirm(self.goal["id"], entry_a["id"], 1)
        ranked_a = self.service.ranked(self.goal["id"])
        ranked_b = self.service.ranked(other["id"])
        self.assertEqual(len(ranked_a), 1)
        self.assertEqual(len(ranked_b), 1)
        self.assertEqual(ranked_a[0]["value"], "混合办公")
        self.assertEqual(ranked_a[0]["kind"], "confirmed")
        self.assertEqual(ranked_b[0]["value"], "现场办公")
        self.assertEqual(ranked_b[0]["kind"], "inferred")
        self.assertEqual(ranked_b[0]["revision"], 1)
        self.assertNotIn(entry_a["id"], {
            item["id"] for item in self.service.list(other["id"])
        })

        with self.assertRaises(PreferenceError) as crossed:
            self.service.change(other["id"], entry_a["id"], 1, "confirm")
        self.assertEqual(crossed.exception.code, "NOT_FOUND")
        self.assertEqual(entry_b["goal_id"], other["id"])

    def test_learning_off_and_late_feedback_leave_no_history_rows(self):
        self.enable_learning()
        self.record(feedback_id="before-off")
        self.service.set_learning(False)
        before = self.history_count()

        with self.assertRaises(PreferenceError) as disabled:
            self.record(feedback_id="while-off", value="现场办公")
        self.assertEqual(disabled.exception.code, "LEARNING_DISABLED")
        self.assertEqual(self.history_count(), before)

        self.clock.advance(10)
        enabled_at = self.service.set_learning(True)["enabled_at"]
        with self.assertRaises(PreferenceError) as late:
            self.record(
                feedback_id="late-after-on",
                value="远程办公",
                observed_at=enabled_at - 1,
            )
        self.assertEqual(late.exception.code, "LEARNING_DISABLED")
        self.assertEqual(self.history_count(), before)

        fresh = self.record(feedback_id="fresh-after-on", value="远程办公")
        self.assertEqual(fresh["kind"], "inferred")
        self.assertEqual(self.history_count(), before + 1)

    def test_hard_condition_writes_are_rejected_without_history_rows(self):
        goal = self.goals.create({
            "title": "现场岗位",
            "platform": "boss",
            "hard_conditions": {"city": "杭州"},
        })
        self.enable_learning()
        before = self.history_count()

        with self.assertRaises(PreferenceError) as hard:
            self.record(goal_id=goal["id"], key="city", value="上海")
        self.assertEqual(hard.exception.code, "HARD_CONDITION")
        with self.assertRaises(PreferenceError) as unknown:
            self.record(goal_id=goal["id"], key="not_a_soft_key", value="任意")
        self.assertEqual(unknown.exception.code, "HARD_CONDITION")
        self.assertEqual(self.history_count(), before)

    def test_revert_and_delete_remain_effective_after_restart(self):
        self.enable_learning()
        reverted = self.record(feedback_id="f-revert", value="远程办公")
        self.service.confirm(self.goal["id"], reverted["id"], 1, "混合办公")
        restored = self.service.revert(self.goal["id"], reverted["id"], 2)
        self.assertEqual(restored["value"], "远程办公")

        deleted = self.record(
            feedback_id="f-delete",
            key="industry",
            value="互联网",
        )
        self.service.delete(self.goal["id"], deleted["id"], 1)
        self.assertEqual(
            [item["id"] for item in self.service.list(self.goal["id"])],
            [reverted["id"]],
        )

        restarted = PreferenceService(clock=self.clock)
        listed = restarted.list(self.goal["id"])
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], reverted["id"])
        self.assertEqual(listed[0]["value"], "远程办公")
        self.assertEqual(listed[0]["revision"], 3)
        self.assertNotIn(
            deleted["id"],
            {item["id"] for item in restarted.list(self.goal["id"])},
        )

    def test_list_and_ranked_work_without_fulltext_tables(self):
        self.enable_learning()
        entry = self.record()
        listed = self.service.list(self.goal["id"])
        ranked = self.service.ranked(self.goal["id"])

        self.assertEqual([item["id"] for item in listed], [entry["id"]])
        self.assertEqual([item["id"] for item in ranked], [entry["id"]])
        with closing(sqlite3.connect(self.db)) as connection:
            virtual = connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'"
            ).fetchall()
            index = connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND name = 'pref_lookup'"
            ).fetchone()
        self.assertEqual(virtual, [])
        self.assertIsNotNone(index)


if __name__ == "__main__":
    unittest.main()
