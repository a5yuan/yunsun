# YS-19 独立验收 + 四单总检（Delta R3）

分支：`legion/delta-r13`（含 `legion/charlie-r13` 的 `ec7068d`）；隔离目录
`D:/tmp/bh-delta-r13-*`；全程离线，仅 FakeProvider，无真实模型/发送。

| 项 | 判定 | 依据 | 阻断 |
|---|---|---|---|
| 空闲 10 tick 零调用 | 通过 | `test_ten_idle_ticks_do_not_call_provider` | — |
| 同 eventId 重放不增任务/步数 | 通过 | `test_replayed_event_keeps_plan_task_and_step_counts` | — |
| 同目标两个待处理事件合并为一次生成 | **不通过** | `test_two_pending_events_for_same_goal_generate_once`：落 2 份 `goal_plans`，第二份把第一份置 `obsolete`；仅模型调用被网关缓存合并 | **是** |
| 环路/越权技能/候选不属目标整拒，SkillRunner 0 调用 | 通过 | `RejectionTest` 3 条（runner.calls==[]、计划/任务/评估均 0） | — |
| 版本变更后迟到结果不产生评估、计划 obsolete | 通过 | `test_stale_version_discards_late_result_without_evaluation` | — |
| 中断后恢复不重跑已完成步骤 | 通过 | `test_restart_does_not_rerun_completed_step` | — |
| 合法提案理由可解释，评估只经 EvaluationService.save | 通过 | `test_legal_plan_explains_recommendation_and_saves_via_service`、`test_no_direct_evaluation_write_when_service_save_is_blocked` | — |
| 迁移：全新 `[1..5,8..16]` | 通过 | `test_fresh_database_applies_1_to_16` | — |
| 迁移：旧库 `[1..13]` 追加 14/15/16 | 通过 | `test_legacy_database_appends_14_15_16_without_losing_goal` | — |
| 迁移失败备份恢复 | 通过 | `test_failed_post_commit_check_restores_version_13` | — |
| YS-16/17/18 关键用例复跑 | 通过 | `test_ys16_acceptance` + `test_ys17_acceptance` + `test_ys18_tools` 共 39 条 | — |
| `model_charges`/`preference_history` 无密钥/简历/提示词正文 | 通过 | `test_ledger_tables_store_no_key_resume_or_prompt_body` | — |
| YS-19 实现自测 + 独立验收 + 16/17/18 回归 | 通过 | 72 条，`OK (expected failures=1)`（即上表阻断用例） | 同合并项 |
| 全量 `scripts/run_tests.py` | **未跑完** | 基线（合并前）1318 条全绿/skip 124；合并后全量因到点中止 | 待复跑 |
| 主仓分支/工作树 | 通过 | 主仓 `feat/yunsun-workspace`，仅 `?? docs/promotion/`，未切分支 | — |

结论：**待修清单**（1 项阻断）。

1. 同目标两个待处理事件未真正合并：并发 `on_event(e1)` 生成未返回时投递 `e2`，
   最终生成 2 份计划而非 1 份。`tests/test_ys19_acceptance.py` 中该用例暂标
   `expectedFailure`，修复后会变为 unexpected success，届时去掉标记。
2. 合并后的全量测试未跑完，需复跑 `.venv/Scripts/python.exe scripts/run_tests.py`。
