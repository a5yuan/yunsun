-- YS-13（A 切片）：多目标调度、整点窗口配额、空闲配额让渡与手动接管。
-- 编号锁定 0006，不得改名（校验和进入发行包清单）。
--
-- 0004 的 tasks.state CHECK 没有 draining。接管要求任务停在
-- owner=manual / state=draining，所以这里重建 tasks 与 task_steps。
-- approvals 通过 (task_id, seq) 引用 task_steps；用 defer_foreign_keys
-- 把旧外键检查推迟到提交时，重建期间不放开外键开关。
PRAGMA defer_foreign_keys = ON;

CREATE TABLE tasks_backup AS SELECT * FROM tasks;
CREATE TABLE task_steps_backup AS SELECT * FROM task_steps;

DROP TABLE task_steps;
DROP TABLE tasks;

CREATE TABLE tasks (
    id TEXT PRIMARY KEY NOT NULL,
    goal_id TEXT,
    goal_version INTEGER,
    platform TEXT NOT NULL CHECK(length(trim(platform)) > 0),
    owner TEXT NOT NULL CHECK(owner IN ('manual', 'assistant')),
    state TEXT NOT NULL CHECK(state IN ('queued', 'running', 'paused',
                                        'blocked', 'draining', 'done', 'failed')),
    rev INTEGER NOT NULL DEFAULT 0 CHECK(typeof(rev) = 'integer' AND rev >= 0),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    CHECK((goal_id IS NULL) = (goal_version IS NULL)),
    CHECK(owner = 'manual' OR goal_id IS NOT NULL)
);

INSERT INTO tasks(
    id, goal_id, goal_version, platform, owner, state, rev, created_at, updated_at
)
SELECT id, goal_id, goal_version, platform, owner, state, rev, created_at, updated_at
FROM tasks_backup;

CREATE TABLE task_steps (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq > 0),
    action TEXT NOT NULL CHECK(length(trim(action)) > 0),
    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(typeof(attempts) = 'integer' AND attempts >= 0),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    PRIMARY KEY (task_id, seq)
);

INSERT INTO task_steps(task_id, seq, action, state, attempts, updated_at)
SELECT task_id, seq, action, state, attempts, updated_at
FROM task_steps_backup;

DROP TABLE tasks_backup;
DROP TABLE task_steps_backup;

CREATE UNIQUE INDEX IF NOT EXISTS one_running_step
    ON task_steps(task_id) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS tasks_recovery ON tasks(state, updated_at);

-- 每个目标一条调度策略。last_dispatch_at 用于同优先级时选最久未派发的目标；
-- 它和 updated_at 分开，避免只改优先级就把公平顺序重置。
CREATE TABLE goal_dispatch_policy (
    goal_id TEXT PRIMARY KEY NOT NULL REFERENCES goals(id),
    priority INTEGER NOT NULL CHECK(typeof(priority) = 'integer'
                                    AND priority BETWEEN 0 AND 9),
    quota_per_window INTEGER NOT NULL CHECK(typeof(quota_per_window) = 'integer'
                                            AND quota_per_window >= 0),
    last_dispatch_at INTEGER,
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer')
);

-- 同一任务只允许一个队列项；charged_to 记录这次步骤实际消耗了哪个目标的额度。
CREATE TABLE dispatch_queue (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    goal_id TEXT NOT NULL REFERENCES goals(id),
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    platform TEXT NOT NULL CHECK(length(trim(platform)) > 0),
    enqueued_at INTEGER NOT NULL CHECK(typeof(enqueued_at) = 'integer'),
    state TEXT NOT NULL CHECK(state IN ('queued', 'dispatched', 'cancelled')),
    charged_to TEXT REFERENCES goals(id)
);

CREATE INDEX dispatch_queue_ready
    ON dispatch_queue(state, enqueued_at, task_id);

-- 按目标 + UTC 整点窗口记账。used 是本目标额度消耗（含出借给别人的次数），
-- borrowed 是本目标从别人那里借到的次数；每窗口每人最多借 1 次。
CREATE TABLE dispatch_charges (
    goal_id TEXT NOT NULL REFERENCES goals(id),
    window_start INTEGER NOT NULL CHECK(typeof(window_start) = 'integer'),
    used INTEGER NOT NULL CHECK(typeof(used) = 'integer' AND used >= 0),
    borrowed INTEGER NOT NULL CHECK(typeof(borrowed) = 'integer'
                                    AND borrowed BETWEEN 0 AND 1),
    PRIMARY KEY (goal_id, window_start)
);

CREATE INDEX charges_window ON dispatch_charges(window_start, goal_id);
