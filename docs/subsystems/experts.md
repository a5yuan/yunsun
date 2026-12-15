# 子系统：按需简历分析专家

`ResumeExpert` 是主控按次调用的分析方法，不是常驻服务。它没有调度器、工具权限、
长期记忆或写回能力；试点默认关闭。改动门控、投影、模型调用或 `/api/experts/resume/*`
之前先读本文件与 `docs/tickets/YS-22.md`。

## 职责

- 校验用户是否明确请求深入对照、是否确认数据去向和额外费用，以及目标版本、
  岗位归属和所选简历路径。
- 将岗位要求和简历片段投影成临时编号 `q*` / `s*`，只保留脱敏短句。
- 经 `ModelGateway.invoke(capability="resume_expert")` 最多发起一次业务调用，
  复用 `model_charges` 的预算预占、结算和 UTC 时间口径。
- 校验模型返回是否覆盖全部需求、证据编号是否存在、是否夹带越权字段或工具指令。

**不负责**：路由岗位、改写简历、写记忆、提交申请、前端面板、普通主控分析。

## 默认关闭

只有 `config.yaml` 中以下字段显式为布尔 `true` 才开启：

```yaml
experts:
  resume:
    enabled: true
```

`ai.experts.resume.enabled` 作为兼容位置同样识别；缺失、`false`、字符串 `"true"`
都按关闭处理。配置不存在时也关闭，不需要也不能由模型自行开启。

`GET /api/experts/resume/status` 返回
`{"ok": true, "enabled": false, "capability": "resume_expert"}`；默认值必须是
`enabled: false`。

## 门控与顺序

`POST /api/experts/resume/analyze` 在投影前依次检查：

1. 试点开启。
2. `explicitRequest` 为 `true`；查看推荐、问单项技能、改城市等简单请求走普通分析。
3. `authorized` 为 `true`；未确认数据去向和额外费用不发送。
4. `goalId`、`goalVersion`、`jobId`、`resumeVersion`、`resumePath` 合法。
5. 目标存在、未暂停且版本等于 `goalVersion`；岗位存在且不属于别的目标。
6. 若目标绑定了简历，所选 `resumePath` 必须指向同一份文件，选错版本直接拒绝。
7. 至少两项不同要求，且至少两段技能以外的职责/成果经历需要交叉比对。

任一失败都以 `{ok: false, code, error}` 返回，并在调用网关前结束。简单请求和未授权
请求的供应商调用次数必须为零。

请求支持 camelCase 和对应 snake_case 字段：

```json
{
  "requestId": "req-1",
  "explicitRequest": true,
  "authorized": true,
  "goalId": "g1",
  "goalVersion": 3,
  "jobId": "job-1",
  "resumeVersion": "cv-1",
  "resumePath": "C:/Users/demo/resume.md",
  "resume": {
    "name": "张三",
    "email": "zhangsan@example.com",
    "skills": ["接口测试"],
    "responsibilities": ["编写接口测试用例", "维护回归脚本"]
  },
  "requirements": ["需要接口测试", "需要性能测试"]
}
```

也允许直接传 `segments: [{"kind": "responsibility", "text": "..."}]`。`kind` 缺省
按经历处理；`skill` 不计入“两段经历”的门槛。

## 投影与脱敏

专家实际看到的结构只有：

```json
{
  "requirements": [{"id": "q1", "text": "..."}, {"id": "q2", "text": "..."}],
  "segments": [{"id": "s1", "text": "..."}, {"id": "s2", "text": "..."}]
}
```

- 需求只允许 `id` / `text`；经历只允许 `id` / `kind` / `text`；简历对象只允许
  技能、职责、成果短句。未知字段整笔拒绝，不悄悄传给模型。
- `name`、邮箱、电话、联系方式、微信号、地址、URL 和原文件路径会被剔除；
  姓名、联系方式等已知敏感字段中的字面量也会从允许短句里清除。
- 提到“其他目标 / 另一个目标 / 另一目标”的整句会被移除；顶层
  `otherGoals`、`history`、`applications` 可被接收但不进入投影，其中的字面量同样
  从允许短句清除。
- 每次调用都重新生成 `q1...` / `s1...`，不沿用调用方原编号；映射只活在本轮
  内存中，`finally` 释放。服务不缓存正文、不写记忆、不持久化映射，网关也以
  `cache_limit=0` 构造，避免缓存专家输出。

## 模型调用与输出

调用固定使用：

```text
capability = resume_expert
promptVersion = ys22-resume-expert-1
resumeVersion = 用户选择并已校验的版本标识
maxOutput = 1200
```

授权路由、供应商能力、额度、预留和结算全部由 `ModelGateway` 决定。一次业务调用
即使网关按既有策略尝试备用路由，也共享同一个 `requestId` 的成本记录。

返回必须恰为 `matches / gaps / suggestions`：

```json
{
  "matches": [{"requirement": "q1", "evidence": ["s1"]}],
  "gaps": ["q2"],
  "suggestions": [{"requirement": "q2", "text": "如有压测经历，可补充指标"}]
}
```

- 每项要求必须且只能在 `matches[].requirement` 或 `gaps[]` 中覆盖一次。
- `evidence` 至少一项，编号必须来自本轮 `s*`，重复或不存在的编号返回
  `INVALID_OUTPUT`。
- 返回未知顶层字段、未知项字段、虚构编号或工具指令时，整份专家结果丢弃并返回
  `INVALID_OUTPUT`；已发生费用仍由账本结算。
- 供应商返回非 `settled` 时返回 `MODEL_UNKNOWN`，不采用结果，也不自动重试。

## 审计与失败

审计只写 `requestId`、`goalId`、`jobId`、要求/片段条数、状态、金额和错误码，
不写简历正文、需求正文、要求文本、姓名、联系方式或路径。

常见错误码：

| code | 含义 |
|---|---|
| `PILOT_DISABLED` | 试点未开启 |
| `NOT_EXPLICIT` / `NOT_COMPLEX` | 简单请求，不满足深入对照条件 |
| `UNAUTHORIZED` | 未确认授权，预算或路由也未放行 |
| `GOAL_NOT_FOUND` / `GOAL_PAUSED` | 目标不存在或暂停 |
| `GOAL_VERSION_MISMATCH` | 目标版本已变化 |
| `JOB_NOT_FOUND` / `JOB_GOAL_MISMATCH` | 岗位不存在或不属于当前目标 |
| `RESUME_MISMATCH` | 选取的简历不是目标绑定的版本 |
| `INVALID_FIELD` / `INVALID_REQUEST` | 字段、未知投影字段或请求体不合法 |
| `INVALID_OUTPUT` | 专家返回越权、虚构编号、漏项或工具指令 |
| `MODEL_UNKNOWN` | 供应商结果未知，费用仍按账本处理 |

超限、超时或证据越界时，调用方丢弃专家结果并保留已有普通分析；不能自动再追加一次
付费调用。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/resume_expert_service.py` | 门控、脱敏投影、输出校验、审计与网关调用 |
| `server/routes_experts.py` | 状态与分析 HTTP 入口 |
| `server/app.py` | 挂载 `/api/experts/resume/*` |
| `tests/test_ys22_resume_expert.py` | 门控、投影、虚构编号、日志与账本测试 |
| `docs/evidence/ys-22-resume-expert.md` | 离线验收证据 |

## 测试方式

全部使用临时 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`、假简历和 `FakeProvider`：

```bash
python scripts/run_tests.py tests.test_ys22_resume_expert -v
```

测试必须至少核对：试点默认关闭；简单/未授权/版本过期/简历错配时调用和账本均为零；
投影不含姓名、联系方式、路径、其他目标、历史和投递记录；虚构证据编号被拒；审计无
原文；成功调用写入 `model_charges`；路由错误沿用统一响应结构。

真实模型、真实简历、质量和成本对照、前端面板不在本切片内；模拟流程通过不等于证明
效果提升，因此默认关闭状态不改为开启。
