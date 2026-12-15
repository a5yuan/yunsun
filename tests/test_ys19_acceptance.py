"""YS-19 独立验收：事件合并、重放、整拒、迟到结果与迁移回退。

与实现自测分开：只断言工单要求的外部行为，不依赖 ``PlannerService`` 内部
字段或某一种 pending 写法。全部离线运行，数据落在 ``D:/tmp`` 下的独立目录，
模型使用 :class:`FakeProvider`，不读取真实密钥，也不发起网络请求。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from src.evaluation_service import EvaluationError, EvaluationService
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, ModelGateway
from src.planner_service import PlannerError, PlannerService
from src.preference_service import PreferenceService
from src.skill_runner import SkillRunner
from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000
PRICE = {"inputMicroPer1k": 0, "outputMicroPer1k": 1000}

BASE_MIGRATIONS = (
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
TARGET_MIGRATIONS = (
    "0014_model_charges.sql",
    "0015_preference_history.sql",
    "0016_plans.sql",
)
SOURCE_MIGRATIONS = Path(workspace_store.MIGRATIONS_DIR)


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class CountingRunner:
    """记录每次技能调用；异常原样抛出，便于模拟中断。"""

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
            dir=str(TMP_BASE), prefix="bh-delta-r13-ys19-"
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
        self.jobs = ["job-accept-1", "job-accept-2"]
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
            skill_runner=runner or CountingRunner(),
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

    def count(self, table: str) -> int:
        return int(self.rows(f"SELECT count(*) AS n FROM {table}")[0]["n"])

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

    def one_step(self, job_id: str | None = None, *, step_id="s1", rationale=""):
        return proposal(
            {
                "id": step_id,
                "skill": "job.match",
                "jobId": job_id or self.jobs[0],
                "after": [],
            },
            goal_id=self.goal["id"],
            version=self.goal["version"],
            rationale=rationale,
        )


class IdleAndReplayTest(PlannerFixture):
    def test_ten_idle_ticks_do_not_call_provider(self):
        planner = self.planner()
        for _ in range(10):
            planner.tick()
            self.clock.advance(1)

        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.count("goal_plans"), 0)
        self.assertEqual(self.count("tasks"), 0)

    def test_replayed_event_keeps_plan_task_and_step_counts(self):
        self.reply(self.one_step())
        planner = self.planner(runner=SkillRunner())
        first = planner.on_event(self.event("e1"))
        self.assertTrue(first["generated"])
        planner.run(first["plan"]["id"])

        before = {
            table: self.count(table)
            for table in ("goal_plans", "tasks", "task_steps", "plan_runs")
        }
        second = planner.on_event(self.event("e1"))

        self.assertTrue(second["replayed"])
        self.assertEqual(second["plan"]["id"], first["plan"]["id"])
        self.assertEqual(
            before,
            {
                table: self.count(table)
                for table in ("goal_plans", "tasks", "task_steps", "plan_runs")
            },
        )
        self.assertEqual(len(self.provider.calls), 1)

    @unittest.expectedFailure
    def test_two_pending_events_for_same_goal_generate_once(self):
        """首个事件生成未返回时，第二个事件应并入同一次生成。

        已知阻断（R3 验收点名）：当前实现会落两份 ``goal_plans``，第二份把
        第一份置为 ``obsolete``；模型调用只是被网关缓存合并成一次。修复后
        本用例应变为 unexpected success，届时去掉 expectedFailure。
        """
        entered = threading.Event()
        release = threading.Event()

        def hold_first_call():
            if len(self.provider.calls) == 1:
                entered.set()
                release.wait(5)

        self.provider.on_call = hold_first_call
        self.reply(self.one_step())
        planner = self.planner()
        errors: list[BaseException] = []

        def run_first():
            try:
                planner.on_event(self.event("e1"))
            except BaseException as exc:  # noqa: BLE001 - 测试线程要回传失败
                errors.append(exc)

        worker = threading.Thread(target=run_first, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(5), "首个事件没有进入模型调用")

        second = planner.on_event(self.event("e2"))
        release.set()
        worker.join(5)

        self.assertEqual(errors, [])
        self.assertFalse(worker.is_alive())
        self.assertTrue(second.get("generated") or second.get("merged"))
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.count("goal_plans"), 1)


class RejectionTest(PlannerFixture):
    def assert_rejected_without_execution(self, plan: dict, event_id: str):
        self.reply(plan)
        runner = CountingRunner()
        planner = self.planner(runner=runner)
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(self.event(event_id, candidates=self.jobs))
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.count("goal_plans"), 0)
        self.assertEqual(self.count("tasks"), 0)
        self.assertEqual(self.count("plan_runs"), 0)
        self.assertEqual(self.count("evaluations"), 0)

    def test_cycle_rejects_whole_plan(self):
        self.assert_rejected_without_execution(
            proposal(
                {"id": "s1", "skill": "job.match", "jobId": self.jobs[0],
                 "after": ["s2"]},
                {"id": "s2", "skill": "job.match", "jobId": self.jobs[1],
                 "after": ["s1"]},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            ),
            "cycle",
        )

    def test_unauthorized_skill_rejects_whole_plan(self):
        self.assert_rejected_without_execution(
            proposal(
                {"id": "s1", "skill": "shell.run", "jobId": self.jobs[0],
                 "after": []},
                goal_id=self.goal["id"],
                version=self.goal["version"],
            ),
            "skill",
        )

    def test_candidate_outside_target_rejects_whole_plan(self):
        self.reply(self.one_step(self.jobs[1]))
        runner = CountingRunner()
        planner = self.planner(runner=runner)
        with self.assertRaises(PlannerError) as raised:
            planner.on_event(
                self.event("outside", candidates=[self.jobs[0]])
            )
        self.assertEqual(raised.exception.code, "INVALID_PLAN")
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.count("goal_plans"), 0)
        self.assertEqual(self.count("tasks"), 0)


class RunRecoveryTest(PlannerFixture):
    def test_stale_version_discards_late_result_without_evaluation(self):
        runner = CountingRunner()

        def late(_body):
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
        self.assertEqual(self.count("evaluations"), 0)

    def test_restart_does_not_rerun_completed_step(self):
        runner = CountingRunner([
            {"score": 70, "reasons": [], "evaluation": {"id": "eval-1"}},
            KeyboardInterrupt(),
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

        calls_before = [call["jobId"] for call in runner.calls]
        self.assertEqual(calls_before, [self.jobs[0], self.jobs[1]])

        restarted = self.planner(runner=runner)
        outcome = restarted.run(plan["id"])

        self.assertEqual(outcome["plan"]["state"], "done")
        self.assertEqual(
            [call["jobId"] for call in runner.calls],
            [self.jobs[0], self.jobs[1]],
        )
        self.assertEqual(
            sum(call["jobId"] == self.jobs[0] for call in runner.calls), 1
        )

    def test_legal_plan_explains_recommendation_and_saves_via_service(self):
        self.reply(self.one_step(rationale="岗位位于目标城市"))
        planner = self.planner(runner=SkillRunner())
        plan = planner.on_event(self.event("e1"))["plan"]

        saved: list[tuple] = []
        original = EvaluationService.save

        def spy(service, *args, **kwargs):
            saved.append((args, kwargs))
            return original(service, *args, **kwargs)

        with mock.patch.object(EvaluationService, "save", spy):
            outcome = planner.run(plan["id"])

        self.assertEqual(outcome["plan"]["state"], "done")
        self.assertEqual(len(saved), 1)
        self.assertEqual(self.count("evaluations"), 1)
        step = outcome["steps"][0]
        self.assertTrue(step["reasons"])
        for reason in step["reasons"]:
            self.assertTrue(reason["text"])
            self.assertTrue(reason["evidence"]["field"].startswith("job."))
            self.assertIn("value", reason["evidence"])
        self.assertEqual(plan["rationale"], "岗位位于目标城市")

    def test_no_direct_evaluation_write_when_service_save_is_blocked(self):
        self.reply(self.one_step())
        planner = self.planner(runner=SkillRunner())
        plan = planner.on_event(self.event("e1"))["plan"]

        with mock.patch.object(
            EvaluationService,
            "save",
            side_effect=EvaluationError("SAVE_BLOCKED", "验收注入"),
        ):
            outcome = planner.run(plan["id"])

        self.assertNotEqual(outcome["plan"]["state"], "done")
        self.assertEqual(self.count("evaluations"), 0)


class MigrationAcceptanceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r13-migrations-"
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
            source = SOURCE_MIGRATIONS / name
            if not source.is_file():
                self.fail(f"发行包缺少迁移 {name}")
            (self.migrations / name).write_bytes(source.read_bytes())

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

    def test_fresh_database_applies_1_to_16(self):
        self.copy_migrations(BASE_MIGRATIONS + TARGET_MIGRATIONS)
        result = WorkspaceStore().prepare()

        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            self.versions(), [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
        )
        self.assertTrue(
            {
                "model_charges",
                "preference_history",
                "goal_plans",
                "plan_runs",
            }.issubset(self.tables())
        )

    def test_legacy_database_appends_14_15_16_without_losing_goal(self):
        self.copy_migrations(BASE_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13])
        goal = GoalService().create(
            {"title": "保留的旧目标", "platform": "boss"}
        )

        self.copy_migrations(TARGET_MIGRATIONS)
        upgraded = WorkspaceStore().prepare()

        self.assertEqual(upgraded["state"], "ready", upgraded)
        self.assertEqual(upgraded["applied"], [14, 15, 16])
        self.assertIsNotNone(upgraded["backup_id"])
        self.assertEqual(
            self.versions(), [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
        )
        self.assertEqual(self.goal_title(goal["id"]), "保留的旧目标")

    def test_failed_post_commit_check_restores_version_13(self):
        self.copy_migrations(BASE_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        goal = GoalService().create(
            {"title": "回退后仍存在", "platform": "boss"}
        )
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
        self.assertNotIn("goal_plans", self.tables())
        self.assertNotIn("plan_runs", self.tables())
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")

        retried = WorkspaceStore().prepare()
        self.assertEqual(retried["state"], "ready", retried)
        self.assertEqual(retried["applied"], [14, 15, 16])
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")


class LedgerHygieneTest(PlannerFixture):
    def test_ledger_tables_store_no_key_resume_or_prompt_body(self):
        key_marker = "SENTINEL-KEY-19"
        resume_marker = "SENTINEL-RESUME-19"
        prompt_marker = "SENTINEL-PROMPT-19"
        self.reply(self.one_step())
        self.gateway.invoke(
            {
                "requestId": "req-ys19-hygiene",
                "goalId": self.goal["id"],
                "version": self.goal["version"],
                "capability": "plan",
                "resumeVersion": "cv1",
                "promptVersion": "ys19-plan.v1",
                "maxOutput": 200,
                "payload": {
                    "prompt": prompt_marker,
                    "resume": resume_marker,
                    "apiKey": key_marker,
                },
            }
        )
        preferences = PreferenceService(clock=self.clock)
        self.assertTrue(preferences.set_learning(True)["learning"])
        preferences.record_feedback(
            self.goal["id"],
            "feedback-19",
            "work_mode",
            "混合办公",
            0.8,
            job_id=self.jobs[0],
        )

        stored = []
        for table in ("model_charges", "preference_history"):
            for row in self.rows(f"SELECT * FROM {table}"):
                stored.extend(str(value) for value in row.values())
        text = " ".join(stored)
        for marker in (key_marker, resume_marker, prompt_marker):
            self.assertNotIn(marker, text)

        forbidden = {"api_key", "secret", "resume", "resume_text", "prompt",
                     "prompt_text"}
        for table in ("model_charges", "preference_history"):
            columns = {
                row["name"]
                for row in self.rows(f"PRAGMA table_info({table})")
            }
            self.assertEqual(columns & forbidden, set())


if __name__ == "__main__":
    unittest.main()
