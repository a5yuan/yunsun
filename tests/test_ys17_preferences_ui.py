"""YS-17：目标偏好面板（`PreferencesPanel.vue`）的行为断言。

真跑 Vue 组件 + Playwright，**不启后端、不连桌面端**：vite lib build 出真实产物，
Playwright 加载后把 `api` 的 `getGoals` / `getGoalPreferences` /
`changeGoalPreference` / `revertGoalPreference` / `deleteGoalPreference` /
`setPreferencesLearning` 全换成桩。接口形状来自 `legion/delta-r11` 已落地的
`server/routes_preferences.py`（读取返回 `preferences`，写入回执在 `preference`），
所以这些是**契约桩，不是真接口联调**。

断言的是行为，不绑 class 名：

- 两栏分开「我确认的 / 根据反馈推测」；推测项显示可信度与衰减后权重；
- 依据可展开：来源岗位、反馈时间、初始可信度、当前权重；不渲染简历路径/密钥；
- 来源岗位已移除时标记「来源不可用」并停止采用；
- 确认/纠正/删除带 `revision`；保存中锁定当前行，收到回执才更新列表与排序；
- 纠正失败保留编辑稿并显示错误；撤销=复制上一版（回执返回上一版内容）；
- 删除前说明会清除该条全部版本且不可撤销；取消不发请求；
- 学习开关关闭时提示「迟到反馈不会写入」，失败保持原状态；
- 切目标先清空上一目标条目与编辑稿，迟到的旧回包丢弃。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys17_preferences_ui.py -q
    YS17_SHOTS=1 python -m pytest tests/test_ys17_preferences_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-17-preferences.png`（**组件级**
Playwright + **契约桩**接口，非 WebView2，也不是真接口联调；build 时
`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时隔离目录，见 `bundle()`）。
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

GOALS = [
    {
        'id': 'g1', 'title': '前端开发', 'query': '前端开发', 'platform': 'boss',
        'city': '杭州', 'work_mode': 'keyword',
        'hard_conditions': {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'},
        'status': 'active', 'version': 1,
        'created_at': 1800000000, 'updated_at': 1800000000,
    },
    {
        'id': 'g2', 'title': '数据工程师', 'query': '数据工程师', 'platform': 'boss',
        'city': '杭州', 'work_mode': 'keyword',
        'hard_conditions': {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'},
        'status': 'paused', 'version': 1,
        'created_at': 1800000001, 'updated_at': 1800000001,
    },
]

# 假数据。故意塞入 resume_path / api_key：界面只该渲染白名单字段。
CONFIRMED = {
    'id': 'p-conf', 'goal_id': 'g1', 'revision': 2, 'kind': 'confirmed',
    'key': 'work_mode', 'value': '混合办公',
    'source': {'job_id': 'j1', 'feedback_id': 'f1', 'available': True},
    'confidence': 1.0, 'weight': 1.0, 'observed_at': 1797206400,
    'usable': True, 'blocked_by': [],
}

INFERRED = {
    'id': 'p-inf', 'goal_id': 'g1', 'revision': 1, 'kind': 'inferred',
    'key': 'industry', 'value': '互联网',
    'source': {'job_id': 'j7', 'feedback_id': 'f9', 'available': True},
    'confidence': 0.8, 'weight': 0.4, 'observed_at': 1797000000,
    'usable': True, 'blocked_by': [],
    'resume_path': 'C:/Users/demo/resume.md',
    'api_key': 'sk-secret-ys17',
}

ENTRY = """
import { createApp } from 'vue';
import PreferencesPanel from '@/components/PreferencesPanel.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api } from '@/api';
export const mount = () => createApp(PreferencesPanel).mount('#app');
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
                   lib: { entry: 'scripts/ys17.js', formats: ['iife'], name: 'ys17' } },
          plugins: [{
            name: 'ys17-entry',
            resolveId(id) { if (id.endsWith('ys17.js')) return id; },
            load(id) { if (id.endsWith('ys17.js')) return %s; }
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
def page_with_prefs(bundle_, goals=None, prefs=None, learning=False, queues=None):
    """干净页面：真实组件 + 契约桩。`calls` 记录每次写请求。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': 960, 'height': 760}) as context:
        page = context.new_page()
        page.set_content('<div id="app" class="p-4"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(init) => {
              const { api } = ys17;
              window.calls = { change: [], revert: [], delete: [], learning: [] };
              window.queues = init.queues || {};
              window.pendingResolvers = {};
              function nextItem(op) {
                const q = window.queues[op] || [];
                return q.length ? q.shift() : null;
              }
              function settle(item) {
                if (!item) return { ok: false, error: '未配置桩回包' };
                if (item.error) throw new Error(item.error);
                if (item.reply) return item.reply;
                return { ok: false, error: '未配置桩回包' };
              }
              api.getGoals = async () => ({ ok: true, goals: init.goals });
              api.getGoalPreferences = async (id) => {
                const cfg = (init.prefs || {})[id];
                if (cfg === 'pending') {
                  return new Promise((resolve) => { window.pendingResolvers[id] = resolve; });
                }
                if (!cfg) return { ok: true, preferences: [], learning: init.learning };
                return { ok: true, preferences: cfg, learning: init.learning };
              };
              api.changeGoalPreference = async (id, body) => {
                window.calls.change.push(JSON.parse(JSON.stringify({ id, body })));
                const item = nextItem('change');
                if (item && item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers.change = resolve; });
                }
                return settle(item);
              };
              api.revertGoalPreference = async (id, body) => {
                window.calls.revert.push(JSON.parse(JSON.stringify({ id, body })));
                const item = nextItem('revert');
                if (item && item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers.revert = resolve; });
                }
                return settle(item);
              };
              api.deleteGoalPreference = async (id, body) => {
                window.calls.delete.push(JSON.parse(JSON.stringify({ id, body })));
                const item = nextItem('delete');
                if (item && item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers.delete = resolve; });
                }
                return settle(item);
              };
              api.setPreferencesLearning = async (enabled) => {
                window.calls.learning.push(enabled);
                const item = nextItem('learning');
                if (item && item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers.learning = resolve; });
                }
                return settle(item);
              };
              ys17.mount();
            }""",
            {
                'goals': goals if goals is not None else GOALS,
                'prefs': prefs if prefs is not None else {'g1': [CONFIRMED, INFERRED]},
                'learning': learning,
                'queues': queues or {},
            },
        )
        page.wait_for_timeout(120)
        yield page


def resolve(page, key, reply):
    page.evaluate(
        "([key, reply]) => { window.pendingResolvers[key](reply); }",
        [key, reply],
    )
    page.wait_for_timeout(120)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS17PreferencesPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 两栏 + 推测可信度/权重 + 依据可展开且不泄露简历/密钥 ─────────
    def test_two_columns_show_evidence_and_hide_resume_and_secret(self):
        with page_with_prefs(self.bundle, learning=True) as page:
            body = page.inner_text('[data-testid=preferences-panel]')
            self.assertIn('我确认的（1）', body)
            self.assertIn('根据反馈推测（1）', body)
            self.assertIn('当前目标', body)
            self.assertIn('前端开发', page.inner_text('[data-testid=preference-goal-name]'))

            confirmed_col = page.inner_text('[data-testid=pref-col-confirmed]')
            inferred_col = page.inner_text('[data-testid=pref-col-inferred]')
            self.assertIn('混合办公', confirmed_col)
            self.assertNotIn('互联网', confirmed_col)
            self.assertIn('互联网', inferred_col)
            self.assertNotIn('混合办公', inferred_col)
            self.assertIn('可信度 0.80', inferred_col)
            self.assertIn('衰减后权重 0.40', inferred_col)

            # 依据默认收起，点开才展示来源岗位 / 时间 / 初始与当前可信度
            self.assertEqual(page.locator('[data-testid=pref-evidence-p-inf]').count(), 0)
            page.get_by_test_id('pref-evidence-toggle-p-inf').click()
            evidence = page.inner_text('[data-testid=pref-evidence-p-inf]')
            self.assertIn('j7', evidence)
            self.assertIn('UTC', evidence)
            self.assertIn('0.80', evidence)
            self.assertIn('0.40', evidence)

            # 简历路径与密钥永远不该出现在界面
            full = page.inner_text('body')
            self.assertNotIn('C:/Users/demo/resume.md', full)
            self.assertNotIn('sk-secret-ys17', full)

    def test_source_unavailable_is_marked_and_stops_being_adopted(self):
        removed = {
            **INFERRED,
            'source': {'job_id': 'j7', 'feedback_id': 'f9', 'available': False},
            'usable': False,
            'blocked_by': ['SOURCE_UNAVAILABLE'],
        }
        with page_with_prefs(self.bundle, learning=True, prefs={'g1': [removed]}) as page:
            col = page.inner_text('[data-testid=pref-col-inferred]')
            self.assertIn('来源不可用', col)
            self.assertIn('停止采用', col)

    def test_empty_state_explains_direct_sort_without_feedback(self):
        with page_with_prefs(self.bundle, learning=False, prefs={'g1': []}) as page:
            body = page.inner_text('[data-testid=preferences-panel]')
            self.assertIn('首次为空可以直接排序', body)
            self.assertIn('迟到反馈不会写入', body)

    # ── 确认：带修订号、保存中禁用当前行、收到回执才移动并增修订 ─────
    def test_confirm_locks_row_and_updates_only_after_reply(self):
        reply = {
            **INFERRED,
            'revision': 2, 'kind': 'confirmed', 'value': '互联网',
            'confidence': 1.0, 'weight': 1.0, 'observed_at': 1797206500,
        }
        with page_with_prefs(
            self.bundle, learning=True,
            queues={'change': [{'pending': True}]},
        ) as page:
            page.get_by_test_id('pref-confirm-p-inf').click()
            page.wait_for_timeout(60)

            calls = page.evaluate('calls.change')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['id'], 'g1')
            self.assertEqual(
                calls[0]['body'],
                {'entry_id': 'p-inf', 'revision': 1, 'op': 'confirm'},
            )
            # 保存中：当前行按钮禁用，列表尚未乐观移动
            confirm = page.get_by_test_id('pref-confirm-p-inf')
            self.assertTrue(confirm.is_disabled())
            self.assertIn('保存中', confirm.inner_text())
            self.assertIn('互联网', page.inner_text('[data-testid=pref-col-inferred]'))
            self.assertNotIn('互联网', page.inner_text('[data-testid=pref-col-confirmed]'))

            resolve(page, 'change', {'ok': True, 'preference': reply})
            self.assertEqual(len(page.evaluate('calls.change')), 1)
            self.assertIn('互联网', page.inner_text('[data-testid=pref-col-confirmed]'))
            self.assertNotIn('互联网', page.inner_text('[data-testid=pref-col-inferred]'))
            self.assertIn('修订 2', page.inner_text('[data-testid=pref-col-confirmed]'))

    # ── 纠正：失败保留编辑稿并报错；成功用回执更新值 ─────────────────
    def test_correct_failure_keeps_draft_then_retry_succeeds(self):
        corrected = {
            **INFERRED,
            'revision': 2, 'kind': 'confirmed', 'value': '制造业',
            'confidence': 1.0, 'weight': 1.0,
        }
        with page_with_prefs(
            self.bundle, learning=True,
            queues={'change': [
                {'error': '偏好已被修改，请刷新后重试'},
                {'reply': {'ok': True, 'preference': corrected}},
            ]},
        ) as page:
            page.get_by_test_id('pref-correct-p-inf').click()
            page.locator('[data-testid=pref-correct-input-p-inf] input').fill('制造业')
            page.get_by_test_id('pref-correct-save-p-inf').click()
            page.wait_for_timeout(120)

            self.assertIn('纠正失败', page.inner_text('[data-testid=pref-error-p-inf]'))
            # 失败保留编辑稿，不能清空或悄悄回滚
            self.assertEqual(
                page.locator('[data-testid=pref-correct-input-p-inf] input').input_value(),
                '制造业',
            )
            calls = page.evaluate('calls.change')
            self.assertEqual(
                calls[0]['body'],
                {'entry_id': 'p-inf', 'revision': 1, 'op': 'correct', 'value': '制造业'},
            )

            page.get_by_test_id('pref-correct-save-p-inf').click()
            page.wait_for_timeout(120)
            self.assertEqual(len(page.evaluate('calls.change')), 2)
            self.assertEqual(
                page.evaluate('calls.change[1].body'),
                {'entry_id': 'p-inf', 'revision': 1, 'op': 'correct', 'value': '制造业'},
            )
            self.assertIn('制造业', page.inner_text('[data-testid=pref-col-confirmed]'))
            self.assertEqual(page.locator('[data-testid=pref-error-p-inf]').count(), 0)

    # ── 撤销：带修订号，回执返回上一版后界面同步 ─────────────────────
    def test_revert_uses_revision_and_syncs_previous_value(self):
        current = {
            **INFERRED,
            'revision': 3, 'kind': 'confirmed', 'value': '现场办公',
            'confidence': 1.0, 'weight': 1.0,
        }
        reverted = {
            **current,
            'revision': 4, 'kind': 'inferred', 'value': '混合办公',
            'confidence': 0.8, 'weight': 0.4,
        }
        with page_with_prefs(
            self.bundle, learning=True,
            prefs={'g1': [current]},
            queues={'revert': [{'reply': {'ok': True, 'preference': reverted}}]},
        ) as page:
            page.get_by_test_id('pref-revert-p-inf').click()
            page.wait_for_timeout(120)
            self.assertEqual(
                page.evaluate('calls.revert[0].body'),
                {'entry_id': 'p-inf', 'revision': 3},
            )
            self.assertIn('混合办公', page.inner_text('[data-testid=pref-col-inferred]'))
            self.assertNotIn('现场办公', page.inner_text('[data-testid=preferences-panel]'))

    def test_revert_action_only_available_after_a_correction(self):
        # 首版没有「上一版」可撤销：界面不摆入口（纠正后才出现）
        with page_with_prefs(self.bundle, learning=True) as page:
            self.assertEqual(page.locator('[data-testid=pref-revert-p-inf]').count(), 0)
            self.assertEqual(page.locator('[data-testid=pref-item-p-conf]').count(), 1)

    def test_revert_removed_reply_removes_entry(self):
        removed = {
            **INFERRED, 'revision': 3,
        }
        with page_with_prefs(
            self.bundle, learning=True,
            prefs={'g1': [removed]},
            queues={'revert': [{'reply': {
                'ok': True,
                'preference': {'id': 'p-inf', 'goal_id': 'g1', 'deleted': True,
                               'mode': 'removed', 'revision': 1},
            }}]},
        ) as page:
            page.get_by_test_id('pref-revert-p-inf').click()
            page.wait_for_timeout(120)
            self.assertEqual(page.locator('[data-testid=pref-item-p-inf]').count(), 0)

    # ── 删除：先说明不可撤销；取消不写；确认后软删移除 ───────────────
    def test_delete_warns_irreversible_and_removes_after_reply(self):
        with page_with_prefs(
            self.bundle, learning=True,
            queues={'delete': [{'reply': {
                'ok': True,
                'preference': {'id': 'p-inf', 'goal_id': 'g1', 'deleted': True, 'mode': 'soft', 'revision': 2},
            }}]},
        ) as page:
            page.get_by_test_id('pref-delete-p-inf').click()
            warning = page.inner_text('[data-testid=pref-delete-confirm-p-inf]')
            self.assertIn('清除该条全部版本且不可撤销', warning)
            self.assertIn('不删除原复核记录', warning)

            page.get_by_test_id('pref-delete-cancel-p-inf').click()
            page.wait_for_timeout(60)
            self.assertEqual(len(page.evaluate('calls.delete')), 0)
            self.assertEqual(page.locator('[data-testid=pref-item-p-inf]').count(), 1)

            page.get_by_test_id('pref-delete-p-inf').click()
            page.get_by_test_id('pref-delete-yes-p-inf').click()
            page.wait_for_timeout(120)
            self.assertEqual(
                page.evaluate('calls.delete[0].body'),
                {'entry_id': 'p-inf', 'revision': 1},
            )
            self.assertEqual(page.locator('[data-testid=pref-item-p-inf]').count(), 0)
            self.assertEqual(page.locator('[data-testid=pref-item-p-conf]').count(), 1)

    # ── 学习开关：失败保持原状态；关闭提示迟到反馈不写入 ────────────
    def test_learning_toggle_failure_keeps_state_then_success_updates(self):
        with page_with_prefs(
            self.bundle, learning=False,
            queues={'learning': [
                {'error': '后端暂时不可用'},
                {'reply': {'ok': True, 'learning': True}},
            ]},
        ) as page:
            toggle = page.get_by_test_id('preference-learning-toggle')
            self.assertFalse(toggle.is_checked())
            self.assertIn('迟到反馈不会写入',
                          page.inner_text('[data-testid=preference-learning-note]'))

            toggle.click()
            page.wait_for_timeout(120)
            self.assertIn('学习开关未保存',
                          page.inner_text('[data-testid=preference-learning-error]'))
            self.assertFalse(toggle.is_checked())  # 失败保持原状态

            toggle.click()
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate('calls.learning'), [True, True])
            self.assertTrue(toggle.is_checked())
            self.assertNotIn('迟到反馈不会写入',
                             page.inner_text('[data-testid=preference-learning-note]'))

    # ── 切目标：先清空上一目标；迟到旧回包丢弃 ───────────────────────
    def test_goal_switch_clears_entries_and_discards_stale_reply(self):
        other_entry = {
            **INFERRED,
            'id': 'p-g2', 'goal_id': 'g2', 'value': '制造业',
            'source': {'job_id': 'j9', 'feedback_id': 'f-g2', 'available': True},
        }
        with page_with_prefs(
            self.bundle, learning=True,
            prefs={'g1': [INFERRED], 'g2': 'pending'},
        ) as page:
            self.assertIn('互联网', page.inner_text('[data-testid=pref-col-inferred]'))

            page.get_by_test_id('preference-goal-g2').click()
            page.wait_for_timeout(60)
            # 切目标立刻清空上一目标条目
            self.assertEqual(page.locator('[data-testid=pref-item-p-inf]').count(), 0)
            self.assertNotIn('互联网', page.inner_text('[data-testid=preferences-panel]'))
            self.assertIn('数据工程师', page.inner_text('[data-testid=preference-goal-name]'))

            # 切回 g1（g1 立即回包），再让 g2 的迟到回包到达
            page.get_by_test_id('preference-goal-g1').click()
            page.wait_for_timeout(120)
            self.assertIn('互联网', page.inner_text('[data-testid=pref-col-inferred]'))
            page.evaluate(
                "([reply]) => { window.pendingResolvers.g2(reply); }",
                [{'ok': True, 'preferences': [other_entry], 'learning': True}],
            )
            page.wait_for_timeout(120)
            body = page.inner_text('[data-testid=preferences-panel]')
            self.assertIn('前端开发', page.inner_text('[data-testid=preference-goal-name]'))
            self.assertIn('互联网', body)
            self.assertNotIn('制造业', body)
            self.assertEqual(page.locator('[data-testid=pref-item-p-g2]').count(), 0)

    # ── 截图（组件级、契约桩，非 WebView2）──────────────────────────
    @unittest.skipUnless(os.environ.get('YS17_SHOTS') == '1',
                         'set YS17_SHOTS=1 to refresh screenshot')
    def test_ys17_preferences_screenshot(self):
        with page_with_prefs(self.bundle, learning=True) as page:
            page.get_by_test_id('pref-evidence-toggle-p-inf').click()
            page.wait_for_timeout(80)
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-17-preferences.png'
            page.locator('[data-testid=preferences-panel]').screenshot(path=str(path))
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
