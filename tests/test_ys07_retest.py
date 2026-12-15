"""YS-07 复测脚本回归：隔离夹具、5 人表格、4/5 判定、不覆盖旧记录。

只跑 ``--dry-run`` 与纯函数/证据写入；不启动 GUI、不联网、不读写真实 ``%APPDATA%``。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_PROJECT_ROOT, "scripts")
_SCRIPT = os.path.join(_SCRIPTS, "onboarding_retest.py")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import onboarding_retest as retest  # noqa: E402

_EXPECTED_HEADERS = ["编号", "确认秒/开始秒", "步骤/必填数", "卡点原话/提示", "独立通过"]
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class Ys07RetestDryRunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ys07-test-")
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

    def _run_dry(self, iso_root: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for key in (
            "BOSS_DATA_DIR",
            "BOSS_APPDATA_DIR",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "TEMP",
            "TMP",
        ):
            env.pop(key, None)
        env.update(
            {
                "APPDATA": self.sentinel_appdata,
                "LOCALAPPDATA": self.sentinel_localappdata,
                "USERPROFILE": self.sentinel_userprofile,
                "BOSS_DATA_DIR": self.sentinel_boss_data,
                "BOSS_APPDATA_DIR": self.sentinel_boss_appdata,
                "TEMP": self.temp_root,
                "TMP": self.temp_root,
                "PYTHONIOENCODING": "utf-8",
            }
        )
        return subprocess.run(
            [sys.executable, _SCRIPT, "--dry-run", "--root", iso_root],
            cwd=_PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_dry_run_creates_five_isolated_workspaces_and_no_real_writes(self):
        iso = os.path.join(self.root, "iso")
        proc = self._run_dry(iso)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("不是真人复测结果", out)
        self.assertIn("不产生达标判定", out)
        self.assertNotIn("达标（", out)
        for pid in ("P01", "P02", "P03", "P04", "P05"):
            root = os.path.join(iso, pid)
            self.assertTrue(os.path.isdir(root), pid)
            self.assertTrue(os.path.isfile(os.path.join(root, "data", "config.yaml")))
            self.assertTrue(os.path.isdir(os.path.join(root, "appdata")))
            jobs = os.path.join(root, "data", "output", "boss")
            self.assertEqual(len(os.listdir(jobs)), 1)
            self.assertTrue(os.listdir(jobs)[0].endswith(".json"))
        # 表格列 + 5 行参与者
        self.assertIn("| " + " | ".join(_EXPECTED_HEADERS) + " |", out)
        for pid in ("P01", "P02", "P03", "P04", "P05"):
            self.assertRegex(out, rf"\| {pid} \|")
        # 假数据只允许 example.com（配置与岗位文件）
        domains = set()
        for pid in ("P01", "P02", "P03", "P04", "P05"):
            root = os.path.join(iso, pid)
            config = open(os.path.join(root, "data", "config.yaml"), encoding="utf-8").read()
            jobs_dir = os.path.join(root, "data", "output", "boss")
            jobs_name = os.listdir(jobs_dir)[0]
            jobs = open(os.path.join(jobs_dir, jobs_name), encoding="utf-8").read()
            domains |= set(_EMAIL_RE.findall(config + jobs))
        self.assertTrue(domains)
        self.assertEqual(domains, {"example.com"})
        # 真实 APPDATA 哨兵目录未被写入
        for sentinel in (
            self.sentinel_appdata,
            self.sentinel_localappdata,
            self.sentinel_boss_data,
            self.sentinel_boss_appdata,
        ):
            self.assertEqual(os.listdir(sentinel), [])

    def test_dry_run_refuses_non_empty_root(self):
        iso = os.path.join(self.root, "iso")
        os.makedirs(os.path.join(iso, "P01"))
        with open(os.path.join(iso, "P01", "keep.txt"), "w", encoding="utf-8") as fh:
            fh.write("x")
        proc = self._run_dry(iso)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝覆盖", proc.stderr)


class Ys07VerdictTest(unittest.TestCase):
    def test_independent_pass_requires_all_gates(self):
        self.assertEqual(retest.evaluate("12", "20", "无", True)[0], True)
        self.assertEqual(retest.evaluate("12", "180", "无", True)[0], True)
        self.assertEqual(retest.evaluate("12", "181", "无", True)[0], False)
        self.assertEqual(retest.evaluate("12", "未启动", "无", True)[0], False)
        self.assertEqual(retest.evaluate("缺失", "20", "无", True)[0], False)
        self.assertEqual(retest.evaluate("12", "20", "83s：“这步点哪？”", True)[0], False)
        self.assertEqual(retest.evaluate("12", "20", "无", False)[0], False)

    def test_helped_is_forced_fail_even_if_facilitator_says_yes(self):
        passed, reason = retest.evaluate("12", "20", "60s：“这里怎么选？”", True)
        self.assertFalse(passed)
        self.assertIn("被指导", reason)

    def test_threshold_is_four_of_five(self):
        self.assertIn("达标（4/5", retest.verdict(4, 5))
        self.assertIn("未达标（3/5", retest.verdict(3, 5))
        self.assertIn("不足 5 人", retest.verdict(5, 4))


class Ys07EvidenceTest(unittest.TestCase):
    def test_write_evidence_keeps_both_verdicts_and_never_overwrites(self):
        with tempfile.TemporaryDirectory(prefix="ys07-ev-") as tmp:
            with mock.patch.object(retest, "EVIDENCE_DIR", tmp):
                meta = {
                    "version": "0.4.0",
                    "os": "test-os",
                    "scaling": "125%",
                    "facilitator": "主持人",
                    "notes": "无",
                    "participants": "P01, P02, P03, P04, P05",
                }
                def rows(passed: int):
                    return [
                        retest.RetestRow(
                            f"P0{i+1}",
                            "0-20 / 12",
                            "3 步 / 2",
                            "无",
                            "通过" if i < passed else "不通过（超时（200s > 180s））",
                        )
                        for i in range(5)
                    ]

                p1 = retest.write_evidence(meta, rows(4), [], [])
                p2 = retest.write_evidence(meta, rows(3), [], [])
                self.assertNotEqual(p1, p2)
                self.assertTrue(os.path.isfile(p1))
                self.assertTrue(os.path.isfile(p2))
                first = open(p1, encoding="utf-8").read()
                second = open(p2, encoding="utf-8").read()
                self.assertIn("达标（4/5", first)
                self.assertIn("未达标（3/5", second)
                self.assertIn("修复清单", second)
                self.assertTrue(os.path.basename(p1).startswith("ys07-retest-"))
                self.assertEqual(len(os.listdir(tmp)), 2)


if __name__ == "__main__":
    unittest.main()
