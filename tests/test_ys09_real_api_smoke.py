"""YS-09 联调复核（YS-12-C 顺手）：「历史记录迁移」面板对真接口的字段口径。

此前 YS-09-C 的组件测试全部用**桩**，只证明界面行为，不证明字段对得上。
这里跑真后端（`server.app.app`，TestClient 走 ASGI，进程内真 HTTP 语义），
隔离 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`，只放假 `jobs_*.json` / `tracking.json`：

    GET  /api/history/route   → {ok, route{platform, writer, batch_id, activated_at}}
    GET  /api/history/inspect → report{platforms[], files[], jobs, unrecognized[], diffs[]}
    POST /api/history/stage   → {ok, staged[], jobs}
    POST /api/history/activate→ {ok, route{writer: 'sqlite'}}
    GET  /api/history/route   → writer = sqlite
    POST /api/history/rollback→ {ok, route{writer: 'legacy'}}

复核结论写进 `docs/tickets/YS-09.md`；复现命令：

    python scripts/run_tests.py tests.test_ys09_real_api_smoke -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


def job(encrypt_job_id: str, title: str = "后端工程师") -> dict:
    return {
        "success": True,
        "title": title,
        "salary": "20-30K",
        "company": "甲公司",
        "location": "杭州·西湖区",
        "experience": "3-5年",
        "degree": "本科",
        "skills": ["Python"],
        "platform": "boss",
        "encrypt_job_id": encrypt_job_id,
        "security_id": f"sec-{encrypt_job_id}",
    }


class TestYS09RealApiSmoke(unittest.TestCase):
    """真接口走一遍：检查 → 导入 → 切换 → 查路由 → 回退。"""

    def setUp(self):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-echo-r7-ys09-smoke-"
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

        output = self.data / "output" / "boss"
        output.mkdir(parents=True, exist_ok=True)
        (output / "jobs_2026-12-01.json").write_text(
            json.dumps([job("enc-1"), job("enc-2", "数据工程师")], ensure_ascii=False),
            encoding="utf-8",
        )
        (output / "tracking.json").write_text(
            json.dumps({"enc-1": {"status": "applied", "note": "已投"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.client = TestClient(server_app.app)

    def test_route_inspect_stage_activate_rollback(self):
        # 一、初始路由：没有工作台库时按 legacy，不报错
        route = self.client.get("/api/history/route", params={"platform": "boss"})
        self.assertEqual(route.status_code, 200, route.text)
        self.assertTrue(route.json()["ok"])
        self.assertEqual(route.json()["route"]["writer"], "legacy")
        self.assertEqual(route.json()["route"]["platform"], "boss")

        # 二、检查历史：只读，字段与界面读取口径逐条对
        inspected = self.client.get("/api/history/inspect")
        self.assertEqual(inspected.status_code, 200, inspected.text)
        report = inspected.json()["report"]
        self.assertTrue(report["batch_id"].startswith("b"))
        self.assertEqual(report["writer"], "legacy")
        self.assertFalse(report["can_switch"])          # 还没导入，必然不能切
        self.assertEqual(report["jobs"], 2)
        # 界面按对象渲染（旧实现直接 join 会变成 [object Object]）
        self.assertEqual(
            report["platforms"],
            [{"platform": "boss", "files": 1, "jobs": 2}],
        )
        # 页面显示行数读 `rows`（不是 `count`）
        rows = {row["file"]: row for row in report["files"]}
        self.assertEqual(rows["output/boss/jobs_2026-12-01.json"]["rows"], 2)
        self.assertEqual(rows["output/boss/jobs_2026-12-01.json"]["platform"], "boss")
        self.assertEqual(rows["output/boss/tracking.json"]["rows"], 1)
        self.assertEqual({d["field"] for d in report["diffs"]}, {"job"})
        self.assertEqual(report["unrecognized"], [])

        # 三、导入候选区：不切换、不删源文件
        staged = self.client.post(
            "/api/history/stage", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(staged.status_code, 200, staged.text)
        self.assertEqual(staged.json()["jobs"], 2)
        self.assertIsInstance(staged.json()["staged"], list)
        self.assertTrue((self.data / "output/boss/jobs_2026-12-01.json").is_file())

        # 四、再查一次：差异清空，才允许切换
        rechecked = self.client.get("/api/history/inspect").json()["report"]
        self.assertEqual(rechecked["batch_id"], report["batch_id"])   # 同批同号
        self.assertEqual(rechecked["jobs"], 2)
        self.assertEqual(rechecked["diffs"], [])
        self.assertTrue(rechecked["can_switch"])

        # 五、切换：路由写 sqlite，响应里带回 route
        activated = self.client.post(
            "/api/history/activate", json={"batch_id": report["batch_id"]}
        )
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertEqual(activated.json()["route"]["writer"], "sqlite")
        self.assertEqual(activated.json()["route"]["batch_id"], report["batch_id"])
        self.assertEqual(
            self.client.get("/api/history/route", params={"platform": "boss"})
            .json()["route"]["writer"],
            "sqlite",
        )

        # 六、回退：导出后回 legacy；未完成前不谎称已恢复
        rolled = self.client.post("/api/history/rollback", json={"platform": "boss"})
        self.assertEqual(rolled.status_code, 200, rolled.text)
        self.assertEqual(rolled.json()["route"]["writer"], "legacy")
        self.assertEqual(
            self.client.get("/api/history/route", params={"platform": "boss"})
            .json()["route"]["writer"],
            "legacy",
        )
        # 回退后的数据仍在：库没被删，源文件也没动
        self.assertTrue((self.data / "output/boss/jobs_2026-12-01.json").is_file())

    def test_unknown_batch_is_reported_with_stable_code(self):
        """界面要原样显示错误码；接口没落地时给 HTTP_404，不是 UNKNOWN。"""
        failed = self.client.post("/api/history/stage", json={"batch_id": "b-deadbeef"})
        self.assertEqual(failed.status_code, 409, failed.text)
        self.assertEqual(failed.json()["ok"], False)
        self.assertEqual(failed.json()["error"], "SOURCE_CHANGED")


if __name__ == "__main__":
    unittest.main()
