"""YS-28 策略面板的护栏：三档、影响预览、带 expected_version 保存、409 保留选择。

三条对应用户可见后果：

1. 三档门槛必须和后端 `STRATEGY_RANGES` 一致 —— 前端自己拍一个 60 分门槛，
   预览就会和真实推荐集对不上，用户以为「精准」还漏了岗位。
2. 保存必须发 `expected_version` —— 不带就永远 409 或覆盖别人的改动。
3. 409 时**保留用户的选择**，只提示刷新 —— 偷偷改回旧值等于骗人。

跑法：
    python -m pytest tests/test_ys28_strategy_ui.py -q
"""
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PANEL = os.path.join(ROOT, "webui", "src", "components", "StrategyPanel.vue")
OP_PAGE = os.path.join(ROOT, "webui", "src", "pages", "OperationPage.vue")
UTIL = os.path.join(ROOT, "webui", "src", "utils", "homeWorkspace.ts")
API = os.path.join(ROOT, "webui", "src", "api.ts")
ROUTER = os.path.join(ROOT, "server", "routes_strategy.py")
SERVICE = os.path.join(ROOT, "src", "strategy_service.py")
NODE = shutil.which("node")


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _ts_ranges():
    """从 homeWorkspace.ts 里读出三档门槛与覆盖比例。"""
    src = _read(UTIL)
    block = src.split("export const STRATEGY_RANGES", 1)
    assert len(block) == 2, "homeWorkspace.ts 里没有 STRATEGY_RANGES"
    body = block[1].split("};", 1)[0]
    found = {}
    for name, min_score, coverage in re.findall(
        r"(broad|balanced|precise):\s*\{[^}]*?minScore:\s*(\d+)[^}]*?coverage:\s*([\d.]+)",
        body,
        re.S,
    ):
        found[name] = (int(min_score), float(coverage))
    return found


def _py_ranges():
    from src.strategy_service import STRATEGY_RANGES  # noqa: WPS433 - 测试内导入

    return {
        name: (int(conf["min_score"]), float(conf["coverage"]))
        for name, conf in STRATEGY_RANGES.items()
    }


class TestStrategyPanelWiring(unittest.TestCase):
    def setUp(self):
        self.panel = _read(PANEL)
        self.util = _read(UTIL)

    def test_ranges_match_backend_exactly(self):
        """前端门槛 = 后端门槛，一个数字都不许飘。"""
        self.assertEqual(_ts_ranges(), _py_ranges())

    def test_panel_is_mounted_on_operation_page(self):
        op = _read(OP_PAGE)
        self.assertIn('import StrategyPanel from "@/components/StrategyPanel.vue"', op)
        self.assertIn("<StrategyPanel", op)

    def test_three_options_rendered_from_single_source(self):
        self.assertIn("STRATEGY_ORDER", self.panel)
        self.assertIn('role="radiogroup"', self.panel)
        self.assertIn("strategy-option-${name}", self.panel)
        # 三档名字只定义一处
        self.assertIn('export const STRATEGY_ORDER: StrategyName[] = ["broad", "balanced", "precise"]',
                      self.util)

    def test_impact_preview_shows_three_numbers(self):
        for tid in ("strategy-impact-candidate", "strategy-impact-unknown",
                    "strategy-impact-excluded"):
            self.assertIn(tid, self.panel, f"影响预览缺 {tid}")
        # 必须写明是估算：真实硬性排除要后端 rank_jobs，前端只有评估分数
        self.assertIn("估算", self.panel)
        self.assertIn("硬性排除以后端排序为准", self.panel)
        self.assertIn("previewStrategyImpact", self.panel)

    def test_save_sends_expected_version_and_strategy(self):
        self.assertIn("api.putGoalStrategy(goalId.value, {", self.panel)
        self.assertIn("expected_version: version.value", self.panel)
        self.assertIn("strategy: strategy.value", self.panel)
        # 没变化不该发写请求（后端会 no-op，但界面也不该显示「已保存」）
        self.assertIn("dirty", self.panel)
        self.assertIn(":disabled=\"busy || !dirty\"", self.panel)

    def test_409_keeps_selection_and_asks_to_refresh(self):
        """冲突分支里不许碰 strategy.value —— 保留选择，只提示刷新。"""
        branch = re.search(
            r"if \(isVersionConflict\(res\)\) \{(.*?)\n    \}", self.panel, re.S
        )
        self.assertIsNotNone(branch, "找不到 409 分支")
        body = branch.group(1)
        self.assertNotIn("strategy.value =", body, "409 分支不能改动用户的选择")
        self.assertNotIn("savedStrategy.value =", body)
        self.assertIn("conflict.value = true", body)
        self.assertIn("请刷新后重试", body)
        self.assertIn("strategy-refresh", self.panel)
        self.assertIn("选择已保留", self.panel)

    def test_refresh_after_conflict_preserves_selection(self):
        """冲突后点刷新：load() 会写回服务端 strategy，必须把用户的选择还原回来。"""
        m = re.search(
            r"async function refreshVersion\(\) \{(.*?)\n\}", self.panel, re.S
        )
        self.assertIsNotNone(m, "找不到 refreshVersion")
        body = m.group(1)
        self.assertIn("const keep = strategy.value", body)
        self.assertIn("strategy.value = keep", body)

    def test_conflict_detected_by_code_not_message(self):
        self.assertIn("isVersionConflict", self.panel)
        self.assertIn('code === "VERSION_CONFLICT"', self.util)

    def test_old_plans_review_notice(self):
        self.assertIn("needs_review_plans", self.panel)
        self.assertIn("review_required", self.panel)
        self.assertIn("旧计划需复核", self.panel)
        self.assertIn("strategy-notice", self.panel)

    def test_api_paths_match_backend_routes(self):
        api_src = _read(API)
        self.assertIn("/api/goals/${encodeURIComponent(goalId)}/strategy", api_src)
        router = _read(ROUTER)
        self.assertIn('@router.get("/goals/{goal_id}/strategy")', router)
        self.assertIn('@router.put("/goals/{goal_id}/strategy")', router)
        # 后端字段名就是 expected_version（不是 expectedVersion）
        service = _read(SERVICE)
        self.assertIn("def set_strategy(", service)
        self.assertIn('"needs_review_plans"', service)

    def test_no_model_call_in_panel(self):
        """预览只读快照，不调模型、不过评估端点。"""
        called = set(re.findall(r"api\.([A-Za-z_]+)\(", self.panel))
        self.assertEqual(
            called - {"getGoals", "getGoalStrategy", "getWorkspaceSnapshot", "putGoalStrategy"},
            set(),
            f"策略面板调了不该调的接口: {called}",
        )
        for banned in ("/api/skills/run", "/api/ai/screen", "/api/evaluations"):
            self.assertNotIn(banned, self.panel)


@unittest.skipUnless(NODE, "没有找到 node，跳过纯逻辑探针")
class TestStrategyLogicProbe(unittest.TestCase):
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
