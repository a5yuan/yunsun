-- YS-11（A 切片）：任务底座与步骤检查点。
-- 任务是一次执行；task_steps 按 seq 保存步骤顺序与进度。
-- 同一任务同一时刻最多一个 running 步骤（部分唯一索引兜底）。
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL,
    goal_id TEXT,
    goal_version INTEGER,
    platform TEXT NOT NULL CHECK(length(trim(platform)) > 0),
    owner TEXT NOT NULL CHECK(owner IN ('manual', 'assistant')),
    state TEXT NOT NULL CHECK(state IN ('queued', 'running', 'paused',
                                        'blocked', 'done', 'failed')),
    rev INTEGER NOT NULL DEFAULT 0 CHECK(typeof(rev) = 'integer' AND rev >= 0),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    CHECK((goal_id IS NULL) = (goal_version IS NULL)),
    CHECK(owner = 'manual' OR goal_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS task_steps (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq > 0),
    action TEXT NOT NULL CHECK(length(trim(action)) > 0),
    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(typeof(attempts) = 'integer' AND attempts >= 0),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    PRIMARY KEY (task_id, seq)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_running_step
    ON task_steps(task_id) WHERE state = 'running';

CREATE INDEX IF NOT EXISTS tasks_recovery ON tasks(state, updated_at);
