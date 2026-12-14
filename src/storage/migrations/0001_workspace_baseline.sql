-- YS-08：只登记工作台库的结构版本，不建任何业务表。
-- goals / jobs 等表由后续工单（YS-10、YS-09）设计，避免本单抢跑。
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY CHECK(version > 0),
    checksum TEXT NOT NULL CHECK(length(checksum) = 64),
    applied_at INTEGER NOT NULL CHECK(typeof(applied_at) = 'integer')
);
