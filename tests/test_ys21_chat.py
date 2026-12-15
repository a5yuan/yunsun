"""YS-21：上下文对话与可编辑目标卡片（后端）。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用真实迁移
（含 ``0017_chat_receipts.sql``）；模型一律是 :class:`FakeProvider`，不读真实
密钥、不发外部请求、不触碰真实用户数据。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_chat
from src.chat_service import (
    JOB_ALLOWED_FIELDS,
    ChatError,
    ChatService,
)
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, ModelGateway
from src.workspace_service import WorkspaceService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class ChatTestBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r16-ys21-"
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
        self.clock = Clock()
        self.provider = FakeProvider(
            "mockA",
            "m1",
            output={"patch": {"hard_conditions": {"city": "杭州"}}},
            usage={"outputUnits": 32},
        )
        self.gateway = ModelGateway(
            clock=self.clock,
            provider_factory=lambda _name, _config: self.provider,
            cache_limit=0,
        )
        self.gateway.authorize(
            {
                "providers": {
                    "mockA": {
                        "model": "m1",
                        "capabilities": ["chat"],
                        "inputMicroPer1k": 0,
                        "outputMicroPer1k": 0,
                    }
                },
                "routes": {"primary": "mockA"},
                "authorized": {"mockA": True},
                "limits": {
                    "dailyMicro": 1_000_000,
                    "monthlyMicro": 1_000_000,
                    "goalMicro": 1_000_000,
                },
            }
        )
        self.chat = ChatService(gateway=self.gateway, clock=self.clock)

        self.goal = self.goals.create(
            {
                "title": "后端工程师",
                "platform": "boss",
                "city": "上海",
                "query": "后端",
                "work_mode": "keyword_search",
                "resume_path": "C:/Users/demo/resume.md",
                "hard_conditions": {"city": "上海"},
            }
        )
        self.goal_id = self.goal["id"]
        self._next_row = 0
        self.add_job(
            "job-a",
            fields={
                "title": "Python 后端工程师",
                "company": "示例科技",
                "salary": "20-30K",
                "location": "上海",
                "experience": "3-5年",
                "degree": "本科",
                "skills": ["Python", "FastAPI"],
                "welfare": ["五险一金"],
                "industry": "互联网",
                "company_stage": "B轮",
                "company_scale": "100-499人",
                "company_intro": "做企业服务",
                "jd": "负责后端服务开发",
                "contact_phone": "13800000000",
                "recruiter_name": "王经理",
                "url": "https://www.zhipin.com/job_detail/job-a.html",
                "security_id": "sec-secret-123",
                "email": "hr@example.com",
            },
            goal_id=self.goal_id,
        )
        self.add_job(
            "job-b",
            fields={
                "title": "另一个岗位的唯一标题XYZ",
                "company": "别家公司",
                "salary": "30-40K",
                "location": "北京",
                "jd": "别的岗位内容标记UNIQUE-JD",
            },
            goal_id=self.goal_id,
        )

    # ── 夹具 ──────────────────────────────────────────────────────────────

    def add_job(
        self,
        job_id: str,
        *,
        fields: dict,
        goal_id: str | None = None,
        updated_at: int = T0,
    ) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', ?, ?, ?)",
                (job_id, job_id, fields.get("title", job_id), updated_at),
            )
            row_no = self._next_row
            self._next_row += 1
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json"
                ") VALUES('output/boss/jobs_2026-12-14.json', ?, ?, ?)",
                (
                    row_no,
                    job_id,
                    json.dumps(fields, ensure_ascii=False),
                ),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, 0, 0, '{}', ?)",
                (job_id, updated_at),
            )
            if goal_id is not None:
                connection.execute(
                    "INSERT INTO evaluations("
                    "id, job_id, goal_id, goal_version, score, reasons_json, "
                    "created_at, updated_at"
                    ") VALUES(?, ?, ?, 1, 80, '[]', ?, ?)",
                    (f"eval-{job_id}-{goal_id}", job_id, goal_id, T0, T0),
                )
            connection.commit()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def count(self, table: str) -> int:
        with closing(self.connect()) as connection:
            return int(
                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )

    def business_counts(self) -> dict[str, int]:
        return {
            table: self.count(table)
            for table in (
                "goals",
                "goal_versions",
                "goal_plans",
                "goal_search_strategy",
                "goal_change_receipts",
                "audit_events",
            )
        }

    def preview(self, **overrides) -> dict:
        args = {
            "goal_id": self.goal_id,
            "version": 1,
            "job_id": "job-a",
            "message": "只看杭州",
        }
        args.update(overrides)
        return self.chat.preview(**args)

    def confirm(self, preview: dict, request_id: str = "r1", **overrides) -> dict:
        args = {
            "preview_id": preview["previewId"],
            "request_id": request_id,
            "expected_version": 1,
            "patch": preview["patch"],
        }
        args.update(overrides)
        return self.chat.confirm(self.goal_id, **args)


class MigrationTest(ChatTestBase):
    def test_receipts_table_columns_check_and_fk(self):
        with closing(self.connect()) as connection:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(goal_change_receipts)"
                ).fetchall()
            }
            self.assertEqual(
                columns,
                {
                    "request_id",
                    "preview_id",
                    "goal_id",
                    "payload_hash",
                    "base_version",
                    "saved_version",
                    "saved_at",
                },
            )
            versions = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
            self.assertIn(17, versions)
            receipt = {
                "request_id": "r-check",
                "preview_id": "p-check",
                "goal_id": self.goal_id,
                "payload_hash": "a" * 64,
                "base_version": 1,
                "saved_version": 3,
                "saved_at": T0,
            }
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_change_receipts("
                    "request_id, preview_id, goal_id, payload_hash, "
                    "base_version, saved_version, saved_at"
                    ") VALUES(:request_id, :preview_id, :goal_id, :payload_hash, "
                    ":base_version, :saved_version, :saved_at)",
                    receipt,
                )
            bad_goal = dict(receipt, request_id="r-badgoal", preview_id="p-badgoal",
                            goal_id="goal-missing", saved_version=2)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO goal_change_receipts("
                    "request_id, preview_id, goal_id, payload_hash, "
                    "base_version, saved_version, saved_at"
                    ") VALUES(:request_id, :preview_id, :goal_id, :payload_hash, "
                    ":base_version, :saved_version, :saved_at)",
                    bad_goal,
                )
            ok = dict(receipt, request_id="r-ok", preview_id="p-ok", saved_version=2)
            connection.execute(
                "INSERT INTO goal_change_receipts("
                "request_id, preview_id, goal_id, payload_hash, "
                "base_version, saved_version, saved_at"
                ") VALUES(:request_id, :preview_id, :goal_id, :payload_hash, "
                ":base_version, :saved_version, :saved_at)",
                ok,
            )


class PreviewTest(ChatTestBase):
    def test_only_selected_job_allowed_fields_enter_model_request(self):
        result = self.preview()
        self.assertEqual(len(self.provider.calls), 1)
        payload = self.provider.calls[0]
        job = payload["job"]
        self.assertEqual(job["job_id"], "job-a")
        self.assertTrue(set(job).issubset(set(JOB_ALLOWED_FIELDS)))
        self.assertEqual(job["title"], "Python 后端工程师")
        self.assertEqual(job["company"], "示例科技")
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        for marker in (
            "13800000000",
            "王经理",
            "sec-secret-123",
            "hr@example.com",
            "另一个岗位的唯一标题XYZ",
            "UNIQUE-JD",
            "别家公司",
            "C:/Users/demo/resume.md",
        ):
            self.assertNotIn(marker, serialized)
        self.assertNotIn("resume_path", payload["goal"])
        self.assertEqual(payload["message"], "只看杭州")
        self.assertEqual(result["previewId"][0], "p")
        self.assertEqual(result["before"], {"hard_conditions": {"city": "上海"}})
        self.assertEqual(result["patch"], {"hard_conditions": {"city": "杭州"}})
        self.assertEqual(result["expiresAt"], T0 + 300)
        self.assertTrue(result["hardChange"])
        self.assertTrue(result["requiresConfirm"])

    def test_preview_and_cancel_leave_zero_business_writes(self):
        before = self.business_counts()
        result = self.preview()
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)

        cancelled = self.chat.cancel(self.goal_id, result["previewId"])
        self.assertEqual(cancelled, {"cancelled": True})
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        with self.assertRaises(ChatError) as ctx:
            self.confirm(result)
        self.assertEqual(ctx.exception.code, "PREVIEW_INVALID")
        self.assertEqual(self.business_counts(), before)

    def test_job_association_is_checked_before_model_call(self):
        other = self.goals.create({"title": "另一个目标", "platform": "boss"})
        self.add_job("job-other", fields={"title": "别家目标岗位"}, goal_id=other["id"])
        with self.assertRaises(ChatError) as ctx:
            self.preview(job_id="job-other")
        self.assertEqual(ctx.exception.code, "JOB_GOAL_MISMATCH")
        self.assertEqual(len(self.provider.calls), 0)

        with self.assertRaises(ChatError) as ctx:
            self.preview(job_id="job-missing")
        self.assertEqual(ctx.exception.code, "JOB_NOT_FOUND")
        self.assertEqual(len(self.provider.calls), 0)

        # 没有岗位关联的历史岗位可作为未归类岗位讨论目标。
        self.add_job("job-free", fields={"title": "手动岗位"})
        ok = self.preview(job_id="job-free")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.provider.calls[0]["job"]["job_id"], "job-free")
        self.assertIn("previewId", ok)

    def test_edit_reissues_preview_and_invalidates_old(self):
        first = self.preview()
        calls_before = len(self.provider.calls)
        second = self.chat.preview(
            self.goal_id,
            1,
            None,
            None,
            preview_id=first["previewId"],
            edited_patch={"hard_conditions": {"city": "杭州", "degree": "本科"}},
        )
        self.assertEqual(len(self.provider.calls), calls_before)
        self.assertNotEqual(first["previewId"], second["previewId"])
        self.assertEqual(
            second["patch"], {"hard_conditions": {"city": "杭州", "degree": "本科"}}
        )
        self.assertEqual(second["before"], {"hard_conditions": {"city": "上海"}})

        with self.assertRaises(ChatError) as ctx:
            self.confirm(first)
        self.assertEqual(ctx.exception.code, "PREVIEW_STALE")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)

        saved = self.confirm(second)
        self.assertEqual(saved["savedVersion"], 2)
        goal = self.goals.get(self.goal_id)
        self.assertEqual(goal["hard_conditions"], {"city": "杭州", "degree": "本科"})

    def test_superseded_preview_is_stale_with_zero_writes(self):
        first = self.preview()
        second = self.preview(message="只看苏州")
        before = self.business_counts()
        with self.assertRaises(ChatError) as ctx:
            self.confirm(first, request_id="r-old")
        self.assertEqual(ctx.exception.code, "PREVIEW_STALE")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        # 最新凭据仍可确认且只升一版。
        saved = self.confirm(second, request_id="r-new")
        self.assertEqual(saved["savedVersion"], 2)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 2)

    def test_patch_whitelist_rejects_disallowed_or_invalid_fields(self):
        before = self.business_counts()
        for bad in (
            {"status": "paused"},
            {"resume_path": "C:/Users/demo/other.md"},
            {"cities": ["杭州"]},
            {"title": ""},
        ):
            self.provider.output = {"patch": bad}
            with self.assertRaises(ChatError) as ctx:
                self.preview()
            self.assertEqual(ctx.exception.code, "INVALID_PATCH", bad)
        self.provider.output = "not json"
        with self.assertRaises(ChatError) as ctx:
            self.preview()
        self.assertEqual(ctx.exception.code, "INVALID_OUTPUT")
        self.assertEqual(self.business_counts(), before)

    def test_model_unknown_does_not_issue_preview_or_write(self):
        self.provider.error = RuntimeError("boom")
        before = self.business_counts()
        with self.assertRaises(ChatError) as ctx:
            self.preview()
        self.assertEqual(ctx.exception.code, "MODEL_UNKNOWN")
        self.assertEqual(self.business_counts(), before)
        # 失败后恢复模型可继续预览。
        self.provider.error = None
        self.provider.output = {"patch": {"hard_conditions": {"city": "杭州"}}}
        self.assertIn("previewId", self.preview())


class ConfirmTest(ChatTestBase):
    def test_double_click_and_replay_bump_only_one_version(self):
        preview = self.preview()
        args = {
            "preview_id": preview["previewId"],
            "request_id": "r-double",
            "expected_version": 1,
            "patch": preview["patch"],
        }

        def hit():
            return self.chat.confirm(self.goal_id, **args)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in (pool.submit(hit), pool.submit(hit))]
        self.assertEqual(
            results,
            [
                {"goalId": self.goal_id, "savedVersion": 2},
                {"goalId": self.goal_id, "savedVersion": 2},
            ],
        )
        # 断线重放同请求同内容仍返回原结果。
        replay = self.chat.confirm(self.goal_id, **args)
        self.assertEqual(replay, {"goalId": self.goal_id, "savedVersion": 2})

        goal = self.goals.get(self.goal_id)
        self.assertEqual(goal["version"], 2)
        self.assertEqual(len(self.goals.versions(self.goal_id)), 2)
        self.assertEqual(self.count("goal_change_receipts"), 1)
        self.assertEqual(self.count("audit_events"), 1)

        # 同 request 不同内容 / 同 preview 不同 request 都拒绝。
        with self.assertRaises(ChatError) as ctx:
            self.chat.confirm(
                self.goal_id,
                preview_id=preview["previewId"],
                request_id="r-double",
                expected_version=1,
                patch={"hard_conditions": {"city": "宁波"}},
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")
        with self.assertRaises(ChatError) as ctx:
            self.chat.confirm(
                self.goal_id,
                preview_id=preview["previewId"],
                request_id="r-other",
                expected_version=1,
                patch=preview["patch"],
            )
        self.assertEqual(ctx.exception.code, "PREVIEW_CONFLICT")
        self.assertEqual(self.goals.get(self.goal_id)["version"], 2)
        self.assertEqual(self.count("goal_change_receipts"), 1)

    def test_confirm_obsoletes_old_plan_audits_and_writes_receipt(self):
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES('plan-old', ?, 1, 'evt-1', '{\"steps\":[]}', 'ready', ?, ?)",
                (self.goal_id, T0 - 60, T0 + 60),
            )
            connection.execute(
                "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                "VALUES(?, 1, 'precise')",
                (self.goal_id,),
            )
            connection.commit()

        preview = self.preview()
        self.assertTrue(preview["stopsActivePlans"])
        saved = self.confirm(preview, request_id="r-plan")
        self.assertEqual(saved["savedVersion"], 2)

        with closing(self.connect()) as connection:
            plan = connection.execute(
                "SELECT state FROM goal_plans WHERE id = 'plan-old'"
            ).fetchone()
            self.assertEqual(plan["state"], "obsolete")
            strategy = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = 2",
                (self.goal_id,),
            ).fetchone()
            self.assertEqual(strategy["strategy"], "precise")
            receipt = connection.execute(
                "SELECT * FROM goal_change_receipts WHERE request_id = 'r-plan'"
            ).fetchone()
            self.assertEqual(receipt["preview_id"], preview["previewId"])
            self.assertEqual(int(receipt["base_version"]), 1)
            self.assertEqual(int(receipt["saved_version"]), 2)
            self.assertEqual(int(receipt["saved_at"]), T0)
            self.assertEqual(len(receipt["payload_hash"]), 64)
            audit = connection.execute(
                "SELECT actor, action, subject, decision, detail_json "
                "FROM audit_events WHERE action = 'goal.confirm'"
            ).fetchone()
            self.assertEqual(audit["actor"], "chat")
            self.assertEqual(audit["subject"], self.goal_id)
            self.assertEqual(audit["decision"], "saved")
            detail = json.loads(audit["detail_json"])
            self.assertEqual(detail["fromVersion"], 1)
            self.assertEqual(detail["toVersion"], 2)
            self.assertEqual(detail["requestId"], "r-plan")
            self.assertNotIn("杭州", audit["detail_json"])

    def test_notification_loss_then_reload_three_views_consistent(self):
        def broken(_event):
            raise RuntimeError("subscriber offline")

        unsubscribe = self.chat.subscribe(broken)
        self.addCleanup(unsubscribe)
        preview = self.preview()
        saved = self.confirm(preview, request_id="r-notify")
        self.assertEqual(saved, {"goalId": self.goal_id, "savedVersion": 2})

        # 三处重新加载：目标页、版本历史、首页快照。
        goal = self.goals.get(self.goal_id)
        versions = self.goals.versions(self.goal_id)
        snapshot = WorkspaceService(
            clock=self.clock, gateway=self.gateway
        ).snapshot(self.goal_id)
        self.assertEqual(goal["version"], 2)
        self.assertEqual(goal["hard_conditions"], {"city": "杭州"})
        self.assertEqual(versions[0]["version"], 2)
        self.assertEqual(versions[0]["hard_conditions"], {"city": "杭州"})
        self.assertEqual(snapshot["version"], 2)
        self.assertEqual(snapshot["errors"], [])
        # 带旧版本的快照也只能看到最新版本，旧值不能覆盖。
        stale = WorkspaceService(
            clock=self.clock, gateway=self.gateway
        ).snapshot(self.goal_id, version=1)
        self.assertEqual(stale["version"], 2)
        # 对话重新打开时按新版本与最新硬条件继续。
        self.provider.output = {"patch": {"hard_conditions": {"city": "宁波"}}}
        fresh = self.chat.preview(self.goal_id, 2, None, "只看宁波")
        self.assertEqual(fresh["before"], {"hard_conditions": {"city": "杭州"}})

    def test_preview_expired_and_version_conflict_rejected(self):
        first = self.preview()
        self.clock.advance(301)
        before = self.business_counts()
        with self.assertRaises(ChatError) as ctx:
            self.confirm(first)
        self.assertEqual(ctx.exception.code, "PREVIEW_EXPIRED")
        self.assertEqual(ctx.exception.status_code, 410)
        self.assertEqual(self.business_counts(), before)

        second = self.preview()
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        # 手动页抢先保存硬条件，版本升到 2。
        self.goals.patch(
            self.goal_id,
            {
                "hard_conditions": {"city": "苏州"},
                "confirm": True,
                "expected_version": 1,
            },
        )
        with self.assertRaises(ChatError) as ctx:
            self.confirm(second)
        self.assertEqual(ctx.exception.code, "VERSION_CONFLICT")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.extra["current_version"], 2)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 2)
        self.assertEqual(self.count("goal_change_receipts"), 0)
        self.assertEqual(len(self.goals.versions(self.goal_id)), 2)

        # 旧版本上无法再生成预览；按新版本生成后 expectedVersion 过期仍拒绝。
        with self.assertRaises(ChatError) as ctx:
            self.preview(version=1)
        self.assertEqual(ctx.exception.code, "VERSION_CONFLICT")
        third = self.preview(version=2)
        with self.assertRaises(ChatError) as ctx:
            self.chat.confirm(
                self.goal_id,
                preview_id=third["previewId"],
                request_id="r-stale",
                expected_version=1,
                patch=third["patch"],
            )
        self.assertEqual(ctx.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.count("goal_change_receipts"), 0)

    def test_session_binding_and_patch_digest_are_enforced(self):
        preview = self.preview(session="session-a")
        with self.assertRaises(ChatError) as ctx:
            self.confirm(preview, session="session-b")
        self.assertEqual(ctx.exception.code, "PREVIEW_SESSION_MISMATCH")
        with self.assertRaises(ChatError) as ctx:
            self.chat.confirm(
                self.goal_id,
                preview_id=preview["previewId"],
                request_id="r1",
                expected_version=1,
                patch={"hard_conditions": {"city": "宁波"}},
                session="session-a",
            )
        self.assertEqual(ctx.exception.code, "PREVIEW_PATCH_MISMATCH")
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        self.assertEqual(self.count("goal_change_receipts"), 0)

    def test_no_change_and_non_versioned_patch_do_not_write(self):
        self.provider.output = {"patch": {"hard_conditions": {"city": "上海"}}}
        preview = self.preview()
        self.assertFalse(preview["changed"])
        with self.assertRaises(ChatError) as ctx:
            self.confirm(preview)
        self.assertEqual(ctx.exception.code, "NO_CHANGE")

        self.provider.output = {"patch": {"title": "新标题"}}
        preview = self.preview()
        self.assertFalse(preview["hardChange"])
        with self.assertRaises(ChatError) as ctx:
            self.confirm(preview)
        self.assertEqual(ctx.exception.code, "NO_VERSION_BUMP")
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        self.assertEqual(self.count("goal_change_receipts"), 0)
        self.assertEqual(self.count("audit_events"), 0)

    def test_manual_edit_and_receipt_survive_when_chat_closed(self):
        preview = self.preview()
        self.confirm(preview, request_id="r-keep")
        # 关闭/停用对话入口后：不再能生成新预览，但手动编辑与历史照常可用。
        self.provider.error = RuntimeError("chat closed")
        with self.assertRaises(ChatError):
            self.preview()
        updated = self.goals.patch(
            self.goal_id,
            {
                "hard_conditions": {"city": "苏州"},
                "confirm": True,
                "expected_version": 2,
            },
        )
        self.assertEqual(updated["version"], 3)
        versions = self.goals.versions(self.goal_id)
        self.assertEqual([item["version"] for item in versions], [3, 2, 1])
        self.assertEqual(versions[1]["hard_conditions"], {"city": "杭州"})
        with closing(self.connect()) as connection:
            receipt = connection.execute(
                "SELECT saved_version FROM goal_change_receipts "
                "WHERE request_id = 'r-keep'"
            ).fetchone()
            self.assertEqual(int(receipt["saved_version"]), 2)
            audit_count = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'goal.confirm'"
            ).fetchone()[0]
            self.assertEqual(int(audit_count), 1)

    def test_confirm_without_patch_uses_preview_patch_and_supports_title(self):
        self.provider.output = {
            "patch": {
                "title": "后端工程师（杭州）",
                "city": "杭州",
                "hard_conditions": {"city": "杭州"},
            }
        }
        preview = self.preview()
        self.assertEqual(preview["before"]["title"], "后端工程师")
        saved = self.chat.confirm(
            self.goal_id,
            preview_id=preview["previewId"],
            request_id="r-nopatch",
            expected_version=1,
        )
        self.assertEqual(saved["savedVersion"], 2)
        goal = self.goals.get(self.goal_id)
        self.assertEqual(goal["title"], "后端工程师（杭州）")
        self.assertEqual(goal["city"], "杭州")
        self.assertEqual(goal["hard_conditions"], {"city": "杭州"})


class ChatApiTest(ChatTestBase):
    def setUp(self):
        super().setUp()
        original = routes_chat._service
        routes_chat.set_chat_service(self.chat)
        self.addCleanup(setattr, routes_chat, "_service", original)
        self.client = TestClient(server_app.app)

    def test_preview_edit_confirm_http_contract_and_replay(self):
        preview = self.client.post(
            "/api/chat/preview",
            json={
                "goalId": self.goal_id,
                "version": 1,
                "jobId": "job-a",
                "message": "只看杭州",
            },
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        first = preview.json()
        self.assertTrue(first["ok"])
        self.assertEqual(first["patch"], {"hard_conditions": {"city": "杭州"}})
        self.assertEqual(self.provider.calls[0]["job"]["job_id"], "job-a")

        edit = self.client.post(
            "/api/chat/preview",
            json={
                "goalId": self.goal_id,
                "version": 1,
                "previewId": first["previewId"],
                "patch": {"hard_conditions": {"city": "杭州", "degree": "本科"}},
            },
        )
        self.assertEqual(edit.status_code, 200, edit.text)
        second = edit.json()
        self.assertTrue(second["ok"])
        self.assertNotEqual(first["previewId"], second["previewId"])

        stale = self.client.post(
            f"/api/goals/{self.goal_id}/confirm",
            json={
                "previewId": first["previewId"],
                "requestId": "r-http-old",
                "goalId": self.goal_id,
                "expectedVersion": 1,
                "patch": first["patch"],
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "PREVIEW_STALE")

        body = {
            "previewId": second["previewId"],
            "requestId": "r-http",
            "goalId": self.goal_id,
            "expectedVersion": 1,
            "patch": second["patch"],
        }
        first_confirm = self.client.post(
            f"/api/goals/{self.goal_id}/confirm", json=body
        )
        self.assertEqual(first_confirm.status_code, 200, first_confirm.text)
        self.assertEqual(
            first_confirm.json(),
            {"ok": True, "goalId": self.goal_id, "savedVersion": 2},
        )
        replay = self.client.post(f"/api/goals/{self.goal_id}/confirm", json=body)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["savedVersion"], 2)
        # 同 requestId 不同内容必须拒绝，不能返回原结果。
        conflict = self.client.post(
            f"/api/goals/{self.goal_id}/confirm",
            json={
                **body,
                "patch": {"hard_conditions": {"city": "宁波"}},
            },
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.goals.get(self.goal_id)["version"], 2)

        listed = self.client.get("/api/goals")
        self.assertEqual(listed.status_code, 200, listed.text)
        goal = next(
            item for item in listed.json()["goals"] if item["id"] == self.goal_id
        )
        self.assertEqual(goal["version"], 2)
        self.assertEqual(goal["hard_conditions"], {"city": "杭州", "degree": "本科"})

    def test_http_preview_and_cancel_leave_zero_business_writes(self):
        before = self.business_counts()
        response = self.client.post(
            "/api/chat/preview",
            json={
                "goalId": self.goal_id,
                "version": 1,
                "jobId": "job-a",
                "message": "只看杭州",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        preview_id = response.json()["previewId"]
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)

        cancelled = self.chat.cancel(self.goal_id, preview_id)
        self.assertEqual(cancelled, {"cancelled": True})
        self.assertEqual(self.business_counts(), before)
        self.assertEqual(self.goals.get(self.goal_id)["version"], 1)
        with self.assertRaises(ChatError) as ctx:
            self.confirm(response.json())
        self.assertEqual(ctx.exception.code, "PREVIEW_INVALID")
        self.assertEqual(self.business_counts(), before)

    def test_http_error_shape_and_goal_mismatch(self):
        response = self.client.post(
            "/api/chat/preview",
            json={"goalId": "goal-missing", "version": 1, "message": "看看"},
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["ok"], False)
        self.assertEqual(response.json()["code"], "GOAL_NOT_FOUND")

        mismatch = self.client.post(
            f"/api/goals/{self.goal_id}/confirm",
            json={
                "goalId": "goal-other",
                "previewId": "p-x",
                "requestId": "r-x",
                "expectedVersion": 1,
                "patch": {"hard_conditions": {"city": "杭州"}},
            },
        )
        self.assertEqual(mismatch.status_code, 400, mismatch.text)
        self.assertEqual(mismatch.json()["code"], "GOAL_MISMATCH")


if __name__ == "__main__":
    unittest.main()
