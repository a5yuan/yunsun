-- YS-09-A：岗位与复核历史的候选区。
-- jobs 保存按平台 + 稳定标识去重后的岗位；job_occurrences 只记录文件位置。
-- job_reviews 每个岗位一行，草稿与明确提交分开存放。
-- history_route 在 YS-09-B 切换时才会写入；A 切片只建表。
CREATE TABLE jobs (
    id TEXT PRIMARY KEY NOT NULL,
    platform TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer'),
    UNIQUE(platform, source_id)
);

CREATE TABLE job_occurrences (
    file_key TEXT NOT NULL,
    row_no INTEGER NOT NULL CHECK(row_no >= 0),
    job_id TEXT NOT NULL REFERENCES jobs(id),
    fields_json TEXT NOT NULL,
    PRIMARY KEY(file_key, row_no)
);

CREATE TABLE job_reviews (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(id),
    drafted INTEGER NOT NULL DEFAULT 0 CHECK(drafted IN (0,1)),
    submitted INTEGER NOT NULL DEFAULT 0 CHECK(submitted IN (0,1)),
    review_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer')
);

CREATE TABLE history_route (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    writer TEXT NOT NULL CHECK(writer IN ('legacy','sqlite')),
    batch_id TEXT NOT NULL,
    changed_at INTEGER NOT NULL CHECK(typeof(changed_at)='integer')
);
