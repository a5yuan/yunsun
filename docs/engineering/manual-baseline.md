# YS-02 手动流程与平台并行基线（离线）

2026-12-14 · 版本 0.4.0 · 分支 `feat/yunsun-workspace`（HEAD `5f09ba2`）

本文件记录 [YS-02](../tickets/YS-02.md) 的离线回归基线。基线只钉住**现有可观察行为**，不改产品行为；用于区分「已具备」与「待修偏差」，并给 [YS-05](../tickets/YS-05.md)、[YS-06](../tickets/YS-06.md) 留可重复执行的对照。

## 覆盖范围

| 场景 | 可观察证据 | 用例 |
|---|---|---|
| 手动采集 + 双平台并行 | `POST /api/start` 返回的 `task_id`；`/api/status` 的 `state` / `progress`；暂停只影响目标任务 | `test_two_platforms_keep_progress_and_pause_isolated` |
| 参数按平台隔离、重开标签可回读 | `/api/start-params?platform=…` 与 `config.yaml` 的 `start_params.boss` / `.xhs` 互不覆盖 | 同上 |
| 复核页加入候选并备注 | `/api/results?platform=boss` 的 `jobs`；`/api/tracking` 以 `encrypt_job_id` 为键返回 `shortlisted` + `note` | `test_candidate_note_survives_runtime_reload_and_results_are_platform_scoped` |
| 刷新后状态不丢 | 清空进程内 runtime 缓存后重新读取，`tracking.json` 仍在 | 同上 |
| 投递状态映射 | `new / shortlisted / skipped / applied` 原样回读；非法状态返回 `{ok:false}` 且不改旧记录 | `test_tracking_status_mapping_and_invalid_status` |
| 草稿不混入送达 | `drafted` 事件只增加 `drafted`，`submitted` 不变；再注入 `submitted` 作正对照 | `test_drafted_does_not_count_as_submitted` |
| CLI 手动参数 | `main()` 调 `run_collection` 时 `keyword_search=False`、`query=""`、不传 `site`；产物能被复核接口读到 | `test_main_maps_manual_flags_and_artifact_is_reviewable` |

明确**未覆盖、也不写成成功断言**的偏差：

- CLI 没有复核子命令；手动模式只读当前页可见岗位。这是 YS-02 已记录的现状，不是待验收能力。
- 「独立填充先启动」时与采集的反向互斥缺口归 YS-05，本基线不把它当成功用例。
- `TaskTabs.vue` 的打开集合、WebView2 缓存和实际桌面渲染没有在自动化里跑；本基线验证的是标签所依赖的后端契约（参数分段、按 `task_id` 取状态、暂停隔离）。真实桌面效果仍按 [`desktop-ui-verification.md`](desktop-ui-verification.md) 手工验证。

## 隔离与测试替身

用例在 `tests/test_manual_baseline.py`，全部离线：

1. **导入应用前**设置 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`；测试模块顶层先指向仓库内临时目录，再 import `server.app`、`src.config` 和 `main`。
2. 每个用例再拿到独立子目录，并 patch `src.config.CONFIG_PATH`；结束删除。临时根为 `tests/.manual-baseline-tmp/run-<pid>-*`，模块结束时由 `tearDownModule` 与 `atexit` 双重清理。
3. 清空继承自开发机的 `BOSS_AI_*` / `BOSS_SMTP_*` 环境变量；断言隔离目录里没有 `secrets.dat`。
4. 以下出口全部替换为「调用即失败」的守卫：`requests.post/get/request`、`smtplib.SMTP/SMTP_SSL`、`server.app.send_mail`、`src.core.browser.BrowserManager`、`src.collector.BrowserManager`。TraceLink 换成空实现，不尝试连接 Receiver。
5. `run_collection` 用阻塞式替身：只发 `status` / `progress`，收到 stop 后退出；`ai_after_collect` 被替换并断言一次都没触发。
6. 岗位全部为合成数据（`zhangsan@example.com` 风格，未写入真实邮箱），不打开浏览器、不登录、不连任何平台。

失败时的回退顺序由 `tearDown` / `addCleanup` 保证：先停任务并 join，再撤测试替身，恢复环境变量，最后删临时目录；不回写用户 `config.yaml`。

## 运行方式

```bash
# 单独跑，带用例名
.venv/Scripts/python.exe scripts/run_tests.py tests.test_manual_baseline -v

# 直接按 unittest 跑（等价）
.venv/Scripts/python.exe -m unittest tests.test_manual_baseline -v
```

工单要求连跑两轮。2026-12-14 实测：

| 轮次 | 输入 | 期望 | 实际 | 耗时 | 差异 |
|---|---|---|---|---|---|
| 1 | boss `count=12` 手动；xhs `count=28`、`query=设计`；CLI `-n 12 -b edge -t demo` | 5 个用例全绿 | `Ran 5 tests` / `OK` / `合计 5 个用例（不含子进程模块），全绿` | 0.194s | 无 |
| 2 | 同上 | 同上 | `Ran 5 tests` / `OK` / `合计 5 个用例（不含子进程模块），全绿` | 0.250s | 无 |

运行环境：Windows 11 `10.0.22631`，Python 3.13.12，PyYAML 6.0.3，requests 2.34.2。

全量回归观察：同日跑 `scripts/run_tests.py`，881 个用例中 2 个失败、1 个加载错误，均与本单文件无关——未跟踪的 `docs/tickets/YS-12.md` 触发 PII 扫描，已修改的 `webui/src/components/ResultTable.vue` 触发 UI 接线检查，并行新增的 `tests/test_ys03_offline.py` 因当前环境没有 pytest 而加载失败。本基线模块在全量进程内同样通过。

## 断言口径

- **`running` 是会话级值**：boss 停止、xhs 仍在跑时，按 boss 的 `task_id` 查 `/api/status` 仍返回 `running: true`；两个都停后才为 `false`。前端按 `task_id` 取 `state`，不能拿 `running` 判断单个标签。
- **暂停不跨任务**：`POST /api/pause?task_id=<boss>` 只把 boss 控制器置为 `paused`，xhs 仍为 `running`；`should_pause()` 也只在 boss 上为真。
- **参数按平台分段**：写 xhs 不改 boss 段；重开标签通过 `/api/start-params` 回读，值逐项一致。
- **复核主键**：`tracking.json` 的键是 `encrypt_job_id`，不是每次页面加载都会变的 `security_id`。
- **草稿 ≠ 送达**：统计事件流是旁路；`drafted` 只影响 `drafted`，`submitted` 只由确认送达的事件增加（ADR-0003、ADR-0004）。
- **CLI 手动契约**：`main()` 必须向 `run_collection` 传 `keyword_search=False` 和空 `query`，且不传 `site`（走默认平台）；产物落在默认平台输出目录后，`/api/results` 与 `/api/tracking` 能直接读取。
