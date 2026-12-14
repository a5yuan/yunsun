"""YS-04：岗位页三态（读失败 / 真空列表 / 未登录）各说各话，且重试不吃掉输入。

真跑 Vue 组件 + Pinia store，不启后端、不连桌面端：
vite lib build 出真实产物，Playwright 加载后只把 `api` 换成桩。

断言的是**行为**，不绑 class 名和条件渲染写法：
- 读失败时不出现任何「没有岗位」式的空列表结论；
- 点「重新读取」后关键词 / 筛选 / 选中文件都还在，且只重发一次同样的读取；
- 未登录时给出下一步，但绝不改口说「已保存」「已登录」。
"""
import os
from pathlib import Path
import subprocess
from contextlib import ExitStack, contextmanager
from tempfile import TemporaryDirectory
import unittest

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'

# 空列表的三种结论。读失败时一句都不许出现（否则就是把「读不到」说成「没有」）
EMPTY_TITLES = ('这个平台还没有岗位', '当前筛选条件下没有匹配的岗位', '当前这个文件里没有岗位')

JOBS = [
    {'title': '产品助理', 'company': '甲公司', 'salary': '8-12K', 'location': '杭州',
     'experience': '1-3年', 'degree': '本科', 'skills': ['需求分析']},
    {'title': '后端工程师', 'company': '乙公司', 'salary': '15-25K', 'location': '杭州',
     'experience': '3-5年', 'degree': '本科', 'skills': ['Python']},
]

ENTRY = """
import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import { useNav } from '@/composables/useNav';
import JobsPage from '@/pages/JobsPage.vue';
import ActionDialog from '@/components/ActionDialog.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api } from '@/api';
const pinia = createPinia();
const app = createApp(JobsPage).use(pinia);
export const engine = useEngine();
export const nav = useNav();
export const mount = () => app.mount('#app');
// 全局未登录弹窗是独立组件；测试里按真实结构挂到第二个容器上（同一个 pinia）
export const mountDialog = () => createApp(ActionDialog).use(pinia).mount('#dialog');
export const state = () => document.body.innerText;
"""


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
                   lib: { entry: 'scripts/ys04.js', formats: ['iife'], name: 'ys04' } },
          plugins: [{
            name: 'ys04-entry',
            resolveId(id) { if (id.endsWith('ys04.js')) return id; },
            load(id) { if (id.endsWith('ys04.js')) return %s; }
          }]
        });
        const code = result.output.find(o => o.type === 'chunk').code;
        const css = result.output.filter(o => o.type === 'asset').map(o => o.source).join('\\n');
        process.stdout.write(JSON.stringify({ code, css }));
    """ % repr(ENTRY)
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         cwd=WEBUI, env=env, check=True, stdout=subprocess.PIPE)
    import json
    payload = json.loads(out.stdout.decode('utf-8'))
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            raise unittest.SkipTest('requires Playwright Chromium')
        with pw.chromium.launch(env=env) as browser:
            yield browser, payload


@contextmanager
def page_at(bundle, offline=False):
    """一个干净的页面：内联样式 + 真实组件，api 全部由用例改写。"""
    browser, payload = bundle
    with browser.new_context(offline=offline, viewport={'width': 1180, 'height': 760}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div><div id="dialog"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate("""() => {
          const { api, engine } = ys04;
          // 只留当前平台，避免首帧去读别的平台参数
          engine.platforms = [{ name: 'boss', display_name: 'BOSS 直聘' }];
          engine.params.site = 'boss';
          engine.params.query = '产品助理';
          window.reads = [];
          window.acks = [];
          api.getResults = async (date, outputDir, platform) => {
            reads.push({ date: date ?? null, platform });
            throw new TypeError('Failed to fetch');
          };
          api.getStatus = async () => ({ running: true, state: 'running', progress: {},
                                         pending_action: null });
          api.ack = async (payload, taskId) => { acks.push([payload, taskId]); return { ok: true }; };
          ys04.mount();
        }""")
        page.wait_for_timeout(50)
        yield page


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS04UiStates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.tmp = Path(root)
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 状态一：断网 / 读取失败 ─────────────────────────────────────────
    def test_offline_says_read_failed_and_never_looks_empty(self):
        with page_at(self.bundle, offline=True) as page:
            text = page.inner_text('body')
            self.assertTrue('连接中断' in text or '读取失败' in text, text)
            # 关键：不能把「读不到」渲染成「没有岗位」
            for title in EMPTY_TITLES:
                self.assertNotIn(title, text)
            self.assertEqual(page.evaluate('reads.length'), 1)

    # ── 状态二：真空列表 ───────────────────────────────────────────────
    def test_empty_list_offers_next_step_without_error_wording(self):
        with page_at(self.bundle) as page:
            page.evaluate("""async () => {
              ys04.api.getResults = async () => ({ jobs: [], file: null, files: [] });
              await ys04.engine.loadResults('boss');
              await new Promise(r => setTimeout(r, 0));
            }""")
            text = page.inner_text('body')
            self.assertIn('这个平台还没有岗位', text)
            for bad in ('读取失败', '连接中断'):
                self.assertNotIn(bad, text)
            page.get_by_role('button', name='去找岗位').click()
            self.assertEqual(page.evaluate('ys04.nav.activePage.value'), 'operation')

    def test_filters_too_strict_is_not_an_error(self):
        with page_at(self.bundle) as page:
            page.evaluate("""async () => {
              ys04.api.getResults = async () => ({ jobs: %s, file: 'jobs_1.json',
                                                   files: ['jobs_1.json'] });
              await ys04.engine.loadResults('boss');
            }""" % repr(JOBS).replace("'", '"'))
            page.get_by_placeholder('搜索职位/公司/技能/福利...').fill('不存在的岗位')
            self.assertIn('没有匹配的岗位', page.inner_text('body'))
            page.get_by_role('button', name='清除筛选').click()
            self.assertIsNone(page.evaluate(
                "document.querySelector('input[placeholder^=\"搜索职位\"]').value || null"))
            self.assertEqual(page.locator('tbody tr').count(), len(JOBS))


def check_retry_keeps_input(page, self):
    """读失败 → 重试：沿用同一份筛选与选中的文件，只重发一次读取。"""
    page.evaluate("""async () => {
      ys04.api.getResults = async () => ({ jobs: %s, file: 'jobs_2.json',
                                           files: ['jobs_1.json', 'jobs_2.json'] });
      await ys04.engine.loadResults('boss');
    }""" % repr(JOBS).replace("'", '"'))
    page.get_by_placeholder('搜索职位/公司/技能/福利...').fill('产品')
    self.assertEqual(page.locator('tbody tr').count(), 1)

    page.evaluate("""() => {
      window.reads = [];
      ys04.api.getResults = async () => { reads.push(1); throw new Error('boom'); };
    }""")
    page.get_by_role('button', name='刷新').click()
    page.wait_for_timeout(50)
    self.assertEqual(page.evaluate('reads.length'), 1)
    self.assertIn('读取失败', page.inner_text('body'))

    # 输入与已选文件都还在（重试不清空）
    self.assertEqual(page.get_by_placeholder('搜索职位/公司/技能/福利...').input_value(), '产品')
    self.assertIn('jobs_2.json', page.inner_text('body'))

    page.evaluate("""() => {
      window.reads = [];
      ys04.api.getResults = async () => { reads.push(1); return {
        jobs: [{ title: '产品经理' }, { title: '销售' }], file: 'jobs_2.json',
        files: ['jobs_1.json', 'jobs_2.json'] }; };
    }""")
    page.get_by_role('button', name='重新读取').click()
    page.wait_for_timeout(50)
    self.assertEqual(page.evaluate('reads.length'), 1)      # 一次点击 = 一次请求
    self.assertNotIn('读取失败', page.inner_text('body'))
    self.assertIn('产品经理', page.inner_text('body'))
    self.assertNotIn('销售', page.inner_text('body'))       # 关键词仍然生效
    self.assertEqual(page.get_by_placeholder('搜索职位/公司/技能/福利...').input_value(), '产品')


def check_login_waiting(page, self):
    """未登录：给出下一步，点了不带条件地宣称已登录。"""
    page.evaluate("""() => {
      const t = ys04.engine.ensureTask('t1', 'boss', false);
      t.state = 'running'; t.running = true;
      t.pendingAction = { kind: 'login', reason: '请扫码登录' };
      ys04.engine.activeTaskId = 't1';
      ys04.api.getResults = async () => ({ jobs: [], file: null, files: [] });
    }""")
    page.wait_for_timeout(50)
    text = page.inner_text('body')
    self.assertIn('当前平台还没登录，采集正在等待', text)
    # R1 遗留的双层重复：弹窗开着时页面提示条只解释，不再摆第二个同名按钮
    self.assertEqual(page.get_by_role('button', name='已登录，继续').count(), 0)
    for bad in ('已保存', '已启动', '已登录成功'):
        self.assertNotIn(bad, text)

    # 真实弹窗挂上来之后，动作只在弹窗里出现一份
    page.evaluate("() => { ys04.mountDialog(); }")
    page.wait_for_timeout(50)
    self.assertEqual(page.get_by_role('button', name='已登录，继续').count(), 1)

    # 仍等待登录：提示留着，不谎称成功
    page.evaluate("""() => {
      ys04.api.getStatus = async () => ({ running: true, state: 'running', progress: {},
                                          pending_action: { kind: 'login' } });
    }""")
    page.get_by_role('button', name='已登录，继续').click()
    page.wait_for_timeout(50)
    self.assertIn('任务仍在等待', page.inner_text('body'))
    self.assertIn('当前平台还没登录，采集正在等待', page.inner_text('body'))
    self.assertEqual(page.evaluate('acks.length'), 1)
    self.assertEqual(page.evaluate('acks[0][0]'), '')

    # 登录完成（pending_action 消失，等同收到 WS 状态更新）：两处都自己退场
    page.evaluate("""() => {
      const t = ys04.engine.tasks['t1'];
      t.pendingAction = null;
      t.running = false;
      t.state = 'running';
    }""")
    # 弹窗有收起过渡，等它真的从可见文本里消失
    page.wait_for_timeout(400)
    self.assertNotIn('当前平台还没登录，采集正在等待', page.inner_text('body'))


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS04RetryAndLogin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_retry_keeps_filters_and_sends_one_read(self):
        with page_at(self.bundle) as page:
            check_retry_keeps_input(page, self)

    def test_login_waiting_gives_next_step(self):
        with page_at(self.bundle) as page:
            check_login_waiting(page, self)


@unittest.skipIf(playwright is None, 'requires Playwright')
@unittest.skipUnless(os.environ.get('YS04_SHOTS') == '1', 'set YS04_SHOTS=1 to refresh screenshots')
class TestYS04Screenshots(unittest.TestCase):
    """R1 占位证据；R2 会用真实 WebView2 重拍。"""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def shot(self, page, name):
        SHOTS.mkdir(parents=True, exist_ok=True)
        path = SHOTS / f'ys-04-{name}.png'
        page.screenshot(path=str(path), full_page=False)
        self.assertTrue(path.stat().st_size > 0)

    def test_empty(self):
        with page_at(self.bundle) as page:
            page.evaluate("""async () => {
              ys04.api.getResults = async () => ({ jobs: [], file: null, files: [] });
              await ys04.engine.loadResults('boss');
            }""")
            page.wait_for_timeout(80)
            self.shot(page, 'empty')

    def test_offline(self):
        with page_at(self.bundle, offline=True) as page:
            page.wait_for_timeout(80)
            self.shot(page, 'offline')

    def test_login(self):
        with page_at(self.bundle) as page:
            page.evaluate("""() => {
              const t = ys04.engine.ensureTask('t1', 'boss', false);
              t.state = 'running'; t.running = true;
              t.pendingAction = { kind: 'login', reason: '请扫码登录' };
              ys04.engine.activeTaskId = 't1';
              ys04.api.getResults = async () => ({ jobs: [], file: null, files: [] });
            }""")
            page.wait_for_timeout(80)
            self.shot(page, 'login')
