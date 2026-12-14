"""YS-27-A 迁移验收：0013 全新库 / 旧库追加，重复 prepare 不重复迁移。

旧库模拟记账版本 ``[1..5, 8..12]``。全部迁移脚本与工作区库都落在临时目录，
不读真实用户数据。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
SOURCE = Path(workspace_store.MIGRATIONS_DIR)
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
)


class WorkbenchMigrationTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-ys27-migrations-"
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
            shutil.copyfile(SOURCE / name, self.migrations / name)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def test_fresh_database_applies_0013_with_three_tables(self):
        self.copy_migrations(BASE_MIGRATIONS + ("0013_workbench.sql",))
        result = WorkspaceStore().prepare()

        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            result["applied"], [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]
        )
        with closing(self.connect()) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            batch_columns = {
                row["name"]: row["pk"]
                for row in connection.execute(
                    "PRAGMA table_info(workbench_batches)"
                )
            }
            item_columns = {
                row["name"]: row["pk"]
                for row in connection.execute(
                    "PRAGMA table_info(workbench_items)"
                )
            }
            favorite_columns = {
                row["name"]: row["pk"]
                for row in connection.execute(
                    "PRAGMA table_info(job_favorites)"
                )
            }
            version_count = connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 13"
            ).fetchone()[0]

        self.assertTrue(
            {"workbench_batches", "workbench_items", "job_favorites"}.issubset(tables)
        )
        self.assertEqual(batch_columns.get("request_id"), 1)
        self.assertIn("action", batch_columns)
        self.assertIn("job_ids_json", batch_columns)
        self.assertIn("created_at", batch_columns)
        self.assertEqual(item_columns.get("request_id"), 1)
        self.assertEqual(item_columns.get("job_id"), 2)
        self.assertIn("result", item_columns)
        self.assertIn("reason", item_columns)
        self.assertEqual(favorite_columns.get("job_id"), 1)
        self.assertIn("created_at", favorite_columns)
        self.assertEqual(version_count, 1)

    def test_old_database_appends_0013_once_and_keeps_data(self):
        self.copy_migrations(BASE_MIGRATIONS)
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(first["applied"], [1, 2, 3, 4, 5, 8, 9, 10, 11, 12])

        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES('job-old', 'boss', 'job-old', '旧岗位', 1)"
            )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES('job-old', 0, 0, '{}', 1)"
            )
            connection.commit()

        self.copy_migrations(("0013_workbench.sql",))
        second = WorkspaceStore().prepare()

        self.assertEqual(second["state"], "ready", second)
        self.assertEqual(second["applied"], [13])
        status = WorkspaceStore().status()
        self.assertEqual(status["state"], "ready", status)
        self.assertEqual(
            status["versions"], [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]
        )
        with closing(self.connect()) as connection:
            job = connection.execute(
                "SELECT title FROM jobs WHERE id = 'job-old'"
            ).fetchone()
            version_count = connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 13"
            ).fetchone()[0]
        self.assertEqual(job["title"], "旧岗位")
        self.assertEqual(version_count, 1)

    def test_repeated_prepare_does_not_reapply_0013(self):
        self.copy_migrations(BASE_MIGRATIONS + ("0013_workbench.sql",))
        first = WorkspaceStore().prepare()
        self.assertEqual(first["applied"][-1], 13)

        second = WorkspaceStore().prepare()
        third = WorkspaceStore().prepare()

        self.assertEqual(second["state"], "ready", second)
        self.assertEqual(third["state"], "ready", third)
        self.assertEqual(second["applied"], [])
        self.assertEqual(third["applied"], [])
        with closing(self.connect()) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 13"
            ).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
