# YS-22 验收证据：按需简历分析专家

- 日期：2026-12-15
- 分支：`legion/delta-r14`（基线 `feat/yunsun-workspace`）
- 隔离：每条用例新建临时 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`，配置、数据库、
  简历均为假数据；没有读取真实 `%APPDATA%`、真实简历或真实模型。

## 自动化证据

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe \
  scripts/run_tests.py tests.test_ys22_resume_expert -v
```

结果：`12 tests passed`。

相关网关回归：

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe \
  scripts/run_tests.py tests.test_ys22_resume_expert tests.test_ys16_gateway tests.test_ys16_acceptance -v
```

结果：`39 tests passed`。

全量回归：

```bash
D:/桌面/AI项目/boss-helper/.venv/Scripts/python.exe scripts/run_tests.py
```

结果：`1380 tests OK`（138 skipped、1 expected failure），另 158 个 JS 用例通过。

| 验收点 | 测试行为 | 结果 |
|---|---|---|
| 默认关闭 | 缺省/关闭配置时 `status.enabled=false`，分析返回 `PILOT_DISABLED` | 通过 |
| 简单请求零调用 | 仅一项要求时返回 `NOT_COMPLEX`，provider calls 与 `model_charges` 均为空 | 通过 |
| 未授权零调用 | `authorized=false` 返回 `UNAUTHORIZED`，零调用、零账本行 | 通过 |
| 目标版本 | 过期 `goalVersion` 返回 `GOAL_VERSION_MISMATCH`，零调用 | 通过 |
| 简历版本 | 所选路径与目标绑定路径不同返回 `RESUME_MISMATCH`，零调用 | 通过 |
| 投影 | 模型实际载荷仅含 `q*` / `s*` 与短句；姓名、邮箱、路径、其他目标、历史、投递均不出现 | 通过 |
| 未知字段 | 简历投影加入未知字段时整笔拒绝，零调用 | 通过 |
| 虚构编号 | 返回证据 `s99` 时整份结果被拒为 `INVALID_OUTPUT` | 通过 |
| 工具指令 | 修改建议含工具调用指令时被拒为 `INVALID_OUTPUT` | 通过 |
| 日志无原文 | 捕获审计事件序列化后不含姓名、邮箱、经历正文、路径或其他目标 | 通过 |
| 费用账本 | 两次成功调用产生两行 `settled`，每行 `actual=60`，未命中网关缓存 | 通过 |
| HTTP 路由 | `status`、成功分析和未授权错误均遵守 `{ok, ...}` 契约 | 通过 |

## 模拟数据

- 目标：`后端测试工程师`，绑定临时 `resume.md`，无真实用户信息。
- 岗位：`job-1` / `测试工程师`。
- 简历片段：`接口测试`、`编写接口测试用例`、`维护自动化回归脚本`。
- 敏感干扰项：`张三`、`zhangsan@example.com`、临时文件路径、其他目标标题、
  历史对话标记、旧投递记录。
- 模型：`FakeProvider("mockA", "m1")`；输入单价 0，输出单价 1000 微元 / 1k，
  `usage.outputUnits=60`，实测单次费用 60 微元。

## 逐例结果

| 用例 | 供应商调用 | `model_charges` | 结果 |
|---|---:|---|---|
| 默认关闭 | 0 | 无 | 拒绝并提示使用普通分析 |
| 一项要求的简单请求 | 0 | 无 | `NOT_COMPLEX` |
| 未授权 | 0 | 无 | `UNAUTHORIZED` |
| 目标版本过期 | 0 | 无 | `GOAL_VERSION_MISMATCH` |
| 简历路径错配 | 0 | 无 | `RESUME_MISMATCH` |
| 虚构证据编号 | 1 | `settled` / 60 微元 | `INVALID_OUTPUT`，结果丢弃 |
| 合法分析 | 1 | `settled` / 60 微元 | 返回匹配、缺口与建议 |
| 合法分析重放为新请求 | 1 | `settled` / 60 微元 | 再次调用，未缓存专家正文 |

## 手动验证步骤

1. 将 `BOSS_DATA_DIR`、`BOSS_APPDATA_DIR` 指向临时目录，启动服务。
2. 不写试点配置：`GET /api/experts/resume/status` 应返回 `enabled: false`；
   `POST /api/experts/resume/analyze` 返回 `PILOT_DISABLED`。
3. 在临时 `config.yaml` 写 `experts.resume.enabled: true`，用假目标、假岗位和
   假简历片段调用分析接口；响应应含 `matches / gaps / suggestions / usage`。
4. 删除授权字段重试：响应 `UNAUTHORIZED`，数据库 `model_charges` 无新增行。
5. 让模拟模型返回不存在的证据编号：响应 `INVALID_OUTPUT`，日志只出现请求编号、
   条数、费用和错误码，不出现简历短句。

## 边界与未验证项

- 未接真实模型或真实简历；本证据只证明流程、限权和记账行为。
- 未实现前端深入分析面板、取消交互与质量/成本对照实验。
- 未证明正确证据率、缺口召回率或成本收益；因此试点保持默认关闭。
