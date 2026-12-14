"""YS-24 R2 集成：旧工作台库追加 0011 / 0012 后仍能正常打开。

模拟 base 已应用 ``[1..5,8,9,10]`` 的用户库：先只放这些迁移建库，
再放入并应用 0011、0012。全程使用临时目录，不碰真实 ``%APPDATA%``。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
SOURCE = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "storage"
    / "migrations"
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
)
R8_MIGRATIONS = ("0011_runtime.sql", "0012_library.sql")


class WorkspaceUpgradeTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r8-migrations-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.migrations = self.root / "migrations"
        self.migrations.mkdir()
        for name in BASE_MIGRATIONS:
            shutil.copyfile(SOURCE / name, self.migrations / name)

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

    def test_old_database_appends_0011_and_0012(self):
        first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(first["applied"], [1, 2, 3, 4, 5, 8, 9, 10])

        for name in R8_MIGRATIONS:
            shutil.copyfile(SOURCE / name, self.migrations / name)

        second = WorkspaceStore().prepare()
        self.assertEqual(second["state"], "ready", second)
        self.assertEqual(second["applied"], [11, 12])

        status = WorkspaceStore().status()
        self.assertEqual(status["state"], "ready", status)
        self.assertEqual(status["versions"], [1, 2, 3, 4, 5, 8, 9, 10, 11, 12])


if __name__ == "__main__":
    unittest.main()
