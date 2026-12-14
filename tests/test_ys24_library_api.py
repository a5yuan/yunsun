"""YS-24 R2：历史岗位检索 HTTP 契约。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用真实
迁移脚本和假岗位 / 假复核数据，不连浏览器、不读真实用户库。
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
from server import routes_library
from src.library_service import LibraryService
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class LibraryApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r8-ys24-api-"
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
        self.prepared = prepared
        self.db = self.data / "workspace.sqlite3"

        # 路由模块缓存服务实例；每个用例换成新实例，避免跨临时目录复用 ready 标记。
        original = routes_library._library_service
        routes_library._library_service = LibraryService()
        self.addCleanup(setattr, routes_library, "_library_service", original)
        self.client = TestClient(server_app.app)
        self._next_row = 0

    def connect(self):
        connection = sqlite3.connect(str(self.db))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def add_job(
        self,
        job_id: str,
        *,
        platform: str = "boss",
        title: str = "后端工程师",
        company: str = "",
        updated_at: int = 1_800_000_000,
        submitted: int = 0,
        drafted: int = 0,
    ) -> None:
        row_no = self._next_row
        self._next_row += 1
        fields = {
            "title": title,
            "company": company,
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
            if company.strip():
                connection.execute(
                    "INSERT INTO job_company_index(job_id, company) "
                    "VALUES(?, ?)",
                    (job_id, company.strip()),
                )
            connection.commit()

    def get_jobs(self, **params):
        return self.client.get("/api/library/jobs", params=params)

    def test_fresh_workspace_has_runtime_and_library_migrations(self):
        self.assertIn(11, self.prepared["applied"])
        self.assertIn(12, self.prepared["applied"])

    def test_cursor_pages_without_duplicates_and_ignores_unknown_params(self):
        for suffix in ("a", "b", "c"):
            self.add_job(f"job-{suffix}", updated_at=1000, title=f"岗位 {suffix}")

        first = self.get_jobs(limit=2, unexpected="ignored")
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["total"], 3)
        self.assertEqual([item["job_id"] for item in body["items"]], ["job-c", "job-b"])
        self.assertIsNotNone(body["next_cursor"])

        second = self.get_jobs(limit=2, cursor=body["next_cursor"])
        self.assertEqual(second.status_code, 200, second.text)
        page = second.json()
        self.assertEqual([item["job_id"] for item in page["items"]], ["job-a"])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual(
            [item["job_id"] for item in body["items"] + page["items"]],
            ["job-c", "job-b", "job-a"],
        )

    def test_changed_filter_starts_from_first_page_when_cursor_is_reset(self):
        self.add_job("job-backend", title="后端工程师", updated_at=2000)
        self.add_job("job-data", title="数据工程师", updated_at=1000)

        first = self.get_jobs(q="工程师", limit=1)
        self.assertEqual(first.json()["items"][0]["job_id"], "job-backend")
        self.assertIsNotNone(first.json()["next_cursor"])

        changed = self.get_jobs(q="数据", limit=1)
        body = changed.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["job_id"], "job-data")
        self.assertIsNone(body["next_cursor"])

    def test_drafts_are_not_counted_as_submitted(self):
        self.add_job("job-draft", drafted=1, submitted=0)
        self.add_job("job-applied", drafted=0, submitted=1)

        submitted = self.get_jobs(status="submitted").json()
        self.assertEqual(submitted["total"], 1)
        self.assertEqual(submitted["items"][0]["job_id"], "job-applied")

        drafted = self.get_jobs(status="drafted").json()
        self.assertEqual(drafted["total"], 1)
        self.assertEqual(drafted["items"][0]["job_id"], "job-draft")
        self.assertFalse(drafted["items"][0]["submitted"])
        self.assertTrue(drafted["items"][0]["drafted"])

    def test_empty_result_has_total_zero(self):
        self.add_job("job-1", title="后端工程师")

        response = self.get_jobs(q="不存在的关键词")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {"ok": True, "items": [], "total": 0, "next_cursor": None},
        )

    def test_bad_cursor_returns_stable_error_code(self):
        response = self.get_jobs(cursor="not-a-cursor")

        self.assertEqual(response.status_code, 400, response.text)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "BAD_CURSOR")
        self.assertIn("cursor", body["error"])

    def test_limit_and_status_are_validated(self):
        for raw in ("0", "101", "abc"):
            response = self.get_jobs(limit=raw)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(response.json()["code"], "BAD_LIMIT")

        response = self.get_jobs(status="maybe")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], "BAD_STATUS")

    def test_detail_returns_snapshot_and_missing_is_404(self):
        self.add_job("job-1", title="后端工程师", company="青屿科技", submitted=1)

        response = self.client.get("/api/library/jobs/job-1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        job = body["job"]
        self.assertEqual(job["job_id"], "job-1")
        self.assertEqual(job["title"], "后端工程师")
        self.assertEqual(job["salary"], "20-30K")
        self.assertEqual(job["snapshot_at"], "2026-12-14 10:00")
        self.assertTrue(job["submitted"])
        self.assertEqual(job["source"]["file"], "output/boss/jobs_2026-12-14.json")

        missing = self.client.get("/api/library/jobs/job-absent")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
