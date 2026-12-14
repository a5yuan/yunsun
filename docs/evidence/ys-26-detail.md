# YS-26-B 证据：岗位详情接口与原平台跳转

日期：2026-12-14  
分支：`legion/charlie-r9`（base `feat/yunsun-workspace`）  
范围：`GET /api/library/jobs/{id}/detail`、原文白名单、桌面
`open_external` 桥。前端联调（Echo R3）不在本切片。

## 隔离环境

```text
D:/tmp/bh-ys26-evidence-211208/data       → BOSS_DATA_DIR
D:/tmp/bh-ys26-evidence-211208/appdata    → BOSS_APPDATA_DIR
```

用 `WorkspaceStore().prepare()` 在临时目录应用真实迁移（`[1,2,3,4,5,8,9,10,11,12]`），
岗位、公司、复核、评估全部是假数据，没有读取真实 `%APPDATA%` 的凭据、配置
或用户岗位：

```text
job-ev-pass      boss      Python 后端工程师  有 https 原文链接，submitted=1
job-ev-built     boss      数据工程师         无 url，用稳定 id 拼公开详情页
job-ev-reject    boss      运营               url 指向 evil.example.com
job-ev-mismatch  zhaopin   产品经理           url 是 zhipin.com（平台不一致）
job-ev-nourl     xhs       招聘后端（笔记）    无 url，不猜模板
job-ev-multi     boss      后端工程师         两份 occurrence：10:00 / 11:00
job-ev-tie       boss      后端工程师         两份 occurrence 同为 10:00
```

`job-ev-pass` 另有一条假评估（`goal-ev-1`，87 分，理由「技能命中 / 薪资区间匹配」）。
种子数据里的公司/人名使用 `青屿科技` / `张三` 这类假值。

## HTTP 输出

服务：`python -m uvicorn server.app:app --host 127.0.0.1 --port 8896`，
`curl` 请求同进程隔离目录（`server.log` 为空，无异常）。

### 通过：显式链接 + 评估

```bash
curl -s http://127.0.0.1:8896/api/library/jobs/job-ev-pass/detail
```

```json
{
  "ok": true,
  "detail": {
    "title": "Python 后端工程师",
    "salary": "20-30K",
    "company": "青屿科技",
    "url": "https://www.zhipin.com/job_detail/enc-pass.html",
    "collected_at": "2026-12-14 10:00",
    "jd": "负责后端服务开发。",
    "job_id": "job-ev-pass",
    "platform": "boss",
    "source_id": "enc-pass",
    "updated_at": 1800000300,
    "snapshot_at": "2026-12-14 10:00",
    "source": {"file": "output/boss/jobs_2026-12-14.json", "row_no": 0},
    "submitted": true,
    "drafted": false,
    "claim_state": null,
    "status": "submitted",
    "evaluations": [
      {"goal_id": "goal-ev-1", "goal_version": 1, "score": 87,
       "reasons": ["技能命中", "薪资区间匹配"], "evaluated_at": 1800000500}
    ],
    "can_open_original": true,
    "original_url": "https://www.zhipin.com/job_detail/enc-pass.html"
  }
}
```

### 通过：无显式链接的 BOSS 岗位

用稳定 id（BOSS 的 `encryptJobId`，即 `jobs.source_id`）拼成与
`server/app.py:api_focus` 同形态的公开详情页：

```text
"can_open_original": true,
"original_url": "https://www.zhipin.com/job_detail/enc-built.html"
```

### 拒绝：非白名单域名

```text
job-ev-reject  "url": "https://evil.example.com/job_detail/enc-reject.html"
               "can_open_original": false，响应里没有 original_url 键
```

服务仍返回快照里的 `url` 字段（那是本地数据），但**不把它当成可打开的原文**。

### 拒绝：平台与域名不一致

```text
job-ev-mismatch  platform=zhaopin
                 url=https://www.zhipin.com/job_detail/pos-1.html
                 "can_open_original": false，无 original_url
```

### 拒绝：缺链接（其他平台不猜模板）

```text
job-ev-nourl  platform=xhs，快照无 url
              "can_open_original": false，无 original_url
```

### 多版本：时间可判定 → 取最新一份

`job-ev-multi` 的两份 occurrence 分别为 `10:00` / `11:00`：

```text
"title": "新版本岗位",
"snapshot_at": "2026-12-15 11:00",
"source": {"file": "output/boss/jobs_2026-12-15.json", "row_no": 0},
"original_url": "https://www.zhipin.com/job_detail/enc-multi.html"
```

没有返回 `candidates`：最新时间唯一，不拿旧版本字段拼接。

### 多版本：时间并列 → candidates，不拼接

`job-ev-tie` 两份 occurrence 同为 `2026-12-14 10:00`：

```json
{
  "title": "A 版本",
  "jd": "A 的职责",
  "snapshot_at": "2026-12-14 10:00",
  "source": {"file": "output/boss/jobs_a.json", "row_no": 0},
  "candidates": [
    {"file": "output/boss/jobs_a.json", "row_no": 0, "snapshot_at": "2026-12-14 10:00"},
    {"file": "output/boss/jobs_b.json", "row_no": 0, "snapshot_at": "2026-12-14 10:00"}
  ]
}
```

B 版本的 `company`（`乙公司`）没有混进详情 —— 字段只来自选中的 A 版本。
调用方看到 `candidates` 就知道先后不确定，可让用户选来源。

### 缺失岗位

```text
{"ok":false,"error":"岗位不存在","code":"NOT_FOUND"}
HTTP 404
```

## 桌面 open_external 桥（桩 opener）

`run_gui.py` 用 `window.expose` 暴露 `_ExternalBridge.open_external`；测试/证据里
注入桩 opener，不打开任何浏览器。实际输出：

```text
EXPOSE_OK True EXPOSED 1
OPEN_OK {'ok': True}
REJECT_EVIL {'ok': False, 'error': 'URL_NOT_ALLOWED'}
REJECT_HTTP {'ok': False, 'error': 'URL_NOT_ALLOWED'}
CALLS ['https://www.zhipin.com/job_detail/enc-pass.html']
```

桥只接受 `https://` + `zhipin.com` / `zhaopin.com` / `xiaohongshu.com` 域名；
被拒绝的地址不会调用 opener，通过的地址精确调用一次。真正的岗位归属校验在
详情接口（`can_open_original`），桥是第二道门。开发浏览器没有 `window.pywebview`
时由前端回退 `window.open(url, "_blank", "noopener")`（Echo R3 接入）。

## 测试

```bash
python -m pytest tests/test_ys26_detail_api.py -q
# 10 passed, 12 subtests passed

python -m pytest tests/test_ys24_library.py tests/test_ys24_library_api.py \
  tests/test_ys24_migrations.py tests/test_app_platforms.py -q
# 40 passed

python -m ruff check src/library_service.py server/routes_library.py \
  run_gui.py tests/test_ys26_detail_api.py
# All checks passed!
```

覆盖：白名单通过（显式链接 / BOSS 稳定 id）、非 https / 非白名单 / 后缀伪装域名
拒绝、平台与域名不一致拒绝、缺链接不造链接、URL 不含稳定 id 或只是包含 id 子串
拒绝、最新快照、时间并列与时间缺失的 candidates（不拼接）、迟到回包按 job_id
区分、评估读取、`open_external` 只调用一次且 URL 精确。

`tests/test_ys26_ui_detail.py` 在本 worktree 因缺 Playwright / `webui/node_modules`
整组跳过（11 skipped）；UI 联调归属 Echo R3。

## 边界

- 没有接前端：`JobDetailDrawer.vue` 仍是本地快照视图，等 Echo R3 用本接口。
- 没有改采集 / 迁移 / 复核状态；打开原文不写任何审批或投递状态。
- 不猜 zhaopin / xhs 的详情页模板；只接受快照里明确带稳定 id 的 `url`。
