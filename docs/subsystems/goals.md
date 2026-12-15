# 子系统：目标（goals）

## 职责

- `src/goal_service.py`：创建、列出、编辑、暂停/恢复目标，维护硬条件版本快照。
- `src/storage/migrations/0002_goals.sql`：`goals`（当前头）与 `goal_versions`（历史）。
- `server/app.py`：`/api/goals` 四个路由，响应统一 `{ok, ...}`。

不负责：采集计划、调度、投递授权、岗位导入。目标描述「想找什么工作」，
不代表一次采集或一次对外操作（ADR-0020 决策 01、02、07）。

## 不变量

- **版本跟硬条件与策略变更走**：`hard_conditions` 内容变化追加
  `goal_versions` 并 `version+1`；YS-28 的策略变更也在同一事务追加
  `goal_versions` 并 `version+1`，硬条件升版时继承前版策略（缺行按
  `balanced`）。`title` / `city` / `query` / `work_mode` / `resume_path`
  是非硬字段，原地更新，不增版。策略表见 `strategy.md`。
- **硬条件必须确认**：`PATCH` 带变化的 `hard_conditions` 而 `confirm` 不是
  `true` 时返回 `NEED_CONFIRM`，事务回滚，数据库无新版本。
- **内容相同不增版**：规范化后（键排序、去空白）与当前值相等时直接成功。
- **暂停不改版本**：`status` 只允许 `active` / `paused`，切换不动 `version`
  和 `goal_versions`，也不撤销已执行的操作。
- **旧快照只读**：`goal_versions` 只追加，不更新、不删除。
- **一个目标一份简历引用**：两个目标可共享 `platform`，各自 `resume_path`
  互不覆盖；只存路径，不复制原件。
- **经 YS-08 入口建库**：首次读写前调用 `WorkspaceStore.prepare()`，迁移、
  锁、备份与完整性校验都走同一条路径；服务不自行指定数据库路径或 SQL 文件。
- **时间统一 UTC Unix 整数秒**；`created_at` 建目标时固定，`updated_at`
  每次成功 `PATCH` 更新。

## 状态与版本

```text
创建 ──> active (version=1, goal_versions v1)
           │  PATCH status=paused
           ▼
        paused (version 不变)
           │  PATCH status=active
           ▼
        active (version 不变)

PATCH hard_conditions（内容变化）
   confirm != true ──> NEED_CONFIRM（不写库）
   confirm == true ──> version+1，旧值留在 goal_versions
```

可选 `expected_version`：带上且与当前版本不一致时返回
`VERSION_CONFLICT`（409）与 `current_version`，用于并发修改只成功一次。
客户端不传时按当前版本直接比较内容。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/goals` | `{ok:true, goals:[Goal]}`；无目标时 `goals=[]`，不强制补填 |
| POST | `/api/goals` | 必填 `title` / `platform`；其余字段可省略；成功返回 `{ok:true, goal}`。首次引导可用别名：`site`→`platform`、`city_name`→`city`、`keyword_search:true`→`work_mode:"keyword_search"`（false 为 `manual`） |
| PATCH | `/api/goals/{id}` | 可改 `status` / `title` / `city` / `query` / `work_mode` / `resume_path` / `hard_conditions`；硬条件变化需 `confirm:true` |
| GET | `/api/goals/{id}/versions` | `{ok:true, versions:[{version, hard_conditions, created_at}]}`，版本倒序 |
| GET/PUT | `/api/goals/{id}/strategy` | YS-28 策略读取与写入；版本冲突 409，详见 `strategy.md` |

`Goal` 字段：`id, title, platform, city, query, work_mode, resume_path,
hard_conditions, status, version, created_at, updated_at`。

错误码：`INVALID_FIELD`（缺字段 / 类型错误 / 空标题）、`INVALID_STATUS`、
`NEED_CONFIRM`、`VERSION_CONFLICT`、`NOT_FOUND`、`WORKSPACE_NOT_READY`、
`DB_ERROR`。前四类返回 200/400/409 的 `ok:false`，未知目标返回 404。

## 数据

```sql
CREATE TABLE goals (          -- 当前内容与状态
    id TEXT PRIMARY KEY, title TEXT NOT NULL, platform TEXT NOT NULL,
    city TEXT, query TEXT, work_mode TEXT, resume_path TEXT,
    hard_conditions TEXT NOT NULL,   -- JSON 对象
    status TEXT NOT NULL CHECK(status IN ('active','paused')),
    version INTEGER NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE goal_versions (  -- 硬条件历史，只追加
    goal_id TEXT NOT NULL REFERENCES goals(id),
    version INTEGER NOT NULL, hard_conditions TEXT NOT NULL,
    created_at INTEGER NOT NULL, PRIMARY KEY (goal_id, version)
);
```

## 依赖方向

```
server/app.py
    ↓
src/goal_service.py
    ↓
src/storage/workspace_store.py  →  src/app_paths.py
```

`goal_service` 不 import `server.*`，也不读写 `config.yaml`；`platform`
校验只要求非空字符串，平台目录仍由前端 `/api/platforms` 提供。

## 关键文件

| 文件 | 作用 |
|---|---|
| `src/goal_service.py` | `GoalService.list/get/create/patch/set_paused/versions` |
| `src/storage/migrations/0002_goals.sql` | `goals` / `goal_versions` 建表 |
| `server/app.py` | 四个 `/api/goals` 路由 |
| `tests/test_ys10_goals_api.py` | 创建/列表、同平台双简历、确认与版本、暂停、重启、404、非法字段 |
| `docs/evidence/ys-10-goals.md` | curl 全流程与重启读回证据 |

## 已知陷阱

- **不要用顶层 `city` 判断硬条件**：自由文本城市不自动成为限制项，只有
  用户明确写进 `hard_conditions` 才算。
- **确认框展示的是预览**：`NEED_CONFIRM` 的 `changed` / `diff` 只是待确认
  差异，不是已保存状态；前端必须保留草稿，确认后只提交一次。
- **非硬字段不增版**是有意为之：历史只记录会影响筛选结论的硬条件。
