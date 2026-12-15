"""YS-23-A UI：发现页两入口 + 逐来源状态卡的行为断言。

真实 Vue + Pinia + Playwright。契约用例将浏览器请求转交进程内 FastAPI 路由，
其余用例用假来源确定性覆盖重试和迟到响应；不访问平台。

断言的是**行为**，不绑 class 名：

1. 顶部两个同级入口「找新岗位 / 查已有岗位」来回切，各自只显示自己的内容；
2. 条件逐项标「平台筛选」还是「本地过滤」；来源不支持的硬条件逐项列出
   （`data-unsupported`），能力位没声明标「待核实」，一个都不静默丢弃；
3. 逐来源状态卡：一来源成功、一来源失败时，**只有失败那张卡**有重试按钮，
   点它只把该平台发给 retry，不重打成功来源；
4. 改了关键词 = 上一轮回包作废：迟到（更慢）的 start 回包不得渲染，
   界面要明说作废，不能把旧来源的岗位混进新结果；
5. `manual_required` 提供手动确认入口，
   且进页面**不会自动发起检索**（网络层零请求）；
6. 挂载/切页不发任何 `/api/` 请求（网络层计数），只有结果表读一次 `getResults`。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys23_discovery_ui.py -q
    YS23_SHOTS=1 python -m pytest tests/test_ys23_discovery_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-23-discovery.png`（组件级 Playwright，
非 WebView2；平台能力位与来源回包全部是桩，真实窗口 R3 补）。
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

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'

FILE = 'jobs_2026-12-14_demo.json'

# 假平台：capability 位是桩，故意一个不支持（学历）、一个没声明（经验）
PLATFORMS = [
    {'name': 'boss', 'display_name': 'BOSS 直聘', 'supports_city': True,
     'supports_salary': True, 'supports_degree': True, 'supports_experience': True},
    {'name': 'xhs', 'display_name': '小红书', 'supports_city': True,
     'supports_salary': False, 'supports_degree': False, 'supports_experience': None},
]

JOBS = [
    {'security_id': 'sid-a', 'platform': 'boss', 'title': '产品助理', 'company': '甲公司',
     'salary': '8-12K', 'location': '杭州', 'collected_at': '2026-12-14 10:00',
     'jd': '负责需求分析与原型。'},
]

ENTRY = """
import { createApp, h } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import JobsPage from '@/pages/JobsPage.vue';
import { useNav } from '@/composables/useNav';
export const nav = useNav();
nav.setPage('jobs');
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, discoveryApi, libraryApi } from '@/api';
const pinia = createPinia();
import ConfigPanel from '@/components/ConfigPanel.vue';
import ControlBar from '@/components/ControlBar.vue';
const app = createApp({ name: 'Host', render: () => nav.activePage.value === 'jobs'
  ? h(JobsPage) : h('div', [h(ConfigPanel), h(ControlBar)]) }).use(pinia);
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
                   lib: { entry: 'scripts/ys23.js', formats: ['iife'], name: 'ys23' } },
          plugins: [{
            name: 'ys23-entry',
            resolveId(id) { if (id.endsWith('ys23.js')) return id; },
            load(id) { if (id.endsWith('ys23.js')) return %s; }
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
def page_at(bundle_, platforms=None, viewport=(1180, 760), route=None):
    """一个干净页面：真实组件 + 桩数据。`__requests` / `__calls` 记调用。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        if route:
            page.route('**/*', route)
            page.goto('http://testserver/')
        else:
            page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """({platforms, jobs, file}) => {
              const { api, discoveryApi, libraryApi, engine } = ys23;
              // 网络层计数：任何 fetch 都记下（外面还有 api.* 调用计数，两层相护）
              window.__requests = [];
              const origFetch = window.fetch.bind(window);
              window.fetch = (...a) => { window.__requests.push(String(a[0])); return origFetch(...a); };
              window.__calls = [];
              window.__startCalls = [];
              window.__retryCalls = [];

              // 模拟本地配置已就绪，不读配置文件；启动按钮仍使用真实 canStart。
              engine.config = {browser_path:'', profile_dir:'', output_dir:'', humanize:{}, running:false};
              engine.platforms = platforms;
              engine.params.site = 'boss';
              engine.params.query = '';
              engine.cities = [{label: '全国', value: '100010000'}];

              api.getResults = async () => {
                window.__calls.push('getResults');
                return { jobs, file, files: [file] };
              };

              if (location.hostname !== 'testserver') {
                // 默认桩：发起即「一成功一失败」，不会自己轮询（都是终态）
                discoveryApi.start = async (c) => {
                  window.__startCalls.push(c);
                  return { ok: true, search_id: 'sid-1', sources: [
                    { platform: 'boss', status: 'ok', results: jobs },
                    { platform: 'xhs', status: 'failed', error: '小红书这轮没起来' },
                  ] };
                };
                discoveryApi.status = async (id) => ({ ok: true, search_id: id, sources: [] });
                discoveryApi.retry = async (id, platforms) => {
                  window.__retryCalls.push([id, platforms]);
                  return { ok: true, sources: [{ platform: 'xhs', status: 'ok', results: [] }] };
                };
                discoveryApi.cancel = async (id) => { window.__calls.push('cancel:' + id); return { ok: true }; };
              }
              // 查已有岗位只读空库桩，不打真网络。
              libraryApi.jobs = async () => ({ ok: true, items: [], total: 0, next_cursor: null });
              libraryApi.detail = async () => ({ ok: true, detail: { job_id: '' } });
              ys23.mount();
            }""",
            {'platforms': platforms if platforms is not None else PLATFORMS,
             'jobs': JOBS, 'file': FILE},
        )
        page.wait_for_timeout(80)
        yield page


def search(page):
    page.locator('[data-testid=discovery-query]').fill('Python')
    page.locator('[data-testid=discovery-start]').click()
    page.wait_for_timeout(120)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS23DiscoveryUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_keyword_request_reaches_real_search_route(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from server.routes_discovery import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        calls = []

        def offline(route):
            req = route.request
            if req.url == 'http://testserver/':
                return route.fulfill(content_type='text/html', body='<div id="app"></div>')
            if not req.url.startswith('http://testserver/api/discovery/search'):
                return route.abort()
            response = client.request(req.method, req.url, content=req.post_data,
                                      headers={'content-type': req.headers['content-type']})
            calls.append((req.post_data_json, response.status_code, response.json()))
            route.fulfill(status=response.status_code, json=response.json())

        with page_at(self.bundle, route=offline) as page:
            self.assertEqual(page.locator('[data-platform=xhs]').get_attribute('aria-pressed'), 'false')
            self.assertIn('产品助理', page.inner_text('body'))
            page.get_by_test_id('discovery-query').fill('agent开发')
            page.get_by_test_id('discovery-start').click()
            page.locator('[data-source], [data-testid=discovery-error]').first.wait_for(timeout=4000)
            body, status, result = calls[0]
            self.assertEqual(status, 200, (body, result))
            # 同一路由对旧版空经验的拒绝仍然有效，不能靠放宽校验消除 422。
            legacy = client.post('/api/discovery/search', json={**body, 'experience': None})
            self.assertEqual(legacy.status_code, 422)
            self.assertEqual(legacy.json()['detail'][0]['loc'], ['body', 'experience'])
            self.assertEqual(body, {'query': 'agent开发', 'city': '', 'platforms': ['boss'],
                                    'min_monthly_cny': None, 'degrees': [], 'experience': []})
            page.locator('[data-status=manual_required]').wait_for(timeout=4000)
            self.assertNotIn('产品助理', page.inner_text('body'))
            self.assertEqual(page.evaluate('ys23.nav.activePage.value'), 'jobs')
            self.assertIn('不是本次检索结果', page.get_by_test_id('jobs-snapshot-toggle').inner_text())
            page.locator('[data-manual=boss]').click(timeout=3000)
            self.assertEqual(page.evaluate('ys23.nav.activePage.value'), 'operation')
            params = page.evaluate('ys23.engine.params')
            self.assertEqual((params['site'], params['query'], params['keyword_search']),
                             ('boss', 'agent开发', True))
            self.assertIsNone(params['city_code'])
            self.assertIsNone(params['city_name'])
            self.assertTrue(page.locator('#start-btn').is_enabled(timeout=3000))
            self.assertTrue(all(url.startswith('/api/discovery/search') for url in page.evaluate('__requests')))

    def test_manual_handoff_uses_clicked_platform_and_matching_filter_codes(self):
        with page_at(self.bundle) as page:
            page.evaluate('''() => {
              const {engine, discoveryApi} = ys23;
              engine.cities = [{label: '深圳', value: '101280600'}];
              Object.assign(engine.params, {keyword_search:false, salary_max:50, job_type:'1902'});
              engine.selectPlatform('xhs');
              engine.params.query = '其他来源';
              discoveryApi.start = async c => {
                __startCalls.push(c);
                return {ok:true, search_id:'m', sources:c.platforms.map(platform =>
                  ({platform, status:'manual_required'}))};
              };
            }''')
            self.assertEqual(page.locator('[data-platform=boss]').get_attribute('aria-pressed'), 'false')
            page.locator('[data-platform=boss]').click()
            page.get_by_test_id('discovery-query').fill('  测试开发  ')
            page.get_by_test_id('discovery-city').fill('深圳')
            page.get_by_test_id('discovery-advanced-toggle').click()
            page.get_by_test_id('discovery-salary').select_option(label='15K 以上')
            page.get_by_test_id('discovery-experience').select_option(label='3-5年')
            page.get_by_test_id('discovery-degree').select_option(label='本科')
            page.get_by_test_id('discovery-start').click()
            self.assertEqual(page.evaluate('__startCalls[0]'), {
                'query': '测试开发', 'city': '深圳', 'platforms': ['xhs', 'boss'],
                'min_monthly_cny': 15000, 'experience': ['3-5年'], 'degrees': ['本科']})
            page.locator('[data-manual=boss]').click(timeout=3000)
            params = page.evaluate('ys23.engine.params')
            expected = dict(site='boss', query='测试开发', keyword_search=True, city_name='深圳',
                            city_code='101280600', salary_min=15, salary_max=None, job_type='',
                            experience=['105'], degrees=['203'])
            self.assertEqual({k: params[k] for k in expected}, expected)
            self.assertEqual(page.get_by_placeholder('例如 AI、运营、前端').input_value(timeout=3000), '测试开发')
            for label in ('深圳', '15K 以上', '本科', '3-5年'):
                self.assertIn(label, page.inner_text('body'))
            self.assertTrue(page.locator('#start-btn').is_enabled(timeout=3000))
            self.assertEqual(page.evaluate('ys23.engine.paramsByPlatform.xhs.query'), '其他来源')
            self.assertEqual(page.evaluate('ys23.nav.activePage.value'), 'operation')
            self.assertEqual(page.evaluate('__requests'), [])

    def test_parse_denial_does_not_block_manual_and_422_names_field(self):
        def offline(route):
            if route.request.url == 'http://testserver/':
                return route.fulfill(content_type='text/html', body='<div id="app"></div>')
            if route.request.url.endswith('/parse'):
                return route.fulfill(json=dict(ok=True, status='manual_fallback', reason='UNAUTHORIZED'))
            route.fulfill(status=422, json={'detail': [dict(loc=['body', 'experience'],
                          type='list_type', msg='Input should be a valid list', input='不要展示')]})

        with page_at(self.bundle, route=offline) as page:
            page.get_by_test_id('discovery-query').fill('测试开发')
            page.get_by_test_id('nl-input').fill('示例')
            page.get_by_test_id('nl-parse').click()
            self.assertIn('未获授权', page.get_by_test_id('nl-error').inner_text(timeout=3000))
            self.assertEqual(page.get_by_test_id('discovery-query').input_value(), '测试开发')
            page.get_by_test_id('discovery-start').click()
            text = page.get_by_test_id('discovery-error').inner_text(timeout=3000)
            self.assertIn('经验', text)
            self.assertNotIn('不要展示', text)
            self.assertNotIn('产品助理', page.inner_text('body'))
            self.assertEqual(page.evaluate('__requests'), ['/api/discovery/parse', '/api/discovery/search'])

    # 1. 两入口切换 ────────────────────────────────────────────────────
    def test_two_entries_switch_and_do_not_mix(self):
        with page_at(self.bundle) as page:
            self.assertEqual(page.locator('[data-testid=entry-new]').get_attribute('aria-selected'), 'true')
            self.assertEqual(page.locator('[data-testid=discovery-panel]').count(), 1)
            self.assertEqual(page.locator('[data-testid=existing-placeholder]').count(), 0)

            page.locator('[data-testid=entry-existing]').click()
            page.wait_for_timeout(60)
            # R3 已把占位换成「查已有岗位」库检索面板（YS-24 列表接口）
            self.assertEqual(page.locator('[data-testid=existing-placeholder]').count(), 0)
            self.assertEqual(page.locator('[data-testid=library-panel]').count(), 1)
            self.assertEqual(page.locator('[data-testid=discovery-panel]').count(), 0)
            # 结果表还在：切入口不把结果区一起带走
            self.assertEqual(page.locator('tbody tr').count(), 1)

            page.locator('[data-testid=entry-new]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.locator('[data-testid=discovery-panel]').count(), 1)
            self.assertEqual(page.locator('[data-testid=existing-placeholder]').count(), 0)

    # 2. 条件归属 + unsupported 逐项 ───────────────────────────────────
    def test_conditions_are_labelled_and_unsupported_listed_per_source(self):
        with page_at(self.bundle) as page:
            self.assertIn('平台筛选', page.inner_text('[data-testid=badge-query]'))
            self.assertIn('平台筛选', page.inner_text('[data-testid=badge-city]'))
            # 薪资 / 经验 / 学历默认折叠，展开后逐项标「本地过滤」
            self.assertEqual(page.locator('[data-testid=discovery-advanced]').count(), 0)
            page.locator('[data-testid=discovery-advanced-toggle]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.locator('[data-testid=discovery-advanced]').count(), 1)
            for testid in ('badge-salary', 'badge-experience', 'badge-degree'):
                self.assertIn('本地过滤', page.inner_text(f'[data-testid={testid}]'))

            page.locator('[data-platform=xhs]').click()
            # 小红书不支持薪资 / 学历：逐项列出（不是静默丢弃），条数也对得上
            box = page.locator('[data-testid=discovery-unsupported]')
            self.assertEqual(box.count(), 1)
            unsupported = page.evaluate(
                "[...document.querySelectorAll('[data-unsupported]')].map(e => e.dataset.unsupported)")
            self.assertEqual(sorted(unsupported), ['xhs:degree', 'xhs:min_monthly_cny'])
            text = box.inner_text()
            self.assertIn('小红书', text)
            self.assertIn('薪资', text)
            self.assertIn('学历', text)
            # 经验能力位没声明 → 待核实，不替它猜「支持」
            self.assertEqual(
                page.evaluate("[...document.querySelectorAll('[data-unknown]')].map(e => e.dataset.unknown)"),
                ['xhs:经验'])
            self.assertIn('待核实', text)
            # boss 全支持：一条都不该出现在 unsupported 里
            self.assertTrue(all(not u.startswith('boss:') for u in unsupported))

    # 3. 只重试失败来源 ───────────────────────────────────────────────
    def test_retry_only_touches_the_failed_source(self):
        with page_at(self.bundle) as page:
            page.locator('[data-platform=xhs]').click()
            search(page)
            self.assertEqual(page.evaluate('__startCalls.length'), 1)
            cond = page.evaluate('__startCalls[0]')
            self.assertEqual(cond['query'], 'Python')
            self.assertEqual(sorted(cond['platforms']), ['boss', 'xhs'])

            cards = page.locator('[data-source]')
            self.assertEqual(cards.count(), 2)
            self.assertEqual(page.get_attribute('[data-source=boss]', 'data-status'), 'ok')
            self.assertEqual(page.get_attribute('[data-source=xhs]', 'data-status'), 'failed')
            # 成功来源没有重试按钮，失败来源有
            self.assertEqual(page.locator('[data-retry=boss]').count(), 0)
            self.assertEqual(page.locator('[data-retry=xhs]').count(), 1)

            page.locator('[data-retry=xhs]').click()
            page.wait_for_timeout(120)
            # 只发了失败的那一个平台，search_id 也是当前这次
            self.assertEqual(page.evaluate('__retryCalls'), [['sid-1', ['xhs']]])
            self.assertEqual(page.get_attribute('[data-source=xhs]', 'data-status'), 'ok')
            self.assertEqual(page.get_attribute('[data-source=boss]', 'data-status'), 'ok')

    # 4. 迟到回包丢弃 ─────────────────────────────────────────────────
    def test_late_response_after_keyword_change_is_dropped(self):
        with page_at(self.bundle) as page:
            # 让 start 挂住，等我们改完关键词再放回来（这就是「迟到回包」）
            page.evaluate(
                """() => {
                  ys23.discoveryApi.start = () => new Promise((resolve) => {
                    window.__release = () => resolve({ ok: true, search_id: 'sid-old', sources: [
                      { platform: 'boss', status: 'ok', items: [] }] });
                  });
                }""")
            page.locator('[data-testid=discovery-query]').fill('Python')
            page.locator('[data-testid=discovery-start]').click()
            page.wait_for_timeout(60)

            # 换关键词 → 上一轮作废
            page.locator('[data-testid=discovery-query]').fill('Go 后端')
            page.wait_for_timeout(60)
            page.evaluate('__release()')
            page.wait_for_timeout(120)

            # 旧回包一条卡都不许渲染，界面要明说作废
            self.assertEqual(page.locator('[data-source]').count(), 0)
            notice = page.inner_text('[data-testid=discovery-notice]')
            self.assertIn('作废', notice)
            # 关键词是用户新填的那个，没被旧回包带回去
            self.assertEqual(page.input_value('[data-testid=discovery-query]'), 'Go 后端')

    # 5. manual_required 文案 + 不自动发起 ────────────────────────────
    def test_manual_route_says_what_to_do_and_nothing_starts_by_itself(self):
        with page_at(self.bundle) as page:
            # 进页面什么都不点：一个网络请求都没有（没有偷偷自动搜索）
            self.assertEqual(page.evaluate('__requests'), [])
            self.assertEqual(page.evaluate('__startCalls.length'), 0)
            self.assertEqual(page.evaluate('__calls'), ['getResults'])

            page.evaluate(
                """() => {
                  ys23.discoveryApi.start = async () => ({ ok: true, search_id: 'sid-m', sources: [
                    { platform: 'xhs', status: 'manual_required' }] });
                }""")
            page.locator('[data-platform=xhs]').click()
            page.locator('[data-platform=boss]').click()
            self.assertEqual(page.evaluate('ys23.engine.params.site'), 'xhs')
            page.locator('[data-testid=discovery-query]').fill('产品经理')
            page.locator('[data-testid=discovery-start]').click()
            page.wait_for_timeout(120)
            text = page.inner_text('[data-field=manual]')
            self.assertIn('去操作页确认', text)
            self.assertIn('关键词搜索', text)
            # 需手动不算失败：不该出现重试按钮
            self.assertEqual(page.locator('[data-retry]').count(), 0)


@unittest.skipUnless(os.environ.get('YS23_SHOTS') == '1',
                     'set YS23_SHOTS=1 to refresh screenshot')
class TestYS23Screenshot(unittest.TestCase):
    """组件级截图（非 WebView2），平台能力位与来源回包全部是桩。"""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_ys23_discovery_screenshot(self):
        with page_at(self.bundle, viewport=(1180, 720)) as page:
            page.locator('[data-testid=discovery-advanced-toggle]').click()
            search(page)
            page.wait_for_timeout(120)
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-23-discovery.png'
            page.screenshot(path=str(path), full_page=False)
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
