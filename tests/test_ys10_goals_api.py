"""YS-10：目标接口的创建、硬条件确认、版本快照、暂停与重启保留。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实的 ``0001`` / ``0002`` 脚本，不碰用户真实工作台库。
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

from fastapi.testclient import TestClient

from server import app as server_app
from src.goal_service import GoalService
from src.storage import workspace_store
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class GoalsApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r3-goals-"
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

        # 每个用例换一个服务实例，避免缓存的「已准备」状态跨临时目录复用。
        original = server_app._goal_service
        server_app._goal_service = GoalService()
        self.addCleanup(setattr, server_app, "_goal_service", original)
        self.client = TestClient(server_app.app)

    def create(self, **overrides):
        body = {
            "title": "前端开发",
            "platform": "boss",
            "city": "杭州",
            "query": "前端开发",
            "work_mode": "keyword_search",
            "resume_path": "C:/fake/resume-frontend.pdf",
            "hard_conditions": {"city": "杭州"},
        }
        body.update(overrides)
        response = self.client.post("/api/goals", json=body)
        return response

    def create_ok(self, **overrides):
        response = self.create(**overrides)
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)
        return payload["goal"]

    def goals(self):
        response = self.client.get("/api/goals")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)
        return payload["goals"]

    def versions(self, goal_id):
        response = self.client.get(f"/api/goals/{goal_id}/versions")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)
        return payload["versions"]

    def test_create_and_list_returns_first_version(self):
        goal = self.create_ok()
        self.assertEqual(goal["title"], "前端开发")
        self.assertEqual(goal["platform"], "boss")
        self.assertEqual(goal["city"], "杭州")
        self.assertEqual(goal["query"], "前端开发")
        self.assertEqual(goal["work_mode"], "keyword_search")
        self.assertEqual(goal["resume_path"], "C:/fake/resume-frontend.pdf")
        self.assertEqual(goal["hard_conditions"], {"city": "杭州"})
        self.assertEqual(goal["status"], "active")
        self.assertEqual(goal["version"], 1)
        self.assertIsInstance(goal["created_at"], int)
        self.assertIsInstance(goal["updated_at"], int)

        self.assertEqual([item["id"] for item in self.goals()], [goal["id"]])
        self.assertEqual(
            self.versions(goal["id"]),
            [
                {
                    "version": 1,
                    "hard_conditions": {"city": "杭州"},
                    "created_at": goal["created_at"],
                }
            ],
        )

    def test_first_run_wizard_field_aliases(self):
        response = self.client.post(
            "/api/goals",
            json={
                "title": "前端开发",
                "site": "boss",
                "city_name": "杭州",
                "query": "前端开发",
                "keyword_search": True,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        goal = response.json()["goal"]
        self.assertEqual(goal["platform"], "boss")
        self.assertEqual(goal["city"], "杭州")
        self.assertEqual(goal["work_mode"], "keyword_search")

    def test_empty_goals_returns_array_and_keeps_config_untouched(self):
        self.assertEqual(self.goals(), [])
        self.assertFalse((self.data / "config.yaml").exists())

    def test_two_goals_share_platform_with_different_resumes(self):
        first = self.create_ok(
            title="前端开发", resume_path="C:/fake/resume-frontend.pdf"
        )
        second = self.create_ok(
            title="后端开发",
            query="后端开发",
            resume_path="C:/fake/resume-backend.pdf",
        )
        self.assertEqual(first["platform"], second["platform"])
        self.assertNotEqual(first["resume_path"], second["resume_path"])

        by_id = {item["id"]: item for item in self.goals()}
        self.assertEqual(len(by_id), 2)
        self.assertEqual(by_id[first["id"]]["resume_path"], "C:/fake/resume-frontend.pdf")
        self.assertEqual(by_id[second["id"]]["resume_path"], "C:/fake/resume-backend.pdf")

    def test_hard_condition_change_needs_confirm_then_bumps_version(self):
        goal = self.create_ok(hard_conditions={"city": "杭州"})
        url = f"/api/goals/{goal['id']}"

        preview = self.client.patch(url, json={"hard_conditions": {"city": "上海"}})
        self.assertEqual(preview.status_code, 200, preview.text)
        payload = preview.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "NEED_CONFIRM")
        self.assertEqual(payload["changed"], ["city"])
        self.assertEqual(payload["current_version"], 1)
        self.assertEqual(payload["next_version"], 2)
        self.assertEqual(
            payload["diff"],
            [{"key": "city", "from": "杭州", "to": "上海"}],
        )

        # 未确认不写库：目标与版本都停在 v1。
        current = self.goals()[0]
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["hard_conditions"], {"city": "杭州"})
        self.assertEqual([item["version"] for item in self.versions(goal["id"])], [1])

        confirmed = self.client.patch(
            url, json={"hard_conditions": {"city": "上海"}, "confirm": True}
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertTrue(confirmed.json()["ok"], confirmed.json())
        self.assertEqual(confirmed.json()["goal"]["version"], 2)
        self.assertEqual(
            confirmed.json()["goal"]["hard_conditions"], {"city": "上海"}
        )

        versions = self.versions(goal["id"])
        self.assertEqual([item["version"] for item in versions], [2, 1])
        self.assertEqual(versions[0]["hard_conditions"], {"city": "上海"})
        self.assertEqual(versions[1]["hard_conditions"], {"city": "杭州"})

        # 再确认一次：version 3，历史仍保留。
        again = self.client.patch(
            url,
            json={
                "hard_conditions": {"city": "北京", "salary_min": 20},
                "confirm": True,
            },
        )
        self.assertEqual(again.json()["goal"]["version"], 3)
        self.assertEqual(
            [item["version"] for item in self.versions(goal["id"])], [3, 2, 1]
        )

    def test_same_hard_conditions_do_not_bump_version(self):
        goal = self.create_ok(hard_conditions={"city": "杭州"})
        response = self.client.patch(
            f"/api/goals/{goal['id']}",
            json={"hard_conditions": {"city": "杭州"}, "confirm": True},
        )
        self.assertTrue(response.json()["ok"], response.json())
        self.assertEqual(response.json()["goal"]["version"], 1)
        self.assertEqual([item["version"] for item in self.versions(goal["id"])], [1])

    def test_non_hard_fields_update_without_version_bump(self):
        goal = self.create_ok()
        response = self.client.patch(
            f"/api/goals/{goal['id']}",
            json={
                "title": "高级前端开发",
                "city": "上海",
                "query": "Vue 前端",
                "work_mode": "manual",
                "resume_path": "C:/fake/resume-new.pdf",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        updated = response.json()["goal"]
        self.assertTrue(response.json()["ok"], response.json())
        self.assertEqual(updated["version"], 1)
        self.assertEqual(updated["title"], "高级前端开发")
        self.assertEqual(updated["city"], "上海")
        self.assertEqual(updated["query"], "Vue 前端")
        self.assertEqual(updated["work_mode"], "manual")
        self.assertEqual(updated["resume_path"], "C:/fake/resume-new.pdf")
        self.assertEqual(updated["hard_conditions"], {"city": "杭州"})
        self.assertEqual([item["version"] for item in self.versions(goal["id"])], [1])

    def test_pause_and_resume_do_not_bump_version(self):
        goal = self.create_ok()
        url = f"/api/goals/{goal['id']}"

        paused = self.client.patch(url, json={"status": "paused"})
        self.assertTrue(paused.json()["ok"], paused.json())
        self.assertEqual(paused.json()["goal"]["status"], "paused")
        self.assertEqual(paused.json()["goal"]["version"], 1)

        resumed = self.client.patch(url, json={"status": "active"})
        self.assertTrue(resumed.json()["ok"], resumed.json())
        self.assertEqual(resumed.json()["goal"]["status"], "active")
        self.assertEqual(resumed.json()["goal"]["version"], 1)
        self.assertEqual([item["version"] for item in self.versions(goal["id"])], [1])

    def test_restart_reads_goals_and_versions_back_from_sqlite(self):
        goal = self.create_ok()
        self.client.patch(
            f"/api/goals/{goal['id']}",
            json={"hard_conditions": {"city": "上海"}, "confirm": True},
        )

        # 新服务实例没有内存状态，等价于进程重启后从 SQLite 读回。
        server_app._goal_service = GoalService()
        goals = self.goals()
        self.assertEqual(len(goals), 1)
        self.assertEqual(goals[0]["id"], goal["id"])
        self.assertEqual(goals[0]["version"], 2)
        self.assertEqual(goals[0]["hard_conditions"], {"city": "上海"})
        self.assertEqual(
            [item["version"] for item in self.versions(goal["id"])], [2, 1]
        )

        with closing(sqlite3.connect(self.data / "workspace.sqlite3")) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM goals").fetchone()[0], 1
            )
            self.assertEqual(
                connection.execute("SELECT count(*) FROM goal_versions").fetchone()[0],
                2,
            )

    def test_old_workspace_upgrades_and_creates_empty_goals(self):
        """旧用户只有 0001：再次 prepare 时按 YS-08 备份并补 0002。"""
        old = self.root / "old-migrations"
        old.mkdir()
        shutil.copy(
            workspace_store.MIGRATIONS_DIR / "0001_workspace_baseline.sql",
            old / "0001_workspace_baseline.sql",
        )
        with mock.patch.object(workspace_store, "MIGRATIONS_DIR", old):
            first = WorkspaceStore().prepare()
        self.assertEqual(first["state"], "ready", first)
        self.assertEqual(first["applied"], [1])

        with closing(sqlite3.connect(self.data / "workspace.sqlite3")) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertNotIn("goals", tables)

        # 新版本启动：prepare 生成备份并只建空表，旧用户不被迫补填。
        self.assertEqual(self.goals(), [])
        with closing(sqlite3.connect(self.data / "workspace.sqlite3")) as connection:
            versions = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
        # 发行包迁移清单会随工单增长（0003 history、0004 tasks…），
        # 这里断言「全部已应用」而不是写死版本号。
        expected = sorted(
            migration.version
            for migration in workspace_store.load_migrations()
        )
        self.assertEqual(versions, expected)
        self.assertEqual(len(list((self.data / "backups").glob("*.sqlite3"))), 1)

        goal = self.create_ok()
        self.assertEqual(goal["version"], 1)

    def test_unknown_goal_returns_404(self):
        patched = self.client.patch(
            "/api/goals/goal-missing", json={"status": "paused"}
        )
        self.assertEqual(patched.status_code, 404, patched.text)
        self.assertFalse(patched.json()["ok"])

        versions = self.client.get("/api/goals/goal-missing/versions")
        self.assertEqual(versions.status_code, 404, versions.text)
        self.assertFalse(versions.json()["ok"])

    def test_invalid_fields_are_rejected_without_creating_rows(self):
        for body in (
            {"platform": "boss"},
            {"title": "前端开发"},
            {"title": "   ", "platform": "boss"},
            {"title": "前端开发", "platform": "boss", "hard_conditions": []},
        ):
            response = self.client.post("/api/goals", json=body)
            self.assertEqual(response.status_code, 400, (body, response.text))
            self.assertFalse(response.json()["ok"], (body, response.text))
        self.assertEqual(self.goals(), [])

        goal = self.create_ok()
        url = f"/api/goals/{goal['id']}"
        bad_status = self.client.patch(url, json={"status": "archived"})
        self.assertEqual(bad_status.status_code, 400, bad_status.text)
        self.assertFalse(bad_status.json()["ok"])
        bad_hard = self.client.patch(url, json={"hard_conditions": "杭州"})
        self.assertEqual(bad_hard.status_code, 400, bad_hard.text)
        self.assertFalse(bad_hard.json()["ok"])
        self.assertEqual(self.goals()[0]["status"], "active")

    def test_expected_version_conflict_keeps_latest_row(self):
        goal = self.create_ok()
        url = f"/api/goals/{goal['id']}"
        first = self.client.patch(
            url,
            json={
                "hard_conditions": {"city": "上海"},
                "confirm": True,
                "expected_version": 1,
            },
        )
        self.assertTrue(first.json()["ok"], first.json())

        stale = self.client.patch(
            url,
            json={
                "hard_conditions": {"city": "北京"},
                "confirm": True,
                "expected_version": 1,
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "VERSION_CONFLICT")
        self.assertEqual(stale.json()["current_version"], 2)
        self.assertEqual(self.goals()[0]["hard_conditions"], {"city": "上海"})


if __name__ == "__main__":
    unittest.main()
