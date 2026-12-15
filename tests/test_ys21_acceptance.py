"""YS-21 独立验收：上下文对话预览、确认幂等、三处一致与 0017/0018 迁移。

与实现自测分开：只经 HTTP 路由与注入网关断言工单要求的外部行为，不依赖
``ChatService`` 内部字段或某一种实现写法。全部离线：数据落在 ``D:/tmp``
下的 ``bh-delta-r16-*`` 临时目录，模型使用记录型网关桩，不读取真实密钥，
也不发起网络请求。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_chat
from src.chat_service import ChatService
from src.goal_service import GoalService
from src.model_gateway import GatewayError
from src.storage import workspace_store
from src.storage.workspace_store import StoreError, WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000

BUSINESS_TABLES = (
    "goals",
    "goal_versions",
    "goal_plans",
    "goal_change_receipts",
    "audit_events",
)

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
    "0014_model_charges.sql",
    "0015_preference_history.sql",
    "0016_plans.sql",
)
NEW_MIGRATIONS = ("0017_chat_receipts.sql", "0018_strategy.sql")
FULL_MIGRATIONS = BASE_MIGRATIONS + NEW_MIGRATIONS
VERSIONS_16 = [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
VERSIONS_18 = VERSIONS_16 + [17, 18]
SOURCE_MIGRATIONS = Path(workspace_store.MIGRATIONS_DIR)


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class RecordingGateway:
    """记录模型请求并返回桩结果；支持按队列抛错或返回非 settled。"""

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def invoke(self, request):
        with self._lock:
            self.calls.append(json.loads(json.dumps(request, ensure_ascii=False)))
            outcome = (
                self.outcomes.pop(0)
                if self.outcomes
                else {
                    "state": "settled",
                    "result": {"patch": {"hard_conditions": {"city": "杭州"}}},
                }
            )
        if isinstance(outcome, BaseException):
            raise outcome
        return copy.deepcopy(outcome)


class ChatAcceptanceBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r16-ys21-accept-"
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
        self.gateway = RecordingGateway()
        self.goals = GoalService()
        self.chat = ChatService(
            gateway=self.gateway, goals=self.goals, clock=self.clock
        )

        original_chat = routes_chat._service
        routes_chat.set_chat_service(self.chat)
        self.addCleanup(routes_chat.set_chat_service, original_chat)
        original_goals = server_app._goal_service
        server_app._goal_service = self.goals
        self.addCleanup(setattr, server_app, "_goal_service", original_goals)
        self.client = TestClient(server_app.app)
        self._next_row = 0

        created = self.client.post(
            "/api/goals",
            json={
                "title": "后端工程师",
                "platform": "boss",
                "city": "上海",
                "query": "后端",
                "work_mode": "keyword_search",
                "resume_path": "C:/Users/demo/secret-resume-YS21.md",
                "hard_conditions": {
                    "city": "上海",
                    "history_marker": "HISTORY-GOAL-V1-MARKER",
                },
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.goal_id = created.json()["goal"]["id"]
        bumped = self.client.patch(
            f"/api/goals/{self.goal_id}",
            json={
                "confirm": True,
                "expected_version": 1,
                "hard_conditions": {"city": "上海"},
            },
        )
        self.assertEqual(bumped.status_code, 200, bumped.text)
        self.assertEqual(bumped.json()["goal"]["version"], 2)

        self.add_job(
            "job-a",
            file_key="output/boss/jobs_2026-12-01.json",
            fields={
                "title": "旧版岗位标题",
                "company": "示例科技",
                "salary": "18-25K",
                "location": "上海",
                "jd": "OLD-OCCURRENCE-HISTORY-MARKER",
                "collected_at": "2026-12-01T10:00:00Z",
            },
            goal_id=self.goal_id,
        )
        self.add_job(
            "job-a",
            file_key="output/boss/jobs_2026-12-14.json",
            fields={
                "title": "Python 后端工程师",
                "company": "示例科技",
                "salary": "20-30K",
                "location": "上海",
                "city": "上海",
                "experience": "3-5年",
                "degree": "本科",
                "skills": ["Python", "FastAPI"],
                "welfare": ["五险一金"],
                "industry": "互联网",
                "company_stage": "B轮",
                "company_scale": "100-499人",
                "company_intro": "做企业服务",
                "jd": "负责后端服务开发 SELECTED-JD-MARKER",
                "collected_at": "2026-12-14T10:00:00Z",
                "contact_phone": "13800000000",
                "recruiter_name": "王经理",
                "url": "https://www.zhipin.com/job_detail/job-a.html",
                "security_id": "sec-secret-123",
                "email": "hr@example.com",
                "wechat": "wx-secret-456",
            },
            goal_id=self.goal_id,
        )
        self.add_job(
            "job-b",
            fields={
                "title": "OTHER-JOB-TITLE-另一个岗位",
                "company": "OTHER-COMPANY-别家公司",
                "salary": "30-40K",
                "location": "北京",
                "jd": "OTHER-JOB-JD-MARKER",
                "collected_at": "2026-12-14T10:00:00Z",
            },
            goal_id=self.goal_id,
        )

    # ── 夹具 ──────────────────────────────────────────────────────────────

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def add_job(
        self,
        job_id: str,
        *,
        fields: dict,
        goal_id: str | None = None,
        file_key: str = "output/boss/jobs_2026-12-14.json",
    ) -> None:
        self._next_row += 1
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO jobs("
                "id, platform, source_id, title, updated_at"
                ") VALUES(?, 'boss', ?, ?, ?)",
                (job_id, job_id, fields.get("title", job_id), T0),
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json"
                ") VALUES(?, ?, ?, ?)",
                (
                    file_key,
                    self._next_row,
                    job_id,
                    json.dumps(fields, ensure_ascii=False),
                ),
            )
            connection.execute(
                "INSERT OR IGNORE INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, 0, 0, '{}', ?)",
                (job_id, T0),
            )
            if goal_id is not None:
                exists = connection.execute(
                    "SELECT 1 FROM evaluations WHERE job_id = ? AND goal_id = ?",
                    (job_id, goal_id),
                ).fetchone()
                if exists is None:
                    connection.execute(
                        "INSERT INTO evaluations("
                        "id, job_id, goal_id, goal_version, score, reasons_json, "
                        "created_at, updated_at"
                        ") VALUES(?, ?, ?, 2, 80, '[]', ?, ?)",
                        (f"eval-{job_id}-{goal_id}", job_id, goal_id, T0, T0),
                    )
            connection.commit()

    def seed_plan(self, plan_id: str = "plan-active") -> str:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES(?, ?, 2, ?, '{\"steps\": []}', 'ready', ?, ?)",
                (plan_id, self.goal_id, f"evt-{plan_id}", T0 - 10, T0 + 600),
            )
            connection.commit()
        return plan_id

    def count(self, table: str) -> int:
        with closing(self.connect()) as connection:
            return int(
                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )

    def business_counts(self) -> dict[str, int]:
        return {table: self.count(table) for table in BUSINESS_TABLES}

    def plan_state(self, plan_id: str) -> str:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT state FROM goal_plans WHERE id = ?", (plan_id,)
            ).fetchone()
        self.assertIsNotNone(row)
        return str(row["state"])

    def goal_version(self) -> int:
        listed = self.client.get("/api/goals")
        self.assertEqual(listed.status_code, 200, listed.text)
        goal = next(
            item for item in listed.json()["goals"] if item["id"] == self.goal_id
        )
        return int(goal["version"])

    def preview(self, **overrides):
        payload = {
            "goalId": self.goal_id,
            "version": 2,
            "jobId": "job-a",
            "message": "只看杭州",
        }
        payload.update(overrides)
        return self.client.post("/api/chat/preview", json=payload)

    def confirm(self, **payload):
        body = {"goalId": self.goal_id}
        body.update(payload)
        return self.client.post(
            f"/api/goals/{self.goal_id}/confirm", json=body
        )

    def assert_three_views(self, version: int, hard_conditions: dict) -> None:
        listed = self.client.get("/api/goals")
        self.assertEqual(listed.status_code, 200, listed.text)
        goal = next(
            item for item in listed.json()["goals"] if item["id"] == self.goal_id
        )
        versions_response = self.client.get(
            f"/api/goals/{self.goal_id}/versions"
        )
        self.assertEqual(versions_response.status_code, 200, versions_response.text)
        versions = versions_response.json()["versions"]
        snapshot = self.client.get(
            "/api/workspace/snapshot", params={"goalId": self.goal_id}
        )
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        snapshot_body = snapshot.json()

        self.assertEqual(goal["version"], version)
        self.assertEqual(goal["hard_conditions"], hard_conditions)
        self.assertEqual(versions[0]["version"], version)
        self.assertEqual(versions[0]["hard_conditions"], hard_conditions)
        self.assertEqual(snapshot_body["version"], version)
        self.assertEqual(snapshot_body["errors"], [])

    # ── YS-21 验收 ────────────────────────────────────────────────────────

    def test_preview_request_only_carries_selected_job_fields(self):
        before = self.business_counts()
        response = self.preview()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"], body)
        self.assertTrue(body["previewId"])
        self.assertEqual(self.business_counts(), before)

        self.assertEqual(len(self.gateway.calls), 1)
        request = self.gateway.calls[0]
        self.assertEqual(request["capability"], "chat")
        serialized = json.dumps(request, ensure_ascii=False)
        for forbidden in (
            "job-b",
            "OTHER-JOB-TITLE",
            "OTHER-JOB-JD-MARKER",
            "OTHER-COMPANY",
            "secret-resume-YS21",
            "C:/Users/demo",
            "HISTORY-GOAL-V1-MARKER",
            "OLD-OCCURRENCE-HISTORY-MARKER",
            "13800000000",
            "王经理",
            "hr@example.com",
            "sec-secret-123",
            "wx-secret-456",
            "www.zhipin.com",
            "简历",
        ):
            self.assertNotIn(forbidden, serialized)

        payload = request["payload"]
        self.assertNotIn("resume_path", payload["goal"])
        job = payload["job"]
        self.assertEqual(job.get("job_id"), "job-a")
        self.assertEqual(job.get("title"), "Python 后端工程师")
        self.assertIn("SELECTED-JD-MARKER", str(job.get("jd", "")))
        for forbidden_key in (
            "contact_phone",
            "recruiter_name",
            "email",
            "security_id",
            "url",
            "wechat",
        ):
            self.assertNotIn(forbidden_key, job)

    def test_cancel_preview_leaves_goals_plans_receipts_unchanged(self):
        plan_id = self.seed_plan()
        before = self.business_counts()
        preview = self.preview()
        self.assertEqual(preview.status_code, 200, preview.text)
        body = preview.json()
        self.assertTrue(body["changed"])
        self.assertTrue(body["hardChange"])
        self.assertTrue(body["stopsActivePlans"])
        self.assertEqual(self.business_counts(), before)

        cancelled = self.chat.cancel(self.goal_id, body["previewId"])
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.plan_state(plan_id), "ready")

        after_cancel = self.confirm(
            previewId=body["previewId"],
            requestId="r-after-cancel",
            expectedVersion=2,
            patch=body["patch"],
        )
        self.assertEqual(after_cancel.status_code, 409, after_cancel.text)
        self.assertFalse(after_cancel.json()["ok"])
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.plan_state(plan_id), "ready")

    def test_edit_reissues_preview_and_rejects_old_preview(self):
        first_response = self.preview()
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()
        calls_before = len(self.gateway.calls)
        edited = self.client.post(
            "/api/chat/preview",
            json={
                "goalId": self.goal_id,
                "version": 2,
                "previewId": first["previewId"],
                "patch": {"hard_conditions": {"city": "杭州", "degree": "本科"}},
            },
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        second = edited.json()
        self.assertNotEqual(first["previewId"], second["previewId"])
        self.assertEqual(
            second["patch"], {"hard_conditions": {"city": "杭州", "degree": "本科"}}
        )
        self.assertEqual(
            len(self.gateway.calls), calls_before, "编辑重签发不得再次调用模型"
        )
        before = self.business_counts()

        stale = self.confirm(
            previewId=first["previewId"],
            requestId="r-stale-edit",
            expectedVersion=2,
            patch=first["patch"],
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        stale_body = stale.json()
        self.assertFalse(stale_body["ok"])
        self.assertTrue(
            str(stale_body.get("code") or "").startswith("PREVIEW_"), stale_body
        )
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goal_version(), 2)

        saved = self.confirm(
            previewId=second["previewId"],
            requestId="r-edited",
            expectedVersion=2,
            patch=second["patch"],
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["savedVersion"], 3)
        self.assert_three_views(
            3, {"city": "杭州", "degree": "本科"}
        )

    def test_double_click_and_replay_bump_once_and_three_views_agree(self):
        plan_id = self.seed_plan()
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO goal_search_strategy("
                "goal_id, version, strategy"
                ") VALUES(?, 2, 'precise')",
                (self.goal_id,),
            )
            connection.commit()
        preview_response = self.preview()
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        payload = {
            "goalId": self.goal_id,
            "previewId": preview["previewId"],
            "requestId": "r-double",
            "expectedVersion": 2,
            "patch": preview["patch"],
        }

        clients = [TestClient(server_app.app), TestClient(server_app.app)]

        def hit(client: TestClient):
            return client.post(f"/api/goals/{self.goal_id}/confirm", json=payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(hit, clients))
        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["goalId"], self.goal_id)
            self.assertEqual(response.json()["savedVersion"], 3)

        replay = self.client.post(
            f"/api/goals/{self.goal_id}/confirm", json=payload
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["savedVersion"], 3)

        self.assert_three_views(3, {"city": "杭州"})
        versions = self.client.get(
            f"/api/goals/{self.goal_id}/versions"
        ).json()["versions"]
        self.assertEqual([item["version"] for item in versions], [3, 2, 1])
        stale_snapshot = self.client.get(
            "/api/workspace/snapshot",
            params={"goalId": self.goal_id, "version": 2},
        )
        self.assertEqual(stale_snapshot.status_code, 200, stale_snapshot.text)
        self.assertEqual(stale_snapshot.json()["version"], 3)

        self.assertEqual(self.count("goal_change_receipts"), 1)
        self.assertEqual(self.count("audit_events"), 1)
        self.assertEqual(self.plan_state(plan_id), "obsolete")
        with closing(self.connect()) as connection:
            strategy = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = 3",
                (self.goal_id,),
            ).fetchone()
        self.assertIsNotNone(strategy)
        self.assertEqual(strategy["strategy"], "precise")

        conflict = self.client.post(
            f"/api/goals/{self.goal_id}/confirm",
            json={**payload, "patch": {"hard_conditions": {"city": "宁波"}}},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertFalse(conflict.json()["ok"])
        other_request = self.client.post(
            f"/api/goals/{self.goal_id}/confirm",
            json={**payload, "requestId": "r-other"},
        )
        self.assertEqual(other_request.status_code, 409, other_request.text)
        self.assertFalse(other_request.json()["ok"])
        self.assertEqual(self.goal_version(), 3)
        self.assertEqual(self.count("goal_change_receipts"), 1)

    def test_version_conflict_and_expired_preview_reject_without_writes(self):
        first = self.preview().json()
        self.clock.advance(301)
        before = self.business_counts()
        expired = self.confirm(
            previewId=first["previewId"],
            requestId="r-expired",
            expectedVersion=2,
            patch=first["patch"],
        )
        self.assertEqual(expired.status_code, 410, expired.text)
        self.assertFalse(expired.json()["ok"])
        self.assertEqual(expired.json().get("code"), "PREVIEW_EXPIRED")
        self.assertEqual(self.business_counts(), before)

        second = self.preview().json()
        manual = self.client.patch(
            f"/api/goals/{self.goal_id}",
            json={
                "confirm": True,
                "expected_version": 2,
                "hard_conditions": {"city": "苏州"},
            },
        )
        self.assertEqual(manual.status_code, 200, manual.text)
        self.assertEqual(manual.json()["goal"]["version"], 3)
        before_confirm = self.business_counts()

        conflict = self.confirm(
            previewId=second["previewId"],
            requestId="r-version-conflict",
            expectedVersion=2,
            patch=second["patch"],
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertFalse(conflict.json()["ok"])
        self.assertEqual(conflict.json().get("current_version"), 3)
        self.assertEqual(self.business_counts(), before_confirm)
        self.assertEqual(self.goal_version(), 3)

        old_version = self.preview(version=2)
        self.assertEqual(old_version.status_code, 409, old_version.text)
        self.assertFalse(old_version.json()["ok"])
        self.assertEqual(old_version.json().get("current_version"), 3)

        current = self.preview(version=3).json()
        stale_expected = self.confirm(
            previewId=current["previewId"],
            requestId="r-stale-expected",
            expectedVersion=2,
            patch=current["patch"],
        )
        self.assertEqual(stale_expected.status_code, 409, stale_expected.text)
        self.assertFalse(stale_expected.json()["ok"])
        self.assertEqual(self.count("goal_change_receipts"), 0)
        self.assertEqual(self.goal_version(), 3)

    def test_notification_loss_then_reload_three_views_consistent(self):
        def broken(_event):
            raise RuntimeError("subscriber offline")

        unsubscribe = self.chat.subscribe(broken)
        self.addCleanup(unsubscribe)
        preview = self.preview().json()
        saved = self.confirm(
            previewId=preview["previewId"],
            requestId="r-notify",
            expectedVersion=2,
            patch=preview["patch"],
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["savedVersion"], 3)
        self.assert_three_views(3, {"city": "杭州"})

    def test_closing_chat_keeps_manual_edit_history_and_receipts(self):
        preview = self.preview().json()
        saved = self.confirm(
            previewId=preview["previewId"],
            requestId="r-keep",
            expectedVersion=2,
            patch=preview["patch"],
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["savedVersion"], 3)

        self.gateway.outcomes.append(
            GatewayError("UNAVAILABLE", "对话模型已停用", status_code=503)
        )
        failed = self.preview(version=3)
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertFalse(failed.json()["ok"])
        self.assertEqual(self.goal_version(), 3)

        manual = self.client.patch(
            f"/api/goals/{self.goal_id}",
            json={
                "confirm": True,
                "expected_version": 3,
                "hard_conditions": {"city": "苏州"},
            },
        )
        self.assertEqual(manual.status_code, 200, manual.text)
        self.assertEqual(manual.json()["goal"]["version"], 4)
        versions = self.client.get(
            f"/api/goals/{self.goal_id}/versions"
        ).json()["versions"]
        self.assertEqual([item["version"] for item in versions], [4, 3, 2, 1])
        self.assertEqual(versions[1]["hard_conditions"], {"city": "杭州"})

        replay = self.confirm(
            previewId=preview["previewId"],
            requestId="r-keep",
            expectedVersion=2,
            patch=preview["patch"],
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["savedVersion"], 3)
        self.assertEqual(self.goal_version(), 4)
        self.assertEqual(self.count("goal_change_receipts"), 1)


class MigrationAcceptanceTest(unittest.TestCase):
    """0017 / 0018 迁移：全新库、旧库追加、失败备份恢复。"""

    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r16-ys21-mig-"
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

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def versions(self) -> list[int]:
        with closing(self.connect()) as connection:
            return [
                int(row["version"])
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]

    def tables(self) -> set[str]:
        with closing(self.connect()) as connection:
            return {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }

    def goal_title(self, goal_id: str) -> str:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT title FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        self.assertIsNotNone(row)
        return str(row["title"])

    def test_fresh_database_applies_through_0018(self):
        self.copy_migrations(FULL_MIGRATIONS)
        result = WorkspaceStore().prepare()

        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(result["applied"], VERSIONS_18)
        self.assertEqual(self.versions(), VERSIONS_18)
        self.assertTrue(
            {"goal_change_receipts", "goal_search_strategy"}.issubset(
                self.tables()
            )
        )
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES('g-fresh', '标题', 'boss', '{}', 'active', 1, 1, 1)"
            )
            connection.execute(
                "INSERT INTO goal_versions("
                "goal_id, version, hard_conditions, created_at"
                ") VALUES('g-fresh', 1, '{}', 1)"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_change_receipts("
                    "request_id, preview_id, goal_id, payload_hash, "
                    "base_version, saved_version, saved_at"
                    ") VALUES('r-bad', 'p-bad', 'g-fresh', ?, 1, 3, 1)",
                    ("a" * 64,),
                )
            connection.execute(
                "INSERT INTO goal_change_receipts("
                "request_id, preview_id, goal_id, payload_hash, "
                "base_version, saved_version, saved_at"
                ") VALUES('r-ok', 'p-ok', 'g-fresh', ?, 1, 2, 1)",
                ("a" * 64,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_search_strategy("
                    "goal_id, version, strategy"
                    ") VALUES('g-fresh', 1, 'turbo')"
                )
            connection.execute(
                "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                "VALUES('g-fresh', 1, 'precise')"
            )
            connection.commit()

    def test_old_database_appends_0017_0018_and_keeps_data(self):
        self.copy_migrations(BASE_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(self.versions(), VERSIONS_16)
        goal = GoalService().create(
            {"title": "保留的旧目标", "platform": "boss"}
        )
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES('plan-old', ?, 1, 'evt-old', '{\"steps\": []}', "
                "'ready', 1, 60)",
                (goal["id"],),
            )
            connection.commit()

        self.copy_migrations(NEW_MIGRATIONS)
        upgraded = WorkspaceStore().prepare()

        self.assertEqual(upgraded["state"], "ready", upgraded)
        self.assertEqual(upgraded["applied"], [17, 18])
        self.assertIsNotNone(upgraded["backup_id"])
        self.assertEqual(self.versions(), VERSIONS_18)
        self.assertTrue(
            {"goal_change_receipts", "goal_search_strategy"}.issubset(
                self.tables()
            )
        )
        self.assertEqual(self.goal_title(goal["id"]), "保留的旧目标")
        with closing(self.connect()) as connection:
            plan = connection.execute(
                "SELECT state FROM goal_plans WHERE id = 'plan-old'"
            ).fetchone()
        self.assertEqual(plan["state"], "ready")

        second = WorkspaceStore().prepare()
        self.assertEqual(second["state"], "ready", second)
        self.assertEqual(second["applied"], [])
        self.assertEqual(self.goal_title(goal["id"]), "保留的旧目标")

    def test_failed_post_commit_check_restores_backup(self):
        self.copy_migrations(BASE_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        goal = GoalService().create(
            {"title": "回退后仍存在", "platform": "boss"}
        )
        self.copy_migrations(NEW_MIGRATIONS)

        with mock.patch.object(
            workspace_store.WorkspaceStore,
            "_validate_after_commit",
            side_effect=StoreError("DB_INTEGRITY_FAILED", "独立验收注入"),
        ):
            failed = WorkspaceStore().prepare()

        self.assertEqual(failed["state"], "restored", failed)
        self.assertEqual(failed["error"], "POST_COMMIT_CHECK_FAILED")
        self.assertIsNotNone(failed["backup_id"])
        self.assertEqual(self.versions(), VERSIONS_16)
        self.assertNotIn("goal_change_receipts", self.tables())
        self.assertNotIn("goal_search_strategy", self.tables())
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")

        retried = WorkspaceStore().prepare()
        self.assertEqual(retried["state"], "ready", retried)
        self.assertEqual(retried["applied"], [17, 18])
        self.assertEqual(self.versions(), VERSIONS_18)
        self.assertEqual(self.goal_title(goal["id"]), "回退后仍存在")


if __name__ == "__main__":
    unittest.main()
