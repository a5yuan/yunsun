# 子系统：历史岗位检索（library）

## 职责

- `src/library_service.py`：只读查询历史岗位，回答「我以前看过 / 投过哪些岗位」。
- `src/storage/migrations/0012_library.sql`：公司名查询投影
  `job_company_index` 与分页/详情查询索引。
- `src/history_migration.py`：在 `stage` / `activate` 后重建公司投影。

不负责：前端岗位库页面（YS-24 R3）、岗位采集、AI 评分、投递动作、
跨平台同名岗位自动合并。HTTP 路由由 `server/routes_library.py` 薄包装。

数据来源是 YS-09 的权威候选区：

```text
jobs             岗位头（平台 + 稳定标识 → 内部 job_id）
job_occurrences  每个来源文件位置 + fields_json 快照
job_reviews      唯一的共享提交事实（drafted / submitted）
application_claims  未决申请占用；state=unknown 是「结果待核实」
job_company_index  从 fields_json.company 重建的查询投影
```

## 不变量

- **提交事实只认 `job_reviews.submitted=1`**。`drafted=1` 只是草稿，永远不算
  已投；`status=drafted` 会排除 `unknown` / `pending`，不把未决占用混进草稿。
- **`unknown` 单列**：`application_claims.state='unknown'` 在结果里通过
  `claim_state` 与派生的 `status="unknown"` 单独表达，不混进「未投」或
  「草稿」。`pending` 同样保留原值，不猜结果。
- **按 `job.id` 去重**：`job_occurrences` 可以有多份来源，但搜索结果每个岗位
  只出现一次。同名岗位在不同平台是两个 `job.id`，不合并，`platform` 参与过滤。
- **同一只读事务**：`total` 与当前页在同一个 `BEGIN` 读事务里计算，避免两次
  查询看到不同快照。
- **稳定排序**：`updated_at DESC, id DESC`；游标是
  `(updated_at, id)` 的 URL-safe base64，翻页用严格小于，不重不漏。
- **过滤条件变化由调用方重置游标**：服务只消费传入的 `cursor`；空字符串 /
  `None` 表示第一页，不替调用方猜旧过滤条件。
- **公司索引可重建**：`job_company_index` 只从 `fields_json.company` 提取，
  空值不写行；读取时用 `COALESCE(company, '')`，缺失显示为空字符串，不猜。
- **详情不拼版本**：同一岗位有多份 occurrence 时，优先取 `collected_at` 最新
  的一份，并在 `source` 里标明来源；最新时间并列、缺失或不可解析时无法确定
  先后，返回 `candidates[]` 让调用方选来源，字段仍只来自按 `(file_key, row_no)`
  排序的第一份，**不拼接**不同版本。没有快照返回 `NOT_FOUND`，不拿
  `jobs.title` 冒充快照（快照缺 title 时才退回岗位头）。
- **原文只在平台校验通过时返回**：`can_open_original=true` 需同时满足
  `https://`、域名属于该平台白名单（`zhipin.com` / `zhaopin.com` /
  `xiaohongshu.com`）、平台与域名一致、稳定 id 是 URL 路径里的完整一段
  （只包含子串不算）。BOSS 缺显式链接时可用 `source_id`（encryptJobId）拼
  公开详情页；其他平台不猜 URL 模板。校验不过时响应里不出现
  `original_url`，不造假链接。

## 接口

服务层（R2 路由直接包装，不在服务里解析 HTTP）：

```python
LibraryService().search(q="", status="", platform="", limit=30, cursor=None)
# -> {"items": [...], "total": 3, "next_cursor": "..." | None}

LibraryService().detail(job_id)
# -> 快照字段平铺 + job_id/platform/source_id/title/updated_at/snapshot_at/
#    source/submitted/drafted/claim_state/status/evaluations/
#    can_open_original [+ original_url] [+ candidates]
```

`status` 过滤值：`""` / `"all"`（全部）、`"submitted"`、`"drafted"`、
`"unknown"`；其他值返回 `INVALID_STATUS`。`limit` 为 1–100，默认 30。

列表项字段：

```json
{
  "job_id": "job-...",
  "platform": "boss",
  "source_id": "enc-...",
  "title": "后端工程师",
  "company": "青屿科技",
  "updated_at": 1800000300,
  "submitted": true,
  "drafted": false,
  "claim_state": null,
  "status": "submitted"
}
```

`status` 的派生顺序：`submitted` → `unknown` → `pending` → `drafted` → `new`。
`claim_state` 始终保留数据库原值，调用方不需要从 `status` 反推待核实。

详情额外返回 `snapshot_at`（选中快照的 `collected_at`；未知就是 `null`）、
`source`（`{file, row_no}`）、`evaluations`（按目标各一条当前评分）与
`can_open_original`；只有校验通过时才带 `original_url`，多版本先后不确定时
带 `candidates[]`（`{file, row_no, snapshot_at}`）。`updated_at` 是岗位更新时间，
不是投递时间。

错误码：`INVALID_FIELD` / `INVALID_STATUS` / `INVALID_LIMIT` /
`INVALID_CURSOR`（400）、`NOT_FOUND`（404）、`DB_ERROR`（500）、
`WORKSPACE_NOT_READY` / `DB_BUSY`（503）。

HTTP 层（YS-24 R2，`server/routes_library.py`）只做参数解析和错误码映射：

| 方法 | 路径 | 返回 |
|---|---|---|
| GET | `/api/library/jobs?q=&status=&platform=&limit=&cursor=` | `{ok, items, total, next_cursor}` |
| GET | `/api/library/jobs/{job_id}` | `{ok, job}`（最小详情；无快照 404） |
| GET | `/api/library/jobs/{job_id}/detail` | `{ok, detail}`（YS-26：快照 + 评估 + 原文校验；无快照 404） |

- `limit` 缺省 30，范围 1–100；非整数 / 越界返回 400 `BAD_LIMIT`。
- 非法 `cursor` 返回 400 `BAD_CURSOR`，不静默回到第一页。
- 未知查询参数忽略；`status=all` 与空值等价。
- 过滤条件变化由调用方丢弃旧 `cursor`；服务端不推断旧过滤条件。
- 失败响应沿用现有 API 约定：`{ok:false, code, error}`。

## 数据

```sql
CREATE TABLE job_company_index (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    company TEXT NOT NULL
);
CREATE INDEX idx_job_company_index_company
    ON job_company_index(company COLLATE NOCASE);
CREATE INDEX idx_jobs_library_order
    ON jobs(updated_at DESC, id DESC);
CREATE INDEX idx_job_occurrences_job
    ON job_occurrences(job_id, file_key, row_no);
```

`0012_library.sql` 同时从已有 `job_occurrences.fields_json` 回填：
只取 `$.company` 为字符串且非空的行；同一岗位多份 occurrence 取非空公司名的
最小值，结果确定，不猜缺失值。YS-09 的 `stage` 整体替换 `jobs` 后、
`activate` 切换写入方后都会重建投影，避免投影停在旧快照。

## 依赖方向

```text
server/app.py
    ↓ include_router
server/routes_library.py（只做 HTTP 薄包装）
    ↓
src/library_service.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py

src/history_migration.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py
```

`library_service` 不 import `server.*`，不读写 `config.yaml`，不调用浏览器或
邮件通道；连接以 SQLite `mode=ro` 打开，只读。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/library_service.py` | `LibraryService.search/detail` |
| `server/routes_library.py` | HTTP 参数校验、错误码映射与 `{ok,...}` 包装 |
| `src/storage/migrations/0012_library.sql` | 公司投影、查询索引与启动回填 |
| `src/history_migration.py` | stage / activate 后重建公司投影 |
| `tests/test_ys24_library.py` | 游标、翻页、草稿/待核实、跨平台、详情、回填 |
| `tests/test_ys24_library_api.py` | HTTP 翻页、过滤、草稿、空结果、BAD_CURSOR、详情 |
| `tests/test_ys24_migrations.py` | 旧库 `[1..5,8,9,10]` 追加 0011 / 0012 |
| `tests/test_ys26_detail_api.py` | 详情接口、原文白名单、多版本 candidates、`open_external` 桥 |
| `docs/evidence/ys-24-library.md` | 隔离假数据与查询输出 |
| `docs/evidence/ys-26-detail.md` | 详情接口 / 原文校验 / 桌面桥的隔离证据 |

## 已知陷阱

- **迁移编号是 0012**：base 已应用 `[1..5,8,9,10]`，0011 留给并行切片；
  本切片固定用 0012，避免旧库升级时触发 `MISSING_MIGRATION`。改编号要同步
  改文档、证据和工单。
- **`job_reviews` 缺失不等于未投**：本服务按 `LEFT JOIN` 读取，缺失复核行
  会显示 `submitted=false`；生产数据应由 YS-09 保证每个岗位有复核行，若出现
  缺失，应先按 YS-09 的差异检查修复，不要据此推断「没投过」。
- **`unknown` 不是失败可重试**：它是「上次操作结果未知」，必须先人工核实；
  列表只负责展示，不提供自动重试。
- **公司索引是投影，不是事实源**：不要手工改 `job_company_index`；需要修复时
  重建（重新 stage / 迁移回填），事实仍在 `job_occurrences.fields_json`。
