-- YS-12（A 切片）：外部动作审批、全局暂停与审计。
-- 审批绑定任务步骤；digest 只覆盖规范化后的动作内容，审计不存正文原文。
-- 编号锁定 0005，不得改名（校验和进入发行包清单）。
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    task_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq > 0),
    draft_rev INTEGER NOT NULL CHECK(typeof(draft_rev) = 'integer' AND draft_rev >= 0),
    op_json TEXT NOT NULL CHECK(length(op_json) > 0),
    digest TEXT NOT NULL CHECK(length(digest) = 64),
    status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected',
                                          'invalid', 'expired', 'consumed')),
    expires_at INTEGER NOT NULL CHECK(typeof(expires_at) = 'integer'),
    decided_at INTEGER,
    decided_by TEXT,
    consumed_at INTEGER,
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    CHECK(expires_at > created_at),
    CHECK((status = 'consumed') = (consumed_at IS NOT NULL)),
    -- 已批记录被内容变更作废后仍保留决定时间，因此这里只要求正向蕴含。
    CHECK(status NOT IN ('approved', 'rejected', 'consumed') OR decided_at IS NOT NULL),
    FOREIGN KEY(task_id, seq) REFERENCES task_steps(task_id, seq)
);

-- 同一任务步骤同一时刻最多一个待审/已批记录；内容变更先作废旧记录再建新的。
CREATE UNIQUE INDEX IF NOT EXISTS approval_live
    ON approvals(task_id, seq) WHERE status IN ('pending', 'approved');

CREATE INDEX IF NOT EXISTS approvals_task_time
    ON approvals(task_id, created_at, id);

-- 全局暂停开关。缺行按「暂停」处理（失败关闭）；首次迁移写入唯一控制行。
CREATE TABLE IF NOT EXISTS dispatch_control (
    scope TEXT PRIMARY KEY NOT NULL,
    paused INTEGER NOT NULL CHECK(paused IN (0, 1)),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer')
);
INSERT OR IGNORE INTO dispatch_control(scope, paused, updated_at)
    VALUES('global', 0, strftime('%s', 'now'));

-- 审计只记动作、对象、决定和摘要；detail_json 不得包含正文、凭据或附件内容。
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL CHECK(typeof(at) = 'integer'),
    actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
    action TEXT NOT NULL CHECK(length(trim(action)) > 0),
    subject TEXT,
    decision TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS audit_events_time ON audit_events(at, id);
