"""YS-11 A 切片：任务底座、步骤检查点、暂停/恢复与重启扫描。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实的 ``0001`` / ``0002`` / ``0004`` 脚本，不碰用户真实工作台库。
时间用假时钟，平台名用 ``p1`` / ``p2``，不联网、不启动浏览器。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from src.occupancy import Occupancy
from src.storage.workspace_store import WorkspaceStore, load_migrations
from src.task_service import TaskError, TaskService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class FakeClock:
    """每次读都前进一步，保证 updated_at 可断言且不依赖真实时间。"""

    def __init__(self, now: int = 1_800_000_000):
        self.now = now

    def __call__(self) -> int:
        self.now += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


def task_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "t1",
        "goal_id": "g1",
        "goal_version": 3,
        "platform": "p1",
        "owner": "assistant",
        "steps": [
            {"kind": "safe", "op": "collect"},
            {"kind": "safe", "op": "screen"},
        ],
    }
    body.update(overrides)
    return body


class TaskServiceTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r4-tasks-"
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
        self.occupancy = Occupancy()
        self.service = TaskService(self.occupancy, clock=self.clock)

    def db(self):
        return closing(sqlite3.connect(str(self.data / "workspace.sqlite3")))

    def rows(self, sql: str, params: tuple = ()):
        with self.db() as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()

    def test_start_creates_running_task_with_ordered_steps(self):
        snapshot = self.service.start(task_body())

        self.assertEqual(snapshot["id"], "t1")
        self.assertEqual(snapshot["rev"], 0)
        self.assertEqual(snapshot["state"], "running")
        self.assertEqual(snapshot["completed"], [])
        self.assertEqual(snapshot["next"], 1)
        self.assertIsInstance(snapshot["updated_at"], int)

        tasks = self.rows("SELECT * FROM tasks")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["owner"], "assistant")
        self.assertEqual(tasks[0]["goal_version"], 3)

        steps = self.rows("SELECT * FROM task_steps ORDER BY seq")
        self.assertEqual([row["seq"] for row in steps], [1, 2])
        self.assertEqual([row["action"] for row in steps], ["collect", "screen"])
        self.assertEqual([row["state"] for row in steps], ["running", "pending"])
        self.assertEqual([row["attempts"] for row in steps], [1, 0])

        versions = self.rows("SELECT version FROM schema_migrations ORDER BY version")
        expected = sorted(m.version for m in load_migrations())
        self.assertEqual([row["version"] for row in versions], expected)
        indexes = self.rows(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'one_running_step'"
        )
        self.assertEqual(len(indexes), 1)

    def test_same_id_same_input_is_idempotent(self):
        first = self.service.start(task_body())
        self.clock.advance(60)
        second = self.service.start(task_body())

        self.assertEqual(first, second)
        self.assertEqual(len(self.rows("SELECT id FROM tasks")), 1)
        self.assertEqual(len(self.rows("SELECT seq FROM task_steps")), 2)

    def test_same_id_different_input_is_input_changed(self):
        self.service.start(task_body())
        changed_steps = task_body(steps=[{"action": "collect"}])
        with self.assertRaises(TaskError) as caught:
            self.service.start(changed_steps)
        self.assertEqual(caught.exception.code, "INPUT_CHANGED")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.extra["current_rev"], 0)

        with self.assertRaises(TaskError) as caught:
            self.service.start(task_body(platform="p2"))
        self.assertEqual(caught.exception.code, "INPUT_CHANGED")
        self.assertEqual(len(self.rows("SELECT id FROM tasks")), 1)

    def test_same_platform_conflicts_but_other_platform_is_parallel(self):
        self.service.start(task_body())
        with self.assertRaises(TaskError) as caught:
            self.service.start(task_body(id="t2"))
        self.assertEqual(caught.exception.code, "PLATFORM_BUSY")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.extra["holder"]["task_id"], "t1")

        other = self.service.start(task_body(id="t3", platform="p2"))
        self.assertEqual(other["state"], "running")
        self.assertEqual(self.occupancy.holder("p1")["task_id"], "t1")
        self.assertEqual(self.occupancy.holder("p2")["task_id"], "t3")

    def test_pause_persists_before_return_and_blocks_next_step(self):
        self.service.start(task_body())
        paused = self.service.pause("t1", 0)
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["rev"], 1)

        # 返回时暂停标记已经在库里，而不是只改了内存。
        row = self.rows("SELECT state, rev FROM tasks WHERE id = 't1'")[0]
        self.assertEqual((row["state"], row["rev"]), ("paused", 1))

        with self.assertRaises(TaskError) as caught:
            self.service.advance("t1", 1)
        self.assertEqual(caught.exception.code, "TASK_NOT_RUNNING")
        self.assertEqual(caught.exception.status_code, 409)

        after = self.service.snapshot("t1")
        self.assertEqual(after["rev"], 1)
        self.assertEqual(after["next"], 1)
        self.assertEqual(after["completed"], [])
        self.assertIsNone(self.occupancy.holder("p1"))

    def test_pause_with_stale_rev_is_rejected_without_writing(self):
        self.service.start(task_body())
        with self.assertRaises(TaskError) as caught:
            self.service.pause("t1", 5)
        self.assertEqual(caught.exception.code, "REV_CONFLICT")
        self.assertEqual(caught.exception.extra["current_rev"], 0)
        self.assertEqual(self.service.snapshot("t1")["state"], "running")
        self.assertEqual(self.occupancy.holder("p1")["task_id"], "t1")

    def test_resume_rechecks_rev_and_platform_occupancy(self):
        self.service.start(task_body())
        self.service.pause("t1", 0)          # rev -> 1, paused
        self.service.start(task_body(id="t2"))  # 占用空出来的 p1

        with self.assertRaises(TaskError) as caught:
            self.service.resume("t1", 1)
        self.assertEqual(caught.exception.code, "PLATFORM_BUSY")
        self.assertEqual(self.service.snapshot("t1")["state"], "paused")

        self.service.finish("t2")
        with self.assertRaises(TaskError) as caught:
            self.service.resume("t1", 0)
        self.assertEqual(caught.exception.code, "REV_CONFLICT")

        resumed = self.service.resume("t1", 1)
        self.assertEqual(resumed["state"], "running")
        self.assertEqual(resumed["rev"], 2)
        self.assertEqual(self.occupancy.holder("p1")["task_id"], "t1")

    def test_restart_scan_sees_paused_task_but_does_not_continue(self):
        self.service.start(task_body())
        self.service.pause("t1", 0)

        # 模拟重开进程：内存占用是空的，服务实例也是新的。
        restarted_occupancy = Occupancy()
        restarted = TaskService(restarted_occupancy, clock=FakeClock())

        scanned = restarted.scan()
        self.assertEqual([item["id"] for item in scanned], ["t1"])
        self.assertEqual(scanned[0]["state"], "paused")
        self.assertEqual(scanned[0]["rev"], 1)
        self.assertEqual(scanned[0]["next"], 1)
        self.assertIsNone(restarted_occupancy.holder("p1"))

        with self.assertRaises(TaskError):
            restarted.advance("t1", 1)
        self.assertEqual(restarted.snapshot("t1")["rev"], 1)

    def test_advance_completes_steps_and_releases_occupancy(self):
        self.service.start(task_body())
        first = self.service.advance("t1", 0)
        self.assertEqual(first["state"], "running")
        self.assertEqual(first["completed"], [1])
        self.assertEqual(first["next"], 2)
        self.assertEqual(first["rev"], 1)
        self.assertEqual(self.occupancy.holder("p1")["task_id"], "t1")

        done = self.service.advance("t1", 1)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["completed"], [1, 2])
        self.assertIsNone(done["next"])
        self.assertEqual(done["rev"], 2)
        self.assertIsNone(self.occupancy.holder("p1"))

        steps = self.rows("SELECT state FROM task_steps ORDER BY seq")
        self.assertEqual([row["state"] for row in steps], ["done", "done"])

    def test_finish_failed_releases_occupancy_and_allows_retry(self):
        self.service.start(task_body())
        failed = self.service.finish("t1", "failed")
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["rev"], 1)
        self.assertIsNone(self.occupancy.holder("p1"))
        self.assertEqual(
            self.rows("SELECT state FROM task_steps WHERE seq = 1")[0]["state"],
            "failed",
        )

        retry = self.service.start(task_body(id="t2"))
        self.assertEqual(retry["state"], "running")

    def test_unique_index_rejects_second_running_step(self):
        self.service.start(task_body())
        with self.db() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE task_steps SET state = 'running' "
                    "WHERE task_id = 't1' AND seq = 2"
                )

    def test_invalid_input_is_rejected(self):
        with self.assertRaises(TaskError) as caught:
            self.service.start({"id": "t1", "platform": "p1", "steps": []})
        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        with self.assertRaises(TaskError) as caught:
            self.service.start(task_body(owner="assistant", goal_id=None,
                                         goal_version=None))
        self.assertEqual(caught.exception.code, "INVALID_FIELD")


class TasksApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r4-tasks-api-"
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

        self.occupancy = Occupancy()
        original = server_app._task_service
        server_app._task_service = TaskService(self.occupancy, clock=FakeClock())
        self.addCleanup(setattr, server_app, "_task_service", original)
        self.client = TestClient(server_app.app)

    def create(self, body: dict[str, Any]):
        return self.client.post("/api/tasks", json=body)

    def test_api_lifecycle_and_conflicts(self):
        created = self.create(task_body())
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["task"]["state"], "running")

        again = self.create(task_body())
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["task"], created.json()["task"])

        changed = self.create(task_body(steps=[{"action": "collect"}]))
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(changed.json()["code"], "INPUT_CHANGED")

        listed = self.client.get("/api/tasks")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([t["id"] for t in listed.json()["tasks"]], ["t1"])

        single = self.client.get("/api/tasks/t1")
        self.assertEqual(single.status_code, 200, single.text)
        self.assertEqual(single.json()["task"]["next"], 1)

        paused = self.client.post("/api/tasks/t1/pause", json={"rev": 0})
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json()["task"]["state"], "paused")

        stale = self.client.post("/api/tasks/t1/resume", json={"rev": 0})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "REV_CONFLICT")

        resumed = self.client.post("/api/tasks/t1/resume", json={"rev": 1})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["task"]["state"], "running")
        self.assertEqual(resumed.json()["task"]["rev"], 2)

        missing = self.client.get("/api/tasks/nope")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["code"], "NOT_FOUND")

    def test_api_rejects_missing_rev(self):
        self.create(task_body())
        response = self.client.post("/api/tasks/t1/pause", json={})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["code"], "INVALID_FIELD")

    def test_api_start_conflict_and_other_platform(self):
        self.create(task_body())
        conflict = self.create(task_body(id="t2"))
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "PLATFORM_BUSY")

        other = self.create(task_body(id="t3", platform="p2", owner="manual",
                                      goal_id=None, goal_version=None))
        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(other.json()["task"]["state"], "running")


class MigrationUpgradeTest(unittest.TestCase):
    """已有 0001/0002 的库升级到 0004：保留原数据，只追加任务表。"""

    def test_old_database_upgrades_to_tasks(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r4-upgrade-"
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data = root / "data"
        (data / "migrations").mkdir(parents=True)
        source = Path(__file__).resolve().parents[1] / "src" / "storage" / "migrations"
        for name in ("0001_workspace_baseline.sql", "0002_goals.sql"):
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

            # 换成发行包完整清单再 prepare 一次，走的才是升级分支。
            second = WorkspaceStore().prepare()
            self.assertEqual(second["state"], "ready", second)
            # 断言跟随发行包清单，避免并行落地的新迁移（0003/0005/0008…）撞车。
            expected_applied = [
                migration.version
                for migration in load_migrations()
                if migration.version >= 3
            ]
            self.assertEqual(second["applied"], expected_applied, second)

            with closing(sqlite3.connect(str(data / "workspace.sqlite3"))) as connection:
                tables = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                versions = [
                    row[0] for row in connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ]
        self.assertIn("tasks", tables)
        self.assertIn("task_steps", tables)
        self.assertEqual(
            versions, [migration.version for migration in load_migrations()]
        )
