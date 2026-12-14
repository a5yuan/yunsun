"""YS-04：读取失败不能被当成正常空结果。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TestResultsReadError(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.out = root / "data"
        self.out.mkdir()
        env = patch.dict(os.environ, BOSS_DATA_DIR=str(self.out), BOSS_APPDATA_DIR=str(root / "app"))
        env.start()
        self.addCleanup(env.stop)
        from server.app import api_results

        self.results = api_results
        self.latest = self.out / "jobs_2026-12-11.json"

    def test_no_file_and_empty_list_keep_original_shape(self):
        self.assertEqual(self.results(output_dir=str(self.out)), {"jobs": [], "file": None, "files": []})
        self.latest.write_bytes(b"[]")
        self.assertEqual(self.results(output_dir=str(self.out)), {
            "jobs": [], "file": self.latest.name, "files": [self.latest.name],
        })

    def test_bad_selected_file_preserves_selection_and_does_not_taint_latest(self):
        old = self.out / "jobs_2026-12-10.json"
        old.write_bytes(b"[{")
        self.latest.write_bytes(b'[{"title":"demo"}]')
        files = [self.latest.name, old.name]
        with patch("server.app.get_config", return_value={"output_dir": str(self.out)}):
            self.assertEqual(self.results(platform="boss", date="2026-12-10"), {
                "jobs": [], "file": old.name, "files": files, "read_error": True,
            })
            self.assertEqual(self.results(platform="boss"), {
                "jobs": [{"title": "demo"}], "file": self.latest.name, "files": files,
            })

    def test_unreadable_file(self):
        self.latest.touch()
        with patch("server.app.open", side_effect=PermissionError("denied")):
            self.assertEqual(self.results(output_dir=str(self.out)), {
                "jobs": [], "file": self.latest.name, "files": [self.latest.name], "read_error": True,
            })
