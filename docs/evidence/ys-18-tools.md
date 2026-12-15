# YS-18 证据：工具注册与首个岗位匹配技能

日期：2026-12-15 · 分支：`legion/charlie-r12` · 基线：`feat/yunsun-workspace`

全部验证离线：`BOSS_DATA_DIR` / `BOSS_APPDATA_DIR` 指向临时目录，使用假目标
（`杭州` / `本科`）与假岗位（`示例科技`），不联网、不调用模型、不发平台动作。

## 1. 回归测试

```bash
python -m pytest tests/test_ys18_tools.py -q
# 26 passed (P2 返工后)

python -m pytest tests/test_ys18_tools.py tests/test_ys15_evaluations.py \
  tests/test_ys12_approvals.py tests/test_session.py -q
# 64 passed (P2 返工后)
```

覆盖（`tests/test_ys18_tools.py`）：

| 验收点 | 测试 |
|---|---|
| 启动 / 列目录时方法正文读取 0 次 | `SkillCatalogTest.test_list_reads_no_method_body_and_exposes_metadata_only` |
| 首次匹配只读选中版本 | `SkillRunnerTest.test_run_reads_only_selected_method_and_saves_evaluation`（断言读取列表只有 `job.match.v1.md`） |
| 摘要不符 / 文件缺失停用技能 | `test_load_method_checksum_mismatch_disables_skill` / `test_load_method_missing_file_disables_skill` |
| 缺失岗位标识 | `test_missing_job_id_returns_missing_input_without_tool_calls` |
| 非法分数 / 非整数分数 | `test_invalid_score_is_rejected_with_stage_and_path` / `test_non_integer_score_is_rejected` |
| 虚构依据 / 依据值不符 | `test_fabricated_evidence_is_rejected` / `test_mismatched_evidence_value_is_rejected` |
| 未知工具、写权限：处理函数 0 调用 | `test_unknown_tool_rejects_whole_call_before_handlers` / `test_write_permission_rejects_whole_call_before_handlers` |
| 跨目标声明被拒 | `test_cross_goal_declaration_is_scope_denied` |
| 重复注册不覆盖、该项不可用 | `test_duplicate_registration_disables_item_without_overwrite` |
| 超时丢弃迟到结果、异常不泄露路径 | `test_timeout_discards_late_result` / `test_handler_exception_does_not_leak_paths` |
| 两步之间暂停，后一步不启动 | `test_pause_between_steps_blocks_second_run`（暂停后工具调用次数不变、评估不覆盖） |
| 审计可还原且不含正文 | `test_audit_records_restorable_event_without_method_text` |
| 审计不可写即停止调用 | `test_audit_unwritable_stops_before_tool_calls`（工具调用 0 次） |
| HTTP 契约 | `test_route_returns_result_and_error_contract` |

## 2. 成功运行样例（服务层 `SkillRunner.run`）

假目标：`city=杭州`、`query=Python 后端`、`hard_conditions={"degree":"本科"}`；
假岗位：`location=杭州·西湖区`、`degree=本科`、`title=Python 后端工程师`。

```json
{
  "skill": "job.match",
  "skillVersion": 1,
  "goalId": "goal-a45d6b1456284cbe",
  "goalVersion": 1,
  "jobId": "job-demo-0001",
  "taskId": "task-demo-01",
  "score": 90,
  "reasons": [
    {"text": "目标城市 杭州 与岗位地点一致",
     "evidence": {"field": "job.location", "value": "杭州·西湖区"},
     "matched": true, "kind": "match"},
    {"text": "硬条件 degree 符合",
     "evidence": {"field": "job.degree", "value": "本科"},
     "matched": true, "kind": "match"},
    {"text": "岗位标题包含目标关键词 Python",
     "evidence": {"field": "job.title", "value": "Python 后端工程师"},
     "matched": true, "kind": "match"}
  ],
  "unknown": [],
  "evaluation": {
    "id": "eval-b52c63ce87004e0f",
    "job_id": "job-demo-0001",
    "goal_id": "goal-a45d6b1456284cbe",
    "goal_version": 1,
    "score": 90,
    "reasons": [
      {"text": "目标城市 杭州 与岗位地点一致",
       "evidence": {"field": "job.location", "value": "杭州·西湖区"},
       "matched": true, "kind": "match"},
      {"text": "硬条件 degree 符合",
       "evidence": {"field": "job.degree", "value": "本科"},
       "matched": true, "kind": "match"},
      {"text": "岗位标题包含目标关键词 Python",
       "evidence": {"field": "job.title", "value": "Python 后端工程师"},
       "matched": true, "kind": "match"}
    ],
    "evaluated_at": 1797297749
  },
  "traceId": "a69a8f19be97",
  "durationMs": 105
}
```

不符合 / 资料不足样例（岗位地点 `北京·朝阳区`、学位 `硕士` 或缺失）：

```json
{"reasons": [
  {"text": "目标城市 杭州 与岗位地点 北京·朝阳区 不一致",
   "evidence": {"field": "job.location", "value": "北京·朝阳区"},
   "matched": false, "kind": "mismatch"},
  {"text": "岗位缺少 degree，无法核对硬条件 degree",
   "evidence": {"field": "goal.hard_conditions", "value": {"degree": "本科"}},
   "matched": null, "kind": "insufficient"}
]}
```

P2 返工（2026-12-15）：`match_goal_job` 每条理由带 `matched`（符合 true /
不符合 false / 资料不足 null）与 `kind`（`match`/`mismatch`/`insufficient`）；
`SkillRunner` 原样交给 `EvaluationService.save`，评估 JSON 保留这些字段；
`_validate_output` 校验 `kind` 取值与 `matched` 类型（未提供时兼容旧 matcher）。

## 3. 审计样例（`audit_events`，`action='skill.run'`）

```json
{"at":1797297749,"actor":"assistant","action":"skill.run","subject":"job.match@1","decision":"started","detail_json":"{\"traceId\":\"a69a8f19be97\",\"skill\":\"job.match\",\"skillVersion\":1,\"goalId\":\"goal-a45d6b1456284cbe\",\"goalVersion\":1,\"jobId\":\"job-demo-0001\",\"taskId\":\"task-demo-01\",\"durationMs\":0}"}
{"at":1797297749,"actor":"assistant","action":"skill.run","subject":"job.match@1","decision":"ok","detail_json":"{\"traceId\":\"a69a8f19be97\",\"skill\":\"job.match\",\"skillVersion\":1,\"goalId\":\"goal-a45d6b1456284cbe\",\"goalVersion\":1,\"jobId\":\"job-demo-0001\",\"taskId\":\"task-demo-01\",\"durationMs\":105,\"result\":{\"score\":90}}"}
```

审计可还原一次调用：技能 / 版本 / 目标 / 目标版本 / 岗位 / 任务 / 分数 /
耗时 / traceId；`detail_json` 不含方法正文、岗位原文或简历。

## 4. HTTP 契约样例（`TestClient`，等价于 `curl -X POST /api/skills/run`）

```text
POST /api/skills/run
{"skill":"job.match","skillVersion":1,"goalId":"goal-...","goalVersion":1,
 "jobId":"job-demo-0001","taskId":"task-demo-01"}

200 {"ok": true, "score": 70, "traceId": "e8c8c4dbe861"}
```

错误样例：

```text
缺少 jobId
400 {"ok":false,"error":"缺少技能调用所需的标识","code":"MISSING_INPUT",
     "fields":["job_id"],"traceId":"05725eee2bab"}

matcher 返回 score=120
422 {"code":"INVALID_OUTPUT","stage":"job.match","path":"/score",
     "traceId":"e3b3a6e0f8dd"}

理由引用不存在的 job.salary
422 {"code":"INVALID_OUTPUT","stage":"job.match",
     "path":"/reasons/0/evidence/field","traceId":"ebb0024f205c"}
```

## 5. 未做（边界内）

- 真实模型调用；首版 `job.match` 是确定性本地规则，方法正文是同一套步骤的
  文字规范。
- 工作流编排 / 步骤顺序（YS-19 计划）、真实平台动作、前端抽屉（Echo R3）。
- 新数据表：无；评估仍由 YS-15 `EvaluationService.save` 单写。
