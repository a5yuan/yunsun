"""YS-18：工具注册与首个岗位匹配技能。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行包内
真实迁移；岗位与目标是假数据，工具用计数处理函数，不真实调用模型或平台。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from src import skill_catalog
from src.approval_service import ApprovalService
from src.evaluation_service import EvaluationService
from src.goal_service import GoalService
from src.skill_catalog import SkillError
from src.skill_runner import AuditLog, SkillRunner
from src.tool_registry import (
    TaskScope,
    ToolError,
    ToolRegistry,
    ToolSpec,
    default_registry,
)

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class ToolRegistryTest(unittest.TestCase):
    def test_unknown_tool_rejects_whole_call_before_handlers(self):
        calls: list[str] = []
        registry = ToolRegistry()
        spec = default_registry().get("goal.read", 1)
        assert spec is not None
        registry.register(
            replace(spec, handler=lambda payload: calls.append("goal") or {})
        )
        with self.assertRaises(ToolError) as raised:
            registry.resolve(
                [
                    {"name": "goal.read", "version": 1},
                    {"name": "job.delete", "version": 1},
                ],
                TaskScope(),
            )
        self.assertEqual(raised.exception.code, "UNKNOWN_TOOL")
        self.assertEqual(calls, [])

    def test_write_permission_rejects_whole_call_before_handlers(self):
        calls: list[str] = []
        registry = ToolRegistry()
        read_spec = default_registry().get("goal.read", 1)
        assert read_spec is not None
        registry.register(
            replace(read_spec, handler=lambda payload: calls.append("read") or {})
        )
        registry.register(
            ToolSpec(
                name="goal.write",
                version=1,
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                permission="write",
                timeout=1.0,
                handler=lambda payload: calls.append("write"),
            )
        )

        with self.assertRaises(ToolError) as raised:
            registry.resolve(
                [
                    {"name": "goal.read", "version": 1},
                    {"name": "goal.write", "version": 1},
                ],
                TaskScope(allow_write=False),
            )
        self.assertEqual(raised.exception.code, "SCOPE_DENIED")
        self.assertEqual(raised.exception.extra["reason"], "write_permission")
        self.assertEqual(calls, [])

    def test_cross_goal_declaration_is_scope_denied(self):
        registry = default_registry()
        with self.assertRaises(ToolError) as raised:
            registry.resolve(
                [{"name": "job.read", "version": 1, "goalId": "g-other"}],
                TaskScope(goal_id="g-current"),
            )
        self.assertEqual(raised.exception.code, "SCOPE_DENIED")
        self.assertEqual(raised.exception.extra["reason"], "cross_goal")

    def test_duplicate_registration_disables_item_without_overwrite(self):
        calls: list[str] = []
        registry = ToolRegistry()
        spec = default_registry().get("goal.read", 1)
        assert spec is not None
        registry.register(
            replace(spec, handler=lambda payload: calls.append("first") or {})
        )
        registry.register(
            replace(spec, handler=lambda payload: calls.append("second") or {})
        )
        self.assertEqual(
            registry.duplicate_keys(),
            [{"name": "goal.read", "version": 1}],
        )
        with self.assertRaises(ToolError) as raised:
            registry.resolve([{"name": "goal.read", "version": 1}], TaskScope())
        self.assertEqual(raised.exception.code, "DUPLICATE_TOOL")
        self.assertEqual(calls, [])

    def test_timeout_discards_late_result(self):
        registry = ToolRegistry()
        spec = default_registry().get("goal.read", 1)
        assert spec is not None
        registry.register(
            replace(
                spec,
                timeout=0.05,
                handler=lambda payload: time.sleep(0.3) or {"id": "g", "version": 1, "status": "active"},
            )
        )
        resolved = registry.resolve(
            [{"name": "goal.read", "version": 1}], TaskScope()
        )
        with self.assertRaises(ToolError) as raised:
            resolved[0].invoke({"goal_id": "g"})
        self.assertEqual(raised.exception.code, "TOOL_TIMEOUT")

    def test_handler_exception_does_not_leak_paths(self):
        registry = ToolRegistry()
        spec = default_registry().get("goal.read", 1)
        assert spec is not None

        def boom(payload: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("C:/Users/demo/AppData/secret/config.yaml 损坏")

        registry.register(replace(spec, handler=boom))
        resolved = registry.resolve(
            [{"name": "goal.read", "version": 1}], TaskScope()
        )
        with self.assertRaises(ToolError) as raised:
            resolved[0].invoke({"goal_id": "g"})
        self.assertEqual(raised.exception.code, "TOOL_FAILED")
        self.assertNotIn("C:/", raised.exception.message)
        self.assertNotIn("AppData", raised.exception.message)

    def test_input_extra_property_rejected(self):
        registry = default_registry()
        resolved = registry.resolve(
            [{"name": "goal.read", "version": 1}], TaskScope()
        )
        with self.assertRaises(ToolError) as raised:
            resolved[0].invoke({"goal_id": "g", "scope": "admin"})
        self.assertEqual(raised.exception.code, "INVALID_TOOL_INPUT")
        self.assertEqual(raised.exception.extra["path"], "/input/scope")


class SkillCatalogTest(unittest.TestCase):
    def test_list_reads_no_method_body_and_exposes_metadata_only(self):
        with mock.patch.object(
            skill_catalog,
            "_read_text",
            side_effect=AssertionError("启动时不得读取方法正文"),
        ):
            listing = skill_catalog.list()
        self.assertEqual(len(listing), 1)
        entry = listing[0]
        self.assertEqual(
            set(entry),
            {"name", "version", "summary", "requires", "input", "output"},
        )
        self.assertEqual(entry["name"], "job.match")
        self.assertEqual(
            entry["requires"],
            [
                {"name": "goal.read", "version": 1},
                {"name": "job.read", "version": 1},
            ],
        )

    def test_load_method_checksum_mismatch_disables_skill(self):
        with mock.patch.object(skill_catalog, "_read_text", return_value="篡改过的正文"):
            with self.assertRaises(SkillError) as raised:
                skill_catalog.load_method("job.match", 1)
        self.assertEqual(raised.exception.code, "METHOD_CHECKSUM")

    def test_load_method_missing_file_disables_skill(self):
        with mock.patch.object(
            skill_catalog,
            "_read_text",
            side_effect=FileNotFoundError("missing"),
        ):
            with self.assertRaises(SkillError) as raised:
                skill_catalog.load_method("job.match", 1)
        self.assertEqual(raised.exception.code, "METHOD_MISSING")


class SkillRunFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r12-ys18-"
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
        self.service = EvaluationService()
        self.job_id = "job-r12-0001"
        self.add_job(self.job_id)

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
            "jd": "负责后端服务开发。",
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
                "VALUES('demo/2026-12-15.csv', 2, ?, ?)",
                (job_id, json.dumps(fields, ensure_ascii=False)),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, 0, 0, '{}', ?)",
                (job_id, now),
            )
            connection.commit()

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(sql, params).fetchall()
            ]

    def body(self, **overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "skill": "job.match",
            "skillVersion": 1,
            "goalId": self.goal["id"],
            "goalVersion": self.goal["version"],
            "jobId": self.job_id,
            "taskId": "task-r12-01",
        }
        body.update(overrides)
        return body

    def counting_runner(
        self,
        calls: list[str],
        *,
        job_overrides: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SkillRunner:
        """用计数处理函数替换两个只读工具，其他行为与生产一致。"""
        base = default_registry()
        registry = ToolRegistry()
        goal_data = dict(self.goal)
        job_data = {
            "job_id": self.job_id,
            "platform": "boss",
            "title": "Python 后端工程师",
            "location": "杭州·西湖区",
            "degree": "本科",
            "salary": "20-30K",
            "skills": ["Python", "FastAPI"],
        }
        if job_overrides:
            job_data.update(job_overrides)

        def make_handler(name: str, data: dict[str, Any]):
            def handler(payload: dict[str, Any]) -> dict[str, Any]:
                calls.append(name)
                return dict(data)

            return handler

        for name, version, data in (
            ("goal.read", 1, goal_data),
            ("job.read", 1, job_data),
        ):
            spec = base.get(name, version)
            assert spec is not None
            registry.register(replace(spec, handler=make_handler(name, data)))
        return SkillRunner(registry=registry, **kwargs)


class SkillRunnerTest(SkillRunFixture):
    def test_run_reads_only_selected_method_and_saves_evaluation(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        reads: list[str] = []
        real_read = skill_catalog._read_text

        def counting_read(path: Path) -> str:
            reads.append(path.name)
            return real_read(path)

        with mock.patch.object(skill_catalog, "_read_text", counting_read):
            result = runner.run(self.body())

        self.assertEqual(reads, ["job.match.v1.md"])
        self.assertEqual(calls, ["goal.read", "job.read"])
        self.assertGreaterEqual(result["score"], 0)
        self.assertLessEqual(result["score"], 100)
        self.assertEqual(result["reasons"][0]["evidence"]["field"], "job.location")

        stored = self.service.list_for_job(self.job_id)["evaluations"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["goal_id"], self.goal["id"])
        self.assertEqual(stored[0]["score"], result["score"])
        self.assertEqual(stored[0]["goal_version"], self.goal["version"])
        self.assertEqual(
            stored[0]["reasons"][0]["evidence"],
            {"field": "job.location", "value": "杭州·西湖区"},
        )
        self.assertEqual(stored[0]["reasons"][0]["matched"], True)
        self.assertEqual(stored[0]["reasons"][0]["kind"], "match")

    def test_mismatch_reasons_marked_false_and_kind_mismatch(self):
        calls: list[str] = []
        runner = self.counting_runner(
            calls,
            job_overrides={"location": "北京·朝阳区", "degree": "硕士"},
        )
        result = runner.run(self.body())
        location = [
            item for item in result["reasons"] if item["evidence"]["field"] == "job.location"
        ]
        self.assertEqual(len(location), 1)
        self.assertIs(location[0]["matched"], False)
        self.assertEqual(location[0]["kind"], "mismatch")
        degree = [
            item for item in result["reasons"] if item["evidence"]["field"] == "job.degree"
        ]
        self.assertEqual(len(degree), 1)
        self.assertIs(degree[0]["matched"], False)
        self.assertEqual(degree[0]["kind"], "mismatch")
        stored = self.service.list_for_job(self.job_id)["evaluations"]
        self.assertEqual(stored[0]["reasons"][0]["matched"], False)
        self.assertEqual(stored[0]["reasons"][0]["kind"], "mismatch")

    def test_insufficient_reasons_marked_kind_insufficient(self):
        calls: list[str] = []
        runner = self.counting_runner(
            calls,
            job_overrides={"location": None, "degree": None},
        )
        result = runner.run(self.body())
        insufficient = [
            item for item in result["reasons"] if item["kind"] == "insufficient"
        ]
        self.assertEqual(len(insufficient), 2)
        for item in insufficient:
            self.assertIsNone(item["matched"])
        self.assertIn("job.location", result["unknown"])
        self.assertIn("job.degree", result["unknown"])
        stored = self.service.list_for_job(self.job_id)["evaluations"]
        stored_insufficient = [
            item for item in stored[0]["reasons"] if item["kind"] == "insufficient"
        ]
        self.assertEqual(len(stored_insufficient), 2)
        for item in stored_insufficient:
            self.assertIsNone(item["matched"])

    def test_missing_job_id_returns_missing_input_without_tool_calls(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        body = self.body()
        del body["jobId"]

        with self.assertRaises(SkillError) as raised:
            runner.run(body)
        self.assertEqual(raised.exception.code, "MISSING_INPUT")
        self.assertIn("job_id", raised.exception.extra["fields"])
        self.assertEqual(calls, [])

    def test_unknown_skill_version_is_rejected(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body(skillVersion=9))
        self.assertEqual(raised.exception.code, "SKILL_NOT_FOUND")
        self.assertEqual(calls, [])

    def test_invalid_score_is_rejected_with_stage_and_path(self):
        calls: list[str] = []
        runner = self.counting_runner(
            calls,
            matcher=lambda goal, job: {"score": 101, "reasons": []},
        )
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "INVALID_OUTPUT")
        self.assertEqual(raised.exception.extra["stage"], "job.match")
        self.assertEqual(raised.exception.extra["path"], "/score")
        self.assertEqual(self.service.list_for_job(self.job_id)["evaluations"], [])

    def test_non_integer_score_is_rejected(self):
        calls: list[str] = []
        runner = self.counting_runner(
            calls,
            matcher=lambda goal, job: {"score": "82", "reasons": []},
        )
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "INVALID_OUTPUT")
        self.assertEqual(raised.exception.extra["path"], "/score")

    def test_fabricated_evidence_is_rejected(self):
        calls: list[str] = []
        fake = {
            "score": 82,
            "reasons": [
                {
                    "text": "岗位要求硕博连读",
                    "evidence": {"field": "job.phantom", "value": "硕博连读"},
                }
            ],
        }
        runner = self.counting_runner(calls, matcher=lambda goal, job: fake)
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "INVALID_OUTPUT")
        self.assertEqual(
            raised.exception.extra["path"], "/reasons/0/evidence/field"
        )

    def test_mismatched_evidence_value_is_rejected(self):
        calls: list[str] = []
        fake = {
            "score": 82,
            "reasons": [
                {
                    "text": "目标城市与地点一致",
                    "evidence": {"field": "job.location", "value": "北京"},
                }
            ],
        }
        runner = self.counting_runner(calls, matcher=lambda goal, job: fake)
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "INVALID_OUTPUT")
        self.assertEqual(
            raised.exception.extra["path"],
            "/reasons/0/evidence/value",
        )

    def test_stale_goal_version_is_rejected_before_result(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body(goalVersion=self.goal["version"] + 1))
        self.assertEqual(raised.exception.code, "STALE_GOAL")
        self.assertEqual(
            raised.exception.extra["currentVersion"], self.goal["version"]
        )
        self.assertEqual(self.service.list_for_job(self.job_id)["evaluations"], [])

    def test_missing_job_returns_not_found_from_tool(self):
        runner = SkillRunner()
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body(jobId="job-does-not-exist"))
        self.assertEqual(raised.exception.code, "NOT_FOUND")
        self.assertEqual(raised.exception.extra["stage"], "job.match")
        self.assertEqual(self.service.list_for_job(self.job_id)["evaluations"], [])

    def test_pause_between_steps_blocks_second_run(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        first = runner.run(self.body())
        self.assertEqual(calls, ["goal.read", "job.read"])

        ApprovalService().pause_all(actor="manual")
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "PAUSED")
        self.assertEqual(calls, ["goal.read", "job.read"])
        stored = self.service.list_for_job(self.job_id)["evaluations"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["score"], first["score"])

    def test_audit_records_restorable_event_without_method_text(self):
        calls: list[str] = []
        runner = self.counting_runner(calls)
        result = runner.run(self.body())

        rows = self.rows(
            "SELECT action, subject, decision, detail_json FROM audit_events "
            "WHERE action = 'skill.run' ORDER BY id"
        )
        self.assertEqual([row["decision"] for row in rows], ["started", "ok"])
        final = json.loads(rows[-1]["detail_json"])
        self.assertEqual(final["traceId"], result["traceId"])
        self.assertEqual(final["skill"], "job.match")
        self.assertEqual(final["skillVersion"], 1)
        self.assertEqual(final["goalId"], self.goal["id"])
        self.assertEqual(final["jobId"], self.job_id)
        self.assertEqual(final["result"], {"score": result["score"]})
        self.assertIsInstance(final["durationMs"], int)
        self.assertNotIn("硬条件先行", rows[-1]["detail_json"])

    def test_audit_unwritable_stops_before_tool_calls(self):
        calls: list[str] = []
        runner = self.counting_runner(
            calls,
            audit_writer=lambda event: (_ for _ in ()).throw(
                RuntimeError("磁盘不可写")
            ),
        )
        with self.assertRaises(SkillError) as raised:
            runner.run(self.body())
        self.assertEqual(raised.exception.code, "AUDIT_UNAVAILABLE")
        self.assertEqual(calls, [])

    def test_route_returns_result_and_error_contract(self):
        client = TestClient(server_app.app)
        response = client.post("/api/skills/run", json=self.body())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["skill"], "job.match")
        self.assertIn("score", payload)
        self.assertEqual(len(self.service.list_for_job(self.job_id)["evaluations"]), 1)

        body = self.body()
        del body["goalId"]
        refused = client.post("/api/skills/run", json=body)
        self.assertEqual(refused.status_code, 400)
        self.assertFalse(refused.json()["ok"])
        self.assertEqual(refused.json()["code"], "MISSING_INPUT")
        self.assertIn("traceId", refused.json())


class AuditLogTest(SkillRunFixture):
    def test_write_appends_event_and_survives_new_instance(self):
        AuditLog().write(
            {
                "at": 1_800_000_000,
                "actor": "assistant",
                "action": "skill.run",
                "subject": "job.match@1",
                "decision": "ok",
                "detail": {"skill": "job.match"},
            }
        )
        rows = self.rows(
            "SELECT actor, action, subject, decision, detail_json "
            "FROM audit_events"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "ok")
        self.assertEqual(json.loads(rows[0]["detail_json"]), {"skill": "job.match"})


if __name__ == "__main__":
    unittest.main()
