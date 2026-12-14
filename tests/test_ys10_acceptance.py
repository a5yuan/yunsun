"""YS-10 黑盒验收入口。

整段行为在 ``scripts/check_ys10.py`` 里跑：脚本自己设置临时
``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``，只经 HTTP（TestClient）调用
``/api/goals``，不 import 目标服务内部实现。后端未实现时跳过并说明缺口；
接口存在后，任何一条契约行为不满足都会让本用例失败。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_ys10.py"


class Ys10AcceptanceTest(unittest.TestCase):
    def test_black_box_acceptance(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--json"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )

        payload = None
        for line in reversed(completed.stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                payload = candidate
                break

        self.assertIsNotNone(
            payload,
            "验收脚本没有输出 JSON："
            f"stdout={completed.stdout[-1000:]} stderr={completed.stderr[-1000:]}",
        )
        if payload.get("implemented") is False:
            self.skipTest(payload.get("error") or "YS-10 后端接口尚未实现")

        failures = [
            check for check in payload.get("checks", []) if not check.get("ok")
        ]
        self.assertEqual(
            completed.returncode,
            0,
            "YS-10 黑盒验收失败："
            + json.dumps(failures or payload, ensure_ascii=False),
        )
        self.assertTrue(payload.get("ok"), payload)
        self.assertGreaterEqual(len(payload.get("checks", [])), 8, payload)


if __name__ == "__main__":
    unittest.main()
