# YS-20 首页 / YS-28 策略面板：前端证据（Echo R2）

分支 `legion/echo-r17`（基线 `feat/yunsun-workspace`）。本轮只做前端，后端沿用
Charlie R1（`src/workspace_service.py`）与 Echo R1（`src/strategy_service.py`）。

## 1. 可重复的检查命令

```bash
# 静态护栏 + 纯逻辑探针（Python 侧会自己去跑 node --test）
python -m pytest tests/test_ys20_home_ui.py tests/test_ys28_strategy_ui.py -q
# 22 passed

# 单独跑纯逻辑（Node 自带类型剥离，不需要编译）
node --experimental-strip-types --test tests/js/home_workspace.test.mjs
# 10 pass

# 类型检查（App.vue 真的引了 HomePage，类型不过就说明接错）
cd webui && npx vue-tsc --noEmit

# 真浏览器构建回归（打包 + 渲染五页导航，含新首页）
python -m pytest tests/test_ys04_ui_states.py tests/test_ys26_ui_detail.py -q
# 20 passed, 4 skipped

# 全量 JS 探针（含新增 home_workspace.test.mjs）
node --test tests/js/*.test.mjs
# 168 pass
```

## 2. 反向验证（防止「看起来实现了」）

每条都真的改坏过、跑红了、再改回来跑绿：

| 故意改坏 | 期望变红 | 实测 |
|---|---|---|
| `StrategyPanel.vue` 409 分支加 `strategy.value = savedStrategy.value` | `test_409_keeps_selection_and_asks_to_refresh` | 红 → 恢复后绿 |
| `homeWorkspace.ts` 的 `precise.minScore` 65 → 60 | `test_ranges_match_backend_exactly`、node 探针 | 红 → 恢复后绿 |
| `HomePage.vue` 删掉 `if (!guard.isLatest(seq)) return;` | `test_late_responses_are_dropped` | 红 → 恢复后绿 |

## 3. 截图来源（组件级，桩数据）

| 文件 | 内容 | 数据来源 |
|---|---|---|
| `docs/evidence/images/ys-20-home.png` | 首页三区：推荐岗位 4 / 待确认 2 / 进展 2，含「未配置模型」提示、已失效审批、阻塞原因 | **桩** |
| `docs/evidence/images/ys-28-strategy.png` | 策略三档（选中「精准匹配」）+ 影响预览（候选 2 / 待核实 1 / 低于门槛 1） | **桩** |

怎么截的：临时 vite 入口把组件单独挂载，`api.getGoals`、`api.getWorkspaceSnapshot`、
`api.getGoalStrategy`、`api.putGoalStrategy` 全部被本地桩替身覆盖，页面不连后端、
不读配置、不碰凭据；假数据是 `示例科技` / `张三科技` / `资深后端工程师`。
截图时 `BOSS_DATA_DIR`、`BOSS_APPDATA_DIR` 指向临时目录。临时入口文件用过即删，
没有进仓库。

**因此这两张图能证明「组件在浏览器里按预期渲染」，不能证明「真实后端联调通过」。**
真实 `workspace.sqlite3` 的端到端截图留给联调轮。

## 4. 契约差异（先记下来，别下次又踩）

- 工单草图：`GET /api/workspace/snapshot` → `{ok, snapshot:{goalId, version, …}}`。
- 真实后端：直接返回裸快照 `{goalId, version, asOf, assistant, jobs, pending, progress, errors}`。
- 处理：`normalizeSnapshot` 两种都收，`test_backend_returns_bare_snapshot` 断言
  `src/workspace_service.py` 里确实没有 `"snapshot": {` 包装 —— 以后谁按草图改回
  单一种形状，这条会红。
