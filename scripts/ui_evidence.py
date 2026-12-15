"""真实桌面端（WebView2）UI 证据：一条命令起隔离环境、抓 YS-03 / YS-04 截图。

**为什么不满足于组件级截图**：无头 Chrome 测不出 WebView2 的缓存、字体、DPI 差异
（见 docs/engineering/desktop-ui-verification.md）。这份脚本启动的是真正的
``run_gui.py --build`` 窗口，再用 CDP（``scripts/desktop_shot.py`` 同一套）抓图，
图里是用户实际会看到的界面。

**数据隔离是硬约束**（AGENTS.md「测试数据隔离」）：

- ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR`` 指向 ``D:/tmp/bh-evidence-*``；
- 再单独把 ``APPDATA`` 指到同一棵隔离树 —— pywebview 的 localStorage /
  WebView2 缓存目录在 ``%APPDATA%\\pywebview``，不隔离的话「首次使用」的
  localStorage 标记会沿用上一次运行，向导压根不出现；
- 假数据只用 ``zhangsan@example.com`` / ``张三`` / ``C:/Users/demo/...``；
- 不真实采集、不真实投递、不发邮件，也不读真实 ``%APPDATA%`` 里的凭据。

用法（在本仓库根目录；用装了 pywebview 的解释器）：

    python scripts/ui_evidence.py
    python scripts/ui_evidence.py --keep      # 保留隔离目录，便于排查
    python scripts/ui_evidence.py --no-build  # 复用 server/static（仍会起真窗口）

前端先由本脚本 ``npm run build`` 构建到 ``server/static``（vite 的 outDir 就是那里），
再以 prod 模式启动 ``run_gui.py``。**不用** ``run_gui.py --build``：它构建完还会
``copytree(webui/dist)``，而本仓库的 vite 产物直接写 ``server/static``、没有
``webui/dist``，那条路会 FileNotFoundError（已实测，日志见 docs/evidence/ui-evidence.md）。

覆盖的图（写进 ``docs/screenshots/ui-audit-2026-12-14/``）：

| 文件 | 工单 | 断言 |
|---|---|---|
| ys-03-risk-notice.png | YS-03 | 首次启动先出「使用边界与风险」 |
| ys-03-wizard.png | YS-03 | 接受后是「想找什么岗位」，只有岗位必填 |
| ys-04-empty.png | YS-04 | 读到成功且没有文件 →「这个平台还没有岗位」+ 去找岗位 |
| ys-04-offline.png | YS-04 | 断网刷新 →「连接中断，本次未能刷新」+ 重新读取，且不说「没有岗位」 |
| ys-04-login.png | YS-04 | 未登录 → 弹窗 + 页面纯说明（不再有第二个同名按钮） |
| ys-06-review.png | YS-06 | 复核队列能读到假岗位（可选，失败只记录不冒充） |
| ys-10-goal-card.png | YS-10 | 操作页顶部有目标卡片，显示岗位/城市/平台/状态/版本 |
| ys-10-confirm-version.png | YS-10 | 改城市后弹「确认修改硬条件」，杭州→上海 + 将产生版本 N+1 |

YS-10 的目标接口**后端可能还没合并**（契约在 work/legion/charlie-ys10.md）。脚本先
``GET /api/goals`` 探一下：真接口在就用真接口建目标；不在就临时把 ``window.fetch``
里 ``/api/goals`` 换成桩，并在日志里写明「目标接口未就绪，桩渲染」。两种情况下画面
都是真 WebView2 渲染，差别只在数据来源会被日志记录下来 —— 不冒充联调。

失败时不静默退出：打印日志路径、隔离目录和当前页面文本，返回非 0。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / 'docs' / 'screenshots' / 'ui-audit-2026-12-14'
# scripts/ 下的 desktop_shot 与本脚本同目录
sys.path.insert(0, str(ROOT / 'scripts'))
from desktop_shot import Session  # noqa: E402

CDP_PORT = 9333
BACKEND_PORT = 8848
PAGE_READY = "location.href.includes(':%d')" % BACKEND_PORT


# ---------------------------------------------------------------------------
# 隔离目录与假数据
# ---------------------------------------------------------------------------
def prepare_root(root: Path) -> dict[str, Path]:
    """建隔离树并写假 config；返回各路径。不碰任何真实用户目录。"""
    data = root / 'data'
    appdata = root / 'appdata'
    roaming = root / 'roaming'
    for d in (data, appdata, roaming, data / 'output' / 'boss'):
        d.mkdir(parents=True, exist_ok=True)

    (data / 'config.yaml').write_text(
        '# ui_evidence.py 生成的假配置：全部是示例值，不含真实凭据\n'
        'chrome:\n'
        '  path: "C:/Users/demo/AppData/Local/Google/Chrome/Application/chrome.exe"\n'
        '  profile_dir: "C:/Users/demo/boss-helper-profile"\n'
        'output:\n'
        '  dir: "%s"\n'
        'ai:\n'
        '  base_url: "http://127.0.0.1:3425/v1"\n'
        '  api_key: "sk-demo-not-a-real-key"\n'
        '  model: "demo-model"\n'
        '  resume_path: "C:/Users/demo/resume.md"\n'
        # 假简历库：让目标卡能显示「简历 resume.md」。路径不存在也没关系，
        # 行上会标 exists:false，我们只看卡片有没有把简历随目标记下来。
        '  resumes:\n'
        '    - path: "C:/Users/demo/resume.md"\n'
        '      label: "示例简历A"\n'
        '  default_resume: "示例简历A"\n'
        % (data / 'output').as_posix(),
        encoding='utf-8',
    )
    return {'root': root, 'data': data, 'appdata': appdata, 'roaming': roaming}


def fake_jobs() -> list[dict]:
    """示例岗位：姓名 / 公司 / 邮箱全是虚构的，repo 要公开。"""
    return [
        {
            'title': '产品助理', 'company': '示例科技（虚构）', 'salary': '8-12K',
            'location': '杭州', 'experience': '1-3年', 'degree': '本科',
            'industry': '互联网', 'boss_name': '张三', 'boss_title': '招聘者',
            'skills': ['需求分析', '原型设计'], 'welfare': ['五险一金', '双休'],
            'job_labels': ['急招'], 'security_id': 'demo-sec-1',
            'contacts': {'email': 'zhangsan@example.com', 'emails': ['zhangsan@example.com']},
            'encrypt_job_id': 'demo-enc-1',
            'collected_at': '2026-12-14 10:00:00',
        },
        {
            'title': '后端工程师', 'company': '示例网络（虚构）', 'salary': '15-25K',
            'location': '杭州', 'experience': '3-5年', 'degree': '本科',
            'industry': '互联网', 'boss_name': '李四', 'boss_title': '技术负责人',
            'skills': ['Python', 'FastAPI'], 'welfare': ['弹性工作'],
            'job_labels': [], 'security_id': 'demo-sec-2',
            'contacts': {'email': 'zhangsan@example.com', 'emails': ['zhangsan@example.com']},
            'encrypt_job_id': 'demo-enc-2',
            'collected_at': '2026-12-14 10:00:00',
        },
    ]


def write_fake_jobs(paths: dict[str, Path]) -> Path:
    out = paths['data'] / 'output' / 'boss'
    out.mkdir(parents=True, exist_ok=True)
    jobs = out / 'jobs_2026-12-14.json'
    jobs.write_text(json.dumps(fake_jobs(), ensure_ascii=False, indent=2), encoding='utf-8')
    (out / 'tracking.json').write_text(
        json.dumps({
            'demo-enc-1': {'status': 'shortlisted', 'note': '示例：待人工确认',
                           'updated_at': '2026-12-14 10:05:00'},
            'demo-enc-2': {'status': 'new', 'note': '', 'updated_at': '2026-12-14 10:05:00'},
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return jobs


def child_env(paths: dict[str, Path]) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        'BOSS_DATA_DIR': str(paths['data']),
        'BOSS_APPDATA_DIR': str(paths['appdata']),
        # pywebview 的 localStorage / WebView2 缓存也隔离，否则首次使用标记会沿用
        'APPDATA': str(paths['roaming']),
        'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS': f'--remote-debugging-port={CDP_PORT}',
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
    })
    return env


# ---------------------------------------------------------------------------
# 进程：先杀旧实例（单实例锁是会话级命名 mutex），再起真窗口
# ---------------------------------------------------------------------------
def _listening_pids(port: int) -> list[int]:
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    pids = set()
    for line in out.splitlines():
        # TCP  127.0.0.1:8848  0.0.0.0:0  LISTENING  1234
        m = re.search(r':%d\s+\S+\s+LISTENING\s+(\d+)$' % port, line.strip())
        if m:
            pids.add(int(m.group(1)))
    return sorted(pids)


def kill_old_instances(log) -> None:
    """只杀监听 8848 / 9333 的进程：旧 GUI 持着单实例锁，不杀新窗口起不来。"""
    for port in (CDP_PORT, BACKEND_PORT):
        pids = _listening_pids(port)
        for pid in pids:
            log(f'[kill] port {port} pid {pid}')
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if pids:
            time.sleep(0.8)


def build_frontend(log) -> None:
    """把前端构建进 server/static（prod 模式窗口加载的就是它）。"""
    npm = shutil.which('npm')
    if not npm:
        raise RuntimeError('找不到 npm；请先安装 Node.js 或手动 `cd webui && npm install`')
    log('[build] npm run build（webui → server/static）')
    proc = subprocess.run([npm, 'run', 'build'], cwd=str(ROOT / 'webui'),
                          capture_output=True, text=True, encoding='utf-8', errors='replace')
    if proc.returncode != 0:
        tail = (proc.stdout or '')[-3000:] + (proc.stderr or '')[-3000:]
        raise RuntimeError(f'前端构建失败（exit {proc.returncode}）：\n{tail}')
    index = ROOT / 'server' / 'static' / 'index.html'
    if not index.exists():
        raise RuntimeError(f'构建完成但没有 {index}')
    log('[build] ok → server/static')


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0


def _cdp_target() -> dict | None:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{CDP_PORT}/json', timeout=2) as resp:
            pages = [t for t in json.loads(resp.read().decode('utf-8'))
                     if t.get('type') == 'page']
        for t in pages:
            if f':{BACKEND_PORT}' in (t.get('url') or ''):
                return t
        return pages[0] if pages else None
    except Exception:
        return None


def wait_ready(log, gui: subprocess.Popen, timeout: float = 180.0) -> Session:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if gui.poll() is not None:
            raise RuntimeError(f'GUI 进程提前退出，returncode={gui.returncode}')
        if _cdp_target() is not None:
            try:
                return Session(CDP_PORT)
            except SystemExit:
                time.sleep(0.5)
                continue
            except Exception as exc:  # websocket 还没就绪
                log(f'[wait] CDP 未就绪: {exc}')
                time.sleep(0.5)
        time.sleep(0.5)
    raise RuntimeError('等待 CDP / WebView2 超时')


# ---------------------------------------------------------------------------
# CDP 小工具
# ---------------------------------------------------------------------------
def wait_text(session: Session, needle: str, timeout: float = 30.0) -> str:
    deadline = time.time() + timeout
    last = ''
    while time.time() < deadline:
        try:
            last = session.js('document.body.innerText') or ''
        except Exception:
            last = ''
        if needle in last:
            return last
        time.sleep(0.25)
    raise AssertionError(f'等不到「{needle}」；当前页面文本：\n{last[:2000]}')


def wait_js(session: Session, expression: str, timeout: float = 30.0, label: str = ''):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            v = session.js(expression)
        except Exception:
            v = None
        if v:
            return v
        time.sleep(0.25)
    raise AssertionError(f'等待条件超时：{label or expression}')


def wait_dialog(session: Session, needle: str, timeout: float = 30.0) -> None:
    """等**弹窗里**出现指定文字。

    不能只看 body.innerText：文本可能已经在 DOM 里，但 WebView2 的后台窗口
    还没合成那一帧，``Page.captureScreenshot`` 会抓到一个没有弹窗的旧画面
    （实测踩过：风险告知截图里只有主界面）。
    """
    # 不能只看第一个：收起中的旧弹窗可能还留在 DOM 里（后台窗口的过渡会卡住），
    # 那一个没有目标文字、还会一直排在最前面。
    expr = ("(() => { const ds = Array.from(document.querySelectorAll('[role=dialog]'));"
            "  return ds.some(d => {"
            "    const r = d.getBoundingClientRect();"
            "    if (!r.width || !r.height) return false;"
            "    const b = d.closest('.gdialog-backdrop');"
            "    if (b && getComputedStyle(b).opacity !== '1') return false;"
            f"    return d.innerText.includes({json.dumps(needle)});"
            "  });"
            "})()")
    wait_js(session, expr, timeout, f'弹窗文字「{needle}」')


def settle(session: Session, ms: int = 400) -> None:
    """把窗口置前并等两帧真正合成，避免截到上一帧。"""
    try:
        session.call('Page.bringToFront')
    except Exception:
        pass
    try:
        session.call('Runtime.evaluate', {
            'expression': 'new Promise(r => requestAnimationFrame(() => '
                          'requestAnimationFrame(() => r(1))))',
            'awaitPromise': True,
            'returnByValue': True,
        })
    except Exception:
        pass
    time.sleep(ms / 1000.0)


def shot(session: Session, name: str, expect: list[str], forbid: list[str] = ()) -> Path:
    text = wait_text(session, expect[0])
    for needle in expect:
        if needle not in text:
            raise AssertionError(f'{name}: 期望「{needle}」，页面文本：\n{text[:1500]}')
    for bad in forbid:
        if bad in text:
            raise AssertionError(f'{name}: 不该出现「{bad}」，页面文本：\n{text[:1500]}')
    SHOTS.mkdir(parents=True, exist_ok=True)
    settle(session)
    path = SHOTS / name
    session.screenshot(str(path))
    print(f'[shot] {name:<24} <- {SHOTS}')
    return path


def click(session: Session, text: str, wait: float = 1.2) -> None:
    if not session.click_text(text, wait=wait):
        body = session.js('document.body.innerText') or ''
        raise AssertionError(f'点不到「{text}」；当前页面文本：\n{body[:1500]}')


# ---------------------------------------------------------------------------
# 各状态
# ---------------------------------------------------------------------------
def state_ys03(session: Session, log) -> None:
    """首次启动：风险告知 → 向导。"""
    wait_text(session, '使用边界与风险', timeout=45)
    wait_dialog(session, '半自动', timeout=45)
    shot(session, 'ys-03-risk-notice.png', ['使用边界与风险', '半自动'])

    click(session, '我知道了')
    log('[state] 风险告知已接受，应出现首次向导')
    wait_dialog(session, '想找什么岗位', timeout=30)
    shot(session, 'ys-03-wizard.png',
         ['想找什么岗位', '岗位（必填）', '城市（选填）'],
         ['已登录成功'])
    click(session, '直接进入操作面板', wait=0.8)


def state_empty(session: Session, log) -> None:
    """读到成功、没有文件 → 还没有岗位（不是读取失败）。"""
    click(session, '岗位')
    log('[state] 岗位页：空列表')
    wait_js(session, "document.body.innerText.includes('这个平台还没有岗位')", 20,
            '空列表结论')
    time.sleep(0.5)
    shot(session, 'ys-04-empty.png',
         ['这个平台还没有岗位', '去找岗位'],
         ['读取失败', '连接中断', '当前筛选条件下没有匹配的岗位'])


def state_offline(session: Session, log) -> None:
    """断网刷新：连接中断 + 重新读取，绝不能变成「没有岗位」。"""
    log('[state] 岗位页：断网刷新')
    session.call('Network.enable')
    session.call('Network.emulateNetworkConditions', {
        'offline': True, 'latency': 0, 'downloadThroughput': 0, 'uploadThroughput': 0,
    })
    try:
        click(session, '刷新')
        wait_js(session, "document.body.innerText.includes('连接中断') || "
                         "document.body.innerText.includes('读取失败')", 20,
                '断网提示')
        time.sleep(0.5)
        # R2 遗留：断网截图里顶栏写「已连接」，读起来像在反驳「连接中断」。
        # 现在这行字必须自带主语（本地服务），不能是裸的「已连接」。
        indicator = session.js(
            "(() => { const el = document.querySelector('[data-testid=connection-indicator]');"
            "  return el ? JSON.stringify({ text: el.innerText.trim(), title: el.title })"
            "  : 'missing'; })()")
        if indicator == 'missing':
            raise AssertionError('顶栏没有连接指示')
        state = json.loads(indicator)
        if state['text'] not in ('本地服务已连接', '本地服务未连接'):
            raise AssertionError(f"连接指示应写明主语，实际「{state['text']}」")
        if '本地后端' not in state['title']:
            raise AssertionError(f"连接指示的 title 应说明指本地后端，实际「{state['title']}」")
        shot(session, 'ys-04-offline.png',
             ['检查网络后重试'],
             ['这个平台还没有岗位', '当前这个文件里没有岗位',
              '当前筛选条件下没有匹配的岗位', '已保存', '已启动'])
    finally:
        session.call('Network.emulateNetworkConditions', {
            'offline': False, 'latency': 0, 'downloadThroughput': -1, 'uploadThroughput': -1,
        })
        session.call('Network.disable')


def state_login(session: Session, log) -> None:
    """未登录：全局弹窗给按钮，岗位页提示条只解释（R1 双层重复的修复）。"""
    log('[state] 未登录等待（注入 store 状态，走真实组件渲染，不启动真实任务）')
    injected = session.js(r"""(() => {
      const app = document.querySelector('#app').__vue_app__;
      const pinia = app.config.globalProperties.$pinia;
      const engine = pinia._s.get('engine');
      const t = engine.ensureTask('evidence-login', 'boss', false);
      t.state = 'running';
      t.running = true;
      t.pendingAction = {
        kind: 'login',
        reason: '请先在本机浏览器窗口登录 BOSS 直聘（示例：扫码或手机号），登录完成后回到这里点「已登录，继续」。',
      };
      engine.activeTaskId = 'evidence-login';
      return engine.pendingAction.kind;
    })()""")
    if injected != 'login':
        raise AssertionError(f'注入登录等待失败：{injected!r}')
    wait_text(session, '当前平台还没登录，采集正在等待', 20)
    wait_dialog(session, '已登录，继续', 20)
    # 弹窗里恰好一个「已登录，继续」；岗位页提示条不再摆第二个同名按钮
    count = session.js(
        "Array.from(document.querySelectorAll('button')).filter(b => "
        "b.offsetParent && b.textContent.trim() === '已登录，继续').length")
    if count != 1:
        body = session.js('document.body.innerText') or ''
        raise AssertionError(f'「已登录，继续」应只有弹窗一份，实际 {count} 个；页面：\n{body[:1500]}')
    shot(session, 'ys-04-login.png',
         ['当前平台还没登录，采集正在等待', '已登录，继续', '登录窗口开着时'],
         ['已登录成功', '已保存', '已启动'])

    # 收尾：清掉注入的任务，别让它影响后面的截图
    session.js(r"""(() => {
      const app = document.querySelector('#app').__vue_app__;
      const engine = app.config.globalProperties.$pinia._s.get('engine');
      const t = engine.tasks['evidence-login'];
      if (t) { t.pendingAction = null; t.running = false; t.state = 'stopped'; }
      engine.activeTaskId = null;
    })()""")
    time.sleep(0.8)


def state_review(session: Session, log) -> None:
    """复核队列能读到假岗位（可选证据）。"""
    click(session, '复核', wait=1.5)
    log('[state] 复核队列')
    try:
        wait_js(session, "document.body.innerText.includes('岗位复核队列')", 20, '复核页')
        wait_js(session, "document.body.innerText.includes('产品助理')", 20, '假岗位进队列')
        time.sleep(0.6)
        shot(session, 'ys-06-review.png', ['岗位复核队列', '产品助理'])
    except AssertionError as exc:
        log(f'[skip] ys-06-review.png：{exc.__class__.__name__}: {exc}')


# ---------------------------------------------------------------------------
# YS-10 目标卡片
# ---------------------------------------------------------------------------
FAKE_GOAL = {
    'id': 'demo-goal-1', 'title': '前端开发', 'platform': 'boss', 'city': '杭州',
    'query': '前端开发', 'work_mode': 'keyword',
    'resume_path': 'C:/Users/demo/resume.md',
    'hard_conditions': {'city': '杭州', 'platform': 'boss', 'work_mode': 'keyword'},
    'status': 'active', 'version': 1,
    'created_at': 1800000000, 'updated_at': 1800000000,
}

GOAL_STUB_JS = """(() => {
  let current = %s;
  const reply = (body) => new Response(JSON.stringify(body), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  });
  const real = window.fetch;
  window.fetch = (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (!url.includes('/api/goals')) return real(input, init);
    if ((init && init.method) === 'PATCH') {
      const body = JSON.parse((init && init.body) || '{}');
      if (body.status) {
        current = { ...current, status: body.status };
      } else {
        current = {
          ...current, ...body,
          // 跟真后端一致：`hard_conditions` 是**整对象替换**（src/goal_service.py）。
          // 这里以前写的是浅合并，比后端宽松，会把这个 bug 盖住——桩不许比后端宽容。
          hard_conditions: body.hard_conditions ?? current.hard_conditions,
          version: current.version + 1,
        };
      }
      return Promise.resolve(reply({ ok: true, goal: current }));
    }
    return Promise.resolve(reply({ ok: true, goals: [current] }));
  };
  return true;
})()""" % json.dumps(FAKE_GOAL)


def goals_api_ready() -> bool:
    """真后端有没有 `/api/goals`（charlie 合并前没有）。只读探测，不改任何状态。"""
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{BACKEND_PORT}/api/goals',
                                    timeout=3) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        return isinstance(data, dict) and 'goals' in data
    except Exception:
        return False


def nav_to(session: Session, label: str) -> None:
    """按导航项文字切页（nav-label 平时是收起的，click_text 不好用）。"""
    got = session.js(
        "(() => { const it = Array.from(document.querySelectorAll('.nav-item'))"
        "  .find(n => (n.textContent || '').trim() === %s);"
        "  if (!it) return 'no-nav'; it.click(); return 'ok'; })()" % json.dumps(label))
    if got != 'ok':
        raise AssertionError(f'点不到导航「{label}」：{got}')


def click_in(session: Session, selector: str, text: str) -> None:
    """只在卡片区域内点指定文字按钮：页面别处也有「保存」这类同名按钮。"""
    got = session.js(
        "(() => { const box = document.querySelector(%s); if (!box) return 'no-box';"
        "  const b = Array.from(box.querySelectorAll('button'))"
        "    .find(x => x.textContent.trim() === %s && x.offsetParent);"
        "  if (!b) return 'no-button'; b.click(); return 'ok'; })()"
        % (json.dumps(selector), json.dumps(text)))
    if got != 'ok':
        raise AssertionError(f'{selector} 里点不到「{text}」：{got}')


def fill_placeholder(session: Session, placeholder_part: str, value: str) -> None:
    got = session.js(
        "(() => { const el = Array.from(document.querySelectorAll('input'))"
        "  .find(i => (i.placeholder || '').includes(%s));"
        "  if (!el) return 'no-input'; el.value = %s;"
        "  el.dispatchEvent(new Event('input', { bubbles: true })); return el.value; })()"
        % (json.dumps(placeholder_part), json.dumps(value)))
    if got != value:
        raise AssertionError(f'填不进「{placeholder_part}」：{got!r}')


def state_ys10(session: Session, log) -> None:
    """目标卡片 + 改硬条件的确认框。接口不在时用 fetch 桩，日志里写明。

    页面是 ``v-show`` 保活的：GoalCard 在应用启动时就 onMounted 取过一次数，
    之后切页不会重新取。所以这里不能靠「切走再切回」，而是走界面上真有的两个
    入口 —— 读失败时卡片自带「重新读取」，没有目标时是「将当前条件保存为目标」。
    """
    if goals_api_ready():
        log('[state] /api/goals 就绪：走真实接口（点卡片上的「将当前条件保存为目标」）')
    else:
        log('[state] /api/goals 未就绪（后端未合并）：改为 window.fetch 桩，仅验证前端渲染')
        session.js(GOAL_STUB_JS)

    nav_to(session, '操作')
    time.sleep(0.4)
    # 「保存当前条件」读的是运行配置。先把假岗位/城市放进同一个 store，
    # 否则会拿空 query 建出一条「未命名目标」——那是假证据。
    session.js("""(() => {
      const app = document.querySelector('#app').__vue_app__;
      const engine = app.config.globalProperties.$pinia._s.get('engine');
      engine.params.query = '前端开发';
      engine.params.city_name = '杭州';
      engine.params.city_code = '101210100';
      return engine.params.query;
    })()""")
    time.sleep(0.3)
    text = session.js('document.body.innerText') or ''
    if '目标读取失败' in text:
        # 启动时接口还没有：桩装好之后用它自己的「重新读取」
        click_in(session, '[data-testid=goal-card]', '重新读取')
    elif '本次为手动模式' in text:
        click_in(session, '[data-testid=goal-card]', '将当前条件保存为目标')
    wait_text(session, '当前目标', 20)
    time.sleep(0.5)
    shot(session, 'ys-10-goal-card.png',
         ['当前目标', '前端开发', '杭州', '版本 1', '暂停', '简历 resume.md'],
         ['目标读取失败'])

    click_in(session, '[data-testid=goal-card]', '编辑')
    fill_placeholder(session, '杭州', '上海')
    click_in(session, '[data-testid=goal-card]', '保存')
    wait_dialog(session, '确认修改硬条件', 20)
    time.sleep(0.4)
    shot(session, 'ys-10-confirm-version.png',
         ['确认修改硬条件', '杭州', '上海', '将产生版本 2'],
         ['目标未保存'])


# ---------------------------------------------------------------------------
# 最新页面走查（YS-16/19/20/23/27 等）
# ---------------------------------------------------------------------------
def state_latest_pages(session: Session, log) -> None:
    """整条最新流程：首页 → 操作（目标/策略/计划/偏好）→ 岗位 → 工作台 → 设置。

    全部走真实导航与真实接口；数据来自隔离目录里的假目标 / 假岗位，
    不调模型、不发消息。
    """
    # 关掉 YS-10 留下的确认框（如果有）
    try:
        click(session, '取消', wait=0.6)
    except AssertionError:
        pass

    nav_to(session, '首页')
    log('[state] 首页三区（真实 /api/workspace/snapshot）')
    wait_text(session, '推荐岗位', 20)
    wait_text(session, '待确认', 20)
    wait_text(session, '进展', 20)
    shot(session, 'ys-20-home.png',
         ['首页', '推荐岗位', '待确认', '进展', '未配置模型，手动结果仍可用'],
         ['首页读取失败'])

    nav_to(session, '操作')
    log('[state] 操作页：目标卡 + 求职策略 + 执行计划 + 目标偏好')
    wait_text(session, '当前目标', 20)
    wait_text(session, '执行计划', 20)
    wait_text(session, '目标偏好', 20)
    wait_text(session, '求职策略', 20)
    shot(session, 'ys-19-operation.png',
         ['当前目标', '执行计划', '目标偏好', '求职策略', '广泛探索', '精准匹配'],
         ['目标读取失败'])

    nav_to(session, '岗位')
    log('[state] 岗位页：找新岗位 / 查已有岗位')
    wait_text(session, '找新岗位', 20)
    wait_text(session, '查已有岗位', 20)
    shot(session, 'ys-23-jobs-discovery.png',
         ['找新岗位', '查已有岗位', '开始找新岗位'],
         ['读取失败'])

    nav_to(session, '工作台')
    log('[state] 工作台：批量多选（不批量授权发送）')
    wait_text(session, '当前页全选', 20)
    shot(session, 'ys-27-workbench.png',
         ['当前页全选', '选择全部匹配', '批量只做复核'],
         ['读取失败'])

    nav_to(session, '设置')
    log('[state] 设置：AI 预算与用量')
    wait_text(session, 'AI 预算', 20)
    wait_text(session, '供应商授权', 20)
    shot(session, 'ys-16-settings-budget.png',
         ['AI 预算', '供应商授权', '日额度', '月额度'],
         ['读取失败'])


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    global SHOTS
    parser = argparse.ArgumentParser(description='真实 WebView2 UI 证据（YS-03/04）')
    parser.add_argument('--root', default='', help='隔离目录（默认 D:/tmp/bh-evidence-<时间戳>）')
    parser.add_argument('--keep', action='store_true', help='成功也保留隔离目录')
    parser.add_argument('--no-build', action='store_true', help='复用 server/static，不重新构建')
    parser.add_argument('--shots', default=str(SHOTS), help='截图输出目录')
    args = parser.parse_args(argv)

    SHOTS = Path(args.shots)
    root = Path(args.root) if args.root else Path('D:/tmp/bh-evidence-%s'
                                                  % datetime.now().strftime('%m%d-%H%M%S'))
    paths = prepare_root(root)
    log_path = root / 'ui_evidence.log'
    log_lines: list[str] = []

    def log(msg: str) -> None:
        line = f'[{datetime.now().strftime("%H:%M:%S")}] {msg}'
        try:
            print(line)
        except UnicodeEncodeError:
            # GBK 控制台打不全中文（'ⓘ' 之类）。日志文件里是全的，别因为打印把失败原因吃掉
            print(line.encode('ascii', 'replace').decode('ascii'))
        log_lines.append(line)
        log_path.write_text('\n'.join(log_lines) + '\n', encoding='utf-8')

    log(f'隔离目录：{root}')
    log(f'截图目录：{SHOTS}')

    kill_old_instances(log)
    if not args.no_build:
        build_frontend(log)
    elif not (ROOT / 'server' / 'static' / 'index.html').exists():
        raise SystemExit('--no-build 但缺少 server/static/index.html；去掉 --no-build 重跑')

    cmd = [sys.executable, 'run_gui.py']
    log('启动：' + ' '.join(cmd))
    gui_log = open(root / 'gui.log', 'w', encoding='utf-8', errors='replace')
    gui = subprocess.Popen(cmd, cwd=str(ROOT), env=child_env(paths),
                           stdout=gui_log, stderr=subprocess.STDOUT)
    session = None
    code = 1
    try:
        session = wait_ready(log, gui)
        wait_js(session, PAGE_READY, 60, '加载应用页面')
        log('[ok] CDP 已就绪，WebView2 页面已加载')
        state_ys03(session, log)
        state_empty(session, log)
        state_offline(session, log)
        write_fake_jobs(paths)
        click(session, '重新读取')
        wait_text(session, '产品助理', 20)  # 假岗位读进来了
        log('[state] 假岗位已写入并读取成功')
        state_login(session, log)
        state_review(session, log)
        state_ys10(session, log)
        state_latest_pages(session, log)

        shots = sorted(p.name for p in SHOTS.glob('ys-*.png'))
        log('[done] 截图：' + ', '.join(shots))
        print('\n工单对应：')
        print('  YS-03  ys-03-risk-notice.png / ys-03-wizard.png     （首次使用只问求职意图）')
        print('  YS-04  ys-04-empty.png / ys-04-offline.png / ys-04-login.png（三态恢复提示）')
        if 'ys-06-review.png' in shots:
            print('  YS-06  ys-06-review.png                            （复核队列，可选）')
        print('  YS-20  ys-20-home.png                              （首页三区，真实快照）')
        print('  YS-19  ys-19-operation.png                         （目标卡+策略+计划+偏好）')
        print('  YS-23  ys-23-jobs-discovery.png                    （找新岗位/查已有岗位）')
        print('  YS-27  ys-27-workbench.png                         （批量工作台）')
        print('  YS-16  ys-16-settings-budget.png                   （AI 预算与用量）')
        code = 0
    except Exception as exc:  # noqa: BLE001 —— 失败要把现场留下来，不能静默
        log(f'[FAIL] {exc.__class__.__name__}: {exc}')
        if session is not None:
            try:
                body = session.js('document.body.innerText') or ''
                (root / 'page-text.txt').write_text(body, encoding='utf-8')
                log(f'页面文本已存：{root / "page-text.txt"}')
            except Exception:
                pass
        log(f'日志：{log_path}；GUI 日志：{root / "gui.log"}；隔离目录：{root}')
        code = 1
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        if gui.poll() is None:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(gui.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        gui_log.close()

    if code == 0 and not args.keep:
        # 只清理自己建的 D:/tmp/bh-evidence-*，绝不动真实目录
        if str(root).replace('\\', '/').startswith('D:/tmp/bh-evidence-'):
            shutil.rmtree(root, ignore_errors=True)
    return code


if __name__ == '__main__':
    sys.exit(main())
