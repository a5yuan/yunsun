# YS-28 证据：按目标版本的求职策略（后端）

日期：2026-12-15 · 分支：`legion/echo-r16` · 基线：`feat/yunsun-workspace`

全部验证离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时隔离目录，迁移用
发行包内真实的 `0018_strategy.sql`；岗位、目标、偏好均为假数据，不调用真实
模型或平台，不发任何投递动作。

## 1. 回归测试

```bash
python -m pytest tests/test_ys28_strategy.py -q
# 14 passed in 5.62s

python -m pytest tests/test_ys10_goals_api.py tests/test_ys15_evaluations.py \
  tests/test_ys18_tools.py tests/test_ys19_planner.py tests/test_ys26_detail_api.py -q
# 80 passed, 12 subtests passed in 24.55s

python -m pytest tests/test_ys08_workspace_store.py tests/test_ys16_gateway.py \
  tests/test_ys17_preferences.py tests/test_ys24_library.py \
  tests/test_ys27_workbench.py tests/test_ys27_migrations.py \
  tests/test_ys28_strategy.py -q
# 93 passed, 3 subtests passed in 20.90s
```

覆盖（`tests/test_ys28_strategy.py`）：

| 验收点 | 测试 |
|---|---|
| 0018 建表、外键、strategy CHECK | `MigrationTest.test_table_exists_with_fk_and_strategy_check` |
| 缺行默认 balanced / 历史版本读取 | `StrategySqlTest.test_default_is_balanced_and_missing_history_row_falls_back` |
| 设置策略升版与 409 VERSION_CONFLICT | `StrategySqlTest.test_set_strategy_writes_new_version_and_rejects_stale` |
| 同值不增版 | `StrategySqlTest.test_same_strategy_is_noop` |
| 硬条件升版继承前版策略 / 非硬字段不增版 | `StrategySqlTest.test_hard_condition_version_bump_inherits_strategy` |
| 前版缺行继承 balanced | `StrategySqlTest.test_missing_strategy_on_previous_version_inherits_balanced` |
| 旧活动计划标记 obsolete 待复核 | `StrategySqlTest.test_set_strategy_marks_old_active_plans_obsolete_for_review` |
| 同批岗位两目标三档、硬性排除一致、范围 broad≥balanced≥precise | `StrategyRankingTest.test_two_goals_three_tiers_hard_exclusions_consistent` |
| 软偏好改变规则排序 | `StrategyRankingTest.test_soft_preference_changes_rule_order` |
| 无预算退回规则排序 / 有预算标记分析名额 | `StrategyRankingTest.test_no_budget_falls_back_to_rule_ranking` |
| 服务按已保存策略排序 | `StrategyRankingTest.test_service_rank_uses_saved_strategy` |
| 策略进入缓存键、旧评分不重写、过期写入拒绝 | `StrategyCacheAndEvaluationTest.test_strategy_enters_cache_key_without_rewriting_scores` |
| GET/PUT HTTP 契约、409/400/404、重启读回 | `StrategyApiTest.test_get_and_put_strategy_routes` / `test_api_strategy_survives_restart` |

说明：`scripts/run_tests.py` 全量脚本本次运行超过 360s 超时被终止（停在既有
UI/网关用例段，未打印失败），因此本记录只声称上面三组命令全绿；未把超时的
全量运行写成“全绿”。

## 2. 真实 curl 证据（隔离数据目录）

用临时目录 `D:/tmp/ys28-curl-final` 启动真实 HTTP 服务：

```bash
BOSS_DATA_DIR='D:/tmp/ys28-curl-final/data' \
BOSS_APPDATA_DIR='D:/tmp/ys28-curl-final/app' \
python -m uvicorn server.app:app --port 8796
```

真实 curl 输出（非桩）：

```text
POST /api/goals
{"ok":true,"goal":{"id":"goal-c6765801617e401f","title":"后端工程师","platform":"boss","city":"杭州","query":"后端","work_mode":null,"resume_path":null,"hard_conditions":{"city":"杭州"},"status":"active","version":1,"created_at":1797304783,"updated_at":1797304783}}

GET /api/goals/goal-c6765801617e401f/strategy
{"ok":true,"goal_id":"goal-c6765801617e401f","version":1,"strategy":"balanced","current_version":1}

PUT /api/goals/goal-c6765801617e401f/strategy
{"expected_version":1,"strategy":"precise"}
{"ok":true,"goal_id":"goal-c6765801617e401f","version":2,"previous_version":1,"strategy":"precise","previous_strategy":"balanced","changed":true,"needs_review_plans":[],"review_required":false}

GET /api/goals/goal-c6765801617e401f/strategy
{"ok":true,"goal_id":"goal-c6765801617e401f","version":2,"strategy":"precise","current_version":2}

GET /api/goals/goal-c6765801617e401f/strategy?version=1
{"ok":true,"goal_id":"goal-c6765801617e401f","version":1,"strategy":"balanced","current_version":2}

PUT /api/goals/goal-c6765801617e401f/strategy
{"expected_version":1,"strategy":"broad"}
HTTP 409
{"ok":false,"error":"目标已被修改，请刷新后重试","code":"VERSION_CONFLICT","current_version":2}
```

服务已按 PID 停止，端口 8796 已关闭，临时数据目录已删除。

可重复检查命令（隔离目录 + TestClient，避免依赖端口与真实数据）：

```bash
BOSS_DATA_DIR=$(mktemp -d)/data BOSS_APPDATA_DIR=$(mktemp -d)/app \
python -m pytest tests/test_ys28_strategy.py -q
```

## 3. 迁移升级 / 回退演练

隔离目录内先用不含 0018 的迁移清单建库（已登记
`[1,2,3,4,5,8,9,10,11,12,13,14,15,16]`）并创建目标，再复制
`0018_strategy.sql` 调用 `WorkspaceStore().prepare()`：

```text
old_state: ready versions: [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16]
upgrade_state: ready applied: [18] backup: True
upgrade_set: 2 precise
rollback_retry: ready applied: [18] default: balanced
```

结论：旧库按备份流程只追加 0018；删除 `goal_search_strategy` 与
`schema_migrations` 的 18 记录后再次 `prepare()` 能补回表，缺行按默认
`balanced` 读取，不编造历史。

## 4. 边界与未做

- 前端策略选择页 / 影响预览由 Echo R2 负责，本切片只做后端契约。
- 不调用真实模型；`analysis` 只是预算允许时的分析名额标记，规则分由确定性
  代码计算。真实模型深度分析不在本单。
- YS-21 对话、目标调度优先级、授权与预算不改。
