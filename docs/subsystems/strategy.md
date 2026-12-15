# 子系统：求职策略（strategy）

## 职责

- `src/strategy_service.py`：按目标版本读写 `broad / balanced / precise`
  三档策略，提供硬条件过滤 + 软偏好排序 + 策略范围截取。
- `src/storage/migrations/0018_strategy.sql`：`goal_search_strategy` 表，
  每个 `(goal_id, version)` 一条策略，外键指向 `goal_versions`。
- `server/routes_strategy.py`：`GET /api/goals/{id}/strategy?version=` 与
  `PUT /api/goals/{id}/strategy`。
- `src/evaluation_service.py`：评估缓存键包含策略。

不负责：前端策略选择页（Echo R2）、真实模型调用、YS-21 对话、目标调度优先级、
授权和预算（预算独立管理，策略不改预算）。策略只影响软偏好排序和推荐覆盖，
不放宽硬条件，不改变目标权限或投递事实（ADR-0021 决策 04）。

## 不变量

- **默认 balanced**：`goal_search_strategy` 缺行时按 `balanced` 读取；不会为
  历史“补写”猜测值。
- **策略与目标版本一一对应**：`set_strategy` 沿用目标版本更新事务，核对
  `expected_version`；不一致返回 `409 VERSION_CONFLICT` 与 `current_version`。
- **策略变更追加目标版本**：成功变更在同一 `BEGIN IMMEDIATE` 事务里追加
  `goal_versions`（复制当前硬条件快照，保证外键）、写入新版本策略并更新
  `goals.version`；同值写入是 no-op，不增版。
- **硬条件升版继承策略**：`GoalService.patch` 因硬条件变化升版时，把前版策略
  复制到新版本；前版缺行时继承默认 `balanced`。非硬字段（标题/城市/查询等）
  改内容不增版、不动策略。
- **旧计划待复核**：策略变更与废弃旧计划在同一事务完成，目标下
  `ready / running / paused` 的 `goal_plans` 全部标为 `obsolete`；接口响应
  同时返回 `needs_review_plans` / `review_required` 供界面提示复核。
- **硬条件排除与策略无关**：明确违反硬条件的岗位始终进入 `excluded`；硬条件
  字段缺失的岗位进入 `unknown`（待核实）；两者都不进入推荐列表。同一批岗位
  三档策略的硬性排除集合完全一致。
- **策略范围只收紧不放松**：`broad -> balanced -> precise` 的最低分阈值与
  覆盖比例只收紧，同一批岗位的推荐数满足 `broad >= balanced >= precise`，
  且集合逐级包含。
- **无预算退回规则排序**：`budget` 缺失或为 0 时 `ranking_mode=rules`，
  只按规则分排序，不标记任何 `analysis` 岗位；预算只决定标记给模型分析的
  名额，不改变硬条件、目标优先级或策略阈值。
- **策略进入评估缓存键**：`EvaluationService.cache_key` / `current_cache_key`
  包含 `job_id + goal_id + goal_version + strategy`；策略变更后缓存键变化，
  旧版本键不变，历史评分不因换策略被重写。过期版本写入评估仍返回
  `STALE_INPUT`。

## 版本状态

```text
目标 v1（缺策略行 -> balanced）
  │ PUT expected_version=1 strategy=precise
  ▼
目标 v2（strategy=precise，goal_versions v2 复制 v1 硬条件）
  │ PATCH hard_conditions（confirm=true）
  ▼
目标 v3（继承 precise）
  │ PUT expected_version=3 strategy=balanced（回退）
  ▼
目标 v4（strategy=balanced，历史版本策略仍可读）
```

并发 PUT 只有一个版本能命中 `expected_version`，其余 409；客户端须刷新后重试。

## 排序规则

1. 遍历目标当前版本的 `hard_conditions`：
   - 岗位字段存在但与期望不符 → `excluded`（明确违反硬条件）；
   - 岗位缺字段 → `unknown`（信息不足单列待核实）；
   - 全部符合 → 进入候选。
2. 候选按规则分排序：基础 50 分，目标 `query` 命中标题 +20 / 技能 +10，
   目标城市匹配 +5，每条可用软偏好按权重加 `15 * weight`（权重来自
   `PreferenceService.ranked`，只消费 `usable=true` 条目）；分数限制在 0–100。
3. 用策略范围截取：`broad` 阈值 0 / 覆盖 100%，`balanced` 阈值 50 / 覆盖 75%，
   `precise` 阈值 65 / 覆盖 50%。排序相同分数按 `job_id` 升序，保证可重复。
4. 输出 `excluded`、`unknown`、`ranked` 三组；`ranked` 条目带 `score`、
   `reasons` 与 `analysis` 标记。接口与测试不伪造模型判断。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/goals/{goal_id}/strategy?version=` | 读取当前（省略 version）或指定版本策略；返回 `{ok, goal_id, version, strategy, current_version}`；未知目标 404 |
| PUT | `/api/goals/{goal_id}/strategy` | 请求 `{expected_version, strategy}`（也接受 `expectedVersion`）；成功返回新 `version`、`previous_version`、`strategy`、`previous_strategy`、`changed`、`needs_review_plans`、`review_required` |

错误码：`INVALID_FIELD`（400，非法 strategy / 非正整数版本）、`NOT_FOUND`
（404）、`VERSION_CONFLICT`（409，附 `current_version`）、`DB_ERROR` /
`FOREIGN_KEYS_OFF`（500）、`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。

## 数据

```sql
CREATE TABLE goal_search_strategy (
    goal_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(typeof(version) = 'integer' AND version >= 1),
    strategy TEXT NOT NULL CHECK(strategy IN ('broad', 'balanced', 'precise')),
    PRIMARY KEY(goal_id, version),
    FOREIGN KEY(goal_id, version) REFERENCES goal_versions(goal_id, version)
);
```

历史读取使用 `COALESCE(s.strategy, 'balanced')`；迁移编号锁定 **0018**（0017
留给并行分支，迁移器允许跳号）。

## 依赖方向

```text
server/routes_strategy.py
    ↓
src/strategy_service.py → src/preference_service.py
    ↓
src/storage/workspace_store.py → src/app_paths.py

src/goal_service.py（升版继承钩子）→ goal_search_strategy
src/evaluation_service.py（缓存键）→ goal_search_strategy / goals
```

`strategy_service` 不 import `server.*`，不读写 `config.yaml`，不调用模型、
浏览器、邮件或任何真实投递通道。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/strategy_service.py` | `StrategyService.get/set_strategy/rank`、`rank_jobs`、策略范围常量 |
| `src/storage/migrations/0018_strategy.sql` | 策略表与外键 |
| `src/goal_service.py` | 硬条件升版时继承前版策略（只加钩子） |
| `src/evaluation_service.py` | `cache_key` / `current_cache_key` 把策略纳入评估缓存键 |
| `server/routes_strategy.py` | 两个策略 HTTP 路由 |
| `tests/test_ys28_strategy.py` | 迁移、409、继承、默认值、两目标三档、无预算、缓存键与 HTTP |
| `docs/evidence/ys-28-strategy.md` | 隔离环境测试、真实 curl、迁移升级/回退演练 |

## 已知陷阱

- **不要把策略只存在 `goals` 头表**：`goal_search_strategy` 按版本记录，历史
  版本策略不能丢；目标硬条件升版必须继承，否则用户改城市后策略悄悄回默认
  `balanced`。
- **策略变更会升目标版本**：旧 `goal_version` 的评估仍保留，迟到写入被
  `STALE_INPUT` 拒绝；不要为了“同版本”去覆盖历史策略行。
- **无预算不是无策略**：仍然要做硬条件排除与待核实分组，只是不标记模型分析
  名额，不能把无预算解释成“全部排队分析”。
- **不要放宽硬条件来凑 broad**：三档只改推荐范围，硬性排除集合必须一致。
- **迁移编号是 0018 不是 0017**：不要改文件名或 checksum；同步更新本文件、
  证据与工单。
