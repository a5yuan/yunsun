"""YS-26-A：岗位详情分栏（只读本地快照）的行为断言。

真跑 Vue 组件 + Pinia store，**不启后端**：vite lib build 出真实产物，Playwright
加载后只把 `api.getResults` 换成桩（岗位数据是桩，不是真接口 —— 工单里
`GET /api/library/jobs/{id}/detail` 仍被 YS-15/23/24 阻塞）。

断言的是**行为**，不绑 class 名：

1. 点行只读本地：详情里的字段来自传进去的 `Job`，**一个 `/api/` 请求都不发**；
2. 快速连续切行不串：右侧详情只显示最后点的那条，前一条的 JD 不残留；
3. 刷新把选中行换掉后，详情保留采集时快照并明确标「已不在当前列表」，
   新列表的字段**绝不**串进详情；
4. 快照里没有可用链接时不出死链（无 `查看原文`、无 `href="#"`），
   明说「缺少原平台链接」并给「复制岗位名」；
5. 有 BOSS `encrypt_job_id` 时拼出与 `server/app.py:api_focus` 同形态的公开
   HTTPS 详情地址，点击才打开（不请求后端）；
6. 宽屏（≥1100px）左列表右详情、窄屏退回可关闭的浮层；切页再回来关键词 /
   滚动位置 / 勾选都还在（App.vue 的 `v-show` 保活，不新造全局状态）。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys26_ui_detail.py -q
    YS26_SHOTS=1 python -m pytest tests/test_ys26_ui_detail.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-26-detail.png`（组件级 Playwright，
非 WebView2；数据全部是桩，隔离目录只在 build 时用，见 `bundle()`）。
"""
import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'

FILE = 'jobs_2026-12-14_demo.json'

# 假数据：假公司 / 假岗位名，不碰任何真实账号
JOBS = [
    {'security_id': 'sid-a', 'encrypt_job_id': 'eid-a', 'platform': 'boss',
     'title': '产品助理', 'company': '甲公司', 'salary': '8-12K', 'location': '杭州',
     'address': '西湖区', 'experience': '1-3年', 'degree': '本科', 'industry': '互联网',
     'company_stage': 'B轮', 'company_scale': '100-499人',
     'boss_name': '张三', 'boss_title': 'HR', 'boss_active': '今日活跃',
     'skills': ['需求分析'], 'welfare': ['双休'], 'job_labels': ['急招'],
     'collected_at': '2026-12-14 10:00', 'jd': '负责需求分析与原型。',
     'match_score': 82, 'match_reason': '技能命中'},
    # 旧数据：没有 encrypt_job_id、没有 JD、没有评分、没有投递状态
    {'security_id': 'sid-b', 'platform': 'boss',
     'title': '后端工程师', 'company': '乙公司', 'salary': '15-25K', 'location': '杭州',
     'experience': '3-5年', 'degree': '本科', 'collected_at': '2026-12-14 10:05'},
]

# 够长才会出滚动条（验证「切页回来滚动位置还在」）
MANY = [
    {'security_id': f'sid-{i}', 'platform': 'boss', 'title': f'岗位 {i:02d}',
     'company': '丙公司', 'salary': '10-20K', 'location': '杭州',
     'collected_at': '2026-12-14 11:00', 'jd': f'第 {i} 条的职责。'}
    for i in range(40)
]

ENTRY = """
import { createApp, h, withDirectives, vShow } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import { useNav } from '@/composables/useNav';
import JobsPage from '@/pages/JobsPage.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, libraryApi } from '@/api';
const pinia = createPinia();
// 复刻 App.vue 的 v-show 保活：切页只隐藏，不卸载（否则「回来还在」无从谈起）
const Host = {
  name: 'Host',
  setup() {
    return () => withDirectives(
      h('div', { 'data-testid': 'host' }, [h(JobsPage)]),
      [[vShow, nav.activePage.value === 'jobs']],
    );
  },
};
const app = createApp(Host).use(pinia);
export const engine = useEngine();
export const nav = useNav();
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
                   lib: { entry: 'scripts/ys26.js', formats: ['iife'], name: 'ys26' } },
          plugins: [{
            name: 'ys26-entry',
            resolveId(id) { if (id.endsWith('ys26.js')) return id; },
            load(id) { if (id.endsWith('ys26.js')) return %s; }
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
def page_at(bundle_, jobs=None, viewport=(1180, 760)):
    """一个干净页面：真实组件 + 桩数据。`__requests` / `__apiCalls` 记请求。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(jobs) => {
              const { api, libraryApi, engine, nav } = ys26;
              // 只留当前平台，避免首帧去读别的平台参数
              engine.platforms = [{ name: 'boss', display_name: 'BOSS 直聘' }];
              engine.params.site = 'boss';
              engine.params.query = '产品助理';
              // 网络层计数：任何 fetch 都记下（外面还有 api.* 调用计数，两层相护）
              window.__requests = [];
              const origFetch = window.fetch.bind(window);
              window.fetch = (...a) => { window.__requests.push(String(a[0])); return origFetch(...a); };
              window.__apiCalls = [];
              for (const k of Object.keys(api)) {
                if (typeof api[k] !== 'function') continue;
                const f = api[k].bind(api);
                api[k] = (...a) => { window.__apiCalls.push(k); return f(...a); };
              }
              window.__jobs = jobs;
              // 桩数据也记一次：证明列表真的是「读了一次」才渲染出来的
              api.getResults = async () => {
                window.__apiCalls.push('getResults');
                return { jobs: window.__jobs, file: %s, files: [%s] };
              };
              // 查已有岗位（YS-24/26 联调）默认空库桩；具体用例自己覆盖
              window.__detailCalls = [];
              libraryApi.jobs = async () => ({ ok: true, items: [], total: 0, next_cursor: null });
              libraryApi.detail = async (id) => {
                window.__detailCalls.push(id);
                return { ok: true, detail: { job_id: id, platform: 'boss', can_open_original: false } };
              };
              nav.setPage('jobs');
              ys26.mount();
            }""" % (json.dumps(FILE), json.dumps(FILE)),
            jobs if jobs is not None else JOBS,
        )
        page.wait_for_timeout(80)
        yield page


def detail(page):
    return page.locator('[data-testid=job-detail]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS26DetailIsLocalOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_list_renders_from_stub_once(self):
        """先证明列表真的读到了：否则「没有请求」可能只是页面根本没跑。"""
        with page_at(self.bundle) as page:
            self.assertEqual(page.locator('tbody tr').count(), 2)
            self.assertEqual(page.evaluate('__apiCalls.filter(k => k === "getResults").length'), 1)
            self.assertEqual(page.evaluate('__requests'), [])   # 网络层：一个请求都没发

    def test_clicking_a_row_renders_local_snapshot_without_any_request(self):
        with page_at(self.bundle) as page:
            page.locator('tbody tr').first.click()
            page.wait_for_timeout(60)
            box = detail(page)
            self.assertEqual(box.count(), 1)
            text = box.inner_text()
            for expected in ('产品助理', '8-12K', '甲公司', '杭州', '负责需求分析与原型。', '82'):
                self.assertIn(expected, text)
            # 缺的字段逐项说「没有」（这条假数据本来就没有投递状态），
            # 但 JD / 评分这类有的字段一个都不能缺
            self.assertEqual(text.count('本地快照没有这一项'), 1)
            self.assertEqual(page.inner_text('[data-field=delivered]'), '本地快照没有这一项')
            # 本地字段都在：来源 / 采集时间 / 匹配依据
            self.assertEqual(page.inner_text('[data-field=source]'), 'boss')
            self.assertEqual(page.inner_text('[data-field=snapshot_at]'), '2026-12-14 10:00')
            # 点行 = 纯本地渲染：一个请求都没发，也没再调任何 api
            self.assertEqual(page.evaluate('__requests'), [])   # 网络层：一个请求都没发
            self.assertEqual(page.evaluate('__apiCalls.length'), 1)

    def test_missing_fields_say_so_instead_of_borrowing_neighbours(self):
        """旧数据缺 JD / 评分 / 投递状态：逐项说「没有」，不拿别的字段顶上。"""
        with page_at(self.bundle) as page:
            page.locator('tbody tr').nth(1).click()
            page.wait_for_timeout(60)
            box = detail(page)
            text = box.inner_text()
            self.assertIn('后端工程师', text)
            self.assertIn('未评估', text)          # 无评分 ≠ 0 分
            self.assertNotIn('产品助理', text)
            self.assertEqual(page.inner_text('[data-field=jd]'), '本地快照没有这一项')
            self.assertEqual(page.inner_text('[data-field=delivered]'), '本地快照没有这一项')
            self.assertNotIn('负责需求分析与原型。', text)

    def test_rapid_row_switches_do_not_mix_detail(self):
        with page_at(self.bundle) as page:
            rows = page.locator('tbody tr')
            rows.nth(0).click()
            rows.nth(1).click()          # 紧接着切行
            page.wait_for_timeout(80)
            box = detail(page)
            text = box.inner_text()
            self.assertIn('后端工程师', text)
            self.assertNotIn('产品助理', text)
            self.assertNotIn('负责需求分析与原型。', text)
            self.assertEqual(box.get_attribute('data-job-key'), 'sid-b')

    def test_refresh_that_drops_the_row_keeps_snapshot_and_marks_it(self):
        """刷新换了一份数据：迟到/替换后的列表不得串进详情，但要标明已不在列表。"""
        with page_at(self.bundle) as page:
            page.locator('tbody tr').first.click()
            self.assertIn('产品助理', detail(page).inner_text())

            # 刷新挂起：先别返回，模拟「慢响应」
            page.evaluate("""() => {
              window.__pending = [];
              ys26.api.getResults = () => new Promise((r) => window.__pending.push(r));
            }""")
            page.get_by_role('button', name='刷新').click()
            page.wait_for_timeout(40)
            # 还没返回时详情不动
            self.assertIn('产品助理', detail(page).inner_text())

            # 迟到的响应里已经没有这条了（只剩后端工程师）
            page.evaluate("""() => {
              const jobs = window.__jobs.filter(j => j.security_id === 'sid-b');
              window.__pending.pop()({ jobs, file: %s, files: [%s] });
            }""" % (json.dumps(FILE), json.dumps(FILE)))
            page.wait_for_timeout(80)

            text = detail(page).inner_text()
            self.assertIn('产品助理', text)                      # 采集时的快照还在
            self.assertNotIn('15-25K', text)                     # 新列表的字段没串进来
            self.assertIn('已不在当前列表', text)                # 但不再冒充在列表里
            self.assertEqual(page.locator('tbody tr').count(), 1)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS26OriginalLink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_missing_link_renders_no_dead_link_and_offers_copying_name(self):
        with page_at(self.bundle) as page:
            page.locator('tbody tr').nth(1).click()
            page.wait_for_timeout(60)
            # 没有可用链接：不出按钮、不出空 href、不出 '#'
            self.assertEqual(page.locator('[data-testid=job-detail-original]').count(), 0)
            self.assertEqual(detail(page).locator('a[href="#"], a[href=""], a:not([href])').count(), 0)
            self.assertIn('缺少原平台链接', detail(page).inner_text())

            page.evaluate("""() => {
              window.__clip = null;
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: async (t) => { window.__clip = t; } },
              });
            }""")
            page.get_by_role('button', name='复制岗位名').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('window.__clip'), '后端工程师')
            self.assertIn('已复制岗位名', detail(page).inner_text())
            self.assertEqual(page.evaluate('__requests'), [])   # 网络层：一个请求都没发

    def test_local_snapshot_without_server_detail_never_invents_original_link(self):
        """YS-26-B 之后「查看原文」只认服务端 can_open_original=true，不再拿 encrypt_job_id 现拼。"""
        with page_at(self.bundle) as page:
            page.locator('tbody tr').first.click()   # sid-a 带 encrypt_job_id
            page.wait_for_timeout(60)
            self.assertEqual(page.locator('[data-testid=job-detail-original]').count(), 0)
            self.assertEqual(detail(page).locator('a[href^="https://www.zhipin.com"]').count(), 0)
            self.assertIn('缺少原平台链接', detail(page).inner_text())
            self.assertIn('复制岗位名', detail(page).inner_text())
            self.assertEqual(page.evaluate('__requests'), [])   # 网络层：一个请求都没发


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS26LayoutAndRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_wide_screen_splits_and_narrow_uses_closable_drawer(self):
        with page_at(self.bundle) as page:
            page.locator('tbody tr').first.click()
            page.wait_for_timeout(60)
            # 宽屏：右栏内联（不是 fixed 浮层），列表还在旁边
            self.assertFalse(page.evaluate(
                "getComputedStyle(document.querySelector('[data-testid=job-detail]').parentElement).position === 'fixed'"))
            self.assertEqual(page.locator('tbody tr').count(), 2)

            # 窄屏：同一份内容换成浮层，可关，关掉后列表原样
            page.set_viewport_size({'width': 900, 'height': 760})
            page.wait_for_timeout(120)
            self.assertTrue(page.evaluate(
                "getComputedStyle(document.querySelector('[data-testid=job-detail]').parentElement).position === 'fixed'"))
            page.get_by_role('button', name='关闭详情').click()
            page.wait_for_timeout(80)
            self.assertEqual(detail(page).count(), 0)
            self.assertEqual(page.locator('tbody tr').count(), 2)

    def test_returning_to_the_page_keeps_keyword_scroll_and_checks(self):
        with page_at(self.bundle, jobs=MANY) as page:
            page.get_by_placeholder('搜索职位/公司/技能/福利...').fill('岗位')
            page.wait_for_timeout(60)
            scroll = page.locator('[data-testid=jobs-table-scroll]')

            page.locator('.row-check').first.check()
            page.locator('.row-check').nth(1).check()
            page.locator('tbody tr').first.click()
            self.assertIn('已勾选 2 条', page.inner_text('[data-testid=jobs-checked-count]'))

            # 勾选/点行之后再滚（check() 会自己把行滚进视口，先滚会被它覆盖）
            scroll.evaluate("el => { el.scrollTop = 120; }")
            page.wait_for_timeout(60)
            before = scroll.evaluate('el => el.scrollTop')
            self.assertGreater(before, 0)          # 真的滚动了，不是空断言

            # 切走再回来（App.vue 用 v-show 保活，状态本来就在组件里）
            page.evaluate("() => ys26.nav.setPage('review')")
            page.wait_for_timeout(60)
            self.assertEqual(page.locator('[data-testid=host]').is_visible(), False)
            page.evaluate("() => ys26.nav.setPage('jobs')")
            page.wait_for_timeout(80)

            self.assertEqual(
                page.get_by_placeholder('搜索职位/公司/技能/福利...').input_value(), '岗位')
            self.assertEqual(scroll.evaluate('el => el.scrollTop'), before)
            self.assertIn('已勾选 2 条', page.inner_text('[data-testid=jobs-checked-count]'))
            self.assertEqual(page.locator('.row-check:checked').count(), 2)
            self.assertIn('岗位 00', detail(page).inner_text())
            self.assertEqual(page.evaluate('__requests'), [])   # 网络层：一个请求都没发

    def test_checkbox_only_changes_multiselect(self):
        """勾选框只改多选：不打开/不切换右侧详情。"""
        with page_at(self.bundle) as page:
            page.locator('tbody tr').first.click()
            page.wait_for_timeout(60)
            self.assertIn('产品助理', detail(page).inner_text())
            page.locator('.row-check').nth(1).check()
            page.wait_for_timeout(60)
            self.assertIn('已勾选 1 条', page.inner_text('[data-testid=jobs-checked-count]'))
            # 详情还停在第一个被选中的行
            self.assertIn('产品助理', detail(page).inner_text())


# ── 查已有岗位（YS-24 列表 + YS-26 详情联调）──────────────────────────────
DETAIL_A = {
    'job_id': 'job-a', 'platform': 'boss', 'snapshot_at': '2026-12-14 10:00',
    'title': '产品助理', 'company': '甲公司', 'salary': '8-12K', 'location': '杭州',
    'experience': '1-3年', 'degree': '本科', 'industry': '互联网',
    'boss_name': '张三', 'boss_title': 'HR', 'skills': ['需求分析'], 'welfare': ['双休'],
    'job_labels': ['急招'], 'jd': '负责需求分析与原型。', 'match_score': 82,
    'match_reason': '技能命中', 'submitted': True, 'can_open_original': True,
    'original_url': 'https://www.zhipin.com/job_detail/eid-a.html',
}

DETAIL_B = {
    'job_id': 'job-b', 'platform': 'boss', 'snapshot_at': None,
    'title': '后端工程师', 'company': '乙公司', 'submitted': False,
    'can_open_original': False,
}

LIB_ITEMS = [
    {'job_id': 'job-a', 'platform': 'boss', 'source_id': 'job-a', 'title': '产品助理',
     'company': '甲公司', 'updated_at': 1800000000, 'submitted': True, 'drafted': False,
     'claim_state': None, 'status': 'submitted'},
    {'job_id': 'job-b', 'platform': 'boss', 'source_id': 'job-b', 'title': '后端工程师',
     'company': '乙公司', 'updated_at': 1799999999, 'submitted': False, 'drafted': False,
     'claim_state': None, 'status': 'new'},
]


def open_library(page, items=None, details=None):
    """切到「查已有岗位」，把列表 / 详情接口换成桩（按契约回包）。"""
    page.evaluate(
        """({items, details}) => {
          window.__libItems = items;
          window.__libDetails = details;
          window.__detailCalls = [];
          window.__pendingDetails = {};
          ys26.libraryApi.jobs = async () => ({
            ok: true, items: window.__libItems, total: window.__libItems.length, next_cursor: null,
          });
          ys26.libraryApi.detail = async (id) => {
            window.__detailCalls.push(id);
            const d = window.__libDetails[id];
            if (d && d.__pending) {
              return new Promise((r) => { window.__pendingDetails[id] = r; });
            }
            return { ok: true, detail: d };
          };
        }""",
        {'items': items if items is not None else LIB_ITEMS,
         'details': details if details is not None else {'job-a': DETAIL_A, 'job-b': DETAIL_B}},
    )
    page.locator('[data-testid=entry-existing]').click()
    page.wait_for_timeout(100)


def lib_row(page, job_id):
    return page.locator(f'[data-testid=library-row][data-job-id="{job_id}"]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS26LibraryDetail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # 1. 点行调详情接口，字段来自服务端快照 ─────────────────────────────
    def test_clicking_row_calls_detail_endpoint_and_renders_snapshot(self):
        with page_at(self.bundle) as page:
            open_library(page)
            self.assertEqual(page.evaluate('__detailCalls'), [])   # 没点行不预取

            lib_row(page, 'job-a').click()
            page.wait_for_timeout(100)
            self.assertEqual(page.evaluate('__detailCalls'), ['job-a'])
            box = detail(page)
            self.assertEqual(box.get_attribute('data-job-key'), 'job-a')
            text = box.inner_text()
            for expected in ('产品助理', '8-12K', '甲公司', '负责需求分析与原型。', '82', '已投递'):
                self.assertIn(expected, text)
            self.assertEqual(page.inner_text('[data-field=snapshot_at]'), '2026-12-14 10:00')

            # 换一条缺字段的：逐项写「本地快照没有这一项」，不拿相邻字段顶上
            lib_row(page, 'job-b').click()
            page.wait_for_timeout(100)
            self.assertEqual(page.evaluate('__detailCalls'), ['job-a', 'job-b'])
            self.assertEqual(detail(page).get_attribute('data-job-key'), 'job-b')
            self.assertEqual(page.inner_text('[data-field=jd]'), '本地快照没有这一项')
            self.assertEqual(page.inner_text('[data-field=delivered]'), '未投递')
            self.assertNotIn('负责需求分析与原型。', detail(page).inner_text())

    # 2. 迟到详情回包按 data-job-key 丢弃 ─────────────────────────────
    def test_late_detail_reply_is_discarded_by_job_key(self):
        detail_a = dict(DETAIL_A, __pending=True)
        with page_at(self.bundle) as page:
            open_library(page, details={'job-a': detail_a, 'job-b': DETAIL_B})
            # 点 A：详情挂起
            lib_row(page, 'job-a').click()
            page.wait_for_timeout(40)
            # 紧接着点 B：B 的详情回来了
            lib_row(page, 'job-b').click()
            page.wait_for_timeout(100)
            self.assertEqual(detail(page).get_attribute('data-job-key'), 'job-b')
            self.assertIn('后端工程师', detail(page).inner_text())
            # A 的迟到回包这时才到：必须按 data-job-key 丢掉
            page.evaluate("""(d) => {
              window.__pendingDetails['job-a']({ ok: true, detail: d });
            }""", DETAIL_A)
            page.wait_for_timeout(100)
            box = detail(page)
            self.assertEqual(box.get_attribute('data-job-key'), 'job-b')
            text = box.inner_text()
            self.assertIn('后端工程师', text)
            self.assertNotIn('产品助理', text)
            self.assertNotIn('负责需求分析与原型。', text)

    # 3. 「查看原文」只在 can_open_original=true 且域名在白名单时渲染 ────
    def test_original_link_requires_server_flag_and_whitelisted_host(self):
        evil = dict(DETAIL_A, job_id='job-evil', title='可疑岗位',
                    original_url='https://evil.example.com/job/1')
        http = dict(DETAIL_A, job_id='job-http', title='明文岗位',
                    platform='boss', original_url='http://www.zhipin.com/job_detail/eid-a.html')
        mismatch = dict(DETAIL_A, job_id='job-xhs', title='跨平台岗位', platform='xhs')
        off = dict(DETAIL_B, job_id='job-off', title='没链接岗位',
                   original_url='https://www.zhipin.com/job_detail/eid-b.html')
        items = [
            {'job_id': 'job-a', 'platform': 'boss', 'source_id': 'job-a', 'title': '产品助理',
             'company': '甲公司', 'updated_at': 3, 'submitted': True, 'drafted': False,
             'claim_state': None, 'status': 'submitted'},
            {'job_id': 'job-evil', 'platform': 'boss', 'source_id': 'job-evil', 'title': '可疑岗位',
             'company': '甲公司', 'updated_at': 2, 'submitted': False, 'drafted': False,
             'claim_state': None, 'status': 'new'},
            {'job_id': 'job-http', 'platform': 'boss', 'source_id': 'job-http', 'title': '明文岗位',
             'company': '甲公司', 'updated_at': 1, 'submitted': False, 'drafted': False,
             'claim_state': None, 'status': 'new'},
            {'job_id': 'job-xhs', 'platform': 'xhs', 'source_id': 'job-xhs', 'title': '跨平台岗位',
             'company': '乙公司', 'updated_at': 0, 'submitted': False, 'drafted': False,
             'claim_state': None, 'status': 'new'},
            {'job_id': 'job-off', 'platform': 'boss', 'source_id': 'job-off', 'title': '没链接岗位',
             'company': '乙公司', 'updated_at': -1, 'submitted': False, 'drafted': False,
             'claim_state': None, 'status': 'new'},
        ]
        details = {'job-a': DETAIL_A, 'job-evil': evil, 'job-http': http,
                   'job-xhs': mismatch, 'job-off': off}
        with page_at(self.bundle) as page:
            open_library(page, items=items, details=details)

            lib_row(page, 'job-a').click()
            page.wait_for_timeout(100)
            link = page.locator('[data-testid=job-detail-original]')
            self.assertEqual(link.count(), 1)
            self.assertEqual(link.get_attribute('href'), DETAIL_A['original_url'])

            for jid in ('job-evil', 'job-http', 'job-xhs', 'job-off'):
                lib_row(page, jid).click()
                page.wait_for_timeout(100)
                self.assertEqual(
                    page.locator('[data-testid=job-detail-original]').count(), 0,
                    f'{jid} 不该渲染查看原文')
                self.assertEqual(
                    detail(page).locator('a[href="#"], a[href=""], a:not([href])').count(), 0)
                self.assertIn('缺少原平台链接', detail(page).inner_text())

    # 4. 桥只调一次，URL 精确；开发浏览器才退回 window.open ────────────
    def test_bridge_open_external_called_once_with_exact_url(self):
        with page_at(self.bundle) as page:
            open_library(page)

            # (a) 桌面端：pywebview.api.open_external 存在
            page.evaluate("""() => {
              window.__opened = [];
              window.__bridge = [];
              window.open = (u) => { window.__opened.push(u); return null; };
              window.pywebview = { api: { open_external: (u) => { window.__bridge.push(u); } } };
            }""")
            lib_row(page, 'job-a').click()
            page.wait_for_timeout(100)
            page.locator('[data-testid=job-detail-original]').click()
            page.wait_for_timeout(80)
            url = DETAIL_A['original_url']
            self.assertEqual(page.evaluate('window.__bridge'), [url])
            self.assertEqual(page.evaluate('window.__opened'), [])   # 有桥就不重复开
            self.assertEqual(page.evaluate('__detailCalls'), ['job-a'])  # 跳转不额外打接口

            # (b) 开发浏览器：没有桥 → 退回 window.open 一次
            page.evaluate("""() => {
              window.__opened = [];
              delete window.pywebview;
              window.open = (u) => { window.__opened.push(u); return null; };
            }""")
            page.locator('[data-testid=job-detail-original]').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('window.__opened'), [url])

    # 5. 缺链接：不出死链，给「复制岗位名」 ─────────────────────────────
    def test_missing_original_offers_copy_title_in_library_detail(self):
        with page_at(self.bundle) as page:
            open_library(page)
            page.evaluate("""() => {
              window.__clip = null;
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: async (t) => { window.__clip = t; } },
              });
            }""")
            lib_row(page, 'job-b').click()
            page.wait_for_timeout(100)
            self.assertEqual(page.locator('[data-testid=job-detail-original]').count(), 0)
            self.assertIn('缺少原平台链接', detail(page).inner_text())
            page.get_by_role('button', name='复制岗位名').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('window.__clip'), '后端工程师')
            self.assertIn('已复制岗位名', detail(page).inner_text())

    # 6. 截图（组件级，非 WebView2；数据全部是桩）──────────────────────
    @unittest.skipUnless(os.environ.get('YS26_SHOTS') == '1',
                         'set YS26_SHOTS=1 to refresh screenshot')
    def test_ys26_detail_screenshot(self):
        with page_at(self.bundle) as page:
            open_library(page)
            lib_row(page, 'job-a').click()
            page.wait_for_timeout(120)
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-26-detail.png'
            page.screenshot(path=str(path), full_page=False)
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
