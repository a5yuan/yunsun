# 子系统：工具注册与技能运行（tools / skills）

## 职责

- `src/tool_registry.py`：程序内固定注册的原子工具（首版 `goal.read` /
  `job.read`）、整组声明解析、权限交集、超时与输入输出校验。
- `src/skill_catalog.py`：技能目录元数据与按需加载的方法正文（含 SHA-256
  核对）；首版只有 `job.match` v1。
- `src/skill_runner.py`：`job.match` 的执行器，复用目标 / 岗位只读服务与
  YS-15 评估服务、YS-12 审计与全局暂停。
- `server/routes_skills.py`：`POST /api/skills/run`。

不负责：真实模型调用、计划编排与步骤顺序（YS-19）、平台动作、前端抽屉
（Echo R3）、新数据表。技能正文不能授予权限，也不能改变程序允许的工具与
目标范围（ADR-0020 决策 12、14）。

## 不变量

- **一次解析、整组拒绝**：`ToolRegistry.resolve` 先检查全部声明；任一
  未注册、重复、写权限或跨目标，整次抛错，不执行合法子集，处理函数调用数
  为 0。声明在本次调用里重复同样按 `DUPLICATE_TOOL` 拒绝。
- **重复注册不覆盖**：同名同版本第二次注册后该项整体不可用
  （`DUPLICATE_TOOL`），先注册的处理函数不保留，其他工具不受影响。
- **权限取交集**：`TaskScope.allowed_tools` 是任务 / 工作流允许集，
  `allow_write` 是用户授权；工具声明为写权限时必须显式放开。声明的
  `goalId` 与任务当前目标不一致即 `SCOPE_DENIED/cross_goal`。
- **启动不读方法正文**：`skill_catalog.list()` 只返回
  `{name,version,summary,requires,input,output}`；只有选中某个版本后
  `load_method` 才读对应文件并核对摘要。摘要按「统一换行后的 UTF-8 文本」
  计算，Windows/Unix 检出不会误报。
- **摘要不符即停用**：`METHOD_CHECKSUM` / `METHOD_MISSING` 只停用该技能，
  其他注册项可用。
- **只读工具**：首版 `goal.read` / `job.read` 均为 `read`；`job.read` 复用
  `LibraryService.detail`，没有本地快照的岗位返回 `NOT_FOUND`，不拿岗位头
  冒充快照。
- **输出可核对**：`score` 必须是 0–100 的整数（`bool` 不算整数）；
  `reasons[].evidence.field` 只能指向本次已读取的 `job.*` / `goal.*`，且
  `value` 必须与字段实际值一致；缺失硬条件进 `unknown`，不判满足。失败带
  `stage` / `path` / `traceId`。
- **单一写入口**：匹配结果只能经
  `EvaluationService.save(job_id, goal_id, goal_version, score, reasons)`
  写入；技能运行器不直接改库。保存前再查一次全局暂停，取消后丢弃结果。
- **审计不含正文**：`audit_events.action='skill.run'`，只记
  skill / version / goal / goalVersion / job / task / traceId / 结果分数 /
  耗时 / 错误码，不存方法正文、岗位原文或简历。
- **审计不可写即停**：每次运行先写 `started` 审计；写入失败抛
  `AUDIT_UNAVAILABLE`，不调用任何工具。收尾审计失败不覆盖原始错误，但写
  一条 warning 留痕（ADR-0008）。

## 状态

```text
请求 ──MISSING_INPUT──> 拒绝（无工具调用）
  │
  ├──SKILL_NOT_FOUND──> 拒绝
  │
  ├──AUDIT_UNAVAILABLE──> 拒绝（无工具调用）
  │
  ├──PAUSED──> 拒绝（无工具调用）
  │
  ├──resolve 全拒──> UNKNOWN_TOOL / DUPLICATE_TOOL / SCOPE_DENIED（无工具调用）
  │
  ├──goal.read / job.read──> NOT_FOUND / TOOL_TIMEOUT / TOOL_FAILED
  │
  ├──STALE_GOAL / GOAL_PAUSED──> 拒绝，不保存
  │
  ├──INVALID_OUTPUT──> 拒绝，不保存（stage/path/traceId）
  │
  └──EvaluationService.save──> 成功，写 started + ok 两条审计
```

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/skills/run` | 输入 `{skill,skillVersion,goalId,goalVersion,jobId,taskId}`；成功 `{ok:true, skill, skillVersion, goalId, goalVersion, jobId, taskId, score, reasons, unknown, evaluation, traceId, durationMs}` |

错误码：`MISSING_INPUT` / `INVALID_REQUEST` / `INVALID_FIELD`（400）、
`SKILL_NOT_FOUND` / `NOT_FOUND`（404）、`PAUSED` / `GOAL_PAUSED` /
`STALE_GOAL` / `DUPLICATE_TOOL`（409）、`SCOPE_DENIED`（403）、
`INVALID_OUTPUT`（422）、`METHOD_MISSING` / `METHOD_CHECKSUM` /
`AUDIT_UNAVAILABLE`（503）、`TOOL_TIMEOUT`（504）、`TOOL_FAILED` /
`TOOL_INVALID` / `SKILL_INVALID` / `INTERNAL`（500）。
`INVALID_TOOL_INPUT`（400）/ `INVALID_TOOL_OUTPUT`（500）在工具层。

## 依赖方向

```
routes_skills → skill_runner → skill_catalog → tool_registry
                            ↘ evaluation_service / approval_service
tool_registry（默认处理函数）→ goal_service / library_service（延迟导入）
```

`tool_registry` 不导入 `skill_catalog` / `skill_runner`，反过来可以。技能
目录不得依赖路由或前端。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/tool_registry.py` | 工具声明、注册表、声明解析、超时执行 |
| `src/skill_catalog.py` | 技能目录、方法正文加载与校验和 |
| `src/skill_runner.py` | `job.match` 执行、输出校验、审计、保存 |
| `prompts/skills/job.match.v1.md` | v1 匹配方法正文（不含密钥/简历） |
| `server/routes_skills.py` | `/api/skills/run` |
| `tests/test_ys18_tools.py` | 注册/越权/超时/输出/暂停/审计测试 |

## 已知陷阱

- `prompts/` 在 `.gitignore` 里；新增方法文件必须 `git add -f`，否则克隆后
  技能会以 `METHOD_MISSING` 停用。
- 校验和按换行归一后的文本计算；直接对原始字节算会在 `core.autocrlf`
  不同的机器上误报。
- 超时处理函数跑在守护线程里，迟到结果会被丢弃；不要在工具处理函数里写库
  或发起外部动作，否则超时无法真正取消。
- `job.read` 复用岗位库详情，岗位只有 `jobs` 头、没有 occurrence 时会
  `NOT_FOUND`；这是有意的，匹配依据必须来自真实快照。
- 首版匹配器是确定性本地规则，不调用模型；`prompts/skills/job.match.v1.md`
  是同一方法的文字规范，未来接模型时以该正文为准。

## 测试方式

```bash
python -m pytest tests/test_ys18_tools.py -q
```

测试全部离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录，使用假
岗位、假目标和计数处理函数，不联网、不发真实消息。
