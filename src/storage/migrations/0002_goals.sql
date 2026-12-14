-- YS-10：目标与硬条件版本。
-- goals 保存当前内容与状态；goal_versions 只在硬条件变化时追加一行。
-- 非硬字段（title/city/query/work_mode/resume_path）直接改 goals，不产生新版本。
CREATE TABLE IF NOT EXISTS goals (
    id TEXT PRIMARY KEY NOT NULL,
    title TEXT NOT NULL CHECK(length(trim(title)) > 0),
    platform TEXT NOT NULL CHECK(length(trim(platform)) > 0),
    city TEXT,
    query TEXT,
    work_mode TEXT,
    resume_path TEXT,
    hard_conditions TEXT NOT NULL CHECK(json_valid(hard_conditions)),
    status TEXT NOT NULL CHECK(status IN ('active', 'paused')),
    version INTEGER NOT NULL CHECK(typeof(version) = 'integer' AND version >= 1),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer')
);

CREATE TABLE IF NOT EXISTS goal_versions (
    goal_id TEXT NOT NULL REFERENCES goals(id),
    version INTEGER NOT NULL CHECK(typeof(version) = 'integer' AND version >= 1),
    hard_conditions TEXT NOT NULL CHECK(json_valid(hard_conditions)),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer'),
    PRIMARY KEY (goal_id, version)
);
