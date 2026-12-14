# 子系统：多平台岗位检索（discovery）

## 职责

协调一次「找新岗位」的多个来源：按条件快照逐来源启动独立任务、维护来源
状态、隔离失败、重试与取消，并按 `search_id` 返回本次检索的来源结果。

本切片（YS-23-A）**不启动浏览器、不做模型筛选、不做前端**。生产默认 runner
对未接通的来源一律返回 `manual_required`，提示用户走原有手动路线。

## 不变量

- `search_id` 进程内单调递增；一次检索的 `results` 只包含该 `search_id`
  各来源的输出，绝不拿全库或别的检索结果冒充。
- 每个来源一条独立任务，状态机固定为
  `queued → running → ok | failed | login_required | manual_required | cancelled`。
  一个来源失败 / 未登录 / 被占用，不改变其他来源的状态与结果。
- `manual_required` 是手动路线提示，不是失败；无 `query` 时不调用 runner。
- 来源不支持的硬条件逐项写进 `unsupported`，不静默丢弃；来源仍按支持的
  条件继续。
- `retry` 只重试 `failed` / `login_required` 的来源；成功、手动路线、已取消
  的来源不动。
- `cancel(search_id, platform=None)` 只作用于本次检索；传 `platform` 时只停
  该来源。取消状态立即生效，平台占用等 runner 真正退出后才释放。
- 平台占用复用 `src/occupancy.py`：同平台冲突只让该来源失败
  （`PLATFORM_OCCUPIED`），跨平台互不影响。
- 生产默认 runner 不启动浏览器；本切片所有未接通来源返回
  `manual_required`，并注明原因。

## 依赖方向

```
server/routes_discovery.py → src/discovery_service.py
src/discovery_service.py   → src/adapters（能力声明）、src/occupancy.py
src/discovery_service.py   → server.tracer（只在异常分支函数内延迟 import）
```

`src/` 不在模块顶层 import `server.*`。新增真实 runner 时，允许在函数内
包装 `src/collector.py` 的采集入口，但必须遵守平台占用登记。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/discovery_service.py` | 检索会话表、来源状态机、runner 契约、条件校验 |
| `server/routes_discovery.py` | `POST/GET /api/discovery/search*` 四个路由 |
| `server/app.py` | 只 include 路由，不写业务逻辑 |
| `tests/test_ys23_discovery.py` | 故障隔离 / 重试 / search_id 隔离 / 取消 / 占用 / unsupported |
| `docs/evidence/ys-23-discovery.md` | 桩 runner 与路由 curl 证据 |

## runner 契约

```python
def runner(task: dict) -> dict:
    # task: search_id / platform / task_id / conditions / cancel(threading.Event)
    return {
        "status": "ok" | "failed" | "login_required" | "manual_required",
        "results": [dict, ...],   # 仅本次来源的岗位
        "file": "jobs_xxx.json",  # 可选
        "message": "...", "error": "...", "code": "...",
    }
```

长任务必须轮询 `task["cancel"]`；服务在 runner 返回后按取消标志把状态
锁定为 `cancelled`，不把迟到结果写回。

## 已知陷阱

- **先释放占用，再写终态**：否则 `retry` 会撞上上一轮自己还没释放的占用，
  被误报 `PLATFORM_OCCUPIED`。
- **取消不立即释放占用**：真实 runner 可能还在使用浏览器；占用在 runner
  退出后才释放，旧任务的迟到释放按 `task_id` 校验，不会删掉新持有者。
- **无 query 不调 runner**：手动路线不能自动发起搜索；否则会把「用户还没
  选好结果」变成一次真实采集。
- **unsupported 不是拒绝**：它只说明该条件在该来源不生效，来源仍按支持的
  部分检索；前端必须显示这些条件未生效。

## 测试方式

```bash
.venv/Scripts/python.exe scripts/run_tests.py -v tests.test_ys23_discovery
```

全部离线：runner 用计数桩注入，不启动浏览器、不发网络请求。
