"""YS-12-C：待确认列表 / 逐项确认 / 全部暂停（界面行为 + 真接口冒烟）。

两层：

1. `TestApprovalsUi`：真跑 `ReviewPage.vue`（vite lib build + Playwright），
   `approvalApi` / `controlApi` / `reviewApi` / `emailApi` 全部是**桩**。
   断言的是界面行为，不代表真接口已联调：
   - 空态：没有待确认项且未暂停时整块面板不渲染（ADR-0024）；
   - 按目标（task_id）分组，平台账号 / 岗位 / 动作影响 / 过期时间逐项显示；
   - 信息不全（缺收件人 / 正文 / 附件清单）时确认**禁用**，点也点不动；
   - 主按钮写「确认发送这封邮件」，不默认选中；批准中禁用重复点击；
   - 拒绝、打开沟通各弹一次确认，确认前**一个请求都不发**；
   - 失败保留详情与错误码，`ALREADY_DECIDED` / `EXPIRED` 刷新列表且不谎称成功；
   - 「全部暂停」/「恢复派发」：恢复要二次确认，暂停后「新审批消费被拦」的提示可见。
   截图 `ys-12-approvals.png` / `ys-12-pause.png` 是**组件级 + 桩**，
   `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录，不是真桌面端。

2. `TestApprovalsRealHttpSmoke`：真后端（TestClient，ASGI 真 HTTP 语义），
   隔离数据目录，覆盖列表 / 申请 / 批准 / 拒绝 / 暂停 / 恢复的**字段形状**，
   并记录当前契约缺口：`approval` 不回传 `preview`，界面据此降级为
   「信息不全 → 禁用确认」，不猜正文。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'
TMP_BASE = Path('D:/tmp') if os.name == 'nt' else Path(tempfile.gettempdir())

JOBS = [
    {'title': '产品助理', 'company': '甲公司', 'salary': '8-12K', 'location': '杭州',
     'encrypt_job_id': 'e-1', 'security_id': 's-1',
     'contacts': {'email': 'zhangsan@example.com'}},
    {'title': '后端工程师', 'company': '乙公司', 'salary': '15-25K', 'location': '杭州',
     'encrypt_job_id': 'e-2', 'security_id': 's-2',
     'contacts': {'email': 'lisi@example.com'}},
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

FAR_FUTURE = 4102444800  # 2100-01-01，过期文案里的剩余时间不参与断言


def approval(**kwargs):
    """`GET /api/approvals` 的一条记录（字段对齐 `ApprovalService._public`）。"""
    base = {
        'id': 'a1',
        'task_id': 't1',
        'seq': 2,
        'draft_rev': 7,
        'digest': 'd' * 64,
        'status': 'pending',
        'expires_at': FAR_FUTURE,
        'decided_at': None,
        'decided_by': None,
        'consumed_at': None,
        'created_at': FAR_FUTURE - 900,
        'op': 'send_mail',
        'preview': {
            'to': ['hr@example.com'],
            'cc': ['cc@example.com'],
            'bcc': [],
            'subject': '应聘后端工程师',
            'body': '您好，我是张三。',
            'attachments': [{'name': '张三-简历.pdf', 'size': 1024}],
        },
    }
    base.update(kwargs)
    return base


@contextmanager
def bundle(root):
    """lib build 一次，返回 (browser, js, css)。产物留在内存里，不落盘。"""
    env = dict(os.environ, BOSS_DATA_DIR=str(root / 'data'),
               BOSS_APPDATA_DIR=str(root / 'app'))
    if not (WEBUI / 'node_modules/vite').exists():
        raise unittest.SkipTest('requires webui dependencies')
    script = """
        import { build } from 'vite';
        const [result] = await build({
          logLevel: 'error', define: { 'process.env.NODE_ENV': JSON.stringify('production') },
          build: { write: false, cssCodeSplit: false,
                   lib: { entry: 'scripts/ys12.js', formats: ['iife'], name: 'ys12' } },
          plugins: [{
            name: 'ys12-entry',
            resolveId(id) { if (id.endsWith('ys12.js')) return id; },
            load(id) { if (id.endsWith('ys12.js')) return %s; }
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
  const { approvalApi, controlApi, reviewApi, emailApi, engine } = ys12;
  engine.platforms = [
    { name: 'boss', display_name: 'BOSS 直聘', delivery_channel: 'chat' },
    { name: 'xhs', display_name: '小红书', delivery_channel: 'email' },
  ];
  engine.params.site = init.platform || 'boss';

  window.records = (init.records || []).slice();
  window.paused = !!init.paused;
  window.listFails = !!init.listFails;
  window.calls = { list: 0, decide: [], pauseAll: 0, resumeAll: 0, get: 0, focus: [], send: 0 };
  window.decideHold = !!init.decideHold;
  window.releaseDecide = null;
  window.decideQueue = (init.decideReplies || []).slice();

  emailApi.settings = async () => ({
    ok: true, user: 'zhangsan@example.com', sender_name: '张三',
    has_password: true, source: 'secrets',
  });
  reviewApi.getResults = async () => ({
    ok: true, jobs: init.jobs, file: 'jobs_2026-12-01.json',
    files: ['jobs_2026-12-01.json'],
  });
  reviewApi.getTracking = async () => ({});
  reviewApi.aiPlan = async () => ({ ok: true, exists: false, items: [] });
  reviewApi.focus = async (body) => { calls.focus.push(body); return { ok: true, chat: { ok: true } }; };
  reviewApi.emailSend = async () => { calls.send++; return { ok: true, task_id: 'x', total: 1 }; };

  controlApi.get = async () => { calls.get++; return { ok: true, paused: window.paused }; };
  controlApi.pauseAll = async () => {
    calls.pauseAll++; window.paused = true; return { ok: true, paused: true };
  };
  controlApi.resumeAll = async () => {
    calls.resumeAll++; window.paused = false; return { ok: true, paused: false };
  };

  approvalApi.list = async () => {
    calls.list++;
    if (window.listFails) {
      return { ok: false, code: 'HTTP_404', detail: 'Not Found', status: 404 };
    }
    return { ok: true, approvals: window.records };
  };
  approvalApi.decide = async (id, decision, draftRev) => {
    calls.decide.push([id, decision, draftRev]);
    if (window.decideHold) {
      await new Promise((resolve) => { window.releaseDecide = resolve; });
    }
    const reply = window.decideQueue.length ? window.decideQueue.shift() : null;
    if (reply && reply.ok === false) return reply;
    window.records = window.records.map((r) => (r.id === id
      ? { ...r, status: (reply && reply.status) || (decision === 'approve' ? 'approved' : 'rejected') }
      : r));
    return { ok: true, approval: window.records.find((r) => r.id === id) };
  };

  ys12.mount();
}
"""


@contextmanager
def page_with_approvals(bundle_, records=None, jobs=None, paused=False,
                        decide_hold=False, decide_replies=None, platform='boss',
                        list_fails=False):
    """一个干净页面：真实组件 + 桩接口；`calls` 记录每一种请求发了几次。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 1180, 'height': 940}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(INIT, {
            'jobs': JOBS if jobs is None else jobs,
            'records': records if records is not None else [],
            'paused': paused,
            'decideHold': decide_hold,
            'decideReplies': decide_replies,
            'platform': platform,
            'listFails': list_fails,
        })
        page.wait_for_timeout(150)
        yield page


def calls(page, name):
    return page.evaluate('calls[%s]' % json.dumps(name))


def panel(page):
    return page.inner_text('[data-testid=approvals-panel]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestApprovalsUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 空态 / 分组 / 明细 ──────────────────────────────────────────────
    def test_empty_state_hides_the_whole_panel(self):
        """ADR-0024：没有待确认项、也没暂停时，整块面板不渲染（不再留一行空态占地方）。"""
        with page_with_approvals(self.bundle) as page:
            self.assertEqual(page.locator('[data-testid=approvals-panel]').count(), 0)
            self.assertEqual(page.get_by_test_id('approvals-empty').count(), 0)
            self.assertEqual(page.get_by_test_id('approval-approve-a1').count(), 0)

    def test_paused_without_pending_still_shows_the_panel(self):
        """暂停中要照常显示：暂停状态和「恢复派发」不能被藏起来。"""
        with page_with_approvals(self.bundle, paused=True) as page:
            self.assertEqual(page.locator('[data-testid=approvals-panel]').count(), 1)
            self.assertEqual(page.inner_text('[data-testid=control-state]'), '已全部暂停')
            self.assertEqual(
                page.inner_text('[data-testid=approvals-empty]'), '没有需要确认的操作')

    def test_groups_by_target_and_shows_mail_detail(self):
        records = [
            approval(),
            approval(id='a2', task_id='t1'),
            approval(id='a3', task_id='t2', seq=3, op='open_chat'),
        ]
        with page_with_approvals(self.bundle, records=records) as page:
            self.assertEqual(calls(page, 'list'), 1)
            self.assertGreaterEqual(page.get_by_test_id('approval-group-t1').count(), 1)
            self.assertGreaterEqual(page.get_by_test_id('approval-group-t2').count(), 1)
            text = panel(page)
            # 每项都要有：平台账号（掩码）、岗位、动作影响、过期时间
            self.assertIn('BOSS 直聘', text)
            self.assertIn('zha***@example.com', text)
            self.assertNotIn('zhangsan@example.com', text)   # 账号不整段露出来
            self.assertIn('服务未返回目标岗位', text)         # 服务没给就说没有，不编
            self.assertIn('发送邮件（外部动作，发出后不能撤回）', text)
            self.assertIn('过期时间', text)
            # 邮件详情：收件人 / 抄送 / 密送 / 主题 / 正文 / 附件名+大小
            self.assertIn('hr@example.com', text)
            self.assertIn('cc@example.com', text)
            self.assertIn('应聘后端工程师', text)
            self.assertIn('您好，我是张三。', text)
            self.assertIn('张三-简历.pdf', text)
            self.assertIn('1024 字节', text)
            # 目标分组里带平台与计数
            self.assertIn('共 3 条', panel(page))

    # ── 信息不全：禁用确认，不默认选中 ──────────────────────────────────
    def test_incomplete_preview_disables_confirm_and_sends_nothing(self):
        records = [approval(preview={
            'to': ['hr@example.com'],
            'cc': [],
            'bcc': [],
            'subject': '',
            'body': '',
        })]
        with page_with_approvals(self.bundle, records=records) as page:
            incomplete = page.inner_text('[data-testid=approval-incomplete-a1]')
            self.assertIn('信息不全', incomplete)
            self.assertIn('主题', incomplete)
            self.assertIn('附件清单', incomplete)
            button = page.get_by_test_id('approval-approve-a1')
            self.assertTrue(button.is_disabled())
            self.assertEqual(button.inner_text(), '确认发送这封邮件')
            button.click(force=True)
            page.wait_for_timeout(120)
            self.assertEqual(calls(page, 'decide'), [])
            # 服务完全没回 preview 时同样禁用（当前真接口就是这种形态）
            records = [approval(preview=None)]
        with page_with_approvals(self.bundle, records=records) as page:
            self.assertTrue(page.get_by_test_id('approval-approve-a1').is_disabled())
            self.assertIn('动作预览', page.inner_text('[data-testid=approval-incomplete-a1]'))

    def test_complete_pending_card_is_not_pre_selected(self):
        with page_with_approvals(self.bundle, records=[approval()]) as page:
            page.wait_for_timeout(200)
            # 没有任何「自动批准」：不点按钮就不发 decide
            self.assertEqual(calls(page, 'decide'), [])
            self.assertEqual(calls(page, 'pauseAll'), 0)
            self.assertTrue(page.get_by_test_id('approval-approve-a1').is_enabled())

    # ── 批准：一次请求、按钮锁定、成功文案不夸张 ────────────────────────
    def test_approve_sends_one_request_and_waits_for_receipt(self):
        # 留一条待确认的：面板在「没有待确认项且未暂停」时会整块隐藏（ADR-0024），
        # 这里要看的是决定后的回执，所以让列表里还剩一件没处理的事。
        with page_with_approvals(self.bundle, records=[approval(), approval(id='a2')]) as page:
            page.get_by_test_id('approval-approve-a1').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'decide'), [['a1', 'approve', 7]])
            notice = page.inner_text('[data-testid=approval-notice-a1]')
            self.assertIn('已确认，等待执行', notice)
            self.assertIn('收到执行回执才算已发送', notice)
            self.assertNotIn('已发送', notice.replace('收到执行回执才算已发送', ''))
            # 决定之后重新读服务端列表，界面状态跟后端走
            self.assertGreaterEqual(calls(page, 'list'), 2)
            self.assertEqual(page.get_attribute('[data-testid=approval-card-a1]', 'data-status'),
                             'approved')

    def test_approve_button_is_locked_while_submitting(self):
        with page_with_approvals(self.bundle, records=[approval()], decide_hold=True) as page:
            page.get_by_test_id('approval-approve-a1').click()
            page.wait_for_timeout(80)
            self.assertTrue(page.get_by_test_id('approval-approve-a1').is_disabled())
            page.get_by_test_id('approval-approve-a1').click(force=True)
            page.wait_for_timeout(80)
            page.evaluate('window.releaseDecide()')
            page.wait_for_timeout(200)
            self.assertEqual(len(calls(page, 'decide')), 1)   # 重复点击没有第二次请求

    # ── 拒绝：二次确认，确认前不发请求 ──────────────────────────────────
    def test_reject_needs_confirmation_then_reports_not_executed(self):
        # 同上：留一条待确认的，面板才不会在拒绝成功后整块消失
        with page_with_approvals(self.bundle, records=[approval(), approval(id='a2')]) as page:
            page.get_by_test_id('approval-reject-a1').click()
            page.wait_for_timeout(120)
            dialog = page.get_by_test_id('approval-confirm-a1')
            self.assertIn('拒绝后这次动作不会执行', dialog.inner_text())
            self.assertEqual(calls(page, 'decide'), [])
            dialog.get_by_role('button', name='确认拒绝').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'decide'), [['a1', 'reject', 7]])
            self.assertIn('已拒绝，未执行', page.inner_text('[data-testid=approval-notice-a1]'))

    # ── 打开沟通：先确认，确认前零请求、不开新页 ────────────────────────
    def test_open_chat_requires_its_own_confirmation(self):
        # 没有可选岗位时（列表为空）也不能编一个 ID 出来
        with page_with_approvals(self.bundle, records=[approval(op='open_chat')],
                                 jobs=[]) as page:
            before_pages = len(page.context.pages)
            page.get_by_test_id('approval-chat-a1').click()
            page.wait_for_timeout(120)
            dialog = page.get_by_test_id('approval-confirm-a1')
            self.assertIn('确认打开沟通', dialog.inner_text())
            self.assertIn('留下沟通记录', dialog.inner_text())
            # 确认之前一个请求都不发，也没有提前打开页面
            self.assertEqual(calls(page, 'focus'), [])
            self.assertEqual(len(page.context.pages), before_pages)
            dialog.get_by_role('button', name='确认打开沟通').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'focus'), [])
            self.assertIn('先选一个岗位', page.inner_text('[data-testid=approval-notice-a1]'))

    def test_open_chat_uses_selected_job_after_confirm(self):
        with page_with_approvals(self.bundle, records=[approval(op='open_chat')]) as page:
            page.get_by_test_id('approval-chat-a1').click()
            page.get_by_test_id('approval-confirm-a1').get_by_role(
                'button', name='确认打开沟通').click()
            page.wait_for_timeout(200)
            self.assertEqual(len(calls(page, 'focus')), 1)
            self.assertEqual(calls(page, 'focus')[0]['encrypt_job_id'], 'e-1')
            self.assertIn('已打开沟通窗口', page.inner_text('[data-testid=approval-notice-a1]'))

    # ── 失败：保留详情 + 错误码 + 重试；已结束的刷新列表 ────────────────
    def test_already_decided_keeps_detail_and_refreshes_without_faking_success(self):
        replies = [{'ok': False, 'code': 'ALREADY_DECIDED',
                    'detail': '审批已处理', 'status': 409}]
        with page_with_approvals(self.bundle, records=[approval()], decide_replies=replies) as page:
            page.get_by_test_id('approval-approve-a1').click()
            page.wait_for_timeout(250)
            notice = page.inner_text('[data-testid=approval-notice-a1]')
            self.assertIn('ALREADY_DECIDED', notice)
            self.assertIn('审批已处理', notice)
            self.assertNotIn('已确认，等待执行', notice)
            self.assertGreaterEqual(calls(page, 'list'), 2)   # 刷新列表
            # 详情与编辑稿都还在：卡片仍然显示主题与正文
            text = panel(page)
            self.assertIn('应聘后端工程师', text)
            self.assertIn('您好，我是张三。', text)
            self.assertIn('重试', notice)

    def test_expired_refreshes_and_keeps_error_code(self):
        replies = [{'ok': False, 'code': 'EXPIRED',
                    'detail': '审批已过期，请重新预览', 'status': 410}]
        with page_with_approvals(self.bundle, records=[approval()], decide_replies=replies) as page:
            page.get_by_test_id('approval-approve-a1').click()
            page.wait_for_timeout(250)
            notice = page.inner_text('[data-testid=approval-notice-a1]')
            self.assertIn('EXPIRED', notice)
            self.assertIn('重新预览', notice)
            self.assertGreaterEqual(calls(page, 'list'), 2)

    def test_network_failure_is_reported_with_code(self):
        replies = [{'ok': False, 'code': 'NETWORK',
                    'detail': '连不上本地服务，这一步没有生效，稍后重试', 'status': 0}]
        with page_with_approvals(self.bundle, records=[approval()], decide_replies=replies) as page:
            page.get_by_test_id('approval-approve-a1').click()
            page.wait_for_timeout(200)
            notice = page.inner_text('[data-testid=approval-notice-a1]')
            self.assertIn('NETWORK', notice)
            self.assertIn('没有生效', notice)

    # ── 全部暂停 / 恢复 ────────────────────────────────────────────────
    def test_pause_all_stops_dispatch_and_shows_blocked_notice(self):
        with page_with_approvals(self.bundle, records=[approval()]) as page:
            self.assertEqual(page.inner_text('[data-testid=control-state]'), '派发进行中')
            self.assertEqual(page.get_by_test_id('control-note').count(), 0)
            page.get_by_test_id('control-pause').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'pauseAll'), 1)
            self.assertEqual(page.inner_text('[data-testid=control-state]'), '已全部暂停')
            note = page.inner_text('[data-testid=control-note]')
            self.assertIn('新的外部动作不会启动', note)
            self.assertIn('已发出的内容无法撤回', note)
            self.assertIn('PAUSED', note)          # 暂停后审批消费会被拦，提示要可见

    def test_resume_requires_second_confirmation(self):
        with page_with_approvals(self.bundle, records=[approval()], paused=True) as page:
            self.assertEqual(page.inner_text('[data-testid=control-state]'), '已全部暂停')
            page.get_by_test_id('control-resume').click()
            page.wait_for_timeout(120)
            dialog = page.get_by_test_id('control-confirm')
            self.assertIn('不会自动继续', dialog.inner_text())
            self.assertEqual(calls(page, 'resumeAll'), 0)       # 确认前不发请求
            page.get_by_test_id('control-confirm-resume').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'resumeAll'), 1)
            self.assertEqual(page.inner_text('[data-testid=control-state]'), '派发进行中')
            self.assertEqual(page.get_by_test_id('control-note').count(), 0)

    def test_list_failure_surfaces_error_code(self):
        """读列表失败：错误码必须看得见（面板因此才显示出来，ADR-0008 留痕）。"""
        with page_with_approvals(self.bundle, list_fails=True) as page:
            error = page.inner_text('[data-testid=approvals-error]')
            self.assertIn('HTTP_404', error)
            self.assertIn('刷新', error)
            # 修好后点「刷新」：错误消失，空态回到「整块面板不渲染」
            page.evaluate('() => { window.listFails = false; }')
            page.get_by_test_id('approvals-refresh').click()
            page.wait_for_timeout(200)
            self.assertEqual(page.locator('[data-testid=approvals-panel]').count(), 0)

    # ── 证据截图（隔离假数据 + 桩接口；组件级，不是真桌面端）────────────
    def test_capture_screenshots_when_requested(self):
        if os.environ.get('YS12_CAPTURE') != '1':
            self.skipTest('set YS12_CAPTURE=1 to refresh the screenshots')
        SHOTS.mkdir(parents=True, exist_ok=True)

        # 一、待确认：一条内容完整可确认，一条信息不全被禁用
        records = [
            approval(),
            approval(id='a2', task_id='t1', seq=3, draft_rev=8,
                     preview={'to': ['hr@example.com'], 'cc': [], 'bcc': [],
                              'subject': '', 'body': ''}),
            approval(id='a3', task_id='t2', seq=1, status='expired'),
        ]
        with page_with_approvals(self.bundle, records=records) as page:
            page.wait_for_timeout(200)
            page.screenshot(path=str(SHOTS / 'ys-12-approvals.png'), full_page=False)

        # 二、全部暂停：状态条 + 被拦提示
        with page_with_approvals(self.bundle, records=[approval()]) as page:
            page.get_by_test_id('control-pause').click()
            page.wait_for_timeout(200)
            page.screenshot(path=str(SHOTS / 'ys-12-pause.png'), full_page=False)


# ── 真接口冒烟（TestClient，真后端代码，隔离目录）────────────────────────
class TestApprovalsRealHttpSmoke(unittest.TestCase):
    """字段形状对齐 `webui/src/api.ts` 的 `ApprovalRecord` / `ControlStateResponse`。"""

    def setUp(self):
        from fastapi.testclient import TestClient

        from server import app as server_app
        from src.approval_service import ApprovalService
        from src.occupancy import Occupancy
        from src.task_service import TaskService

        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(
            dir=str(TMP_BASE), prefix='bh-echo-r7-ys12-ui-')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        data = root / 'data'
        data.mkdir()
        patcher = mock.patch.dict(os.environ, {
            'BOSS_DATA_DIR': str(data),
            'BOSS_APPDATA_DIR': str(root / 'appdata'),
            'PYTHONIOENCODING': 'utf-8',
        })
        patcher.start()
        self.addCleanup(patcher.stop)

        original_tasks = server_app._task_service
        original_approvals = server_app._approval_service
        server_app._task_service = TaskService(Occupancy())
        server_app._approval_service = ApprovalService()
        self.addCleanup(setattr, server_app, '_task_service', original_tasks)
        self.addCleanup(setattr, server_app, '_approval_service', original_approvals)
        self.client = TestClient(server_app.app)
        created = self.client.post('/api/tasks', json={
            'id': 't1', 'platform': 'p1', 'owner': 'manual',
            'steps': [{'action': 'prepare_mail'}, {'action': 'send_mail'}],
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.mail_op = {
            'kind': 'mail',
            'op': 'send_mail',
            'platform': 'xhs',
            'to': ['hr@example.com'],
            'cc': [],
            'bcc': [],
            'subject': '应聘后端工程师',
            'body': '您好，我是张三。',
            'attachments': [{'name': '张三-简历.pdf', 'size': 1024}],
        }

    def test_list_and_control_field_shapes(self):
        listed = self.client.get('/api/approvals')
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(set(listed.json()), {'ok', 'approvals'})
        self.assertEqual(listed.json()['approvals'], [])

        control = self.client.get('/api/control')
        self.assertEqual(control.status_code, 200, control.text)
        self.assertEqual(control.json(), {'ok': True, 'paused': False})

    def test_request_approve_pause_resume_shapes(self):
        requested = self.client.post('/api/approvals', json={
            'task_id': 't1', 'seq': 2, 'draft_rev': 7, 'op': self.mail_op,
        })
        self.assertEqual(requested.status_code, 200, requested.text)
        approval = requested.json()['approval']
        for key in ('id', 'task_id', 'seq', 'draft_rev', 'digest', 'status',
                    'expires_at', 'decided_at', 'decided_by', 'consumed_at', 'created_at'):
            self.assertIn(key, approval)
        self.assertEqual(approval['status'], 'pending')
        self.assertEqual(len(approval['digest']), 64)
        self.assertGreater(approval['expires_at'], approval['created_at'])
        # 契约缺口（R3 记录）：不回传 op/preview，界面据此禁用确认而不是猜正文
        self.assertNotIn('preview', approval)
        self.assertNotIn('op', approval)

        listed = self.client.get('/api/approvals', params={'task_id': 't1'}).json()
        self.assertEqual([row['id'] for row in listed['approvals']], [approval['id']])

        approved = self.client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={'decision': 'approve', 'draft_rev': 7},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        decided = approved.json()['approval']
        self.assertEqual(decided['status'], 'approved')
        self.assertEqual(decided['decided_by'], 'manual')
        self.assertIsInstance(decided['decided_at'], int)

        again = self.client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={'decision': 'reject', 'draft_rev': 7},
        )
        self.assertEqual(again.status_code, 409, again.text)
        self.assertEqual(again.json()['ok'], False)
        self.assertEqual(again.json()['code'], 'ALREADY_DECIDED')
        self.assertIn('error', again.json())      # 文案在 error，码在 code

        unknown = self.client.post('/api/approvals/a-nope/decide',
                                   json={'decision': 'approve', 'draft_rev': 1})
        self.assertEqual(unknown.status_code, 404, unknown.text)
        self.assertEqual(unknown.json()['code'], 'NOT_FOUND')

        paused = self.client.post('/api/control/pause_all', json={})
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json(), {'ok': True, 'paused': True})
        self.assertTrue(self.client.get('/api/control').json()['paused'])

        resumed = self.client.post('/api/control/resume_all', json={})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json(), {'ok': True, 'paused': False})
        self.assertFalse(self.client.get('/api/control').json()['paused'])

    def test_assistant_cannot_approve_or_resume(self):
        requested = self.client.post('/api/approvals', json={
            'task_id': 't1', 'seq': 2, 'draft_rev': 7, 'op': self.mail_op,
            'actor': 'assistant',
        })
        self.assertEqual(requested.status_code, 200, requested.text)
        approval = requested.json()['approval']

        denied = self.client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={'decision': 'approve', 'draft_rev': 7, 'actor': 'assistant'},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()['code'], 'FORBIDDEN')
        listed = self.client.get('/api/approvals').json()['approvals']
        self.assertEqual(listed[0]['status'], 'pending')      # 状态没被改动

        resume = self.client.post('/api/control/resume_all', json={'actor': 'assistant'})
        self.assertEqual(resume.status_code, 403, resume.text)
        self.assertEqual(resume.json()['code'], 'FORBIDDEN')


if __name__ == '__main__':
    unittest.main()
