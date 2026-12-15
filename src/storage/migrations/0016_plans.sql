-- YS-19：单主控计划与重规划。编号锁定 0016（0014/0015 已用，并行分支预留）。
-- 一个目标同一时刻最多一个活动计划（ready/running/paused），由部分唯一索引兜底；
-- 同一目标同一事件只建一份计划，重放返回原计划而不是再调网关。
-- 时间全部为 UTC 整数秒；plan_runs 按「计划 × 步骤」复用原任务，已完成步骤不重跑。
CREATE TABLE IF NOT EXISTS goal_plans (
    id TEXT PRIMARY KEY NOT NULL,
    goal_id TEXT NOT NULL REFERENCES goals(id),
    goal_version INTEGER NOT NULL
        CHECK(typeof(goal_version) = 'integer' AND goal_version >= 1),
    event_id TEXT NOT NULL CHECK(length(trim(event_id)) > 0),
    steps_json TEXT NOT NULL CHECK(json_valid(steps_json)),
    state TEXT NOT NULL CHECK(state IN ('ready', 'running', 'paused',
                                        'obsolete', 'done', 'failed')),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    due_at INTEGER NOT NULL CHECK(typeof(due_at) = 'integer'),
    UNIQUE(goal_id, event_id),
    CHECK(due_at >= created_at)
);

CREATE UNIQUE INDEX IF NOT EXISTS active_goal_plan ON goal_plans(goal_id)
WHERE state IN ('ready', 'running', 'paused');

CREATE TABLE IF NOT EXISTS plan_runs (
    plan_id TEXT NOT NULL REFERENCES goal_plans(id),
    step_id TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    PRIMARY KEY(plan_id, step_id)
);

CREATE INDEX IF NOT EXISTS goal_plans_by_goal
    ON goal_plans(goal_id, created_at DESC, id);
