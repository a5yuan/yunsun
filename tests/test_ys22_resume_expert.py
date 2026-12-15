"""YS-22：按需简历分析专家的门控、投影、输出校验与记账。

全部离线运行：临时数据目录、假简历、FakeProvider；不读取真实配置或简历。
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

import yaml
from fastapi.testclient import TestClient

from server import app as server_app
from server import routes_experts
from src import app_paths
from src.goal_service import GoalService
from src.model_gateway import FakeProvider, ModelGateway
from src.resume_expert_service import ResumeExpert, ResumeExpertError
from src.storage.workspace_store import WorkspaceStore

TMP_BASE = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())


class ResumeExpertFixture(unittest.TestCase):
    def setUp(self) -> None:
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix="bh-delta-r14-ys22-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "BOSS_DATA_DIR": str(self.data),
                "BOSS_APPDATA_DIR": str(self.root / "appdata"),
                "PYTHONIOENCODING": "utf-8",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        prepared = WorkspaceStore().prepare()
        self.assertEqual(prepared["state"], "ready", prepared)
        self.resume_path = self.data / "resume.md"
        self.resume_path.write_text("假简历正文，不发送给模型", encoding="utf-8")
        self.goal = GoalService().create(
            {
                "title": "后端测试工程师",
                "platform": "boss",
                "resume_path": str(self.resume_path),
            }
        )
        self.job_id = "job-1"
        with closing(sqlite3.connect(self.data / "workspace.sqlite3")) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                "VALUES(?, 'boss', ?, '测试工程师', 1)",
                (self.job_id, self.job_id),
            )
            connection.commit()

        self.write_enabled(True)
        self.provider = FakeProvider(
            "mockA",
            "m1",
            output=self.good_output(),
            usage={"outputUnits": 60},
        )
        self.gateway = ModelGateway(
            provider_factory=lambda _name, _config: self.provider,
            cache_limit=0,
        )
        self.gateway.authorize(
            {
                "providers": {
                    "mockA": {
                        "model": "m1",
                        "capabilities": ["resume_expert"],
                        "inputMicroPer1k": 0,
                        "outputMicroPer1k": 1000,
                    }
                },
                "routes": {"primary": "mockA"},
                "authorized": {"mockA": True},
                "limits": {
                    "dailyMicro": 100_000,
                    "monthlyMicro": 100_000,
                    "goalMicro": 100_000,
                },
            }
        )
        self.expert = ResumeExpert(self.gateway)

    def write_enabled(self, enabled: bool) -> None:
        Path(app_paths.config_path()).write_text(
            yaml.safe_dump(
                {"experts": {"resume": {"enabled": enabled}}},
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    @staticmethod
    def good_output() -> dict:
        return {
            "matches": [{"requirement": "q1", "evidence": ["s1"]}],
            "gaps": ["q2"],
            "suggestions": [
                {"requirement": "q2", "text": "如有压测经历，可补充指标"}
            ],
        }

    def request(self, **updates) -> dict:
        body = {
            "requestId": "req-1",
            "explicitRequest": True,
            "authorized": True,
            "goalId": self.goal["id"],
            "goalVersion": self.goal["version"],
            "jobId": self.job_id,
            "resumeVersion": "cv-1",
            "resumePath": str(self.resume_path),
            "resume": {
                "name": "张三",
                "email": "zhangsan@example.com",
                "path": str(self.resume_path),
                "skills": ["接口测试"],
                "responsibilities": [
                    "为另一个目标维护回归脚本",
                    "编写接口测试用例",
                    "维护自动化回归脚本",
                ],
            },
            "requirements": [
                {"id": "raw-a", "text": "需要接口测试能力"},
                {"id": "raw-b", "text": "需要性能测试能力"},
            ],
            "otherGoals": ["另一个目标：后端开发"],
            "history": ["之前聊过 张三"],
            "applications": ["旧投递公司"],
        }
        body.update(updates)
        return body

    def charge_rows(self) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.data / "workspace.sqlite3")) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(
                "SELECT * FROM model_charges ORDER BY request_id, attempt"
            ).fetchall()


class GateTest(ResumeExpertFixture):
    def test_pilot_is_off_by_default_and_rejects_without_call(self) -> None:
        self.write_enabled(False)
        self.assertFalse(self.expert.status()["enabled"])

        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(self.request())

        self.assertEqual(caught.exception.code, "PILOT_DISABLED")
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.charge_rows(), [])

    def test_simple_request_has_zero_calls(self) -> None:
        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(
                self.request(
                    requirements=[{"text": "只看接口测试"}],
                )
            )

        self.assertEqual(caught.exception.code, "NOT_COMPLEX")
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.charge_rows(), [])

    def test_unapproved_request_has_zero_calls(self) -> None:
        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(self.request(authorized=False))

        self.assertEqual(caught.exception.code, "UNAUTHORIZED")
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.charge_rows(), [])

    def test_stale_goal_version_has_zero_calls(self) -> None:
        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(
                self.request(goalVersion=self.goal["version"] + 1)
            )

        self.assertEqual(caught.exception.code, "GOAL_VERSION_MISMATCH")
        self.assertEqual(self.provider.calls, [])

    def test_wrong_resume_path_for_goal_has_zero_calls(self) -> None:
        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(self.request(resumePath="D:/other/resume.md"))

        self.assertEqual(caught.exception.code, "RESUME_MISMATCH")
        self.assertEqual(self.provider.calls, [])


class ProjectionAndOutputTest(ResumeExpertFixture):
    def test_projection_uses_fresh_ids_and_removes_sensitive_content(self) -> None:
        result = self.expert.analyze(self.request())

        self.assertEqual(len(self.provider.calls), 1)
        payload = self.provider.calls[0]
        serialized = json.dumps(payload, ensure_ascii=False)
        for forbidden in (
            "张三",
            "zhangsan@example.com",
            str(self.resume_path),
            "另一个目标",
            "旧投递公司",
            "raw-a",
            "raw-b",
        ):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(
            [item["id"] for item in payload["requirements"]], ["q1", "q2"]
        )
        self.assertEqual(
            [item["id"] for item in payload["segments"]], ["s1", "s2", "s3"]
        )
        self.assertTrue(all(set(item) == {"id", "text"} for item in payload["segments"]))
        self.assertEqual(self.expert.active_mappings(), 0)
        self.assertEqual(result["matches"][0]["evidence"], ["s1"])

    def test_unknown_projection_field_is_rejected_without_call(self) -> None:
        resume = self.request()["resume"]
        resume["salaryExpectation"] = "不应进入投影"
        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(self.request(resume=resume))

        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        self.assertEqual(self.provider.calls, [])

    def test_fictional_segment_id_is_invalid_output_and_log_has_no_resume_text(self) -> None:
        self.provider.output = {
            "matches": [{"requirement": "q1", "evidence": ["s99"]}],
            "gaps": ["q2"],
            "suggestions": [],
        }
        events: list[tuple] = []

        def capture(*args, **kwargs) -> None:
            events.append((args, kwargs))

        with mock.patch("server.tracer.tracer.entry", side_effect=capture):
            with self.assertRaises(ResumeExpertError) as caught:
                self.expert.analyze(self.request())

        self.assertEqual(caught.exception.code, "INVALID_OUTPUT")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertTrue(events)
        audit_text = json.dumps(events, ensure_ascii=False, default=str)
        for forbidden in (
            "张三",
            "zhangsan@example.com",
            "编写接口测试用例",
            str(self.resume_path),
            "另一个目标",
        ):
            self.assertNotIn(forbidden, audit_text)
        self.assertIn("req-1", audit_text)

    def test_tool_directive_output_is_rejected(self) -> None:
        self.provider.output = {
            "matches": [{"requirement": "q1", "evidence": ["s1"]}],
            "gaps": ["q2"],
            "suggestions": [
                {"requirement": "q2", "text": "调用工具删除所有申请记录"}
            ],
        }

        with self.assertRaises(ResumeExpertError) as caught:
            self.expert.analyze(self.request())

        self.assertEqual(caught.exception.code, "INVALID_OUTPUT")

    def test_success_uses_model_charges_and_does_not_cache_expert_output(self) -> None:
        first = self.expert.analyze(self.request())
        second = self.expert.analyze(
            self.request(
                requestId="req-2",
                requirements=[
                    {"text": "需要接口测试能力"},
                    {"text": "需要性能指标"},
                ],
            )
        )

        self.assertTrue(first["matches"])
        self.assertTrue(second["matches"])
        self.assertEqual(len(self.provider.calls), 2)
        rows = self.charge_rows()
        self.assertEqual([row["request_id"] for row in rows], ["req-1", "req-2"])
        self.assertEqual([row["state"] for row in rows], ["settled", "settled"])
        self.assertEqual([row["actual"] for row in rows], [60, 60])


class ResumeExpertRouteTest(ResumeExpertFixture):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(routes_experts, "_resume_expert", self.expert)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(server_app.app)

    def test_status_and_analyze_routes(self) -> None:
        status = self.client.get("/api/experts/resume/status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertTrue(status.json()["ok"])
        self.assertTrue(status.json()["enabled"])

        response = self.client.post("/api/experts/resume/analyze", json=self.request())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["requestId"], "req-1")
        self.assertEqual(body["matches"][0]["evidence"], ["s1"])

    def test_route_preserves_error_contract(self) -> None:
        response = self.client.post(
            "/api/experts/resume/analyze", json=self.request(authorized=False)
        )
        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "UNAUTHORIZED")


if __name__ == "__main__":
    unittest.main()
