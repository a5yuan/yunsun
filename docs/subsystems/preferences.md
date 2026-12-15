# 子系统：结构化记忆与偏好（preferences）

## 职责

- `src/preference_service.py`：目标软偏好的写入、当前修订读取、确认/纠正、
  撤销、软删除与学习开关。
- `src/storage/migrations/0015_preference_history.sql`：`preference_history`
  修订表、`pref_lookup` 索引与全局 `preference_settings` 开关。
- `server/routes_preferences.py`：`/api/goals/{goal_id}/preferences*` 与
  `/api/preferences/learning`。

不负责：岗位采集、复核、评估与投递；画像事实与硬条件写入；计划生成
（YS-19）；前端偏好页（Echo R2）。记忆只是软排序倾向，不能排除岗位、
修改简历或触发投递（ADR-0020 决策 05、10）。

## 不变量

- **按目标隔离**：所有读写都带 `goal_id`；同一岗位出现在两个目标时，反馈
  只写入发起目标，不按 `job_id` 反查或广播。
- **推测必须有证据**：`kind='inferred'` 的行必须带 `feedback_id`；来源岗位
  被删除时 `job_id` 置空，读取结果标记 `source.available=false`，停止采用。
- **硬条件只读**：`key` 必须在软偏好白名单内，且不能是目标当前
  `hard_conditions` 的键；否则返回 `HARD_CONDITION`，只能回目标编辑页改。
- **人工确认优先**：同一 `pref_key` 存在 `kind='confirmed'` 时，推测项在
  读取结果里 `usable=false` 且 `blocked_by` 含 `CONFIRMED_PREFERENCE`。
- **修订只追加**：确认/纠正/撤销都写新 `revision`，旧修订保留；当前值取
  每个 `entry_id` 的最大修订。
- **乐观锁**：`change` 的预期修订号与最新修订不一致返回 `409 CONFLICT`，
  带 `current_revision`，不覆盖新版本。
- **删除是软删**：显式删除追加空值、置信度 0 的 tombstone，保留历史供核对；
  `list` 不再返回。撤销首版则直接移除该条全部修订。
- **学习默认关闭**：关闭时拒绝新反馈；重新开启只接收
  `observed_at >= enabled_at` 的反馈，不回放关闭期间的行为。关闭后仍保留
  手动确认项，也允许用户继续确认/纠正/删除。
- 时间统一 UTC 整数秒；未来时间返回 `INVALID_TIME`。

## 衰减与排序

```text
weight = confidence * 0.5 ** ((now - observed_at) / 2592000)
```

- 30 天后 0.8 → 0.4；低于 0.1 的推测 `usable=false`，带 `LOW_WEIGHT`；
  `ranked(goal_id)` 只返回 `usable=true` 的条目，供后续计划消费。
- 确认项不衰减，`weight=1.0`。
- 读取结果同时给出 `confidence`（初始）、`weight` / `current_confidence`
  （当前）、`observed_at` 和 `source`，供界面展示依据。

## 学习开关状态

```text
默认 off
  └─ set_learning(true)  ──> on，enabled_at=now
       ├─ record_feedback(observed_at < enabled_at) -> LEARNING_DISABLED
       └─ set_learning(false) ──> off，enabled_at=NULL
```

`enabled_at` 存在 `preference_settings` 的唯一 `global` 行；关闭学习不会删除
历史，也不会把推测写回目标。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/goals/{goal_id}/preferences` | `{ok, goal_id, learning, learning_enabled_at, preferences:[...]}` |
| POST | `/api/goals/{goal_id}/preferences/change` | `{entry_id, revision, op, value?}`；`op=confirm/correct` |
| POST | `/api/goals/{goal_id}/preferences/revert` | `{entry_id, revision}`；复制上一版为新修订，首版移除 |
| POST | `/api/goals/{goal_id}/preferences/delete` | `{entry_id, revision}`；软删 |
| POST | `/api/preferences/learning` | `{learning: bool}`；也接受 `enabled` 别名 |

单条读取结果示例（仓库 API 统一使用 snake_case；路由同时接受
`entryId` / `expectedRevision` 等 camelCase 别名）：

```json
{
  "id": "pref-...",
  "goal_id": "g1",
  "revision": 2,
  "kind": "inferred",
  "key": "work_mode",
  "value": "混合办公",
  "source": {"job_id": "j1", "feedback_id": "f7", "available": true},
  "confidence": 0.8,
  "weight": 0.4,
  "observed_at": 1797206400,
  "usable": true,
  "blocked_by": []
}
```

错误码：`INVALID_FIELD` / `INVALID_TIME` / `INVALID_OP`（400）、`NOT_FOUND`
（404）、`CONFLICT` / `HARD_CONDITION` / `LEARNING_DISABLED`（409）、
`DB_ERROR` / `FOREIGN_KEYS_OFF`（500）、`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。

## 数据

```sql
CREATE TABLE preference_history (
    goal_id TEXT NOT NULL REFERENCES goals(id),
    entry_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision > 0),
    pref_key TEXT NOT NULL,
    pref_value TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('confirmed','inferred')),
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    feedback_id TEXT,
    confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
    observed_at INTEGER NOT NULL,
    PRIMARY KEY(goal_id, entry_id, revision),
    CHECK(kind='confirmed' OR feedback_id IS NOT NULL)
);
CREATE INDEX pref_lookup ON preference_history(goal_id,pref_key,observed_at);
```

另建 `preference_settings(scope PRIMARY KEY, learning, enabled_at, updated_at)`
保存全局学习开关，默认 `global / 0 / NULL`。当前修订查询只用普通
SQLite 索引，不依赖 FTS 或向量扩展：

```text
SELECT p.* FROM preference_history p
WHERE p.goal_id=:goal AND p.pref_key=:key
AND p.revision=(SELECT max(h.revision) FROM preference_history h
 WHERE h.goal_id=p.goal_id AND h.entry_id=p.entry_id);
```

## 依赖方向

```text
server/routes_preferences.py
    ↓
src/preference_service.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py
```

`preference_service` 不 import `server.*`，不读写 `config.yaml`，不调用浏览器、
模型、邮件或任何真实投递通道。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/preference_service.py` | `list/record_feedback/change/set_learning/weight` |
| `src/storage/migrations/0015_preference_history.sql` | 修订表、索引、学习开关 |
| `server/routes_preferences.py` | 五个偏好 HTTP 入口 |
| `tests/test_ys17_preferences.py` | 衰减、冲突、撤销/删除、开关、硬条件、跨目标、重启、无 FTS |
| `docs/evidence/ys-17-preferences.md` | 隔离环境真实输出 |

## 已知陷阱

- **删除不是物理删除**：显式删除写 tombstone，`preference_history` 仍有历史；
  只有撤销首版才清空该条。不要把墓碑当普通确认项返回。
- **确认项不衰减**：衰减只作用于 `inferred`；确认后 `weight=1.0`，但撤销
  回到推测时会恢复上一版的原始 `observed_at`，不能把确认时间当观察时间。
- **反馈幂等按原始证据比对**：用户确认后重放同一 `feedback` 仍应返回当前
  条目；幂等比较的是最早写入的 key/value/confidence，不是最新修订的
  `kind/confidence`。
- **硬条件是目标当前版本**：同一 `pref_key` 现在可能已进 `hard_conditions`；
  写入前要重新读目标，不能只信偏好行里的旧判断。
- **迁移编号锁定 0015**：0014 留给并行分支，不要改文件名或 checksum。
