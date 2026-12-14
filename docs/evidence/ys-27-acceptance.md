# YS-27-A 独立验收（黑盒）

日期：2026-12-14
分支：`legion/delta-r10`（base `feat/yunsun-workspace`，merge `legion/charlie-r10`）
范围：只新增黑盒验收测试与证据；不改业务代码。

## 隔离环境

```text
D:/tmp/bh-delta-ys27-accept-<随机>/data       → BOSS_DATA_DIR
D:/tmp/bh-delta-ys27-accept-<随机>/appdata    → BOSS_APPDATA_DIR
```

测试内所有岗位、复核、占用和邮件配置都是假数据；没有读取真实 `%APPDATA%`
的凭据、配置或用户岗位，也没有连接浏览器。

## 自动化验收

### 批量工作台 HTTP 黑盒

`tests/test_ys27_acceptance.py` 只通过 `TestClient` 调 HTTP，不直接调用
`WorkbenchService`：

```text
100 个岗位：10 个 submitted=1、5 个 application_claims.state='unknown'、85 个干净
POST /api/workbench/batches {"request_id":"b100","action":"enqueue","job_ids":[...100]}
→ done=85, skipped=15, failed=0；100 条明细都有 reason
10 个已投：skipped / ALREADY_SUBMITTED
5 个待核实：skipped / NEEDS_VERIFICATION
85 个干净：done / ENQUEUED
同 request_id 同内容重放：replayed=true，workbench_items 仍 100，批次头仍 1
同一集合换提交顺序：仍 replayed=true，不误报 REQUEST_CONFLICT
同 request_id 换一个 job_id：409 REQUEST_CONFLICT，原 100 条不变
未知岗位：failed / NOT_FOUND（明细落库，回放仍可见）
pending 占用：skipped / CLAIM_PENDING
```

`prepare` 只写 `drafted=1`、`submitted=0`；随后 `enqueue` 同一岗位仍
`submitted=0`。整条链路对 `smtplib.SMTP` / `SMTP_SSL` /
`src.email.sender.send_mail` / `server.app.send_mail` /
`EvaluationService.claim` 零调用，`submitted` 与 `application_claims`
数量不变。

输入边界也做了黑盒断言：重复 ID、空 ID 列表、非法 action、空
`request_id`、超长 `request_id` 都返回 400 且不写批次/明细。

### 迁移

`tests/test_ys27_migrations.py`：

```text
全新库：applied [1,2,3,4,5,8,9,10,11,12,13]；三张新表存在
旧库 [1..5,8..12]：追加 0013 后 applied [13]，旧岗位数据保留
重复 prepare：applied []，schema_migrations.version=13 仍只有一行
```

`workbench_items` 不建 `jobs` 外键是已决口径：未知岗位要能以
`failed/NOT_FOUND` 落库回放，且 YS-09 重新 stage 删除 `jobs` 时不能阻断
切换或级联抹掉审计明细。验收按这个行为断言，不按工单草图里的外键写法
绑定实现。

### 回归

```text
python -m pytest tests/test_ys27_acceptance.py tests/test_ys27_migrations.py \
  tests/test_ys27_workbench.py -q
# 23 passed

python -m pytest tests/test_ys14_shell_ui.py tests/test_ys23_discovery_ui.py \
  tests/test_ys24_library_ui.py tests/test_ys26_ui_detail.py -q
# 38 passed, 4 skipped（截图用例默认 skip）

python scripts/run_tests.py
# Ran 1217 tests ... OK (skipped=9)
# node --test 158 个 JS 用例通过
# tests.test_update_api 子进程 OK
```

再把当前 `feat/yunsun-workspace`（含 Echo R11 工作台 UI）放进临时
worktree，并拷入本单两条验收测试后做集成回归：

```text
python -m pytest tests/test_ys27_acceptance.py tests/test_ys27_migrations.py \
  tests/test_ys27_workbench.py tests/test_ys27_workbench_ui.py -q
# 31 passed

python scripts/run_tests.py
# Ran 1226 tests ... OK (skipped=9)
# node --test 158 个 JS 用例通过
```

## 四张证据图重拍

四条命令都使用以下隔离目录，均退出码 0：

```bash
BOSS_DATA_DIR=D:/tmp/bh-delta-ys27-shots/data
BOSS_APPDATA_DIR=D:/tmp/bh-delta-ys27-shots/appdata
```

| 工单 | 命令 | 结果 | 图面结论 |
|---|---|---|---|
| YS-14 | `YS14_CAPTURE=1 python -m pytest tests/test_ys14_shell_ui.py -q -k capture_screenshots` | 1 passed | 3 张均正常：关闭三选、保存进度、收尾超时文案完整，无重叠/截断 |
| YS-23 | `YS23_SHOTS=1 python -m pytest tests/test_ys23_discovery_ui.py -q -k screenshot` | 1 passed | 正常：两入口、来源成功/失败卡、不支持/未声明能力提示齐全 |
| YS-24 | `YS24_SHOTS=1 python -m pytest tests/test_ys24_library_ui.py -q -k screenshot` | 1 passed | **仍瑕疵（证据图）**：状态下拉选中「已投递」，列表同时出现「草稿」「待核实」；原因是截图桩 `libraryApi.jobs` 固定返回 3 行、不按 `status` 过滤。产品侧筛选由后端完成，后端 HTTP 用例另测；本次不修 UI/不改 Echo 测试 |
| YS-26 | `YS26_SHOTS=1 python -m pytest tests/test_ys26_ui_detail.py -q -k screenshot` | 1 passed | 正常：列表 + 详情字段、匹配依据、投递状态、职位描述可见；固定 1180×760 视口下详情抽屉底部需滚动，不是数据错误 |

截图是组件级 Playwright（非 WebView2），数据全部是桩；本次只核验重拍命令
和既有瑕疵是否复现，不把截图当成真实桌面端联调证据。

## 结论

- 批量工作台服务、路由、迁移和五桶看板通过独立黑盒验收；未发现阻断
  API/数据问题。
- 唯一未消除的是 YS-24 证据图的桩数据筛选不一致，属截图夹具问题，
  不影响后端筛选行为，也不在本次允许修改范围（只动
  `tests/test_ys27_*`、证据与工单记录）。
- 前端多选/确认冻结/结果汇总、真实邮件或站内投递、权威复核迁移仍按
  YS-27 工单 GAP 留给后续切片。
