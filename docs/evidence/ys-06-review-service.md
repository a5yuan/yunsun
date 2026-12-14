# YS-06 证据：历史岗位与复核共享应用服务

日期：2026-12-14 · 分支：`legion/charlie-r2`

隔离：所有命令都先设

```bash
BOSS_DATA_DIR=D:/tmp/bh-charlie-r2-data/evidence
BOSS_APPDATA_DIR=D:/tmp/bh-charlie-r2-appdata/evidence
TRACELINK_ENABLED=0
```

岗位为合成数据（`一 / 九 / 假平台岗`、`enc-*`），不读写真实 `output/`。

## 1. 服务不依赖助手（未 import `server.app` / `session`）

独立进程直接 `from src import review_service`，先打印 `"server.app" in sys.modules`：

```
imported server.app in sys.modules: False
empty dir (xhs): {'jobs': [], 'file': None, 'files': []}
boss date hit: jobs_20260101.json
boss date miss -> latest: jobs_20260109.json
fake scoped: ['假平台岗']
```

`date` 未命中仍取最新文件（旧行为），空目录仍是 `jobs=[] / file=None / files=[]`。

## 2. 跨平台同 ID

```
boss set: {'ok': True, 'record': {'status': 'shortlisted', 'note': 'B 平台', 'updated_at': '2026-12-14T15:12:58'}}
fake set: {'ok': True, 'record': {'status': 'skipped', 'note': 'F 平台', 'updated_at': '2026-12-14T15:12:58'}}
boss list: {'enc-same': {'status': 'shortlisted', 'note': 'B 平台', 'updated_at': '...'}}
fake list: {'enc-same': {'status': 'skipped', 'note': 'F 平台', 'updated_at': '...'}}
```

同一 `encrypt_job_id` 在两个平台各写各的 `tracking.json`，状态不串。

## 3. 缺 ID / 非法状态 / 写盘失败

```
missing: {'ok': False, 'error': '缺少岗位 ID'}
invalid: {'ok': False, 'error': '非法状态: done'}
write fail: {'ok': False, 'error': "写入 ...\\blocked\\tracking.json 失败: [WinError 183] 当文件已存在时，无法创建该文件。..."}
```

写盘失败用「把输出目录占成同名文件」制造真实 `OSError`，服务转成 `TrackingError` 分支，返回旧接口形状 `{ok:false,error}`，不抛 500。非法状态写完后原记录仍是 `shortlisted`（未覆盖）。

## 4. 手动写 → 服务读 → 服务写 → 反向验证

```
service reads manual: {'status': 'applied', 'note': '人工直接写盘', 'updated_at': '...'}
service writes: {'ok': True, 'record': {'status': 'new', 'note': '服务写的', 'updated_at': '...'}}
fresh Tracker reverse reads: {'enc-same': {...}, 'enc-manual': {'status': 'applied', ...}, 'enc-svc': {'status': 'new', ...}}
```

先由独立 `Tracker` 手写，服务能读回；服务写后新建 `Tracker` 从磁盘反向读到两条记录 —— 没有双写、没有第二份存储。

## 5. 新旧 `/api/results` 逐字段对比

用重构前 `api_results` 的逐行逻辑构造对照（`old`），与经服务的路由响应（`new`）比较：

```
date=None      equal=True keys=['file', 'files', 'jobs']
  old: {'file': 'jobs_20260109.json', 'files': ['jobs_20260109.json', 'jobs_20260101.json'], 'jobs': [{'title': '九', ...}]}
  new: 同左
date='20260101' equal=True
date='20991231' equal=True（未命中仍取最新）
空目录（xhs）: {'jobs': [], 'file': None, 'files': []}
未知平台: 400 {'detail': '未知平台: ../evil；可选: boss, xhs, zhaopin'}
```

## 6. 旧路由 curl 证据（uvicorn `127.0.0.1:18999`，无桌面窗口）

```bash
curl -sS "http://127.0.0.1:18999/api/results?platform=boss"
# {"file":"jobs_20260109.json","files":["jobs_20260109.json","jobs_20260101.json"],"jobs":[{"title":"九","encrypt_job_id":"enc-九"}]}

curl -sS -X POST "http://127.0.0.1:18999/api/tracking" \
  -H "Content-Type: application/json" --data-binary @D:/tmp/bh-charlie-r2-data/post.json
# {"ok":true,"record":{"status":"applied","note":"curl 证据","updated_at":"2026-12-14T15:13:47"}}

curl -sS "http://127.0.0.1:18999/api/tracking?platform=boss"
# {... "enc-curl":{"status":"applied","note":"curl 证据","updated_at":"2026-12-14T15:13:47"}}

curl -sS -X POST ... --data-binary @missing.json   # {"ok":false,"error":"缺少岗位 ID"}
curl -sS -X POST ... --data-binary @invalid.json   # {"ok":false,"error":"非法状态: done"}
curl -sS "http://127.0.0.1:18999/api/results?platform=../evil"
# 400 {"detail":"未知平台: ../evil；可选: boss, xhs, zhaopin"}
```

（首次用 `--data '{"note":"curl 证据"}'` 时 Git Bash 把中文 body 传坏，服务端报 `error parsing the body`；改用 UTF-8 文件 + `--data-binary @file` 后正常。接口本身未改。）

`GET /api/tracking` 响应与旧实现 `get_runtime("boss").tracker.all()` 逐键相等，服务直读也相等。

## 7. 回归

```bash
python -m pytest tests -q
# 921 passed, 3 skipped, 132 subtests passed in 91.27s
```

新增 `tests/test_ys06_review_service.py` 14 条全绿；既有 `test_app_platforms`、`test_review_page_markup`、`test_manual_baseline`、`test_tracking`、`test_concurrency` 共 44 条全绿，无退化。
