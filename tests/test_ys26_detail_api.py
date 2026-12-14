"""YS-26-B：岗位详情接口、原文白名单与桌面 open_external 桥。

全部离线：``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向临时目录，使用真实
迁移脚本和假岗位；桌面桥注入桩 opener 记录调用次数与 URL，不打开浏览器。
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
BOSS_URL = "https://www.zhipin.com/job_detail/enc-abc.html"


class JobDetailApiTest(unittest.TestCase):
    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-charlie-r9-ys26-"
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
        source_id: str | None = None,
        title: str = "后端工程师",
        updated_at: int = 1_800_000_000,
        submitted: int = 0,
        drafted: int = 0,
        fields: dict | None = None,
        occurrences: list[dict] | None = None,
    ) -> None:
        """插入岗位 + 若干 occurrence；occurrences 提供时字段完全由调用方决定。"""
        if occurrences is None:
            if fields is None:
                fields = {
                    "title": title,
                    "company": "青屿科技",
                    "collected_at": "2026-12-14 10:00",
                }
            occurrences = [
                {
                    "file": f"output/{platform}/jobs_2026-12-14.json",
                    "row_no": self._next_row,
                    "fields": fields,
                }
            ]
            self._next_row += 1
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (job_id, platform, source_id or job_id, title, updated_at),
            )
            for item in occurrences:
                connection.execute(
                    "INSERT INTO job_occurrences("
                    "file_key, row_no, job_id, fields_json, batch_id"
                    ") VALUES(?, ?, ?, ?, 'test-batch')",
                    (
                        item["file"],
                        int(item["row_no"]),
                        job_id,
                        json.dumps(item["fields"], ensure_ascii=False),
                    ),
                )
            connection.execute(
                "INSERT INTO job_reviews("
                "job_id, drafted, submitted, review_json, updated_at"
                ") VALUES(?, ?, ?, '{}', ?)",
                (job_id, drafted, submitted, updated_at),
            )
            connection.commit()

    def add_evaluation(
        self,
        job_id: str,
        *,
        goal_id: str = "goal-1",
        score: int = 87,
        reasons: list[str] | None = None,
        updated_at: int = 2,
    ) -> None:
        reasons = reasons if reasons is not None else ["技能命中"]
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO goals("
                "id, title, platform, hard_conditions, status, version, "
                "created_at, updated_at"
                ") VALUES(?, '后端工程师', 'boss', '{}', 'active', 1, 1, 1)",
                (goal_id,),
            )
            connection.execute(
                "INSERT INTO evaluations("
                "id, job_id, goal_id, goal_version, score, reasons_json, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, 1, ?, ?, 1, ?)",
                (
                    f"eval-{job_id}-{goal_id}",
                    job_id,
                    goal_id,
                    score,
                    json.dumps(reasons, ensure_ascii=False),
                    updated_at,
                ),
            )
            connection.commit()

    def get_detail(self, job_id: str):
        return self.client.get(f"/api/library/jobs/{job_id}/detail")

    # ── 详情与原文白名单 ──────────────────────────────────────────

    def test_detail_returns_latest_snapshot_and_whitelisted_url(self):
        self.add_job(
            "job-1",
            source_id="enc-abc",
            submitted=1,
            occurrences=[
                {
                    "file": "output/boss/jobs_2026-12-14.json",
                    "row_no": 0,
                    "fields": {
                        "title": "旧标题",
                        "company": "青屿科技",
                        "collected_at": "2026-12-14 10:00",
                    },
                },
                {
                    "file": "output/boss/jobs_2026-12-15.json",
                    "row_no": 0,
                    "fields": {
                        "title": "新标题",
                        "company": "青屿科技",
                        "url": BOSS_URL,
                        "collected_at": "2026-12-15 09:30",
                    },
                },
            ],
        )

        response = self.get_detail("job-1")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        detail = body["detail"]
        self.assertEqual(detail["job_id"], "job-1")
        self.assertEqual(detail["platform"], "boss")
        self.assertEqual(detail["title"], "新标题")
        self.assertEqual(detail["snapshot_at"], "2026-12-15 09:30")
        self.assertEqual(
            detail["source"],
            {"file": "output/boss/jobs_2026-12-15.json", "row_no": 0},
        )
        self.assertTrue(detail["submitted"])
        self.assertEqual(detail["status"], "submitted")
        self.assertTrue(detail["can_open_original"])
        self.assertEqual(detail["original_url"], BOSS_URL)
        self.assertNotIn("candidates", detail)
        self.assertEqual(detail["evaluations"], [])

    def test_boss_without_explicit_url_uses_stable_id_template(self):
        self.add_job(
            "job-boss",
            source_id="enc-abc",
            fields={"title": "后端工程师", "collected_at": "2026-12-14 10:00"},
        )

        detail = self.get_detail("job-boss").json()["detail"]

        self.assertTrue(detail["can_open_original"])
        self.assertEqual(detail["original_url"], BOSS_URL)

    def test_http_unlisted_and_cross_platform_urls_are_rejected(self):
        cases = [
            # 非 https
            ("boss", "http://www.zhipin.com/job_detail/{sid}.html"),
            # 非白名单域名
            ("boss", "https://evil.example.com/job_detail/{sid}.html"),
            # 白名单域名的后缀伪装
            ("boss", "https://zhipin.com.evil.com/job_detail/{sid}.html"),
            # 平台与域名不一致：智联岗位给 BOSS 链接
            ("zhaopin", BOSS_URL.replace("enc-abc", "{sid}")),
            # https 但只是搜索页，不含稳定岗位 id
            ("boss", "https://www.zhipin.com/web/geek/job?query=x"),
            # 路径里只是包含 id 子串，不是同一个岗位
            ("boss", "https://www.zhipin.com/job_detail/fake-{sid}.html"),
        ]
        for index, (platform, template) in enumerate(cases):
            source_id = f"enc-abc-{index}"
            url = template.format(sid=source_id)
            with self.subTest(url=url):
                job_id = f"job-reject-{index}"
                self.add_job(
                    job_id,
                    platform=platform,
                    source_id=source_id,
                    fields={
                        "title": "后端工程师",
                        "url": url,
                        "collected_at": "2026-12-14 10:00",
                    },
                )

                detail = self.get_detail(job_id).json()["detail"]

                self.assertFalse(detail["can_open_original"])
                self.assertNotIn("original_url", detail)

    def test_missing_url_is_not_fabricated_for_other_platforms(self):
        for platform, source_id in (("xhs", "note-123"), ("zhaopin", "pos-456")):
            with self.subTest(platform=platform):
                job_id = f"job-no-url-{platform}"
                self.add_job(
                    job_id,
                    platform=platform,
                    source_id=source_id,
                    fields={"title": "后端工程师", "collected_at": "2026-12-14 10:00"},
                )

                detail = self.get_detail(job_id).json()["detail"]

                self.assertFalse(detail["can_open_original"])
                self.assertNotIn("original_url", detail)

    def test_detail_missing_job_is_404(self):
        response = self.get_detail("job-absent")

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "NOT_FOUND")

    # ── 多版本 ───────────────────────────────────────────────────

    def test_ambiguous_versions_return_candidates_without_splicing(self):
        self.add_job(
            "job-1",
            occurrences=[
                {
                    "file": "output/boss/jobs_a.json",
                    "row_no": 0,
                    "fields": {
                        "title": "A 版本",
                        "jd": "A 的职责",
                        "collected_at": "2026-12-14 10:00",
                    },
                },
                {
                    "file": "output/boss/jobs_b.json",
                    "row_no": 0,
                    "fields": {
                        "title": "B 版本",
                        "company": "乙公司",
                        "collected_at": "2026-12-14 10:00",
                    },
                },
            ],
        )

        detail = self.get_detail("job-1").json()["detail"]

        # 时间并列，不猜先后：候选列出来，字段只取一份，不拼接。
        self.assertEqual(detail["snapshot_at"], "2026-12-14 10:00")
        self.assertEqual(detail["title"], "A 版本")
        self.assertEqual(detail["jd"], "A 的职责")
        self.assertNotIn("company", detail)
        self.assertEqual(
            [item["file"] for item in detail["candidates"]],
            ["output/boss/jobs_a.json", "output/boss/jobs_b.json"],
        )
        self.assertEqual(detail["source"]["file"], "output/boss/jobs_a.json")

    def test_missing_snapshot_time_marks_versions_ambiguous(self):
        self.add_job(
            "job-1",
            occurrences=[
                {
                    "file": "output/boss/jobs_a.json",
                    "row_no": 0,
                    "fields": {"title": "A 版本"},
                },
                {
                    "file": "output/boss/jobs_b.json",
                    "row_no": 0,
                    "fields": {"title": "B 版本"},
                },
            ],
        )

        detail = self.get_detail("job-1").json()["detail"]

        self.assertIsNone(detail["snapshot_at"])
        self.assertEqual(len(detail["candidates"]), 2)
        self.assertEqual(detail["title"], "A 版本")

    # ── 迟到回包 / 评估 ──────────────────────────────────────────

    def test_late_response_carries_its_own_job_id(self):
        self.add_job("job-a", title="岗位 A")
        self.add_job("job-b", title="岗位 B")

        first = self.get_detail("job-a").json()["detail"]
        selected = self.get_detail("job-b").json()["detail"]

        # 前端按响应里的 job_id 丢弃迟到回包；A 的包不能带上 B 的字段。
        self.assertEqual(selected["job_id"], "job-b")
        self.assertEqual(selected["title"], "岗位 B")
        self.assertEqual(first["job_id"], "job-a")
        self.assertEqual(first["title"], "岗位 A")
        self.assertNotEqual(first["job_id"], "job-b")

    def test_evaluations_are_included(self):
        self.add_job("job-1")
        self.add_evaluation("job-1", score=87, reasons=["技能命中", "城市匹配"])

        detail = self.get_detail("job-1").json()["detail"]

        self.assertEqual(
            detail["evaluations"],
            [
                {
                    "goal_id": "goal-1",
                    "goal_version": 1,
                    "score": 87,
                    "reasons": ["技能命中", "城市匹配"],
                    "evaluated_at": 2,
                }
            ],
        )

    # ── 桌面 open_external 桥 ────────────────────────────────────

    def test_open_external_bridge_opens_exact_url_once(self):
        from run_gui import _ExternalBridge

        calls: list[str] = []

        def opener(url: str) -> bool:
            calls.append(url)
            return True

        bridge = _ExternalBridge(opener=opener)

        self.assertEqual(bridge.open_external(BOSS_URL), {"ok": True})
        # 精确到字符：桥不做 URL 重写，也不重复打开。
        self.assertEqual(calls, [BOSS_URL])

        for rejected in (
            "http://www.zhipin.com/job_detail/enc-abc.html",
            "https://evil.example.com/job_detail/enc-abc.html",
            "javascript:alert(1)",
            "",
        ):
            with self.subTest(url=rejected):
                self.assertFalse(bridge.open_external(rejected)["ok"])
        self.assertEqual(calls, [BOSS_URL])


if __name__ == "__main__":
    unittest.main()
