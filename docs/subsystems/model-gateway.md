# 子系统：模型网关与预算账本（YS-16）

## 职责

按 ADR-0020 决策 09、11，应用服务只声明「需要什么能力」，由网关：

- 在已授权、未冻结且声明支持该能力的路由里选出主路由与一次备用路由；
- 在 SQLite `model_charges` 里先预占、后结算，账本以人民币微元整数记账；
- 提供日 / 月 / 目标三项额度、进程内短期缓存和用量查询。

不负责：真实密钥存储、供应商策略调优、YS-19 的计划生成。密钥仍由
`src/config.py:load_ai_config` 解析，网关只在默认 provider 工厂里调用它。

## 不变量

- **额度不足时外呼次数必须为 0。** `BEGIN IMMEDIATE` 内完成版本核对、额度汇总
  和 `held` 插入，提交之后才允许发请求。
- **同一 `requestId` 同内容只预留一次。** 重复调用返回已有状态；内容不同报
  `REQUEST_CONFLICT`。释放（`released`）后允许下一次尝试。
- **`settled` 必须带 `actual`；其余状态 `actual` 必须为空。** 由表级 CHECK 保证。
- **`unknown` 保留占用。** 外呼异常 / 超时 / 进程中断都不自动重发，等人工核账。
- **按预留时间归账。** 跨月结算仍算在 `started_at` 所在自然周期。
- **账本不存正文。** 只有 `input_hash`（请求摘要）、供应商、模型和金额；密钥、
  简历正文、提示词正文都不入库，接口也不回传。
- **缓存键包含简历与提示词版本。** 任一版本变化都必须未命中。
- **零表示禁止付费。** 日 / 月 / 目标额度缺失或为 0 时，任何需要预占的调用都
  返回 `INSUFFICIENT`。

## 扣费顺序

```
BEGIN IMMEDIATE
  ├─ 核对 goals.version
  ├─ 核对 ai.gateway 配置摘要（期间被改过 → CONFIG_CHANGED）
  ├─ 汇总日/月/目标占用（state <> 'released'，cost = coalesce(actual, held)）
  ├─ 任一 used + held > limit → ROLLBACK + INSUFFICIENT（外呼 0）
  └─ INSERT state='held' → COMMIT
外呼（不持锁）
  ├─ 成功 → settle：held/unknown → settled(actual)
  ├─ ProviderUnavailable → released，换一次已授权备用路由并重新预占
  └─ 其他异常 → unknown（保留占用）
```

实际费用超过预占时照实入账，并把该供应商写入 `ai.gateway.frozen`，后续选路
跳过；用户显式清除 `frozen` 后才能再次使用。

## 依赖方向

```
server/routes_ai_gateway.py → src/model_gateway.py → src/storage/workspace_store.py
                                                 → src/app_paths.py
src/model_gateway.py → src/ai/client.py（只在默认 provider 工厂里延迟 import）
```

`src/` 不依赖 `server/*`。授权与额度写在 `config.yaml` 的 `ai.gateway` 段，
凭证仍走原有三层优先级。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/model_gateway.py` | `ModelGateway.invoke / settle / usage / authorize`、`FakeProvider`、`LLMClientProvider` |
| `src/storage/migrations/0014_model_charges.sql` | 账本表与两个索引，编号锁定 0014 |
| `server/routes_ai_gateway.py` | `GET/PUT /api/ai/gateway`、`GET /api/ai/usage` |
| `tests/test_ys16_gateway.py` | 预算、并发、缓存、回退、跨月、恢复与脱敏 |
| `docs/evidence/ys-16-gateway.md` | 验收证据与 curl 流水 |

## 配置形状（`config.yaml`）

```yaml
ai:
  gateway:
    providers:
      mockA:
        model: m1
        capabilities: [match]
        input_micro_per_1k: 0
        output_micro_per_1k: 1000
    routes: {primary: mockA, fallback: mockB}
    authorized: {mockA: true, mockB: false}   # 默认不勾选
    limits: {daily_micro: 100, monthly_micro: 1000, goal_micro: 100}
    goal_limits: {goal-xxx: 100}              # 可选，按目标覆盖
    frozen: []                                # 超支后由网关写入
```

API 用 camelCase（`inputMicroPer1k`、`dailyMicro`、`goalLimits`），`authorize`
两种拼写都接受。

## 已知陷阱

- `config.py` 的 `CONFIG_PATH` 在 import 时固定，测试里改 `BOSS_DATA_DIR` 不会
  改它；网关因此每次调用 `app_paths.config_path()` 动态解析路径，避免把测试
  写进真实 `config.yaml`。
- `goals` 表的主键是 `id`，不是 `goal_id`；用量查询的 UNION 容易写错。
- 进程内缓存只在单实例有效；多进程部署时每个进程各自缓存，但预算仍由 SQLite
  的 `BEGIN IMMEDIATE` 串行化。
- 「重启遗留预留转 unknown」按实例启动时间判定（`started_at < born_at`），是
  单进程假设；多进程同时在线时不能靠这一条互相清理。

## 测试方式

```bash
.venv/Scripts/python -m unittest tests.test_ys16_gateway -v
# 或全量
.venv/Scripts/python scripts/run_tests.py
```

全部离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录，`FakeProvider`
记录调用次数，不发真实请求。验收证据见 `docs/evidence/ys-16-gateway.md`。
