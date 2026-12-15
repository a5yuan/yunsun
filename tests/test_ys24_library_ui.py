"""YS-24 UI：「查已有岗位」入口的筛选 / 游标 / 空态行为断言。

真跑 Vue 组件 + Pinia store，**不启后端**：vite lib build 出真实产物，Playwright
加载后把 `libraryApi.jobs` / `libraryApi.detail` 换成桩。断言的是**界面契约**：
筛选参数怎么传、游标什么时候重置、空态怎么分、清空筛选会不会把已读到的数据清掉。

1. 筛选条件原样进 `GET /api/library/jobs`（q 去首尾空格 / 来源 / 状态）；
   「求职进展 · 已投递」带入 `status=submitted`（按钮 + 运行期事件两条路）；
2. 游标加载更多带上一页 `next_cursor`、按 `job_id` 去重；筛选变更重置游标从第一页读；
3. 空态分两种：「还没有岗位」（引导去找新岗位）vs「当前筛选没有结果」（提示放宽条件）；
4. 清空筛选**不清数据**：条件归零并重新读全量，回包前旧列表还在；
5. 列表展示的是岗位更新时间（列头写死），不冒充投递时间；迟到回包按代际丢弃。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys24_library_ui.py -q
    YS24_SHOTS=1 python -m pytest tests/test_ys24_library_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-24-library.png`（组件级 Playwright，
非 WebView2；列表数据全部是桩，隔离目录只在 build 时用，见 `bundle()`）。
"""
import json
import os
import subprocess
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'

FILE = 'jobs_2026-12-14_demo.json'

PLATFORMS = [
    {'name': 'boss', 'display_name': 'BOSS 直聘'},
    {'name': 'xhs', 'display_name': '小红书'},
]


def job(job_id, *, title='后端工程师', company='甲公司', platform='boss',
        updated_at=1_800_000_000, status='submitted', submitted=True,
        drafted=False, claim_state=None):
    return {
        'job_id': job_id, 'platform': platform, 'source_id': job_id,
        'title': title, 'company': company, 'updated_at': updated_at,
        'submitted': submitted, 'drafted': drafted, 'claim_state': claim_state,
        'status': status,
    }


ITEMS = [
    job('job-1', title='后端工程师', company='甲公司', status='submitted'),
    job('job-2', title='产品助理', company='乙公司', status='drafted',
        submitted=False, drafted=True),
    job('job-3', title='数据分析师', company='丙公司', status='unknown',
        submitted=False, claim_state='unknown'),
]

ENTRY = """
import { createApp, h } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import JobsPage from '@/pages/JobsPage.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, libraryApi } from '@/api';
const pinia = createPinia();
const app = createApp({ name: 'Host', render: () => h(JobsPage) }).use(pinia);
export const engine = useEngine();
export const mount = () => app.mount('#app');
"""


@contextmanager
def bundle(root):
    """lib build 一次，返回 (browser, payload)。产物留在内存里，不落盘。"""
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


@contextmanager
def page_at(bundle_, items=None, total=None, next_cursor=None, viewport=(1180, 760)):
    """一个干净页面：真实组件 + 桩接口。`__listCalls` 记每次调用的参数。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """({platforms, items, total, next_cursor, file}) => {
              const { api, libraryApi, engine } = ys24;
              engine.platforms = platforms;
              engine.params.site = 'boss';
              api.getResults = async () => ({ jobs: [], file, files: [file] });

              window.__items = items;
              window.__total = total === null ? items.length : total;
              window.__next = next_cursor;
              window.__listCalls = [];
              window.__detailCalls = [];
              // 桩：照真实接口契约回包（items / total / next_cursor）
              libraryApi.jobs = async (p) => {
                window.__listCalls.push(JSON.parse(JSON.stringify(p || {})));
                // 真实接口会按 status 过滤；桩也必须过滤，否则截图里「已投递」
                // 筛选下列表还混着草稿/待核实，证据自相矛盾。
                const status = p && p.status;
                const rows = !status ? window.__items : window.__items.filter((x) => {
                  if (status === 'submitted') return !!x.submitted;
                  if (status === 'drafted') return !!x.drafted;
                  if (status === 'unknown') return x.claim_state === 'unknown';
                  return true;
                });
                return { ok: true, items: rows, total: status ? rows.length : window.__total, next_cursor: status ? null : window.__next };
              };
              libraryApi.detail = async (id) => {
                window.__detailCalls.push(id);
                return { ok: true, detail: { job_id: id, platform: 'boss', submitted: false,
                                             can_open_original: false } };
              };
              ys24.mount();
            }""",
            {'platforms': PLATFORMS, 'items': items if items is not None else ITEMS,
             'total': total, 'next_cursor': next_cursor, 'file': FILE},
        )
        page.wait_for_timeout(80)
        yield page


def open_library(page):
    page.locator('[data-testid=entry-existing]').click()
    page.wait_for_timeout(100)


def last_call(page):
    return page.evaluate('__listCalls[__listCalls.length - 1]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS24LibraryUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # 1. 筛选参数 + 已投递带入 ──────────────────────────────────────────
    def test_filters_go_into_query_params_and_submitted_is_carried_in(self):
        with page_at(self.bundle) as page:
            open_library(page)
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 3)
            self.assertEqual(page.evaluate('__listCalls.length'), 1)
            first = page.evaluate('__listCalls[0]')
            self.assertNotIn('cursor', first)
            self.assertEqual(first.get('q', ''), '')

            # q 去首尾空格后进参数
            page.locator('[data-testid=library-q]').fill('  甲公司  ')
            page.locator('[data-testid=library-search]').click()
            page.wait_for_timeout(80)
            self.assertEqual(last_call(page)['q'], '甲公司')

            # 来源
            page.locator('[data-testid=library-platform]').select_option('xhs')
            page.wait_for_timeout(80)
            self.assertEqual(last_call(page)['platform'], 'xhs')

            # 状态
            page.locator('[data-testid=library-status]').select_option('drafted')
            page.wait_for_timeout(80)
            self.assertEqual(last_call(page)['status'], 'drafted')

            # 「求职进展 · 已投递」带入 status=submitted（按钮这条路）
            page.locator('[data-testid=library-submitted-shortcut]').click()
            page.wait_for_timeout(80)
            self.assertEqual(last_call(page)['status'], 'submitted')

            # 运行期事件这条路（YS-27 求职进展页 dispatch）
            page.locator('[data-testid=library-status]').select_option('')
            page.wait_for_timeout(80)
            page.evaluate("""() => window.dispatchEvent(
                new CustomEvent('boss:library-filter', { detail: { status: 'submitted' } }))""")
            page.wait_for_timeout(80)
            self.assertEqual(last_call(page)['status'], 'submitted')
            self.assertEqual(
                page.input_value('[data-testid=library-status]'), 'submitted')

    def test_list_shows_updated_at_and_never_pretends_it_is_delivered_at(self):
        with page_at(self.bundle) as page:
            open_library(page)
            head = page.inner_text('thead')
            self.assertIn('岗位更新时间', head)
            self.assertNotIn('投递时间', head)
            row = page.locator('[data-testid=library-row]').first
            # 1800000000 = 2027-01-15 16:00 UTC → 本地时间因时区而异，只认格式
            text = row.inner_text()
            self.assertRegex(text, r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}')
            # 状态徽标如实显示
            self.assertIn('已投递', text)
            self.assertIn('草稿', page.locator('[data-testid=library-row]').nth(1).inner_text())
            self.assertIn('待核实', page.locator('[data-testid=library-row]').nth(2).inner_text())

    # 2. 游标加载更多 + 筛选变更重置游标 ────────────────────────────────
    def test_cursor_load_more_passes_cursor_dedupes_and_resets_on_filter_change(self):
        page1 = ITEMS
        page2 = [job('job-3', title='数据分析师', company='丙公司', status='unknown',
                     submitted=False, claim_state='unknown'),
                 job('job-4', title='算法工程师', company='丁公司', status='submitted')]
        with page_at(self.bundle, items=page1, total=4, next_cursor='cur-1') as page:
            open_library(page)
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 3)
            more = page.locator('[data-testid=library-load-more]')
            self.assertEqual(more.count(), 1)

            # 下一页回包：带 cursor，按 job_id 去重（job-3 已在第一页）
            page.evaluate("""(page2) => {
              window.__items = page2; window.__next = null;
              const orig = ys24.libraryApi.jobs;
              ys24.libraryApi.jobs = async (p) => {
                window.__listCalls.push(JSON.parse(JSON.stringify(p || {})));
                return { ok: true, items: page2, total: 4, next_cursor: null };
              };
            }""", page2)
            more.click()
            page.wait_for_timeout(100)
            self.assertEqual(last_call(page)['cursor'], 'cur-1')
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 4)
            self.assertEqual(page.locator('[data-testid=library-row]').first.get_attribute('data-job-id'), 'job-1')
            self.assertEqual(page.locator('[data-testid=library-load-more]').count(), 0)

            # 筛选变更：重置游标，从第一页读
            page.locator('[data-testid=library-platform]').select_option('xhs')
            page.wait_for_timeout(100)
            call = last_call(page)
            self.assertNotIn('cursor', call)
            self.assertEqual(call['platform'], 'xhs')

    # 3. 空态区分 ─────────────────────────────────────────────────────
    def test_empty_states_distinguish_no_jobs_from_no_filter_match(self):
        with page_at(self.bundle, items=[], total=0, next_cursor=None) as page:
            open_library(page)
            none = page.locator('[data-testid=library-empty-none]')
            self.assertEqual(none.count(), 1)
            self.assertIn('找新岗位', none.inner_text())
            self.assertEqual(page.locator('[data-testid=library-empty-filtered]').count(), 0)

            page.locator('[data-testid=library-q]').fill('不存在的岗位')
            page.locator('[data-testid=library-search]').click()
            page.wait_for_timeout(80)
            filtered = page.locator('[data-testid=library-empty-filtered]')
            self.assertEqual(filtered.count(), 1)
            self.assertIn('放宽条件', filtered.inner_text())
            self.assertEqual(page.locator('[data-testid=library-empty-none]').count(), 0)

    # 4. 清空筛选不清数据 ──────────────────────────────────────────────
    def test_clearing_filters_keeps_existing_data_until_new_page_arrives(self):
        with page_at(self.bundle) as page:
            open_library(page)
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 3)

            page.locator('[data-testid=library-q]').fill('甲公司')
            page.locator('[data-testid=library-search]').click()
            page.wait_for_timeout(80)

            # 挂起下一次读取：清空筛选时已读到的列表必须还在（不清成白屏）
            page.evaluate("""() => {
              window.__pending = [];
              ys24.libraryApi.jobs = (p) => new Promise((r) => window.__pending.push({ p, r }));
            }""")
            page.locator('[data-testid=library-clear]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.input_value('[data-testid=library-q]'), '')
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 3)
            pending = page.evaluate('__pending[0].p')
            self.assertNotIn('cursor', pending)
            self.assertEqual(pending.get('q', ''), '')
            self.assertEqual(pending.get('status', ''), '')
            self.assertEqual(pending.get('platform', ''), '')

            # 回包到了才替换
            page.evaluate("""() => {
              const all = window.__pending[0].r;
              all({ ok: true, items: window.__items, total: window.__total, next_cursor: null });
            }""")
            page.wait_for_timeout(80)
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 3)

    # 5. 迟到的旧筛选回包不得混进新筛选 ────────────────────────────────
    def test_late_list_response_from_old_filter_is_discarded(self):
        with page_at(self.bundle) as page:
            open_library(page)
            page.evaluate("""() => {
              window.__pending = [];
              ys24.libraryApi.jobs = (p) => new Promise((r) => window.__pending.push({ p, r }));
            }""")
            # 第一次查询挂起（旧筛选 q=旧）
            page.locator('[data-testid=library-q]').fill('旧')
            page.locator('[data-testid=library-search]').click()
            page.wait_for_timeout(40)
            # 换筛选（来源改成 xhs）→ 旧回包作废，新查询发起
            page.locator('[data-testid=library-platform]').select_option('xhs')
            page.wait_for_timeout(40)
            stale = page.evaluate('__pending[0].p')
            self.assertEqual(stale['q'], '旧')
            self.assertNotIn('platform', {k: v for k, v in stale.items() if v})
            self.assertEqual(page.evaluate('__pending[1].p.platform'), 'xhs')
            page.evaluate("""() => {
              window.__pending[1].r({ ok: true, items: [ {job_id: 'job-new', platform: 'xhs',
                source_id: 'job-new', title: '新岗位', company: '新公司', updated_at: 1800000000,
                submitted: true, drafted: false, claim_state: null, status: 'submitted' } ],
                total: 1, next_cursor: null });
            }""")
            page.wait_for_timeout(80)
            # 旧筛选的迟到回包这时才到：不能渲染
            page.evaluate("""() => {
              window.__pending[0].r({ ok: true, items: [ {job_id: 'job-old', platform: 'boss',
                source_id: 'job-old', title: '旧岗位', company: '旧公司', updated_at: 1700000000,
                submitted: true, drafted: false, claim_state: null, status: 'submitted' } ],
                total: 1, next_cursor: null });
            }""")
            page.wait_for_timeout(80)
            self.assertEqual(page.locator('[data-testid=library-row]').count(), 1)
            self.assertIn('新岗位', page.locator('[data-testid=library-row]').first.inner_text())
            self.assertNotIn('旧岗位', page.inner_text('[data-testid=library-list]'))


@unittest.skipIf(playwright is None, 'requires Playwright')
@unittest.skipUnless(os.environ.get('YS24_SHOTS') == '1',
                     'set YS24_SHOTS=1 to refresh screenshot')
class TestYS24Screenshot(unittest.TestCase):
    """组件级截图（非 WebView2），列表数据全部是桩。"""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_ys24_library_screenshot(self):
        with page_at(self.bundle) as page:
            open_library(page)
            page.locator('[data-testid=library-status]').select_option('submitted')
            page.wait_for_timeout(120)
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-24-library.png'
            page.screenshot(path=str(path), full_page=False)
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
