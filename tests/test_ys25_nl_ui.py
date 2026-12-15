"""YS-25 前端：一句话检索（解析只出预览 / 双按钮 / 未定项高亮 / 取消不改表单）。

真跑 Vue 组件（`DiscoveryPanel` 里嵌 `NlSearchBar`）+ Vite lib build 产物，
**不启后端**：Playwright 加载后把 `nlApi.parse` / `nlApi.cancelPreview` /
`discoveryApi.start` / `api.createGoal` 换成桩（桩数据，不是真接口）。

断言的是行为：
1. **解析不自动搜索 / 不自动保存**：点「解析条件」只发 1 条 `parse`，之后
   `start` / `createGoal` 都是 0，网络层 0 条 `/api/`；
2. **未定项高亮追问**：`unresolved: ["min_monthly_cny"]` → 薪资框 `data-unresolved="1"`
   高亮，并明说「请补上单位」；
3. **两个独立按钮**：点「用这些条件搜索」只调 `discoveryApi.start`（不建目标）；
   点「保存为目标」只调 `api.createGoal`（不发起检索），且带 `request_id`；
4. **取消不改当前表单**：手填的关键词 / 城市一个字符都不动，只调一次
   `cancelPreview`（释放服务端内存预览项）；
5. **`MANUAL_FALLBACK` 退回手填**：后端是 `ok:true + status:"manual_fallback"`
   （不是失败），界面按 status 判，退回手填不改已有目标。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys25_nl_ui.py -q
    YS25_SHOTS=1 python -m pytest tests/test_ys25_nl_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-25-nl.png`（组件级 Playwright，
非 WebView2；解析回包与检索结果均为桩，`/api/discovery/parse` 未真调）；
隔离目录 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 只在 build 时用，见 `bundle()`。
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
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

ROOT = Path(__file__).resolve().parents[1]
WEBUI = ROOT / 'webui'
SHOTS = ROOT / 'docs/screenshots/ui-audit-2026-12-14'
NL_BAR = WEBUI / 'src/components/NlSearchBar.vue'
DISCOVERY = WEBUI / 'src/components/DiscoveryPanel.vue'
API_TS = WEBUI / 'src/api.ts'
NL_SERVICE = ROOT / 'src/nl_parse_service.py'

PLATFORMS = [
    {'name': 'boss', 'display_name': 'BOSS 直聘', 'supports_city': True,
     'supports_salary': True, 'supports_degree': True, 'supports_experience': True},
]

PARSED = {
    'ok': True, 'status': 'parsed', 'preview_id': 'nlp-1', 'expires_at': 1797207000,
    'query': 'Python', 'city': '深圳', 'min_monthly_cny': None,
    'exclusions': ['外包'], 'unresolved': ['min_monthly_cny'],
}

FALLBACK = {
    'ok': True, 'status': 'manual_fallback', 'fallback': True, 'code': 'MANUAL_FALLBACK',
    'reason': 'TIMEOUT', 'preview_id': None, 'expires_at': None, 'query': '', 'city': '',
    'min_monthly_cny': None, 'exclusions': [], 'unresolved': [],
}

SAVED_GOAL = {
    'id': 'g9', 'title': 'Python', 'platform': 'boss', 'city': '深圳', 'query': 'Python',
    'work_mode': None, 'resume_path': None, 'hard_conditions': {}, 'status': 'active',
    'version': 1, 'created_at': 1797200000, 'updated_at': 1797200000,
}

ENTRY = """
import { createApp, h } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import DiscoveryPanel from '@/components/DiscoveryPanel.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, discoveryApi, nlApi } from '@/api';
const pinia = createPinia();
const app = createApp({ name: 'Host', render: () => h(DiscoveryPanel) }).use(pinia);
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
                   lib: { entry: 'scripts/ys25-ui.js', formats: ['iife'], name: 'ys25ui' } },
          plugins: [{
            name: 'ys25-ui-entry',
            resolveId(id) { if (id.endsWith('ys25-ui.js')) return id; },
            load(id) { if (id.endsWith('ys25-ui.js')) return %s; }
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
def page_at(bundle_, *, parse=None, viewport=(1180, 760)):
    """一个干净页面：真实组件 + 桩数据。`__parse` / `__start` / `__create` 记调用。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """({platforms, parsed, savedGoal}) => {
              const { api, discoveryApi, nlApi, engine, mount } = ys25ui;
              engine.platforms = platforms;
              engine.params.site = 'boss';
              engine.params.query = '';

              window.__fetch = [];
              const origFetch = window.fetch.bind(window);
              window.fetch = (...a) => { window.__fetch.push(String(a[0])); return origFetch(...a); };
              window.__parse = [];
              window.__cancelPreview = [];
              window.__start = [];
              window.__create = [];

              nlApi.parse = async (text) => {
                window.__parse.push(text);
                await new Promise((r) => setTimeout(r, 15));
                return JSON.parse(JSON.stringify(parsed));
              };
              nlApi.cancelPreview = async (id) => {
                window.__cancelPreview.push(id);
                return { ok: true, cancelled: true };
              };
              discoveryApi.start = async (conditions) => {
                window.__start.push(JSON.parse(JSON.stringify(conditions)));
                return { ok: true, search_id: 'sid-1', sources: [
                  { platform: 'boss', status: 'ok', items: [] },
                ] };
              };
              discoveryApi.status = async (id) => ({ ok: true, search_id: id, sources: [] });
              discoveryApi.cancel = async () => ({ ok: true });
              api.createGoal = async (body) => {
                window.__create.push(JSON.parse(JSON.stringify(body)));
                await new Promise((r) => setTimeout(r, 20));
                return { ok: true, goal: JSON.parse(JSON.stringify(savedGoal)) };
              };

              mount();
            }""",
            {'platforms': PLATFORMS,
             'parsed': parse if parse is not None else PARSED,
             'savedGoal': SAVED_GOAL},
        )
        page.wait_for_timeout(80)
        yield page


def parse_sentence(page, text='深圳 Python，25以上，不考虑外包'):
    page.locator('[data-testid=nl-input]').fill(text)
    page.locator('[data-testid=nl-parse]').click()
    page.wait_for_selector('[data-testid=nl-preview]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS25NlUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # 1. 解析不自动搜索 / 不自动保存 ─────────────────────────────────
    def test_parse_only_parses_no_search_no_save(self):
        with page_at(self.bundle) as page:
            parse_sentence(page)
            page.wait_for_timeout(250)  # 给足「自动」动作露头的机会
            self.assertEqual(page.evaluate('window.__parse'), ['深圳 Python，25以上，不考虑外包'])
            self.assertEqual(page.evaluate('window.__start'), [], '解析后自动发起了搜索')
            self.assertEqual(page.evaluate('window.__create'), [], '解析后自动保存了目标')
            self.assertEqual(page.evaluate('window.__fetch'), [], '解析触发了网络请求')
            self.assertEqual(page.locator('[data-testid=nl-preview]').count(), 1)
            # 预览条件真的落到可编辑输入框里
            self.assertEqual(page.locator('[data-testid=nl-query]').input_value(), 'Python')
            self.assertEqual(page.locator('[data-testid=nl-city]').input_value(), '深圳')
            self.assertEqual(page.locator('[data-testid=nl-exclusions]').input_value(), '外包')

    # 2. 未定项高亮追问 ───────────────────────────────────────────
    def test_unresolved_field_is_highlighted_with_question(self):
        with page_at(self.bundle) as page:
            parse_sentence(page, '25以上')
            salary = page.locator('[data-testid=nl-salary]')
            self.assertEqual(salary.get_attribute('data-unresolved'), '1')
            self.assertIn('amber', salary.get_attribute('class') or '')
            hint = page.locator('[data-testid=nl-unresolved]').inner_text()
            self.assertIn('单位', hint)
            self.assertIn('薪资', hint)
            # 说清楚的字段不该被高亮
            self.assertEqual(page.locator('[data-testid=nl-query]').get_attribute('data-unresolved'), '0')
            # 用户自己补上薪资后预览仍在，不会自己发请求
            salary.fill('25000')
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('window.__start'), [])

    # 3. 双按钮各自独立 ───────────────────────────────────────────
    def test_search_button_only_searches(self):
        with page_at(self.bundle) as page:
            parse_sentence(page)
            page.locator('[data-testid=nl-search]').click()
            page.wait_for_function('window.__start.length === 1')
            page.wait_for_timeout(80)
            starts = page.evaluate('window.__start')
            self.assertEqual(starts[0]['query'], 'Python')
            self.assertEqual(starts[0]['city'], '深圳')
            self.assertEqual(page.evaluate('window.__create'), [],
                             '点「搜索」也保存了目标')
            # 预览条件写进了手填表单（用户看得见自己在搜什么）
            self.assertEqual(page.locator('[data-testid=discovery-query]').input_value(), 'Python')
            self.assertEqual(page.locator('[data-testid=discovery-city]').input_value(), '深圳')
            # 只搜一次，没有被 watcher 的作废逻辑吞掉再重发
            self.assertEqual(len(starts), 1)

    def test_save_button_only_saves_goal_and_is_idempotent(self):
        with page_at(self.bundle) as page:
            parse_sentence(page)
            btn = page.locator('[data-testid=nl-save-goal]')
            btn.click()
            page.evaluate("document.querySelector('[data-testid=nl-save-goal]').click()")
            page.wait_for_selector('[data-testid=nl-saved-goal]')
            page.wait_for_timeout(80)
            creates = page.evaluate('window.__create')
            self.assertEqual(len(creates), 1, f'双击保存建了 {len(creates)} 次')
            self.assertTrue(creates[0].get('request_id'), '保存目标没带 request_id')
            self.assertEqual(creates[0]['query'], 'Python')
            self.assertEqual(creates[0]['city'], '深圳')
            self.assertEqual(creates[0]['platform'], 'boss')
            self.assertEqual(page.evaluate('window.__start'), [],
                             '点「保存为目标」也发起了搜索')
            saved = page.locator('[data-testid=nl-saved-goal]').inner_text()
            self.assertIn('启用中', saved)
            self.assertIn('没有发起检索', saved)

    # 4. 取消不改当前表单 ─────────────────────────────────────────
    def test_cancel_does_not_touch_manual_form(self):
        with page_at(self.bundle) as page:
            page.locator('[data-testid=discovery-query]').fill('手填关键词')
            page.locator('[data-testid=discovery-city]').fill('西安')
            parse_sentence(page)
            self.assertEqual(page.locator('[data-testid=nl-city]').input_value(), '深圳')
            page.locator('[data-testid=nl-cancel]').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.locator('[data-testid=nl-preview]').count(), 0)
            self.assertEqual(page.locator('[data-testid=discovery-query]').input_value(), '手填关键词')
            self.assertEqual(page.locator('[data-testid=discovery-city]').input_value(), '西安')
            self.assertEqual(page.evaluate('window.__cancelPreview'), ['nlp-1'])
            self.assertEqual(page.evaluate('window.__start'), [])
            self.assertEqual(page.evaluate('window.__create'), [])

    # 5. MANUAL_FALLBACK 退回手填 ─────────────────────────────────
    def test_manual_fallback_falls_back_to_manual_form(self):
        with page_at(self.bundle, parse=FALLBACK) as page:
            page.locator('[data-testid=discovery-query]').fill('手填关键词')
            page.locator('[data-testid=nl-input]').fill('随便说点什么')
            page.locator('[data-testid=nl-parse]').click()
            page.wait_for_selector('[data-testid=nl-fallback]')
            self.assertEqual(page.locator('[data-testid=nl-preview]').count(), 0)
            self.assertIn('手填', page.locator('[data-testid=nl-fallback]').inner_text())
            # 手填表单原样保留，不自动检索、不建目标
            self.assertEqual(page.locator('[data-testid=discovery-query]').input_value(), '手填关键词')
            self.assertEqual(page.evaluate('window.__start'), [])
            self.assertEqual(page.evaluate('window.__create'), [])
            self.assertEqual(page.evaluate('window.__fetch'), [])


class TestYS25ContractGuards(unittest.TestCase):
    def setUp(self):
        self.bar = NL_BAR.read_text(encoding='utf-8')
        self.panel = DISCOVERY.read_text(encoding='utf-8')
        self.api = API_TS.read_text(encoding='utf-8')
        self.service = NL_SERVICE.read_text(encoding='utf-8')

    def test_api_paths_match_backend_routes(self):
        self.assertIn('/api/discovery/parse', self.api)
        routes = (ROOT / 'server/routes_nl.py').read_text(encoding='utf-8')
        self.assertIn('@router.post("/api/discovery/parse")', routes)
        self.assertIn('@router.delete("/api/discovery/parse/{preview_id}")', routes)

    def test_fallback_detected_by_status_not_by_ok(self):
        """后端 manual_fallback 是 ok:true —— 按 ok 判会把兜底当成功。"""
        self.assertIn('status !== "parsed"', self.bar)
        self.assertIn('"manual_fallback"', (NL_SERVICE.read_text(encoding='utf-8')))
        # 解析失败 / 兜底都不该顺手触发搜索或保存
        self.assertNotIn('discoveryApi', self.bar)
        self.assertNotIn('createGoal', self.bar.split('async function saveGoal', 1)[0])

    def test_two_buttons_are_separate_controls(self):
        self.assertIn('data-testid="nl-search"', self.bar)
        self.assertIn('data-testid="nl-save-goal"', self.bar)
        self.assertIn('@click="search"', self.bar)
        self.assertIn('@click="saveGoal"', self.bar)
        # 搜索只 emit；保存只走保存函数，两条路径不互相调用
        search_body = self.bar.split('function search', 1)[1].split('function saveGoal', 1)[0]
        self.assertNotIn('createGoal', search_body)
        self.assertNotIn('emit("search"', self.bar.split('async function saveGoal', 1)[1])

    def test_nl_bar_mounted_at_top_of_discovery_panel(self):
        self.assertIn('import NlSearchBar from "@/components/NlSearchBar.vue"', self.panel)
        panel_markup = self.panel.split('<template>', 1)[1]
        self.assertLess(panel_markup.index('<NlSearchBar'), panel_markup.index('data-testid="discovery-query"'),
                        '一句话检索必须放在手填条件上面')
        self.assertIn('@search="applyAndSearch"', panel_markup)
        # 先落条件、等 watcher 跑完再 start（否则刚发的那轮会被自己作废）
        apply = self.panel.split('async function applyAndSearch', 1)[1].split('async function start', 1)[0]
        self.assertIn('await nextTick()', apply)
        self.assertLess(apply.index('await nextTick()'), apply.index('await start()'))


class TestYS25Screenshot(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('YS25_SHOTS') == '1',
                         'set YS25_SHOTS=1 to regenerate the component-level screenshot')
    @unittest.skipIf(playwright is None, 'requires Playwright')
    def test_screenshot(self):
        with ExitStack() as stack:
            root = stack.enter_context(TemporaryDirectory())
            b = stack.enter_context(bundle(Path(root)))
            with page_at(b) as page:
                parse_sentence(page, '深圳 Python，25以上，不考虑外包')
                page.wait_for_timeout(120)
                SHOTS.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SHOTS / 'ys-25-nl.png'), full_page=True)


if __name__ == '__main__':
    unittest.main()
