"""YS-27-A 独立验收：批量工作台的黑盒 HTTP 契约。

只经 HTTP 与服务公开行为断言，不直接调用 ``WorkbenchService``。所有数据
写在 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向的临时目录里，使用真实
迁移脚本与假岗位 / 假复核 / 假占用，不连浏览器、不读真实用户库、不发邮件。

验收口径见 ``work/legion/charlie-ys27a.md``：100 项里 10 个已投、5 个待核实
只允许 85 个 done；同号重放不新增行，同号异内容 409；未知岗位与占用中的
岗位逐项给出稳定原因；``prepare`` 只写草稿，``enqueue`` 不制造提交事实，
整条链路对外部发送零调用。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_workbench
from src.evaluation_service import EvaluationService
from src.storage.workspace_store import WorkspaceStore
from src.workbench_service import WorkbenchService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class WorkbenchAcceptanceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-ys27-accept-"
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
        self.assertIn(13, prepared["applied"])
        self.db = self.data / "workspace.sqlite3"

        # 路由模块缓存服务实例；换新实例避免跨临时目录复用 ready 标记。
        original = routes_workbench._workbench_service
        routes_workbench._workbench_service = WorkbenchService()
        self.addCleanup(
            setattr, routes_workbench, "_workbench_service", original
        )
        self.client = TestClient(server_app.app)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def scalar(self, sql: str, params: tuple = ()):
        with closing(self.connect()) as connection:
            return connection.execute(sql, params).fetchone()[0]

    def add_goal(self) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES('goal-accept', '后端工程师', 'boss', '{}', "
                "'active', 1, 1, 1)"
            )
            connection.commit()

    def add_job(
        self,
        job_id: str,
        *,
        submitted: int = 0,
        drafted: int = 0,
        updated_at: int = 1_800_000_000,
        platform: str = "boss",
    ) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (job_id, platform, job_id, f"岗位 {job_id}", updated_at),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, ?, ?, '{}', ?)",
                (job_id, drafted, submitted, updated_at),
            )
            connection.commit()

    def add_claim(self, job_id: str, state: str, claim_id: str) -> None:
        self.add_goal()
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO application_claims("
                "id, job_id, goal_id, goal_version, state, channel, "
                "created_at, updated_at"
                ") VALUES(?, ?, 'goal-accept', 1, ?, 'mock', 1, 1)",
                (claim_id, job_id, state),
            )
            connection.commit()

    def seed_100(self) -> list[str]:
        ids = [f"job-{index:03d}" for index in range(100)]
        for index, job_id in enumerate(ids):
            if index < 10:
                self.add_job(job_id, submitted=1, updated_at=2_000 + index)
            elif index < 15:
                self.add_job(job_id, updated_at=2_000 + index)
                self.add_claim(job_id, "unknown", f"claim-unknown-{index}")
            else:
                self.add_job(job_id, updated_at=2_000 + index)
        return ids

    def post_batch(self, request_id: str, action: str, job_ids: list[str]):
        return self.client.post(
            "/api/workbench/batches",
            json={
                "request_id": request_id,
                "action": action,
                "job_ids": job_ids,
            },
        )

    @staticmethod
    def batch_of(response) -> dict:
        body = response.json()
        assert body.get("ok") is True, body
        assert "batch" in body, body
        return body["batch"]

    def test_100_items_yield_85_done_15_skipped_and_replay_adds_nothing(self):
        ids = self.seed_100()

        response = self.post_batch("b100", "enqueue", ids)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["replayed"])
        batch = body["batch"]
        self.assertEqual(batch["request_id"], "b100")
        self.assertEqual(batch["action"], "enqueue")
        self.assertEqual(batch["counts"]["done"], 85)
        self.assertEqual(batch["counts"]["skipped"], 15)
        self.assertEqual(batch["counts"].get("failed", 0), 0)
        self.assertEqual(len(batch["items"]), 100)

        items = {
            item["job_id"]: (item["result"], item["reason"])
            for item in batch["items"]
        }
        self.assertEqual(len(items), 100)
        for job_id in ids[:10]:
            self.assertEqual(items[job_id], ("skipped", "ALREADY_SUBMITTED"))
        for job_id in ids[10:15]:
            self.assertEqual(items[job_id], ("skipped", "NEEDS_VERIFICATION"))
        for job_id in ids[15:]:
            result, reason = items[job_id]
            self.assertEqual(result, "done")
            self.assertTrue(reason, "done 明细也要有可解释的原因")
        self.assertTrue(all(reason for _result, reason in items.values()))

        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b100'"
            ),
            100,
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_batches WHERE request_id = 'b100'"
            ),
            1,
        )

        replay = self.post_batch("b100", "enqueue", ids)
        self.assertEqual(replay.status_code, 200, replay.text)
        replay_body = replay.json()
        self.assertTrue(replay_body["replayed"])
        self.assertEqual(replay_body["batch"]["counts"], batch["counts"])
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b100'"
            ),
            100,
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_batches WHERE request_id = 'b100'"
            ),
            1,
        )

    def test_same_request_id_with_different_ids_is_409_and_keeps_original(self):
        ids = self.seed_100()
        self.assertEqual(
            self.post_batch("b-conflict", "enqueue", ids).status_code, 200
        )
        self.add_job("job-extra")

        conflict = self.post_batch(
            "b-conflict", "enqueue", ids[:-1] + ["job-extra"]
        )

        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "REQUEST_CONFLICT")
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b-conflict'"
            ),
            100,
        )

    def test_same_request_set_in_different_order_replays(self):
        for job_id in ("job-order-a", "job-order-b", "job-order-c"):
            self.add_job(job_id)

        first = self.post_batch(
            "b-order", "favorite", ["job-order-c", "job-order-a", "job-order-b"]
        )
        reordered = self.post_batch(
            "b-order", "favorite", ["job-order-a", "job-order-b", "job-order-c"]
        )

        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["replayed"])
        self.assertEqual(reordered.status_code, 200, reordered.text)
        self.assertTrue(reordered.json()["replayed"])
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b-order'"
            ),
            3,
        )

    def test_unknown_job_and_pending_claim_have_per_item_reasons(self):
        self.add_job("job-known")
        unknown = self.post_batch(
            "b-unknown", "favorite", ["job-known", "job-ghost"]
        )
        self.assertEqual(unknown.status_code, 200, unknown.text)
        items = {
            item["job_id"]: (item["result"], item["reason"])
            for item in self.batch_of(unknown)["items"]
        }
        self.assertEqual(items["job-known"], ("done", "FAVORITED"))
        self.assertEqual(items["job-ghost"], ("failed", "NOT_FOUND"))
        self.assertEqual(
            self.scalar(
                "SELECT result FROM workbench_items "
                "WHERE request_id = 'b-unknown' AND job_id = 'job-ghost'"
            ),
            "failed",
        )

        self.add_job("job-pending", drafted=1)
        self.add_claim("job-pending", "pending", "claim-pending")
        pending = self.post_batch("b-pending", "enqueue", ["job-pending"])
        self.assertEqual(pending.status_code, 200, pending.text)
        item = self.batch_of(pending)["items"][0]
        self.assertEqual((item["result"], item["reason"]), ("skipped", "CLAIM_PENDING"))

    def test_invalid_batches_do_not_create_rows(self):
        self.add_job("job-valid")

        duplicate = self.post_batch("b-dup", "favorite", ["job-valid", "job-valid"])
        self.assertEqual(duplicate.status_code, 400, duplicate.text)
        self.assertEqual(duplicate.json()["code"], "DUPLICATE_JOB_ID")

        empty_ids = self.post_batch("b-empty", "favorite", [])
        self.assertEqual(empty_ids.status_code, 400, empty_ids.text)
        self.assertEqual(empty_ids.json()["code"], "BAD_REQUEST")

        bad_action = self.post_batch("b-action", "send", ["job-valid"])
        self.assertEqual(bad_action.status_code, 400, bad_action.text)
        self.assertEqual(bad_action.json()["code"], "BAD_ACTION")

        empty_id = self.post_batch("   ", "favorite", ["job-valid"])
        self.assertEqual(empty_id.status_code, 400, empty_id.text)
        self.assertEqual(empty_id.json()["code"], "BAD_REQUEST")

        long_id = self.post_batch("x" * 129, "favorite", ["job-valid"])
        self.assertEqual(long_id.status_code, 400, long_id.text)
        self.assertEqual(long_id.json()["code"], "BAD_REQUEST")

        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM workbench_batches"), 0
        )
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM workbench_items"), 0)

    def test_prepare_only_drafts_and_enqueue_does_not_treat_draft_as_submitted(self):
        self.add_job("job-prepare")
        self.add_job("job-submitted", submitted=1)

        prepared = self.post_batch(
            "b-prepare", "prepare", ["job-prepare", "job-submitted"]
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        items = {
            item["job_id"]: (item["result"], item["reason"])
            for item in self.batch_of(prepared)["items"]
        }
        self.assertEqual(items["job-prepare"], ("done", "DRAFTED"))
        self.assertEqual(items["job-submitted"], ("skipped", "ALREADY_SUBMITTED"))
        with closing(self.connect()) as connection:
            drafted = connection.execute(
                "SELECT drafted, submitted FROM job_reviews "
                "WHERE job_id = 'job-prepare'"
            ).fetchone()
            submitted = connection.execute(
                "SELECT drafted, submitted FROM job_reviews "
                "WHERE job_id = 'job-submitted'"
            ).fetchone()
        self.assertEqual((drafted["drafted"], drafted["submitted"]), (1, 0))
        self.assertEqual((submitted["drafted"], submitted["submitted"]), (0, 1))

        enqueued = self.post_batch("b-enqueue-draft", "enqueue", ["job-prepare"])
        self.assertEqual(enqueued.status_code, 200, enqueued.text)
        self.assertEqual(self.batch_of(enqueued)["counts"]["done"], 1)
        self.assertEqual(
            self.scalar(
                "SELECT submitted FROM job_reviews WHERE job_id = 'job-prepare'"
            ),
            0,
        )

    def test_whole_flow_calls_no_smtp_or_claim_channel(self):
        ids = self.seed_100()
        before_submitted = self.scalar(
            "SELECT COUNT(*) FROM job_reviews WHERE submitted = 1"
        )
        before_claims = self.scalar("SELECT COUNT(*) FROM application_claims")

        def forbidden(*_args, **_kwargs):
            raise AssertionError("工作台不得触发外部发送或申请占用")

        claim = mock.Mock(side_effect=forbidden)
        with mock.patch("smtplib.SMTP", forbidden), \
                mock.patch("smtplib.SMTP_SSL", forbidden), \
                mock.patch("src.email.sender.send_mail", forbidden), \
                mock.patch.object(server_app, "send_mail", forbidden), \
                mock.patch.object(EvaluationService, "claim", claim):
            enqueued = self.post_batch("b-no-send", "enqueue", ids)
            prepared = self.post_batch("b-no-send-prepare", "prepare", ids[15:18])

        self.assertEqual(enqueued.status_code, 200, enqueued.text)
        self.assertEqual(prepared.status_code, 200, prepared.text)
        self.assertEqual(claim.call_count, 0)
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM job_reviews WHERE submitted = 1"),
            before_submitted,
        )
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM application_claims"),
            before_claims,
        )


if __name__ == "__main__":
    unittest.main()
