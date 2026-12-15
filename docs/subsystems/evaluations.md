# 子系统：岗位库与分目标评估（evaluations）

## 职责

- `src/evaluation_service.py`：岗位在每个目标下的评分（`evaluations`）与
  申请占用（`application_claims`）。
- `src/storage/migrations/0010_evaluations.sql`：两张表与索引。
- `server/app.py`：`/api/jobs/{job_id}/evaluations` 读写与 `/claims` 占位路由。

不负责：真实投递/发送、岗位采集与导入、目标版本维护、前端岗位库页面。
评估回答「这个岗位适合当前目标吗」，不表示已经投递（ADR-0020 决策 01、07）。

## 不变量

- **评分按「岗位 × 目标」隔离**：`UNIQUE(job_id, goal_id)`，改一个目标的分数
  不影响另一个；没有评分就不返回条目，不补零分、不编造。
- **提交事实只有一份**：`job_reviews.submitted` 由所有目标共享；
  `evaluations` 只存评分，不复制提交状态。复核行缺失返回 `REVIEW_MISSING`，
  禁止按未提交处理。
- **目标必须存在、未暂停、版本仍为当前版本**：`save` 与 `claim` 都复查；
  过期写入返回 `STALE_INPUT`，不落到新版本。
- **占用先提交事务，再调用通道**：`BEGIN IMMEDIATE` 内完成「查
  `submitted` / 查已有占用 / 插入 `pending`」后立即提交，不持数据库锁等待
  外部结果；同一岗位并发申请只有一个能拿到占用。
- **成功才写提交事实**：通道正常返回后，同一事务写 `submitted=1` 并删除
  占用；通道抛异常时占用转为 `unknown` 并保留，重启不按时间自动解锁。
- **首版不新增发送能力**：`executor` 由调用方注入；生产路由一律
  `CHANNEL_DISABLED`，测试用计数桩。
- **策略进入评估缓存键**：`EvaluationService.cache_key(job_id, goal_id,
  goal_version, strategy)` 与 `current_cache_key(job_id, goal_id)` 的键包含
  目标版本与策略（缺行按 `balanced`）；策略变更后当前键未命中，旧版本键和
  历史评分不被改写，过期目标版本的写入仍返回 `STALE_INPUT`。
- 时间统一 UTC Unix 整数秒；跨平台同名岗位是不同 `jobs.id`，不自动合并，
  也不复制提交标记。

## 状态

```text
无占用 ──claim()──> pending ──executor 正常返回──> 删除占用 + submitted=1
                        │
                        └──executor 抛异常──> unknown（保留，拒绝再次申请）

已 submitted ──claim()──> ALREADY_CLAIMED
pending/unknown ──claim()──> ALREADY_CLAIMED
```

`unknown` 只能由人工核实后按 YS-09 的流程处理；服务不提供自动重试或按时间
解锁。目标暂停不删除已有评分，只阻止新的 `save` / `claim`。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/jobs/{job_id}/evaluations` | `{ok, submitted, evaluations:[{id, job_id, goal_id, goal_version, score, reasons, evaluated_at}]}` |
| POST | `/api/jobs/{job_id}/evaluations` | 请求 `{goal_id, goal_version, score, reasons}`；成功 `{ok, evaluation}` |
| POST | `/api/jobs/{job_id}/claims` | 占位：生产固定 `409 CHANNEL_DISABLED`；测试直接调用服务注入 `executor` |

错误码：`INVALID_FIELD`（400）、`NOT_FOUND`（404）、`GOAL_PAUSED` /
`STALE_INPUT` / `ALREADY_CLAIMED` / `CHANNEL_DISABLED`（409）、
`REVIEW_MISSING` / `DB_ERROR`（500）、`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。
`STALE_INPUT` 带 `current_version`，`ALREADY_CLAIMED` 带 `state`（`pending` /
`unknown` / `submitted`）与 `claim_id`（若有占用）。

## 数据

```sql
CREATE TABLE evaluations (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
    goal_id TEXT NOT NULL REFERENCES goals(id), goal_version INTEGER NOT NULL,
    score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100),
    reasons_json TEXT NOT NULL CHECK(json_valid(reasons_json)),
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    UNIQUE(job_id, goal_id)
);
CREATE TABLE application_claims (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE REFERENCES job_reviews(job_id),
    goal_id TEXT NOT NULL REFERENCES goals(id), goal_version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','unknown')),
    channel TEXT NOT NULL CHECK(length(trim(channel)) > 0),
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
```

`evaluated_at` 是服务输出字段，映射 `evaluations.updated_at`。评分按目标版本
覆盖当前一条；旧目标版本的评分依据留在 `goal_versions`，本表不追加快照。

## 依赖方向

```
server/app.py
    ↓
src/evaluation_service.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py
```

`evaluation_service` 不 import `server.*`，不读写 `config.yaml`，也不调用任何
浏览器或邮件通道。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/evaluation_service.py` | `EvaluationService.save/list_for_job/claim/cache_key/current_cache_key` |
| `src/storage/migrations/0010_evaluations.sql` | 评估与占用建表 |
| `server/app.py` | 三个 `/api/jobs/...` 路由 |
| `tests/test_ys15_evaluations.py` | 双目标隔离、并发占用、超时、重启、跨平台、暂停、HTTP |
| `docs/evidence/ys-15-evaluations.md` | 隔离环境输出与并发记录 |

## 已知陷阱

- **先提交占用再调外部通道**：把 `executor` 放进事务里会持锁等待网络，
  也会把「结果未知」误当成「未执行」。顺序不能反。
- **`unknown` 不是失败可重试**：它表示可能已经提交，必须先人工核实；
  删除占用或按时间解锁都会造成重复申请。
- **迁移编号是 0010（调度 0009）**：base 已应用 0008，所以不再补插低编号；
  旧库按 `[1..5,8,9,10]` 追加，迁移器的“已登记版本必须是清单前缀”检查不会
  被触发。改动编号时同步改本文件、证据与工单，不要只改文件名。
