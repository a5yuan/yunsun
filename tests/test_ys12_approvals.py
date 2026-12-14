"""YS-12 A 切片：审批底座、摘要失效、一次性消费、全局暂停与审计。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实脚本，不联网、不真实发送任何外部动作。时间用假时钟，收件人
与正文全部是 ``example.com`` 假数据。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from src.approval_service import (
    ApprovalError,
    ApprovalService,
    approval_digest,
    canonical_json,
)
from src.occupancy import Occupancy
from src.storage.workspace_store import WorkspaceStore, load_migrations
from src.task_service import TaskService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())

APPROVAL_SEQ = 2


class FakeClock:
    """每次读都前进一步；与 YS-11 测试同口径。"""

    def __init__(self, now: int = 1_800_000_000):
        self.now = now

    def __call__(self) -> int:
        self.now += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


def mail_op(**overrides: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "kind": "send_mail",
        "to": ["hr@example.com"],
        "cc": [],
        "bcc": [],
        "subject": "应聘后端工程师",
        "body": "您好，附件是我的简历。",
        "attachments": [
            {"name": "张三-简历.pdf", "sha256": "a" * 64, "size": 1024}
        ],
    }
    op.update(overrides)
    return op


class ApprovalFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r5-approvals-"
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

        self.clock = FakeClock()
        self.tasks = TaskService(Occupancy(), clock=self.clock)
        self.service = ApprovalService(clock=self.clock)
        self.tasks.start(
            {
                "id": "t1",
                "platform": "p1",
                "owner": "manual",
                "steps": [{"action": "prepare_mail"}, {"action": "send_mail"}],
            }
        )

    def rows(self, sql: str, params: tuple = ()):
        with closing(sqlite3.connect(str(self.data / "workspace.sqlite3"))) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()

    def request(self, op: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "task_id": "t1",
            "seq": APPROVAL_SEQ,
            "draft_rev": 1,
            "op": op if op is not None else mail_op(),
        }
        body.update(overrides)
        return self.service.request(body)

    def approve(self, approval_id: str, draft_rev: int = 1) -> dict[str, Any]:
        return self.service.decide(
            approval_id, {"decision": "approve", "draft_rev": draft_rev}
        )

    def consume(self, approval: dict[str, Any], executor: list[str] | None = None):
        result = self.service.consume(
            approval["id"],
            {"digest": approval["digest"], "draft_rev": approval["draft_rev"]},
        )
        if executor is not None:
            executor.append(approval["id"])
        return result


class DigestTest(unittest.TestCase):
    def test_canonical_json_ignores_key_order(self):
        first = {"b": 2, "a": 1, "body": "您好"}
        second = {"body": "您好", "a": 1, "b": 2}
        self.assertEqual(canonical_json(first), canonical_json(second))
        self.assertEqual(approval_digest(first), approval_digest(second))

    def test_recipient_attachment_bytes_and_body_each_change_digest(self):
        base = approval_digest(mail_op())
        self.assertNotEqual(base, approval_digest(mail_op(to=["other@example.com"])))
        self.assertNotEqual(
            base,
            approval_digest(
                mail_op(
                    attachments=[
                        {"name": "张三-简历.pdf", "sha256": "b" * 64, "size": 1024}
                    ]
                )
            ),
        )
        self.assertNotEqual(base, approval_digest(mail_op(body="改过的正文")))

    def test_invalid_op_is_rejected(self):
        with self.assertRaises(ApprovalError) as caught:
            approval_digest({"when": object()})
        self.assertEqual(caught.exception.code, "INVALID_FIELD")


class ApprovalLifecycleTest(ApprovalFixture):
    def test_request_returns_digest_and_default_expiry(self):
        approval = self.request()
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(len(approval["digest"]), 64)
        self.assertEqual(approval["task_id"], "t1")
        self.assertEqual(approval["seq"], APPROVAL_SEQ)
        self.assertGreater(approval["expires_at"], approval["created_at"])
        self.assertEqual(
            approval["expires_at"] - approval["created_at"], 15 * 60
        )

    def test_request_requires_existing_task_step(self):
        with self.assertRaises(ApprovalError) as caught:
            self.request(seq=99)
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertEqual(caught.exception.status_code, 404)

    def test_approve_then_consume_once(self):
        approval = self.request()
        approved = self.approve(approval["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["decided_by"], "manual")

        executor: list[str] = []
        consumed = self.consume(approval, executor)
        self.assertEqual(consumed["status"], "consumed")
        self.assertIsNotNone(consumed["consumed_at"])
        self.assertEqual(executor, [approval["id"]])

        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval, executor)
        self.assertEqual(caught.exception.code, "ALREADY_CONSUMED")
        self.assertEqual(len(executor), 1)

    def test_reject_never_executes(self):
        approval = self.request()
        rejected = self.service.decide(
            approval["id"], {"decision": "reject", "draft_rev": 1}
        )
        self.assertEqual(rejected["status"], "rejected")

        executor: list[str] = []
        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval, executor)
        self.assertEqual(caught.exception.code, "NOT_APPROVED")
        self.assertEqual(executor, [])

    def test_assistant_cannot_self_approve(self):
        approval = self.service.request(
            {"task_id": "t1", "seq": APPROVAL_SEQ, "draft_rev": 1, "op": mail_op()},
            actor="assistant",
        )
        with self.assertRaises(ApprovalError) as caught:
            self.service.decide(
                approval["id"],
                {"decision": "approve", "draft_rev": 1},
                actor="assistant",
            )
        self.assertEqual(caught.exception.code, "FORBIDDEN")
        self.assertEqual(caught.exception.status_code, 403)

        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval)
        self.assertEqual(caught.exception.code, "NOT_APPROVED")
        status = self.rows(
            "SELECT status FROM approvals WHERE id = ?", (approval["id"],)
        )[0]["status"]
        self.assertEqual(status, "pending")

    def test_expired_approval_cannot_be_decided_or_consumed(self):
        approval = self.request()
        self.clock.advance(15 * 60 + 1)
        with self.assertRaises(ApprovalError) as caught:
            self.approve(approval["id"])
        self.assertEqual(caught.exception.code, "EXPIRED")
        self.assertEqual(caught.exception.status_code, 410)

        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval)
        self.assertEqual(caught.exception.code, "EXPIRED")
        self.assertEqual(
            self.rows(
                "SELECT status FROM approvals WHERE id = ?", (approval["id"],)
            )[0]["status"],
            "expired",
        )
        # 已标记过期的记录再尝试决定，仍然按过期处理。
        with self.assertRaises(ApprovalError) as caught:
            self.approve(approval["id"])
        self.assertEqual(caught.exception.code, "EXPIRED")

    def test_approved_approval_expires_before_consume(self):
        approval = self.request()
        self.approve(approval["id"])
        self.clock.advance(15 * 60 + 1)
        executor: list[str] = []
        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval, executor)
        self.assertEqual(caught.exception.code, "EXPIRED")
        self.assertEqual(caught.exception.status_code, 410)
        self.assertEqual(executor, [])
        self.assertEqual(
            self.rows(
                "SELECT status FROM approvals WHERE id = ?", (approval["id"],)
            )[0]["status"],
            "expired",
        )

    def test_stale_draft_rev_is_rejected(self):
        approval = self.request()
        with self.assertRaises(ApprovalError) as caught:
            self.service.decide(
                approval["id"], {"decision": "approve", "draft_rev": 0}
            )
        self.assertEqual(caught.exception.code, "DRAFT_CHANGED")
        self.assertEqual(caught.exception.status_code, 409)

    def test_tampered_digest_is_rejected(self):
        approval = self.request()
        self.approve(approval["id"])
        with self.assertRaises(ApprovalError) as caught:
            self.service.consume(
                approval["id"],
                {"digest": "f" * 64, "draft_rev": approval["draft_rev"]},
            )
        self.assertEqual(caught.exception.code, "DIGEST_CHANGED")
        self.assertEqual(
            self.rows(
                "SELECT status FROM approvals WHERE id = ?", (approval["id"],)
            )[0]["status"],
            "approved",
        )

    def test_double_decide_returns_already_decided(self):
        approval = self.request()
        self.approve(approval["id"])
        with self.assertRaises(ApprovalError) as caught:
            self.service.decide(
                approval["id"], {"decision": "reject", "draft_rev": 1}
            )
        self.assertEqual(caught.exception.code, "ALREADY_DECIDED")
        self.assertEqual(caught.exception.status_code, 409)


class ContentChangeTest(ApprovalFixture):
    def test_new_content_invalidates_old_approval_and_old_digest(self):
        old = self.request(draft_rev=1)
        self.approve(old["id"], draft_rev=1)

        changed = self.request(op=mail_op(body="改过的正文"), draft_rev=2)
        self.assertNotEqual(changed["digest"], old["digest"])
        statuses = {
            row["id"]: row["status"]
            for row in self.rows("SELECT id, status FROM approvals")
        }
        self.assertEqual(statuses[old["id"]], "invalid")
        self.assertEqual(statuses[changed["id"]], "pending")

        executor: list[str] = []
        with self.assertRaises(ApprovalError) as caught:
            self.consume(old, executor)
        self.assertIn(caught.exception.code, ("NOT_APPROVED", "ALREADY_DECIDED"))
        self.assertEqual(executor, [])

        self.approve(changed["id"], draft_rev=2)
        with self.assertRaises(ApprovalError) as caught:
            self.service.consume(
                changed["id"], {"digest": old["digest"], "draft_rev": 2}
            )
        self.assertEqual(caught.exception.code, "DIGEST_CHANGED")

        executor = []
        consumed = self.consume(changed, executor)
        self.assertEqual(consumed["status"], "consumed")
        self.assertEqual(executor, [changed["id"]])
        self.assertEqual(
            [row["decision"] for row in self.rows(
                "SELECT decision FROM audit_events "
                "WHERE action = 'approval.invalidated'"
            )],
            ["invalid"],
        )

    def test_same_content_same_rev_is_idempotent(self):
        first = self.request()
        second = self.request()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(len(self.rows("SELECT id FROM approvals")), 1)


class GlobalPauseTest(ApprovalFixture):
    def test_pause_blocks_consume_and_survives_restart(self):
        approval = self.request()
        self.approve(approval["id"])

        self.service.pause_all()
        restarted = ApprovalService(clock=self.clock)
        self.assertTrue(restarted.paused())

        with self.assertRaises(ApprovalError) as caught:
            restarted.consume(
                approval["id"],
                {"digest": approval["digest"], "draft_rev": 1},
            )
        self.assertEqual(caught.exception.code, "PAUSED")
        self.assertEqual(
            self.rows(
                "SELECT status FROM approvals WHERE id = ?", (approval["id"],)
            )[0]["status"],
            "approved",
        )

        restarted.resume_all()
        consumed = restarted.consume(
            approval["id"], {"digest": approval["digest"], "draft_rev": 1}
        )
        self.assertEqual(consumed["status"], "consumed")

    def test_assistant_cannot_resume(self):
        self.service.pause_all()
        with self.assertRaises(ApprovalError) as caught:
            self.service.resume_all(actor="assistant")
        self.assertEqual(caught.exception.code, "FORBIDDEN")
        self.assertTrue(self.service.paused())

    def test_missing_control_row_fails_closed(self):
        approval = self.request()
        self.approve(approval["id"])
        with closing(sqlite3.connect(str(self.data / "workspace.sqlite3"))) as connection:
            connection.execute("DELETE FROM dispatch_control")
            connection.commit()
        self.assertTrue(self.service.paused())
        with self.assertRaises(ApprovalError) as caught:
            self.consume(approval)
        self.assertEqual(caught.exception.code, "PAUSED")
        with self.assertRaises(ApprovalError) as caught:
            self.service.resume_all()
        self.assertEqual(caught.exception.code, "CONTROL_MISSING")


class ConcurrencyTest(ApprovalFixture):
    def test_concurrent_consume_succeeds_exactly_once(self):
        approval = self.request()
        self.approve(approval["id"])

        # 真实时钟；两个独立实例模拟两个执行器同时消费同一条审批。
        services = [ApprovalService(), ApprovalService()]
        barrier = threading.Barrier(2)
        results: list[str] = []
        lock = threading.Lock()

        def worker(service: ApprovalService) -> None:
            barrier.wait()
            try:
                service.consume(
                    approval["id"],
                    {"digest": approval["digest"], "draft_rev": 1},
                )
            except ApprovalError as exc:
                with lock:
                    results.append(f"error:{exc.code}")
            else:
                with lock:
                    results.append("ok")

        threads = [
            threading.Thread(target=worker, args=(service,))
            for service in services
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sorted(results), ["error:ALREADY_CONSUMED", "ok"])
        consumed = self.rows(
            "SELECT status, consumed_at FROM approvals WHERE id = ?",
            (approval["id"],),
        )[0]
        self.assertEqual(consumed["status"], "consumed")


class AuditTest(ApprovalFixture):
    def test_audit_restores_order_and_contains_no_plaintext(self):
        approval = self.request()
        self.approve(approval["id"])
        self.consume(approval)

        rows = self.rows(
            "SELECT at, actor, action, subject, decision, detail_json "
            "FROM audit_events ORDER BY at, id"
        )
        self.assertEqual(
            [row["action"] for row in rows],
            ["approval.requested", "approval.approved", "approval.consumed"],
        )
        self.assertEqual(rows[0]["subject"], approval["id"])
        self.assertEqual(rows[1]["decision"], "approved")
        payload = "\n".join(row["detail_json"] for row in rows)
        self.assertIn(approval["digest"], payload)
        for secret in ("hr@example.com", "您好，附件是我的简历。", "张三-简历.pdf"):
            self.assertNotIn(secret, payload)
        self.assertEqual(
            [row["at"] for row in rows],
            sorted(row["at"] for row in rows),
        )


class ApprovalsApiTest(ApprovalFixture):
    def setUp(self):
        super().setUp()
        original_tasks = server_app._task_service
        original_approvals = server_app._approval_service
        server_app._task_service = TaskService(Occupancy(), clock=FakeClock())
        server_app._approval_service = ApprovalService(clock=FakeClock())
        self.addCleanup(setattr, server_app, "_task_service", original_tasks)
        self.addCleanup(setattr, server_app, "_approval_service", original_approvals)
        self.client = TestClient(server_app.app)
        created = self.client.post(
            "/api/tasks",
            json={
                "id": "t1",
                "platform": "p1",
                "owner": "manual",
                "steps": [{"action": "prepare_mail"}, {"action": "send_mail"}],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)

    def test_full_approval_api_flow(self):
        requested = self.client.post(
            "/api/approvals",
            json={"task_id": "t1", "seq": APPROVAL_SEQ, "draft_rev": 1,
                  "op": mail_op()},
        )
        self.assertEqual(requested.status_code, 200, requested.text)
        approval = requested.json()["approval"]
        self.assertEqual(approval["status"], "pending")

        listed = self.client.get("/api/approvals", params={"task_id": "t1"})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([item["id"] for item in listed.json()["approvals"]],
                         [approval["id"]])

        self_approve = self.client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={"decision": "approve", "draft_rev": 1, "actor": "assistant"},
        )
        self.assertEqual(self_approve.status_code, 403, self_approve.text)
        self.assertEqual(self_approve.json()["code"], "FORBIDDEN")

        approved = self.client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={"decision": "approve", "draft_rev": 1},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["approval"]["status"], "approved")

        control = self.client.get("/api/control")
        self.assertFalse(control.json()["paused"])

        paused = self.client.post("/api/control/pause_all", json={})
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertTrue(paused.json()["paused"])
        self.assertTrue(self.client.get("/api/control").json()["paused"])

        denied = self.client.post(
            "/api/control/resume_all", json={"actor": "assistant"}
        )
        self.assertEqual(denied.status_code, 403, denied.text)

        resumed = self.client.post("/api/control/resume_all", json={})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertFalse(resumed.json()["paused"])

    def test_api_unknown_approval_is_404(self):
        response = self.client.post(
            "/api/approvals/nope/decide",
            json={"decision": "approve", "draft_rev": 1},
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "NOT_FOUND")


class MigrationTest(unittest.TestCase):
    def test_fresh_database_includes_0005_and_control_row(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r5-migration-"
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {
            "BOSS_DATA_DIR": str(root / "data"),
            "BOSS_APPDATA_DIR": str(root / "appdata"),
        }
        with mock.patch.dict(os.environ, env):
            result = WorkspaceStore().prepare()
            self.assertEqual(result["state"], "ready", result)

        versions = [
            migration.version for migration in load_migrations()
        ]
        self.assertIn(5, versions)
        self.assertEqual(versions, sorted(versions))

        with closing(
            sqlite3.connect(str(root / "data" / "workspace.sqlite3"))
        ) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            applied = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            control = connection.execute(
                "SELECT scope, paused FROM dispatch_control"
            ).fetchall()
        self.assertTrue(
            {"approvals", "dispatch_control", "audit_events"}.issubset(tables)
        )
        self.assertEqual(applied, versions)
        self.assertEqual(control, [("global", 0)])

    def test_old_database_upgrades_to_0005(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r5-upgrade-"
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data = root / "data"
        (data / "migrations").mkdir(parents=True)
        source = Path(__file__).resolve().parents[1] / "src" / "storage" / "migrations"
        for name in (
            "0001_workspace_baseline.sql",
            "0002_goals.sql",
            "0003_history.sql",
            "0004_tasks.sql",
        ):
            (data / "migrations" / name).write_bytes((source / name).read_bytes())
        env = {
            "BOSS_DATA_DIR": str(data),
            "BOSS_APPDATA_DIR": str(root / "appdata"),
        }
        with mock.patch.dict(os.environ, env):
            with mock.patch(
                "src.storage.workspace_store.MIGRATIONS_DIR",
                data / "migrations",
            ):
                first = WorkspaceStore().prepare()
                self.assertEqual(first["state"], "ready", first)

            second = WorkspaceStore().prepare()
            self.assertEqual(second["state"], "ready", second)
            self.assertIn(5, second["applied"], second)

            with closing(
                sqlite3.connect(str(data / "workspace.sqlite3"))
            ) as connection:
                control = connection.execute(
                    "SELECT scope, paused FROM dispatch_control"
                ).fetchall()
                versions = [
                    row[0]
                    for row in connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ]
        self.assertEqual(control, [("global", 0)])
        self.assertEqual(
            versions, [migration.version for migration in load_migrations()]
        )


if __name__ == "__main__":
    unittest.main()
