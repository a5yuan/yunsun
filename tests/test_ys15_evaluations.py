"""YS-15-A：分目标评估与申请占用。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包内
真实的 ``0007_evaluations.sql``；通道用计数桩，不触发任何真实发送。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from src.evaluation_service import EvaluationError, EvaluationService
from src.goal_service import GoalService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class EvaluationServiceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r6-ys15-"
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
        self.goals = GoalService()
        self.goal_a = self.goals.create({"title": "后端工程师", "platform": "boss"})
        self.goal_b = self.goals.create({"title": "数据工程师", "platform": "boss"})
        self.service = EvaluationService()
        self.job_id = "job-r6-0001"
        self.add_job(self.job_id)

    def add_job(
        self,
        job_id: str,
        *,
        platform: str = "boss",
        source_id: str | None = None,
        title: str = "后端工程师",
        submitted: int = 0,
        with_review: bool = True,
    ) -> None:
        now = int(time.time())
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (job_id, platform, source_id or job_id, title, now),
            )
            if with_review:
                connection.execute(
                    "INSERT INTO job_reviews("
                    "job_id, drafted, submitted, review_json, updated_at"
                    ") VALUES(?, 0, ?, '{}', ?)",
                    (job_id, submitted, now),
                )
            connection.commit()

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(sql, params).fetchall()
            ]

    def evaluations(self) -> dict[str, dict]:
        return {
            item["goal_id"]: item
            for item in self.service.list_for_job(self.job_id)["evaluations"]
        }

    def test_two_goals_scored_independently(self):
        self.service.save(self.job_id, self.goal_a["id"], 1, 91, ["城市符合"])
        self.service.save(self.job_id, self.goal_b["id"], 1, 48, ["缺少远程说明"])

        listed = self.service.list_for_job(self.job_id)
        self.assertFalse(listed["submitted"])
        self.assertEqual(len(listed["evaluations"]), 2)
        scores = {item["goal_id"]: item["score"] for item in listed["evaluations"]}
        self.assertEqual(scores, {self.goal_a["id"]: 91, self.goal_b["id"]: 48})

        # 改 A 的评分不影响 B。
        self.service.save(self.job_id, self.goal_a["id"], 1, 95, ["城市符合", "薪资符合"])
        updated = self.evaluations()
        self.assertEqual(updated[self.goal_a["id"]]["score"], 95)
        self.assertEqual(updated[self.goal_a["id"]]["reasons"], ["城市符合", "薪资符合"])
        self.assertEqual(updated[self.goal_b["id"]]["score"], 48)
        self.assertEqual(updated[self.goal_b["id"]]["reasons"], ["缺少远程说明"])

    def test_save_rejects_missing_paused_and_stale(self):
        with self.assertRaises(EvaluationError) as missing_job:
            self.service.save("job-absent", self.goal_a["id"], 1, 80, [])
        self.assertEqual(missing_job.exception.code, "NOT_FOUND")

        with self.assertRaises(EvaluationError) as missing_goal:
            self.service.save(self.job_id, "goal-absent", 1, 80, [])
        self.assertEqual(missing_goal.exception.code, "NOT_FOUND")

        self.goals.set_paused(self.goal_a["id"], True)
        with self.assertRaises(EvaluationError) as paused:
            self.service.save(self.job_id, self.goal_a["id"], 1, 80, [])
        self.assertEqual(paused.exception.code, "GOAL_PAUSED")
        self.goals.set_paused(self.goal_a["id"], False)

        with self.assertRaises(EvaluationError) as stale:
            self.service.save(self.job_id, self.goal_a["id"], 99, 80, [])
        self.assertEqual(stale.exception.code, "STALE_INPUT")
        self.assertEqual(stale.exception.extra["current_version"], 1)

    def test_save_rejects_invalid_fields(self):
        cases = [
            ({"goal_version": 0, "score": 80, "reasons": []}, "goal_version"),
            ({"goal_version": 1, "score": 101, "reasons": []}, "score"),
            ({"goal_version": 1, "score": True, "reasons": []}, "score"),
            ({"goal_version": 1, "score": 80, "reasons": "城市符合"}, "reasons"),
            ({"goal_version": 1, "score": 80, "reasons": [1]}, "reasons"),
        ]
        for body, field in cases:
            with self.assertRaises(EvaluationError, msg=field) as failure:
                self.service.save(
                    self.job_id,
                    self.goal_a["id"],
                    body["goal_version"],
                    body["score"],
                    body["reasons"],
                )
            self.assertEqual(failure.exception.code, "INVALID_FIELD")

    def test_late_evaluation_does_not_overwrite_new_version(self):
        self.service.save(self.job_id, self.goal_a["id"], 1, 80, ["旧版本"])
        bumped = self.goals.patch(
            self.goal_a["id"],
            {"hard_conditions": {"city": "杭州"}, "confirm": True},
        )
        self.assertEqual(bumped["version"], 2)

        with self.assertRaises(EvaluationError) as stale:
            self.service.save(self.job_id, self.goal_a["id"], 1, 99, ["迟到评分"])
        self.assertEqual(stale.exception.code, "STALE_INPUT")
        self.assertEqual(self.evaluations()[self.goal_a["id"]]["score"], 80)
        self.assertEqual(
            self.evaluations()[self.goal_a["id"]]["goal_version"], 1
        )

        fresh = self.service.save(self.job_id, self.goal_a["id"], 2, 88, ["新版本"])
        self.assertEqual(fresh["goal_version"], 2)
        self.assertEqual(self.evaluations()[self.goal_a["id"]]["score"], 88)

    def test_list_requires_review_row(self):
        self.add_job("job-r6-no-review", with_review=False)
        with self.assertRaises(EvaluationError) as failure:
            self.service.list_for_job("job-r6-no-review")
        self.assertEqual(failure.exception.code, "REVIEW_MISSING")

        with self.assertRaises(EvaluationError) as missing:
            self.service.list_for_job("job-absent")
        self.assertEqual(missing.exception.code, "NOT_FOUND")

    def test_claim_success_is_shared_across_goals_and_survives_restart(self):
        calls: list[dict] = []

        def executor(context: dict) -> None:
            calls.append(context)

        claimed = self.service.claim(
            self.job_id, self.goal_a["id"], 1, "mock", executor
        )
        self.assertEqual(claimed["state"], "submitted")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["goal_id"], self.goal_a["id"])
        self.assertEqual(self.rows("SELECT * FROM application_claims"), [])

        listed = self.service.list_for_job(self.job_id)
        self.assertTrue(listed["submitted"])
        self.assertEqual(self.rows("SELECT submitted FROM job_reviews")[0]["submitted"], 1)

        # 重启后新实例仍拒绝再次申请，且不会调用 executor。
        restarted = EvaluationService()
        with self.assertRaises(EvaluationError) as rejected:
            restarted.claim(
                self.job_id,
                self.goal_b["id"],
                1,
                "mock",
                lambda _context: self.fail("已提交岗位不应再调用通道"),
            )
        self.assertEqual(rejected.exception.code, "ALREADY_CLAIMED")
        self.assertTrue(rejected.exception.extra["submitted"])

    def test_executor_timeout_leaves_unknown_and_blocks_retry(self):
        calls: list[dict] = []

        def timeout(context: dict) -> None:
            calls.append(context)
            raise TimeoutError("模拟超时")

        claim = self.service.claim(
            self.job_id, self.goal_a["id"], 1, "mock", timeout
        )
        self.assertEqual(claim["state"], "unknown")
        self.assertEqual(len(calls), 1)
        stored = self.rows("SELECT state, channel FROM application_claims")
        self.assertEqual(stored, [{"state": "unknown", "channel": "mock"}])
        self.assertFalse(self.service.list_for_job(self.job_id)["submitted"])

        # 结果未知不自动重试，重启也不解锁。
        for service in (self.service, EvaluationService()):
            with self.assertRaises(EvaluationError) as rejected:
                service.claim(
                    self.job_id,
                    self.goal_b["id"],
                    1,
                    "mock",
                    lambda _context: self.fail("未决占用不应调用通道"),
                )
            self.assertEqual(rejected.exception.code, "ALREADY_CLAIMED")
            self.assertEqual(rejected.exception.extra["state"], "unknown")

    def test_concurrent_claims_from_two_goals_call_executor_once(self):
        self.service.list_for_job(self.job_id)  # 预热建库，避免线程内首次迁移
        calls: list[dict] = []
        calls_lock = threading.Lock()
        barrier = threading.Barrier(3)
        outcomes: dict[str, object] = {}

        def executor(context: dict) -> None:
            with calls_lock:
                calls.append(context)
            time.sleep(0.2)

        def run(goal_id: str) -> None:
            barrier.wait()
            try:
                outcomes[goal_id] = self.service.claim(
                    self.job_id, goal_id, 1, "mock", executor
                )
            except EvaluationError as exc:
                outcomes[goal_id] = exc

        threads = [
            threading.Thread(target=run, args=(goal_id,))
            for goal_id in (self.goal_a["id"], self.goal_b["id"])
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))

        self.assertEqual(len(calls), 1)
        states = sorted(
            outcome["state"] if isinstance(outcome, dict) else outcome.code
            for outcome in outcomes.values()
        )
        self.assertEqual(states, ["ALREADY_CLAIMED", "submitted"])
        self.assertTrue(self.service.list_for_job(self.job_id)["submitted"])
        self.assertEqual(self.rows("SELECT * FROM application_claims"), [])

    def test_paused_goal_keeps_history_but_blocks_new_save_and_claim(self):
        self.service.save(self.job_id, self.goal_a["id"], 1, 91, ["城市符合"])
        self.goals.set_paused(self.goal_a["id"], True)

        listed = self.service.list_for_job(self.job_id)
        self.assertEqual(len(listed["evaluations"]), 1)
        self.assertEqual(listed["evaluations"][0]["score"], 91)

        with self.assertRaises(EvaluationError) as save_failure:
            self.service.save(self.job_id, self.goal_a["id"], 1, 20, ["停用后评分"])
        self.assertEqual(save_failure.exception.code, "GOAL_PAUSED")

        with self.assertRaises(EvaluationError) as claim_failure:
            self.service.claim(
                self.job_id,
                self.goal_a["id"],
                1,
                "mock",
                lambda _context: self.fail("暂停目标不应调用通道"),
            )
        self.assertEqual(claim_failure.exception.code, "GOAL_PAUSED")
        self.assertEqual(self.rows("SELECT * FROM application_claims"), [])

    def test_same_title_on_another_platform_is_not_merged(self):
        other_id = "job-r6-0002"
        self.add_job(
            other_id,
            platform="xhs",
            source_id=self.job_id,
            title="后端工程师",
        )
        self.service.save(self.job_id, self.goal_a["id"], 1, 91, ["城市符合"])
        self.service.save(other_id, self.goal_b["id"], 1, 40, ["跨平台待核实"])

        calls: list[dict] = []
        self.service.claim(
            self.job_id, self.goal_a["id"], 1, "mock", calls.append
        )
        self.assertTrue(self.service.list_for_job(self.job_id)["submitted"])
        # 另一平台的同名岗位不复制提交标记，也未产生占用。
        self.assertFalse(self.service.list_for_job(other_id)["submitted"])
        self.assertEqual(len(calls), 1)

        self.service.claim(
            other_id, self.goal_b["id"], 1, "mock", calls.append
        )
        self.assertEqual(len(calls), 2)
        self.assertTrue(self.service.list_for_job(other_id)["submitted"])


class EvaluationApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r6-ys15-api-"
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
        goal = GoalService().create({"title": "后端工程师", "platform": "boss"})
        self.goal_id = goal["id"]
        now = int(time.time())
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-api-1', 'boss', 'enc-1', '后端工程师', ?)",
                (now,),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES('job-api-1', 0, 0, '{}', ?)",
                (now,),
            )
            connection.commit()
        self.client = TestClient(server_app.app)

    def test_evaluation_routes_and_claim_gate(self):
        saved = self.client.post(
            "/api/jobs/job-api-1/evaluations",
            json={
                "goal_id": self.goal_id,
                "goal_version": 1,
                "score": 91,
                "reasons": ["城市符合"],
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        saved_body = saved.json()
        self.assertTrue(saved_body["ok"], saved_body)
        self.assertEqual(saved_body["evaluation"]["score"], 91)

        listed = self.client.get("/api/jobs/job-api-1/evaluations")
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_body = listed.json()
        self.assertEqual(
            set(listed_body),
            {"ok", "submitted", "evaluations"},
        )
        self.assertFalse(listed_body["submitted"])
        self.assertEqual(len(listed_body["evaluations"]), 1)
        self.assertEqual(listed_body["evaluations"][0]["score"], 91)

        stale = self.client.post(
            "/api/jobs/job-api-1/evaluations",
            json={
                "goal_id": self.goal_id,
                "goal_version": 2,
                "score": 50,
                "reasons": [],
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "STALE_INPUT")

        refused = self.client.post(
            "/api/jobs/job-api-1/claims",
            json={
                "goal_id": self.goal_id,
                "goal_version": 1,
                "channel": "email",
            },
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["code"], "CHANNEL_DISABLED")
        self.assertFalse(self.client.get(
            "/api/jobs/job-api-1/evaluations"
        ).json()["submitted"])


if __name__ == "__main__":
    unittest.main()
