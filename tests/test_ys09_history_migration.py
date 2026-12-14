"""YS-09-A：历史只读检查、候选区导入与差异阻断。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，迁移使用
发行包内真实的 ``0001`` / ``0002`` / ``0003`` 脚本，不碰用户真实工作台库。
"""
from __future__ import annotations

import hashlib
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
from src.history_migration import HistoryError, HistoryMigration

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


class HistoryMigrationTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r4-history-"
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
        self.service = HistoryMigration()
        self.db = self.data / "workspace.sqlite3"

    def write_jobs(self, platform: str, name: str, jobs: list[dict]) -> Path:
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

    def rows(self, sql: str) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql).fetchall()]

    def snapshot(self) -> dict:
        return {
            "jobs": self.rows(
                "SELECT id, platform, source_id, title FROM jobs "
                "ORDER BY platform, source_id"
            ),
            "occurrences": self.rows(
                "SELECT file_key, row_no, job_id, fields_json FROM job_occurrences "
                "ORDER BY file_key, row_no"
            ),
            "reviews": self.rows(
                "SELECT job_id, drafted, submitted, review_json FROM job_reviews "
                "ORDER BY job_id"
            ),
        }

    def reviews_by_key(self) -> dict[tuple[str, str], dict]:
        rows = self.rows(
            "SELECT j.platform, j.source_id, r.drafted, r.submitted "
            "FROM jobs AS j JOIN job_reviews AS r ON r.job_id = j.id"
        )
        return {
            (row["platform"], row["source_id"]): {
                "drafted": row["drafted"],
                "submitted": row["submitted"],
            }
            for row in rows
        }

    def test_inspect_is_read_only_and_lists_legacy_files(self):
        jobs_path = self.write_jobs(
            "boss",
            "jobs_2026-12-01.json",
            [job("enc-1"), job("enc-2", title="数据工程师")],
        )
        tracking_path = self.write_tracking(
            "boss",
            {"enc-1": {"status": "applied", "note": "人工确认"}},
        )
        before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (jobs_path, tracking_path)
        }

        report = self.service.inspect()

        self.assertFalse(self.db.exists())
        self.assertEqual(report["writer"], "legacy")
        self.assertRegex(report["batch_id"], r"^b[0-9a-f]{16}$")
        self.assertIsInstance(report["checked_at"], int)
        self.assertEqual(report["jobs"], 2)
        self.assertEqual(
            report["platforms"],
            [{"platform": "boss", "files": 1, "jobs": 2}],
        )
        self.assertEqual(
            {item["file"] for item in report["files"]},
            {"output/boss/jobs_2026-12-01.json", "output/boss/tracking.json"},
        )
        self.assertEqual(report["unrecognized"], [])
        self.assertFalse(report["can_switch"])
        self.assertEqual(
            {(item["field"], item["target"]) for item in report["diffs"]},
            {("job", "missing")},
        )
        for path, digest in before.items():
            self.assertTrue(path.is_file())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_stage_same_batch_twice_keeps_counts_and_review_state(self):
        self.write_jobs(
            "boss",
            "jobs_2026-12-01.json",
            [job("enc-1"), job("enc-2", title="数据工程师")],
        )
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied", "note": "已投"},
                "enc-2": {"status": "shortlisted", "note": "待投"},
            },
        )

        first_report = self.service.inspect()
        first = self.service.stage(first_report["batch_id"])
        first_snapshot = self.snapshot()

        second = self.service.stage(first_report["batch_id"])
        second_snapshot = self.snapshot()

        self.assertEqual(first["jobs"], 2)
        self.assertEqual(second["jobs"], 2)
        self.assertEqual(first_snapshot, second_snapshot)
        self.assertEqual(len(first_snapshot["jobs"]), 2)
        self.assertEqual(len(first_snapshot["occurrences"]), 2)
        self.assertEqual(
            self.reviews_by_key(),
            {
                ("boss", "enc-1"): {"drafted": 0, "submitted": 1},
                ("boss", "enc-2"): {"drafted": 1, "submitted": 0},
            },
        )

        checked = self.service.inspect()
        self.assertEqual(checked["batch_id"], first_report["batch_id"])
        self.assertEqual(checked["jobs"], 2)
        self.assertEqual(checked["diffs"], [])
        self.assertEqual(checked["unrecognized"], [])
        self.assertTrue(checked["can_switch"])

    def test_duplicate_occurrence_in_two_files_is_one_job(self):
        shared = job("enc-1")
        self.write_jobs("boss", "jobs_2026-12-01.json", [shared])
        self.write_jobs("boss", "jobs_2026-12-02.json", [dict(shared)])

        report = self.service.inspect()
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(len(report["files"]), 2)

        self.service.stage(report["batch_id"])
        snapshot = self.snapshot()
        self.assertEqual(len(snapshot["jobs"]), 1)
        self.assertEqual(len(snapshot["occurrences"]), 2)
        self.assertEqual(
            {row["file_key"] for row in snapshot["occurrences"]},
            {
                "output/boss/jobs_2026-12-01.json",
                "output/boss/jobs_2026-12-02.json",
            },
        )

        checked = self.service.inspect()
        self.assertEqual(checked["diffs"], [])
        self.assertTrue(checked["can_switch"])

    def test_same_encrypt_id_on_two_platforms_does_not_merge(self):
        self.write_jobs("boss", "jobs_2026-12-01.json", [job("enc-1")])
        self.write_jobs(
            "xhs",
            "jobs_2026-12-01.json",
            [job("enc-1", title="新媒体运营", platform="xhs")],
        )
        self.write_tracking(
            "boss", {"enc-1": {"status": "applied", "note": "已投"}}
        )
        self.write_tracking(
            "xhs", {"enc-1": {"status": "shortlisted", "note": "待投"}}
        )

        report = self.service.inspect()
        self.assertEqual(report["jobs"], 2)
        self.assertEqual(
            {item["platform"] for item in report["platforms"]},
            {"boss", "xhs"},
        )

        self.service.stage(report["batch_id"])
        snapshot = self.snapshot()
        self.assertEqual(len(snapshot["jobs"]), 2)
        self.assertEqual(len({row["id"] for row in snapshot["jobs"]}), 2)
        self.assertEqual(len(snapshot["occurrences"]), 2)
        self.assertEqual(
            self.reviews_by_key(),
            {
                ("boss", "enc-1"): {"drafted": 0, "submitted": 1},
                ("xhs", "enc-1"): {"drafted": 1, "submitted": 0},
            },
        )
        self.assertTrue(self.service.inspect()["can_switch"])

    def test_security_id_only_is_unrecognized_and_not_staged(self):
        self.write_jobs(
            "boss",
            "jobs_2026-12-01.json",
            [
                job("enc-1"),
                {
                    "success": True,
                    "title": "旧岗位",
                    "company": "乙公司",
                    "security_id": "sec-old",
                    "platform": "boss",
                },
            ],
        )
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied"},
                "sec-old": {"status": "applied"},
            },
        )

        report = self.service.inspect()
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(len(report["unrecognized"]), 1)
        unrecognized = report["unrecognized"][0]
        self.assertEqual(unrecognized["kind"], "job")
        self.assertEqual(unrecognized["security_id"], "sec-old")
        self.assertEqual(unrecognized["reason"], "missing_encrypt_job_id")
        self.assertFalse(report["can_switch"])

        staged = self.service.stage(report["batch_id"])
        self.assertEqual(staged["jobs"], 1)
        self.assertEqual(
            self.rows("SELECT source_id FROM jobs"),
            [{"source_id": "enc-1"}],
        )

        checked = self.service.inspect()
        self.assertEqual(checked["diffs"], [])
        self.assertEqual(len(checked["unrecognized"]), 1)
        self.assertFalse(checked["can_switch"])

    def test_source_files_remain_after_inspect_and_stage(self):
        jobs_path = self.write_jobs(
            "boss", "jobs_2026-12-01.json", [job("enc-1")]
        )
        tracking_path = self.write_tracking(
            "boss", {"enc-1": {"status": "applied"}}
        )
        before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (jobs_path, tracking_path)
        }

        report = self.service.inspect()
        self.service.stage(report["batch_id"])

        for path, digest in before.items():
            self.assertTrue(path.is_file())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_swapped_submitted_marks_block_with_same_total(self):
        self.write_jobs(
            "boss",
            "jobs_2026-12-01.json",
            [job("enc-1"), job("enc-2", title="数据工程师")],
        )
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied"},
                "enc-2": {"status": "new"},
            },
        )
        report = self.service.inspect()
        self.service.stage(report["batch_id"])
        self.assertTrue(self.service.inspect()["can_switch"])

        # 交换两个岗位的提交标记：提交总数仍是 1，但事实已经变了。
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "new"},
                "enc-2": {"status": "applied"},
            },
        )
        swapped = self.service.inspect()

        self.assertEqual(swapped["jobs"], 2)
        self.assertNotEqual(swapped["batch_id"], report["batch_id"])
        self.assertFalse(swapped["can_switch"])
        submitted = [
            item for item in swapped["diffs"] if item["field"] == "submitted"
        ]
        self.assertEqual(
            {
                (item["source_id"], item["source"], item["target"])
                for item in submitted
            },
            {("enc-1", 0, 1), ("enc-2", 1, 0)},
        )

    def test_stage_rejects_changed_source_batch(self):
        self.write_jobs("boss", "jobs_2026-12-01.json", [job("enc-1")])
        tracking_path = self.write_tracking(
            "boss", {"enc-1": {"status": "applied"}}
        )
        report = self.service.inspect()
        self.service.stage(report["batch_id"])
        before = self.snapshot()

        self.write_tracking("boss", {"enc-1": {"status": "new"}})
        with self.assertRaises(HistoryError) as ctx:
            self.service.stage(report["batch_id"])

        self.assertEqual(ctx.exception.code, "SOURCE_CHANGED")
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(tracking_path.is_file())

    def test_orphan_tracking_entry_blocks_switch(self):
        self.write_jobs("boss", "jobs_2026-12-01.json", [job("enc-1")])
        self.write_tracking(
            "boss",
            {
                "enc-1": {"status": "applied"},
                "enc-ghost": {"status": "new"},
            },
        )
        report = self.service.inspect()
        self.service.stage(report["batch_id"])

        checked = self.service.inspect()
        self.assertEqual(checked["diffs"], [])
        self.assertEqual(len(checked["unrecognized"]), 1)
        self.assertEqual(checked["unrecognized"][0]["kind"], "tracking")
        self.assertEqual(checked["unrecognized"][0]["reason"], "orphan_tracking")
        self.assertFalse(checked["can_switch"])

    def test_missing_review_row_is_a_diff_not_unsubmitted(self):
        self.write_jobs("boss", "jobs_2026-12-01.json", [job("enc-1")])
        self.write_tracking(
            "boss", {"enc-1": {"status": "applied"}}
        )
        report = self.service.inspect()
        self.service.stage(report["batch_id"])

        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("DELETE FROM job_reviews")
            connection.commit()

        checked = self.service.inspect()
        self.assertFalse(checked["can_switch"])
        review_diffs = [
            item for item in checked["diffs"] if item["field"] == "review"
        ]
        self.assertEqual(len(review_diffs), 1)
        self.assertIsNone(review_diffs[0]["target"])
        self.assertEqual(review_diffs[0]["source"]["submitted"], 1)
        self.assertEqual(
            [item for item in checked["diffs"]
             if item["field"] in ("drafted", "submitted")],
            [],
        )


class HistoryApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r4-history-api-"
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

        original = server_app._history_migration
        server_app._history_migration = HistoryMigration()
        self.addCleanup(setattr, server_app, "_history_migration", original)
        self.client = TestClient(server_app.app)

    def write_jobs(self, jobs: list[dict]) -> Path:
        directory = self.output / "boss"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "jobs_2026-12-01.json"
        path.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
        return path

    def write_tracking(self, tracking: dict) -> Path:
        directory = self.output / "boss"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "tracking.json"
        path.write_text(json.dumps(tracking, ensure_ascii=False), encoding="utf-8")
        return path

    def test_inspect_and_stage_routes(self):
        self.write_jobs([job("enc-1"), job("enc-2", title="数据工程师")])
        self.write_tracking({"enc-1": {"status": "applied"}})

        inspected = self.client.get("/api/history/inspect")
        self.assertEqual(inspected.status_code, 200, inspected.text)
        payload = inspected.json()
        self.assertTrue(payload["ok"], payload)
        report = payload["report"]
        self.assertEqual(report["jobs"], 2)
        self.assertFalse(report["can_switch"])

        staged = self.client.post(
            "/api/history/stage", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(staged.status_code, 200, staged.text)
        staged_payload = staged.json()
        self.assertTrue(staged_payload["ok"], staged_payload)
        self.assertEqual(staged_payload["jobs"], 2)
        self.assertEqual(len(staged_payload["staged"]), 2)

        checked = self.client.get("/api/history/inspect").json()
        self.assertTrue(checked["ok"], checked)
        self.assertTrue(checked["report"]["can_switch"], checked)

        stale = self.client.post(
            "/api/history/stage", json={"batch_id": "b-stale"}
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["error"], "SOURCE_CHANGED")


if __name__ == "__main__":
    unittest.main()
