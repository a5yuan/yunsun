# YS-21 / YS-25 独立验收（Delta R3）

日期：2026-12-15
分支：`legion/delta-r16`（base `feat/yunsun-workspace`，worktree
`../boss-helper-delta`，主仓只读）
范围：只新增独立验收测试与证据；不改业务代码。

## 隔离环境

```text
D:/tmp/bh-delta-r16-ys21-accept-<随机>   → BOSS_DATA_DIR / BOSS_APPDATA_DIR
D:/tmp/bh-delta-r16-ys25-accept-<随机>   → BOSS_DATA_DIR / BOSS_APPDATA_DIR
D:/tmp/bh-delta-r16-ys21-mig-<随机>      → BOSS_DATA_DIR / BOSS_APPDATA_DIR
```

全程离线：模型网关与 discovery runner 都是注入的记录型桩，不读真实密钥、
不联网、不调用真实模型、不触碰真实用户数据。

## YS-21：`tests/test_ys21_acceptance.py`

只经 HTTP 路由与注入网关断言外部行为，不依赖 `ChatService` 内部字段
（对话 7 条 + 迁移 3 条，共 10 条全过）。

| 验收项 | 判定 | 用例 |
|---|---|---|
| 两个假岗位，仅所选岗位允许字段进 preview 请求 | 通过 | `test_preview_request_only_carries_selected_job_fields`：选中 `job-a`；`job-b` 标题 / JD / 公司、旧 occurrence 内容、旧 goal 版本硬条件、简历路径、电话 / 邮箱 / 招聘者 / `security_id` / URL 均不出现在请求里；`payload.job` 无敏感键 |
| 取消 preview 后 goals / plans / receipts 行数不变 | 通过 | `test_cancel_preview_leaves_goals_plans_receipts_unchanged`：带活动计划的预览 `hardChange` / `stopsActivePlans` 为真；取消后五张业务表计数与计划状态不变；取消后的凭据确认被 409 拒绝且零写入 |
| 编辑后旧 previewId 失效 | 通过 | `test_edit_reissues_preview_and_rejects_old_preview`：编辑重签发不再调模型；持旧凭据确认 409 拒绝、零写入；新凭据确认升到 v3 且三处读取一致 |
| 双击 / 断线重放同 request 只升一版，三处读取一致 | 通过 | `test_double_click_and_replay_bump_once_and_three_views_agree`：并发两次确认 + 顺序重放均返回 `savedVersion=3`；`/api/goals`、`/api/goals/{id}/versions`、`/api/workspace/snapshot` 均为 v3；`goal_change_receipts=1`、`audit_events=1`、旧计划 `obsolete`、策略继承 `precise`；同 request 异内容 / 同 preview 换 request 均 409；旧 version 快照拉不回 v2 |
| 版本冲突 / 过期拒绝 | 通过 | `test_version_conflict_and_expired_preview_reject_without_writes`：过期 410 `PREVIEW_EXPIRED` 零写入；手动页先升版后确认 409 且带 `current_version=3`；旧版本无法再生成预览；`expectedVersion` 过期拒绝且零回执 |
| 通知丢失后重新加载三处一致 | 通过 | `test_notification_loss_then_reload_three_views_consistent`：订阅者抛错不回滚提交，三处读取均 v3 |
| 关闭对话后手动编辑与历史 / 回执照常可用 | 通过 | `test_closing_chat_keeps_manual_edit_history_and_receipts`：模型停用后预览 503 且不写入；手动编辑升 v4；历史 `[4,3,2,1]`；原 request 重放仍返回原 `savedVersion=3` 且不再升版 |

## YS-21 / 0017+0018 迁移：`tests/test_ys21_acceptance.py::MigrationAcceptanceTest`

| 验收项 | 判定 | 用例 |
|---|---|---|
| 全新库 `[1..5,8..18]` | 通过 | `test_fresh_database_applies_through_0018`：`applied` 与库内版本一致；`goal_change_receipts` / `goal_search_strategy` 存在；回执 `saved_version=base_version+1` 与策略白名单 CHECK 生效 |
| 旧库 `[1..16]` 追加 17/18 | 通过 | `test_old_database_appends_0017_0018_and_keeps_data`：`applied=[17,18]`、生成备份、旧目标与旧计划保留；重复 `prepare` 的 `applied=[]` |
| 失败备份恢复 | 通过 | `test_failed_post_commit_check_restores_backup`：注入提交后校验失败 → `state=restored` / `POST_COMMIT_CHECK_FAILED`；版本回退 `[1..16]`、新表消失、旧目标保留；重试后重新应用 17/18 |

## YS-25：`tests/test_ys25_acceptance.py`

只经 HTTP 路由与注入网关 / runner 断言外部行为。

| 验收项 | 判定 | 用例 |
|---|---|---|
| parse 前后 discovery 任务数 0、goals 行数不变 | 通过 | `test_parse_does_not_launch_discovery_or_write_goals`：runner 0 调用、goals / 任务表等计数不变；请求 `capability=parse`、仅带用户原话，不含 `resume_path`；原话不落库 |
| “25以上”进 unresolved，不猜单位 | 通过 | `test_salary_without_unit_enters_unresolved_without_guessing`：模型分别给 25000 / 25 都归一为 `min_monthly_cny=null` 且进入 `unresolved`；零写入、零检索 |
| 超时 / 超预算 `MANUAL_FALLBACK` | 通过 | `test_timeout_and_over_budget_return_manual_fallback`：超时与 `INSUFFICIENT`（402）都返回 `code=MANUAL_FALLBACK`、`fallback=true`、`preview_id=null`；零写入、零检索 |
| 只搜不存、只存不搜、取消无写 | 通过 | `test_only_search_only_save_and_cancel_stay_separate`：检索 runner 1 次且 goals 不增；保存目标不触发检索，同 `request_id` 重放返回原目标且不增行，同 id 异内容 409；取消预览只释放内存，再次取消 `cancelled=false`，计数不变 |
| 禁用解析入口不影响已存目标 | 通过 | `test_disabling_parse_does_not_affect_existing_goals`：状态 `enabled=false`；parse 返回 `MANUAL_FALLBACK` / `PARSE_DISABLED` 且不调模型；已存目标与版本历史照常可读、零写入 |

## 全量与关键回归

```text
.venv/Scripts/python.exe scripts/run_tests.py
→ 合计 1472 个用例（不含子进程模块），全绿
→ tests.test_update_api 单独子进程通过，进程退出码 0

20/22/28 关键用例 + 21/25 实现自测与独立验收：
test_ys20_workspace / test_ys20_home_ui / test_ys22_resume_expert /
test_ys28_strategy / test_ys28_strategy_ui / test_ys21_chat /
test_ys25_parse / test_ys21_acceptance / test_ys25_acceptance
→ Ran 104 tests，OK，全绿
```

## 口径差异与留待确认（不阻断行为验收）

1. **旧 previewId 错误码命名**：R3 验收单写的是 `PREVIEW_STALE`，实现与
   `docs/subsystems/chat.md` 均为 `PREVIEW_INVALID`（409，零写入）。
   YS-21 工单本身只要求“旧凭据无效”。独立验收按行为断言：409、`ok=false`、
   `code` 以 `PREVIEW_` 开头、零写入，不绑定具体后缀；前端 Echo R3 若按码分支，
   需 lead 统一口径（改文档或改实现，二选一）。
2. **对话取消无 HTTP 路由**：`ChatService.cancel` 已是公开服务行为，本验收经它
   验证“取消零写入且旧凭据不能确认”。当前 `server/routes_chat.py` 只暴露
   preview / confirm；若前端需要在服务端主动清凭据（而非仅丢弃本地状态），
   由 lead 决定是否补路由。
