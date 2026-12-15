# 子系统：自然语言检索解析（nl-parse）

## 职责

把用户的一句话解析成可编辑的检索条件预览，并按需为现有 `POST /api/goals`
提供 `request_id` 请求去重。

不负责：发起检索、创建或修改目标、保存原话历史、生成招呼语、对话状态机。
搜索仍由用户确认后调用 `POST /api/discovery/search`；保存仍由用户另点确认后调用
`POST /api/goals`。

## 不变量

- **parse 不搜、不存**：`POST /api/discovery/parse` 不启动 discovery 任务，不创建
  或修改 `goals` / `goal_versions` 行。
- **只解析，不发简历**：模型调用统一走
  `ModelGateway.invoke(capability="parse")`，`resumeVersion` 固定为 `none`，
  payload 只含解析指令与用户输入，不含简历字段或简历正文。
- **字段白名单**：模型结果只允许 `query / city / min_monthly_cny / exclusions /
  unresolved`。未知字段、错误类型整份拒绝；`min_monthly_cny` 只接受
  `1..1,000,000` 的整数或 `null`，0、负数、布尔值和超大值都拒绝。
- **薪资周期/单位不明确不猜**：原文没有“月薪 / 每月 / 年薪”等明确周期，或只有
  “25以上”/“月薪25以上”这类缺少元、千、万、k 等量级单位的区间时，
  `min_monthly_cny` 置为 `null`，并把 `min_monthly_cny` 放入 `unresolved`，
  前端据此追问单位。
- **预览只在进程内**：成功解析才生成 `preview_id`；保存的是已校验条件与过期
  时间，不保存原话。TTL 默认 300 秒，到期读取即删除，进程重启全部丢失；不建表。
- **回退不阻断手填**：解析禁用、超时、网关无可用授权或额度不足时统一返回
  `ok:true, code:"MANUAL_FALLBACK"` 与空条件；不生成预览、不写目标。
- **保存幂等只在进程内**：`POST /api/goals` 带 `request_id` 时，相同内容重放返回
  同一个目标，相同 id 不同内容返回 409 `REQUEST_CONFLICT`。缓存按
  `BOSS_DATA_DIR` 隔离，重启后不保留；它只覆盖同一次运行中的双击/重试。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/discovery/parse/status` | `{ok, enabled, capability}`；只读状态 |
| POST | `/api/discovery/parse` | body `{text}`；返回预览条件与 `preview_id`，或 `MANUAL_FALLBACK` |
| DELETE | `/api/discovery/parse/{preview_id}` | 取消内存预览，不改目标、不改其他表单 |
| POST | `/api/discovery/search` | 用户确认后沿用 YS-23；本模块不自动调用 |
| POST | `/api/goals` | 用户确认后保存；可选 `request_id` 防重复创建 |

成功响应：

```json
{
  "ok": true,
  "status": "parsed",
  "preview_id": "nlp-...",
  "expires_at": 1760000300.0,
  "query": "Python",
  "city": "深圳",
  "min_monthly_cny": 20000,
  "exclusions": ["外包"],
  "unresolved": []
}
```

手动回退响应：

```json
{
  "ok": true,
  "status": "manual_fallback",
  "fallback": true,
  "code": "MANUAL_FALLBACK",
  "reason": "INSUFFICIENT",
  "preview_id": null,
  "query": "",
  "city": "",
  "min_monthly_cny": null,
  "exclusions": [],
  "unresolved": []
}
```

## 网关预算归属

`ModelGateway` 的账本必须归属一个已存在的目标。解析服务只读现有目标，优先拿
第一个 active 目标作为预算归属，其次取第一个已存目标；**不创建占位目标，也不
修改目标版本**。没有目标时真实网关会返回 `GOAL_NOT_FOUND`，解析入口降级为
`MANUAL_FALLBACK`。注入网关的离线测试仍会看到完整 `capability="parse"` 请求。

## 依赖方向

```
server/routes_nl.py → src/nl_parse_service.py
                        → src/model_gateway.py
                        → src/goal_service.py（只读列表 / 建目标去重包装调用）
server/app.py → server/routes_nl.py（include 路由 + 包装 POST /api/goals）
```

`src/` 不 import `server.*`；追踪只在异常分支内延迟 import。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/nl_parse_service.py` | 解析、输出白名单、内存 TTL 预览、手动回退、目标请求去重 |
| `server/routes_nl.py` | 解析/状态/取消路由；目标创建幂等包装 |
| `server/app.py` | 挂载路由；`POST /api/goals` 调用幂等包装 |
| `tests/test_ys25_parse.py` | 解析、回退、隔离、取消、搜索/保存分离与幂等测试 |
| `docs/evidence/ys-25-parse.md` | 验收证据与逐条映射 |

## 已知陷阱

- 模型本身可能把“25以上”猜成月薪；服务端仍会按原文周期检查覆盖为 `null`，不能只
  依赖提示词。
- 解析成功会调用 `GoalService.list()` 以选预算归属；这只可能触发工作台库的既有
  初始化，不会新增或改动目标。测试应断言 `goals` 行内容与数量不变。
- 网关超时后后台线程无法真正取消，预留可能最终结算；解析入口立即回退手填，
  不自动重发第二次请求。
- 预览和目标 `request_id` 去重都不跨进程持久化；多进程部署或重启后的强幂等需要
  另建持久请求表，本切片没有新增表。
- `unresolved` 是条件字段名数组。对 `min_monthly_cny`，前端文案应追问
  “请说明薪资单位与周期（月薪/年薪）”，不要自行换算。

## 测试方式

```bash
python scripts/run_tests.py -v tests.test_ys25_parse
python scripts/run_tests.py -v tests.test_ys25_parse tests.test_ys23_discovery tests.test_ys10_goals_api
```

全部离线，使用临时 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 和注入网关，不访问真实
模型、浏览器或用户配置。
