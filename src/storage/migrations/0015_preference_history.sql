-- YS-17：结构化记忆与偏好。编号锁定 0015（0014 留给并行分支）。
-- 记忆只表示某个目标下的软偏好，不写硬条件、不按岗位跨目标广播。
-- 每行是一个修订；当前条目由「每个 entry_id 的最大 revision」决定。
-- 删除采用 tombstone：追加一条空值、置信度 0 的 confirmed 修订，
-- 保留历史供核对，但 list 不再返回；撤销首版则直接移除全部修订。
CREATE TABLE IF NOT EXISTS preference_history (
    goal_id TEXT NOT NULL REFERENCES goals(id),
    entry_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision > 0),
    pref_key TEXT NOT NULL,
    pref_value TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('confirmed', 'inferred')),
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    feedback_id TEXT,
    confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
    observed_at INTEGER NOT NULL CHECK(typeof(observed_at) = 'integer'),
    PRIMARY KEY(goal_id, entry_id, revision),
    CHECK(kind = 'confirmed' OR feedback_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS pref_lookup
    ON preference_history(goal_id, pref_key, observed_at);

-- 学习开关是全局用户设置，默认关闭；enabled_at 用于拒绝关闭期间或
-- 更早产生的迟到反馈，避免重新开启时回放旧行为。
CREATE TABLE IF NOT EXISTS preference_settings (
    scope TEXT PRIMARY KEY NOT NULL,
    learning INTEGER NOT NULL CHECK(learning IN (0, 1)),
    enabled_at INTEGER CHECK(enabled_at IS NULL OR typeof(enabled_at) = 'integer'),
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    CHECK(learning = 1 OR enabled_at IS NULL)
);

INSERT OR IGNORE INTO preference_settings(scope, learning, enabled_at, updated_at)
    VALUES('global', 0, NULL, CAST(strftime('%s', 'now') AS INTEGER));
