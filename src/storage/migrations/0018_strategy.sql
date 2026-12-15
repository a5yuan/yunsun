-- YS-28：按目标版本的求职策略（broad / balanced / precise）。
-- 策略与 goal_versions 一一对应，历史缺行按 balanced 读取；策略变更通过
-- StrategyService 追加目标版本，目标硬条件升版时继承前版策略。
CREATE TABLE IF NOT EXISTS goal_search_strategy (
    goal_id TEXT NOT NULL,
    version INTEGER NOT NULL
        CHECK(typeof(version) = 'integer' AND version >= 1),
    strategy TEXT NOT NULL
        CHECK(strategy IN ('broad', 'balanced', 'precise')),
    PRIMARY KEY (goal_id, version),
    FOREIGN KEY (goal_id, version)
        REFERENCES goal_versions(goal_id, version)
);
