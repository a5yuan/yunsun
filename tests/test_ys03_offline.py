"""YS-03: run the real Vue component and Pinia store without a server or user data."""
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


@contextmanager
def bundle(root):
    env = dict(os.environ, BOSS_DATA_DIR=str(root / 'data'), BOSS_APPDATA_DIR=str(root / 'app'))
    if not (WEBUI / 'node_modules/vite').exists():
        raise unittest.SkipTest('requires webui dependencies')
    result = subprocess.run(['node', '--input-type=module', '-e', '''
        import { build } from 'vite';
        const [result] = await build({
          logLevel: 'error', define: { 'process.env.NODE_ENV': JSON.stringify('production') },
          build: { write: false, lib: { entry: 'scripts/ys03.js', formats: ['iife'], name: 'ys03' } },
          plugins: [{
            name: 'ys03-entry',
            resolveId(id) { if (id.endsWith('ys03.js')) return id; },
            load(id) { if (id.endsWith('ys03.js')) return `
              import { createApp } from 'vue';
              import { createPinia } from 'pinia';
              import { useEngine } from '@/stores/engine';
              import Wizard from '@/components/FirstRunWizard.vue';
              export { api } from '@/api';
              const app = createApp(Wizard).use(createPinia());
              export const engine = useEngine();
              export const mount = () => app.mount('#app');
            `; }
          }]
        });
        process.stdout.write(result.output.find(item => item.type === 'chunk').code);
    '''], cwd=WEBUI, env=env, check=True, stdout=subprocess.PIPE)
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            raise unittest.SkipTest('requires Playwright Chromium')
        with pw.chromium.launch(env=env) as browser:
            yield browser, result.stdout.decode()


@contextmanager
def offline_page(bundle):
    browser, code = bundle
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content('<div id="app"></div>')
        page.add_script_tag(content=code)
        page.evaluate('''() => {
          const { api, engine } = ys03;
          engine.params.site = 'a';
          api.getConfig = async () => ({});
          window.saved = [];
          api.saveStartParams = async (params, site) => {
            saved.push([site, params.query]);
            return { ok: true };
          };
        }''')
        yield page


@unittest.skipIf(playwright is None, 'requires Playwright')
class TestYS03Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        cls.bundle = stack.enter_context(bundle(Path(root)))

    def test_failed_read_keeps_draft_without_writing(self):
        with offline_page(self.bundle) as page:
            check_failed_read(page)

    def test_retry_same_site_refreshes_wizard(self):
        with offline_page(self.bundle) as page:
            check_retry(page)


def check_failed_read(page):
    page.clock.install()
    page.evaluate('''async () => {
      const { api, engine } = ys03;
      engine.platforms = [{ name: 'a' }, { name: 'b' }];
      api.getStartParams = async site => {
        if (site === 'a') throw Error('offline');
        return { query: '原条件' };
      };
      await engine.loadConfig();
      engine.params.query = '临时岗位';
      engine.params.degrees.push('本科');
      engine.selectPlatform('b');
      engine.params.query = '正常保存';
      engine.selectPlatform('a');
    }''')
    page.clock.fast_forward(1200)
    assert page.evaluate('saved') == [['b', '正常保存']]
    params = page.evaluate('ys03.engine.params')
    assert params['query'] == '临时岗位'
    assert params['degrees'] == ['本科']


def check_retry(page):
    page.evaluate('''async () => {
      const { api, engine } = ys03;
      api.getStartParams = async () => ({ query: '旧岗位', keyword_search: false });
      await engine.loadConfig();
      api.getPlatforms = async () => { throw Error('offline'); };
      await engine.loadPlatforms();
      ys03.mount();
      api.getPlatforms = async () => ({ platforms: [{ name: 'a', display_name: '平台甲',
        supports_city: false, requires_keyword_search: true }] });
      api.getStartParams = async () => ({ query: '新岗位', keyword_search: false });
    }''')
    page.get_by_text('重新读取').click(timeout=3000)
    playwright.expect(page.get_by_placeholder('例如：产品助理')).to_have_value('新岗位')
    assert page.locator('input').count() == 1
    page.get_by_role('button', name='确认条件').click()
    assert page.locator('dd').all_text_contents() == ['新岗位', '平台不支持', '平台甲', '关键词搜索']
    assert page.evaluate('saved') == []
