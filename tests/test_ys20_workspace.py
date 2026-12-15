"""YS-20：首页快照服务与 HTTP 契约。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用真实
迁移；岗位、评估、任务与审批都是假数据，经现有服务或直接夹具写入。
模型用 :class:`FakeProvider` 但快照不应调用它（断言 0 次）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_workspace
from src.approval_service import ApprovalService
from src.evaluation_service import EvaluationService
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, ModelGateway
from src.occupancy import Occupancy
from src.storage.workspace_store import WorkspaceStore
from src.task_service import TaskService
from src.workspace_service import (
    WorkspaceService,
    _encode_cursor,
)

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


class WorkspaceFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r15-ys20-"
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
        self.clock = Clock()
        self.provider = FakeProvider("mockA", "m1")
        self.gateway = ModelGateway(
            clock=self.clock,
            provider_factory=lambda _name, _config: self.provider,
        )
        self._row = 0

    def connect(self):
        connection = sqlite3.connect(str(self.db))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def add_job(
        self,
        job_id: str,
        *,
        title: str = "后端工程师",
        platform: str = "boss",
        updated_at: int = 1_800_000_000,
        submitted: int = 0,
        drafted: int = 0,
    ) -> None:
        row_no = self._row
        self._row += 1
        fields = {
            "title": title,
            "company": "青屿科技",
            "salary": "20-30K",
            "collected_at": "2026-12-14 10:00",
        }
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (job_id, platform, job_id, title, updated_at),
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES(?, ?, ?, ?, 'test-batch')",
                (
                    f"output/{platform}/jobs_2026-12-14.json",
                    row_no,
                    job_id,
                    json.dumps(fields, ensure_ascii=False),
                ),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, ?, ?, '{}', ?)",
                (job_id, drafted, submitted, updated_at),
            )
            connection.execute(
                "INSERT INTO job_company_index(job_id, company) VALUES(?, ?)",
                (job_id, "青屿科技"),
            )
            connection.commit()

    def create_goal(self, title: str = "后端工程师") -> dict:
        return GoalService().create(
            {
                "title": title,
                "platform": "boss",
                "city": "杭州",
                "hard_conditions": {"degree": "本科"},
            }
        )

    def bump_goal_version(self, goal_id: str) -> dict:
        return GoalService().patch(
            goal_id,
            {"hard_conditions": {"degree": "硕士"}, "confirm": True},
        )

    def add_plan(self, goal_id: str, version: int, steps: list[dict]) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES(?, ?, ?, ?, ?, 'ready', ?, ?)",
                (
                    f"plan-{goal_id}-{version}",
                    goal_id,
                    version,
                    f"event-{goal_id}-{version}",
                    json.dumps({"steps": steps}, ensure_ascii=False),
                    T0,
                    T0 + 3600,
                ),
            )
            connection.commit()

    def make_task(
        self,
        task_id: str,
        *,
        platform: str,
        owner: str = "manual",
        goal_id: str | None = None,
        goal_version: int | None = None,
        actions: list[str] | None = None,
    ) -> dict:
        body = {
            "id": task_id,
            "platform": platform,
            "owner": owner,
            "steps": [{"action": action} for action in (actions or ["准备", "发送"])],
        }
        if goal_id is not None:
            body["goal_id"] = goal_id
            body["goal_version"] = goal_version
        return TaskService(Occupancy(), clock=self.clock).start(body)

    def set_task_progress(
        self, task_id: str, *, done: int, state: str, updated_at: int
    ) -> None:
        with closing(self.connect()) as connection:
            rows = connection.execute(
                "SELECT seq FROM task_steps WHERE task_id = ? ORDER BY seq",
                (task_id,),
            ).fetchall()
            for index, row in enumerate(rows, start=1):
                step_state = "done" if index <= done else "pending"
                connection.execute(
                    "UPDATE task_steps SET state = ? WHERE task_id = ? AND seq = ?",
                    (step_state, task_id, row["seq"]),
                )
            connection.execute(
                "UPDATE tasks SET state = ?, updated_at = ? WHERE id = ?",
                (state, updated_at, task_id),
            )
            connection.commit()

    def service(self) -> WorkspaceService:
        return WorkspaceService(clock=self.clock, gateway=self.gateway)


class SnapshotServiceTest(WorkspaceFixture):
    def test_empty_workspace_returns_empty_sections_and_no_errors(self):
        body = self.service().snapshot()
        self.assertEqual(body["goalId"], None)
        self.assertEqual(body["version"], None)
        self.assertEqual(body["asOf"], T0)
        self.assertIs(body["assistant"], False)
        self.assertEqual(body["jobs"], [])
        self.assertEqual(body["pending"], [])
        self.assertEqual(body["progress"], [])
        self.assertEqual(body["errors"], [])

    def test_zero_model_calls_and_assistant_flag_follows_gateway(self):
        goal = self.create_goal()
        self.add_job("job-1")
        EvaluationService().save(
            "job-1", goal["id"], goal["version"], 88, ["城市符合"]
        )
        service = self.service()
        body = service.snapshot(goal["id"], goal["version"])
        self.assertEqual(self.provider.calls, [])
        self.assertIs(body["assistant"], False)

        self.gateway.authorize(
            {
                "providers": {
                    "mockA": {"model": "m1", "capabilities": ["match"], **PRICE}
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
        again = service.snapshot(goal["id"], goal["version"])
        self.assertIs(again["assistant"], True)
        self.assertEqual(self.provider.calls, [])

        self.gateway.authorize({"authorized": {"mockA": False}})
        self.assertIs(service.snapshot(goal["id"])["assistant"], False)
        self.assertEqual(self.provider.calls, [])

    def test_manual_view_does_not_leak_goal_records(self):
        goal = self.create_goal()
        self.add_job("job-goal", title="目标岗位", updated_at=100)
        self.add_job("job-manual", title="手动岗位", updated_at=200)
        EvaluationService().save("job-goal", goal["id"], goal["version"], 90, ["匹配"])

        self.make_task("t-manual", platform="boss")
        self.set_task_progress("t-manual", done=1, state="paused", updated_at=300)
        ApprovalService(clock=self.clock).request(
            {
                "task_id": "t-manual",
                "seq": 2,
                "draft_rev": 1,
                "op": {"kind": "send_mail", "reason": "核对草稿"},
            }
        )

        self.make_task(
            "t-goal",
            platform="xhs",
            owner="assistant",
            goal_id=goal["id"],
            goal_version=goal["version"],
        )
        self.set_task_progress("t-goal", done=2, state="running", updated_at=400)
        ApprovalService(clock=self.clock).request(
            {
                "task_id": "t-goal",
                "seq": 2,
                "draft_rev": 1,
                "op": {"kind": "send_mail", "reason": "目标确认"},
            }
        )

        manual = self.service().snapshot()
        self.assertIsNone(manual["goalId"])
        self.assertIsNone(manual["version"])
        self.assertEqual([item["jobId"] for item in manual["jobs"]], ["job-manual"])
        self.assertEqual(manual["jobs"][0]["source"], "manual")
        self.assertEqual(
            [(item["taskId"], item["reason"]) for item in manual["pending"]],
            [("t-manual", "核对草稿")],
        )
        self.assertEqual(
            [(item["taskId"], item["done"], item["total"], item["state"])
             for item in manual["progress"]],
            [("t-manual", 1, 2, "paused")],
        )

        goal_view = self.service().snapshot(goal["id"], goal["version"])
        self.assertEqual([item["jobId"] for item in goal_view["jobs"]], ["job-goal"])
        self.assertEqual(
            [item["taskId"] for item in goal_view["pending"]], ["t-goal"]
        )
        self.assertEqual(
            [
                (item["taskId"], item["done"], item["total"], item["state"])
                for item in goal_view["progress"]
            ],
            [("t-goal", 2, 2, "running")],
        )

    def test_goal_jobs_come_from_current_version_and_mark_source(self):
        goal = self.create_goal()
        self.add_job("job-rec", title="推荐岗位", updated_at=300)
        self.add_job("job-saved", title="手动评估岗位", updated_at=200)
        self.add_job("job-stale", title="旧版本岗位", updated_at=100)
        self.add_plan(
            goal["id"],
            goal["version"],
            [{"id": "s1", "skill": "job.match", "jobId": "job-rec", "after": []}],
        )
        evaluations = EvaluationService()
        evaluations.save("job-rec", goal["id"], goal["version"], 91, [
            {"text": "城市符合", "matched": True, "kind": "match"}
        ])
        evaluations.save("job-saved", goal["id"], goal["version"], 70, ["手动保存"])
        evaluations.save("job-stale", goal["id"], goal["version"], 60, ["旧版本"])
        with closing(self.connect()) as connection:
            connection.execute(
                "UPDATE evaluations SET goal_version = goal_version + 1 "
                "WHERE job_id = ?",
                ("job-stale",),
            )
            connection.commit()

        body = self.service().snapshot(goal["id"], goal["version"], limit=1)
        self.assertEqual(len(body["jobs"]), 1)
        self.assertEqual(body["jobs"][0]["jobId"], "job-rec")
        self.assertEqual(body["jobs"][0]["source"], "assistant")
        self.assertEqual(body["jobs"][0]["score"], 91)
        self.assertEqual(body["jobs"][0]["title"], "推荐岗位")

        all_jobs = self.service().snapshot(goal["id"], goal["version"])
        by_id = {item["jobId"]: item for item in all_jobs["jobs"]}
        self.assertEqual(set(by_id), {"job-rec", "job-saved"})
        self.assertEqual(by_id["job-saved"]["source"], "manual")
        self.assertEqual(
            [item["jobId"] for item in all_jobs["jobs"]], ["job-rec", "job-saved"]
        )

    def test_version_mismatch_returns_latest_version_without_old_data(self):
        goal = self.create_goal()
        self.add_job("job-v1", title="旧评估", updated_at=100)
        self.add_job("job-v2", title="新评估", updated_at=200)
        evaluations = EvaluationService()
        evaluations.save("job-v1", goal["id"], goal["version"], 80, ["旧"])
        updated = self.bump_goal_version(goal["id"])
        self.assertEqual(updated["version"], 2)
        evaluations.save("job-v2", updated["id"], updated["version"], 95, ["新"])

        body = self.service().snapshot(goal["id"], version=1)
        self.assertEqual(body["version"], 2)
        self.assertEqual([item["jobId"] for item in body["jobs"]], ["job-v2"])
        self.assertEqual(body["errors"], [])

    def test_each_section_respects_limit_and_stable_order(self):
        for suffix, stamp in (("a", 100), ("b", 200), ("c", 200), ("d", 300)):
            self.add_job(f"job-{suffix}", updated_at=stamp)
        body = self.service().snapshot(limit=2)
        self.assertEqual(
            [item["jobId"] for item in body["jobs"]], ["job-d", "job-c"]
        )

    def test_cursor_is_bound_to_goal_and_section(self):
        goal = self.create_goal()
        for suffix, stamp in (("a", 100), ("b", 200), ("c", 300)):
            self.add_job(f"job-{suffix}", updated_at=stamp)
            EvaluationService().save(
                f"job-{suffix}", goal["id"], goal["version"], 80, ["匹配"]
            )
        service = self.service()
        first = service.snapshot(goal["id"], goal["version"], limit=2)
        self.assertEqual([item["jobId"] for item in first["jobs"]], ["job-c", "job-b"])
        cursor = _encode_cursor("jobs", goal["id"], goal["version"], 200, "job-b")
        second = service.snapshot(
            goal["id"], goal["version"], limit=2, cursors={"jobs": cursor}
        )
        self.assertEqual([item["jobId"] for item in second["jobs"]], ["job-a"])

        from src.workspace_service import WorkspaceError

        with self.assertRaises(WorkspaceError) as caught:
            service.snapshot(
                None, None, limit=2, cursors={"jobs": cursor}
            )
        self.assertEqual(caught.exception.code, "INVALID_CURSOR")

    def test_one_section_failure_lands_in_errors_and_others_stay_usable(self):
        self.add_job("job-1", updated_at=100)
        self.make_task("t-1", platform="boss")
        service = self.service()
        with mock.patch.object(
            WorkspaceService,
            "_pending_section",
            side_effect=sqlite3.OperationalError("boom"),
        ):
            body = service.snapshot()
        self.assertEqual([item["jobId"] for item in body["jobs"]], ["job-1"])
        self.assertEqual(body["pending"], [])
        self.assertEqual([item["taskId"] for item in body["progress"]], ["t-1"])
        self.assertEqual(len(body["errors"]), 1)
        error = body["errors"][0]
        self.assertEqual(error["section"], "pending")
        self.assertEqual(error["code"], "RETRYABLE")
        self.assertIs(error["retryable"], True)

    def test_pending_marks_expired_approval(self):
        self.make_task("t-1", platform="boss")
        ApprovalService(clock=self.clock).request(
            {
                "task_id": "t-1",
                "seq": 2,
                "draft_rev": 1,
                "op": {"kind": "send_mail", "to": ["hr@example.com"],
                       "reason": "核对草稿"},
            }
        )
        live = self.service().snapshot()
        self.assertIs(live["pending"][0]["expired"], False)
        self.assertEqual(live["pending"][0]["target"], "hr@example.com")

        self.clock.advance(16 * 60)
        expired = self.service().snapshot()
        self.assertIs(expired["pending"][0]["expired"], True)


class SnapshotApiTest(WorkspaceFixture):
    def setUp(self):
        super().setUp()
        original = routes_workspace._workspace_service
        routes_workspace._workspace_service = WorkspaceService(
            clock=self.clock, gateway=self.gateway
        )
        self.addCleanup(setattr, routes_workspace, "_workspace_service", original)
        self.client = TestClient(server_app.app)

    def get(self, **params):
        return self.client.get("/api/workspace/snapshot", params=params)

    def test_http_contract_and_empty_result(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "goalId", "version", "asOf", "assistant",
                "jobs", "pending", "progress", "errors",
            },
        )
        self.assertEqual(body["jobs"], [])
        self.assertEqual(body["errors"], [])

    def test_http_goal_view_and_manual_view(self):
        goal = self.create_goal()
        self.add_job("job-goal", title="目标岗位", updated_at=100)
        self.add_job("job-manual", title="手动岗位", updated_at=200)
        EvaluationService().save(
            "job-goal", goal["id"], goal["version"], 88, ["城市符合"]
        )

        goal_response = self.get(goalId=goal["id"], version=goal["version"], limit=20)
        self.assertEqual(goal_response.status_code, 200, goal_response.text)
        goal_body = goal_response.json()
        self.assertEqual(goal_body["goalId"], goal["id"])
        self.assertEqual(goal_body["version"], goal["version"])
        self.assertEqual(
            [item["jobId"] for item in goal_body["jobs"]], ["job-goal"]
        )

        manual_response = self.get(goalId="", limit=20)
        self.assertEqual(manual_response.status_code, 200, manual_response.text)
        manual_body = manual_response.json()
        self.assertIsNone(manual_body["goalId"])
        self.assertEqual(
            [(item["jobId"], item["source"]) for item in manual_body["jobs"]],
            [("job-manual", "manual")],
        )

    def test_http_validation_and_missing_goal(self):
        for raw in ("0", "101", "abc"):
            response = self.get(limit=raw)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(response.json()["code"], "BAD_LIMIT")

        response = self.get(version="abc")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], "BAD_VERSION")

        response = self.get(goalId="goal-missing")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "GOAL_NOT_FOUND")

        response = self.get(jobsCursor="not-a-cursor")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], "BAD_CURSOR")

    def test_http_section_failure_is_still_200(self):
        self.add_job("job-1", updated_at=100)
        with mock.patch.object(
            WorkspaceService,
            "_progress_section",
            side_effect=RuntimeError("simulated offline"),
        ):
            response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([item["jobId"] for item in body["jobs"]], ["job-1"])
        self.assertEqual(body["progress"], [])
        self.assertEqual(body["errors"][0]["section"], "progress")


if __name__ == "__main__":
    unittest.main()
