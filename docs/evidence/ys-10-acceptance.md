# YS-10 目标版本化独立验收（Delta）

日期：2026-12-14
分支：`legion/delta-r3`（基于 `feat/yunsun-workspace`，已合并
`legion/charlie-r3` @ `94fcb06`）
工作树：`../boss-helper-delta`（主仓只读）

隔离方式：脚本自己创建临时目录并设置 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`；
数据只用假简历路径 `C:/Users/demo/...`，不启动采集、不发送任何消息。

## 命令

```powershell
cd ../boss-helper-delta
$env:PYTHONIOENCODING='utf-8'
..\boss-helper\.venv\Scripts\python.exe scripts/check_ys10.py
```

退出码：`0`

## 真实输出

```text
PASS 旧用户：GET 返回空数组，不改 config.yaml — goals=[]，config.yaml 字节未变
PASS 两个目标共享 platform、各自 resume_path，互不覆盖 — 两个目标都在，platform=boss，resume_path=C:/Users/demo/resumes/frontend.pdf / C:/Users/demo/resumes/backend.pdf
PASS 硬条件无 confirm：NEED_CONFIRM 且数据库无新版本 — NEED_CONFIRM，current=1，next=2，版本未增
PASS 硬条件 confirm：version+1，/versions 能查到旧值 — version 1 -> 2，旧值仍在 /versions
PASS 再改一次并确认：version 再 +1 — version 2 -> 3，共两次硬条件确认
PASS 只改 title/city（非硬条件）：版本不变 — version 保持 3
PASS 暂停 → paused 且版本不变；恢复 → active — paused -> active，version 保持 3
PASS 非法 status：ok:false 且状态不变 — status=sleeping 被拒绝，原状态和版本未变
PASS 未知 id：404 且 ok:false — PATCH 与 /versions 均 404 + ok:false
PASS 进程重启：目标与版本仍在 — 新进程读回 id=goal-80330f065e4f4d27，version=3，共 3 个快照
数据目录：D:\Temp\ys10-acceptance-00llt56t
验收通过
```

## 验收项对应

| 工单要求 | 脚本检查 |
|---|---|
| 两个目标共享 platform、各自 resume_path，互不覆盖 | 创建后重新 GET，逐个按 id 核对 platform 与 resume_path |
| 改 hard_conditions 不带 confirm → NEED_CONFIRM，数据库无新版本 | 断言 `code=NEED_CONFIRM`、`current_version` / `next_version`，并核对目标与 `/versions` 未变 |
| confirm:true → version+1，`/versions` 能查到旧值，再改一次 → version+2 | 两次确认后相对首个版本累计 +2，逐个核对历史硬条件 |
| 只改 title/city（非硬条件）→ 版本不变 | 断言返回版本与 `/versions` 均未变 |
| 暂停 → status=paused，版本不变；恢复 → active | 断言状态切换且版本不变 |
| 进程重启 → 目标与版本仍在 | `--probe` 子进程用同一数据目录重新 import app，再经 HTTP 读回 |
| 旧用户：没有 goals 行时 GET 返回空数组，不改写 config.yaml 的 start_params | 先写含旧 `start_params` 的 config.yaml，GET 前后按字节比较 |
| 未知 id → 404；非法 status → ok:false | 分别检查 PATCH 与 `/versions` 的 404 / `ok:false`，并确认非法状态未改库 |

## 重启验证方式

`scripts/check_ys10.py` 的父进程只通过 HTTP 创建和修改目标；重启检查另起一个
Python 子进程（`--probe <goal_id>`），用同一组 `BOSS_DATA_DIR` /
`BOSS_APPDATA_DIR` 重新 import `server.app` 后读回目标和版本。这里验证的是
SQLite 持久化，不是同一个 TestClient 或服务实例的内存缓存。

## 回归

```text
scripts/run_tests.py tests.test_ys10_acceptance -v  → 1 条通过
scripts/run_tests.py tests.test_ys10_goals_api -v   → 11 条通过
scripts/run_tests.py tests.test_ys08_workspace_store -v → 16 条通过
scripts/run_tests.py                               → 947 条 OK（skipped=10）
                                                      + 158 个 JS 用例通过
                                                      + tests.test_update_api 子进程 8 条 OK
```

## 边界

- 只验证后端 4 个 `/api/goals` 路由、版本历史与 SQLite 重启读回；Echo 的
  首次引导 / 目标卡片前端接线未在本分支联调。
- 未启动真实采集、未投递、未发送邮件；所有路径与简历均为假数据。
