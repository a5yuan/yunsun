"""ADR-0024：复核页邮件通道的「手动勾选才发」与「按 AI 分降序」。

真跑 `ReviewPage.vue`（vite lib build + Playwright），`reviewApi` / `emailApi` /
`historyApi` 全部是**桩**，数据目录指向临时目录。断言的是界面行为：

- 只有邮件通道（`delivery_channel: 'email'`）才显示勾选框；
- AI 计划判 `planned` **不再**自动进待发队列：不勾时按钮是「发送所选邮件」且禁用；
- 勾了带邮箱的才计数，按钮变「发送所选邮件 N」；
- 勾了没邮箱的不计数（发送时跳过并提示）；
- 列表默认按 AI 分降序（没打分的排最后）。
"""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'

JOBS = [
    # 三条都有邮箱，AI 分不同 → 列表顺序应变成 丙(90) / 甲(70) / 乙(没打分)
    {'title': '甲岗位', 'company': '甲公司', 'salary': '8-12K',
     'encrypt_job_id': 'e-1', 'security_id': 's-1',
     'contacts': {'email': 'zhangsan@example.com'}},
    {'title': '乙岗位', 'company': '乙公司', 'salary': '15-25K',
     'encrypt_job_id': 'e-2', 'security_id': 's-2',
     'contacts': {'email': 'lisi@example.com'}},
    {'title': '丙岗位', 'company': '丙公司', 'salary': '20-30K',
     'encrypt_job_id': 'e-3', 'security_id': 's-3',
     'contacts': {'email': 'wangwu@example.com'}},
]

AI_ITEMS = [
    {'encrypt_job_id': 'e-1', 'score': 70, 'verdict': 'apply',
     'status': 'planned', 'dispatch': 'todo', 'greeting': '你好'},
    {'encrypt_job_id': 'e-3', 'score': 90, 'verdict': 'apply',
     'status': 'planned', 'dispatch': 'todo', 'greeting': '你好'},
]

ENTRY = """
import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import ReviewPage from '@/pages/ReviewPage.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { approvalApi, controlApi, emailApi, historyApi } from '@/api';
export { reviewApi } from '@/utils/reviewApi';
const pinia = createPinia();
const app = createApp(ReviewPage).use(pinia);
export const engine = useEngine();
export const mount = () => app.mount('#app');
"""


@contextmanager
def bundle(root):
    env = dict(os.environ, BOSS_DATA_DIR=str(root / 'data'), BOSS_APPDATA_DIR=str(root / 'app'))
    if not (WEBUI / 'node_modules/vite').exists():
        raise unittest.SkipTest('requires webui dependencies')
    script = """
        import { build } from 'vite';
        const [result] = await build({
          logLevel: 'error', define: { 'process.env.NODE_ENV': JSON.stringify('production') },
          build: { write: false, cssCodeSplit: false,
                   lib: { entry: 'scripts/ys24.js', formats: ['iife'], name: 'ys24' } },
          plugins: [{
            name: 'ys24-entry',
            resolveId(id) { if (id.endsWith('ys24.js')) return id; },
            load(id) { if (id.endsWith('ys24.js')) return %s; }
          }]
        });
        const code = result.output.find(o => o.type === 'chunk').code;
        const css = result.output.filter(o => o.type === 'asset').map(o => o.source).join('\\n');
        process.stdout.write(JSON.stringify({ code, css }));
    """ % repr(ENTRY)
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         cwd=WEBUI, env=env, check=True, stdout=subprocess.PIPE)
    payload = json.loads(out.stdout.decode('utf-8'))
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            raise unittest.SkipTest('requires Playwright Chromium')
        with pw.chromium.launch(env=env) as browser:
            yield browser, payload


INIT = """
(init) => {
  const { reviewApi, emailApi, historyApi, engine } = ys24;
  engine.platforms = [
    { name: 'boss', display_name: 'BOSS 直聘', delivery_channel: 'chat' },
    { name: 'xhs', display_name: '小红书', delivery_channel: 'email' },
  ];
  engine.params.site = init.platform;

  window.calls = { send: [] };
  window.confirmAnswer = true;
  window.confirm = () => window.confirmAnswer;

  emailApi.settings = async () => ({
    ok: true, user: 'zhangsan@example.com', has_password: true, source: 'secrets',
  });
  historyApi.inspect = async () => ({ ok: false, error: 'NO_SOURCE' });
  historyApi.getRoute = async (platform) => ({
    ok: true, route: { platform, writer: 'legacy', batch_id: '', activated_at: 0 },
  });

  reviewApi.getResults = async () => ({
    ok: true, jobs: init.jobs, file: 'jobs_2026-12-17_x.json',
    files: ['jobs_2026-12-17_x.json'],
  });
  reviewApi.getTracking = async () => (init.tracking || {});
  reviewApi.aiPlan = async () => ({ ok: true, exists: true, items: init.aiItems });
  reviewApi.emailSend = async (body) => {
    calls.send.push(body);
    return { ok: false, error: 'STUB' };
  };

  ys24.mount();
}
"""


@contextmanager
def page_with_review(bundle_, platform='xhs', jobs=None, ai_items=None, tracking=None):
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 1180, 'height': 900}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(INIT, {
            'platform': platform,
            'jobs': JOBS if jobs is None else jobs,
            'aiItems': AI_ITEMS if ai_items is None else ai_items,
            'tracking': tracking or {},
        })
        page.wait_for_timeout(150)
        yield page


def row_titles(page):
    return page.evaluate("""() => Array.from(
      document.querySelectorAll('[role=listbox] [role=option] .t')
    ).map((el) => el.textContent.trim())""")


def send_button(page):
    return page.locator('button.mail-send')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestReviewManualSend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── AI 计划不再自动进待发队列 ────────────────────────────────────────
    def test_planned_items_do_not_auto_enter_the_send_queue(self):
        with page_with_review(self.bundle) as page:
            button = send_button(page)
            self.assertEqual(button.inner_text().strip(), '发送所选邮件')
            self.assertTrue(button.is_disabled())
            self.assertEqual(page.get_by_test_id('job-check').count(), len(JOBS))

    def test_checking_jobs_arms_the_send_button(self):
        with page_with_review(self.bundle) as page:
            button = send_button(page)
            checks = page.get_by_test_id('job-check')
            checks.nth(0).click()
            page.wait_for_timeout(80)
            self.assertEqual(button.inner_text().strip(), '发送所选邮件 1')
            self.assertTrue(button.is_enabled())
            self.assertEqual(checks.nth(0).get_attribute('aria-checked'), 'true')
            checks.nth(1).click()
            page.wait_for_timeout(80)
            self.assertEqual(button.inner_text().strip(), '发送所选邮件 2')
            # 再点一次取消勾选
            checks.nth(0).click()
            page.wait_for_timeout(80)
            self.assertEqual(button.inner_text().strip(), '发送所选邮件 1')

    def test_checked_job_without_mail_is_not_counted(self):
        jobs = [
            {'title': '有邮箱', 'encrypt_job_id': 'e-1', 'security_id': 's-1',
             'contacts': {'email': 'zhangsan@example.com'}},
            {'title': '没邮箱', 'encrypt_job_id': 'e-2', 'security_id': 's-2',
             'contacts': {}},
        ]
        with page_with_review(self.bundle, jobs=jobs, ai_items=[]) as page:
            # 默认「只看有邮箱」开着，先把没邮箱的那条放出来
            page.get_by_test_id('filter-toggle').click()
            page.locator('.mail-chip').click()
            page.wait_for_timeout(120)
            checks = page.get_by_test_id('job-check')
            self.assertEqual(checks.count(), 2)
            checks.nth(1).click()          # 勾没邮箱的那条
            page.wait_for_timeout(80)
            self.assertEqual(send_button(page).inner_text().strip(), '发送所选邮件')
            self.assertTrue(send_button(page).is_disabled())
            checks.nth(0).click()          # 再勾带邮箱的
            page.wait_for_timeout(80)
            self.assertEqual(send_button(page).inner_text().strip(), '发送所选邮件 1')

    def test_send_only_checked_jobs_with_mail(self):
        with page_with_review(self.bundle) as page:
            page.get_by_test_id('job-check').nth(0).click()
            page.wait_for_timeout(80)
            send_button(page).click()
            page.wait_for_timeout(200)
            sent = page.evaluate('calls.send')
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]['job_ids'], ['e-3'])   # 分最高的那条排第一

    def test_applied_jobs_cannot_be_checked_or_sent(self):
        """重新采到已投的旧笔记：勾选框禁用，不进「发送所选邮件」。"""
        tracking = {'e-1': {'status': 'applied'}}
        with page_with_review(self.bundle, tracking=tracking) as page:
            # 按 AI 分降序：丙(90, e-3) / 甲(70, e-1 已投) / 乙(没打分, e-2)
            checks = page.get_by_test_id('job-check')
            self.assertEqual(checks.nth(1).get_attribute('aria-disabled'), 'true')
            checks.nth(1).click(force=True)   # aria-disabled 的控件即使被强点也不该生效
            page.wait_for_timeout(80)
            self.assertEqual(checks.nth(1).get_attribute('aria-checked'), 'false')
            self.assertEqual(send_button(page).inner_text().strip(), '发送所选邮件')
            self.assertTrue(send_button(page).is_disabled())

    # ── 邮件预览入口默认可见（不再藏在「筛选」折叠面板里）────────────────
    def test_email_preview_button_is_visible_without_opening_filter(self):
        with page_with_review(self.bundle) as page:
            self.assertEqual(page.get_by_test_id('filter-panel').count(), 0)
            btn = page.get_by_test_id('email-preview-btn')
            self.assertEqual(btn.count(), 1)
            self.assertEqual(btn.inner_text().strip(), '邮件预览')

    # ── 列表按 AI 分降序 ────────────────────────────────────────────────
    def test_list_is_sorted_by_ai_score_desc(self):
        with page_with_review(self.bundle) as page:
            self.assertEqual(row_titles(page), ['丙岗位', '甲岗位', '乙岗位'])

    # ── 站内沟通通道不受影响：没有勾选框，按钮仍是「批量填」 ──────────────
    def test_chat_channel_keeps_batch_fill_without_checkboxes(self):
        with page_with_review(self.bundle, platform='boss') as page:
            self.assertEqual(page.get_by_test_id('job-check').count(), 0)
            self.assertEqual(page.locator('button.mail-send').count(), 0)
            self.assertEqual(page.get_by_role('button', name='批量填').count(), 1)

    # ── 顶部简化：平台/文件/薪资/排除词收进「筛选」折叠面板 ──────────────
    def test_filter_panel_is_collapsed_by_default(self):
        with page_with_review(self.bundle) as page:
            self.assertEqual(page.get_by_test_id('filter-panel').count(), 0)
            page.get_by_test_id('filter-toggle').click()
            page.wait_for_timeout(80)
            panel = page.get_by_test_id('filter-panel')
            self.assertEqual(panel.count(), 1)
            self.assertIn('只看有邮箱', panel.inner_text())


if __name__ == '__main__':
    unittest.main()
