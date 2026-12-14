"""YS-09-B：历史切换、回退、取消导入与单写闸门。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，只写假
``jobs_*.json`` / ``tracking.json``，不启动浏览器、不联网、不发送消息。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import src.runtime as runtime_module
from server import app as server_app
from src import review_service
from src.history_migration import HistoryError, HistoryMigration
from src.storage.workspace_store import split_sql_statements

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


def job(encrypt_job_id: str, title: str = "后端工程师", **extra) -> dict:
    data = {
        "success": True,
        "title": title,
        "salary": "20-30K",
        "company": "甲公司",
        "location": "杭州·西湖区",
        "area": "西湖区",
        "experience": "3-5年",
        "degree": "本科",
        "skills": ["Python"],
        "platform": "boss",
    }
    if encrypt_job_id:
        data["encrypt_job_id"] = encrypt_job_id
        data["security_id"] = f"sec-{encrypt_job_id}"
    data.update(extra)
    return data


class SwitchTestBase(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r5-switch-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.output = self.data / "output"
        env = {
            "BOSS_DATA_DIR": str(self.data),
            "BOSS_APPDATA_DIR": str(self.root / "appdata"),
            "PYTHONIOENCODING": "utf-8",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        runtime_module._RUNTIMES.clear()
        self.addCleanup(runtime_module._RUNTIMES.clear)
        self.db = self.data / "workspace.sqlite3"
        self.service = HistoryMigration()

    def write_jobs(
        self,
        platform: str,
        jobs: list[dict],
        name: str = "jobs_2026-12-01.json",
    ) -> Path:
        directory = self.output / platform
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(
            json.dumps(jobs, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def write_tracking(self, platform: str, tracking: dict) -> Path:
        directory = self.output / platform
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "tracking.json"
        path.write_text(
            json.dumps(tracking, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(sql, params).fetchall()
            ]

    def prepare_and_stage(self, jobs: list[dict], tracking: dict) -> dict:
        self.write_jobs("boss", jobs)
        self.write_tracking("boss", tracking)
        report = self.service.inspect()
        self.assertTrue(report["can_switch"] is False)
        self.service.stage(report["batch_id"])
        checked = self.service.inspect()
        self.assertTrue(checked["can_switch"], checked)
        return checked


class SwitchServiceTest(SwitchTestBase):
    def test_stage_twice_then_activate_writes_route_and_batch(self):
        report = self.prepare_and_stage(
            [job("enc-1"), job("enc-2", title="数据工程师")],
            {
                "enc-1": {"status": "applied", "note": "已投"},
                "enc-2": {"status": "shortlisted", "note": "待投"},
            },
        )
        before = self.rows(
            "SELECT id, platform, source_id FROM jobs ORDER BY source_id"
        )
        self.service.stage(report["batch_id"])
        self.assertEqual(
            self.rows("SELECT id, platform, source_id FROM jobs ORDER BY source_id"),
            before,
        )

        route = self.service.activate(report["batch_id"])
        self.assertEqual(route["writer"], "sqlite")
        self.assertEqual(route["batch_id"], report["batch_id"])
        self.assertEqual(route["platforms"], ["boss"])
        self.assertIsInstance(route["activated_at"], int)

        stored = self.rows(
            "SELECT platform, writer, batch_id, activated_at FROM history_route"
        )
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["platform"], "boss")
        self.assertEqual(stored[0]["writer"], "sqlite")
        self.assertEqual(stored[0]["batch_id"], report["batch_id"])
        self.assertEqual(
            {
                row["batch_id"]
                for row in self.rows("SELECT batch_id FROM job_occurrences")
            },
            {report["batch_id"]},
        )

        # 已切换的路由重启后仍在。
        self.assertEqual(
            HistoryMigration().route_for("boss")["writer"], "sqlite"
        )
        with self.assertRaises(HistoryError) as ctx:
            self.service.activate(report["batch_id"])
        self.assertEqual(ctx.exception.code, "ALREADY_ACTIVE")

    def test_swapped_submitted_marks_change_batch_and_block_activate(self):
        report = self.prepare_and_stage(
            [job("enc-1"), job("enc-2", title="数据工程师")],
            {
                "enc-1": {"status": "applied"},
                "enc-2": {"status": "new"},
            },
        )
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "new"},
                "enc-2": {"status": "applied"},
            },
        )

        with self.assertRaises(HistoryError) as ctx:
            self.service.activate(report["batch_id"])
        # 批次摘要已经变了，必须先重新检查；不按提交总数相等放行。
        self.assertEqual(ctx.exception.code, "SOURCE_CHANGED")
        self.assertEqual(
            self.rows("SELECT 1 FROM history_route"), []
        )

    def test_candidate_diff_blocks_activate_with_diff_blocked(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "UPDATE job_reviews SET submitted = 0, drafted = 1"
            )
            connection.commit()

        with self.assertRaises(HistoryError) as ctx:
            self.service.activate(report["batch_id"])
        self.assertEqual(ctx.exception.code, "DIFF_BLOCKED")
        self.assertEqual(self.rows("SELECT 1 FROM history_route"), [])

    def test_source_change_after_stage_returns_source_changed(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        self.write_tracking("boss", {"enc-1": {"status": "new"}})

        with self.assertRaises(HistoryError) as ctx:
            self.service.activate(report["batch_id"])
        self.assertEqual(ctx.exception.code, "SOURCE_CHANGED")
        self.assertTrue((self.data / "workspace.sqlite3").is_file())
        self.assertEqual(self.rows("SELECT 1 FROM history_route"), [])

    def test_concurrent_activate_succeeds_once(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        barrier = threading.Barrier(2)

        def call() -> tuple[str, dict | None]:
            barrier.wait(timeout=10)
            try:
                return "ok", HistoryMigration().activate(report["batch_id"])
            except HistoryError as exc:
                return exc.code, None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: call(), range(2)))

        self.assertEqual(sorted(code for code, _ in results),
                         ["ALREADY_ACTIVE", "ok"])
        rows = self.rows(
            "SELECT platform, writer, batch_id FROM history_route"
        )
        self.assertEqual(
            rows,
            [{
                "platform": "boss",
                "writer": "sqlite",
                "batch_id": report["batch_id"],
            }],
        )

    def test_activate_covers_each_platform_and_rollback_is_per_platform(self):
        self.write_jobs("boss", [job("enc-1")])
        self.write_jobs(
            "xhs",
            [job("enc-1", title="新媒体运营", platform="xhs")],
            name="jobs_2026-12-01.json",
        )
        self.write_tracking("boss", {"enc-1": {"status": "applied"}})
        self.write_tracking("xhs", {"enc-1": {"status": "shortlisted"}})
        report = self.service.inspect()
        self.service.stage(report["batch_id"])
        self.assertTrue(self.service.inspect()["can_switch"])

        route = self.service.activate(report["batch_id"])
        self.assertEqual(route["platforms"], ["boss", "xhs"])
        self.assertEqual(self.service.route_for("boss")["writer"], "sqlite")
        self.assertEqual(self.service.route_for("xhs")["writer"], "sqlite")

        rolled = self.service.rollback("boss")
        self.assertEqual(rolled["writer"], "legacy")
        self.assertEqual(self.service.route_for("boss")["writer"], "legacy")
        self.assertEqual(self.service.route_for("xhs")["writer"], "sqlite")

    def test_switch_rejects_legacy_writes_but_read_still_works(self):
        self.write_jobs("boss", [job("enc-1")])
        before = review_service.set_tracking(
            "boss", "", "enc-1", "applied", "切换前"
        )
        self.assertTrue(before["ok"], before)

        report = self.service.inspect()
        self.service.stage(report["batch_id"])
        self.service.activate(report["batch_id"])

        tracking_path = Path(
            review_service.get_runtime("boss").tracker.path
        )
        digest = hashlib.sha256(tracking_path.read_bytes()).hexdigest()
        blocked = review_service.set_tracking(
            "boss", "", "enc-1", "shortlisted", "切换后"
        )
        self.assertFalse(blocked["ok"], blocked)
        self.assertEqual(blocked["error"], "WRITER_LEGACY_DISABLED")
        self.assertEqual(
            hashlib.sha256(tracking_path.read_bytes()).hexdigest(), digest
        )
        self.assertEqual(
            review_service.list_tracking("boss")["enc-1"]["status"], "applied"
        )

        self.service.rollback("boss")
        resumed = review_service.set_tracking(
            "boss", "", "enc-1", "shortlisted", "回退后"
        )
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(
            review_service.list_tracking("boss")["enc-1"]["note"], "回退后"
        )

    def test_rollback_keeps_new_rows_and_blocks_reimport(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        self.service.activate(report["batch_id"])

        new_id = "job-new-after-switch"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', 'enc-new', '切换后新增', 1800000000)",
                (new_id,),
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES('output/boss/jobs_2026-12-02.json', 0, ?, '{}', 'bnew')",
                (new_id,),
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, 0, 1, '{}', 1800000000)",
                (new_id,),
            )
            connection.commit()

        rolled = self.service.rollback("boss")
        self.assertEqual(rolled["writer"], "legacy")
        self.assertEqual(rolled["batch_id"], report["batch_id"])
        self.assertEqual(
            review_service.list_tracking("boss")["enc-1"]["status"], "applied"
        )
        kept = self.rows(
            "SELECT j.source_id, r.submitted FROM jobs AS j "
            "JOIN job_reviews AS r ON r.job_id = j.id "
            "WHERE j.id = ?",
            (new_id,),
        )
        self.assertEqual(kept, [{"source_id": "enc-new", "submitted": 1}])
        self.assertEqual(
            HistoryMigration().route_for("boss")["writer"], "legacy"
        )

        with self.assertRaises(HistoryError) as ctx:
            self.service.stage(report["batch_id"])
        self.assertEqual(ctx.exception.code, "ROLLBACK_PROTECTED")
        with self.assertRaises(HistoryError) as ctx:
            self.service.discard(report["batch_id"])
        self.assertEqual(ctx.exception.code, "ALREADY_ACTIVE")
        self.assertEqual(len(self.rows("SELECT id FROM jobs")), 2)

    def test_discard_only_removes_candidate_and_keeps_source(self):
        jobs_path = self.write_jobs(
            "boss", [job("enc-1"), job("enc-2", title="数据工程师")]
        )
        tracking_path = self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied"},
                "enc-2": {"status": "shortlisted"},
            },
        )
        digests = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (jobs_path, tracking_path)
        }
        report = self.service.inspect()
        self.service.stage(report["batch_id"])

        result = self.service.discard(report["batch_id"])
        self.assertEqual(result["discarded"], 2)
        self.assertEqual(result["occurrences"], 2)
        self.assertEqual(self.rows("SELECT id FROM jobs"), [])
        self.assertEqual(self.rows("SELECT file_key FROM job_occurrences"), [])
        self.assertEqual(self.rows("SELECT job_id FROM job_reviews"), [])
        self.assertEqual(self.service.discard(report["batch_id"])["discarded"], 0)
        for path, digest in digests.items():
            self.assertTrue(path.is_file())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_discard_legacy_candidate_without_batch_marker(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE job_occurrences SET batch_id = ''")
            connection.commit()

        result = self.service.discard(report["batch_id"])
        self.assertEqual(result["discarded"], 1)
        self.assertEqual(self.rows("SELECT id FROM jobs"), [])

    def test_activation_records_upgrade_version(self):
        report = self.prepare_and_stage(
            [job("enc-1")],
            {"enc-1": {"status": "applied"}},
        )
        self.service.activate(report["batch_id"])
        versions = [
            row["version"]
            for row in self.rows("SELECT version FROM schema_migrations")
        ]
        self.assertIn(5, versions)
        columns = {
            row["name"]
            for row in self.rows("PRAGMA table_info(history_route)")
        }
        self.assertEqual(
            columns,
            {"platform", "writer", "batch_id", "activated_at"},
        )

    def test_0005_moves_singleton_route_to_platform_row(self):
        migrations = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "storage"
            / "migrations"
        )
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(
                (migrations / "0003_history.sql").read_text(encoding="utf-8")
            )
            connection.execute(
                "INSERT INTO history_route("
                "singleton, writer, batch_id, changed_at"
                ") VALUES(1, 'legacy', 'b-old', 1800000000)"
            )
            for statement in split_sql_statements(
                (migrations / "0005_history_route_platform.sql").read_text(
                    encoding="utf-8"
                )
            ):
                connection.execute(statement)
            connection.commit()

        rows = self.rows(
            "SELECT platform, writer, batch_id, activated_at "
            "FROM history_route"
        )
        self.assertEqual(
            rows,
            [{
                "platform": "boss",
                "writer": "legacy",
                "batch_id": "b-old",
                "activated_at": 1800000000,
            }],
        )
        occurrence_columns = {
            row["name"]
            for row in self.rows("PRAGMA table_info(job_occurrences)")
        }
        self.assertIn("batch_id", occurrence_columns)


class SwitchApiTest(SwitchTestBase):
    def setUp(self):
        super().setUp()
        original = server_app._history_migration
        server_app._history_migration = HistoryMigration()
        self.addCleanup(setattr, server_app, "_history_migration", original)
        self.client = TestClient(server_app.app)

    def test_route_activate_rollback_and_discard_routes(self):
        initial = self.client.get("/api/history/route?platform=boss")
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["route"]["writer"], "legacy")

        self.write_jobs("boss", [job("enc-1")])
        self.write_tracking("boss", {"enc-1": {"status": "applied"}})
        report = self.client.get("/api/history/inspect").json()["report"]
        staged = self.client.post(
            "/api/history/stage", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(staged.status_code, 200, staged.text)

        activated = self.client.post(
            "/api/history/activate", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(activated.status_code, 200, activated.text)
        route = activated.json()["route"]
        self.assertEqual(route["writer"], "sqlite")
        self.assertEqual(route["batch_id"], report["batch_id"])

        current = self.client.get("/api/history/route?platform=boss")
        self.assertEqual(current.json()["route"]["writer"], "sqlite")

        rolled = self.client.post(
            "/api/history/rollback", json={"platform": "boss"}
        )
        self.assertEqual(rolled.status_code, 200, rolled.text)
        self.assertEqual(rolled.json()["route"]["writer"], "legacy")
        self.assertEqual(
            self.client.get("/api/history/route?platform=boss").json()["route"][
                "writer"
            ],
            "legacy",
        )

        blocked = self.client.post(
            "/api/history/discard", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["error"], "ALREADY_ACTIVE")

    def test_discard_route_success_and_activate_after_discard_blocks(self):
        self.write_jobs("boss", [job("enc-1"), job("enc-2", title="数据工程师")])
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied"},
                "enc-2": {"status": "new"},
            },
        )
        report = self.client.get("/api/history/inspect").json()["report"]
        self.client.post(
            "/api/history/stage", json={"batch_id": report["batch_id"]}
        )

        discarded = self.client.post(
            "/api/history/discard", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(discarded.status_code, 200, discarded.text)
        self.assertEqual(discarded.json()["discarded"], 2)
        self.assertEqual(discarded.json()["occurrences"], 2)

        blocked = self.client.post(
            "/api/history/activate", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["error"], "DIFF_BLOCKED")

    def test_stale_activate_and_unknown_platform(self):
        self.write_jobs("boss", [job("enc-1")])
        self.write_tracking("boss", {"enc-1": {"status": "applied"}})
        report = self.client.get("/api/history/inspect").json()["report"]
        self.client.post(
            "/api/history/stage", json={"batch_id": report["batch_id"]}
        )
        self.write_tracking("boss", {"enc-1": {"status": "new"}})

        stale = self.client.post(
            "/api/history/activate", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["error"], "SOURCE_CHANGED")

        unknown = self.client.get("/api/history/route?platform=not-a-platform")
        self.assertEqual(unknown.status_code, 400, unknown.text)


if __name__ == "__main__":
    unittest.main()
