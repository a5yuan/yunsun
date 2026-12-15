"""YS-20 首页的护栏：三区、手动视图、无模型态、迟到回包丢弃、断网重试。

首页最容易出错的不是样式，而是**说错话**：把「未设目标」说成「没有岗位」、
把「未配置模型」弹成配置窗、切目标后显示上一个目标的岗位。这些都可以用
源码扫描 + 纯逻辑探针守住，不需要浏览器。

跑法：
    python -m pytest tests/test_ys20_home_ui.py -q
    node --experimental-strip-types --test tests/js/home_workspace.test.mjs
"""
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.join(ROOT, "webui", "src", "pages", "HomePage.vue")
APP = os.path.join(ROOT, "webui", "src", "App.vue")
NAV = os.path.join(ROOT, "webui", "src", "components", "NavRail.vue")
USE_NAV = os.path.join(ROOT, "webui", "src", "composables", "useNav.ts")
UTIL = os.path.join(ROOT, "webui", "src", "utils", "homeWorkspace.ts")
API = os.path.join(ROOT, "webui", "src", "api.ts")
SERVICE = os.path.join(ROOT, "src", "workspace_service.py")
ROUTER = os.path.join(ROOT, "server", "routes_workspace.py")
NODE = shutil.which("node")


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class TestHomeWiring(unittest.TestCase):
    def setUp(self):
        self.home = _read(HOME)
        self.app = _read(APP)
        self.nav = _read(NAV)
        self.use_nav = _read(USE_NAV)

    def test_home_is_first_nav_item_and_routed(self):
        """导航首项是首页，App 里真的把它挂上了（不是只存了个文件）。"""
        keys = re.findall(r'key:\s*"([a-z]+)"', self.nav)
        self.assertTrue(keys, "NavRail 里没解析出任何导航项")
        self.assertEqual(keys[0], "home", f"首页必须是首项，实际顺序: {keys}")
        self.assertIn('"home"', self.use_nav, "PageKey 没加 home，切页会被类型挡住")
        self.assertIn("HomePage", self.app)
        self.assertIn("activePage === 'home'", self.app)

    def test_three_sections_present(self):
        for tid in ("home-jobs", "home-pending", "home-progress"):
            self.assertIn(tid, self.home, f"缺分区 {tid}")
        # 每区都要能跳去对应页面
        for page in ('setPage("jobs")', 'setPage("review")', 'setPage("operation")'):
            self.assertIn(page, self.home, f"分区没有 {page} 跳转")

    def test_manual_view_when_no_goal(self):
        """没有目标 = 手动视图，不是「什么都没有」。"""
        self.assertIn("未设目标，显示未归类的手动结果", self.home)
        self.assertIn('activeGoalId.value = current ? current.id : ""', self.home)
        # 空目标也要发快照（goalId 空串 = 未归类手动口径）
        self.assertIn("goalId: goalId || undefined", self.home)

    def test_no_model_notice_never_opens_settings(self):
        """assistant=false 只提示，不弹配置窗（YS-20 明文要求）。"""
        self.assertIn("未配置模型，手动结果仍可用", self.home)
        self.assertIn("snapshot.assistant === false", self.home)
        for banned in ("openSettingsAt", "showSettings", "SettingsDialog", "FirstRunWizard"):
            self.assertNotIn(banned, self.home, f"首页不该碰配置入口: {banned}")

    def test_entry_is_read_only(self):
        """进首页零模型调用、零平台访问：只允许两个只读接口。"""
        allowed = {"getGoals", "getWorkspaceSnapshot"}
        called = set(re.findall(r"api\.([A-Za-z_]+)\(", self.home))
        self.assertTrue(called, "首页没有调任何接口？")
        self.assertEqual(called - allowed, set(), f"首页调了写接口/模型接口: {called - allowed}")
        for banned in ("/api/start", "/api/skills/run", "/api/ai/", "method: \"POST\""):
            self.assertNotIn(banned, self.home, f"首页不该发写请求: {banned}")

    def test_late_responses_are_dropped(self):
        """切目标/连点重试时旧回包必须扔掉，否则出现「切到 B 显示 A」。"""
        self.assertIn("createRequestGuard", self.home)
        self.assertIn("guard.begin()", self.home)
        self.assertIn("guard.isLatest(seq)", self.home)
        guard_at = self.home.find("if (!guard.isLatest(seq)) return;")
        self.assertNotEqual(guard_at, -1, "首页没有在用请求序号守卫丢迟到回包")
        write_at = self.home.find("snapshot.value = next")
        self.assertNotEqual(write_at, -1, "找不到快照落地那一行")
        self.assertLess(guard_at, write_at, "落地快照之前必须先判序号")
        self.assertIn("snapshotMatchesGoal(next, goalId)", self.home)
        # 切目标先清空再取，避免旧内容留在屏幕上被当成新目标
        self.assertIn("activeGoalId.value = goalId;\n  snapshot.value = null;", self.home)

    def test_offline_shows_error_and_retry(self):
        self.assertIn("home-error", self.home)
        self.assertIn("home-retry", self.home)
        self.assertIn("重试", self.home)
        # 读不到目标也要能看手动结果，不能整页报错白屏
        self.assertIn("goals.value = [];", self.home)

    def test_section_failure_does_not_blank_other_sections(self):
        """后端单区失败进 errors[]，界面按分区标注，另外两区照常。"""
        self.assertIn("sectionFailed", self.home)
        for tid in ("home-jobs-error", "home-pending-error", "home-progress-error"):
            self.assertIn(tid, self.home)
        self.assertIn("sectionError(\"jobs\")?.code", self.home)

    def test_api_path_matches_backend_route(self):
        """前端路径必须就是后端注册的那条，别凭契约草图写。"""
        api_src = _read(API)
        self.assertIn('"/api/workspace/snapshot"', api_src)
        router = _read(ROUTER)
        self.assertIn('router = APIRouter(prefix="/api/workspace"', router)
        self.assertIn('@router.get("/snapshot")', router)

    def test_backend_returns_bare_snapshot(self):
        """真实后端没有 {ok, snapshot} 外层包装 —— 前端必须按裸对象归一化。

        Charlie R1 的实现直接 `return {goalId, version, ...}`；工单草图写的是
        `{ok, snapshot}`。归一化函数两种都认，这里锁住「裸对象确实存在」。
        """
        service = _read(SERVICE)
        self.assertIn('"goalId": goal_key', service)
        self.assertNotIn('"snapshot": {', service)
        util = _read(UTIL)
        self.assertIn("outer.snapshot && typeof outer.snapshot === \"object\"", util)


@unittest.skipUnless(NODE, "没有找到 node，跳过纯逻辑探针")
class TestHomeLogicProbe(unittest.TestCase):
    def test_node_probe_passes(self):
        proc = subprocess.run(
            [NODE, "--experimental-strip-types", "--test",
             os.path.join(ROOT, "tests", "js", "home_workspace.test.mjs")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        self.assertEqual(proc.returncode, 0, output)
        match = re.search(r"^\s*(?:#|ℹ)\s*pass\s+(\d+)\s*$", output, re.MULTILINE)
        self.assertIsNotNone(match, f"没找到 node --test 的 pass 汇总行:\n{output}")
        self.assertGreaterEqual(int(match.group(1)), 8, f"用例数异常:\n{output}")


if __name__ == "__main__":
    unittest.main()
