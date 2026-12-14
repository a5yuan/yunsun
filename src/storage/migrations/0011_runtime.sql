-- YS-14（A 切片）：桌面运行生命周期事实表。
-- 编号锁定 0011。只记运行事实，时间一律 UTC 整数秒；关窗偏好仍写 config.yaml。
-- runtime_single_live 用常量表达式唯一索引保证同一时刻最多一条未结束运行；
-- 进程锁之外再加一道数据库闸门，第二实例不可能登记出第二套内核。
CREATE TABLE IF NOT EXISTS runtime_runs (
    id TEXT PRIMARY KEY NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('starting','active','stopping','stopped','interrupted')),
    started_at INTEGER NOT NULL,
    stop_requested_at INTEGER,
    ended_at INTEGER,
    exit_reason TEXT,
    CHECK((phase IN ('stopped','interrupted'))=(ended_at IS NOT NULL)),
    CHECK(phase<>'stopping' OR stop_requested_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS runtime_single_live ON runtime_runs((1))
    WHERE phase IN ('starting','active','stopping');
