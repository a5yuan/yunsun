"""YS-21 前端：对话抽屉（带入对话 / 可编辑 diff 卡片 / 确认只发一次 / 过期保留）。

真跑 Vue 组件 + Vite lib build 产物，**不启后端**：Playwright 加载后只把
`chatApi.preview` / `chatApi.confirm` 换成桩（桩数据，不是真接口），断言的是
**界面契约**，不是后端返回了什么真数据。

断言的是行为：
1. 只带所选岗位：`jobId` 只来自「带入对话」的那一条，请求体里没有其他岗位、
   没有简历；移除标签后下一次请求**不含 `jobId` 这个键**；无岗位时照样能讨论目标
   （且不自动选目标列表第一项）；
2. 左「已保存」/ 右「建议」分列；硬条件变更明说「旧计划将停止」；
3. 取消 = **零请求**（网络层 + `api.*` 层都计数）；
4. 确认只发一次：双击 / 重复点只出 1 条 `confirm`，按钮锁死；成功后按 `savedVersion`
   就地同步，**不再补 GET**；
5. 过期 / 冲突保留编辑稿，重试复用**同一枚** `requestId`（换标识 = 第二次升版）；
6. 错误码是后端真有的那几个（与 `src/chat_service.py` 对齐），不是工单草图的
   `PREVIEW_STALE`。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys21_chat_ui.py -q
    YS21_SHOTS=1 python -m pytest tests/test_ys21_chat_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-21-chat.png`（组件级 Playwright，
非 WebView2；目标 / 岗位 / 模型回包全部是桩，`chatApi.*` 未连真实后端）；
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
CHAT_SERVICE = ROOT / 'src/chat_service.py'
CHAT_DRAWER = WEBUI / 'src/components/ChatDrawer.vue'
JOB_DRAWER = WEBUI / 'src/components/JobDetailDrawer.vue'
API_TS = WEBUI / 'src/api.ts'

# 假数据：假公司 / 假岗位 / 假邮箱域名，不碰真实账号
GOALS = [
    {'id': 'g1', 'title': '后端目标', 'platform': 'boss', 'city': '上海',
     'query': 'Python 后端', 'work_mode': 'keyword', 'resume_path': None,
     'hard_conditions': {'degree': '本科'}, 'status': 'active', 'version': 3,
     'created_at': 1797200000, 'updated_at': 1797200000},
    {'id': 'g2', 'title': '另一个目标', 'platform': 'boss', 'city': '北京',
     'query': '前端', 'work_mode': 'keyword', 'resume_path': None,
     'hard_conditions': {}, 'status': 'paused', 'version': 1,
     'created_at': 1797200000, 'updated_at': 1797200000},
]

JOB_A = {'job_id': 'job-a', 'security_id': 'sid-a', 'title': 'Python 实习生',
         'company': '甲公司', 'salary': '8-12K', 'location': '上海',
         'platform': 'boss', 'jd': '负责接口开发。'}
JOB_B = {'job_id': 'job-b', 'security_id': 'sid-b', 'title': '数据工程实习生',
         'company': '乙公司', 'salary': '9-13K', 'location': '北京',
         'platform': 'boss', 'jd': '负责数据管道。'}

PREVIEW = {
    'ok': True, 'previewId': 'p-1',
    'before': {'city': '上海', 'query': 'Python 后端',
               'hard_conditions': {'degree': '本科'}},
    'patch': {'city': '杭州', 'hard_conditions': {'degree': '本科', 'cities': ['杭州']}},
    'expiresAt': 1797207000, 'changed': True, 'hardChange': True,
    'requiresConfirm': True, 'stopsActivePlans': True,
}

ENTRY = """
import { createApp, h, ref } from 'vue';
import ChatDrawer from '@/components/ChatDrawer.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { chatApi, api } from '@/api';

export const view = ref({ open: true, goals: [], goalId: '', job: null });
export const events = [];

const Host = {
  name: 'Host',
  setup() {
    return () => h(ChatDrawer, {
      open: view.value.open,
      goals: view.value.goals,
      goalId: view.value.goalId,
      job: view.value.job,
      onClose: () => { events.push('close'); view.value = { ...view.value, open: false }; },
      onSaved: (g) => { events.push({ saved: g }); },
    });
  },
};
const app = createApp(Host);
export const mount = () => app.mount('#app');
export const setView = (patch) => { view.value = { ...view.value, ...patch }; };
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
                   lib: { entry: 'scripts/ys21-ui.js', formats: ['iife'], name: 'ys21ui' } },
          plugins: [{
            name: 'ys21-ui-entry',
            resolveId(id) { if (id.endsWith('ys21-ui.js')) return id; },
            load(id) { if (id.endsWith('ys21-ui.js')) return %s; }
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
def page_at(bundle_, *, goals=None, goal_id='g1', job=JOB_A, confirm=None, viewport=(1180, 760)):
    """一个干净页面：真实组件 + 桩数据。`__preview` / `__confirm` 记调用，`__fetch` 记网络。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """({goals, goalId, job, preview, confirmResult}) => {
              const { chatApi, api, view, events, mount } = ys21ui;
              window.__fetch = [];
              const origFetch = window.fetch.bind(window);
              window.fetch = (...a) => { window.__fetch.push(String(a[0])); return origFetch(...a); };
              window.__preview = [];
              window.__confirm = [];
              window.__api = [];
              for (const k of Object.keys(api)) {
                if (typeof api[k] !== 'function') continue;
                const f = api[k].bind(api);
                api[k] = (...a) => { window.__api.push(k); return f(...a); };
                }
              chatApi.preview = async (body) => {
                window.__preview.push(JSON.parse(JSON.stringify(body)));
                return JSON.parse(JSON.stringify(preview));
              };
              chatApi.confirm = async (goalId, body) => {
                window.__confirm.push(JSON.parse(JSON.stringify(body)));
                await new Promise((r) => setTimeout(r, 40));
                return JSON.parse(JSON.stringify(confirmResult));
              };
              window.__events = events;
              view.value = { open: true, goals, goalId, job };
              mount();
            }""",
            {'goals': goals if goals is not None else GOALS, 'goalId': goal_id,
             'job': job, 'preview': PREVIEW,
             'confirmResult': confirm or {'ok': True, 'goalId': 'g1', 'savedVersion': 4}},
        )
        page.wait_for_timeout(80)
        yield page


def send(page, text='只看杭州'):
    page.locator('[data-testid=chat-input]').fill(text)
    page.locator('[data-testid=chat-send]').click()
    page.wait_for_selector('[data-testid=chat-diff]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS21ChatUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # 1. 只带所选岗位 ────────────────────────────────────────────────
    def test_preview_carries_only_the_selected_job(self):
        with page_at(self.bundle) as page:
            send(page)
            bodies = page.evaluate('window.__preview')
            self.assertEqual(len(bodies), 1)
            self.assertEqual(bodies[0]['goalId'], 'g1')
            self.assertEqual(bodies[0]['version'], 3)
            self.assertEqual(bodies[0]['jobId'], 'job-a')
            self.assertEqual(bodies[0]['message'], '只看杭州')
            blob = json.dumps(bodies[0], ensure_ascii=False)
            for banned in ('job-b', 'sid-b', '数据工程', 'resume', '简历'):
                self.assertNotIn(banned, blob, f'请求体带了不该带的: {banned}')

            # 移除标签后：下一次请求不含 jobId 这个键（不是空串，也不是换一条）
            page.locator('[data-testid=chat-job-remove]').click()
            page.wait_for_selector('[data-testid=chat-job-detached]')
            send(page, '只看杭州')
            page.wait_for_function('window.__preview.length === 2')
            bodies = page.evaluate('window.__preview')
            self.assertEqual(len(bodies), 2)
            self.assertNotIn('jobId', bodies[1])
            self.assertEqual(bodies[1]['goalId'], 'g1')

    def test_no_job_still_discusses_goal_without_auto_picking(self):
        with page_at(self.bundle, job=None) as page:
            self.assertEqual(page.locator('[data-testid=chat-no-job]').count(), 1)
            # 目标已显式选中；没有岗位也能发
            send(page)
            bodies = page.evaluate('window.__preview')
            self.assertEqual(len(bodies), 1)
            self.assertNotIn('jobId', bodies[0])

        # 没指定目标 → 不自动选列表首项，发送按钮禁用
        with page_at(self.bundle, goal_id='') as page:
            self.assertEqual(page.locator('[data-testid=chat-no-goal]').count(), 1)
            self.assertEqual(page.locator('[data-testid=chat-goal-select]').input_value(), '')
            page.locator('[data-testid=chat-input]').fill('只看杭州')
            self.assertTrue(page.locator('[data-testid=chat-send]').is_disabled())
            self.assertEqual(page.evaluate('window.__preview'), [])

    # 2. 左右 diff + 硬条件提示 ──────────────────────────────────────
    def test_diff_shows_saved_left_suggestion_right_and_hard_warning(self):
        with page_at(self.bundle) as page:
            send(page)
            self.assertIn('上海', page.locator('[data-testid=chat-before-city]').inner_text())
            self.assertEqual(page.locator('[data-testid=chat-field-city]').input_value(), '杭州')
            warn = page.locator('[data-testid=chat-hard-warning]').inner_text()
            self.assertIn('旧计划将停止', warn)
            self.assertIn('硬条件', warn)

    # 3. 取消零请求 ─────────────────────────────────────────────────
    def test_cancel_sends_zero_requests(self):
        with page_at(self.bundle) as page:
            send(page)
            before_fetch = page.evaluate('window.__fetch.length')
            before_api = page.evaluate('window.__api.length')
            before_preview = len(page.evaluate('window.__preview'))
            # 编辑一下再取消：草稿只是内存，同样零请求
            page.locator('[data-testid=chat-field-city]').fill('宁波')
            page.wait_for_timeout(30)
            self.assertEqual(page.evaluate('window.__fetch.length'), before_fetch)
            page.locator('[data-testid=chat-cancel]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('window.__fetch.length'), before_fetch)
            self.assertEqual(page.evaluate('window.__api.length'), before_api)
            self.assertEqual(len(page.evaluate('window.__preview')), before_preview)
            self.assertEqual(page.evaluate('window.__confirm'), [])
            self.assertIn('close', page.evaluate('window.__events'))

    # 4. 确认只发一次 + 成功同步不补 GET ────────────────────────────
    def test_confirm_locks_and_fires_once_then_syncs_without_refetch(self):
        with page_at(self.bundle) as page:
            send(page)
            # 其他页面（首页/目标卡）v-show 常驻，只认这个广播来重读
            page.evaluate(
                "window.__goalSaved = [];"
                "window.addEventListener('boss:goal-saved', e => window.__goalSaved.push(e.detail))"
            )
            confirm = page.locator('[data-testid=chat-confirm]')
            confirm.click()
            # 提交中：按钮锁死（第二下点不动）
            page.wait_for_timeout(5)
            self.assertTrue(confirm.is_disabled(), '提交中按钮没锁住')
            page.evaluate(
                "document.querySelector('[data-testid=chat-confirm]').click()"
            )
            page.wait_for_selector('[data-testid=chat-saved]')
            page.wait_for_timeout(60)
            calls = page.evaluate('window.__confirm')
            self.assertEqual(len(calls), 1, f'确认发了不止一次: {len(calls)}')
            self.assertEqual(calls[0]['previewId'], 'p-1')
            self.assertTrue(calls[0]['requestId'])
            self.assertEqual(calls[0]['goalId'], 'g1')
            self.assertEqual(calls[0]['expectedVersion'], 3)
            self.assertIn('v4', page.locator('[data-testid=chat-saved]').inner_text())
            events = page.evaluate('window.__events')
            saved = [e for e in events if isinstance(e, dict) and 'saved' in e]
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]['saved']['version'], 4)
            self.assertEqual(saved[0]['saved']['city'], '杭州')
            broadcast = page.evaluate('window.__goalSaved')
            self.assertEqual(len(broadcast), 1, '确认后必须广播 boss:goal-saved')
            self.assertEqual(broadcast[0]['version'], 4)
            # 成功后不补 GET：没有调过 getGoals，也没有任何 /api 网络
            self.assertEqual(page.evaluate('window.__api'), [])
            self.assertEqual(page.evaluate('window.__fetch'), [])

    # 5. 过期保留编辑稿 + 重试复用同一 requestId ──────────────────────
    def test_expired_keeps_draft_and_retry_reuses_same_request_id(self):
        with page_at(self.bundle, confirm={'ok': False, 'code': 'PREVIEW_EXPIRED',
                                           'error': '预览凭据已过期，请重新生成'}) as page:
            send(page)
            page.locator('[data-testid=chat-field-city]').fill('宁波')
            page.locator('[data-testid=chat-confirm]').click()
            page.wait_for_selector('[data-testid=chat-stale]')
            # 编辑稿保留
            self.assertEqual(page.locator('[data-testid=chat-field-city]').input_value(), '宁波')
            self.assertEqual(page.locator('[data-testid=chat-retry]').count(), 1)
            self.assertIn('PREVIEW_EXPIRED',
                          page.locator('[data-testid=chat-error]').inner_text())
            # 重试 → 重新签发预览（带 previewId + 编辑后的 patch）
            page.locator('[data-testid=chat-retry]').click()
            page.wait_for_function('window.__preview.length === 2')
            previews = page.evaluate('window.__preview')
            self.assertEqual(len(previews), 2)
            self.assertEqual(previews[1]['previewId'], 'p-1')
            self.assertEqual(previews[1]['patch'].get('city'), '宁波')
            # 再次确认：requestId 与第一次相同（不换标识 = 不变成第二次升版）
            page.locator('[data-testid=chat-confirm]').click()
            page.wait_for_function('window.__confirm.length === 2')
            calls = page.evaluate('window.__confirm')
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]['requestId'], calls[1]['requestId'])


class TestYS21ContractGuards(unittest.TestCase):
    """不跑浏览器也要守住的：错误码对齐后端 + 详情页入口 + 不发明契约。"""

    def setUp(self):
        self.drawer = CHAT_DRAWER.read_text(encoding='utf-8')
        self.job = JOB_DRAWER.read_text(encoding='utf-8')
        self.api = API_TS.read_text(encoding='utf-8')
        self.service = CHAT_SERVICE.read_text(encoding='utf-8')

    def test_stale_codes_exist_in_backend(self):
        """前端按 code 分流的每个码都必须在 chat_service 里真实出现过。"""
        stale_block = self.drawer.split('const STALE_CODES = [', 1)[1].split('];', 1)[0]
        codes = [c for c in stale_block.replace('"', '').replace(',', ' ').split() if c]
        self.assertTrue(codes, 'STALE_CODES 解析为空')
        for code in codes:
            self.assertIn(code, self.service, f'{code} 不在 chat_service.py，属于编造的错误码')
        # 草图里的 PREVIEW_STALE 不存在：只允许出现在注释里吐嘈，不能进分流逻辑
        self.assertNotIn('PREVIEW_STALE', stale_block)
        self.assertNotIn('"PREVIEW_STALE"', self.api)

    def test_api_paths_match_backend_routes(self):
        self.assertIn('/api/chat/preview', self.api)
        routes = (ROOT / 'server/routes_chat.py').read_text(encoding='utf-8')
        self.assertIn('@router.post("/chat/preview")', routes)
        self.assertIn('@router.post("/goals/{goal_id}/confirm")', routes)
        # 没有取消路由：取消必须是前端零请求，不是偷偷 DELETE
        self.assertNotIn('/api/chat/cancel', self.api)

    def test_job_detail_has_enter_chat_entry_with_only_current_job(self):
        self.assertIn('data-testid="job-detail-chat"', self.job)
        self.assertIn('带入对话', self.job)
        self.assertIn('<ChatDrawer', self.job)
        self.assertIn(':job="job"', self.job)
        # 只带当前这一条：详情页不把整个列表塞给抽屉
        self.assertNotIn(':jobs=', self.job)

    def test_confirm_button_is_wired_to_user_click_only(self):
        """confirm 只被按钮点击触发，没有任何自动 / 定时触发路径。"""
        self.assertIn('@click="confirm"', self.drawer)
        self.assertIn('if (locked.value) return;', self.drawer)
        self.assertNotIn('setTimeout', self.drawer.split('async function confirm', 1)[1].split('function cancel', 1)[0])
        self.assertNotIn('watch(', self.drawer.split('async function confirm', 1)[1].split('*/', 1)[0])


class TestYS21Screenshot(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('YS21_SHOTS') == '1',
                         'set YS21_SHOTS=1 to regenerate the component-level screenshot')
    @unittest.skipIf(playwright is None, 'requires Playwright')
    def test_screenshot(self):
        with ExitStack() as stack:
            root = stack.enter_context(TemporaryDirectory())
            b = stack.enter_context(bundle(Path(root)))
            with page_at(b) as page:
                send(page)
                page.locator('[data-testid=chat-hard-warning]').wait_for()
                SHOTS.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SHOTS / 'ys-21-chat.png'), full_page=True)


class GoalSavedRefreshWiringTest(unittest.TestCase):
    """v-show 常驻页只挂载时读一次：确认后必须广播，首页/目标卡必须订阅。"""

    def test_home_goalcard_listen_and_drawer_broadcasts(self):
        root = Path(__file__).resolve().parents[1] / 'webui' / 'src'
        drawer = (root / 'components' / 'ChatDrawer.vue').read_text(encoding='utf-8')
        card = (root / 'components' / 'GoalCard.vue').read_text(encoding='utf-8')
        home = (root / 'pages' / 'HomePage.vue').read_text(encoding='utf-8')
        self.assertIn('dispatchEvent(new CustomEvent("boss:goal-saved"', drawer)
        self.assertIn('addEventListener("boss:goal-saved"', card)
        self.assertIn('addEventListener("boss:goal-saved"', home)
        # 操作页三个面板也在 v-show 里常驻，必须订阅；GoalCard 保存后也要广播
        for name in ("StrategyPanel.vue", "PlanCard.vue", "PreferencesPanel.vue"):
            panel = (root / 'components' / name).read_text(encoding='utf-8')
            self.assertIn('addEventListener("boss:goal-saved"', panel, name)
        self.assertIn("notifyGoalSaved(res.goal)", card)


if __name__ == '__main__':
    unittest.main()
