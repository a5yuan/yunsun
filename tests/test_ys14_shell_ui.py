"""YS-14-A：关窗三选 / 退出进度 / 窗口设置（界面行为）。

真跑组件（vite lib build + Playwright），`runtimeApi` 全部是**桩**：
- 不发真请求、不真 quit、不碰真托盘；`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`
  指到临时目录。
- 断言的是界面行为，**不代表** `GET /api/runtime/state` /
  `POST /api/runtime/command` 已在真后端联调（Charlie R1 的后端仍待合并）。

覆盖：
- 三选：列出正在执行数、待确认数，说明「留在托盘后已授权计划仍可能运行」；
- 「记住我的选择」默认**不勾**，不勾就不写 `close_behavior`；勾了并确认才写；
- 「彻底退出」切进度页，启动/重复退出禁用；走到 stopped 才报「已停止运行」；
- 收尾超时：显示待核实任务与最后保存时间，**不标成功**；
- 「取消」不发任何请求；
- `409 STALE_RUN` 留在弹窗并显示错误码，不推进状态；
- 设置「窗口」组：关窗行为读回保存值、托盘菜单文案与悬停提示（只含运行数/待确认数）。

截图 `ys-14-close-dialog.png` / `ys-14-exit-progress.png` 是**组件级 + 桩接口**，
不是真桌面端；真实托盘/窗口仍需人工补拍（见 `docs/tickets/YS-14.md`）。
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

try:
    from playwright import sync_api as playwright
except ModuleNotFoundError as exc:  # 只在没装 Playwright 的机器上跳过
    if exc.name != 'playwright':
        raise
    playwright = None

WEBUI = Path(__file__).resolve().parents[1] / 'webui'
SHOTS = Path(__file__).resolve().parents[1] / 'docs/screenshots/ui-audit-2026-12-14'
TMP_BASE = Path('D:/tmp') if os.name == 'nt' else Path(tempfile.gettempdir())

ENTRY = """
import { createApp, h, ref } from 'vue';
import { createPinia } from 'pinia';
import CloseDialog from '@/components/CloseDialog.vue';
import ExitProgress from '@/components/ExitProgress.vue';
import SettingsSections from '@/components/SettingsSections.vue';
import { runtimeApi, api } from '@/api';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { runtimeApi, api, ExitProgress };

export function mountClose(init, opts) {
  const Root = {
    setup() {
      const open = ref(true);
      const state = ref(init.state);
      window.__open = (v) => { open.value = v; };
      window.__setState = (s) => { state.value = s; };
      return { open, state, opts };
    },
    render() {
      return h(CloseDialog, {
        modelValue: this.open,
        'onUpdate:modelValue': (v) => { this.open = v; },
        state: this.state,
        timeoutMs: this.opts.timeoutMs,
        pollMs: this.opts.pollMs,
        onStayed: () => { window.__events.push('stayed'); },
        onCancelled: () => { window.__events.push('cancelled'); },
        onQuitDone: () => { window.__events.push('quit-done'); },
        onStale: () => { window.__events.push('stale'); },
      });
    },
  };
  createApp(Root).use(createPinia()).mount('#app');
}

export function mountSettings() {
  const sections = ref(null);
  window.__reload = async () => { await sections.value.reload(); };
  const Root = {
    setup() { return { sections }; },
    render() { return h(SettingsSections, { ref: sections, tab: 'window' }); },
  };
  createApp(Root).use(createPinia()).mount('#app');
}
"""

# 桩：runtimeApi.state / command / setCloseBehavior；`calls` 数每一种请求发了几次
STUBS = """
(init) => {
  window.__events = [];
  window.states = (init.states || []).slice();
  window.commands = (init.commands || []).slice();
  window.calls = { state: 0, command: [], behavior: [] };
  window.savedBehavior = init.savedBehavior || null;
  window.behaviorFails = !!init.behaviorFails;

  const nextState = () => {
    if (window.states.length > 1) return window.states.shift();
    return window.states[0];
  };

  ys14.runtimeApi.state = async () => {
    calls.state++;
    return window.stateReply || nextState();
  };
  ys14.runtimeApi.command = async (body) => {
    calls.command.push(body);
    const reply = window.commands.length ? window.commands.shift() : null;
    if (reply && reply.ok === false) return reply;
    return reply || { ok: true, ...window.states[0], phase: body.action === 'quit' ? 'stopping' : window.states[0].phase };
  };
  ys14.runtimeApi.setCloseBehavior = async (behavior) => {
    calls.behavior.push(behavior);
    if (window.behaviorFails) {
      return { ok: false, code: 'HTTP_500', detail: '写入失败', status: 500 };
    }
    window.savedBehavior = behavior;
    const base = window.states[0] || {};
    return { ok: true, ...base, close_behavior: behavior };
  };

  // 设置组复用的其余接口：与 YS-14 无关，给最小可用桩，避免外呼
  ys14.api.getAiConfig = async () => ({
    provider: 'openai', base_url: 'https://api.example.com/v1', model: 'demo',
    api_key_masked: '', ack_privacy: true, source: 'config',
  });
  ys14.api.getAiResumes = async () => ({ ok: true, resumes: [], default_id: null });
  ys14.api.getAiPrompts = async () => ({
    ok: true, ai_prompts: {}, ai_user_prompt: '', defaults: {}, prompts_touched: false,
  });
  ys14.api.listAiModels = async () => ({ ok: true, models: [] });
}
"""

STATE = {
    'ok': True, 'run_id': 'run7', 'phase': 'active', 'window': 'visible',
    'paused': False, 'pending': 2, 'event_seq': 38, 'inflight': 1,
    'tray_available': True, 'close_behavior': 'ask', 'last_saved_at': 1765000000,
}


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
                   lib: { entry: 'scripts/ys14.js', formats: ['iife'], name: 'ys14' } },
          plugins: [{
            name: 'ys14-entry',
            resolveId(id) { if (id.endsWith('ys14.js')) return id; },
            load(id) { if (id.endsWith('ys14.js')) return %s; }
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
def page_with(bundle_, mount, init, opts=None):
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 1180, 'height': 940}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(STUBS, init)
        page.evaluate('(args) => ys14.%s(args.init, args.opts)' % mount,
                      {'init': init, 'opts': opts or {}})
        page.wait_for_timeout(150)
        yield page


def calls(page, name):
    return page.evaluate('calls[%s]' % json.dumps(name))


def events(page):
    return page.evaluate('window.__events')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestCloseDialogUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def open_dialog(self, state=None, opts=None, **init):
        first = dict(state or STATE)
        payload = {'states': [first], 'state': first}
        payload.update(init)
        return page_with(self.bundle, 'mountClose', payload, opts)

    # ── 三选与计数 ───────────────────────────────────────────────────
    def test_shows_counts_and_three_choices(self):
        with self.open_dialog() as page:
            text = page.inner_text('[data-testid=close-dialog]')
            self.assertIn('1 步', page.inner_text('[data-testid=close-inflight]'))
            self.assertIn('2 项', page.inner_text('[data-testid=close-pending]'))
            self.assertEqual(page.get_by_test_id('close-stay').inner_text(), '留在托盘')
            self.assertEqual(page.get_by_test_id('close-quit').inner_text(), '彻底退出')
            self.assertEqual(page.get_by_test_id('close-cancel').inner_text(), '取消')
            # 「留在托盘后已授权计划仍可能运行」必须写出来
            self.assertIn('已经授权的计划仍可能在后台继续运行', text)
            self.assertIn('已发出的邮件和消息无法撤回', text)
            self.assertEqual(calls(page, 'command'), [])

    def test_unknown_counts_are_not_shown_as_zero(self):
        state = dict(STATE)
        state.pop('inflight')
        with self.open_dialog(state=state) as page:
            self.assertIn('数量未知', page.inner_text('[data-testid=close-inflight]'))

    # ── 记住我的选择：默认不勾、勾了才写 ─────────────────────────────
    def test_remember_is_unchecked_by_default_and_nothing_is_written(self):
        with self.open_dialog() as page:
            self.assertEqual(
                page.get_attribute('[data-testid=close-remember]', 'aria-checked'), 'false')
            page.get_by_test_id('close-stay').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'behavior'), [])       # 没勾就不写偏好
            self.assertEqual([c['action'] for c in calls(page, 'command')], ['hide'])
            self.assertEqual(calls(page, 'command')[0]['run_id'], 'run7')
            self.assertIn('stayed', events(page))

    def test_remember_checked_writes_behavior_once(self):
        with self.open_dialog() as page:
            page.get_by_test_id('close-remember').click()
            page.wait_for_timeout(80)
            self.assertEqual(
                page.get_attribute('[data-testid=close-remember]', 'aria-checked'), 'true')
            page.get_by_test_id('close-stay').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'behavior'), ['tray'])
            self.assertEqual(len(calls(page, 'command')), 1)

    def test_remember_write_failure_stops_before_closing(self):
        with self.open_dialog(behaviorFails=True) as page:
            page.get_by_test_id('close-remember').click()
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(250)
            # 记不住就别默默关窗：留在弹窗说明，取消勾选后还能继续
            note = page.inner_text('[data-testid=close-remember-note]')
            self.assertIn('没能记住', note)
            self.assertIn('HTTP_500', note)
            self.assertEqual(calls(page, 'command'), [])   # 没有接着退出
            self.assertEqual(page.get_by_test_id('close-quit').count(), 1)

    # ── 取消：零请求 ─────────────────────────────────────────────────
    def test_cancel_sends_nothing(self):
        with self.open_dialog() as page:
            page.get_by_test_id('close-remember').click()
            page.get_by_test_id('close-cancel').click()
            page.wait_for_timeout(150)
            self.assertEqual(calls(page, 'command'), [])
            self.assertEqual(calls(page, 'behavior'), [])
            self.assertEqual(events(page), ['cancelled'])
            self.assertFalse(page.evaluate('window.__open'))

    # ── 彻底退出：进度页 + 禁用重复 ───────────────────────────────────
    def test_quit_switches_to_progress_and_blocks_repeat(self):
        with self.open_dialog() as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(200)
            self.assertIn('正在保存进度并停止运行', page.inner_text('[data-testid=exit-headline]'))
            self.assertEqual(page.get_by_test_id('close-quit').count(), 0)   # 三选已收起
            self.assertTrue(page.get_by_test_id('close-quit-again').is_disabled())
            self.assertTrue(page.get_by_test_id('exit-start').is_disabled())
            self.assertTrue(page.get_by_test_id('exit-quit-again').is_disabled())
            # 结束之前不重复发 quit
            page.get_by_test_id('close-quit-again').click(force=True)
            page.wait_for_timeout(120)
            self.assertEqual(len(calls(page, 'command')), 1)

    def test_progress_reaching_stopped_is_reported(self):
        stopped = dict(STATE, phase='stopped')
        with self.open_dialog(states=[STATE, stopped, stopped],
                              commands=[stopped], opts={'pollMs': 50}) as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(400)
            self.assertIn('已停止运行', page.inner_text('[data-testid=exit-headline]'))
            self.assertIn('quit-done', events(page))
            self.assertEqual(page.get_by_test_id('exit-timeout').count(), 0)

    def test_timeout_shows_pending_verify_and_last_saved_without_success(self):
        with self.open_dialog(opts={'timeoutMs': 200, 'pollMs': 40}) as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(700)
            headline = page.inner_text('[data-testid=exit-headline]')
            self.assertIn('收尾超时', headline)
            self.assertNotIn('已停止运行', headline)
            box = page.inner_text('[data-testid=exit-timeout]')
            self.assertIn('待核实任务：2 项', box)
            self.assertIn('最后保存时间', box)
            self.assertIn('没有确认成功', box)
            self.assertIn('未', page.inner_text('[data-testid=exit-headline]'))  # 「未确认」

    def test_stale_run_keeps_dialog_and_shows_code(self):
        with self.open_dialog(commands=[{
            'ok': False, 'code': 'STALE_RUN',
            'detail': '运行编号已过期', 'status': 409,
        }]) as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(250)
            error = page.inner_text('[data-testid=close-error]')
            self.assertIn('STALE_RUN', error)
            self.assertIn('运行编号已经过期', error)
            self.assertIn('stale', events(page))
            # 不推进到进度页：还在三选，用户可以再确认一次
            self.assertEqual(page.get_by_test_id('close-quit').count(), 1)
            self.assertEqual(page.get_by_test_id('exit-progress').count(), 0)

    # ── 证据截图（组件级 + 桩接口）────────────────────────────────────
    def test_capture_screenshots_when_requested(self):
        if os.environ.get('YS14_CAPTURE') != '1':
            self.skipTest('set YS14_CAPTURE=1 to refresh the screenshots')
        SHOTS.mkdir(parents=True, exist_ok=True)

        paused = dict(STATE, paused=True, pending=3)
        with self.open_dialog(state=paused) as page:
            page.wait_for_timeout(150)
            page.screenshot(path=str(SHOTS / 'ys-14-close-dialog.png'), full_page=False)

        # 退出进度：stopping 文案 + 启动/重复退出禁用。
        # 桩必须回 stopping，否则轮询会把阶段写回 active，截图自相矛盾。
        stopping = dict(STATE, phase='stopping', inflight=1)
        with self.open_dialog(state=stopping, opts={'timeoutMs': 2000, 'pollMs': 50}) as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(250)
            page.screenshot(path=str(SHOTS / 'ys-14-exit-progress.png'), full_page=False)

        # 收尾超时：待核实任务 + 最后保存时间，不标成功
        with self.open_dialog(opts={'timeoutMs': 200, 'pollMs': 40}) as page:
            page.get_by_test_id('close-quit').click()
            page.wait_for_timeout(700)
            page.screenshot(path=str(SHOTS / 'ys-14-exit-timeout.png'), full_page=False)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestWindowSettingsUi(unittest.TestCase):
    """设置「窗口」组：读回保存的关窗行为 + 托盘文案（只展示，不调托盘）。"""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_saved_tray_behavior_and_tray_copy(self):
        state = dict(STATE, close_behavior='tray', paused=True, pending=2, inflight=3)
        with page_with(self.bundle, 'mountSettings', {'states': [state]}) as page:
            page.evaluate('async () => { await window.__reload(); }')
            page.wait_for_timeout(200)
            # 保存值回显：留在托盘被选中
            self.assertEqual(
                page.get_attribute('[data-testid=close-behavior-tray]', 'aria-pressed'), 'true')
            self.assertEqual(
                page.get_attribute('[data-testid=close-behavior-ask]', 'aria-pressed'), 'false')
            menu = page.inner_text('[data-testid=tray-menu-preview]')
            self.assertIn('打开工作台', menu)
            self.assertIn('查看并恢复', menu)      # 已暂停
            self.assertNotIn('全部暂停', menu)
            self.assertIn('彻底退出', menu)
            tooltip = page.inner_text('[data-testid=tray-tooltip-preview]')
            self.assertIn('运行中 3 步', tooltip)
            self.assertIn('待确认 2 项', tooltip)
            self.assertNotIn('@', tooltip)        # 提示里不出现联系人 / 邮箱

    def test_saving_ask_restores_every_time_asking(self):
        state = dict(STATE, close_behavior='tray')
        with page_with(self.bundle, 'mountSettings', {'states': [state]}) as page:
            page.evaluate('async () => { await window.__reload(); }')
            page.wait_for_timeout(150)
            page.get_by_test_id('close-behavior-ask').click()
            page.get_by_test_id('close-behavior-save').click()
            page.wait_for_timeout(200)
            self.assertEqual(calls(page, 'behavior'), ['ask'])
            self.assertIn('仍会询问', page.inner_text('[data-testid=close-behavior-note]'))
            menu = page.inner_text('[data-testid=tray-menu-preview]')
            self.assertIn('全部暂停', menu)        # 未暂停 → 全部暂停


if __name__ == '__main__':
    unittest.main()
