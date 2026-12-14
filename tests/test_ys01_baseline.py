"""YS-01 dry-run 回归：隔离、夹具契约、表格列与失败行保留。

只跑 ``--dry-run``：不启动 GUI、不联网。临时目录、APPDATA 和 BOSS_* 覆盖都
放在本用例自己的 ``TemporaryDirectory`` 里，结束后整体删除。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_PROJECT_ROOT, "scripts", "onboarding_baseline.py")
_EXPECTED_HEADERS = [
    "人次/任务",
    "起止秒/确认秒",
    "步骤/必填名",
    "求助时刻与原话",
    "中断原因/结果",
]
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class Ys01BaselineDryRunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ys01-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.temp_root = os.path.join(self.root, "temp")
        self.sentinel_appdata = os.path.join(self.root, "real-appdata")
        self.sentinel_localappdata = os.path.join(self.root, "real-localappdata")
        self.sentinel_userprofile = os.path.join(self.root, "real-userprofile")
        self.sentinel_boss_data = os.path.join(self.root, "real-boss-data")
        self.sentinel_boss_appdata = os.path.join(self.root, "real-boss-appdata")
        for path in (
            self.temp_root,
            self.sentinel_appdata,
            self.sentinel_localappdata,
            self.sentinel_userprofile,
            self.sentinel_boss_data,
            self.sentinel_boss_appdata,
        ):
            os.makedirs(path, exist_ok=True)

    def _run_dry(self) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for key in (
            "BOSS_DATA_DIR",
            "BOSS_APPDATA_DIR",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "TEMP",
            "TMP",
            "TMPDIR",
        ):
            env.pop(key, None)
        env.update(
            {
                "TEMP": self.temp_root,
                "TMP": self.temp_root,
                "TMPDIR": self.temp_root,
                "APPDATA": self.sentinel_appdata,
                "LOCALAPPDATA": self.sentinel_localappdata,
                "USERPROFILE": self.sentinel_userprofile,
                "BOSS_DATA_DIR": self.sentinel_boss_data,
                "BOSS_APPDATA_DIR": self.sentinel_boss_appdata,
                "PYTHONIOENCODING": "utf-8",
            }
        )
        return subprocess.run(
            [sys.executable, _SCRIPT, "--dry-run"],
            cwd=_PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=60,
        )

    def _extract(self, label: str, output: str) -> str:
        match = re.search(
            rf"^{re.escape(label)}:\s*(.+?)\s*$", output, flags=re.MULTILINE
        )
        self.assertIsNotNone(match, f"输出里缺少 {label}:\n{output}")
        return match.group(1).strip()

    def _assert_under(self, path: str, parent: str) -> None:
        norm_path = os.path.normcase(os.path.abspath(path))
        norm_parent = os.path.normcase(os.path.abspath(parent))
        self.assertTrue(
            norm_path == norm_parent
            or norm_path.startswith(norm_parent + os.sep),
            f"{path} 不在隔离目录 {parent} 下",
        )

    def test_dry_run_is_isolated_and_records_failure_rows(self):
        result = self._run_dry()
        self.assertEqual(
            result.returncode,
            0,
            f"dry-run 退出码非 0\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        out = result.stdout
        self.assertIn("dry-run = 脚本自检，不是真人基线", out)

        data_dir = self._extract("BOSS_DATA_DIR", out)
        appdata_dir = self._extract("BOSS_APPDATA_DIR", out)
        config_path = self._extract("FAKE_CONFIG", out)
        jobs_path = self._extract("FAKE_JOBS", out)
        table_path = self._extract("DRY_RUN_TABLE", out)
        workspace = os.path.dirname(data_dir)

        self._assert_under(data_dir, self.temp_root)
        self._assert_under(appdata_dir, self.temp_root)
        self._assert_under(workspace, self.temp_root)
        self.assertTrue(os.path.isdir(data_dir), data_dir)
        self.assertTrue(os.path.isdir(appdata_dir), appdata_dir)
        self.assertTrue(os.path.isfile(config_path), config_path)
        self.assertTrue(os.path.isfile(jobs_path), jobs_path)
        self.assertTrue(os.path.isfile(table_path), table_path)

        with open(config_path, "r", encoding="utf-8") as fh:
            raw_config = fh.read()
        config = yaml.safe_load(raw_config)
        self.assertEqual(config["email"]["user"], "zhangsan@example.com")
        self.assertEqual(config["email"]["sender_name"], "张三")
        self.assertEqual(config["email"]["host"], "smtp.example.com")
        self.assertTrue(config["ai"]["resume_path"].startswith("C:/Users/demo/"))
        self.assertNotIn("{{", raw_config, "假配置里不应出现 secret 占位符")

        with open(jobs_path, "r", encoding="utf-8") as fh:
            raw_jobs = fh.read()
        jobs = json.loads(raw_jobs)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(len({job["encrypt_job_id"] for job in jobs}), 2)
        for job in jobs:
            email = job["contacts"]["email"]
            self.assertTrue(email.endswith("@example.com"), email)
        self.assertEqual(set(_EMAIL_RE.findall(raw_jobs)), {"example.com"})
        self.assertEqual(
            len({job["company"] for job in jobs}), 2, "两条假岗位要有不同公司名"
        )

        table_lines = [line for line in out.splitlines() if line.startswith("|")]
        self.assertGreaterEqual(len(table_lines), 2 + 3)
        header = [
            cell.strip()
            for cell in table_lines[0].strip().strip("|").split("|")
        ]
        self.assertEqual(header, _EXPECTED_HEADERS)
        separator = [
            cell.strip()
            for cell in table_lines[1].strip().strip("|").split("|")
        ]
        self.assertEqual(separator, ["---"] * len(_EXPECTED_HEADERS))

        rows = [
            [cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in table_lines[2:]
        ]
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(len(row), len(_EXPECTED_HEADERS))
        self.assertTrue(any("180" in row[1] for row in rows), rows)
        self.assertTrue(any("失败" in row[4] for row in rows), rows)
        self.assertTrue(any("超时" in row[4] for row in rows), rows)
        table_text = "\n".join(table_lines)
        self.assertNotIn("已保存", table_text)
        self.assertNotIn("已启动", table_text)

        with open(table_path, "r", encoding="utf-8") as fh:
            self.assertIn(table_text, fh.read())

        for sentinel in (
            self.sentinel_appdata,
            self.sentinel_localappdata,
            self.sentinel_userprofile,
            self.sentinel_boss_data,
            self.sentinel_boss_appdata,
        ):
            self.assertEqual(
                os.listdir(sentinel), [], f"不应写入隔离目录之外的 {sentinel}"
            )


if __name__ == "__main__":
    unittest.main()
