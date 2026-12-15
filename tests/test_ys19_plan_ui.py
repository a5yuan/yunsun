"""YS-19 / YS-18 前端行为断言：计划卡（PlanCard）与岗位详情「查看匹配依据」。

真跑 Vue 组件 + Playwright，**不启后端、不连桌面端**：vite lib build 出真实产物，
Playwright 加载后把 `api` 的 `getGoals` / `getGoalPlans` / `pausePlan` /
`resumePlan` / `runSkill` 全部换成桩。桩的计划形状按**真实后端**
（`server/routes_plans.py` + `src/planner_service.py:_plan()`）抄回来，**不是**真接口联调：

- 计划 = `{id, goalId, goalVersion, eventId, state, createdAt, dueAt,
  steps[], rationale, runs}`
- 步骤 = `{id, skill, skillVersion, jobId, after[]}`
- `runs` = `步骤 id → 任务 id` 映射
- 列表接口回包 = `{ok, goal_id, plans}`；暂停/继续 = `{ok, plan}`
- 后端**没有** `cause` / `next` / `excluded_reasons`（`grep -n "excluded_reasons" src/ server/` 为空），
  所以计划卡不显示也不编造这些字段；下一步由 `state` + `steps` / `runs` 推导。

断言的是**行为**，不绑 class 名：

- 计划卡六态 `ready/running/paused/done/failed/obsolete`，显示目标版本（`goalVersion`）、
  已启动/总步数（按 `runs` 计）、步骤任务映射与下一步；`obsolete` 明说版本变化废弃、
  旧卡片为历史不能执行；
- 暂停/继续保存中禁用按钮，收到回包才更新状态；失败保留原状态与错误并可重试；
- 切换目标后迟到的旧计划回包整包丢弃；
- 岗位详情「查看匹配依据」点开才请求，未指定简历时提示未比较经历；
  成功后展示符合/不符合/资料不足三栏，硬条件不符不能用高分覆盖；
- 失败卡片（`INVALID_OUTPUT`）显示 stage/path/traceId、可修正字段与手动复核入口；
- 结果不完整时不展示半成品分数；取消/切行后迟到的匹配回包丢弃。

可重复检查（任一断言失败时先跑这两条，再谈「没复现」）：

    python -m pytest tests/test_ys19_plan_ui.py -q
    YS19_SHOTS=1 python -m pytest tests/test_ys19_plan_ui.py -q -k screenshot

截图：`docs/screenshots/ui-audit-2026-12-14/ys-19-plan.png` 与 `ys-18-match.png`
（**组件级** Playwright + **克降真实形状的桩**接口，非 WebView2，也不是真接口联调；build 时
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

GOAL = {
    'id': 'g1', 'title': '前端开发', 'query': '前端开发',
    'platform': 'boss', 'city': '杭州', 'work_mode': 'keyword',
    'resume_path': None,
    'hard_conditions': {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'},
    'status': 'active', 'version': 2,
    'created_at': 1800000000, 'updated_at': 1800000000,
}
GOAL_OTHER = {
    **GOAL, 'id': 'g2', 'title': '产品助理', 'query': '产品助理',
    'version': 1, 'resume_path': 'C:/Users/demo/resume.md',
}

JOB = {
    'job_id': 'j1', 'security_id': 'sid-j1', 'platform': 'boss',
    'title': '前端开发工程师', 'company': '示例科技', 'salary': '15-25K',
    'location': '杭州', 'degree': '大专', 'experience': '1-3年',
    'collected_at': '2026-12-14 10:00', 'jd': '负责前端页面开发。',
    'match_score': 82, 'match_reason': '技能命中',
}
JOB_B = {
    **JOB, 'job_id': 'j2', 'security_id': 'sid-j2',
    'title': '后端开发工程师', 'company': '乙公司',
}


def plan(state='running', **overrides):
    """一份与 `PlannerService._plan()` 输出同形的假计划（camelCase + runs 映射）。"""
    base = {
        'id': f'p-{state}', 'goalId': 'g1', 'goalVersion': 2,
        'eventId': 'evt-start', 'state': state,
        'createdAt': 1800000100, 'dueAt': 1800086400,
        'steps': [
            {'id': 's1', 'skill': 'job.match', 'skillVersion': 1,
             'jobId': 'job-1', 'after': []},
            {'id': 's2', 'skill': 'job.match', 'skillVersion': 1,
             'jobId': 'job-2', 'after': ['s1']},
        ],
        'rationale': '岗位位于目标城市',
        # 只有 s1 启动过；runs 是 步骤 id → 任务 id
        'runs': {'s1': 'task-1'},
    }
    base.update(overrides)
    return base


ENTRY = """
import { createApp, h, reactive } from 'vue';
import { createPinia } from 'pinia';
import PlanCard from '@/components/PlanCard.vue';
import JobDetailDrawer from '@/components/JobDetailDrawer.vue';
import '@/ui/tokens/glass.css';
import '@/style.css';
export { api } from '@/api';
export const state = reactive({ goalId: '', job: null, drawerProps: {} });
export const mountPlan = () => createApp({ render: () => h(PlanCard, { goalId: state.goalId }) }).mount('#app');
export const mountDrawer = () => createApp({
  render: () => h(JobDetailDrawer, {
    ...state.drawerProps,
    job: state.job, mode: 'split',
    onClose: () => { window.__closed = (window.__closed || 0) + 1; },
  }),
}).mount('#app');
export function setGoalId(v) { state.goalId = v; }
export function setJob(j) { state.job = j; }
export function setDrawerProps(p) { state.drawerProps = p || {}; }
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
                   lib: { entry: 'scripts/ys19.js', formats: ['iife'], name: 'ys19' } },
          plugins: [{
            name: 'ys19-entry',
            resolveId(id) { if (id.endsWith('ys19.js')) return id; },
            load(id) { if (id.endsWith('ys19.js')) return %s; }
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
def page_with_plan(bundle_, *, goal_id='g1', plans=None, goals=None, queues=None,
                   viewport=(1180, 760)):
    """干净页面：PlanCard + 契约桩。`plans` 按目标 id 给列表或 pending/error 配置。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app" class="p-4"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(init) => {
              const { api, state } = ys19;
              window.planCalls = [];
              window.goalCalls = [];
              window.pauseCalls = [];
              window.resumeCalls = [];
              window.pendingResolvers = {};
              window.queues = init.queues || {};
              function nextItem(op) {
                const q = window.queues[op] || [];
                return q.length ? q.shift() : null;
              }
              function settle(item) {
                if (!item) return { ok: false, error: '未配置桩回包' };
                if (item.error) throw new Error(item.error);
                return item.reply || { ok: false, error: '未配置桩回包' };
              }
              function planOp(op, listName, id) {
                window[listName].push(id);
                const item = nextItem(op);
                if (item && item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers[op] = resolve; });
                }
                return settle(item);
              }
              api.getGoals = async () => {
                window.goalCalls.push(true);
                return { ok: true, goals: init.goals || [] };
              };
              api.getGoalPlans = async (id) => {
                window.planCalls.push(id);
                const cfg = (init.plans || {})[id];
                if (cfg === 'pending' || (cfg && cfg.pending)) {
                  return new Promise((resolve) => { window.pendingResolvers['plans:' + id] = resolve; });
                }
                if (cfg && cfg.error) throw new Error(cfg.error);
                if (cfg && cfg.no_ok) return { ok: false, error: cfg.no_ok };
                if (Array.isArray(cfg)) return { ok: true, goal_id: id, plans: cfg };
                return {
                  ok: true,
                  goal_id: id,
                  plans: (cfg && cfg.plans) || [],
                };
              };
              api.pausePlan = async (id) => planOp('pause', 'pauseCalls', id);
              api.resumePlan = async (id) => planOp('resume', 'resumeCalls', id);
              state.goalId = init.goalId || '';
              ys19.mountPlan();
            }""",
            {
                'goalId': goal_id,
                'plans': plans if plans is not None else {'g1': [plan()]},
                'goals': goals if goals is not None else [GOAL],
                'queues': queues or {},
            },
        )
        page.wait_for_timeout(140)
        yield page


@contextmanager
def page_with_drawer(bundle_, *, job=None, goals=None, drawer_props=None,
                     queues=None, viewport=(900, 900)):
    """干净页面：JobDetailDrawer + 契约桩。点开匹配按钮前不该发任何请求。"""
    browser, payload = bundle_
    with browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]}) as context:
        page = context.new_page()
        page.set_content('<div id="app" class="flex justify-end min-h-screen"></div>')
        page.add_style_tag(content=payload['css'])
        page.add_script_tag(content=payload['code'])
        page.evaluate(
            """(init) => {
              const { api, state } = ys19;
              window.goalCalls = [];
              window.skillCalls = [];
              window.pendingResolvers = {};
              window.queues = init.queues || {};
              api.getGoals = async () => {
                window.goalCalls.push(true);
                return { ok: true, goals: init.goals || [] };
              };
              api.runSkill = async (body) => {
                window.skillCalls.push(JSON.parse(JSON.stringify(body)));
                const q = (window.queues.skill || []);
                const item = q.length ? q.shift() : null;
                if (!item) return { ok: false, error: '未配置桩回包' };
                if (item.pending) {
                  return new Promise((resolve) => { window.pendingResolvers.skill = resolve; });
                }
                if (item.error) throw new Error(item.error);
                return item.reply;
              };
              state.job = init.job;
              state.drawerProps = init.drawerProps || {};
              ys19.mountDrawer();
            }""",
            {
                'job': job or JOB,
                'goals': goals if goals is not None else [GOAL, GOAL_OTHER],
                'drawerProps': drawer_props or {},
                'queues': queues or {},
            },
        )
        page.wait_for_timeout(140)
        yield page


def resolve(page, key, reply):
    page.evaluate(
        "([key, reply]) => { window.pendingResolvers[key](reply); }",
        [key, reply],
    )
    page.wait_for_timeout(140)


def open_and_run_match(page):
    page.get_by_test_id('match-open').click()
    page.wait_for_timeout(120)
    page.get_by_test_id('match-run').click()
    page.wait_for_timeout(140)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS19PlanCard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 六态渲染：版版本 / 进度（runs）/ 下一步 / 任务映射 ─────────────
    def test_six_plan_states_render_version_progress_and_next(self):
        labels = {
            'ready': '等待触发',
            'running': '执行中',
            'paused': '已暂停',
            'done': '已完成',
            'failed': '需处理',
            'obsolete': '已废弃',
        }
        for state, label in labels.items():
            with self.subTest(state=state):
                with page_with_plan(
                    self.bundle,
                    plans={'g1': [plan(
                        state=state,
                        goalVersion=3,
                        eventId='evt-due',
                        steps=[
                            {'id': 's1', 'skill': 'job.match', 'skillVersion': 1,
                             'jobId': 'job-1', 'after': []},
                            {'id': 's2', 'skill': 'job.match', 'skillVersion': 1,
                             'jobId': 'job-2', 'after': ['s1']},
                            {'id': 's3', 'skill': 'job.match', 'skillVersion': 1,
                             'jobId': 'job-3', 'after': ['s2']},
                        ],
                        # 只启动过 s1 → 已启动 1 / 3 步
                        runs={'s1': 'task-1'},
                    )]},
                ) as page:
                    card = page.inner_text('[data-testid=plan-card]')
                    self.assertIn(label, page.inner_text('[data-testid=plan-state]'))
                    self.assertIn('目标版本 v3', card)
                    self.assertIn('触发事件：evt-due', card)
                    self.assertIn('已启动 1 / 3 步', card)
                    # 任务映射来自 runs：s1 → task-1，s2 无映射
                    self.assertIn('任务 task-1', card)
                    self.assertEqual(
                        page.inner_text('[data-testid=plan-step-s1]').count('已启动'), 1)
                    self.assertIn('待执行',
                                  page.inner_text('[data-testid=plan-step-s2]'))
                    nxt = page.inner_text('[data-testid=plan-next]')
                    if state == 'obsolete':
                        self.assertIn('旧计划不再执行', nxt)
                        note = page.inner_text('[data-testid=plan-obsolete-note]')
                        self.assertIn('废弃', note)
                        self.assertIn('历史', note)
                        self.assertIn('不能继续执行', note)
                        self.assertEqual(page.locator('[data-testid=plan-pause]').count(), 0)
                        self.assertEqual(page.locator('[data-testid=plan-resume]').count(), 0)
                    else:
                        # 下一步从真实字段推导：第一个还没启动的步骤 s2
                        self.assertIn('job.match', nxt)
                        self.assertIn('job-2', nxt)
                        self.assertNotIn('job-1', nxt)

    # ── 后端没有 excluded_reasons：不编造排除原因，也不想象空计划 ─────
    def test_no_fabricated_exclusion_reasons_when_backend_has_none(self):
        empty_plan = plan(state='ready', id='p-empty', steps=[], runs={})
        with page_with_plan(self.bundle, plans={'g1': [empty_plan]}) as page:
            card = page.inner_text('[data-testid=plan-card]')
            # 后端 `_plan()` 不返回 excluded_reasons，不能凭空造一段排除原因
            self.assertEqual(page.locator('[data-testid=plan-excluded]').count(), 0)
            self.assertNotIn('没有合格岗位，未生成空计划', card)
            self.assertNotIn('城市不符', card)
            # 空步骤计划仍在摘要里，不显示步骤列表
            self.assertEqual(page.locator('[data-testid=plan-summary]').count(), 1)
            self.assertEqual(page.locator('[data-testid=plan-steps]').count(), 0)
            self.assertIn('已启动 0 / 0 步', card)
            # 没有可启动步骤时明说等调度器，不编造“下一步：xxx”
            self.assertIn('等待调度器', page.inner_text('[data-testid=plan-next]'))

    def test_plans_of_other_goal_are_filtered_out(self):
        """列表接口回包带 goal_id，计划里的 goalId 对不上当前目标就不能画。"""
        with page_with_plan(
            self.bundle, goal_id='g1',
            plans={'g1': [
                plan(state='running', id='p-other', goalId='g2',
                     steps=[{'id': 's9', 'skill': 'job.match', 'jobId': 'job-other',
                             'after': []}], runs={}),
            ]},
        ) as page:
            self.assertIn('还没有执行计划',
                          page.inner_text('[data-testid=plan-empty]'))
            self.assertNotIn('job-other', page.inner_text('[data-testid=plan-card]'))

    # ── 暂停：保存中禁用，回执回来才切到已暂停 ───────────────────────
    def test_pause_disables_while_saving_and_updates_only_after_reply(self):
        running = plan(state='running', id='p1')
        with page_with_plan(
            self.bundle, plans={'g1': [running]},
            queues={'pause': [{'pending': True}]},
        ) as page:
            page.get_by_test_id('plan-pause').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('pauseCalls'), ['p1'])
            btn = page.get_by_test_id('plan-pause')
            self.assertTrue(btn.is_disabled())
            self.assertIn('保存中', btn.inner_text())
            self.assertIn('执行中', page.inner_text('[data-testid=plan-state]'))

            resolve(page, 'pause', {'ok': True, 'plan': {**running, 'state': 'paused'}})
            self.assertIn('已暂停', page.inner_text('[data-testid=plan-state]'))
            self.assertEqual(page.locator('[data-testid=plan-pause]').count(), 0)
            self.assertEqual(page.locator('[data-testid=plan-resume]').count(), 1)

    def test_resume_sends_request_and_updates_after_reply(self):
        paused = plan(state='paused', id='p2')
        with page_with_plan(
            self.bundle, plans={'g1': [paused]},
            queues={'resume': [{'pending': True}]},
        ) as page:
            page.get_by_test_id('plan-resume').click()
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate('resumeCalls'), ['p2'])
            self.assertTrue(page.get_by_test_id('plan-resume').is_disabled())
            self.assertIn('已暂停', page.inner_text('[data-testid=plan-state]'))

            resolve(page, 'resume', {'ok': True, 'plan': {**paused, 'state': 'running'}})
            self.assertIn('执行中', page.inner_text('[data-testid=plan-state]'))
            self.assertEqual(page.locator('[data-testid=plan-resume]').count(), 0)

    # ── 暂停失败：保留原状态、报错并可重试 ───────────────────────────
    def test_pause_failure_keeps_state_and_allows_retry(self):
        running = plan(state='running', id='p3')
        with page_with_plan(
            self.bundle, plans={'g1': [running]},
            queues={'pause': [
                {'error': '服务暂不可用'},
                {'reply': {'ok': True, 'plan': {**running, 'state': 'paused'}}},
            ]},
        ) as page:
            page.get_by_test_id('plan-pause').click()
            page.wait_for_timeout(120)
            err = page.inner_text('[data-testid=plan-error]')
            self.assertIn('未能暂停', err)
            self.assertIn('服务暂不可用', err)
            self.assertIn('计划仍是「执行中」', err)
            self.assertIn('执行中', page.inner_text('[data-testid=plan-state]'))
            self.assertEqual(page.get_by_test_id('plan-retry').inner_text().strip(), '重试暂停')

            page.get_by_test_id('plan-retry').click()
            page.wait_for_timeout(140)
            self.assertEqual(page.evaluate('pauseCalls'), ['p3', 'p3'])
            self.assertIn('已暂停', page.inner_text('[data-testid=plan-state]'))
            self.assertEqual(page.locator('[data-testid=plan-retry]').count(), 0)

    # ── 切目标：迟到旧回包丢弃 ──────────────────────────────────────
    def test_goal_switch_discards_late_old_plan_reply(self):
        with page_with_plan(
            self.bundle,
            goal_id='g1',
            plans={
                'g1': 'pending',
                'g2': [plan(state='running', id='p-g2', goalId='g2', goalVersion=5,
                            steps=[{'id': 's9', 'skill': 'job.match',
                                    'jobId': 'job-new', 'after': []}],
                            runs={})],
            },
        ) as page:
            self.assertEqual(page.evaluate('planCalls'), ['g1'])
            page.evaluate("() => ys19.setGoalId('g2')")
            page.wait_for_timeout(160)
            self.assertEqual(page.evaluate('planCalls'), ['g1', 'g2'])
            self.assertIn('v5', page.inner_text('[data-testid=plan-card]'))
            self.assertIn('job-new', page.inner_text('[data-testid=plan-card]'))

            resolve(page, 'plans:g1', {'ok': True, 'goal_id': 'g1', 'plans': [
                plan(state='ready', id='p-old', goalId='g1', goalVersion=1,
                     steps=[{'id': 's1', 'skill': 'job.match',
                             'jobId': 'job-old', 'after': []}],
                     runs={}),
            ]})
            card = page.inner_text('[data-testid=plan-card]')
            self.assertIn('v5', card)
            self.assertNotIn('job-old', card)
            self.assertNotIn('v1', card)

    # ── 截图（组件级，非 WebView2；克降真实形状的桩数据）──────────────
    @unittest.skipUnless(os.environ.get('YS19_SHOTS') == '1',
                         'set YS19_SHOTS=1 to refresh screenshots')
    def test_ys19_plan_screenshot(self):
        running = plan(
            state='running', id='p-shot', goalVersion=2, eventId='evt-start',
            steps=[
                {'id': 's1', 'skill': 'job.match', 'skillVersion': 1,
                 'jobId': 'job-demo-1', 'after': []},
                {'id': 's2', 'skill': 'job.match', 'skillVersion': 1,
                 'jobId': 'job-demo-2', 'after': ['s1']},
            ],
            runs={'s1': 'task-demo-1'},
        )
        with page_with_plan(self.bundle, plans={'g1': [running]}) as page:
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-19-plan.png'
            page.screenshot(path=str(path), full_page=False)
            self.assertGreater(path.stat().st_size, 0)


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS18MatchEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    # ── 点开才请求 + 三栏 + 硬条件不符不被高分覆盖 ───────────────────
    def test_match_evidence_three_columns_and_resume_hint(self):
        reply = {
            'ok': True, 'score': 82, 'skill': 'job.match', 'skillVersion': 1,
            'goalId': 'g1', 'goalVersion': 2, 'jobId': 'j1',
            'reasons': [
                {'text': '城市一致', 'evidence': {'field': 'job.city', 'value': '杭州'}},
            ],
            'mismatches': [
                {'text': '学历不符：要求本科', 'evidence': {'field': 'job.degree', 'value': '大专'}},
            ],
            'unknown': ['job.salary', {'text': '福利未比较'}],
        }
        with page_with_drawer(
            self.bundle, queues={'skill': [{'reply': reply}]},
        ) as page:
            # 点行只读本地：还没点「查看匹配依据」，一个请求都不发
            self.assertEqual(page.evaluate('goalCalls'), [])
            self.assertEqual(page.evaluate('skillCalls'), [])

            page.get_by_test_id('match-open').click()
            page.wait_for_timeout(140)
            self.assertEqual(len(page.evaluate('goalCalls')), 1)
            self.assertEqual(page.evaluate('skillCalls'), [])

            # 两个目标，默认选 active 的 g1；缺简历提示仅按岗位条件判断
            self.assertEqual(
                page.locator('[data-testid=match-goal-select] option').count(), 2)
            self.assertEqual(
                page.input_value('[data-testid=match-goal-select]'), 'g1')
            self.assertIn('未比较经历', page.inner_text('[data-testid=match-resume-note]'))

            page.get_by_test_id('match-run').click()
            page.wait_for_timeout(140)
            calls = page.evaluate('skillCalls')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['skill'], 'job.match')
            self.assertEqual(calls[0]['skillVersion'], 1)
            self.assertEqual(calls[0]['goalId'], 'g1')
            self.assertEqual(calls[0]['goalVersion'], 2)
            self.assertEqual(calls[0]['jobId'], 'j1')

            self.assertIn('82 分', page.inner_text('[data-testid=match-score]'))
            matched = page.inner_text('[data-testid=match-col-match]')
            mismatch = page.inner_text('[data-testid=match-col-mismatch]')
            unknown = page.inner_text('[data-testid=match-col-unknown]')
            self.assertIn('城市一致', matched)
            self.assertNotIn('学历不符', matched)
            self.assertIn('学历不符：要求本科', mismatch)
            self.assertIn('job.degree = 大专', mismatch)
            self.assertIn('job.salary', unknown)
            self.assertIn('福利未比较', unknown)
            self.assertIn('不能用分数覆盖', page.inner_text('[data-testid=match-mismatch-warning]'))

    def test_insufficient_reasons_go_to_unknown_not_match(self):
        reply = {
            'ok': True, 'score': 60, 'skill': 'job.match', 'skillVersion': 1,
            'goalId': 'g1', 'goalVersion': 2, 'jobId': 'j1',
            'reasons': [
                {'text': '城市一致', 'kind': 'match', 'matched': True,
                 'evidence': {'field': 'job.city', 'value': '杭州'}},
                {'text': '学历要求缺失', 'kind': 'insufficient', 'matched': None,
                 'evidence': {'field': 'job.degree', 'value': None}},
            ],
            'unknown': ['job.degree'],
        }
        with page_with_drawer(
            self.bundle, queues={'skill': [{'reply': reply}]},
        ) as page:
            page.get_by_test_id('match-open').click()
            page.wait_for_timeout(140)
            page.get_by_test_id('match-run').click()
            page.wait_for_timeout(140)
            matched = page.inner_text('[data-testid=match-col-match]')
            unknown = page.inner_text('[data-testid=match-col-unknown]')
            self.assertIn('城市一致', matched)
            self.assertNotIn('学历要求缺失', matched)
            self.assertIn('学历要求缺失', unknown)

    # ── INVALID_OUTPUT：显示 stage/path/traceId + 手动复核入口 ────────
    def test_invalid_output_error_card_shows_stage_path_and_manual_review(self):
        error = {
            'ok': False, 'code': 'INVALID_OUTPUT',
            'error': '分数必须是 0–100 的整数', 'stage': 'job.match',
            'path': '/score', 'traceId': 'x7',
        }
        with page_with_drawer(
            self.bundle, queues={'skill': [{'reply': error}]},
        ) as page:
            open_and_run_match(page)
            card = page.inner_text('[data-testid=match-error]')
            self.assertIn('INVALID_OUTPUT', card)
            self.assertIn('出错环节：job.match', card)
            self.assertIn('位置：/score', card)
            self.assertIn('x7', card)
            self.assertIn('重试', card)
            self.assertIn('返回手动复核', card)
            self.assertEqual(page.locator('[data-testid=match-result]').count(), 0)
            self.assertEqual(page.locator('[data-testid=match-score]').count(), 0)

            page.get_by_test_id('match-manual').click()
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate('window.__closed'), 1)

    def test_incomplete_result_does_not_show_partial_score(self):
        with page_with_drawer(
            self.bundle, queues={'skill': [{'reply': {
                'ok': True, 'score': 0, 'reasons': None,
            }}]},
        ) as page:
            open_and_run_match(page)
            self.assertIn('不展示半成品分数',
                          page.inner_text('[data-testid=match-incomplete]'))
            self.assertEqual(page.locator('[data-testid=match-score]').count(), 0)
            self.assertEqual(page.locator('[data-testid=match-col-match]').count(), 0)

    # ── 取消 / 切行：迟到回包丢弃 ──────────────────────────────────
    def test_cancel_discards_late_match_reply(self):
        reply = {
            'ok': True, 'score': 95,
            'reasons': [{'text': '迟到结果', 'evidence': {'field': 'job.city', 'value': '杭州'}}],
            'unknown': [],
        }
        with page_with_drawer(
            self.bundle, queues={'skill': [{'pending': True}]},
        ) as page:
            page.get_by_test_id('match-open').click()
            page.wait_for_timeout(140)
            page.get_by_test_id('match-run').click()
            page.wait_for_timeout(100)
            pending = page.inner_text('[data-testid=match-pending]')
            self.assertIn('前端开发工程师', pending)
            self.assertIn('前端开发', pending)

            page.get_by_test_id('match-cancel').click()
            page.wait_for_timeout(60)
            self.assertIn('已取消', page.inner_text('[data-testid=match-notice]'))
            resolve(page, 'skill', reply)
            self.assertEqual(page.locator('[data-testid=match-score]').count(), 0)
            self.assertEqual(page.locator('[data-testid=match-result]').count(), 0)
            self.assertNotIn('迟到结果', page.inner_text('[data-testid=match-evidence]'))

    def test_job_switch_discards_late_match_reply(self):
        reply = {
            'ok': True, 'score': 88,
            'reasons': [{'text': '旧岗位结果', 'evidence': {'field': 'job.city', 'value': '杭州'}}],
            'unknown': [],
        }
        with page_with_drawer(
            self.bundle, job=JOB, queues={'skill': [{'pending': True}]},
        ) as page:
            open_and_run_match(page)
            self.assertEqual(page.locator('[data-testid=match-pending]').count(), 1)

            page.evaluate("() => ys19.setJob(%s)" % json.dumps(JOB_B))
            page.wait_for_timeout(140)
            self.assertIn('后端开发工程师', page.inner_text('[data-testid=job-detail]'))
            self.assertEqual(page.locator('[data-testid=match-result]').count(), 0)

            resolve(page, 'skill', reply)
            evidence = page.inner_text('[data-testid=match-evidence]')
            self.assertNotIn('旧岗位结果', evidence)
            self.assertEqual(page.locator('[data-testid=match-score]').count(), 0)

    # ── 截图（组件级，非 WebView2；契约桩数据）────────────────────────
    @unittest.skipUnless(os.environ.get('YS19_SHOTS') == '1',
                         'set YS19_SHOTS=1 to refresh screenshots')
    def test_ys18_match_screenshot(self):
        reply = {
            'ok': True, 'score': 82,
            'reasons': [
                {'text': '目标城市 杭州 与岗位地点一致',
                 'evidence': {'field': 'job.location', 'value': '杭州'}},
            ],
            'mismatches': [
                {'text': '学历不符：目标要求本科', 'evidence': {'field': 'job.degree', 'value': '大专'}},
            ],
            'unknown': ['job.salary'],
        }
        with page_with_drawer(
            self.bundle, queues={'skill': [{'reply': reply}]}, viewport=(760, 1000),
        ) as page:
            open_and_run_match(page)
            SHOTS.mkdir(parents=True, exist_ok=True)
            path = SHOTS / 'ys-18-match.png'
            page.screenshot(path=str(path), full_page=True)
            self.assertGreater(path.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()
