"""YS-24-A：历史岗位检索底座（服务层）。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用发行
包里真实的迁移脚本；岗位、复核与占用都是假数据，不连浏览器、不发请求。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from src.history_migration import HistoryMigration
from src.library_service import LibraryError, LibraryService
from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
MIGRATION_FILES = (
    "0001_workspace_baseline.sql",
    "0002_goals.sql",
    "0003_history.sql",
    "0004_tasks.sql",
    "0005_approvals.sql",
    "0008_history_route_platform.sql",
    "0009_scheduler.sql",
    "0010_evaluations.sql",
)


class LibraryServiceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r7-ys24-"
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
        self.service = LibraryService()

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
        source_id: str | None = None,
        title: str = "后端工程师",
        company: str = "",
        updated_at: int = 1_800_000_000,
        submitted: int = 0,
        drafted: int = 0,
        with_review: bool = True,
        file_key: str | None = None,
        row_no: int | None = None,
        fields: dict | None = None,
    ) -> None:
        if row_no is None:
            row_no = getattr(self, "_next_row", 0)
            self._next_row = row_no + 1
        fields = dict(
            fields
            if fields is not None
            else {
                "title": title,
                "company": company,
                "collected_at": "2026-12-14 10:00",
            }
        )
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (job_id, platform, source_id or job_id, title, updated_at),
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES(?, ?, ?, ?, 'test-batch')",
                (
                    file_key or f"output/{platform}/jobs_2026-12-14.json",
                    row_no,
                    job_id,
                    json.dumps(fields, ensure_ascii=False),
                ),
            )
            if with_review:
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

    def add_occurrence(
        self,
        job_id: str,
        file_key: str,
        row_no: int,
        fields: dict,
    ) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES(?, ?, ?, ?, 'test-batch')",
                (
                    file_key,
                    row_no,
                    job_id,
                    json.dumps(fields, ensure_ascii=False),
                ),
            )
            connection.commit()

    def seed_goal(self, goal_id: str = "goal-1") -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES(?, '后端工程师', 'boss', '{}', 'active', 1, 1, 1)",
                (goal_id,),
            )
            connection.commit()

    def mark_unknown(self, job_id: str, goal_id: str = "goal-1") -> None:
        self.mark_claim(job_id, "unknown", goal_id)

    def mark_claim(self, job_id: str, state: str, goal_id: str = "goal-1") -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO application_claims("
                "id, job_id, goal_id, goal_version, state, channel, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, 1, ?, 'mock', 1, 1)",
                (f"claim-{job_id}", job_id, goal_id, state),
            )
            connection.commit()

    def test_same_updated_at_breaks_tie_by_id_and_pages_have_no_duplicates(self):
        for suffix in ("a", "b", "c"):
            self.add_job(f"job-{suffix}", updated_at=1000, title=f"岗位 {suffix}")

        first = self.service.search(limit=2)
        self.assertEqual(first["total"], 3)
        self.assertEqual(
            [item["job_id"] for item in first["items"]],
            ["job-c", "job-b"],
        )
        self.assertIsNotNone(first["next_cursor"])

        second = self.service.search(limit=2, cursor=first["next_cursor"])
        self.assertEqual(second["total"], 3)
        self.assertEqual([item["job_id"] for item in second["items"]], ["job-a"])
        self.assertIsNone(second["next_cursor"])

        self.assertEqual(
            [item["job_id"] for item in first["items"] + second["items"]],
            ["job-c", "job-b", "job-a"],
        )

    def test_duplicate_occurrences_do_not_duplicate_a_job(self):
        self.add_job("job-1", company="甲公司")
        self.add_occurrence(
            "job-1",
            "output/boss/jobs_2026-12-15.json",
            0,
            {"title": "后端工程师", "company": "甲公司"},
        )

        result = self.service.search()

        self.assertEqual(result["total"], 1)
        self.assertEqual([item["job_id"] for item in result["items"]], ["job-1"])

    def test_drafts_are_not_submitted(self):
        self.add_job("job-draft", drafted=1, submitted=0)
        self.add_job("job-applied", drafted=0, submitted=1)

        submitted = self.service.search(status="submitted")
        self.assertEqual(submitted["total"], 1)
        self.assertEqual(submitted["items"][0]["job_id"], "job-applied")

        drafted = self.service.search(status="drafted")
        self.assertEqual(drafted["total"], 1)
        self.assertEqual(drafted["items"][0]["job_id"], "job-draft")
        self.assertFalse(drafted["items"][0]["submitted"])
        self.assertTrue(drafted["items"][0]["drafted"])
        self.assertEqual(drafted["items"][0]["status"], "drafted")

    def test_unknown_is_a_separate_field_and_not_mixed_into_drafted(self):
        self.seed_goal()
        self.add_job("job-unknown", drafted=1, submitted=0)
        self.mark_unknown("job-unknown")
        self.add_job("job-pending", drafted=1, submitted=0)
        self.mark_claim("job-pending", "pending")
        self.add_job("job-draft", drafted=1, submitted=0)

        unknown = self.service.search(status="unknown")
        self.assertEqual(unknown["total"], 1)
        item = unknown["items"][0]
        self.assertEqual(item["job_id"], "job-unknown")
        self.assertEqual(item["claim_state"], "unknown")
        self.assertEqual(item["status"], "unknown")
        self.assertFalse(item["submitted"])

        drafted = self.service.search(status="drafted")
        self.assertEqual(drafted["total"], 1)
        self.assertEqual(drafted["items"][0]["job_id"], "job-draft")

        submitted = self.service.search(status="submitted")
        self.assertEqual(submitted["total"], 0)

    def test_same_title_on_two_platforms_is_not_merged(self):
        self.add_job("job-boss", platform="boss", title="后端工程师")
        self.add_job("job-xhs", platform="xhs", title="后端工程师")

        both = self.service.search(q="后端")
        self.assertEqual(both["total"], 2)
        self.assertEqual(
            {item["job_id"] for item in both["items"]},
            {"job-boss", "job-xhs"},
        )

        only_boss = self.service.search(q="后端", platform="boss")
        self.assertEqual(only_boss["total"], 1)
        self.assertEqual(only_boss["items"][0]["job_id"], "job-boss")

    def test_filter_change_resets_cursor(self):
        self.add_job("job-a", title="后端工程师", updated_at=2000)
        self.add_job("job-b", title="数据工程师", updated_at=1000)

        first = self.service.search(q="工程师", limit=1)
        self.assertEqual(first["items"][0]["job_id"], "job-a")
        self.assertIsNotNone(first["next_cursor"])

        changed = self.service.search(q="数据", limit=1, cursor="")
        self.assertEqual(changed["total"], 1)
        self.assertEqual(changed["items"][0]["job_id"], "job-b")
        self.assertIsNone(changed["next_cursor"])

    def test_empty_result_has_total_zero(self):
        self.add_job("job-1", title="后端工程师")

        result = self.service.search(q="不存在的关键词")

        self.assertEqual(result, {"items": [], "total": 0, "next_cursor": None})

    def test_keyword_matches_title_or_company_case_insensitively(self):
        self.add_job("job-title", title="Python 工程师", company="甲公司")
        self.add_job("job-company", title="运营", company="Acme 科技")

        by_title = self.service.search(q=" python ")
        self.assertEqual(by_title["total"], 1)
        self.assertEqual(by_title["items"][0]["job_id"], "job-title")

        by_company = self.service.search(q="acme")
        self.assertEqual(by_company["total"], 1)
        self.assertEqual(by_company["items"][0]["job_id"], "job-company")

    def test_detail_returns_snapshot_and_shared_submission(self):
        self.add_job(
            "job-1",
            title="后端工程师",
            company="甲公司",
            updated_at=123,
            submitted=1,
            fields={
                "title": "后端工程师",
                "company": "甲公司",
                "salary": "20-30K",
                "collected_at": "2026-12-14 10:00",
            },
            file_key="output/boss/jobs_2026-12-14.json",
            row_no=2,
        )

        detail = self.service.detail("job-1")

        self.assertEqual(detail["job_id"], "job-1")
        self.assertEqual(detail["platform"], "boss")
        self.assertEqual(detail["title"], "后端工程师")
        self.assertEqual(detail["salary"], "20-30K")
        self.assertEqual(detail["snapshot_at"], "2026-12-14 10:00")
        self.assertEqual(detail["updated_at"], 123)
        self.assertEqual(
            detail["source"],
            {"file": "output/boss/jobs_2026-12-14.json", "row_no": 2},
        )
        self.assertTrue(detail["submitted"])
        self.assertEqual(detail["status"], "submitted")

    def test_detail_requires_an_occurrence(self):
        self.add_job("job-no-snapshot", with_review=True)
        with closing(self.connect()) as connection:
            connection.execute(
                "DELETE FROM job_occurrences WHERE job_id = 'job-no-snapshot'"
            )
            connection.commit()

        with self.assertRaises(LibraryError) as missing:
            self.service.detail("job-absent")
        self.assertEqual(missing.exception.code, "NOT_FOUND")

        with self.assertRaises(LibraryError) as no_snapshot:
            self.service.detail("job-no-snapshot")
        self.assertEqual(no_snapshot.exception.code, "NOT_FOUND")

    def test_invalid_cursor_fails_instead_of_silently_restarting(self):
        with self.assertRaises(LibraryError) as caught:
            self.service.search(cursor="not-a-cursor")
        self.assertEqual(caught.exception.code, "INVALID_CURSOR")


class LibraryBackfillTest(unittest.TestCase):
    """stage / activate 后投影跟着权威快照走，不留在旧数据上。"""

    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r7-ys24-backfill-"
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
        self.assertEqual(WorkspaceStore().prepare()["state"], "ready")
        self.db = self.data / "workspace.sqlite3"

    def write_jobs(self, jobs: list[dict]) -> Path:
        directory = self.data / "output" / "boss"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "jobs_2026-12-14.json"
        path.write_text(
            json.dumps(jobs, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def index_rows(self) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(str(self.db))) as connection:
            return connection.execute(
                "SELECT job_id, company FROM job_company_index ORDER BY company"
            ).fetchall()

    def test_stage_and_activate_rebuild_company_index(self):
        self.write_jobs(
            [
                {
                    "encrypt_job_id": "enc-1",
                    "title": "后端工程师",
                    "company": "甲公司",
                    "platform": "boss",
                },
                {
                    "encrypt_job_id": "enc-2",
                    "title": "运营",
                    "company": "",
                    "platform": "boss",
                },
            ]
        )
        migration = HistoryMigration()
        report = migration.inspect()
        staged = migration.stage(report["batch_id"])
        self.assertEqual(staged["jobs"], 2)

        rows = self.index_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "甲公司")

        migration.activate(report["batch_id"])
        self.assertEqual(self.index_rows(), rows)

    def test_stage_replaces_old_projection(self):
        with closing(sqlite3.connect(str(self.db))) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-old', 'boss', 'old', '旧岗位', 1)"
            )
            connection.execute(
                "INSERT INTO job_company_index(job_id, company) "
                "VALUES('job-old', '旧公司')"
            )
            connection.commit()

        self.write_jobs(
            [
                {
                    "encrypt_job_id": "enc-new",
                    "title": "新岗位",
                    "company": "新公司",
                    "platform": "boss",
                }
            ]
        )
        migration = HistoryMigration()
        report = migration.inspect()
        migration.stage(report["batch_id"])

        expected_id = "job-" + hashlib.sha256(
            "boss\0enc-new".encode("utf-8")
        ).hexdigest()[:24]
        self.assertEqual(self.index_rows(), [(expected_id, "新公司")])


class LibraryMigrationTest(unittest.TestCase):
    """0012 能从已有 jobs / job_occurrences 回填，不猜缺失公司。"""

    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r7-ys24-migration-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.migrations = self.root / "migrations"
        self.migrations.mkdir()
        source = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "storage"
            / "migrations"
        )
        for name in MIGRATION_FILES:
            shutil.copyfile(source / name, self.migrations / name)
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

    def test_existing_history_is_backfilled_after_upgrade(self):
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertNotIn(12, first["applied"])

        with closing(sqlite3.connect(str(self.db))) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-1', 'boss', 'enc-1', '后端工程师', 1)"
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES('output/boss/jobs.json', 0, 'job-1', ?, 'b1')",
                (
                    json.dumps(
                        {"title": "后端工程师", "company": "甲公司"},
                        ensure_ascii=False,
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-2', 'boss', 'enc-2', '运营', 1)"
            )
            connection.execute(
                "INSERT INTO job_occurrences("
                "file_key, row_no, job_id, fields_json, batch_id"
                ") VALUES('output/boss/jobs.json', 1, 'job-2', ?, 'b1')",
                (json.dumps({"title": "运营"}),),
            )
            connection.commit()

        source = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "storage"
            / "migrations"
            / "0012_library.sql"
        )
        shutil.copyfile(source, self.migrations / source.name)
        second = WorkspaceStore().prepare()
        self.assertEqual(second["state"], "ready", second)
        self.assertEqual(second["applied"], [12])

        with closing(sqlite3.connect(str(self.db))) as connection:
            rows = connection.execute(
                "SELECT job_id, company FROM job_company_index ORDER BY job_id"
            ).fetchall()
        self.assertEqual(rows, [("job-1", "甲公司")])


if __name__ == "__main__":
    unittest.main()
