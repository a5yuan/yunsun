# YS-01 基线脚本用法

`scripts/onboarding_baseline.py` 负责两件事：用隔离假数据自检记录流程（dry-run），
以及为真人复测准备独立目录、打印主持指引并收集记录。它不启动 GUI、不联网，
也不读取真实 `%APPDATA%`。

## dry-run

```powershell
.venv\Scripts\python.exe scripts\onboarding_baseline.py --dry-run
```

脚本会在系统临时目录下新建 `data/` 与 `appdata/`，写入假配置和两条假岗位，
然后输出固定列的 Markdown 表格。需要固定位置时传一个空目录：

```powershell
.venv\Scripts\python.exe scripts\onboarding_baseline.py --dry-run --workspace D:\Temp\ys01-demo
```

一次真实 dry-run 的输出摘要（临时路径已省略）：

```text
dry-run = 脚本自检，不是真人基线
隔离根目录: <临时目录>\ys01-baseline-...
BOSS_DATA_DIR: <临时目录>\ys01-baseline-...\data
BOSS_APPDATA_DIR: <临时目录>\ys01-baseline-...\appdata
FAKE_CONFIG: <临时目录>\ys01-baseline-...\data\config.yaml
FAKE_JOBS: <临时目录>\ys01-baseline-...\data\output\boss\jobs_2026-12-14_14-57-40.json
真实 %APPDATA% 未读取、未写入；本进程只使用上面的临时目录。

| 人次/任务 | 起止秒/确认秒 | 步骤/必填名 | 求助时刻与原话 | 中断原因/结果 |
|---|---|---|---|---|
| dry-1 / T1 首次启动与确认 | 0-18 / 12 | 3 步 / 2 必填：期望城市、期望岗位 | 无（脚本自检不模拟求助） | 脚本自检：写出记录行（未启动 GUI，非真人结论） |
| dry-1 / T2 找出杭州岗位 | 0-180 / — | 2 步 / 0 必填 | 87s：“这里怎么没有结果？” | 失败行保留：模拟 180 秒超时（未启动 GUI，非真人结论） |
| dry-1 / T3 断网后恢复 | 0-46 / — | 1 步 / 0 必填 | 35s：“刚才填的还在吗？” | 失败行保留：模拟主动退出（未启动 GUI，非真人结论） |
```

假配置使用 `zhangsan@example.com`、`张三`、`C:/Users/demo/...`；两条假岗位都带
`contacts.email`，域名固定 `example.com`。表格里的“失败 / 超时”是脚本自检占位，
**不是真人基线结果**。

## 真人模式

```powershell
.venv\Scripts\python.exe scripts\onboarding_baseline.py --participant P01
```

脚本会：

1. 在临时目录创建 `BOSS_DATA_DIR` / `BOSS_APPDATA_DIR`，写入同一套假配置与两条假岗位；
2. 打印三项任务的主持话术、起计点、停表点、步骤 / 必填计数规则和 180 秒上限；
3. 交互收集参与者编号（化名）、版本、系统、屏幕缩放、每项计时与观察；
4. 写入 `docs/evidence/ys01-baseline-<timestamp>.md`，最后打印清理命令。

真人执行前准备：

- 一名参与者和一名主持人；参与者用编号 / 化名，不要写真名。
- 一个独立终端，按脚本打印的命令设置两个环境变量后再运行 `run_gui.py`。
- 秒表或屏幕录制；每项到 180 秒或参与者主动退出就停，失败行保留。
- 屏幕缩放、应用版本、系统信息；脚本会自动读版本，仍允许人工覆盖。
- 只记录当场看到 / 听到的内容。不要补写“已保存”“已启动”；脚本也会拒绝这两个词。

脚本结束时会给出类似下面的清理命令：

```powershell
Remove-Item -LiteralPath '<临时目录>\ys01-baseline-...' -Recurse -Force
Remove-Item Env:BOSS_DATA_DIR -ErrorAction SilentlyContinue
Remove-Item Env:BOSS_APPDATA_DIR -ErrorAction SilentlyContinue
```

## 验证

```powershell
.venv\Scripts\python.exe scripts\run_tests.py tests.test_ys01_baseline -v
```

该用例检查：dry-run 退出码为 0；隔离目录被创建；未写入传给进程的真实
`APPDATA` / `BOSS_*` 哨兵目录；表格五列齐全；假邮箱域名只有 `example.com`；
两条假岗位都有 `contacts.email`；失败行和 180 秒超时行保留。

## 边界

- dry-run 只证明脚本夹具和记录流程能跑通，不能证明桌面端首次启动、找岗位或断网恢复的体验。
- 真人模式只准备隔离数据和记录表，不自动操作 GUI，也不替参与者判断成功 / 失败。
- 真正的 YS-01 结论必须由真人按指引执行后，依据 `docs/evidence/ys01-baseline-<timestamp>.md` 得出。
