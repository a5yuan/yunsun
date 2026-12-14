"""YS-13 A 切片：多目标调度、整点配额、空闲让渡与手动接管。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实脚本，不联网、不启动浏览器、不真实发送。时间用假时钟，平台名
用 ``p1`` / ``p2``，任务与目标都是临时库里的假数据。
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
from src.occupancy import Occupancy
from src.scheduler import Scheduler
from src.storage.workspace_store import WorkspaceStore, load_migrations
from src.task_service import TaskError, TaskService

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
T0 = 1_800_000_000  # 整点：1_800_000_000 % 3600 == 0


class FakeClock:
    """每次读都前进一步；与 YS-11 / YS-12 测试同口径。"""

    def __init__(self, now: int = T0):
        self.now = now

    def __call__(self) -> int:
        self.now += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class SchedulerFixture(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r6-scheduler-"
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

        result = WorkspaceStore().prepare()
        self.assertEqual(result["state"], "ready", result)
        self.clock = FakeClock()
        self.occupancy = Occupancy()
        self.tasks = TaskService(self.occupancy, clock=self.clock)
        self.scheduler = Scheduler(self.occupancy, clock=self.clock)

    def db(self):
        return closing(sqlite3.connect(str(self.data / "workspace.sqlite3")))

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.db() as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, params).fetchall()

    def seed_goal(
        self,
        goal_id: str,
        *,
        priority: int,
        quota: int,
        platform: str = "p1",
        status: str = "active",
        version: int = 1,
    ) -> None:
        with self.db() as connection:
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, city, query, work_mode, resume_path, "
                "hard_conditions, status, version, created_at, updated_at"
                ") VALUES(?, ?, ?, NULL, NULL, NULL, NULL, '{}', ?, ?, ?, ?)",
                (goal_id, goal_id, platform, status, version, T0, T0),
            )
            connection.execute(
                "INSERT INTO goal_dispatch_policy("
                "goal_id, priority, quota_per_window, last_dispatch_at, updated_at"
                ") VALUES(?, ?, ?, NULL, ?)",
                (goal_id, priority, quota, T0),
            )
            connection.commit()

    def seed_task(
        self,
        task_id: str,
        goal_id: str,
        platform: str,
        *,
        steps: int = 1,
        state: str = "queued",
        owner: str = "assistant",
        goal_version: int | None = 1,
        rev: int = 0,
    ) -> None:
        with self.db() as connection:
            connection.execute(
                "INSERT INTO tasks("
                "id, goal_id, goal_version, platform, owner, state, rev, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    goal_id if owner == "assistant" else None,
                    goal_version if owner == "assistant" else None,
                    platform,
                    owner,
                    state,
                    rev,
                    T0,
                    T0,
                ),
            )
            for seq in range(1, steps + 1):
                connection.execute(
                    "INSERT INTO task_steps("
                    "task_id, seq, action, state, attempts, updated_at"
                    ") VALUES(?, ?, ?, 'pending', 0, ?)",
                    (task_id, seq, f"step{seq}", T0),
                )
            connection.commit()


class PriorityAndQuotaTest(SchedulerFixture):
    def test_priority_borrow_and_next_window(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_goal("g2", priority=3, quota=2, platform="p2")
        self.seed_task("t1", "g1", "p1")
        for index, platform in enumerate(("p2", "p3", "p4", "p5"), start=2):
            self.seed_task(f"t{index}", "g2", platform)

        result = self.scheduler.wake(now=T0)

        self.assertEqual(
            [item["task_id"] for item in result["dispatched"]],
            ["t1", "t2", "t3", "t4"],
        )
        self.assertEqual(result["dispatched"][0]["reason"], "own_quota")
        self.assertEqual(result["dispatched"][3]["reason"], "borrow_idle")
        self.assertEqual(result["dispatched"][3]["charged_to"], "g1")
        self.assertEqual(
            [(item["task_id"], item["reason"]) for item in result["waiting"]],
            [("t5", "quota_exhausted")],
        )

        charges = {
            row["goal_id"]: (row["used"], row["borrowed"])
            for row in self.rows(
                "SELECT goal_id, used, borrowed FROM dispatch_charges "
                "WHERE window_start = ?",
                (T0,),
            )
        }
        self.assertEqual(charges, {"g1": (2, 0), "g2": (2, 1)})
        queue = {
            row["task_id"]: (row["state"], row["charged_to"])
            for row in self.rows(
                "SELECT task_id, state, charged_to FROM dispatch_queue"
            )
        }
        self.assertEqual(queue["t1"], ("dispatched", "g1"))
        self.assertEqual(queue["t4"], ("dispatched", "g1"))
        self.assertEqual(queue["t5"], ("queued", None))

        # 第四步等到下一整点：新窗口账本从零开始。
        later = self.scheduler.wake(now=T0 + 3600)
        self.assertEqual(
            [item["task_id"] for item in later["dispatched"]], ["t5"]
        )
        self.assertEqual(later["dispatched"][0]["reason"], "own_quota")
        self.assertEqual(later["window_start"], T0 + 3600)

    def test_same_platform_serial_cross_platform_parallel(self):
        self.seed_goal("g1", priority=9, quota=4, platform="p1")
        self.seed_goal("g2", priority=3, quota=4, platform="p2")
        self.seed_task("t1", "g1", "p1")
        self.seed_task("t2", "g1", "p1")
        self.seed_task("t3", "g2", "p2")

        result = self.scheduler.wake(now=T0)

        self.assertEqual(
            [item["task_id"] for item in result["dispatched"]], ["t1", "t3"]
        )
        self.assertEqual(
            [(item["task_id"], item["reason"]) for item in result["waiting"]],
            [("t2", "platform_busy")],
        )
        self.assertEqual(self.occupancy.holder("p1")["task_id"], "t1")
        self.assertEqual(self.occupancy.holder("p2")["task_id"], "t3")

    def test_paused_goal_and_global_pause_block_dispatch(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_goal("g2", priority=3, quota=2, platform="p2", status="paused")
        self.seed_task("t1", "g1", "p1")
        self.seed_task("t2", "g2", "p2")

        first = self.scheduler.wake(now=T0)
        self.assertEqual(
            [item["task_id"] for item in first["dispatched"]], ["t1"]
        )
        self.assertEqual(
            [(item["task_id"], item["reason"]) for item in first["waiting"]],
            [("t2", "goal_paused")],
        )

        self.tasks.finish("t1")
        with self.db() as connection:
            connection.execute(
                "UPDATE dispatch_control SET paused = 1, updated_at = ? "
                "WHERE scope = 'global'",
                (T0,),
            )
            connection.commit()
        self.seed_task("t3", "g1", "p1")
        second = self.scheduler.wake(now=T0 + 1)
        self.assertEqual(second["dispatched"], [])
        self.assertTrue(second["paused"])
        self.assertEqual(
            [(item["task_id"], item["reason"]) for item in second["waiting"]],
            [("t2", "paused_global"), ("t3", "paused_global")],
        )

        with self.db() as connection:
            connection.execute("DELETE FROM dispatch_control")
            connection.commit()
        third = self.scheduler.wake(now=T0 + 2)
        self.assertEqual(third["dispatched"], [])
        self.assertEqual(third["reason"], "paused_global")

    def test_missing_policy_and_goal_version_change_wait(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        with self.db() as connection:
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES('g2', 'g2', 'p2', '{}', 'active', 1, ?, ?)",
                (T0, T0),
            )
            connection.commit()
        self.seed_task("t1", "g1", "p1")
        self.seed_task("t2", "g1", "p1", goal_version=2)
        self.seed_task("t3", "g2", "p2")

        result = self.scheduler.wake(now=T0)

        self.assertEqual(
            [item["task_id"] for item in result["dispatched"]], ["t1"]
        )
        waiting = {item["task_id"]: item["reason"] for item in result["waiting"]}
        self.assertEqual(waiting["t2"], "goal_version_changed")
        self.assertEqual(waiting["t3"], "policy_missing")


class ConcurrencyAndRestartTest(SchedulerFixture):
    def test_enqueue_is_idempotent_per_task(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_task("t1", "g1", "p1")

        first = self.scheduler.enqueue("t1", now=T0)
        second = self.scheduler.enqueue("t1", now=T0 + 1)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["state"], "queued")
        self.assertEqual(len(self.rows("SELECT id FROM dispatch_queue")), 1)

        self.scheduler.wake(now=T0 + 2)
        self.assertEqual(len(self.rows("SELECT id FROM dispatch_queue")), 1)

    def test_concurrent_wake_dispatches_exactly_once(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_task("t1", "g1", "p1")

        barrier = threading.Barrier(2)
        results: list[dict[str, Any]] = []
        lock = threading.Lock()

        def worker() -> None:
            scheduler = Scheduler(self.occupancy, clock=FakeClock(T0))
            barrier.wait()
            payload = scheduler.wake(now=T0)
            with lock:
                results.append(payload)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(
            sum(len(payload["dispatched"]) for payload in results), 1
        )
        task = self.rows("SELECT state, rev FROM tasks WHERE id = 't1'")[0]
        self.assertEqual((task["state"], task["rev"]), ("running", 1))
        step = self.rows(
            "SELECT state, attempts FROM task_steps WHERE task_id = 't1'"
        )[0]
        self.assertEqual((step["state"], step["attempts"]), ("running", 1))

    def test_restart_does_not_redispatch(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_task("t1", "g1", "p1")

        first = self.scheduler.wake(now=T0)
        self.assertEqual(
            [item["task_id"] for item in first["dispatched"]], ["t1"]
        )
        restarted = Scheduler(Occupancy(), clock=FakeClock(T0 + 1))
        second = restarted.wake(now=T0 + 1)

        self.assertEqual(second["dispatched"], [])
        task = self.rows("SELECT state, rev FROM tasks WHERE id = 't1'")[0]
        self.assertEqual((task["state"], task["rev"]), ("running", 1))
        step = self.rows(
            "SELECT attempts FROM task_steps WHERE task_id = 't1'"
        )[0]
        self.assertEqual(step["attempts"], 1)


class TakeoverTest(SchedulerFixture):
    def test_takeover_stops_dispatch_invalidates_approval_and_is_idempotent(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_goal("g2", priority=3, quota=2, platform="p2")
        self.seed_task("t1", "g1", "p1", steps=2)
        self.seed_task("t2", "g2", "p2")
        self.scheduler.enqueue("t1", now=T0)
        with self.db() as connection:
            connection.execute(
                "INSERT INTO approvals("
                "id, task_id, seq, draft_rev, op_json, digest, status, "
                "expires_at, decided_at, decided_by, consumed_at, created_at"
                ") VALUES('a1', 't1', 1, 0, '{}', ?, 'pending', ?, NULL, NULL, "
                "NULL, ?)",
                ("a" * 64, T0 + 900, T0),
            )
            connection.commit()

        taken = self.tasks.takeover("t1", 0)

        self.assertEqual(taken["owner"], "manual")
        self.assertEqual(taken["state"], "draining")
        self.assertTrue(taken["draining"])
        self.assertEqual(taken["rev"], 1)
        self.assertEqual(
            self.rows("SELECT id FROM dispatch_queue WHERE task_id = 't1'"), []
        )
        self.assertEqual(
            self.rows("SELECT status FROM approvals WHERE id = 'a1'")[0][
                "status"
            ],
            "invalid",
        )
        self.assertEqual(
            [row["action"] for row in self.rows(
                "SELECT action FROM audit_events WHERE subject = 't1'"
            )],
            ["task.takeover"],
        )

        again = self.tasks.takeover("t1", 0)
        self.assertEqual(again["rev"], 1)
        self.assertEqual(again["state"], "draining")

        result = self.scheduler.wake(now=T0 + 1)
        self.assertEqual(
            [item["task_id"] for item in result["dispatched"]], ["t2"]
        )
        self.assertEqual(len(self.rows("SELECT id FROM tasks")), 2)
        self.assertEqual(
            self.rows("SELECT state FROM tasks WHERE id = 't1'")[0]["state"],
            "draining",
        )

        with self.assertRaises(TaskError) as caught:
            self.tasks.takeover("t2", 0)
        self.assertEqual(caught.exception.code, "REV_CONFLICT")
        self.assertEqual(caught.exception.status_code, 409)

    def test_takeover_rejects_manual_and_missing_tasks(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_task("m1", "", "p1", owner="manual", goal_version=None,
                       state="running")

        with self.assertRaises(TaskError) as caught:
            self.tasks.takeover("m1", 0)
        self.assertEqual(caught.exception.code, "NOT_ASSISTANT_TASK")
        with self.assertRaises(TaskError) as caught:
            self.tasks.takeover("nope", 0)
        self.assertEqual(caught.exception.code, "NOT_FOUND")


class SchedulerApiTest(SchedulerFixture):
    def setUp(self):
        super().setUp()
        original_scheduler = server_app._scheduler
        original_tasks = server_app._task_service
        server_app._scheduler = self.scheduler
        server_app._task_service = self.tasks
        self.addCleanup(setattr, server_app, "_scheduler", original_scheduler)
        self.addCleanup(setattr, server_app, "_task_service", original_tasks)
        self.client = TestClient(server_app.app)

    def test_wake_queue_policy_and_takeover_routes(self):
        self.seed_goal("g1", priority=9, quota=2, platform="p1")
        self.seed_task("t1", "g1", "p1")

        woken = self.client.post("/api/scheduler/wake", json={"now": T0})
        self.assertEqual(woken.status_code, 200, woken.text)
        self.assertEqual(woken.json()["dispatched"][0]["task_id"], "t1")

        queued = self.client.get("/api/scheduler/queue")
        self.assertEqual(queued.status_code, 200, queued.text)
        body = queued.json()
        self.assertEqual(body["queue"][0]["task_id"], "t1")
        self.assertEqual(body["queue"][0]["task_state"], "running")
        self.assertEqual(body["policies"][0]["used"], 1)

        updated = self.client.patch(
            "/api/scheduler/policies/g1",
            json={"priority": 5, "quota_per_window": 3},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["policy"]["priority"], 5)
        self.assertEqual(updated.json()["policy"]["quota_per_window"], 3)

        invalid = self.client.patch(
            "/api/scheduler/policies/g1", json={"priority": 12}
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(invalid.json()["code"], "INVALID_FIELD")

        taken = self.client.post("/api/tasks/t1/takeover", json={"rev": 1})
        self.assertEqual(taken.status_code, 200, taken.text)
        self.assertEqual(taken.json()["task"]["owner"], "manual")
        self.assertEqual(taken.json()["task"]["state"], "draining")
        self.assertTrue(taken.json()["task"]["draining"])

        again = self.client.post("/api/tasks/t1/takeover", json={"rev": 1})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["task"]["rev"], 2)


class SchedulerMigrationTest(unittest.TestCase):
    def test_fresh_database_has_scheduler_tables_and_draining_state(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r6-migration-"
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

        versions = [migration.version for migration in load_migrations()]
        self.assertIn(9, versions)
        with closing(
            sqlite3.connect(str(root / "data" / "workspace.sqlite3"))
        ) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES('g1', 'g1', 'p1', '{}', 'active', 1, 1, 1)"
            )
            connection.execute(
                "INSERT INTO tasks("
                "id, goal_id, goal_version, platform, owner, state, rev, "
                "created_at, updated_at"
                ") VALUES('t1', 'g1', 1, 'p1', 'assistant', 'queued', 0, 1, 1)"
            )
            connection.execute(
                "UPDATE tasks SET state = 'draining' WHERE id = 't1'"
            )
            connection.commit()
            state = connection.execute(
                "SELECT state FROM tasks WHERE id = 't1'"
            ).fetchone()[0]
        self.assertTrue(
            {"goal_dispatch_policy", "dispatch_queue", "dispatch_charges"}.issubset(
                tables
            )
        )
        self.assertEqual(state, "draining")

    def test_upgrade_preserves_tasks_steps_and_approvals(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r6-upgrade-"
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
            "0005_approvals.sql",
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

            with closing(
                sqlite3.connect(str(data / "workspace.sqlite3"))
            ) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute(
                    "INSERT INTO goals("
                    "id, title, platform, hard_conditions, status, version, "
                    "created_at, updated_at"
                    ") VALUES('g1', 'g1', 'p1', '{}', 'active', 1, 1, 1)"
                )
                connection.execute(
                    "INSERT INTO tasks("
                    "id, goal_id, goal_version, platform, owner, state, rev, "
                    "created_at, updated_at"
                    ") VALUES('t1', 'g1', 1, 'p1', 'assistant', 'running', 0, 1, 1)"
                )
                connection.execute(
                    "INSERT INTO task_steps("
                    "task_id, seq, action, state, attempts, updated_at"
                    ") VALUES('t1', 1, 'step1', 'running', 1, 1)"
                )
                connection.execute(
                    "INSERT INTO approvals("
                    "id, task_id, seq, draft_rev, op_json, digest, status, "
                    "expires_at, decided_at, decided_by, consumed_at, created_at"
                    ") VALUES('a1', 't1', 1, 0, '{}', ?, 'pending', 100, "
                    "NULL, NULL, NULL, 1)",
                    ("b" * 64,),
                )
                connection.commit()

            second = WorkspaceStore().prepare()
            self.assertEqual(second["state"], "ready", second)
            self.assertIn(9, second["applied"], second)

            with closing(
                sqlite3.connect(str(data / "workspace.sqlite3"))
            ) as connection:
                task = connection.execute(
                    "SELECT owner, state, rev FROM tasks WHERE id = 't1'"
                ).fetchone()
                step = connection.execute(
                    "SELECT action, state, attempts FROM task_steps "
                    "WHERE task_id = 't1'"
                ).fetchone()
                approval = connection.execute(
                    "SELECT status FROM approvals WHERE id = 'a1'"
                ).fetchone()
                connection.execute(
                    "UPDATE tasks SET state = 'draining' WHERE id = 't1'"
                )
                connection.commit()
        self.assertEqual(task, ("assistant", "running", 0))
        self.assertEqual(step, ("step1", "running", 1))
        self.assertEqual(approval, ("pending",))


if __name__ == "__main__":
    unittest.main()
