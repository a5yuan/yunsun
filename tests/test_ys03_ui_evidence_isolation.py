"""UI 证据脚本的隔离护栏（AGENTS.md「测试数据隔离」是硬约束）。

`scripts/ui_evidence.py` 会启动真窗口并抓图，图会被提交进公开仓库。这条测试
不启动 GUI，只验证它**在启动 GUI 之前**就把三件事做对：

1. 数据 / 凭据 / WebView2 缓存都被指到临时目录，不碰真实 ``%APPDATA%``；
2. 假 config / 假岗位里的邮箱、公司、姓名全是示例值；
3. 截图目录只允许是 ``docs/screenshots/ui-audit-2026-12-14``。
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    path = ROOT / 'scripts' / 'ui_evidence.py'
    spec = importlib.util.spec_from_file_location('ui_evidence', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestUiEvidenceIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_script()

    def test_all_user_dirs_stay_inside_temp_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = self.mod.prepare_root(root)
            for key in ('data', 'appdata', 'roaming'):
                self.assertTrue(Path(paths[key]).is_relative_to(root), key)

            env = self.mod.child_env(paths)
            # 应用自己的路径覆盖
            self.assertEqual(Path(env['BOSS_DATA_DIR']), root / 'data')
            self.assertEqual(Path(env['BOSS_APPDATA_DIR']), root / 'appdata')
            # pywebview 的 localStorage / WebView2 缓存目录也要隔离
            self.assertEqual(Path(env['APPDATA']), root / 'roaming')
            self.assertIn('--remote-debugging-port=9333',
                          env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'])
            # 真实用户目录不应出现在这些变量里
            real_appdata = os.path.expandvars(r'%APPDATA%\yunsun')
            self.assertNotIn(real_appdata, env['BOSS_APPDATA_DIR'])
            self.assertNotIn(real_appdata, env['APPDATA'])

    def test_fake_config_and_jobs_use_example_values_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = self.mod.prepare_root(root)
            config = (Path(paths['data']) / 'config.yaml').read_text(encoding='utf-8')
            self.assertIn('C:/Users/demo/', config)
            self.assertNotIn(os.path.expanduser('~'), config)

            jobs = self.mod.fake_jobs()
            blob = json.dumps(jobs, ensure_ascii=False)
            self.assertIn('zhangsan@example.com', blob)
            self.assertIn('张三', blob)
            self.assertIn('（虚构）', blob)
            for job in jobs:
                email = (job.get('contacts') or {}).get('email', '')
                self.assertTrue(email.endswith('@example.com'), email)
                self.assertNotIn('@', job.get('company', ''))

    def test_screenshots_go_to_the_audit_folder_and_script_does_not_use_build_flag(self):
        source = (ROOT / 'scripts' / 'ui_evidence.py').read_text(encoding='utf-8')
        # 产物只进 docs/screenshots/ui-audit-2026-12-14，别写到仓库别处
        self.assertIn("docs' / 'screenshots' / 'ui-audit-2026-12-14'", source)
        # run_gui.py --build 会 copytree(webui/dist) 而 vite 产物直接在 server/static，
        # 实测 FileNotFoundError；脚本改为自己 npm run build 后以 prod 启动。
        self.assertNotIn("'--build'", source)


if __name__ == '__main__':
    unittest.main()
