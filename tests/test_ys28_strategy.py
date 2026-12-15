"""YS-28：按目标版本的求职策略（broad / balanced / precise）。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包内
真实迁移（含 ``0018_strategy.sql``）；不调用真实模型、不发送任何平台动作。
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
from src.evaluation_service import EvaluationError, EvaluationService
from src.goal_service import GoalService
from src.strategy_service import (
    StrategyError,
    StrategyService,
    rank_jobs,
)

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class StrategyTestBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-echo-r16-ys28-"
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
        self.strategies = StrategyService()
        self.evaluations = EvaluationService()


class MigrationTest(StrategyTestBase):
    def test_table_exists_with_fk_and_strategy_check(self):
        self.goals.create({"title": "后端工程师", "platform": "boss"})
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(goal_search_strategy)"
                ).fetchall()
            }
            self.assertEqual(columns, {"goal_id", "version", "strategy"})
            versions = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
            self.assertIn(18, versions)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                    "VALUES('goal-missing', 1, 'balanced')"
                )
            goal_id = connection.execute("SELECT id FROM goals").fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                    "VALUES(?, 1, 'unexpected')",
                    (goal_id,),
                )


class StrategySqlTest(StrategyTestBase):
    def setUp(self):
        super().setUp()
        self.goal = self.goals.create(
            {
                "title": "后端工程师",
                "platform": "boss",
                "city": "杭州",
                "query": "后端",
                "hard_conditions": {"city": "杭州"},
            }
        )

    def test_default_is_balanced_and_missing_history_row_falls_back(self):
        current = self.strategies.get(self.goal["id"])
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["strategy"], "balanced")
        old = self.strategies.get(self.goal["id"], 99)
        self.assertEqual(old["strategy"], "balanced")

    def test_set_strategy_writes_new_version_and_rejects_stale(self):
        result = self.strategies.set_strategy(self.goal["id"], 1, "precise")
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["previous_version"], 1)
        self.assertEqual(result["strategy"], "precise")
        self.assertEqual(result["previous_strategy"], "balanced")
        self.assertFalse(result["review_required"])

        self.assertEqual(
            self.strategies.get(self.goal["id"])["strategy"], "precise"
        )
        self.assertEqual(
            self.strategies.get(self.goal["id"], 1)["strategy"], "balanced"
        )
        self.assertEqual(
            [item["version"] for item in self.goals.versions(self.goal["id"])],
            [2, 1],
        )
        with self.assertRaises(StrategyError) as conflict:
            self.strategies.set_strategy(self.goal["id"], 1, "broad")
        self.assertEqual(conflict.exception.code, "VERSION_CONFLICT")
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(conflict.exception.extra["current_version"], 2)

        for bad in ("fast", "", None, 1):
            with self.assertRaises(StrategyError) as invalid:
                self.strategies.set_strategy(self.goal["id"], 2, bad)
            self.assertEqual(invalid.exception.code, "INVALID_FIELD")

    def test_same_strategy_is_noop(self):
        result = self.strategies.set_strategy(self.goal["id"], 1, "balanced")
        self.assertFalse(result["changed"])
        self.assertEqual(result["version"], 1)
        self.assertEqual(
            [item["version"] for item in self.goals.versions(self.goal["id"])],
            [1],
        )

    def test_hard_condition_version_bump_inherits_strategy(self):
        self.strategies.set_strategy(self.goal["id"], 1, "precise")
        updated = self.goals.patch(
            self.goal["id"],
            {"hard_conditions": {"city": "上海"}, "confirm": True},
        )
        self.assertEqual(updated["version"], 3)
        self.assertEqual(updated["hard_conditions"], {"city": "上海"})
        current = self.strategies.get(self.goal["id"])
        self.assertEqual(current["version"], 3)
        self.assertEqual(current["strategy"], "precise")
        self.assertEqual(
            self.strategies.get(self.goal["id"], 2)["strategy"], "precise"
        )
        # 非硬字段不增版，策略不变。
        renamed = self.goals.patch(self.goal["id"], {"title": "高级后端"})
        self.assertEqual(renamed["version"], 3)
        self.assertEqual(
            self.strategies.get(self.goal["id"])["strategy"], "precise"
        )

    def test_missing_strategy_on_previous_version_inherits_balanced(self):
        # 目标 v1 没有显式策略行；硬条件升版仍写入 balanced。
        self.goals.patch(
            self.goal["id"],
            {"hard_conditions": {"city": "上海"}, "confirm": True},
        )
        self.assertEqual(
            self.strategies.get(self.goal["id"], 2)["strategy"], "balanced"
        )

    def test_set_strategy_marks_old_active_plans_obsolete_for_review(self):
        now = int(time.time())
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES(?, ?, 1, 'event-1', '[]', 'ready', ?, ?)",
                ("plan-ys28-1", self.goal["id"], now, now + 3600),
            )
            connection.commit()
        result = self.strategies.set_strategy(self.goal["id"], 1, "broad")
        self.assertEqual(result["needs_review_plans"], ["plan-ys28-1"])
        self.assertTrue(result["review_required"])
        with closing(sqlite3.connect(self.db)) as connection:
            state = connection.execute(
                "SELECT state FROM goal_plans WHERE id = 'plan-ys28-1'"
            ).fetchone()[0]
        self.assertEqual(state, "obsolete")


class StrategyRankingTest(StrategyTestBase):
    def setUp(self):
        super().setUp()
        self.jobs = [
            {"id": "j1", "location": "杭州", "title": "后端工程师", "work_mode": "remote"},
            {"id": "j2", "location": "杭州", "title": "后端开发"},
            {"id": "j3", "location": "杭州", "title": "产品经理"},
            {"id": "j4", "location": "杭州", "title": "运营专员"},
            {"id": "j5", "location": "上海", "title": "前端工程师"},
            {"id": "j6", "location": "上海", "title": "前端开发"},
            {"id": "j7", "location": "上海", "title": "行政专员"},
            {"id": "j8", "title": "后端工程师"},
            {"id": "j9", "location": "上海", "title": "运营专员"},
        ]
        self.goal_a = {
            "title": "后端工程师",
            "city": "杭州",
            "query": "后端",
            "hard_conditions": {"city": "杭州"},
        }
        self.goal_b = {
            "title": "前端工程师",
            "city": "上海",
            "query": "前端",
            "hard_conditions": {"city": "上海"},
        }
        self.preferences = [
            {"key": "work_mode", "value": "remote", "weight": 1.0}
        ]

    def test_two_goals_three_tiers_hard_exclusions_consistent(self):
        for goal in (self.goal_a, self.goal_b):
            runs = {
                name: rank_jobs(
                    goal, self.jobs, name, preferences=self.preferences
                )
                for name in ("broad", "balanced", "precise")
            }
            excluded_sets = {
                name: {item["job_id"] for item in result["excluded"]}
                for name, result in runs.items()
            }
            self.assertEqual(excluded_sets["broad"], excluded_sets["balanced"])
            self.assertEqual(excluded_sets["balanced"], excluded_sets["precise"])
            self.assertEqual(
                {item["job_id"] for item in runs["broad"]["unknown"]}, {"j8"}
            )
            ranked_sets = {
                name: {item["job_id"] for item in result["ranked"]}
                for name, result in runs.items()
            }
            self.assertGreaterEqual(
                len(runs["broad"]["ranked"]), len(runs["balanced"]["ranked"])
            )
            self.assertGreaterEqual(
                len(runs["balanced"]["ranked"]), len(runs["precise"]["ranked"])
            )
            self.assertTrue(
                ranked_sets["precise"] <= ranked_sets["balanced"] <= ranked_sets["broad"]
            )
            self.assertTrue(ranked_sets["broad"].isdisjoint(excluded_sets["broad"]))
            self.assertNotIn("j8", ranked_sets["broad"])

        # 两目标隔离：同一批次各自排除不同硬条件不符的岗位。
        a = rank_jobs(self.goal_a, self.jobs, "balanced")
        b = rank_jobs(self.goal_b, self.jobs, "balanced")
        self.assertEqual(
            {item["job_id"] for item in a["excluded"]},
            {"j5", "j6", "j7", "j9"},
        )
        self.assertEqual(
            {item["job_id"] for item in b["excluded"]},
            {"j1", "j2", "j3", "j4"},
        )

    def test_soft_preference_changes_rule_order(self):
        result = rank_jobs(
            self.goal_a, self.jobs, "broad", preferences=self.preferences
        )
        ids = [item["job_id"] for item in result["ranked"]]
        self.assertEqual(ids[0], "j1")
        top = result["ranked"][0]
        self.assertTrue(
            any("软偏好" in reason["text"] for reason in top["reasons"])
        )
        without = rank_jobs(self.goal_a, self.jobs, "broad", preferences=[])
        self.assertNotEqual(
            without["ranked"][0]["score"], top["score"]
        )

    def test_no_budget_falls_back_to_rule_ranking(self):
        no_budget = rank_jobs(
            self.goal_a, self.jobs, "balanced", preferences=self.preferences
        )
        zero_budget = rank_jobs(
            self.goal_a,
            self.jobs,
            "balanced",
            preferences=self.preferences,
            budget=0,
        )
        self.assertEqual(no_budget["ranking_mode"], "rules")
        self.assertEqual(no_budget["analysis_budget"], 0)
        self.assertEqual(no_budget["analysis_jobs"], [])
        self.assertFalse(any(item["analysis"] for item in no_budget["ranked"]))
        self.assertEqual(
            [item["job_id"] for item in no_budget["ranked"]],
            [item["job_id"] for item in zero_budget["ranked"]],
        )
        scores = [item["score"] for item in no_budget["ranked"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

        budgeted = rank_jobs(
            self.goal_a,
            self.jobs,
            "balanced",
            preferences=self.preferences,
            budget=2,
        )
        self.assertEqual(budgeted["ranking_mode"], "rules_with_budget")
        self.assertEqual(budgeted["analysis_budget"], 2)
        self.assertEqual(len(budgeted["analysis_jobs"]), 2)
        self.assertEqual(
            budgeted["analysis_jobs"],
            [item["job_id"] for item in budgeted["ranked"][:2]],
        )

    def test_service_rank_uses_saved_strategy(self):
        goal = self.goals.create(
            {
                "title": "后端工程师",
                "platform": "boss",
                "city": "杭州",
                "query": "后端",
                "hard_conditions": {"city": "杭州"},
            }
        )
        default = self.strategies.rank(goal["id"], self.jobs, preferences=[])
        self.assertEqual(default["strategy"], "balanced")
        self.strategies.set_strategy(goal["id"], 1, "precise")
        precise = self.strategies.rank(goal["id"], self.jobs, preferences=[])
        self.assertEqual(precise["strategy"], "precise")
        self.assertEqual(precise["version"], 2)
        self.assertLessEqual(len(precise["ranked"]), len(default["ranked"]))


class StrategyCacheAndEvaluationTest(StrategyTestBase):
    def setUp(self):
        super().setUp()
        self.goal = self.goals.create(
            {
                "title": "后端工程师",
                "platform": "boss",
                "hard_conditions": {"city": "杭州"},
            }
        )
        now = int(time.time())
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-ys28-1', 'boss', 'enc-ys28-1', '后端工程师', ?)",
                (now,),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES('job-ys28-1', 0, 0, '{}', ?)",
                (now,),
            )
            connection.commit()

    def test_strategy_enters_cache_key_without_rewriting_scores(self):
        self.evaluations.save(
            "job-ys28-1", self.goal["id"], 1, 91, ["城市符合"]
        )
        key_v1 = self.evaluations.cache_key("job-ys28-1", self.goal["id"], 1)
        self.assertEqual(
            key_v1,
            self.evaluations.cache_key(
                "job-ys28-1", self.goal["id"], 1, strategy="balanced"
            ),
        )
        self.assertNotEqual(
            key_v1,
            self.evaluations.cache_key(
                "job-ys28-1", self.goal["id"], 1, strategy="precise"
            ),
        )
        before_current = self.evaluations.current_cache_key(
            "job-ys28-1", self.goal["id"]
        )
        self.assertEqual(before_current, key_v1)

        self.strategies.set_strategy(self.goal["id"], 1, "precise")
        after_current = self.evaluations.current_cache_key(
            "job-ys28-1", self.goal["id"]
        )
        self.assertNotEqual(before_current, after_current)
        # 旧版本的缓存键与历史评分保持原样。
        self.assertEqual(
            self.evaluations.cache_key("job-ys28-1", self.goal["id"], 1), key_v1
        )
        listed = self.evaluations.list_for_job("job-ys28-1")
        self.assertEqual(listed["evaluations"][0]["goal_version"], 1)
        self.assertEqual(listed["evaluations"][0]["score"], 91)

        with self.assertRaises(EvaluationError) as stale:
            self.evaluations.save(
                "job-ys28-1", self.goal["id"], 1, 10, ["旧版本迟到评分"]
            )
        self.assertEqual(stale.exception.code, "STALE_INPUT")
        self.assertEqual(
            self.evaluations.list_for_job("job-ys28-1")["evaluations"][0]["score"],
            91,
        )


class StrategyApiTest(StrategyTestBase):
    def setUp(self):
        super().setUp()
        original = server_app._goal_service
        server_app._goal_service = GoalService()
        self.addCleanup(setattr, server_app, "_goal_service", original)
        self.client = TestClient(server_app.app)
        created = self.client.post(
            "/api/goals",
            json={
                "title": "后端工程师",
                "platform": "boss",
                "city": "杭州",
                "query": "后端",
                "hard_conditions": {"city": "杭州"},
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.goal = created.json()["goal"]

    def test_get_and_put_strategy_routes(self):
        url = f"/api/goals/{self.goal['id']}/strategy"
        initial = self.client.get(url)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["strategy"], "balanced")
        self.assertEqual(initial.json()["version"], 1)

        saved = self.client.put(
            url, json={"expected_version": 1, "strategy": "precise"}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        body = saved.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["strategy"], "precise")

        old = self.client.get(f"{url}?version=1")
        self.assertEqual(old.json()["strategy"], "balanced")
        current = self.client.get(url)
        self.assertEqual(current.json()["strategy"], "precise")
        self.assertEqual(current.json()["version"], 2)

        conflict = self.client.put(
            url, json={"expected_version": 1, "strategy": "broad"}
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "VERSION_CONFLICT")
        self.assertEqual(conflict.json()["current_version"], 2)

        invalid = self.client.put(
            url, json={"expected_version": 2, "strategy": "fast"}
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(invalid.json()["code"], "INVALID_FIELD")

        bad_query = self.client.get(f"{url}?version=abc")
        self.assertEqual(bad_query.status_code, 400, bad_query.text)
        self.assertEqual(bad_query.json()["code"], "INVALID_FIELD")

        missing = self.client.get("/api/goals/goal-missing/strategy")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")

    def test_api_strategy_survives_restart(self):
        url = f"/api/goals/{self.goal['id']}/strategy"
        self.client.put(url, json={"expected_version": 1, "strategy": "broad"})
        # 重启后新服务实例从 SQLite 读回。
        from server import routes_strategy

        routes_strategy.set_strategy_service(StrategyService())
        reloaded = self.client.get(url)
        self.assertEqual(reloaded.json()["strategy"], "broad")
        self.assertEqual(reloaded.json()["version"], 2)


if __name__ == "__main__":
    unittest.main()
