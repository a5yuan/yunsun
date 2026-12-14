"""YS-06：历史岗位与复核共享应用服务（src/review_service.py）的离线测试。

分两层：

1. 直接调服务（不经 HTTP），覆盖文件选择、空目录、跨平台同 ID、写盘失败、
   手动写 → 服务读 → 反向验证。服务不依赖窗口 / 模型，助手停掉也能用。
2. 用 ``fastapi.testclient`` 打旧路由，断言响应与直接调用服务逐字段一致，
   旧字段（``jobs/file/files``、``ok/record/error``）和状态码不变。

隔离（AGENTS.md）：只用临时目录和合成岗位；不读写真实 ``output/``。
"""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from server import app as server_app
from src import review_service
from src.tracking import Tracker


def _write_jobs(directory: str, name: str, titles: list[str]) -> None:
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
        json.dump([{"title": t, "encrypt_job_id": f"enc-{t}"} for t in titles],
                  f, ensure_ascii=False)


def _resolver(root: str):
    """按平台返回临时输出目录的配置解析器，替代 src.config.get_config。"""
    def fake_config(browser_type="chrome", platform=None):
        return {"output_dir": os.path.join(root, platform or "boss")}
    return fake_config


def _runtime(tracker):
    return SimpleNamespace(tracker=tracker)


class TestListResultsService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def test_empty_dir_keeps_old_shape(self):
        result = review_service.list_results(
            platform="boss", config_fn=_resolver(self.root))
        self.assertEqual(result, {"jobs": [], "file": None, "files": []})

    def test_platform_scoping_and_legacy_output_dir(self):
        _write_jobs(os.path.join(self.root, "boss"), "jobs_20260101.json", ["老板岗"])
        _write_jobs(os.path.join(self.root, "fake"), "jobs_20260102.json", ["假平台岗"])

        res = review_service.list_results(
            platform="fake", config_fn=_resolver(self.root))
        self.assertEqual([j["title"] for j in res["jobs"]], ["假平台岗"])
        self.assertEqual(res["file"], "jobs_20260102.json")

        # 不传 platform 时 output_dir 优先，且不该再解析配置
        def boom(*a, **kw):
            raise AssertionError("传 output_dir 时不该解析平台配置")
        legacy = review_service.list_results(
            output_dir=os.path.join(self.root, "fake"), config_fn=boom)
        self.assertEqual([j["title"] for j in legacy["jobs"]], ["假平台岗"])

    def test_date_filter_and_miss_falls_back_to_latest(self):
        out = os.path.join(self.root, "boss")
        _write_jobs(out, "jobs_20260101.json", ["一"])
        _write_jobs(out, "jobs_20260109.json", ["九"])

        hit = review_service.list_results(
            platform="boss", date="20260101", config_fn=_resolver(self.root))
        self.assertEqual(hit["file"], "jobs_20260101.json")
        self.assertEqual([j["title"] for j in hit["jobs"]], ["一"])

        miss = review_service.list_results(
            platform="boss", date="20991231", config_fn=_resolver(self.root))
        self.assertEqual(miss["file"], "jobs_20260109.json")
        self.assertEqual(miss["files"], ["jobs_20260109.json", "jobs_20260101.json"])

    def test_broken_json_reports_read_error_not_empty(self):
        out = os.path.join(self.root, "boss")
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "jobs_20260101.json"), "w", encoding="utf-8") as f:
            f.write("{坏掉的 JSON")

        with mock.patch("server.tracer.tracer.entry") as entry:
            result = review_service.list_results(
                platform="boss", config_fn=_resolver(self.root))

        self.assertEqual(result["file"], "jobs_20260101.json")
        self.assertEqual(result["jobs"], [])
        self.assertTrue(result["read_error"])
        entry.assert_called_once()


class TestTrackingService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.tracker = Tracker(path=os.path.join(self.root, "boss", "tracking.json"))

    def _patch_runtime(self, tracker=None):
        patcher = mock.patch.object(
            review_service, "get_runtime",
            return_value=_runtime(tracker or self.tracker))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_set_and_list_use_encrypt_id_and_have_updated_at(self):
        self._patch_runtime()
        result = review_service.set_tracking(
            "boss", "sid-1", "enc-1", "shortlisted", "待看")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["record"]["status"], "shortlisted")
        self.assertEqual(result["record"]["note"], "待看")
        self.assertTrue(result["record"]["updated_at"])

        tracking = review_service.list_tracking("boss")
        self.assertEqual(set(tracking), {"enc-1"})
        self.assertEqual(tracking["enc-1"]["status"], "shortlisted")
        # security_id 只做兜底，不能成为主键
        self.assertNotIn("sid-1", tracking)

    def test_missing_ids_and_invalid_status_keep_old_error_shape(self):
        self._patch_runtime()
        missing = review_service.set_tracking("boss", "", "", "applied")
        self.assertEqual(missing, {"ok": False, "error": "缺少岗位 ID"})

        review_service.set_tracking("boss", "sid-1", "enc-1", "shortlisted", "原备注")
        invalid = review_service.set_tracking("boss", "sid-1", "enc-1", "done")
        self.assertFalse(invalid["ok"])
        self.assertIn("非法状态", invalid["error"])
        # 非法状态不能改掉原记录
        self.assertEqual(review_service.list_tracking("boss")["enc-1"]["status"],
                         "shortlisted")

    def test_security_id_fallback_only_when_encrypt_id_absent(self):
        self._patch_runtime()
        result = review_service.set_tracking("boss", "sid-only", "", "skipped")
        self.assertTrue(result["ok"], result)
        self.assertIn("sid-only", review_service.list_tracking("boss"))

    def test_cross_platform_same_id_does_not_share_state(self):
        trackers = {
            "boss": Tracker(path=os.path.join(self.root, "boss", "tracking.json")),
            "fake": Tracker(path=os.path.join(self.root, "fake", "tracking.json")),
        }

        def runtime_for(platform=None):
            return _runtime(trackers[platform or "boss"])

        with mock.patch.object(review_service, "get_runtime", side_effect=runtime_for):
            review_service.set_tracking("boss", "", "enc-same", "shortlisted", "B")
            review_service.set_tracking("fake", "", "enc-same", "skipped", "F")

        self.assertEqual(trackers["boss"].all()["enc-same"]["status"], "shortlisted")
        self.assertEqual(trackers["fake"].all()["enc-same"]["status"], "skipped")
        self.assertEqual(trackers["fake"].all()["enc-same"]["note"], "F")

    def test_write_failure_returns_ok_false(self):
        blocked = os.path.join(self.root, "blocked")
        with open(blocked, "w", encoding="utf-8") as f:
            f.write("这里应该是目录，故意占成文件")
        tracker = Tracker(path=os.path.join(blocked, "tracking.json"))
        self._patch_runtime(tracker)

        result = review_service.set_tracking("boss", "", "enc-1", "applied")

        self.assertFalse(result["ok"])
        self.assertIn("写入", result["error"])

    def test_manual_write_then_service_read_then_reverse(self):
        """手动写盘 → 服务读得到；服务写 → 新 Tracker 反向读得到。"""
        self._patch_runtime()
        self.tracker.set("enc-manual", "applied", note="人工记的")
        self.assertEqual(review_service.list_tracking("boss")["enc-manual"]["note"],
                         "人工记的")

        review_service.set_tracking("boss", "", "enc-svc", "shortlisted", "服务写的")
        fresh = Tracker(path=self.tracker.path)
        self.assertEqual(fresh.get("enc-svc")["status"], "shortlisted")
        self.assertEqual(fresh.get("enc-manual")["status"], "applied")


class TestLegacyRoutesCompatibility(unittest.TestCase):
    """旧路由的响应必须和直接调服务逐字段一致。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.client = TestClient(server_app.app)
        self.tracker = Tracker(path=os.path.join(self.root, "boss", "tracking.json"))

    def _patch_config(self):
        patcher = mock.patch.object(server_app, "get_config", _resolver(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _patch_runtime(self):
        patcher = mock.patch.object(
            review_service, "get_runtime", return_value=_runtime(self.tracker))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_results_response_matches_service(self):
        _write_jobs(os.path.join(self.root, "boss"), "jobs_20260101.json", ["一"])
        _write_jobs(os.path.join(self.root, "boss"), "jobs_20260109.json", ["九"])
        self._patch_config()

        service = review_service.list_results(
            platform="boss", date="20260101", config_fn=_resolver(self.root))
        route = self.client.get(
            "/api/results", params={"platform": "boss", "date": "20260101"})

        self.assertEqual(route.status_code, 200)
        self.assertEqual(route.json(), service)
        self.assertEqual(set(route.json()), {"jobs", "file", "files"})

    def test_results_unknown_platform_still_400(self):
        self._patch_config()
        route = self.client.get("/api/results", params={"platform": "../evil"})
        self.assertEqual(route.status_code, 400)
        self.assertIn("未知平台", route.json()["detail"])

    def test_tracking_get_and_post_keep_shape(self):
        self._patch_runtime()

        posted = self.client.post("/api/tracking", json={
            "platform": "boss", "security_id": "sid-1", "encrypt_job_id": "enc-1",
            "status": "shortlisted", "note": "待看"})
        self.assertEqual(posted.status_code, 200)
        body = posted.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(set(body), {"ok", "record"})
        self.assertEqual(body["record"]["status"], "shortlisted")
        self.assertEqual(body["record"]["note"], "待看")
        self.assertTrue(body["record"]["updated_at"])

        listing = self.client.get("/api/tracking", params={"platform": "boss"})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json(), review_service.list_tracking("boss"))
        self.assertEqual(set(listing.json()), {"enc-1"})

    def test_tracking_errors_keep_200_and_ok_false(self):
        self._patch_runtime()

        missing = self.client.post("/api/tracking", json={"status": "applied"})
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json(), {"ok": False, "error": "缺少岗位 ID"})

        self.client.post("/api/tracking", json={
            "security_id": "sid-1", "encrypt_job_id": "enc-1",
            "status": "shortlisted"})
        invalid = self.client.post("/api/tracking", json={
            "security_id": "sid-1", "encrypt_job_id": "enc-1", "status": "done"})
        self.assertEqual(invalid.status_code, 200)
        self.assertFalse(invalid.json()["ok"])
        self.assertIn("非法状态", invalid.json()["error"])


if __name__ == "__main__":
    unittest.main()
