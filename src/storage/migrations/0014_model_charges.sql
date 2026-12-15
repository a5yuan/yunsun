-- YS-16：模型调用预算账本。编号锁定 0014。
-- 每一行是一次「预占 → 结算」尝试：request_id + attempt 唯一。
-- state=held 表示已从日/月/目标额度里预占但尚未拿到供应商结果；
-- unknown 表示外呼结果未知（保留占用，人工核账，不自动重发）；
-- settled 必须有 actual；released 表示明确未计费且允许后续尝试。
-- 金额单位统一为人民币微元整数，时间统一为 UTC 整数秒。
-- input_hash 只是请求摘要，简历与提示词正文永不入库。

CREATE TABLE model_charges (
	request_id TEXT NOT NULL,
	attempt INTEGER NOT NULL CHECK(attempt>0),
	goal_id TEXT NOT NULL REFERENCES goals(id),
	input_hash TEXT NOT NULL,
	provider TEXT NOT NULL,
	model TEXT NOT NULL,
	started_at INTEGER NOT NULL,
	held INTEGER NOT NULL CHECK(held>=0),
	actual INTEGER CHECK(actual>=0),
	state TEXT NOT NULL CHECK(state IN ('held','unknown','settled','released')),
	PRIMARY KEY(request_id,attempt),
	CHECK((state='settled')=(actual IS NOT NULL))
);
CREATE INDEX charges_time ON model_charges(started_at);
CREATE INDEX charges_goal ON model_charges(goal_id);
