-- YS-09-B：按平台记录历史写入路由，并给候选区补批次标记。
-- 0003 的 history_route 是单行全局路由（singleton=1）；多平台并行后
-- 每个平台要能独立切换/回退，因此改成 platform 主键。A 切片从未写
-- 过历史路由，旧行若存在只可能来自手工试验，迁移时归到默认平台。
ALTER TABLE job_occurrences ADD COLUMN batch_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_job_occurrences_batch
    ON job_occurrences(batch_id);

ALTER TABLE history_route RENAME TO history_route_singleton;
CREATE TABLE history_route (
    platform TEXT PRIMARY KEY NOT NULL CHECK(length(trim(platform)) > 0),
    writer TEXT NOT NULL CHECK(writer IN ('legacy','sqlite')),
    batch_id TEXT NOT NULL,
    activated_at INTEGER NOT NULL CHECK(typeof(activated_at) = 'integer')
);
INSERT INTO history_route(platform, writer, batch_id, activated_at)
SELECT 'boss', writer, batch_id, changed_at FROM history_route_singleton;
DROP TABLE history_route_singleton;
