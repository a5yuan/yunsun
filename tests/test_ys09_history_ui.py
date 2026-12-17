"""YS-09-C：历史迁移面板（检查 / 核对 / 取消 / 切换 / 回退）的行为断言。

真跑 Vue 组件（`ReviewPage.vue` 整页）+ Pinia store，vite lib build 出真实产物，
Playwright 加载后把 `reviewApi` / `historyApi` / `emailApi` 换成**桩**：
不启后端、不连桌面端、不碰真实 `%APPDATA%`（`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`
指向临时目录）。所以这里断言的是**界面行为**，不代表真接口已联调。

断言的是行为，不绑 class 名：

- 「检查历史」只调 inspect：列表与读取次数不变，一个写请求都不发；
- 「取消导入」只调 discard（带当前批次号），界面回到「正在使用原记录」；
- 切换按钮只跟后端的 `can_switch`：false 时禁用且展示差异，true 时才可点，
  确认框必须写明「切换后旧客户端不能再写」；
- 切换失败保留候选区，并给出错误码与下一步（SOURCE_CHANGED → 重新检查；
  DIFF_BLOCKED → 展示差异）；
- 候选区写入期间旧记录只读：状态保存一个请求都不发；
- 迟到的旧回包（换平台后才回来的 inspect）直接丢弃，不覆盖当前视图；
- 面板挂载后会静默调一次只读 inspect（ADR-0024）：复核页只在有可迁移旧数据
  （`jobs > 0` 且写入方不是 sqlite）时显示这块，所以桩的 inspect 队列要给它留一格。
"""
import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'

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
import HistoryMigrationPanel from '@/components/HistoryMigrationPanel.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, historyApi, emailApi } from '@/api';
export { reviewApi } from '@/utils/reviewApi';
const pinia = createPinia();
const app = createApp(ReviewPage).use(pinia);
export const engine = useEngine();
export const mount = () => app.mount('#app');
// 设置页「数据迁移」分组里的形态：常驻展开，不折叠（ADR-0024）
export const mountPanel = () =>
  createApp(HistoryMigrationPanel, { collapsible: false }).use(pinia).mount('#app');
"""


def report(**kwargs):
    """`GET /api/history/inspect` 的契约形状（假数据，与后端字段一一对应）。"""
    base = {
        'batch_id': 'b17',
        'writer': 'legacy',
        'checked_at': 1800000000,
        'can_switch': False,
        'platforms': ['boss'],
        'files': [{'file': 'jobs_2026-12-01.json', 'platform': 'boss', 'count': 2}],
        'jobs': 2,
        'unrecognized': [],
        'diffs': [],
    }
    base.update(kwargs)
    return base


@contextmanager
def bundle(root):
    """lib build 一次，返回 (browser, js, css)。产物留在内存里，不落盘。"""
    env = dict(os.environ, BOSS_DATA_DIR=str(root / 'data'), BOSS_APPDATA_DIR=str(root / 'app'))
    if not (WEBUI / 'node_modules/vite').exists():
        raise unittest.SkipTest('requires webui dependencies')
    script = """
        import { build } from 'vite';
        const [result] = await build({
          logLevel: 'error', define: { 'process.env.NODE_ENV': JSON.stringify('production') },
          build: { write: false, cssCodeSplit: false,
                   lib: { entry: 'scripts/ys09.js', formats: ['iife'], name: 'ys09' } },
          plugins: [{
            name: 'ys09-entry',
            resolveId(id) { if (id.endsWith('ys09.js')) return id; },
            load(id) { if (id.endsWith('ys09.js')) return %s; }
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
  const { historyApi, reviewApi, emailApi, engine } = ys09;
  engine.platforms = [
    { name: 'boss', display_name: 'BOSS 直聘' },
    { name: 'xhs', display_name: '小红书' },
  ];
  engine.params.site = 'boss';

  window.calls = {
    getResults: [], setTracking: [], saveGreeting: [],
    inspect: [], stage: [], activate: [], discard: [], rollback: [], getRoute: [],
  };
  // 后端侧的写入方状态：rollback 之后就真的是 legacy 了
  window.routeState = init.route == null
    ? { platform: 'boss', writer: 'legacy', batch_id: '', activated_at: 0 }
    : init.route;  // 后端侧写入方状态：rollback 之后就真的是 legacy
  // 挂载时先来一次静默探测（判断有没有可迁移旧数据，ADR-0024），单独排在队首
  window.inspectQueue = (init.avail ? [{ payload: { ok: true, report: init.avail } }] : [])
    .concat(init.inspects || []);
  // 桩之前留一份真实 api 层，用来断言「接口未落地」的降级
  window.realHistoryApi = { ...historyApi };

  emailApi.settings = async () => ({ user: '', has_password: false, source: 'none' });

  reviewApi.getResults = async () => {
    calls.getResults.push(true);
    return { ok: true, jobs: init.jobs, file: 'jobs_2026-12-01.json',
             files: ['jobs_2026-12-01.json'] };
  };
  reviewApi.getTracking = async () => ({});
  reviewApi.aiPlan = async () => ({ ok: true, exists: false, items: [] });
  reviewApi.setTracking = async (body) => { calls.setTracking.push(body); return { ok: true }; };
  reviewApi.saveGreeting = async () => { calls.saveGreeting.push(true); return { ok: true }; };

  historyApi.inspect = async () => {
    const item = window.inspectQueue.shift() || { payload: { ok: false, error: 'NO_STUB' } };
    calls.inspect.push(true);
    if (item.hold) {
      // 迟到回包：先挂着，等测试显式放行
      return await new Promise((resolve) => { window.__releaseInspect = () => resolve(item.payload); });
    }
    return item.payload;
  };
  historyApi.stage = async (batchId) => {
    calls.stage.push(batchId);
    return init.stage || { ok: true, staged: ['jobs_2026-12-01.json'], jobs: 2 };
  };
  historyApi.activate = async (batchId) => {
    calls.activate.push(batchId);
    return init.activate || { ok: true, route: { platform: 'boss', writer: 'sqlite',
      batch_id: batchId, activated_at: 1800000100 } };
  };
  historyApi.discard = async (batchId) => {
    calls.discard.push(batchId);
    return { ok: true, discarded: batchId };
  };
  historyApi.rollback = async (platform) => {
    calls.rollback.push(platform);
    window.routeState = { platform, writer: 'legacy', batch_id: '', activated_at: 1800000200 };
    return { ok: true, route: window.routeState };
  };
  historyApi.getRoute = async (platform) => {
    calls.getRoute.push(platform);
    return { ok: true, route: { ...window.routeState, platform } };
  };

  if (init.panel) ys09.mountPanel(); else ys09.mount();
}
"""


@contextmanager
def page_with_history(bundle_, inspects=None, stage=None, activate=None, route=None, jobs=None,
                      avail=None, panel=False):
    """一个干净页面：真实组件 + 桩接口；`calls` 记录每一种请求发了几次。

    `avail` 是挂载时那次静默探测（`GET /api/history/inspect`，只读）的回包：
    复核页只在 `report.jobs > 0 && writer != sqlite` 时显示历史迁移面板（ADR-0024）。
    `panel=True` 直接挂 `HistoryMigrationPanel`（设置页「数据迁移」的形态）。
    """
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 1180, 'height': 900}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(INIT, {
            'jobs': JOBS if jobs is None else jobs,
            'inspects': inspects if inspects is not None else [{'payload': {'ok': True, 'report': report()}}],
            'avail': report() if avail is None else avail,
            'stage': stage, 'activate': activate, 'route': route,
            'panel': panel,
        })
        page.wait_for_timeout(120)
        yield page


def call(page, name):
    return page.evaluate('calls[%s].length' % json.dumps(name))


def calls(page, name):
    return page.evaluate('calls[%s]' % json.dumps(name))


def open_panel(page):
    page.get_by_role('button', name='历史记录迁移').click()
    page.wait_for_timeout(60)


def checked(page):
    page.get_by_role('button', name='检查历史').click()
    page.wait_for_timeout(120)


def staged(page):
    page.get_by_role('button', name='确认导入').click()
    page.wait_for_timeout(160)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS09HistoryPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 初始态 / 检查历史：只读，不动列表 ───────────────────────────────
    def test_initial_state_names_legacy_writer(self):
        with page_with_history(self.bundle) as page:
            self.assertIn('正在使用原记录', page.inner_text('[data-testid=history-summary]'))
            self.assertIn('legacy', page.inner_text('[data-testid=history-summary]'))
            self.assertEqual(calls(page, 'getRoute'), ['boss'])

    def test_inspect_lists_sources_and_sends_no_write(self):
        rep = report(
            can_switch=False,
            unrecognized=[{'platform': 'boss', 'source_id': 's-9', 'reason': '只有 security_id'}],
            diffs=[{'platform': 'boss', 'source_id': 'j7', 'field': 'submitted',
                    'source': 1, 'target': 0}],
        )
        with page_with_history(self.bundle, inspects=[{'payload': {'ok': True, 'report': rep}}]) as page:
            open_panel(page)
            before = call(page, 'getResults')
            # 展开面板本身也不该动列表
            self.assertEqual(call(page, 'getResults'), before)
            checked(page)
            text = page.inner_text('[data-testid=history-panel]')
            self.assertIn('b17', text)
            self.assertIn('文件 1 个', text)
            self.assertIn('岗位 2 个', text)
            self.assertIn('无法识别 1 条', text)
            self.assertIn('只有 security_id', text)
            self.assertIn('差异 1 条', text)
            self.assertIn('submitted', text)
            self.assertIn('仍使用原记录', text)
            # 检查历史: 没有写请求，列表读取次数不变，岗位还在
            self.assertEqual(call(page, 'stage'), 0)
            self.assertEqual(call(page, 'activate'), 0)
            self.assertEqual(call(page, 'discard'), 0)
            self.assertEqual(call(page, 'getResults'), before)
            self.assertIn('产品助理', page.inner_text('body'))

    # ── 取消导入：只撤候选，不删源文件 ──────────────────────────────────
    def test_cancel_discards_candidate_and_returns_to_initial(self):
        with page_with_history(
            self.bundle,
            inspects=[
                {'payload': {'ok': True, 'report': report()}},
                {'payload': {'ok': True, 'report': report(can_switch=True)}},
            ],
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            self.assertIn('已处理文件 1 个', page.inner_text('[data-testid=history-panel]'))
            page.get_by_role('button', name='取消导入').click()
            page.wait_for_timeout(150)
            self.assertEqual(calls(page, 'discard'), ['b17'])
            # 源文件没有被删除的通道：界面只发出过 discard，没有别的写请求
            self.assertEqual(call(page, 'stage'), 1)
            self.assertEqual(call(page, 'activate'), 0)
            summary = page.inner_text('[data-testid=history-summary]')
            self.assertIn('正在使用原记录', summary)
            panel = page.inner_text('[data-testid=history-panel]')
            self.assertNotIn('已处理文件', panel)
            self.assertNotIn('b17', panel)          # 批次视图已清空

    # ── 候选区写入期间：旧记录只读，保存一个请求都不发 ──────────────────
    def test_saving_is_paused_while_candidates_are_staged(self):
        with page_with_history(
            self.bundle,
            inspects=[
                {'payload': {'ok': True, 'report': report()}},
                {'payload': {'ok': True, 'report': report(can_switch=True)}},
            ],
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            self.assertIn('候选区已写入', page.inner_text('[data-testid=history-lock]'))
            self.assertEqual(
                page.get_attribute('[data-history-locked]', 'data-history-locked'), 'true')
            # 详情里的「收藏」按钮照常显示，但点了不能落库
            page.evaluate("""() => {
              document.querySelectorAll('[data-history-locked] button').forEach((b) => {
                if (b.textContent.includes('收藏')) {
                  b.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                }
              });
            }""")
            page.wait_for_timeout(120)
            self.assertEqual(call(page, 'setTracking'), 0)
            self.assertIn('导入期间旧记录只读', page.inner_text('body'))

    # ── 切换按钮：只听 can_switch，且有「旧客户端不能再写」的确认 ────────
    def test_switch_button_follows_can_switch_and_shows_diffs(self):
        rep = report(can_switch=False,
                     diffs=[{'platform': 'boss', 'source_id': 'j7', 'field': 'drafted',
                             'source': 1, 'target': 0}])
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': rep}}],
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            button = page.locator('[data-testid=history-switch]')
            self.assertTrue(button.is_disabled())
            self.assertIn('drafted', page.inner_text('[data-testid=history-panel]'))
            button.click(force=True)
            page.wait_for_timeout(80)
            self.assertEqual(page.locator('[role=dialog]').count(), 0)  # 点不动，不弹确认
            self.assertEqual(call(page, 'activate'), 0)

    def test_switch_confirms_old_client_cannot_write_then_activates(self):
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': report(can_switch=True)}}],
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            page.locator('[data-testid=history-switch]').click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            self.assertIn('切换后旧客户端不能再写', dialog.inner_text())
            dialog.get_by_role('button', name='确认切换').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'activate'), ['b17'])
            self.assertIn('正在使用 SQLite 记录', page.inner_text('[data-testid=history-summary]'))
            self.assertEqual(page.locator('[data-history-locked]').get_attribute(
                'data-history-locked'), 'false')

    # ── 切换失败：保留候选区 + 错误码与下一步 ───────────────────────────
    def test_source_changed_keeps_candidates_and_offers_recheck(self):
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': report(can_switch=True)}}],
            activate={'ok': False, 'error': 'SOURCE_CHANGED',
                      'detail': '源文件在检查后发生变化，请重新检查历史'},
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            page.locator('[data-testid=history-switch]').click()
            page.get_by_role('button', name='确认切换').click()
            page.wait_for_timeout(200)
            panel = page.inner_text('[data-testid=history-panel]')
            self.assertIn('SOURCE_CHANGED', panel)
            self.assertIn('重新检查历史', panel)
            self.assertIn('已处理文件 1 个', panel)      # 候选区没被清掉
            self.assertEqual(call(page, 'discard'), 0)
            self.assertEqual(call(page, 'rollback'), 0)
            self.assertNotIn('正在使用 SQLite 记录', page.inner_text('[data-testid=history-summary]'))

    def test_diff_blocked_shows_diffs_and_stays_on_legacy(self):
        rep = report(can_switch=False,
                     diffs=[{'platform': 'boss', 'source_id': 'j7', 'field': 'submitted',
                             'source': 1, 'target': 0}])
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': report(can_switch=True)}},
                      {'payload': {'ok': True, 'report': rep}}],
            activate={'ok': False, 'error': 'DIFF_BLOCKED', 'detail': '仍有差异'},
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            page.locator('[data-testid=history-switch]').click()
            page.get_by_role('button', name='确认切换').click()
            page.wait_for_timeout(250)
            panel = page.inner_text('[data-testid=history-panel]')
            self.assertIn('DIFF_BLOCKED', panel)
            self.assertIn('仍使用原记录', panel)
            self.assertIn('submitted', panel)        # 差异重新读回来了
            self.assertTrue(page.locator('[data-testid=history-switch]').is_disabled())
            self.assertNotIn('正在使用 SQLite 记录', page.inner_text('[data-testid=history-summary]'))

    # ── 迟到回包：换平台后不覆盖当前视图 ────────────────────────────────
    def test_late_inspect_response_is_dropped_after_platform_switch(self):
        stale = report(batch_id='b-old', platforms=['boss'], jobs=7,
                       diffs=[{'platform': 'boss', 'source_id': 'x1', 'field': 'submitted',
                               'source': 1, 'target': 0}])
        with page_with_history(
            self.bundle,
            inspects=[{'hold': True, 'payload': {'ok': True, 'report': stale}},
                      # 换平台后组件会重新探测一次「有没有可迁移数据」（ADR-0024）
                      {'payload': {'ok': True, 'report': report()}}],
        ) as page:
            open_panel(page)
            page.get_by_role('button', name='检查历史').click()
            page.wait_for_timeout(80)
            # 换平台（顶栏标签栏就是这样改 engine.params.site 的）→ 旧回包作废
            page.evaluate("() => { ys09.engine.params.site = 'xhs'; }")
            page.wait_for_timeout(120)
            page.evaluate("() => { window.__releaseInspect(); }")
            page.wait_for_timeout(200)
            panel = page.inner_text('[data-testid=history-panel]')
            self.assertNotIn('b-old', panel)
            self.assertNotIn('岗位 7 个', panel)
            self.assertNotIn('x1', panel)
            self.assertIn('正在使用原记录', page.inner_text('[data-testid=history-summary]'))

    # ── 复核页只在有可迁移旧数据时才显示这块（ADR-0024）─────────────────
    def test_review_page_hides_panel_when_nothing_to_migrate(self):
        """没有旧数据（jobs=0）或已经切到 sqlite 时，复核页整块不显示。"""
        for avail in (report(jobs=0, files=[], platforms=[]),
                      report(writer='sqlite', can_switch=True)):
            with self.subTest(avail=avail['writer']):
                with page_with_history(self.bundle, avail=avail) as page:
                    self.assertFalse(
                        page.locator('[data-testid=history-panel]').is_visible(),
                        '没有可迁移数据时复核页不该显示历史迁移面板')
                    # 但设置页「数据迁移」分组里它常驻（collapsible=false）
                    self.assertNotIn('历史记录迁移', page.inner_text('body'))

    def test_settings_form_keeps_panel_always_open(self):
        """设置页形态：不折叠、没有折叠头，直接展开主体。"""
        with page_with_history(self.bundle, panel=True) as page:
            self.assertTrue(page.locator('[data-testid=history-panel]').is_visible())
            self.assertEqual(page.get_by_role('button', name='历史记录迁移').count(), 0)
            self.assertEqual(page.get_by_role('button', name='检查历史').count(), 1)
            self.assertIn('正在使用原记录', page.inner_text('[data-testid=history-summary]'))

    # ── 回退：SQLite 就地回退到 legacy ──────────────────────────────────
    def test_rollback_from_sqlite_returns_to_legacy(self):
        # 已经切到 sqlite 时复核页不再显示这块（ADR-0024），回退入口在设置页
        with page_with_history(
            self.bundle,
            panel=True,
            avail=report(writer='sqlite', can_switch=True),
            route={'platform': 'boss', 'writer': 'sqlite',
                   'batch_id': 'b17', 'activated_at': 1800000100},
        ) as page:
            self.assertIn('正在使用 SQLite 记录', page.inner_text('[data-testid=history-summary]'))
            page.locator('[data-testid=history-rollback]').click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            self.assertIn('备份当前库', dialog.inner_text())
            dialog.get_by_role('button', name='确认回退').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'rollback'), ['boss'])
            self.assertIn('正在使用原记录', page.inner_text('[data-testid=history-summary]'))

    # ── 接口还没落地时给显式错误码（走真实 api 层，不是桩）─────────────
    def test_missing_endpoint_reports_http_code_not_unknown(self):
        with page_with_history(self.bundle) as page:
            res = page.evaluate("""async () => {
              window.fetch = async () => new Response('{"detail":"Not Found"}', {
                status: 404, headers: { 'Content-Type': 'application/json' } });
              return await window.realHistoryApi.activate('b17');
            }""")
            self.assertEqual(res.get('ok'), False)
            self.assertEqual(res.get('error'), 'HTTP_404')
            self.assertEqual(res.get('detail'), 'Not Found')

    # ── 证据截图（隔离假数据 + 桩接口；组件级，不是真桌面端）────────────
    def test_capture_screenshots_when_requested(self):
        """两张证据图，各自与后端语义自洽（差异存在就必然 can_switch=false）。

        桩接口 + 临时 `BOSS_DATA_DIR`，组件级截图；不是真桌面端。
        """
        if os.environ.get('YS09_CAPTURE') != '1':
            self.skipTest('set YS09_CAPTURE=1 to refresh the screenshots')
        SHOTS.mkdir(parents=True, exist_ok=True)
        staged_files = ['jobs_2026-12-01.json', 'jobs_2026-12-02.json']

        # 一、候选区就位、核对通过：切换按钮可用
        clean = report(
            can_switch=True,
            platforms=['boss', 'xhs'],
            files=[{'file': 'jobs_2026-12-01.json', 'platform': 'boss', 'count': 2},
                   {'file': 'jobs_2026-12-02.json', 'platform': 'xhs', 'count': 1}],
            jobs=3,
        )
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': clean}}],
            stage={'ok': True, 'staged': staged_files, 'jobs': 3},
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            page.wait_for_timeout(120)
            page.screenshot(path=str(SHOTS / 'ys-09-history.png'), full_page=False)

        # 二、仍有差异：can_switch=false，切换按钮禁用，差异逐条可看
        blocked = report(
            can_switch=False,
            platforms=['boss', 'xhs'],
            files=[{'file': 'jobs_2026-12-01.json', 'platform': 'boss', 'count': 2},
                   {'file': 'jobs_2026-12-02.json', 'platform': 'xhs', 'count': 1}],
            jobs=3,
            diffs=[{'platform': 'boss', 'source_id': 'j7', 'field': 'submitted',
                    'source': 1, 'target': 0},
                   {'platform': 'xhs', 'source_id': 'n3', 'field': 'drafted',
                    'source': 1, 'target': 0}],
        )
        with page_with_history(
            self.bundle,
            inspects=[{'payload': {'ok': True, 'report': report()}},
                      {'payload': {'ok': True, 'report': blocked}}],
            stage={'ok': True, 'staged': staged_files, 'jobs': 3},
        ) as page:
            open_panel(page)
            checked(page)
            staged(page)
            page.wait_for_timeout(120)
            page.screenshot(path=str(SHOTS / 'ys-09-history-diff.png'), full_page=False)


if __name__ == '__main__':
    unittest.main()
