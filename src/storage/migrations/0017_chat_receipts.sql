-- YS-21：上下文对话确认成功回执与幂等。
-- 只记录成功提交的回执；取消 / 预览失败零写入。编号锁定 0017。
-- 时间统一 UTC 整数秒；saved_version 必须恰好比 base_version 大 1，
-- 保证一次确认只产生一个新目标版本，重放返回原回执而不是再升版。
CREATE TABLE IF NOT EXISTS goal_change_receipts (
    request_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(request_id)) > 0),
    preview_id TEXT NOT NULL UNIQUE CHECK(length(trim(preview_id)) > 0),
    goal_id TEXT NOT NULL REFERENCES goals(id),
    payload_hash TEXT NOT NULL CHECK(length(payload_hash) = 64),
    base_version INTEGER NOT NULL
        CHECK(typeof(base_version) = 'integer' AND base_version >= 1),
    saved_version INTEGER NOT NULL
        CHECK(typeof(saved_version) = 'integer' AND saved_version >= 1),
    saved_at INTEGER NOT NULL CHECK(typeof(saved_at) = 'integer'),
    CHECK(saved_version = base_version + 1)
);

CREATE INDEX IF NOT EXISTS goal_change_receipts_by_goal
    ON goal_change_receipts(goal_id, saved_version);
