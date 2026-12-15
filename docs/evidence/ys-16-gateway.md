# YS-16 模型网关与预算账本 · 验收证据

日期：2026-12-15 · 分支：`legion/charlie-r11`（基于 `feat/yunsun-workspace`）
范围：迁移 0014、`src/model_gateway.py`、`server/routes_ai_gateway.py`、网关测试。
全部数据来自临时 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`，供应商是 `FakeProvider`，
没有读取真实密钥，也没有任何真实模型外呼。

## 1. 自动化测试

```text
$ .venv/Scripts/python -m unittest tests.test_ys16_gateway -v
Ran 18 tests in 1.965s
OK
```

覆盖点与工单验收逐条对应：

| 验收 | 用例 |
|---|---|
| 单模型成功、FakeProvider 只调 1 次、settled | `InvokeSuccessTest.test_single_model_settles_and_returns_result` |
| 日 / 月 / 目标三种额度各只够一次，并发两笔只有一次外呼 | `BudgetTest.test_each_limit_allows_exactly_one_of_two_concurrent_requests` |
| 额度为零时 `INSUFFICIENT` 且外呼 0 次 | `BudgetTest.test_zero_limits_reject_without_any_call` |
| 未授权备用零调用；授权后重新预占 | `FallbackTest.test_unauthorized_fallback_has_zero_calls_and_reauthorize_represerves` |
| 改简历 / 提示词版本均未命中缓存 | `CacheTest.test_cache_hit_and_version_changes_miss` |
| 撤权后缓存不再生效 | `CacheTest.test_unauthorized_provider_never_serves_cache` |
| 外呼异常 → `unknown` 保留占用、不重发 | `FailureAndRecoveryTest.test_provider_error_becomes_unknown_and_is_not_retried` |
| 进程中断遗留 `held` → `unknown` | `FailureAndRecoveryTest.test_restart_turns_held_into_unknown_and_keeps_reservation` |
| 跨月延迟结算按预留时间归账、重复回调只结算一次 | `FailureAndRecoveryTest.test_cross_month_delayed_settlement_uses_reservation_period` |
| 实际费用超预占照实入账并冻结路由 | `FailureAndRecoveryTest.test_over_estimate_charges_actual_and_freezes_provider` |
| 账本不含密钥 / 简历 / 提示词正文 | `LedgerPrivacyTest.test_charges_table_stores_no_secret_resume_or_prompt_body` |
| 接口 GET / PUT / usage | `GatewayApiTest.test_get_put_gateway_and_usage` |
| 迁移建表、索引与 CHECK 约束 | `GatewayMigrationTest` |

全量回归（含既有用例与 JS 探针）：

```text
$ .venv/Scripts/python scripts/run_tests.py
Ran 1244 tests in 75.677s
OK (skipped=104)
[node --test] 158 个 JS 用例通过
合计 1244 个用例（不含子进程模块），全绿
```

## 2. 迁移升级与回退演练

先在只含 0001–0013 的库上插入假目标，再应用 0014；然后用 YS-08 的快照恢复：

```text
before: {"state": "ready", "applied": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]}
upgrade: {"state": "ready", "applied": [14], "backup_id": "20261215T004905Z-0ca828b2e983"}
tables after upgrade: ['model_charges']
rollback: {"state": "restored", "versions": [1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13], "pending": [14]}
model tables after rollback: []
goal kept: ('假目标',)
```

说明：

- 升级自动生成升级前快照，`model_charges` 与两个索引一次建好；
- 恢复快照后版本回到 13，`model_charges` 消失，业务数据（假目标）保留；
- 回退后再次 `prepare()` 会重新应用 0014（`pending: [14]`）。

## 3. 脱敏流水

调用参数里故意放入 `sk-SECRET-TOKEN-123456`、简历正文与提示词正文；账本行只有摘要：

```text
invoke: {"requestId": "r-demo-1", "attempt": 1, "provider": "mockA", "model": "m1",
         "state": "settled", "reservedMicro": 100, "actualMicro": 60,
         "cached": false, "result": {"ok": true}}
ledger row: {"request_id": "r-demo-1", "attempt": 1,
             "goal_id": "goal-7b5fd284cfed48c3",
             "input_hash": "9bc31a38…5baf0", "provider": "mockA", "model": "m1",
             "started_at": 1797295820, "held": 100, "actual": 60, "state": "settled"}
usage: {"start": 1797292800, "settledMicro": 60, "heldMicro": 0,
        "remainingMicro": 940, "limitMicro": 1000, "resetAt": 1797379200,
        "goals": [{"goalId": "goal-7b5fd284cfed48c3", "settledMicro": 60,
                   "heldMicro": 0, "remainingMicro": 940,
                   "limitMicro": 1000, "resetAt": null}]}
```

## 4. 接口 curl 证据

真实 uvicorn（`127.0.0.1:8877`）+ 临时数据目录，未配置任何真实 AI 凭据：

```text
$ curl -X GET /api/ai/gateway
{"ok":true,"gateway":{"providers":{},"routes":{"primary":"","fallback":""},
 "authorized":{},"limits":{"dailyMicro":0,"monthlyMicro":0,"goalMicro":0},
 "goalLimits":{},"frozen":[]},"credentialsSource":"none"}

$ curl -X PUT /api/ai/gateway -d '{"providers":{"mockA":{"model":"m1",
  "capabilities":["match"],"inputMicroPer1k":0,"outputMicroPer1k":1000}},
  "routes":{"primary":"mockA"},"authorized":{"mockA":true},
  "limits":{"dailyMicro":100,"monthlyMicro":1000,"goalMicro":100},
  "goalLimits":{"goal-…":100}}'
{"ok":true,"gateway":{"providers":{"mockA":{"model":"m1","capabilities":["match"],
 "inputMicroPer1k":0,"outputMicroPer1k":1000}},"routes":{"primary":"mockA",
 "fallback":""},"authorized":{"mockA":true},"limits":{"dailyMicro":100,
 "monthlyMicro":1000,"goalMicro":100},"goalLimits":{"goal-…":100},"frozen":[]}}

$ curl -X GET /api/ai/usage
{"ok":true,"usage":{"utc":true,"now":…,
 "day":{"start":…,"settledMicro":0,"heldMicro":0,"remainingMicro":100,
        "limitMicro":100,"resetAt":…},
 "month":{"start":…,"settledMicro":0,"heldMicro":0,"remainingMicro":1000,
          "limitMicro":1000,"resetAt":…},
 "goals":[{"goalId":"goal-…","settledMicro":0,"heldMicro":0,
           "remainingMicro":100,"limitMicro":100,"resetAt":null}]}}

$ curl -X PUT /api/ai/gateway -d '{"limits":{"dailyMicro":-1}}'
{"ok":false,"code":"INVALID_FIELD","error":"limits.daily_micro 必须是非负整数"}
```

## 5. 未做 / 已知边界

- 没有接真实模型 key、真实供应商和多供应商路由策略（工单边界）。
- `LLMClientProvider` 目前按输入字节与返回文本估算用量，客户端未回传 token；
  实际费用精度等 YS-19 接入统一用量后再校准。
- 进程内缓存不跨进程；预算一致性由 SQLite 事务保证。
- `unknown` 的人工核账界面不在本单范围，账本已保留占用与状态。
