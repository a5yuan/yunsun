"""YS-27 UI：批量工作台骨架（列表多选 / 确认冻结 / 结果汇总）的行为断言。

真跑 Vue 组件 + Pinia store，**不启后端**：vite lib build 出真实产物，Playwright 加载后
把 `libraryApi.jobs` / `workbenchApi.createBatch` 换成**桩**（回包字段照 `POST /api/workbench/batches`
的真实形状：`{ok, replayed, batch:{request_id, action, job_ids, created_at, state, counts, items}}`，
`reason` 用 `src/workbench_service.py` 的稳定短码 `ALREADY_SUBMITTED` / `NEEDS_VERIFICATION` /
`CLAIM_PENDING` / `NOT_FOUND`；**因为是桩，本文件不是真实接口联调结论**，
真接口由 `tests/test_ys27_workbench.py`（TestClient 走 `server/routes_workbench.py`）覆盖）。
断言的是**界面契约**：

1. 「当前页全选」只选已加载项，不发额外请求；「选择全部匹配」按 `next_cursor` 走完所有页，
   到 500 项截断并明说，`total` 中途变了立即中止并提示刷新；
2. 筛选变更清空未确认的选择并提示「筛选已变化，请重新选择」，游标回到第一页；
3. 点确认时深拷贝并冻结 job_ids：请求在途时改选择，发出去的那一批不变；
4. 请求中禁用重复提交，重复点击只发一次；
5. 结果汇总写清 成功 / 跳过 / 失败 与逐项 reason（短码译成中文，未知短码原样显示），并给出
   「已投 X、待核实 Y、已被占用 Z」的排除汇总（按服务端短码归类，兼容小写旧写法）；
6. 失败重试复用同一个 `request_id`（与 `job_ids` 一起冻结），成功后再开新弹窗才换新号。

可重复检查（断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys27_workbench_ui.py -q
    python -m pytest tests/test_ys27_workbench_ui.py -q -k freeze

截图留给 R2（本文件不产出截图）。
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

PLATFORMS = [
    {'name': 'boss', 'display_name': 'BOSS 直聘'},
    {'name': 'xhs', 'display_name': '小红书'},
]


def job(job_id, *, title='后端工程师', company='甲公司', platform='boss',
        updated_at=1_800_000_000, status='new'):
    return {
        'job_id': job_id, 'platform': platform, 'source_id': job_id,
        'title': title, 'company': company, 'updated_at': updated_at,
        'submitted': status == 'submitted', 'drafted': status == 'drafted',
        'claim_state': 'unknown' if status == 'unknown' else None,
        'status': status,
    }


def page_of(items, total, next_cursor=None):
    return {'items': items, 'total': total, 'next_cursor': next_cursor}


# 一页 3 条、总共 5 条（第二页 2 条）
PAGE1 = [job(f'job-{i}') for i in (1, 2, 3)]
PAGE2 = [job(f'job-{i}') for i in (4, 5)]

ENTRY = """
import { createApp, h } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import WorkbenchPage from '@/pages/WorkbenchPage.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api, libraryApi, workbenchApi } from '@/api';
const pinia = createPinia();
const app = createApp({ name: 'Host', render: () => h(WorkbenchPage) }).use(pinia);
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
                   lib: { entry: 'scripts/ys27.js', formats: ['iife'], name: 'ys27' } },
          plugins: [{
            name: 'ys27-entry',
            resolveId(id) { if (id.endsWith('ys27.js')) return id; },
            load(id) { if (id.endsWith('ys27.js')) return %s; }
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
def page_at(bundle_, pages, viewport=(1180, 760)):
    """一个干净页面：真实组件 + 桩接口。

    `__listCalls` 记 `libraryApi.jobs` 每次调用的参数，`__batchCalls` 记
    `workbenchApi.createBatch` 的载荷（JSON 深拷贝），`__rawBodies` 留原始对象引用
    好检查 job_ids 是否真被冻结；批次 promise 挂起，由用例自己 resolve。
    """
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """({platforms, pages}) => {
              const { api, libraryApi, workbenchApi, engine } = ys27;
              engine.platforms = platforms;
              engine.params.site = 'boss';
              api.getResults = async () => ({ jobs: [], file: '', files: [] });

              window.__pages = pages;
              window.__listCalls = [];
              // 桩：照契约回包（items / total / next_cursor），按 cursor 查页表
              libraryApi.jobs = async (p) => {
                window.__listCalls.push(JSON.parse(JSON.stringify(p || {})));
                const page = window.__pages[(p && p.cursor) || ''];
                if (!page) throw new Error('BAD_CURSOR ' + ((p && p.cursor) || ''));
                return { ok: true, items: page.items, total: page.total,
                         next_cursor: page.next_cursor };
              };

              window.__batchCalls = [];
              window.__rawBodies = [];
              window.__pendingBatches = [];
              workbenchApi.createBatch = (body) => {
                window.__batchCalls.push(JSON.parse(JSON.stringify(body)));
                window.__rawBodies.push(body);
                return new Promise((resolve) => window.__pendingBatches.push({ body, resolve }));
              };
              ys27.mount();
            }""",
            {'platforms': PLATFORMS, 'pages': pages},
        )
        page.wait_for_timeout(100)
        yield page


def flat(page, testid):
    """取 data-testid 的文本并把空白压平：模板换行不该让断言变脆。"""
    text = page.inner_text(f'[data-testid={testid}]')
    return ''.join(text.split())


def resolve_batch(page, batch):
    """把挂起的批次请求回包成 `batch`。"""
    page.evaluate(
        """(batch) => {
          const p = window.__pendingBatches.shift();
          if (!p) throw new Error('no pending batch');
          p.resolve({ ok: true, replayed: false, batch });
        }""",
        batch,
    )
    page.wait_for_timeout(80)


def select_rows(page, job_ids):
    for jid in job_ids:
        page.locator(f'[data-testid=workbench-check][data-job-id="{jid}"]').click()
    page.wait_for_timeout(40)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS27WorkbenchUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # 1. 当前页全选只选已加载项 ────────────────────────────────────────
    def test_select_page_only_covers_loaded_items(self):
        pages = {'': page_of(PAGE1, 5, 'cur-1'), 'cur-1': page_of(PAGE2, 5, None)}
        with page_at(self.bundle, pages) as page:
            # 列表读的是 libraryApi.jobs，一次 100 条
            self.assertEqual(page.evaluate('__listCalls.length'), 1)
            self.assertEqual(page.evaluate('__listCalls[0].limit'), 100)
            self.assertEqual(page.locator('[data-testid=workbench-row]').count(), 3)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选0/已载入3/全部匹配5')
            # 没选东西时动作条不可点
            self.assertTrue(page.locator('[data-testid=workbench-action-enqueue]').is_disabled())

            # 单行勾选
            select_rows(page, ['job-2'])
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选1/已载入3/全部匹配5')

            # 「当前页全选」= 只选已加载的 3 项，且不发起任何额外请求
            page.locator('[data-testid=workbench-select-page]').click()
            page.wait_for_timeout(60)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选3/已载入3/全部匹配5')
            self.assertEqual(page.evaluate('__listCalls.length'), 1)
            self.assertFalse(page.locator('[data-testid=workbench-action-enqueue]').is_disabled())

            # 加载第二页：已载入变 5，但「当前页全选」选过的 3 项不会自己长大
            page.locator('[data-testid=workbench-load-more]').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('__listCalls[1].cursor'), 'cur-1')
            self.assertEqual(page.locator('[data-testid=workbench-row]').count(), 5)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选3/已载入5/全部匹配5')

            # 再点一次「当前页全选」才覆盖到已加载的 5 项（不是 5 条之外的全部匹配）
            page.locator('[data-testid=workbench-select-page]').click()
            page.wait_for_timeout(60)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选5/已载入5/全部匹配5')

            # 取消选择
            page.locator('[data-testid=workbench-clear-select]').click()
            page.wait_for_timeout(40)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选0/已载入5/全部匹配5')

    # 2. 选择全部匹配：走完游标 / 500 截断 / total 不一致中止 ──────────
    def test_select_all_matching_walks_cursor_and_truncates_at_500(self):
        # 6 页 × 100 条 = 600 条，total 每页都是 600
        pages = {}
        for i in range(6):
            items = [job(f'j-{i * 100 + n}') for n in range(100)]
            pages[f'c-{i}' if i else ''] = page_of(items, 600, f'c-{i + 1}' if i < 5 else None)

        with page_at(self.bundle, pages) as page:
            page.locator('[data-testid=workbench-select-all]').click()
            page.wait_for_timeout(300)
            # 拿到第 500 项就停：挂载首读 1 次 + 游标走完 5 页 = 6 次调用，第 6 页没有去拉
            self.assertEqual(page.evaluate('__listCalls.length'), 6)
            self.assertEqual(page.evaluate('__listCalls[0].limit'), 100)
            self.assertEqual(page.evaluate('__listCalls[1].cursor || null'), None)
            self.assertEqual(page.evaluate('__listCalls[2].cursor'), 'c-1')
            self.assertEqual(page.evaluate('__listCalls[5].cursor'), 'c-4')
            self.assertNotIn(
                'c-5',
                page.evaluate('__listCalls.map(c => c.cursor || null)'),
                '到达 500 上限后不应再去拉下一页')
            count = flat(page, 'workbench-selected-count')
            self.assertIn('已选500/', count)
            note = flat(page, 'workbench-select-note')
            self.assertIn('500', note)
            self.assertIn('截断', note)

        # 中途 total 变了：中止并提示刷新，选择清空
        drifting = {
            '': page_of(PAGE1, 200, 'cur-1'),
            'cur-1': page_of(PAGE2, 199, None),
        }
        with page_at(self.bundle, drifting) as page:
            page.locator('[data-testid=workbench-select-all]').click()
            page.wait_for_timeout(200)
            note = flat(page, 'workbench-select-note')
            self.assertIn('刷新', note)
            self.assertIn('200', note)
            self.assertIn('199', note)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选0/已载入3/全部匹配200')

    # 3. 筛选变更清选 + 提示 ──────────────────────────────────────────
    def test_filter_change_clears_selection_and_prompts_reselect(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            page.locator('[data-testid=workbench-select-page]').click()
            page.wait_for_timeout(60)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选3/已载入3/全部匹配3')

            page.locator('[data-testid=workbench-platform]').select_option('xhs')
            page.wait_for_timeout(120)
            self.assertIn('筛选已变化，请重新选择', flat(page, 'workbench-filter-notice'))
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选0/已载入3/全部匹配3')
            call = page.evaluate('__listCalls[__listCalls.length - 1]')
            self.assertEqual(call['platform'], 'xhs')
            self.assertNotIn('cursor', {k: v for k, v in call.items() if v})

            # 关键词查询走同一条路：也清选、也提示
            select_rows(page, ['job-1'])
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选1/已载入3/全部匹配3')
            page.locator('[data-testid=workbench-q]').fill('  甲公司  ')
            page.locator('[data-testid=workbench-search]').click()
            page.wait_for_timeout(120)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选0/已载入3/全部匹配3')
            self.assertIn('筛选已变化，请重新选择', flat(page, 'workbench-filter-notice'))
            self.assertEqual(
                page.evaluate('__listCalls[__listCalls.length - 1].q'), '甲公司')

    # 4. 确认时深拷贝冻结 job_ids ────────────────────────────────────
    def test_confirm_freezes_deep_copied_job_ids(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            select_rows(page, ['job-1', 'job-3'])
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选2/已载入3/全部匹配3')

            page.locator('[data-testid=workbench-action-enqueue]').click()
            page.wait_for_timeout(60)
            self.assertIn('确认对2个岗位执行「加入待投」？', flat(page, 'workbench-confirm'))
            self.assertEqual(page.evaluate('__batchCalls.length'), 0)

            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('__batchCalls.length'), 1)
            body = page.evaluate('__batchCalls[0]')
            self.assertEqual(body['job_ids'], ['job-1', 'job-3'])
            self.assertEqual(body['action'], 'enqueue')
            self.assertTrue(body['request_id'].startswith('wb-'))
            # 冻结：数组本身被 Object.freeze，且是深拷贝（不是那份响应式选择数组）
            self.assertTrue(page.evaluate('Object.isFrozen(__rawBodies[0].job_ids)'))

            # 请求在途时改选择：当前页全选 + 再点别的动作都不该影响已发出的那一批
            page.locator('[data-testid=workbench-confirm]').wait_for(state='visible')
            page.evaluate("""() => {
              const el = document.querySelector('[data-testid=workbench-select-page]');
              el.click();
            }""")
            page.wait_for_timeout(60)
            self.assertEqual(flat(page, 'workbench-selected-count'), '已选3/已载入3/全部匹配3')
            self.assertEqual(page.evaluate('__batchCalls.length'), 1)
            self.assertEqual(page.evaluate('__batchCalls[0].job_ids'), ['job-1', 'job-3'])
            self.assertEqual(page.evaluate('__rawBodies[0].job_ids.length'), 2)

            resolve_batch(page, {
                'request_id': body['request_id'], 'action': 'enqueue', 'state': 'done',
                'counts': {'total': 2, 'done': 2, 'skipped': 0, 'failed': 0},
                'items': [
                    {'job_id': 'job-1', 'result': 'done', 'reason': None},
                    {'job_id': 'job-3', 'result': 'done', 'reason': None},
                ],
            })
            self.assertEqual(page.locator('[data-testid=workbench-confirm]').count(), 0)
            self.assertIn('成功2/跳过0/失败0', flat(page, 'workbench-summary'))

    # 5. 重复点击只发一次 ────────────────────────────────────────────
    def test_repeated_click_sends_only_one_batch(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            select_rows(page, ['job-2'])
            page.locator('[data-testid=workbench-action-review]').click()
            page.wait_for_timeout(60)

            ok = page.locator('[data-testid=workbench-confirm-ok]')
            ok.click()
            # 请求在途：确认按钮禁用，文案改成提交中
            self.assertTrue(ok.is_disabled())
            self.assertIn('提交中', ok.inner_text())
            self.assertTrue(page.locator('[data-testid=workbench-confirm-cancel]').is_disabled())

            # 再点两次（dispatchEvent 不受 disabled 限制，考的是 JS 里的 submitting 闸门）
            page.evaluate("""() => {
              const el = document.querySelector('[data-testid=workbench-confirm-ok]');
              for (let i = 0; i < 2; i++) el.dispatchEvent(new MouseEvent('click', { bubbles: true }));
            }""")
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('__batchCalls.length'), 1)
            ids = page.evaluate('__batchCalls[0].job_ids')
            self.assertEqual(ids, ['job-2'])

            resolve_batch(page, {
                'request_id': page.evaluate('__batchCalls[0].request_id'),
                'action': 'review', 'state': 'done',
                'counts': {'total': 1, 'done': 1, 'skipped': 0, 'failed': 0},
                'items': [{'job_id': 'job-2', 'result': 'done', 'reason': None}],
            })
            self.assertEqual(page.evaluate('__batchCalls.length'), 1)
            self.assertEqual(page.locator('[data-testid=workbench-confirm]').count(), 0)

    # 6. 结果汇总：成功 / 跳过 / 失败 + 排除汇总 + 逐项 reason ─────────
    def test_result_summary_counts_reasons_and_exclusions(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            page.locator('[data-testid=workbench-select-page]').click()
            page.wait_for_timeout(60)
            page.locator('[data-testid=workbench-action-enqueue]').click()
            page.wait_for_timeout(60)
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(60)

            # reason 用后端真实短码（src/workbench_service.py）
            resolve_batch(page, {
                'request_id': 'wb-test', 'action': 'enqueue', 'state': 'partial',
                'counts': {'total': 6, 'done': 2, 'skipped': 3, 'failed': 1},
                'items': [
                    {'job_id': 'job-1', 'result': 'done', 'reason': 'ENQUEUED'},
                    {'job_id': 'job-2', 'result': 'done', 'reason': 'ENQUEUED'},
                    {'job_id': 'job-3', 'result': 'skipped', 'reason': 'ALREADY_SUBMITTED'},
                    {'job_id': 'job-4', 'result': 'skipped', 'reason': 'NEEDS_VERIFICATION'},
                    {'job_id': 'job-5', 'result': 'skipped', 'reason': 'CLAIM_PENDING'},
                    {'job_id': 'job-6', 'result': 'failed', 'reason': 'NOT_FOUND'},
                ],
            })
            self.assertEqual(
                flat(page, 'workbench-summary'),
                '加入待投：成功2/跳过3/失败1（共6项）')
            self.assertEqual(
                flat(page, 'workbench-summary-excluded'),
                '排除汇总：已投1、待核实1、已被占用1')

            rows = page.locator('[data-testid=workbench-result-item]')
            self.assertEqual(rows.count(), 6)
            by_id = {
                rows.nth(i).get_attribute('data-job-id'): rows.nth(i).inner_text()
                for i in range(rows.count())
            }
            # 已知短码译成中文并保留原码，方便对照后端
            self.assertIn('已投递', by_id['job-3'])
            self.assertIn('ALREADY_SUBMITTED', by_id['job-3'])
            self.assertIn('待核实', by_id['job-4'])
            self.assertIn('NEEDS_VERIFICATION', by_id['job-4'])
            self.assertIn('已被占用', by_id['job-5'])
            self.assertIn('跳过', by_id['job-4'])
            self.assertIn('失败', by_id['job-6'])
            self.assertIn('岗位不存在', by_id['job-6'])
            self.assertIn('已加入待投', by_id['job-1'])
            # 未知 reason 原样显示，不隐藏
            self.assertEqual(
                page.locator('[data-testid=workbench-result-item][data-result=failed]').count(), 1)

            # 旧桩回包（小写短码 / 中文）仍归类到同一个排除汇总
            page.locator('[data-testid=workbench-select-page]').click()
            page.wait_for_timeout(60)
            page.locator('[data-testid=workbench-action-enqueue]').click()
            page.wait_for_timeout(60)
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(60)
            resolve_batch(page, {
                'request_id': 'wb-legacy', 'action': 'enqueue', 'state': 'skipped',
                'counts': {'total': 3, 'done': 0, 'skipped': 3, 'failed': 0},
                'items': [
                    {'job_id': 'job-1', 'result': 'skipped', 'reason': 'already_submitted'},
                    {'job_id': 'job-2', 'result': 'skipped', 'reason': 'unknown 待核实'},
                    {'job_id': 'job-3', 'result': 'skipped', 'reason': 'occupied：pending claim'},
                ],
            })
            self.assertEqual(
                flat(page, 'workbench-summary-excluded'),
                '排除汇总：已投1、待核实1、已被占用1')
            rows = page.locator('[data-testid=workbench-result-item]')
            by_id = {
                rows.nth(i).get_attribute('data-job-id'): rows.nth(i).inner_text()
                for i in range(rows.count())
            }
            self.assertIn('occupied：pending claim', by_id['job-3'])

    # 7. 提交失败把后端原因摆出来，不静默吞掉 ────────────────────────
    def test_submit_failure_shows_reason_and_keeps_dialog(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            select_rows(page, ['job-1'])
            page.locator('[data-testid=workbench-action-prepare]').click()
            page.wait_for_timeout(60)
            page.evaluate("""() => {
              ys27.workbenchApi.createBatch = async () => { throw new Error('BATCH_CONFLICT 同号不同内容'); };
            }""")
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(80)
            self.assertIn('BATCH_CONFLICT', flat(page, 'workbench-confirm-error'))
            # 失败后还能再试：弹窗留着，按钮解锁
            self.assertEqual(page.locator('[data-testid=workbench-confirm]').count(), 1)
            self.assertFalse(page.locator('[data-testid=workbench-confirm-ok]').is_disabled())
            self.assertEqual(page.locator('[data-testid=workbench-result]').count(), 0)

    # 8. 失败重试复用同一个 request_id（与 job_ids 一起冻结）───────────
    def test_retry_reuses_frozen_request_id(self):
        pages = {'': page_of(PAGE1, 3, None)}
        with page_at(self.bundle, pages) as page:
            select_rows(page, ['job-1'])
            page.locator('[data-testid=workbench-action-prepare]').click()
            page.wait_for_timeout(60)
            page.evaluate("""() => {
              ys27.workbenchApi.createBatch = async (body) => {
                window.__batchCalls.push(JSON.parse(JSON.stringify(body)));
                throw new Error('DB_BUSY 数据库忙');
              };
            }""")
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(80)
            self.assertIn('DB_BUSY', flat(page, 'workbench-confirm-error'))
            first = page.evaluate('__batchCalls[0]')

            # 弹窗还在，再点一次确认：重试沿用同一个 request_id 与同一批 job_ids
            page.evaluate("""() => {
              window.__pendingBatches = [];
              ys27.workbenchApi.createBatch = (body) => {
                window.__batchCalls.push(JSON.parse(JSON.stringify(body)));
                window.__rawBodies.push(body);
                return new Promise((resolve) => window.__pendingBatches.push({ body, resolve }));
              };
            }""")
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('__batchCalls.length'), 2)
            second = page.evaluate('__batchCalls[1]')
            self.assertEqual(second['request_id'], first['request_id'])
            self.assertEqual(second['job_ids'], first['job_ids'])
            self.assertEqual(second['action'], first['action'])
            self.assertTrue(page.evaluate('Object.isFrozen(__rawBodies[0].job_ids)'))

            resolve_batch(page, {
                'request_id': first['request_id'], 'action': 'prepare', 'state': 'done',
                'counts': {'total': 1, 'done': 1, 'skipped': 0, 'failed': 0},
                'items': [{'job_id': 'job-1', 'result': 'done', 'reason': 'DRAFTED'}],
            })
            self.assertEqual(page.locator('[data-testid=workbench-confirm]').count(), 0)

            # 成功后再开一个新弹窗：换新号，不能把上一批的号带过去
            page.locator('[data-testid=workbench-clear-select]').click()
            page.wait_for_timeout(40)
            select_rows(page, ['job-2'])
            page.locator('[data-testid=workbench-action-review]').click()
            page.wait_for_timeout(60)
            page.locator('[data-testid=workbench-confirm-ok]').click()
            page.wait_for_timeout(60)
            third = page.evaluate('__batchCalls[2]')
            self.assertNotEqual(third['request_id'], first['request_id'])
            self.assertEqual(third['job_ids'], ['job-2'])


if __name__ == '__main__':
    unittest.main()
