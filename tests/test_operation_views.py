"""操作页小窗口回归：真实 Vue + 内存构建，无后端、无网络。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import test_ys10_ui_goal_card as harness
else:
    import test_ys10_ui_goal_card as harness


ENTRY = """
import { createApp, h, withDirectives, vShow } from 'vue';
import { createPinia } from 'pinia';
import { useEngine } from '@/stores/engine';
import { useNav } from '@/composables/useNav';
import OperationPage from '@/pages/OperationPage.vue';
import { api } from '@/api';
import '@/ui/tokens/glass.css';
import '@/style.css';
export const nav = useNav();
nav.setPage('home');
const app = createApp(() => withDirectives(h(OperationPage), [[vShow, nav.activePage.value === 'operation']])).use(createPinia());
export const engine = useEngine();
engine.params.site = 'boss';
engine.params.query = '测试岗位';
export const actions = [];
for (const key of ['start', 'pause', 'resume', 'stop']) engine[key] = () => actions.push(key);
let goals = [];
api.getGoals = async () => ({ ok: true, goals });
api.createGoal = async body => {
  actions.push('save');
  goals = [{...body, id:'demo', status:'active', version:1}];
  return {ok:true, goal:goals[0]};
};
api.getGoalPlans = async () => ({ok:true, plans:[]});
api.getGoalPreferences = async () => ({ok:true, preferences:[]});
api.getGoalStrategy = async () => ({ok:true, strategy:null});
api.getWorkspaceSnapshot = async () => ({ok:true, goals:[]});
app.mount('#app');
"""


@unittest.skipUnless(harness.playwright, 'requires Playwright')
class TestOperationViews(unittest.TestCase):
    def test_save_return_and_jobs(self):
        from playwright.sync_api import expect

        with TemporaryDirectory(dir=harness.WEBUI.parent) as tmp, patch.object(harness, 'ENTRY', ENTRY), \
                harness.bundle(Path(tmp)) as (browser, payload), \
                browser.new_context(viewport={'width': 1024, 'height': 657}, offline=True) as ctx:
            page = ctx.new_page()
            page.set_default_timeout(4000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            # 为顶部平台栏和侧边导航留出空间，模拟 App.vue 中隐藏挂载。
            page.set_content('<div id="app" style="height:560px;width:820px"></div>')
            page.add_style_tag(content=payload['css'])
            page.add_script_tag(content=payload['code'])
            page.evaluate("ys10.nav.setPage('operation')")
            manual = page.get_by_role('button', name='手动操作', exact=True)
            goals = page.get_by_role('button', name='求职目标')
            config = page.get_by_label('折叠配置面板', exact=True)
            logs = page.get_by_text('实时日志', exact=True)
            expect(manual).to_have_attribute('aria-pressed', 'true')
            for item in (config, logs, page.get_by_role('button', name='启动助手')):
                expect(item).to_be_in_viewport(ratio=1)
            goals.click()
            expect(logs).to_be_hidden()
            page.get_by_text('将当前条件保存为目标').click()
            saved = page.get_by_test_id('goal-card').get_by_text('测试岗位', exact=True)
            expect(saved).to_be_visible()
            panel = page.get_by_role('region', name='求职目标', exact=True)
            # 展开编辑器以覆盖内容超出面板高度的情况。
            page.get_by_test_id('goal-card').get_by_text('编辑', exact=True).click()
            self.assertGreater(panel.evaluate('el => (el.scrollTop = el.scrollHeight, el.scrollTop)'), 0)
            back = page.get_by_role('button', name='返回手动操作')
            expect(back).to_be_in_viewport(ratio=1)
            back.click()
            expect(logs).to_be_in_viewport(ratio=1)
            page.evaluate("""() => {
                const task = ys10.engine.ensureTask('fake', 'boss');
                Object.assign(task, {running:true, state:'running'});
            }""")
            goals.click()
            expect(saved).to_be_visible()
            manual.click()
            config.click()
            goals.click()
            page.evaluate("ys10.nav.setPage('jobs')")
            page.evaluate("ys10.nav.setPage('operation')")
            for item in (config, logs, page.get_by_role('button', name='停止')):
                expect(item).to_be_in_viewport(ratio=1)
            self.assertEqual(page.evaluate('ys10.engine.params.query'), '测试岗位')
            self.assertEqual(page.evaluate('ys10.actions'), ['save'])
            self.assertEqual(errors, [])
