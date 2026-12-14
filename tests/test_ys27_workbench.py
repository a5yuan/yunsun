"""YS-27-A：批量工作台服务与 HTTP 契约。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用真实
迁移脚本和假岗位 / 假占用。``smtplib.SMTP`` 与 ``server.app.send_mail`` 被
替换成「一调用即失败」，断言整条链路零外部发送。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_workbench
from src.storage.workspace_store import WorkspaceStore
from src.workbench_service import WorkbenchService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class WorkbenchTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="{{SECRET_ys27wb}}"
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

        # 路由模块缓存服务实例；每个用例换成新实例，避免 ready 标记跨目录复用。
        original = routes_workbench._workbench_service
        routes_workbench._workbench_service = WorkbenchService()
        self.addCleanup(
            setattr, routes_workbench, "_workbench_service", original
        )
        self.client = TestClient(server_app.app)

    def connect(self):
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def scalar(self, sql: str, params: tuple = ()):
        with closing(self.connect()) as connection:
            return connection.execute(sql, params).fetchone()[0]

    def add_goal(self, goal_id: str = "goal-test") -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES(?, '后端工程师', 'boss', '{}', 'active', 1, 1, 1)",
                (goal_id,),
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

    def add_claim(self, job_id: str, state: str, *, claim_id: str) -> None:
        self.add_goal()
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO application_claims("
                "id, job_id, goal_id, goal_version, state, channel, "
                "created_at, updated_at"
                ") VALUES(?, ?, 'goal-test', 1, ?, 'mock', 1, 1)",
                (claim_id, job_id, state),
            )
            connection.commit()

    def post_batch(self, request_id: str, action: str, job_ids: list[str]):
        return self.client.post(
            "/api/workbench/batches",
            json={
                "request_id": request_id,
                "action": action,
                "job_ids": job_ids,
            },
        )

    # -- 迁移 -------------------------------------------------------------

    def test_migration_0013_is_applied_once(self):
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 13"
            ),
            1,
        )
        again = WorkspaceStore().prepare()
        self.assertEqual(again["state"], "ready", again)
        self.assertEqual(again["applied"], [])

    # -- 100 项验收 -------------------------------------------------------

    def test_100_items_only_85_done_and_replay_adds_no_rows(self):
        ids = [f"job-{index:03d}" for index in range(100)]
        for index, job_id in enumerate(ids):
            if index < 10:
                self.add_job(job_id, submitted=1, updated_at=2_000 + index)
            elif index < 15:
                self.add_job(job_id, updated_at=2_000 + index)
                self.add_claim(
                    job_id, "unknown", claim_id=f"claim-unknown-{index}"
                )
            else:
                self.add_job(job_id, updated_at=2_000 + index)

        first = self.post_batch("b100", "enqueue", ids)
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["replayed"])
        batch = body["batch"]
        self.assertEqual(batch["request_id"], "b100")
        self.assertEqual(batch["action"], "enqueue")
        self.assertEqual(
            batch["counts"],
            {"total": 100, "done": 85, "skipped": 15, "failed": 0},
        )
        self.assertEqual(batch["state"], "partial")
        self.assertEqual(len(batch["items"]), 100)
        reasons = {item["job_id"]: (item["result"], item["reason"]) for item in batch["items"]}
        for job_id in ids[:10]:
            self.assertEqual(reasons[job_id], ("skipped", "ALREADY_SUBMITTED"))
        for job_id in ids[10:15]:
            self.assertEqual(reasons[job_id], ("skipped", "NEEDS_VERIFICATION"))
        for job_id in ids[15:]:
            self.assertEqual(reasons[job_id], ("done", "ENQUEUED"))
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b100'"
            ),
            100,
        )

        replay = self.post_batch("b100", "enqueue", ids)
        self.assertEqual(replay.status_code, 200, replay.text)
        replay_body = replay.json()
        self.assertTrue(replay_body["replayed"])
        self.assertEqual(replay_body["batch"]["counts"], batch["counts"])
        # 同一集合换顺序仍是同一请求，按排序后的冻结列表比较。
        reordered = self.post_batch("b100", "enqueue", list(reversed(ids)))
        self.assertEqual(reordered.status_code, 200, reordered.text)
        self.assertTrue(reordered.json()["replayed"])
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b100'"
            ),
            100,
        )
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM workbench_batches WHERE request_id = 'b100'"),
            1,
        )

        conflict = self.post_batch("b100", "enqueue", ids[:-1] + ["job-other"])
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "REQUEST_CONFLICT")
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items WHERE request_id = 'b100'"
            ),
            100,
        )

    # -- 输入校验与逐项失败 ------------------------------------------------

    def test_unknown_job_is_failed_not_found_and_row_is_kept(self):
        self.add_job("job-known")

        response = self.post_batch(
            "b-missing", "favorite", ["job-known", "job-not-exists"]
        )

        self.assertEqual(response.status_code, 200, response.text)
        items = {
            item["job_id"]: (item["result"], item["reason"])
            for item in response.json()["batch"]["items"]
        }
        self.assertEqual(items["job-known"], ("done", "FAVORITED"))
        self.assertEqual(items["job-not-exists"], ("failed", "NOT_FOUND"))
        self.assertEqual(
            self.scalar(
                "SELECT result FROM workbench_items "
                "WHERE request_id = 'b-missing' AND job_id = 'job-not-exists'"
            ),
            "failed",
        )
        replayed = self.post_batch(
            "b-missing", "favorite", ["job-known", "job-not-exists"]
        )
        self.assertTrue(replayed.json()["replayed"])
        self.assertEqual(len(replayed.json()["batch"]["items"]), 2)

    def test_invalid_batches_are_rejected_without_rows(self):
        self.add_job("job-1")

        duplicate = self.post_batch("b-dup", "favorite", ["job-1", "job-1"])
        self.assertEqual(duplicate.status_code, 400, duplicate.text)
        self.assertEqual(duplicate.json()["code"], "DUPLICATE_JOB_ID")

        empty = self.post_batch("b-empty", "favorite", [])
        self.assertEqual(empty.status_code, 400, empty.text)
        self.assertEqual(empty.json()["code"], "BAD_REQUEST")

        bad_action = self.post_batch("b-action", "send", ["job-1"])
        self.assertEqual(bad_action.status_code, 400, bad_action.text)
        self.assertEqual(bad_action.json()["code"], "BAD_ACTION")

        long_id = self.post_batch("x" * 129, "favorite", ["job-1"])
        self.assertEqual(long_id.status_code, 400, long_id.text)
        self.assertEqual(long_id.json()["code"], "BAD_REQUEST")

        too_many = self.post_batch(
            "b-many", "favorite", [f"job-{i}" for i in range(501)]
        )
        self.assertEqual(too_many.status_code, 400, too_many.text)
        self.assertEqual(too_many.json()["code"], "BAD_REQUEST")

        self.assertEqual(self.scalar("SELECT COUNT(*) FROM workbench_batches"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM workbench_items"), 0)

    def test_pending_claim_is_skipped(self):
        self.add_job("job-claim", drafted=1)
        self.add_claim("job-claim", "pending", claim_id="claim-pending")

        response = self.post_batch("b-claim", "enqueue", ["job-claim"])

        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["batch"]["items"][0]
        self.assertEqual((item["result"], item["reason"]), ("skipped", "CLAIM_PENDING"))
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM workbench_items WHERE job_id = 'job-claim'"),
            1,
        )

    # -- 动作边界 ----------------------------------------------------------

    def test_prepare_writes_draft_but_never_submitted(self):
        self.add_job("job-draft")
        self.add_job("job-already-submitted", submitted=1)

        response = self.post_batch(
            "b-prepare", "prepare", ["job-draft", "job-already-submitted"]
        )

        self.assertEqual(response.status_code, 200, response.text)
        items = {
            item["job_id"]: (item["result"], item["reason"])
            for item in response.json()["batch"]["items"]
        }
        self.assertEqual(items["job-draft"], ("done", "DRAFTED"))
        self.assertEqual(
            items["job-already-submitted"], ("skipped", "ALREADY_SUBMITTED")
        )
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT drafted, submitted FROM job_reviews WHERE job_id = 'job-draft'"
            ).fetchone()
            self.assertEqual((row["drafted"], row["submitted"]), (1, 0))
            submitted = connection.execute(
                "SELECT drafted, submitted FROM job_reviews "
                "WHERE job_id = 'job-already-submitted'"
            ).fetchone()
            self.assertEqual((submitted["drafted"], submitted["submitted"]), (0, 1))

        again = self.post_batch("b-prepare-2", "prepare", ["job-draft"])
        self.assertEqual(
            again.json()["batch"]["items"][0]["reason"], "ALREADY_DRAFTED"
        )

    def test_enqueue_and_prepare_do_not_send_or_create_claims(self):
        for index in range(3):
            self.add_job(f"job-clean-{index}")
        self.add_job("job-submitted", submitted=1)

        calls: list[str] = []

        def forbidden(*_args, **_kwargs):
            calls.append("called")
            raise AssertionError("工作台不得触发外部发送")

        patchers = [
            mock.patch("smtplib.SMTP", forbidden),
            mock.patch.object(server_app, "send_mail", forbidden),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        response = self.post_batch(
            "b-no-send",
            "enqueue",
            ["job-clean-0", "job-clean-1", "job-clean-2", "job-submitted"],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls, [])
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM application_claims"), 0
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM job_reviews "
                "WHERE job_id LIKE 'job-clean-%' AND submitted = 1"
            ),
            0,
        )

        prepared = self.post_batch("b-prepare-no-send", "prepare", ["job-clean-0"])
        self.assertEqual(prepared.status_code, 200, prepared.text)
        self.assertEqual(calls, [])
        self.assertEqual(
            self.scalar(
                "SELECT submitted FROM job_reviews WHERE job_id = 'job-clean-0'"
            ),
            0,
        )

    def test_favorite_batch_and_direct_endpoints_are_idempotent(self):
        self.add_job("job-fav")

        first = self.post_batch("b-fav", "favorite", ["job-fav"])
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(
            first.json()["batch"]["items"][0]["reason"], "FAVORITED"
        )
        self.assertEqual(
            self.scalar("SELECT COUNT(*) FROM job_favorites WHERE job_id = 'job-fav'"),
            1,
        )

        second = self.post_batch("b-fav-2", "favorite", ["job-fav"])
        self.assertEqual(
            second.json()["batch"]["items"][0]["reason"], "ALREADY_FAVORITE"
        )

        removed = self.client.delete("/api/workbench/favorites/job-fav")
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertTrue(removed.json()["removed"])
        removed_again = self.client.delete("/api/workbench/favorites/job-fav")
        self.assertFalse(removed_again.json()["removed"])

        added = self.client.post("/api/workbench/favorites/job-fav")
        self.assertEqual(added.status_code, 200, added.text)
        self.assertTrue(added.json()["created"])
        added_again = self.client.post("/api/workbench/favorites/job-fav")
        self.assertFalse(added_again.json()["created"])

        missing = self.client.post("/api/workbench/favorites/job-absent")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")

    def test_review_marker_does_not_touch_authoritative_review_state(self):
        self.add_job("job-review")
        before = self.scalar(
            "SELECT review_json FROM job_reviews WHERE job_id = 'job-review'"
        )

        response = self.post_batch("b-review", "review", ["job-review"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()["batch"]["items"][0]["reason"], "REVIEWED"
        )
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT drafted, submitted, review_json FROM job_reviews "
                "WHERE job_id = 'job-review'"
            ).fetchone()
            self.assertEqual((row["drafted"], row["submitted"]), (0, 0))
            self.assertEqual(row["review_json"], before)

        again = self.post_batch("b-review-2", "review", ["job-review"])
        self.assertEqual(
            again.json()["batch"]["items"][0]["reason"], "ALREADY_REVIEWED"
        )

    # -- 看板 --------------------------------------------------------------

    def test_board_buckets_pagination_and_order(self):
        for index in range(10):
            self.add_job(
                f"job-sub-{index}", submitted=1, updated_at=3_000 + index
            )
        for index in range(5):
            job_id = f"job-unknown-{index}"
            self.add_job(job_id, updated_at=2_000 + index)
            self.add_claim(job_id, "unknown", claim_id=f"claim-board-{index}")
        for index in range(20):
            self.add_job(f"job-new-{index}", updated_at=1_000 + index)
        # pending 占用不属于五个桶，也不再进入待投递。
        self.add_job("job-pending", drafted=1, updated_at=900)
        self.add_claim("job-pending", "pending", claim_id="claim-board-pending")

        reviewed = [f"job-new-{index}" for index in range(3)]
        self.assertEqual(
            self.post_batch("b-board-review", "review", reviewed).status_code, 200
        )
        self.assertEqual(
            self.post_batch("b-board-prepare", "prepare", reviewed[:2]).status_code,
            200,
        )

        counts = self.client.get("/api/workbench/board").json()
        self.assertEqual(
            counts["counts"],
            {
                "review": 17,
                "prepare": 1,
                "enqueue": 2,
                "verify": 5,
                "submitted": 10,
            },
        )

        page = self.client.get(
            "/api/workbench/board", params={"bucket": "submitted", "limit": 4}
        )
        self.assertEqual(page.status_code, 200, page.text)
        body = page.json()
        self.assertEqual(body["bucket"], "submitted")
        self.assertEqual(body["total"], 10)
        self.assertEqual(len(body["items"]), 4)
        self.assertIsNotNone(body["next_cursor"])
        self.assertEqual(
            [item["job_id"] for item in body["items"]],
            [f"job-sub-{index}" for index in reversed(range(6, 10))],
        )

        seen: list[str] = []
        cursor = None
        while True:
            params = {"bucket": "submitted", "limit": 4}
            if cursor:
                params["cursor"] = cursor
            chunk = self.client.get("/api/workbench/board", params=params).json()
            seen.extend(item["job_id"] for item in chunk["items"])
            cursor = chunk["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, [f"job-sub-{index}" for index in reversed(range(10))])
        self.assertEqual(len(seen), len(set(seen)))

        prepare = self.client.get(
            "/api/workbench/board", params={"bucket": "prepare"}
        ).json()
        self.assertEqual(prepare["total"], 1)
        self.assertEqual(prepare["items"][0]["job_id"], "job-new-2")
        self.assertTrue(prepare["items"][0]["reviewed"])
        self.assertFalse(prepare["items"][0]["drafted"])

        enqueue = self.client.get(
            "/api/workbench/board", params={"bucket": "enqueue"}
        ).json()
        self.assertEqual(
            {item["job_id"] for item in enqueue["items"]},
            {"job-new-0", "job-new-1"},
        )
        self.assertTrue(all(item["drafted"] for item in enqueue["items"]))

        verify = self.client.get(
            "/api/workbench/board", params={"bucket": "verify"}
        ).json()
        self.assertEqual(verify["total"], 5)
        self.assertTrue(
            all(item["claim_state"] == "unknown" for item in verify["items"])
        )

    def test_board_rejects_bad_bucket_limit_and_cursor(self):
        bad_bucket = self.client.get(
            "/api/workbench/board", params={"bucket": "done"}
        )
        self.assertEqual(bad_bucket.status_code, 400, bad_bucket.text)
        self.assertEqual(bad_bucket.json()["code"], "BAD_BUCKET")

        bad_limit = self.client.get(
            "/api/workbench/board", params={"bucket": "review", "limit": "abc"}
        )
        self.assertEqual(bad_limit.status_code, 400, bad_limit.text)
        self.assertEqual(bad_limit.json()["code"], "BAD_LIMIT")

        bad_cursor = self.client.get(
            "/api/workbench/board",
            params={"bucket": "review", "cursor": "not-a-cursor"},
        )
        self.assertEqual(bad_cursor.status_code, 400, bad_cursor.text)
        self.assertEqual(bad_cursor.json()["code"], "BAD_CURSOR")

    def test_batch_detail_404_and_batch_order(self):
        missing = self.client.get("/api/workbench/batches/b-absent")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")

        for job_id in ("job-b", "job-a"):
            self.add_job(job_id)
        self.post_batch("b-order", "favorite", ["job-b", "job-a"])
        detail = self.client.get("/api/workbench/batches/b-order").json()["batch"]
        self.assertEqual(
            [item["job_id"] for item in detail["items"]], ["job-a", "job-b"]
        )
        self.assertEqual(detail["job_ids"], ["job-a", "job-b"])
        self.assertEqual(detail["state"], "done")

    # -- 并发 --------------------------------------------------------------

    def test_concurrent_same_request_writes_one_header(self):
        for index in range(20):
            self.add_job(f"job-concurrent-{index}")
        ids = [f"job-concurrent-{index}" for index in range(20)]
        barrier = threading.Barrier(2)
        outcomes: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            service = WorkbenchService()
            try:
                barrier.wait(timeout=10)
                outcomes.append(service.submit_batch("b-concurrent", ids, "favorite"))
            except BaseException as exc:  # noqa: BLE001 - 线程里要带回失败原因
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(
            sorted(outcome["replayed"] for outcome in outcomes), [False, True]
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_batches "
                "WHERE request_id = 'b-concurrent'"
            ),
            1,
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM workbench_items "
                "WHERE request_id = 'b-concurrent'"
            ),
            20,
        )


if __name__ == "__main__":
    unittest.main()
