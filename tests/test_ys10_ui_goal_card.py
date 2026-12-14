"""YS-10：目标卡片与顶栏连接指示的行为断言。

真跑 Vue 组件 + Pinia store，不启后端、不连桌面端（与 `test_ys04_ui_states.py`
同一套做法）：vite lib build 出真实产物，Playwright 加载后把 `api` 换成桩。

断言的是**行为**，不绑 class 名：

- 改硬条件先摆「旧值 → 新值」和「将产生版本 N+1」，此时**一个写请求都没有**；
- 取消不写库、也不吃掉已填的输入；
- 确认只发**一次** `PATCH {confirm:true}`，卡片用返回的 goal 同步（不补第二次请求）；
- 服务端说还需要确认（NEED_CONFIRM）时回到确认框，不当成失败；
- 暂停失败保留原状态并给出错误与重试，不谎称「已暂停」；
- 没有目标时明说「本次为手动模式」，也不弹补填向导（旧用户不受影响）；
- **硬条件发整对象**：只改城市 / 只改岗位都不能把 platform / work_mode 从
  `hard_conditions` 里抹掉（后端是整对象替换）；`query` 不是硬条件，不弹确认、不增版；
- 保存目标时带上当前简历（`resume_path`），卡片显示文件名；
- 首次引导只有勾了「只看这个城市」才把城市写进硬条件；建目标后启动失败说
  「目标已保存，尚未开始」；
- 顶栏连接指示写清主语是「本地服务」，不再用会被读成「能连上招聘网站」的短标签。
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

GOAL = {
    'id': 'g1', 'title': '前端开发', 'platform': 'boss', 'city': '杭州',
    'query': '前端开发', 'work_mode': 'keyword',
    'resume_path': 'C:/Users/demo/resume.md',
    'hard_conditions': {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'},
    'status': 'active', 'version': 1,
    'created_at': 1800000000, 'updated_at': 1800000000,
}

ENTRY = """
import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import GoalCard from '@/components/GoalCard.vue';
import FirstRunWizard from '@/components/FirstRunWizard.vue';
import ConnectionIndicator from '@/components/ConnectionIndicator.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api } from '@/api';
const pinia = createPinia();
const app = createApp(GoalCard).use(pinia);
export const engine = useEngine();
export const mount = () => app.mount('#app');
export const mountWizard = () => createApp(FirstRunWizard).use(pinia).mount('#wiz');
export const mountIndicator = () => createApp(ConnectionIndicator).use(pinia).mount('#ind');
export const setWs = (v) => { engine._wsConnected = v; };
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
                   lib: { entry: 'scripts/ys10.js', formats: ['iife'], name: 'ys10' } },
          plugins: [{
            name: 'ys10-entry',
            resolveId(id) { if (id.endsWith('ys10.js')) return id; },
            load(id) { if (id.endsWith('ys10.js')) return %s; }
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
def page_with_goal(bundle_, goals=None, patch=None, patch_throw=None):
    """一个干净页面：真实组件 + 桩 api。`patches` 记录每一次写请求。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 1180, 'height': 760}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div><div id="ind"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(init) => {
              const { api, engine } = ys10;
              engine.platforms = [
                { name: 'boss', display_name: 'BOSS 直聘' },
                { name: 'xhs', display_name: '小红书' },
              ];
              engine.params.site = 'boss';
              engine.params.query = '产品助理';
              window.patches = [];
              window.creates = [];
              api.getGoals = async () => ({ ok: true, goals: init.goals });
              api.patchGoal = async (id, body) => {
                patches.push({ id, body });
                if (init.patchThrow) throw new Error(init.patchThrow);
                if (init.patchReturns && init.patchReturns.length) return init.patchReturns.shift();
                return { ok: true, goal: init.nextGoal };
              };
              api.createGoal = async (body) => { creates.push(body); return { ok: true, goal: init.nextGoal }; };
              ys10.mount();
            }""",
            {'goals': goals if goals is not None else [GOAL],
             'patchReturns': patch or [], 'nextGoal': GOAL, 'patchThrow': patch_throw},
        )
        page.wait_for_timeout(80)
        yield page


RESUME_PATH = 'C:/Users/demo/resume.md'

WIZARD_INIT = """(init) => {
  const { api, engine } = ys10;
  engine.platforms = [{ name: 'boss', display_name: 'BOSS 直聘' }];
  engine.params.site = 'boss';
  window.creates = [];
  api.getAiResumes = async () => ({
    ok: true, default_resume: '简历A',
    resumes: [{ path: init.resume, label: '简历A', keywords: [], is_default: true, exists: true }],
  });
  api.getGoals = async () => ({ ok: true, goals: [] });
  api.createGoal = async (body) => { creates.push(body); return { ok: true, goal: init.goal }; };
  engine.saveConfirmed = async () => true;      // 不落真配置
  engine.start = async () => 'task-1';           // 不起真任务
  ys10.mountWizard();
}"""


@contextmanager
def wizard_page(bundle_):
    """首次引导：真组件 + 桩 api，只看它建目标时发了什么。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 900, 'height': 760}) as context:
        page = context.new_page()
        page.set_content('<div id="wiz"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(WIZARD_INIT, {'resume': RESUME_PATH, 'goal': {**GOAL, 'city': '杭州'}})
        page.wait_for_timeout(80)
        yield page


def run_wizard(page, city='杭州', only_city=False):
    """填岗位/城市 → 确认条件 → 开始找岗位，返回发出去的 createGoal body。"""
    page.get_by_placeholder('例如：产品助理').fill('前端开发')
    if city:
        page.get_by_placeholder('例如：杭州').fill(city)
    if only_city:
        page.get_by_label('只看这个城市').check()
    page.get_by_role('button', name='确认条件').click()
    page.get_by_role('button', name='开始找岗位').click()
    page.wait_for_timeout(200)
    return page.evaluate('creates[0]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS10GoalCard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 无目标 = 手动模式，不弹补填 ─────────────────────────────────
    def test_no_goal_says_manual_mode_without_forcing_backfill(self):
        with page_with_goal(self.bundle, goals=[]) as page:
            text = page.inner_text('body')
            self.assertIn('本次为手动模式，可保存为目标', text)
            self.assertNotIn('想找什么岗位', text)   # 旧用户不弹向导
            self.assertNotIn('版本 1', text)         # 没有目标就没有版本

    # ── 硬条件：先确认，确认前不写库 ────────────────────────────────
    def test_hard_condition_change_asks_with_old_and_new_before_writing(self):
        with page_with_goal(self.bundle) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：杭州（留空 = 不限）').fill('上海')
            page.get_by_role('button', name='保存', exact=True).click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            diff = dialog.inner_text()
            self.assertIn('杭州', diff)          # 旧值
            self.assertIn('上海', diff)          # 新值
            self.assertIn('版本 2', diff)        # 将产生版本 N+1
            self.assertEqual(page.evaluate('patches.length'), 0)  # 确认前一个请求都没有

    def test_cancel_keeps_typed_value_and_writes_nothing(self):
        with page_with_goal(self.bundle) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：杭州（留空 = 不限）').fill('上海')
            page.get_by_role('button', name='保存', exact=True).click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            dialog.get_by_role('button', name='取消', exact=True).click()
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate('patches.length'), 0)
            # 取消不吃掉输入：值还在，卡片仍显示库里的版本 1
            self.assertEqual(page.get_by_placeholder('例如：杭州（留空 = 不限）').input_value(), '上海')
            self.assertIn('版本 1', page.inner_text('body'))

    def test_confirm_writes_exactly_once_and_syncs_from_response(self):
        bumped = {**GOAL, 'city': '上海', 'version': 2,
                  'hard_conditions': {'city': '上海', 'platform': 'boss', 'work_mode': 'keyword'}}
        with page_with_goal(self.bundle, patch=[{'ok': True, 'goal': bumped}]) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：杭州（留空 = 不限）').fill('上海')
            page.get_by_role('button', name='保存', exact=True).click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            dialog.get_by_role('button', name='确认并保存为版本 2', exact=True).click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate('patches.length'), 1)   # 只写一次
            sent = page.evaluate('patches[0]')
            self.assertEqual(sent['body'].get('confirm'), True)
            self.assertEqual(sent['body'].get('city'), '上海')
            body = page.inner_text('body')
            self.assertIn('版本 2', body)     # 用返回的 goal 同步，没有第二次请求
            self.assertIn('上海', body)
            # 弹窗收起后不该再留下「确认」入口：一次保存就结束了
            self.assertEqual(page.locator('[role=dialog] [data-stale]').count(), 0)

    def test_server_need_confirm_reopens_dialog_instead_of_failing(self):
        """服务端不认客户端的判断时（NEED_CONFIRM），回到确认框，不当成失败。"""
        bumped = {**GOAL, 'city': '上海', 'version': 2}
        replies = [
            {'ok': False, 'code': 'NEED_CONFIRM', 'changed': ['city'],
             'current_version': 1, 'next_version': 2},
            {'ok': True, 'goal': bumped},
        ]
        with page_with_goal(self.bundle, patch=replies) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：杭州（留空 = 不限）').fill('上海')
            page.get_by_role('button', name='保存', exact=True).click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            dialog.get_by_role('button', name='取消', exact=True).click()
            # 客户端先确认过一次（上面已取消，未发请求）：这里走「保存」直达
            page.get_by_role('button', name='保存', exact=True).click()
            dialog.wait_for()
            dialog.get_by_role('button', name='确认并保存为版本 2', exact=True).click()
            page.wait_for_timeout(200)
            # 第一次 PATCH 被服务端打回 NEED_CONFIRM → 弹回确认框，不算失败
            self.assertEqual(page.evaluate('patches.length'), 1)
            body = page.inner_text('body')
            self.assertNotIn('目标未保存', body)
            dialog.wait_for()
            self.assertIn('将产生版本 2', dialog.inner_text())
            dialog.get_by_role('button', name='确认并保存为版本 2', exact=True).click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate('patches.length'), 2)
            self.assertEqual(page.evaluate('patches[1].body.confirm'), True)
            self.assertIn('版本 2', page.inner_text('body'))

    # ── 硬条件发整对象：只改一项不能把别的键抹掉（R4 P0-1）─────────
    def test_city_only_edit_sends_complete_hard_conditions(self):
        """后端是整对象替换：只改城市，也必须把 platform / work_mode 一起发。"""
        bumped = {**GOAL, 'city': '上海', 'version': 2,
                  'hard_conditions': {'city': '上海', 'platform': 'boss', 'work_mode': 'keyword'}}
        with page_with_goal(self.bundle, patch=[{'ok': True, 'goal': bumped}]) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：杭州（留空 = 不限）').fill('上海')
            page.get_by_role('button', name='保存', exact=True).click()
            dialog = page.locator('[role=dialog]')
            dialog.wait_for()
            dialog.get_by_role('button', name='确认并保存为版本 2', exact=True).click()
            page.wait_for_timeout(200)
            hard = page.evaluate('patches[0].body.hard_conditions')
            self.assertEqual(hard, {'city': '上海', 'platform': 'boss', 'work_mode': 'keyword'})

    def test_query_only_edit_keeps_hard_conditions_and_does_not_bump_version(self):
        """岗位不是硬条件：不弹确认、不增版本，但硬条件仍要完整。"""
        updated = {**GOAL, 'title': '前端架构师', 'query': '前端架构师'}
        with page_with_goal(self.bundle, patch=[{'ok': True, 'goal': updated}]) as page:
            page.get_by_role('button', name='编辑', exact=True).click()
            page.get_by_placeholder('例如：前端开发').fill('前端架构师')
            page.get_by_role('button', name='保存', exact=True).click()
            page.wait_for_timeout(200)
            self.assertEqual(page.locator('[role=dialog]').count(), 0)  # 硬条件没变，不拦
            self.assertEqual(page.evaluate('patches.length'), 1)
            body = page.evaluate('patches[0].body')
            self.assertEqual(body.get('query'), '前端架构师')
            self.assertNotIn('confirm', body)
            self.assertEqual(body['hard_conditions'],
                             {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'})
            self.assertIn('版本 1', page.inner_text('body'))  # 非硬字段不增版

    # ── 简历随目标保存（R4 P0-3）─────────────────────────────
    def test_saving_current_conditions_records_resume_and_card_shows_filename(self):
        with page_with_goal(self.bundle, goals=[]) as page:
            page.evaluate("""async () => {
              ys10.engine.params.query = '前端开发';
              ys10.engine.params.city_name = '杭州';
              ys10.api.getAiResumes = async () => ({
                ok: true, default_resume: '简历A',
                resumes: [{ path: 'C:/Users/demo/resume.md', label: '简历A',
                            keywords: [], is_default: true, exists: true }],
              });
            }""")
            page.get_by_role('button', name='将当前条件保存为目标').click()
            page.wait_for_timeout(250)
            body = page.evaluate('creates[0]')
            self.assertEqual(body['resume_path'], RESUME_PATH)
            # 硬条件一次写全，否则首次编辑会因为「多出键」莫名要求确认
            self.assertEqual(body['hard_conditions'],
                             {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'})
            self.assertIn('简历 resume.md', page.inner_text('body'))

    def test_card_says_resume_unset_when_goal_has_none(self):
        with page_with_goal(self.bundle, goals=[{**GOAL, 'resume_path': None}]) as page:
            self.assertIn('简历 未指定', page.inner_text('body'))

    # ── 首次引导：城市不是自动变硬的（R4 P0-2）＋ 失败文案（P0-4）──
    def test_wizard_leaves_city_soft_unless_box_checked(self):
        with wizard_page(self.bundle) as page:
            body = run_wizard(page, city='杭州', only_city=False)
            self.assertEqual(body['city'], '杭州')                    # 普通筛选字段还在
            self.assertNotIn('city', body['hard_conditions'])         # 但没变硬
            self.assertEqual(body['hard_conditions'],
                             {'platform': 'boss', 'work_mode': 'keyword'})
            self.assertEqual(body['resume_path'], RESUME_PATH)        # 简历随目标保存

    def test_wizard_writes_city_only_when_box_checked(self):
        with wizard_page(self.bundle) as page:
            body = run_wizard(page, city='杭州', only_city=True)
            self.assertEqual(body['hard_conditions'],
                             {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'})

    def test_wizard_start_failure_says_goal_saved_not_started(self):
        with wizard_page(self.bundle) as page:
            page.evaluate("""() => {
              ys10.engine.start = async () => null;
              ys10.engine._startError = '当前任务正在采集';
            }""")
            page.get_by_placeholder('例如：产品助理').fill('前端开发')
            page.get_by_role('button', name='确认条件').click()
            page.get_by_role('button', name='开始找岗位').click()
            page.wait_for_timeout(250)
            text = page.inner_text('body')
            self.assertIn('目标已保存，尚未开始', text)
            self.assertIn('当前任务正在采集', text)
            self.assertNotIn('参数已保存', text)

    # ── 暂停失败：保留原状态，给出错误与重试 ───────────────────────
    def test_pause_failure_keeps_active_status_and_offers_retry(self):
        with page_with_goal(self.bundle, patch_throw='连接中断') as page:
            page.get_by_role('button', name='暂停', exact=True).click()
            page.wait_for_timeout(200)
            body = page.inner_text('body')
            self.assertIn('未能暂停', body)
            self.assertIn('进行中', body)          # 原状态还在，没改口
            self.assertNotIn('已暂停', body)
            self.assertEqual(page.get_by_role('button', name='重试暂停', exact=True).count(), 1)
            self.assertEqual(page.evaluate('patches.length'), 1)

    def test_pause_success_updates_from_response(self):
        paused = {**GOAL, 'status': 'paused'}
        with page_with_goal(self.bundle, patch=[{'ok': True, 'goal': paused}]) as page:
            page.get_by_role('button', name='暂停', exact=True).click()
            page.wait_for_timeout(200)
            body = page.inner_text('body')
            self.assertIn('已暂停', body)
            self.assertIn('继续', body)
            self.assertEqual(page.evaluate('patches[0].body'), {'status': 'paused'})
            self.assertIn('版本 1', body)          # 暂停不改内容版本

    # ── 顶栏连接指示说清主语 ──────────────────────────────────────
    def test_connection_indicator_names_local_backend(self):
        browser, payload = self.bundle
        with browser.new_context(viewport={'width': 900, 'height': 200}) as context:
            page = context.new_page()
            page.set_content('<div id="ind"></div>')
            page.add_style_tag(content=payload['css'])
            page.add_script_tag(content=payload['code'])
            page.evaluate("() => { ys10.setWs(true); ys10.mountIndicator(); }")
            page.wait_for_timeout(80)
            text = page.inner_text('#ind')
            self.assertIn('本地服务已连接', text)
            title = page.get_attribute('[data-testid=connection-indicator]', 'title') or ''
            self.assertIn('本地后端', title)
            self.assertIn('不代表', title)
            page.evaluate("() => { ys10.setWs(false); }")
            page.wait_for_timeout(80)
            self.assertIn('本地服务未连接', page.inner_text('#ind'))

    def test_indicator_flips_when_a_real_request_cannot_reach_backend(self):
        """WS 还连着也不能说「已连接」：HTTP 请求网络层失败就立刻改口。"""
        browser, payload = self.bundle
        with browser.new_context(viewport={'width': 900, 'height': 200}) as context:
            page = context.new_page()
            page.set_content('<div id="ind"></div>')
            page.add_style_tag(content=payload['css'])
            page.add_script_tag(content=payload['code'])
            page.evaluate("() => { ys10.setWs(true); ys10.mountIndicator(); }")
            page.wait_for_timeout(80)
            self.assertIn('本地服务已连接', page.inner_text('#ind'))

            # 走真实的 api 封装（不是桩），只让 fetch 在网络层失败
            page.evaluate(
                """async () => {
                  window.fetch = async () => { throw new TypeError('Failed to fetch'); };
                  await ys10.api.getPlatforms().catch(() => null);
                }""")
            page.wait_for_timeout(80)
            text = page.inner_text('#ind')
            self.assertIn('本地服务未连接', text)
            self.assertNotIn('本地服务已连接', text)

            # 请求又能通了（哪怕返回 4xx 也算连得上）→ 改回已连接
            page.evaluate(
                """async () => {
                  window.fetch = async () => new Response('{}', {
                    status: 500, headers: { 'Content-Type': 'application/json' } });
                  await ys10.api.getPlatforms().catch(() => null);
                }""")
            page.wait_for_timeout(80)
            self.assertIn('本地服务已连接', page.inner_text('#ind'))


if __name__ == '__main__':
    unittest.main()
