-- YS-27-A：批量复核与投递工作台的结构。编号锁定 0013。
-- workbench_batches 冻结一次请求的 (request_id, action, job_ids)；
-- workbench_items 记录逐项内部处理结果，供重复请求只读回放；
-- job_favorites 是独立的收藏关系，取消收藏不删除岗位。
--
-- job_id 故意不加外键：工作台明细是「请求当时要处理哪些岗位」的审计记录。
--   1) 未知岗位必须以 failed/NOT_FOUND 落库，否则回放会悄悄丢掉这一项；
--   2) YS-09 重新 stage 时会 DELETE FROM jobs，外键会阻断切换或级联抹掉明细。
-- 岗位是否存在仍由服务层在逐项校验时以 jobs 表为准。job_id 由平台 + 稳定
-- 标识哈希得到（history_migration._job_id），重新导入后保持同一个值。

CREATE TABLE workbench_batches (
    request_id TEXT PRIMARY KEY NOT NULL
        CHECK(length(trim(request_id)) > 0 AND length(request_id) <= 128),
    action TEXT NOT NULL CHECK(action IN ('review', 'favorite', 'prepare', 'enqueue')),
    job_ids_json TEXT NOT NULL
        CHECK(json_valid(job_ids_json) AND json_type(job_ids_json) = 'array'),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer')
);

CREATE TABLE workbench_items (
    request_id TEXT NOT NULL
        REFERENCES workbench_batches(request_id) ON DELETE CASCADE,
    job_id TEXT NOT NULL CHECK(length(trim(job_id)) > 0),
    action TEXT NOT NULL CHECK(action IN ('review', 'favorite', 'prepare', 'enqueue')),
    result TEXT NOT NULL CHECK(result IN ('pending', 'done', 'skipped', 'failed')),
    reason TEXT,
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer'),
    CHECK((result = 'pending') = (reason IS NULL)),
    PRIMARY KEY (request_id, job_id)
);

-- 动作幂等与看板分桶都按 (岗位, 动作, 结果) 查存在性。
CREATE INDEX idx_workbench_items_job_action
    ON workbench_items(job_id, action, result);

CREATE TABLE job_favorites (
    job_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(job_id)) > 0),
    created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer')
);
