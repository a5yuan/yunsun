# YS-25 证据：自然语言检索解析与目标转换

- 日期：2026-12-15
- 分支：`legion/delta-r15`（worktree `../boss-helper-delta`，主仓只读）
- 范围：解析服务、解析 HTTP 路由、目标创建 `request_id` 去重、离线测试与文档。
- 边界：未做前端一句话输入、真实模型调用与 YS-21 对话。
- 数据隔离：所有测试先把 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向
  `D:/tmp/bh-delta-r15-ys25-*` 临时目录；只用假目标和注入网关。

## 自动化验证

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe scripts/run_tests.py \
  -v tests.test_ys25_parse tests.test_ys23_discovery tests.test_ys10_goals_api
```

结果：35 tests OK。其中 YS-25 本切片 11 条全部通过，相邻 discovery 11 条、
goals 13 条回归通过。

网关/检索扩展回归：

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe scripts/run_tests.py \
  -v tests.test_ys25_parse tests.test_ys23_discovery tests.test_ys10_goals_api \
  tests.test_ys16_gateway tests.test_ys16_acceptance
```

结果：62 tests OK。

全量回归：

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe scripts/run_tests.py
```

结果：1418 tests OK（138 skipped、1 expected failure），另 158 个 JS 用例通过。

## 验收映射

| 工单要求 | 行为证据 |
|---|---|
| 解析预览不搜不存 | `test_parse_preview_does_not_search_save_or_send_resume`：0 个 discovery runner 调用，goals 内容不变；HTTP 用例确认解析后 runner 为空 |
| 不发简历 | 同用例检查网关请求：`capability=parse`、`resumeVersion=none`，payload 无 resume/简历字段 |
| “25以上”进入 unresolved | `test_unclear_salary_period_is_not_guessed`：模型即使猜 25000，也被服务端改成 `null`，`unresolved` 含 `min_monthly_cny` |
| 白名单与金额范围 | `test_whitelist_and_amount_limits_are_enforced`：未知字段拒绝；0 与 1,000,001 拒绝 |
| 超时/超预算 fallback | `test_timeout_and_budget_failure_fall_back_to_manual`：分别返回 `MANUAL_FALLBACK`，reason 为 `TIMEOUT` / `INSUFFICIENT` |
| 取消预览不改表 | `test_preview_ttl_and_cancel_only_touch_memory`：取消后预览不可再取，goals 不变；TTL 到期同样只删内存 |
| 只搜不存 | `test_parse_then_search_or_save_stay_separate`：确认搜索只有 runner 调用，goals 仍为空 |
| 只存不搜 | 同用例：确认保存后目标数 +1，runner 调用数不变 |
| 请求标识防双击 | `test_goal_request_id_is_idempotent_and_rejects_conflict`：相同 request_id 返回同一目标；不同内容 409 `REQUEST_CONFLICT` |
| 禁用解析不影响已存目标 | `test_disabling_parse_does_not_change_existing_goal`：返回 `PARSE_DISABLED` 手动回退，目标对象原样保留 |
| 路由契约 | `test_route_status_and_cancel_preview`、`test_invalid_parse_input_uses_error_contract` |

## 手动复现步骤

1. 设置独立的 `BOSS_DATA_DIR`、`BOSS_APPDATA_DIR`，启动服务，并确保没有读取真实
   工作台或真实 AI 配置。
2. `GET /api/discovery/parse/status` 返回 `enabled` 与 `capability="parse"`。
3. 用离线注入网关调用 `POST /api/discovery/parse`，body 为
   `{"text":"深圳 Python，月薪至少两万，不考虑外包"}`；响应含五项条件、`preview_id`
   与 `expires_at`，discovery runner 与 goals 行数均不变。
4. 把注入网关结果改成“25以上”→`min_monthly_cny:25000`，响应必须把金额置空并
   在 `unresolved` 返回 `min_monthly_cny`，不得保存 25000。
5. 令网关超时或抛 `INSUFFICIENT`，响应应为 `ok:true, code:"MANUAL_FALLBACK"`，
   保留手动填写路径。
6. 对预览调用 `DELETE /api/discovery/parse/{preview_id}`，随后目标列表不变。
7. 对 `POST /api/goals` 连发两次相同 body（含同一 `request_id`），只出现一个目标；
   改标题复用同一 id 返回 409 `REQUEST_CONFLICT`。

## R3 联调修补（2026-12-15，分支 `legion/charlie-r17`）

- 测试补强：解析服务用 `mock.patch.object(DiscoveryService, "start", side_effect=...)`
  断言 parse 不触发检索，并比较解析前后 `GoalService.list() / get() / versions()`
  完全一致；HTTP 路由拆出三条独立用例：
  `test_parse_only_does_not_search_or_save`、
  `test_search_only_does_not_create_or_modify_goal`、
  `test_save_only_does_not_trigger_search`（含同 `request_id` 重放不新建、不检索）、
  `test_route_status_and_cancel_preview`（取消预览零检索、零目标写入）。
- 真实 curl（隔离 `D:/tmp/charlie-r17-curl/{data,app}`，端口 8798，注入解析网关与
  runner 记录调用次数）：

```text
POST /api/discovery/parse → {"ok":true,"status":"parsed","preview_id":"nlp-d2479...","query":"Python","city":"深圳","min_monthly_cny":20000,"exclusions":["外包"],"unresolved":[]}
parse 后：runner_calls=0，goals=1（versions=[2]）

POST /api/discovery/search（带解析条件）→ {"ok":true,"search_id":"search-000001",...}
只搜后：runner_calls=1，goals=1（versions=[2]）

POST /api/goals（request_id=ys25-save-1）→ {"ok":true,"goal":{"id":"goal-1268a8...","version":1,...}}
同 body 重放 → {"ok":true,"goal":{"id":"goal-1268a8...",...},"replayed":true}
只存后：runner_calls=1（未触发检索），goals=2（versions=[2,1]）

POST /api/discovery/parse → nlp-6ebade...
DELETE /api/discovery/parse/nlp-6ebade... → {"ok":true,"cancelled":true}
取消后：runner_calls=1，goals=2（versions=[2,1]）
```

## 已知限制

- 解析预览与目标 `request_id` 去重都是进程内状态，重启后清空；不新增持久表。
- 真实网关在没有既存目标时无法记预算，解析入口按设计回退手动输入；本切片不为了
  解析创建占位目标。
- 后端只给 `unresolved` 字段名，前端追问文案与高亮由后续 UI 切片实现。
