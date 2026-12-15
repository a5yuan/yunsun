"""YS-19：单主控计划生成、校验、执行与重规划。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包内
真实迁移；模型网关用 :class:`FakeProvider`，岗位与目标是假数据，技能执行器
可替换为计数假实现。不读真实密钥、不发外部请求。
"""
from __future__ import annotations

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
from server import routes_plans
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, ModelGateway
from src.planner_service import PlannerError, PlannerService
from src.preference_service import PreferenceService
from src.skill_runner import SkillRunner

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000
PRICE = {"inputMicroPer1k": 0, "outputMicroPer1k": 1000}


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class FakeRunner:
    """记录调用并按顺序返回预设结果；异常原样抛出。"""

    def __init__(self, outcomes: list | None = None):
        self.calls: list[dict] = []
        self.outcomes = list(outcomes or [])

    def run(self, body: dict):
        self.calls.append(dict(body))
        outcome = (
            self.outcomes.pop(0)
            if self.outcomes
            else {"score": 80, "reasons": [], "evaluation": {"id": "eval-fake"}}
        )
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(body)
        return outcome


def proposal(*steps: dict, goal_id: str, version: int, rationale: str = "") -> dict:
    return {
        "goalId": goal_id,
        "version": version,
        "rationale": rationale,
        "steps": list(steps),
    }


class PlannerFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r13-ys19-"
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
        self.goal = self.goals.create(
            {
                "title": "后端工程师",
                "platform": "boss",
                "city": "杭州",
                "query": "Python 后端",
                "hard_conditions": {"degree": "本科"},
            }
        )
        self.clock = Clock()
        self.provider = FakeProvider("mockA", "m1", usage={"outputUnits": 60})
        self.gateway = ModelGateway(
            clock=self.clock,
            provider_factory=lambda _name, _config: self.provider,
        )
        self.gateway.authorize(
            {
                "providers": {
                    "mockA": {"model": "m1", "capabilities": ["plan"], **PRICE}
                },
                "routes": {"primary": "mockA", "fallback": ""},
                "authorized": {"mockA": True},
                "limits": {
                    "dailyMicro": 100_000,
                    "monthlyMicro": 100_000,
                    "goalMicro": 100_000,
                },
            }
        )
        self.jobs = ["job-ys19-1", "job-ys19-2"]
        for job_id in self.jobs:
            self.add_job(job_id)

    def add_job(self, job_id: str) -> None:
        now = int(time.time())
        fields = {
            "title": "Python 后端工程师",
            "company": "示例科技",
            "location": "杭州·西湖区",
            "degree": "本科",
            "experience": "3-5年",
            "salary": "20-30K",
            "skills": ["Python", "FastAPI"],
        }
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', ?, ?, ?)",
                (job_id, job_id, fields["title"], now),
            )
            connection.execute(
                "INSERT INTO job_occurrences(file_key, row_no, job_id, fields_json) "
                "VALUES(?, 2, ?, ?)",
                (f"demo/{job_id}.csv", job_id, json.dumps(fields, ensure_ascii=False)),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, 0, 0, '{}', ?)",
                (job_id, now),
            )
            connection.commit()

    def planner(self, runner=None, gateway=None) -> PlannerService:
        return PlannerService(
            gateway=gateway or self.gateway,
            skill_runner=runner or FakeRunner(),
            preferences=PreferenceService(clock=self.clock),
            clock=self.clock,
        )

    def reply(self, value) -> None:
        self.provider.output = value

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(sql, params).fetchall()
            ]

    def event(self, event_id="e1", **overrides) -> dict:
        body = {
            "eventId": event_id,
            "goalId": self.goal["id"],
            "version": self.goal["version"],
            "cause": "start",
            "candidates": [self.jobs[0]],
        }
        body.update(overrides)
        return body

    def one_step(self, job_id: str | None = None, rationale="岗位位于目标城市"):
        return proposal(
            {
                "id": "s1",
                "skill": "job.match",
                "jobId": job_id or self.jobs[0],
                "after": [],
            },
            goal_id=self.goal["id"],
            version=self.goal["version"],
            rationale=rationale,
        )


class MigrationTest(PlannerFixture):
    def test_tables_and_single_active_plan_index(self):
        names = {
            row["name"]
            for row in self.rows("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        self.assertIn("goal_plans", names)
        self.assertIn("plan_runs", names)
        indexes = {
            row["name"]
            for row in self.rows("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        self.assertIn("active_goal_plan", indexes)

        now = int(time.time())
        for plan_id in ("p-a", "p-b"):
            if plan_id == "p-b":
                with self.assertRaises(sqlite3.IntegrityError):
                    self._insert(self.db, plan_id, now)
            else:
                self._insert(self.db, plan_id, now)

    @staticmethod
    def _insert(db: Path, plan_id: str, now: int) -> None:
        with closing(sqlite3.connect(str(db))) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") SELECT ?, id, version, ?, '{\"steps\":[]}', 'ready', ?, ? "
                "FROM goals LIMIT 1",
                (plan_id, plan_id, now, now + 60),
            )
            connection.commit()


class IdleTest(PlannerFixture):
    def test_idle_ticks_and_events_never_call_model(self):
        planner = self.planner()
        for _ in range(20):
            planner.tick()
        for index in range(20):
            result = planner.on_event(
                self.event(f"idle-{index}", cause="tick", candidates=[])
            )
            self.assertFalse(result["generated"])
            self.assertIsNone(result["plan"])
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM goal_plans")[0]["n"], 0
        )

    def test_active_plan_before_due_does_not_requery(self):
        self.reply(self.one_step())
        planner = self.planner()
        planner.on_event(self.event("e1"))
        self.assertEqual(len(self.provider.calls), 1)
        for _ in range(30):
            planner.tick()
        self.clock.advance(30)
        for index in range(10):
            result = planner.on_event(
                self.event(f"tick-{index}", cause="tick", candidates=[])
            )
            self.assertFalse(result["generated"])
            self.assertEqual(result["waiting"], "no_new_input")
        self.assertEqual(len(self.provider.calls), 1)

    def test_own_completion_notification_is_ignored(self):
        self.reply(self.one_step())
        planner = self.planner()
        plan = planner.on_event(self.event("e1"))["plan"]
        result = planner.on_event(
            self.event(
                "plan-done",
                cause="plan_done",
                candidates=[],
                planId=plan["id"],
            )
        )
        self.assertTrue(result["ignored"])
        self.assertEqual(len(self.provider.calls), 1)


class EventTest(PlannerFixture):
    def test_replayed_event_returns_same_plan_without_new_call(self):
        self.reply(self.one_step())
        planner = self.planner()
        first = planner.on_event(self.event("e1"))
        second = planner.on_event(self.event("e1"))
        self.assertTrue(first["generated"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["plan"]["id"], second["plan"]["id"])
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM goal_plans")[0]["n"], 1
        )

    def test_new_event_obsoletes_previous_active_plan(self):
        self.reply(self.one_step())
        planner = self.planner()
        first = planner.on_event(self.event("e1"))["plan"]
        self.reply(
            proposal(
                {
                    "id": "s1",
                    "skill": "job.match",
                    "jobId": self.jobs[1],
                    "after": [],
                },
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        second = planner.on_event(
            self.event("e2", candidates=[self.jobs[1]])
        )["plan"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(planner.get_plan(first["id"])["state"], "obsolete")
        self.assertEqual(planner.get_plan(second["id"])["state"], "ready")
        self.assertEqual(len(self.provider.calls), 2)

    def test_hard_condition_bump_obsoletes_active_plan_atomically(self):
        self.reply(self.one_step())
        planner = self.planner()
        first = planner.on_event(self.event("e1"))["plan"]
        self.assertEqual(planner.get_plan(first["id"])["state"], "ready")

        updated = self.goals.patch(
            self.goal["id"],
            {
                "hard_conditions": {"degree": "硕士"},
                "confirm": True,
                "expected_version": 1,
            },
        )
        self.assertEqual(updated["version"], 2)
        self.assertEqual(planner.get_plan(first["id"])["state"], "obsolete")
        rows = self.rows(
            "SELECT state FROM goal_plans WHERE goal_id = ? AND state IN "
            "('ready','running','paused')",
            (self.goal["id"],),
        )
        self.assertEqual(rows, [])

        self.reply(
            proposal(
                {
                    "id": "s1",
                    "skill": "job.match",
                    "jobId": self.jobs[1],
                    "after": [],
                },
                goal_id=self.goal["id"],
                version=2,
            )
        )
        second = planner.on_event(
            self.event("e2", version=2, candidates=[self.jobs[1]])
        )["plan"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["state"], "ready")
        self.assertEqual(second["goalVersion"], 2)
        self.assertEqual(planner.get_plan(first["id"])["state"], "obsolete")

    def test_start_without_candidates_does_not_call_model(self):
        planner = self.planner()
        result = planner.on_event(self.event("e1", candidates=[]))
        self.assertFalse(result["generated"])
        self.assertEqual(result["waiting"], "no_candidates")
        self.assertEqual(self.provider.calls, [])

    def test_due_event_with_candidates_generates_replacement(self):
        self.reply(self.one_step())
        planner = self.planner()
        first = planner.on_event(self.event("e1"))["plan"]
        self.clock.advance(86401)
        self.reply(
            proposal(
                {"id": "s1", "skill": "job.match", "jobId": self.jobs[1],
                 "after": []},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        second = planner.on_event(
            self.event("due-e2", cause="due", candidates=[self.jobs[1]])
        )["plan"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(planner.get_plan(first["id"])["state"], "obsolete")
        self.assertEqual(len(self.provider.calls), 2)

    def test_stale_event_version_is_rejected_before_any_call(self):
        planner = self.planner()
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event("e1", version=self.goal["version"] + 1))
        self.assertEqual(raised.exception.code, "STALE_GOAL")
        self.assertEqual(self.provider.calls, [])


class ValidationTest(PlannerFixture):
    def test_cycle_rejects_entire_proposal(self):
        self.reply(
            proposal(
                {"id": "s1", "skill": "job.match", "jobId": self.jobs[0],
                 "after": ["s2"]},
                {"id": "s2", "skill": "job.match", "jobId": self.jobs[1],
                 "after": ["s1"]},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        planner = self.planner()
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event("e1", candidates=self.jobs))
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(raised.exception.extra["stepId"], "s1")
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM goal_plans")[0]["n"], 0
        )
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM tasks")[0]["n"], 0
        )

    def test_unregistered_skill_rejects_entire_proposal(self):
        self.reply(
            proposal(
                {"id": "s1", "skill": "shell.run", "jobId": self.jobs[0],
                 "after": []},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        planner = self.planner()
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event("e1"))
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(raised.exception.extra["path"], "/steps/0/skill")
        self.assertEqual(len(self.provider.calls), 1)

    def test_job_outside_authorized_candidates_rejected(self):
        self.reply(self.one_step(self.jobs[1]))
        planner = self.planner()
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event("e1", candidates=[self.jobs[0]]))
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(raised.exception.extra["path"], "/steps/0/jobId")

    def test_malformed_output_rejected_without_plan(self):
        self.reply("not json at all")
        planner = self.planner()
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event("e1"))
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(raised.exception.extra["stage"], "parse")
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM goal_plans")[0]["n"], 0
        )


class RunTest(PlannerFixture):
    def test_valid_plan_runs_and_explains_recommendation(self):
        self.reply(self.one_step())
        planner = self.planner(runner=SkillRunner())
        plan = planner.on_event(self.event("e1"))["plan"]
        outcome = planner.run(plan["id"])

        self.assertEqual(outcome["plan"]["state"], "done")
        self.assertIsNone(outcome.get("stopped"))
        step = outcome["steps"][0]
        self.assertFalse(step["discarded"])
        self.assertEqual(step["score"], 90)  # 起点 50 + 城市 20 + 硬条件 10 + 关键词 10
        self.assertTrue(step["reasons"])
        self.assertTrue(step["reasons"][0]["evidence"]["field"].startswith("job."))
        self.assertEqual(plan["rationale"], "岗位位于目标城市")

        evaluations = self.rows("SELECT * FROM evaluations")
        self.assertEqual(len(evaluations), 1)
        self.assertEqual(evaluations[0]["job_id"], self.jobs[0])
        tasks = self.rows("SELECT * FROM tasks")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["state"], "done")
        self.assertEqual(tasks[0]["goal_version"], self.goal["version"])
        runs = self.rows("SELECT * FROM plan_runs")
        self.assertEqual(runs[0]["task_id"], tasks[0]["id"])

    def test_interruption_does_not_rerun_completed_steps(self):
        runner = FakeRunner([
            {"score": 70, "reasons": [], "evaluation": {"id": "eval-1"}},
            KeyboardInterrupt(),
            {"score": 80, "reasons": [], "evaluation": {"id": "eval-2"}},
        ])
        self.reply(
            proposal(
                {"id": "s1", "skill": "job.match", "jobId": self.jobs[0],
                 "after": []},
                {"id": "s2", "skill": "job.match", "jobId": self.jobs[1],
                 "after": ["s1"]},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        planner = self.planner(runner=runner)
        plan = planner.on_event(self.event("e1", candidates=self.jobs))["plan"]

        with self.assertRaises(KeyboardInterrupt):
            planner.run(plan["id"])
        self.assertEqual([call["jobId"] for call in runner.calls], self.jobs)

        # 重跑：第一步与已创建任务的第二步都不重跑。
        after = planner.run(plan["id"])
        self.assertEqual(after["plan"]["state"], "done")
        self.assertEqual([call["jobId"] for call in runner.calls], self.jobs)
        self.assertTrue(after["steps"][0]["skipped"])
        self.assertTrue(after["steps"][1]["skipped"])

    def test_version_change_discards_late_result(self):
        runner = FakeRunner()

        def late(body):
            # 技能返回前用户改了硬条件：计划版本过期，结果必须丢弃。
            self.goals.patch(
                self.goal["id"],
                {
                    "hard_conditions": {"degree": "硕士"},
                    "confirm": True,
                    "expected_version": self.goal["version"],
                },
            )
            return {"score": 90, "reasons": [], "evaluation": {"id": "late"}}

        runner.outcomes = [late]
        self.reply(self.one_step())
        planner = self.planner(runner=runner)
        plan = planner.on_event(self.event("e1"))["plan"]
        outcome = planner.run(plan["id"])

        self.assertEqual(outcome["stopped"], "stale_version")
        self.assertEqual(outcome["plan"]["state"], "obsolete")
        self.assertTrue(outcome["steps"][0]["discarded"])
        self.assertEqual(
            self.rows("SELECT count(*) AS n FROM evaluations")[0]["n"], 0
        )

    def test_pause_then_resume_continues_from_next_step(self):
        runner = FakeRunner()
        self.reply(
            proposal(
                {"id": "s1", "skill": "job.match", "jobId": self.jobs[0],
                 "after": []},
                {"id": "s2", "skill": "job.match", "jobId": self.jobs[1],
                 "after": ["s1"]},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            )
        )
        planner = self.planner(runner=runner)
        plan = planner.on_event(self.event("e1", candidates=self.jobs))["plan"]
        self.assertEqual(planner.pause(plan["id"])["state"], "paused")

        with self.assertRaises(PlannerError) as raised:
            planner.run(plan["id"])
        self.assertEqual(raised.exception.code, "PAUSED")

        planner.resume(plan["id"])
        outcome = planner.run(plan["id"])
        self.assertEqual(outcome["plan"]["state"], "done")
        self.assertEqual([call["jobId"] for call in runner.calls], self.jobs)


class RouteTest(PlannerFixture):
    def setUp(self):
        super().setUp()
        self.reply(self.one_step())
        self.planner = self.planner()
        routes_plans.set_planner_service(self.planner)
        self.addCleanup(routes_plans.set_planner_service, PlannerService())
        self.client = TestClient(server_app.app)

    def test_list_get_pause_resume(self):
        plan = self.planner.on_event(self.event("e1"))["plan"]

        listed = self.client.get(f"/api/goals/{self.goal['id']}/plans")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["plans"][0]["id"], plan["id"])

        detail = self.client.get(f"/api/plans/{plan['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["plan"]["state"], "ready")

        paused = self.client.post(f"/api/plans/{plan['id']}/pause")
        self.assertEqual(paused.status_code, 200)
        self.assertEqual(paused.json()["plan"]["state"], "paused")

        resumed = self.client.post(f"/api/plans/{plan['id']}/resume")
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(resumed.json()["plan"]["state"], "ready")

    def test_missing_plan_returns_404(self):
        response = self.client.get("/api/plans/plan-missing")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
