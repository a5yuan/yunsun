-- YS-15-A：统一岗位库的分目标评估与申请占用。
-- evaluations 每个「岗位 × 目标」只保留当前一条，goal_version 记录评分依据
-- 的目标版本；修改目标后旧评分由 goal_versions 保留，本表不追加快照。
-- application_claims 每个岗位最多一条未决占用：提交成功后清空，执行失败或
-- 结果未知转为 unknown，重启不凭时间自动解锁。
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    goal_id TEXT NOT NULL REFERENCES goals(id),
    goal_version INTEGER NOT NULL
        CHECK(typeof(goal_version) = 'integer' AND goal_version >= 1),
    score INTEGER NOT NULL
        CHECK(typeof(score) = 'integer' AND score BETWEEN 0 AND 100),
    reasons_json TEXT NOT NULL CHECK(json_valid(reasons_json)),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    UNIQUE(job_id, goal_id)
);

CREATE INDEX IF NOT EXISTS evaluations_by_goal
    ON evaluations(goal_id, goal_version, score DESC, job_id);

CREATE TABLE IF NOT EXISTS application_claims (
    id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL UNIQUE REFERENCES job_reviews(job_id),
    goal_id TEXT NOT NULL REFERENCES goals(id),
    goal_version INTEGER NOT NULL
        CHECK(typeof(goal_version) = 'integer' AND goal_version >= 1),
    state TEXT NOT NULL CHECK(state IN ('pending', 'unknown')),
    channel TEXT NOT NULL CHECK(length(trim(channel)) > 0),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer')
);

CREATE INDEX IF NOT EXISTS application_claims_by_goal
    ON application_claims(goal_id, goal_version);
