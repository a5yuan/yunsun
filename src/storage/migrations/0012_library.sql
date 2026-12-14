-- YS-24-A：历史岗位检索底座。
-- 公司名是可重建的查询投影：只从岗位快照的 fields_json.company 提取，
-- 缺失或空值不写，读取时由服务层按空字符串处理。job_id 外键级联删除，
-- stage / discard 替换 jobs 时不会留下孤儿投影。
CREATE TABLE job_company_index (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    company TEXT NOT NULL
);

CREATE INDEX idx_job_company_index_company
    ON job_company_index(company COLLATE NOCASE);

-- 岗位库按 updated_at DESC, id DESC 翻页；job_occurrences 按 job_id 取快照。
CREATE INDEX idx_jobs_library_order
    ON jobs(updated_at DESC, id DESC);

CREATE INDEX idx_job_occurrences_job
    ON job_occurrences(job_id, file_key, row_no);

-- 从现有候选区回填。同一岗位多份 occurrence 内容应一致（冲突内容会被
-- YS-09 判为 unrecognized 并阻断切换）；这里取非空公司名的最小值，
-- 保证重复执行/多来源时结果确定，不猜缺失值。
INSERT OR IGNORE INTO job_company_index(job_id, company)
SELECT job_id, MIN(company)
FROM (
    SELECT o.job_id AS job_id,
           CASE WHEN json_valid(o.fields_json)
                THEN CASE WHEN json_type(o.fields_json, '$.company') = 'text'
                          THEN json_extract(o.fields_json, '$.company')
                     END
           END AS company
    FROM job_occurrences o
)
WHERE company IS NOT NULL
  AND length(trim(company)) > 0
GROUP BY job_id;
