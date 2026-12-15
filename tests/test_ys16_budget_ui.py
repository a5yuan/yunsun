"""YS-16：AI 预算与用量面板（`BudgetPanel.vue`）的行为断言。

真跑 Vue 组件 + Playwright，**不启后端、不连桌面端**：vite lib build 出真实产物，
Playwright 加载后把 `gatewayApi` 的 `get` / `save` / `usage` 全换成桩。
桩的形状按**真实后端**（`server/routes_ai_gateway.py` + `src/model_gateway.py`）
抄回来，**不是**真接口联调：

- `GET /api/ai/gateway` → `{ok, gateway:{providers:{name:{model,capabilities,
  inputMicroPer1k,outputMicroPer1k}}, routes, authorized:{name:bool},
  limits:{dailyMicro,monthlyMicro,goalMicro}, goalLimits:{goalId:micro}, frozen[]},
  credentialsSource}`
- `PUT /api/ai/gateway` 接受字典 `{providers?, authorized?, limits?, goalLimits?, routes?, frozen?}`
- `GET /api/ai/usage` → `{ok, usage:{utc, now, day, month, goals[]}}`，桶字段
  `settledMicro / heldMicro / remainingMicro / limitMicro / resetAt`

断言的是**行为**，不绑 class 名：

- 供应商授权**默认不勾选**（authorized 缺键或 false 都按未授权），逐行标「不会调用」；
- 点一次保存只发**一次** PUT，保存中按钮禁用；额度以元输入、提交为微元整数；
  保存体只含后端接受的 `authorized` / `limits` 字典（不是 `providers[]` 数组、不是 `budgets`）；
- 保存失败**保留输入**并给「重试」，重试再发一次；
- 用量表分列 已结算 / 已预留 / 剩余，**不把预留算成已花**：超限差额只按已结算算；
- 重置时间取 `day.resetAt` / `month.resetAt`，固定按 UTC 展示并注明时区
  （浏览器时区故意设成 Asia/Shanghai，本地格式化会得到 16:00，UTC 才是 08:00）；
- 额度为 0 时明写「禁止付费」。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys16_budget_ui.py -q
    YS16_SHOTS=1 python -m pytest tests/test_ys16_budget_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-16-budget.png`（**组件级** Playwright，
非 WebView2；接口全部是**克隆真实形状的桩**，不是真接口联调；build 时 `BOSS_DATA_DIR` /
`BOSS_APPDATA_DIR` 指向临时隔离目录，见 `bundle()`）。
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

# 假数据：假供应商 / 假金额，字段严格按 `gateway.gateway_config()` 的真实输出
GATEWAY = {
    'providers': {
        'primary': {
            'model': 'model-alpha', 'capabilities': ['screen'],
            'inputMicroPer1k': 1200, 'outputMicroPer1k': 3600,
        },
        'backup': {
            'model': 'model-beta', 'capabilities': ['screen'],
            'inputMicroPer1k': 800, 'outputMicroPer1k': 2400,
        },
    },
    'routes': {'primary': 'primary', 'fallback': 'backup'},
    # backup 缺 authorized 键：必须按未授权处理，不能当已授权
    'authorized': {'primary': False},
    'limits': {'dailyMicro': 5_000_000, 'monthlyMicro': 50_000_000, 'goalMicro': 10_000_000},
    'goalLimits': {'goal-1': 3_000_000},
    'frozen': [],
}

CREDENTIALS_SOURCE = 'config'

# `gateway.usage()` 的真实输出：day / month 有 resetAt，goals[] 按目标分列
USAGE = {
    'utc': True,
    'now': 1799000000,
    'day': {
        'start': 1798934400,
        'settledMicro': 610_000, 'heldMicro': 900_000,
        'remainingMicro': 490_000, 'limitMicro': 2_000_000,
        # 1800000000 = 2027-01-15 08:00:00 UTC（Asia/Shanghai 是 16:00）
        'resetAt': 1800000000,
    },
    # 已结算 6.10 超过上限 5.00 → 还差 1.10；已预留 0.90 不算进已花
    'month': {
        'start': 1798761600,
        'settledMicro': 6_100_000, 'heldMicro': 900_000,
        'remainingMicro': 0, 'limitMicro': 5_000_000,
        'resetAt': 1801440000,
    },
    'goals': [
        {
            'goalId': 'goal-1',
            'settledMicro': 1_000_000, 'heldMicro': 0,
            'remainingMicro': 2_000_000, 'limitMicro': 3_000_000,
            'resetAt': None,
        },
    ],
}

# 已结算没超限，但已结算 + 已预留超了：剩余归 0，**不应**报「还差」（不把预留算成已花）
HELD_HEAVY = {
    'utc': True,
    'now': 1799000000,
    'day': {
        'start': 1798934400,
        'settledMicro': 600_000, 'heldMicro': 900_000,
        'remainingMicro': 0, 'limitMicro': 1_000_000,
        'resetAt': 1800000000,
    },
    'month': {
        'start': 1798761600,
        'settledMicro': 1_000_000, 'heldMicro': 0,
        'remainingMicro': 9_000_000, 'limitMicro': 10_000_000,
        'resetAt': 1801440000,
    },
    'goals': [
        {
            'goalId': 'goal-zero',
            'settledMicro': 0, 'heldMicro': 0,
            'remainingMicro': 0, 'limitMicro': 0,
            'resetAt': None,
        },
    ],
}

ENTRY = """
import { createApp } from 'vue';
import BudgetPanel from '@/components/BudgetPanel.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { gatewayApi } from '@/api';
export const mount = () => createApp(BudgetPanel).mount('#app');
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
                   lib: { entry: 'scripts/ys16.js', formats: ['iife'], name: 'ys16' } },
          plugins: [{
            name: 'ys16-entry',
            resolveId(id) { if (id.endsWith('ys16.js')) return id; },
            load(id) { if (id.endsWith('ys16.js')) return %s; }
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
def page_with_budget(bundle_, gateway=None, usage=None, save_mode='ok',
                     viewport=(820, 760), timezone='Asia/Shanghai'):
    """一个干净页面：真实组件 + 契约桩。`saves` 记录每一次 PUT 载荷。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]},
                             timezone_id=timezone) as context:
        page = context.new_page()
        page.set_content('<div id="app" class="p-5"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(init) => {
              const { gatewayApi } = ys16;
              window.getCalls = 0;
              window.usageCalls = 0;
              window.saves = [];
              gatewayApi.get = async () => {
                window.getCalls++;
                return { ok: true, gateway: init.gateway, credentialsSource: 'config' };
              };
              gatewayApi.usage = async () => {
                window.usageCalls++;
                return { ok: true, usage: init.usage };
              };
              gatewayApi.save = async (payload) => {
                window.saves.push(JSON.parse(JSON.stringify(payload)));
                if (init.saveMode === 'throw') throw new Error('后端暂时不可用');
                if (init.saveMode === 'pending') {
                  return new Promise((resolve) => {
                    window.__resolveSave = () => resolve({ ok: true, gateway: init.savedGateway || init.gateway });
                  });
                }
                return { ok: true, gateway: init.savedGateway || init.gateway };
              };
              ys16.mount();
            }""",
            {'gateway': gateway if gateway is not None else GATEWAY,
             'usage': usage if usage is not None else USAGE,
             'saveMode': save_mode},
        )
        page.wait_for_timeout(100)
        yield page


def row_text(page, key):
    return page.inner_text(f'[data-testid=budget-usage-{key}]')


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS16BudgetPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 默认不授权 ──────────────────────────────────────────────────
    def test_providers_default_to_unauthorized(self):
        with page_with_budget(self.bundle) as page:
            body = page.inner_text('[data-testid=budget-panel]')
            self.assertIn('AI 预算', body)
            for pid in ('primary', 'backup'):
                box = page.locator(f'[data-testid=budget-provider-toggle-{pid}]')
                self.assertFalse(box.is_checked(), f'{pid} 默认必须未勾选')
                self.assertEqual(
                    page.inner_text(f'[data-testid=budget-provider-off-{pid}]'), '不会调用')
            # 供应商字典的 key 与 model 都渲染出来
            self.assertIn('primary · model-alpha', body)
            # 未改任何勾选直接保存：提交的 authorized 是全量字典，全是未授权
            page.get_by_test_id('budget-save').click()
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate('saves.length'), 1)
            self.assertEqual(
                page.evaluate('saves[0].authorized'),
                {'primary': False, 'backup': False},
            )
            # 只发后端接受的字段：authorized + limits（不是 providers[] / budgets）
            self.assertEqual(
                page.evaluate('Object.keys(saves[0]).sort()'),
                ['authorized', 'limits'],
            )
            self.assertEqual(
                page.evaluate('saves[0].limits'),
                {'dailyMicro': 5_000_000, 'monthlyMicro': 50_000_000,
                 'goalMicro': 10_000_000},
            )

    # ── 保存一次只发一次；保存中禁用；元 → 微元 ─────────────────────
    def test_save_once_sends_one_put_and_disables_while_saving(self):
        with page_with_budget(self.bundle, save_mode='pending') as page:
            page.get_by_test_id('budget-day-input').fill('8.5')
            page.get_by_test_id('budget-month-input').fill('100')
            page.get_by_test_id('budget-goal-input').fill('0.25')
            page.get_by_test_id('budget-provider-toggle-backup').check()
            page.wait_for_timeout(40)
            page.get_by_test_id('budget-save').click()
            page.wait_for_timeout(80)

            button = page.get_by_test_id('budget-save')
            self.assertTrue(button.is_disabled(), '保存中必须禁用')
            self.assertIn('保存中', button.inner_text())
            # 保存中按钮再次触发也不该补发第二次请求
            page.evaluate("document.querySelector('[data-testid=budget-save]').click()")
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('saves.length'), 1)
            self.assertEqual(
                page.evaluate('saves[0]'),
                {'authorized': {'primary': False, 'backup': True},
                 'limits': {'dailyMicro': 8_500_000, 'monthlyMicro': 100_000_000,
                            'goalMicro': 250_000}},
            )

            page.evaluate('window.__resolveSave()')
            page.wait_for_timeout(120)
            self.assertFalse(button.is_disabled())
            self.assertEqual(page.inner_text('[data-testid=budget-save-note]'), '已保存')
            self.assertEqual(page.evaluate('saves.length'), 1)

    # ── 失败保留输入并给重试 ────────────────────────────────────────
    def test_save_failure_keeps_inputs_and_retry_resends(self):
        with page_with_budget(self.bundle, save_mode='throw') as page:
            page.get_by_test_id('budget-day-input').fill('3.2')
            page.get_by_test_id('budget-month-input').fill('20')
            page.get_by_test_id('budget-goal-input').fill('1.5')
            page.get_by_test_id('budget-provider-toggle-primary').check()
            page.get_by_test_id('budget-save').click()
            page.wait_for_timeout(120)

            self.assertIn('保存失败', page.inner_text('[data-testid=budget-save-error]'))
            # 失败后输入必须原样保留，不能被清空 / 回滚
            self.assertEqual(page.input_value('[data-testid=budget-day-input]'), '3.2')
            self.assertEqual(page.input_value('[data-testid=budget-month-input]'), '20')
            self.assertEqual(page.input_value('[data-testid=budget-goal-input]'), '1.5')
            self.assertTrue(page.get_by_test_id('budget-provider-toggle-primary').is_checked())
            self.assertEqual(page.evaluate('saves.length'), 1)
            self.assertEqual(
                page.evaluate('saves[0].limits'),
                {'dailyMicro': 3_200_000, 'monthlyMicro': 20_000_000,
                 'goalMicro': 1_500_000},
            )
            retry = page.get_by_test_id('budget-retry')
            self.assertTrue(retry.is_visible())

            # 后端恢复后点「重试」：发第二次同样的载荷，输入仍在
            page.evaluate(
                """() => {
                  ys16.gatewayApi.save = async (payload) => {
                    window.saves.push(JSON.parse(JSON.stringify(payload)));
                    return { ok: true, gateway: %s };
                  };
                }""" % json.dumps(GATEWAY))
            retry.click()
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate('saves.length'), 2)
            self.assertEqual(page.evaluate('saves[1]'), page.evaluate('saves[0]'))
            self.assertEqual(page.inner_text('[data-testid=budget-save-note]'), '已保存')
            self.assertEqual(page.locator('[data-testid=budget-save-error]').count(), 0)

    # ── 预留与已结算分列；超限差额不把预留算成已花 ───────────────────
    def test_usage_separates_settled_held_and_shortfall_ignores_held(self):
        with page_with_budget(self.bundle) as page:
            # 日：已结算 0.61、已预留 0.90、上限 2.00 → 剩余 0.49
            self.assertEqual(page.inner_text('[data-testid=budget-settled-day]'), '¥0.61')
            self.assertEqual(page.inner_text('[data-testid=budget-held-day]'), '¥0.90')
            self.assertEqual(page.inner_text('[data-testid=budget-remaining-day]'), '¥0.49')
            self.assertEqual(page.locator('[data-testid=budget-over-day]').count(), 0)
            # 月：已结算 6.10 超上限 5.00 → 还差 1.10；已预留 0.90 不在差额里
            self.assertEqual(page.inner_text('[data-testid=budget-settled-month]'), '¥6.10')
            self.assertEqual(page.inner_text('[data-testid=budget-held-month]'), '¥0.90')
            self.assertEqual(page.inner_text('[data-testid=budget-limit-month]'), '¥5.00')
            self.assertEqual(page.inner_text('[data-testid=budget-remaining-month]'), '¥0.00')
            over = page.inner_text('[data-testid=budget-over-month]')
            self.assertIn('还差 ¥1.10', over)
            self.assertNotIn('¥2.00', over)     # 预留没被算成已花
            # 目标：已结算与已预留也分列（用量表按 usage.goals[] 的 goalId 出行）
            self.assertEqual(
                page.inner_text('[data-testid="budget-settled-goal:goal-1"]'), '¥1.00')
            self.assertEqual(
                page.inner_text('[data-testid="budget-held-goal:goal-1"]'), '¥0.00')
            self.assertEqual(
                page.inner_text('[data-testid="budget-remaining-goal:goal-1"]'), '¥2.00')

    def test_held_alone_overflow_is_not_reported_as_spent(self):
        """已结算没超限、已预留把占用顶满：剩余归 0，但**不**报「还差」。"""
        with page_with_budget(self.bundle, usage=HELD_HEAVY) as page:
            self.assertEqual(page.inner_text('[data-testid=budget-settled-day]'), '¥0.60')
            self.assertEqual(page.inner_text('[data-testid=budget-held-day]'), '¥0.90')
            self.assertEqual(page.inner_text('[data-testid=budget-remaining-day]'), '¥0.00')
            self.assertEqual(page.locator('[data-testid=budget-over-day]').count(), 0)
            # 上限 0 = 禁止付费
            self.assertEqual(
                page.inner_text('[data-testid="budget-remaining-goal:goal-zero"]'), '禁止付费')
            self.assertIn('目标累计额度不自动重置', page.inner_text('[data-testid=budget-panel]'))

    # ── resetAt 按 UTC 展示并注明时区 ────────────────────────────────
    def test_reset_at_is_rendered_in_utc_with_timezone_note(self):
        # 上下文时区是 Asia/Shanghai：本地格式化会得到 16:00，只有显式 UTC 才是 08:00
        with page_with_budget(self.bundle) as page:
            note = page.inner_text('[data-testid=budget-reset-note]')
            self.assertIn('日额度 2027-01-15 08:00:00 UTC', note)
            self.assertIn('月额度 2027-02-01 00:00:00 UTC', note)
            self.assertNotIn('16:00', note)
            self.assertIn('按 UTC 换日换月', note)
            self.assertIn('不是本地时区', note)
            self.assertIn('不自动重置', note)

    # ── 截图（组件级、桩形状克隆真实后端，非 WebView2）────────────────
    @unittest.skipUnless(os.environ.get('YS16_SHOTS') == '1',
                         'set YS16_SHOTS=1 to refresh screenshot')
    def test_ys16_budget_screenshot(self):
        gateway = {
            **GATEWAY,
            'authorized': {'primary': True, 'backup': False},
        }
        with page_with_budget(self.bundle, gateway=gateway,
                              viewport=(820, 720)) as page:
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-16-budget.png'
            page.screenshot(path=str(path), full_page=True)
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
