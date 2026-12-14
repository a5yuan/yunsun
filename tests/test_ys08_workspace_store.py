"""YS-08：空库建库、重复/并发启动、版本校验、备份与故障恢复。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())

INIT_SQL = "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
ADD_QTY_SQL = "ALTER TABLE items ADD COLUMN qty INTEGER NOT NULL DEFAULT 0;"


class WorkspaceStoreTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r2-test-"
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
        patcher = mock.patch.object(workspace_store, "MIGRATIONS_DIR", self.migrations)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.store = WorkspaceStore()
        self.db = self.data / "workspace.sqlite3"

    def write_migration(self, version: int, slug: str, sql: str) -> Path:
        path = self.migrations / f"{version:04d}_{slug}.sql"
        path.write_text(sql, encoding="utf-8")
        return path

    def basic_migrations(self) -> None:
        self.write_migration(1, "init", INIT_SQL)
        self.write_migration(2, "qty", ADD_QTY_SQL)

    def insert_item(self, name: str) -> None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("INSERT INTO items(name) VALUES (?)", (name,))
            connection.commit()

    def item_names(self) -> list[str]:
        with closing(sqlite3.connect(self.db)) as connection:
            return [
                row[0]
                for row in connection.execute("SELECT name FROM items ORDER BY id")
            ]

    def item_columns(self) -> set[str]:
        with closing(sqlite3.connect(self.db)) as connection:
            return {
                row[1]
                for row in connection.execute("PRAGMA table_info(items)").fetchall()
            }

    def versions(self) -> list[tuple[int, str, int]]:
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute(
                "SELECT version, checksum, applied_at "
                "FROM schema_migrations ORDER BY version"
            ).fetchall()

    def table_names(self) -> set[str]:
        with closing(sqlite3.connect(self.db)) as connection:
            return {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }

    def subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["BOSS_DATA_DIR"] = str(self.data)
        env["BOSS_APPDATA_DIR"] = str(self.root / "appdata")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT)
        return env

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        """在子进程里跑 CLI，并把迁移目录指向本用例的临时清单。"""
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from src.storage import workspace_store\n"
            f"workspace_store.MIGRATIONS_DIR = Path({str(self.migrations)!r})\n"
            "from scripts.check_ys08 import main\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code, *args],
            cwd=str(ROOT),
            env=self.subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_empty_db_prepare_twice_keeps_one_row_per_version(self):
        self.basic_migrations()

        first = self.store.prepare()
        self.assertEqual(first["state"], "ready")
        self.assertEqual(first["applied"], [1, 2])
        self.assertIsNone(first["backup_id"])
        self.assertTrue(first["writable"])

        second = self.store.prepare()
        self.assertEqual(second["state"], "ready")
        self.assertEqual(second["applied"], [])
        self.assertIsNone(second["backup_id"])

        rows = self.versions()
        self.assertEqual([row[0] for row in rows], [1, 2])
        self.assertEqual(len(rows), 2)
        now = int(time.time())
        for _version, checksum, applied_at in rows:
            self.assertRegex(checksum, r"^[0-9a-f]{64}$")
            self.assertIsInstance(applied_at, int)
            self.assertLessEqual(abs(applied_at - now), 60)

    def test_two_processes_register_each_version_once(self):
        self.basic_migrations()
        code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from src.storage import workspace_store\n"
            f"workspace_store.MIGRATIONS_DIR = Path({str(self.migrations)!r})\n"
            "from src.storage.workspace_store import WorkspaceStore\n"
            "result = WorkspaceStore().prepare()\n"
            "print(json.dumps(result, ensure_ascii=False))\n"
            "sys.exit(0 if result.get('state') == 'ready' else 1)\n"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=str(ROOT),
                env=self.subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            for _ in range(2)
        ]
        outputs = [process.communicate(timeout=90) for process in processes]
        self.assertEqual(
            [process.returncode for process in processes],
            [0, 0],
            outputs,
        )

        rows = self.versions()
        self.assertEqual([row[0] for row in rows], [1, 2])

    def test_status_does_not_create_db(self):
        self.basic_migrations()
        result = self.store.status()
        self.assertEqual(result["state"], "absent")
        self.assertEqual(result["pending"], [1, 2])
        self.assertFalse(self.db.exists())

    def test_empty_manifest_is_rejected(self):
        result = self.store.prepare()
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "NO_MIGRATIONS")
        self.assertFalse(self.db.exists())

    def test_backup_failure_leaves_old_version_and_rows(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")

        # 备份目录位置被一个普通文件占住：建备份失败，不能开始升级。
        (self.data / "backups").write_text("not a directory", encoding="utf-8")
        self.write_migration(2, "qty", ADD_QTY_SQL)

        result = self.store.prepare()
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "BACKUP_FAILED")
        self.assertEqual([row[0] for row in self.versions()], [1])
        self.assertEqual(self.item_names(), ["keep-me"])
        self.assertNotIn("qty", self.item_columns())

        # 修好备份目录后可以继续升级。
        (self.data / "backups").unlink()
        fixed = self.store.prepare()
        self.assertEqual(fixed["state"], "ready")
        self.assertEqual(fixed["applied"], [2])
        self.assertIsNotNone(fixed["backup_id"])
        self.assertEqual(self.item_names(), ["keep-me"])

    def test_second_ddl_failure_rolls_back_whole_batch(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")
        self.write_migration(
            2,
            "broken",
            "CREATE TABLE extra (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE extra (id INTEGER PRIMARY KEY);\n",
        )

        first = self.store.prepare()
        self.assertEqual(first["state"], "error")
        self.assertEqual(first["error"], "MIGRATION_FAILED")
        self.assertEqual([row[0] for row in self.versions()], [1])
        self.assertNotIn("extra", self.table_names())
        self.assertEqual(self.item_names(), ["keep-me"])

        second = self.store.prepare()
        self.assertEqual(second["state"], "error")
        self.assertEqual(second["error"], "MIGRATION_FAILED")
        self.assertEqual([row[0] for row in self.versions()], [1])

        self.write_migration(
            2, "broken", "CREATE TABLE extra (id INTEGER PRIMARY KEY);\n"
        )
        fixed = self.store.prepare()
        self.assertEqual(fixed["state"], "ready")
        self.assertEqual(fixed["applied"], [2])
        self.assertIn("extra", self.table_names())
        self.assertEqual(self.item_names(), ["keep-me"])

    def test_post_commit_check_failure_isolates_and_restores_backup(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")
        self.write_migration(2, "qty", ADD_QTY_SQL)

        with mock.patch.object(
            workspace_store.WorkspaceStore,
            "_validate_after_commit",
            side_effect=workspace_store.StoreError("DB_INTEGRITY_FAILED", "injected"),
        ):
            result = self.store.prepare()

        self.assertEqual(result["state"], "restored")
        self.assertEqual(result["error"], "POST_COMMIT_CHECK_FAILED")
        self.assertTrue(result["writable"])
        self.assertTrue(result["backup_id"])
        self.assertEqual([row[0] for row in self.versions()], [1])
        self.assertEqual(self.item_names(), ["keep-me"])
        self.assertNotIn("qty", self.item_columns())
        isolated = list(self.data.glob("workspace.sqlite3.failed-*"))
        self.assertEqual(len(isolated), 1)

        again = self.store.prepare()
        self.assertEqual(again["state"], "ready")
        self.assertEqual(again["applied"], [2])
        self.assertEqual(self.item_names(), ["keep-me"])

    def test_corrupt_backup_restore_is_refused_without_touching_db(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")
        self.write_migration(2, "qty", ADD_QTY_SQL)
        upgraded = self.store.prepare()
        self.assertEqual(upgraded["state"], "ready")
        backup_id = upgraded["backup_id"]
        self.assertTrue(backup_id)

        backup = self.data / "backups" / f"{backup_id}.sqlite3"
        before = self.db.read_bytes()
        with open(backup, "ab") as handle:
            handle.write(b"corrupt")

        result = self.store.restore(backup_id, force=True)
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "BACKUP_CORRUPT")
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual([row[0] for row in self.versions()], [1, 2])

    def test_fake_config_and_credentials_never_enter_db_or_backup(self):
        sentinel = "SENTINEL-YS08-7f4c1d"
        self.write_migration(1, "init", INIT_SQL)
        (self.data / "config.yaml").write_text(
            f"email: {sentinel.lower()}@example.com\n", encoding="utf-8"
        )
        (self.data / "secrets.dat").write_bytes(f"key={sentinel}".encode("utf-8"))
        profiles = self.data / "profiles"
        profiles.mkdir()
        (profiles / "Cookies").write_text(
            f"cookie={sentinel}", encoding="utf-8"
        )
        (self.data / "resume.pdf").write_bytes(
            f"resume={sentinel}".encode("utf-8")
        )

        self.assertEqual(self.store.prepare()["state"], "ready")
        self.write_migration(2, "qty", ADD_QTY_SQL)
        upgraded = self.store.prepare()
        self.assertEqual(upgraded["state"], "ready")

        needle = sentinel.encode("utf-8")
        self.assertNotIn(needle, self.db.read_bytes())
        backups = list((self.data / "backups").glob("*.sqlite3"))
        self.assertEqual(len(backups), 1)
        for path in backups:
            self.assertNotIn(needle, path.read_bytes())
        self.assertEqual(self.item_names(), [])

    def test_existing_business_table_without_versions_is_untracked(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("CREATE TABLE legacy_jobs (id INTEGER PRIMARY KEY)")
            connection.commit()
        self.write_migration(1, "init", INIT_SQL)

        result = self.store.prepare()
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "UNTRACKED_SCHEMA")
        tables = self.table_names()
        self.assertIn("legacy_jobs", tables)
        self.assertNotIn("schema_migrations", tables)
        self.assertNotIn("items", tables)

    def test_changed_migration_checksum_stops_before_upgrade(self):
        self.basic_migrations()
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.write_migration(1, "init", INIT_SQL + "\n-- changed\n")

        result = self.store.prepare()
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "CHECKSUM_MISMATCH")
        self.assertEqual([row[0] for row in self.versions()], [1, 2])
        self.assertEqual(self.table_names(), {"schema_migrations", "items"})

    def test_unknown_recorded_version_stops(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, checksum, applied_at) "
                "VALUES (99, ?, ?)",
                ("0" * 64, int(time.time())),
            )
            connection.commit()

        result = self.store.prepare()
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["error"], "UNKNOWN_VERSION")
        self.assertIn(99, [row[0] for row in self.versions()])

    def test_restore_rejects_newer_db_unless_forced(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")
        self.write_migration(2, "qty", ADD_QTY_SQL)
        upgraded = self.store.prepare()
        backup_id = upgraded["backup_id"]
        self.assertTrue(backup_id)

        refused = self.store.restore(backup_id)
        self.assertEqual(refused["state"], "error")
        self.assertEqual(refused["error"], "RESTORE_REQUIRES_FORCE")
        self.assertEqual([row[0] for row in self.versions()], [1, 2])

        restored = self.store.restore(backup_id, force=True)
        self.assertEqual(restored["state"], "restored")
        self.assertEqual([row[0] for row in self.versions()], [1])
        self.assertEqual(self.item_names(), ["keep-me"])
        self.assertNotIn("qty", self.item_columns())

    def test_restore_rejects_business_write_after_backup(self):
        self.write_migration(1, "init", INIT_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("keep-me")
        self.write_migration(2, "qty", ADD_QTY_SQL)
        self.assertEqual(self.store.prepare()["state"], "ready")
        self.insert_item("later")
        self.write_migration(3, "extra", "CREATE TABLE extra (id INTEGER PRIMARY KEY);")
        upgraded = self.store.prepare()
        self.assertEqual(upgraded["state"], "ready")
        backup_id = upgraded["backup_id"]
        self.assertTrue(backup_id)

        # 快照 v2 不含 v3；强制回到 v2 后，再写一条业务行。
        self.assertEqual(
            self.store.restore(backup_id, force=True)["state"], "restored"
        )
        self.assertEqual(self.item_names(), ["keep-me", "later"])
        self.insert_item("after-backup")

        refused = self.store.restore(backup_id)
        self.assertEqual(refused["state"], "error")
        self.assertEqual(refused["error"], "RESTORE_REQUIRES_FORCE")
        self.assertEqual(self.item_names(), ["keep-me", "later", "after-backup"])

        forced = self.store.restore(backup_id, force=True)
        self.assertEqual(forced["state"], "restored")
        self.assertEqual(self.item_names(), ["keep-me", "later"])

    def test_cli_prepare_and_status(self):
        script = ROOT / "scripts" / "check_ys08.py"
        env = self.subprocess_env()

        prepared = subprocess.run(
            [sys.executable, str(script), "prepare"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        payload = json.loads(prepared.stdout)
        self.assertEqual(payload["state"], "ready")
        # 发行包迁移清单会随工单增长（如 0002 goals），这里断言「全部已应用」
        # 而不是写死 [1]。
        packaged = workspace_store.load_migrations(ROOT / "src" / "storage" / "migrations")
        self.assertEqual(payload["applied"], [migration.version for migration in packaged])

        status = subprocess.run(
            [sys.executable, str(script), "status"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["state"], "ready")

    def test_cli_restore_roundtrip(self):
        self.write_migration(1, "init", INIT_SQL)
        first = self.run_cli("prepare")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)["applied"], [1])

        self.insert_item("keep-me")
        self.write_migration(2, "qty", ADD_QTY_SQL)
        second = self.run_cli("prepare")
        self.assertEqual(second.returncode, 0, second.stderr)
        upgraded = json.loads(second.stdout)
        self.assertEqual(upgraded["applied"], [2])
        backup_id = upgraded["backup_id"]
        self.assertTrue(backup_id)

        refused = self.run_cli("restore", backup_id)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stdout)["error"], "RESTORE_REQUIRES_FORCE")

        restored = self.run_cli("restore", backup_id, "--force")
        self.assertEqual(restored.returncode, 0, restored.stderr)
        payload = json.loads(restored.stdout)
        self.assertEqual(payload["state"], "restored")
        self.assertEqual([row[0] for row in self.versions()], [1])
        self.assertEqual(self.item_names(), ["keep-me"])
        self.assertNotIn("qty", self.item_columns())


if __name__ == "__main__":
    unittest.main()
