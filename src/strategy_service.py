"""YS-28：按目标生效的求职策略（broad / balanced / precise）。

策略只改变软偏好排序范围与推荐覆盖，不放宽硬条件、目标优先级、权限或预算。

- 策略与 ``goal_versions`` 一一对应；历史缺行按默认 ``balanced`` 读取。
- 设置策略沿用目标版本事务：核对 ``expected_version``，写入新目标版本与
  新版本策略，并在同一事务把活动计划标为 ``obsolete``（旧计划待复核）。
- 目标硬条件升版时由 :meth:`GoalService.patch` 继承前版策略。
- 排序规则先隔离明确违反硬条件的岗位，信息不足单列待核实，其余按软偏好
  与查询匹配打分，再按策略范围（阈值 + 覆盖比例）截取。无分析预算时直接
  返回规则排序，不标记任何需要模型分析的岗位。

表结构由 ``src/storage/migrations/0018_strategy.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from src import app_paths
from src.preference_service import PreferenceService
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

STRATEGIES = ("broad", "balanced", "precise")
DEFAULT_STRATEGY = "balanced"

# 策略范围：阈值与覆盖比例都随 broad -> balanced -> precise 收紧，
# 同一批岗位的推荐集合因此满足 broad >= balanced >= precise。
STRATEGY_RANGES: dict[str, dict[str, Any]] = {
    "broad": {"min_score": 0, "coverage": 1.0, "analysis_depth": "basic"},
    "balanced": {"min_score": 50, "coverage": 0.75, "analysis_depth": "standard"},
    "precise": {"min_score": 65, "coverage": 0.5, "analysis_depth": "deep"},
}

# 与 job.match 技能保持同一套硬条件字段别名。
_FIELD_ALIASES = {
    "city": "location",
    "degree": "degree",
    "experience": "experience",
    "salary": "salary",
    "title": "title",
    "company": "company",
}

_QUERY_SPLIT = re.compile(r"[\s,，、/]+")


class StrategyError(Exception):
    """带稳定错误码的策略失败。API 层按 ``code`` 分支，不解析文案。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = dict(extra or {})


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StrategyError("INVALID_FIELD", f"{field} 必须是非空字符串")
    return value.strip()


def _positive_int(value: Any, field: str, *, allow_str: bool = False) -> int:
    if allow_str and isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise StrategyError("INVALID_FIELD", f"{field} 必须是正整数")
        value = int(text)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise StrategyError("INVALID_FIELD", f"{field} 必须是正整数")
    return value


def _strategy_name(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in STRATEGIES:
        raise StrategyError(
            "INVALID_FIELD",
            f"strategy 只允许 {' / '.join(STRATEGIES)}",
        )
    return value.strip()


def _budget(value: Any) -> int:
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise StrategyError("INVALID_FIELD", "budget 必须是非负整数")
    return value


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _contains(want: Any, actual: Any) -> bool:
    if isinstance(want, str) and isinstance(actual, str):
        needle = want.strip()
        haystack = actual.strip()
        return bool(needle) and (needle in haystack or haystack in needle)
    if isinstance(want, list) and isinstance(actual, list):
        return bool(
            {str(item).strip() for item in want if str(item).strip()}
            & {str(item).strip() for item in actual if str(item).strip()}
        )
    return want == actual


def _job_value(job: dict[str, Any], key: str) -> Any:
    alias = _FIELD_ALIASES.get(key, key)
    for name in (alias, key):
        if name in job and _present(job.get(name)):
            return job.get(name)
    return None


def _job_id(job: dict[str, Any], index: int) -> str:
    for key in ("id", "job_id"):
        value = job.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"job-{index}"


def _preference_entries(preferences: Iterable[Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in preferences:
        if item is None:
            continue
        if not isinstance(item, dict):
            raise StrategyError("INVALID_FIELD", "preferences 的每一项必须是对象")
        if item.get("usable") is False:
            continue
        key = _required_text(
            item.get("key", item.get("pref_key")), "preferences.key"
        )
        value = _required_text(
            item.get("value", item.get("pref_value")), "preferences.value"
        )
        raw_weight = item.get("weight", item.get("current_confidence", 1.0))
        if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
            raise StrategyError("INVALID_FIELD", "preferences.weight 必须是数字")
        weight = max(0.0, float(raw_weight))
        entries.append({"key": key, "value": value, "weight": weight})
    return entries


def _rule_score(
    goal: dict[str, Any],
    job: dict[str, Any],
    preferences: list[dict[str, Any]],
) -> tuple[int, list[dict[str, Any]]]:
    score = 50
    reasons: list[dict[str, Any]] = []

    query = goal.get("query")
    title = job.get("title")
    skills = job.get("skills")
    skill_text = (
        "、".join(str(item) for item in skills)
        if isinstance(skills, list)
        else str(skills or "")
    )
    if isinstance(query, str) and query.strip():
        for token in _QUERY_SPLIT.split(query.strip()):
            if not token:
                continue
            if isinstance(title, str) and token in title:
                score += 20
                reasons.append(
                    {"text": f"岗位标题包含目标关键词 {token}", "field": "job.title"}
                )
                break
            if token in skill_text:
                score += 10
                reasons.append(
                    {"text": f"岗位技能包含目标关键词 {token}", "field": "job.skills"}
                )
                break

    city = goal.get("city")
    location = _job_value(job, "city")
    if (
        isinstance(city, str)
        and city.strip()
        and _present(location)
        and _contains(city, location)
    ):
        score += 5
        reasons.append(
            {"text": f"岗位地点与目标城市 {city.strip()} 一致", "field": "job.location"}
        )

    for entry in preferences:
        actual = _job_value(job, entry["key"])
        if not _present(actual):
            continue
        if _contains(entry["value"], actual):
            score += max(1, int(round(15 * entry["weight"])))
            reasons.append(
                {
                    "text": f"软偏好 {entry['key']} 符合：{entry['value']}",
                    "field": f"job.{entry['key']}",
                }
            )

    return max(0, min(100, score)), reasons


def rank_jobs(
    goal: dict[str, Any],
    jobs: Iterable[dict[str, Any]],
    strategy: str,
    *,
    preferences: Iterable[Any] = (),
    budget: int | None = None,
) -> dict[str, Any]:
    """纯规则排序：硬条件明确不符排除，信息不足待核实，其余按策略范围截取。"""
    if not isinstance(goal, dict):
        raise StrategyError("INVALID_FIELD", "goal 必须是对象")
    name = _strategy_name(strategy)
    profile = STRATEGY_RANGES[name]
    entries = _preference_entries(preferences)
    analysis_budget = _budget(budget)

    hard = goal.get("hard_conditions")
    hard = hard if isinstance(hard, dict) else {}

    excluded: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []

    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise StrategyError("INVALID_FIELD", "jobs 的每一项必须是对象")
        job_id = _job_id(job, index)
        missing: list[str] = []
        mismatches: list[dict[str, Any]] = []
        for key in sorted(str(item) for item in hard):
            want = hard.get(key)
            if not _present(want):
                continue
            field = _FIELD_ALIASES.get(key, key)
            actual = _job_value(job, key)
            if not _present(actual):
                missing.append(f"job.{field}")
                continue
            if not _contains(want, actual):
                mismatches.append(
                    {
                        "key": key,
                        "field": f"job.{field}",
                        "wanted": want,
                        "actual": actual,
                    }
                )
        if mismatches:
            excluded.append(
                {"job_id": job_id, "job": job, "mismatches": mismatches}
            )
            continue
        score, reasons = _rule_score(goal, job, entries)
        if missing:
            unknown.append(
                {
                    "job_id": job_id,
                    "job": job,
                    "missing": missing,
                    "score": score,
                    "reasons": reasons,
                }
            )
            continue
        eligible.append(
            {
                "job_id": job_id,
                "job": job,
                "score": score,
                "reasons": reasons,
            }
        )

    eligible.sort(key=lambda item: (-item["score"], item["job_id"]))
    qualified = [
        item for item in eligible if item["score"] >= int(profile["min_score"])
    ]
    coverage = float(profile["coverage"])
    limit = len(qualified)
    if qualified and coverage < 1.0:
        limit = max(1, math.ceil(len(qualified) * coverage))
    ranked = qualified[:limit]

    for item in ranked:
        item["analysis"] = False
    if analysis_budget > 0:
        for item in ranked[:analysis_budget]:
            item["analysis"] = True
    analysis_jobs = [item["job_id"] for item in ranked if item["analysis"]]

    excluded.sort(key=lambda item: item["job_id"])
    unknown.sort(key=lambda item: (-item["score"], item["job_id"]))

    return {
        "strategy": name,
        "profile": dict(profile),
        "ranking_mode": "rules" if analysis_budget == 0 else "rules_with_budget",
        "analysis_budget": analysis_budget,
        "analysis_jobs": analysis_jobs,
        "excluded": excluded,
        "unknown": unknown,
        "ranked": ranked,
    }


class StrategyService:
    """目标求职策略的唯一读写入口；实例可按需新建，数据只落在工作台库。"""

    def __init__(self) -> None:
        self._ready_path: str | None = None

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise StrategyError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
                extra={"detail": result.get("detail", "")},
            )
        self._ready_path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        connection = sqlite3.connect(
            self._db_path(),
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys = ON")
            enabled = connection.execute("PRAGMA foreign_keys").fetchone()
            if not enabled or enabled[0] != 1:
                raise StrategyError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except StrategyError:
                raise
            except sqlite3.Error as exc:
                raise StrategyError(
                    "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
                ) from exc
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StrategyError(
                    "DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503
                ) from exc
            try:
                yield connection
            except BaseException:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            else:
                try:
                    connection.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise StrategyError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def get(self, goal_id: str, version: Any = None) -> dict[str, Any]:
        """读取目标版本的策略；历史缺行默认 balanced。"""
        goal_id = _required_text(goal_id, "goal_id")
        requested = (
            None
            if version is None
            else _positive_int(version, "version", allow_str=True)
        )
        with self._connect() as connection:
            goal = connection.execute(
                "SELECT version FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if goal is None:
                raise StrategyError("NOT_FOUND", "目标不存在", status_code=404)
            current_version = int(goal["version"])
            target = current_version if requested is None else requested
            row = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = ?",
                (goal_id, target),
            ).fetchone()
        return {
            "goal_id": goal_id,
            "version": target,
            "strategy": str(row["strategy"]) if row is not None else DEFAULT_STRATEGY,
            "current_version": current_version,
        }

    def set_strategy(
        self, goal_id: str, expected_version: Any, strategy: Any
    ) -> dict[str, Any]:
        """写入新版本策略；版本冲突 409，同事务废弃旧活动计划。"""
        goal_id = _required_text(goal_id, "goal_id")
        expected = _positive_int(expected_version, "expected_version")
        name = _strategy_name(strategy)
        with self._transaction() as connection:
            goal = connection.execute(
                "SELECT version, hard_conditions FROM goals WHERE id = ?",
                (goal_id,),
            ).fetchone()
            if goal is None:
                raise StrategyError("NOT_FOUND", "目标不存在", status_code=404)
            current = int(goal["version"])
            if expected != current:
                raise StrategyError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": current},
                )
            stored = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = ?",
                (goal_id, current),
            ).fetchone()
            previous = (
                str(stored["strategy"]) if stored is not None else DEFAULT_STRATEGY
            )
            if previous == name:
                return {
                    "goal_id": goal_id,
                    "version": current,
                    "previous_version": current,
                    "strategy": name,
                    "previous_strategy": previous,
                    "changed": False,
                    "needs_review_plans": [],
                    "review_required": False,
                }

            next_version = current + 1
            now = int(time.time())
            connection.execute(
                "INSERT INTO goal_versions("
                "goal_id, version, hard_conditions, created_at"
                ") VALUES(?, ?, ?, ?)",
                (goal_id, next_version, goal["hard_conditions"], now),
            )
            connection.execute(
                "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                "VALUES(?, ?, ?)",
                (goal_id, next_version, name),
            )
            plans = connection.execute(
                "SELECT id FROM goal_plans WHERE goal_id = ? "
                "AND state IN ('ready', 'running', 'paused') ORDER BY id",
                (goal_id,),
            ).fetchall()
            connection.execute(
                "UPDATE goal_plans SET state = 'obsolete' "
                "WHERE goal_id = ? AND state IN ('ready', 'running', 'paused')",
                (goal_id,),
            )
            updated = connection.execute(
                "UPDATE goals SET version = ?, updated_at = ? "
                "WHERE id = ? AND version = ?",
                (next_version, now, goal_id, current),
            )
            if updated.rowcount != 1:
                raise StrategyError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": current},
                )
        return {
            "goal_id": goal_id,
            "version": next_version,
            "previous_version": current,
            "strategy": name,
            "previous_strategy": previous,
            "changed": True,
            "needs_review_plans": [str(row["id"]) for row in plans],
            "review_required": bool(plans),
        }

    def rank(
        self,
        goal_id: str,
        jobs: Iterable[dict[str, Any]],
        *,
        version: Any = None,
        preferences: Iterable[Any] | None = None,
        budget: int | None = None,
    ) -> dict[str, Any]:
        """按目标当前（或指定）版本的策略排序一批岗位。"""
        goal_id = _required_text(goal_id, "goal_id")
        requested = (
            None
            if version is None
            else _positive_int(version, "version", allow_str=True)
        )
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if row is None:
                raise StrategyError("NOT_FOUND", "目标不存在", status_code=404)
            current_version = int(row["version"])
            target = current_version if requested is None else requested
            strategy_row = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = ?",
                (goal_id, target),
            ).fetchone()
            strategy = (
                str(strategy_row["strategy"])
                if strategy_row is not None
                else DEFAULT_STRATEGY
            )
        goal = {
            "id": row["id"],
            "title": row["title"],
            "platform": row["platform"],
            "city": row["city"],
            "query": row["query"],
            "work_mode": row["work_mode"],
            "resume_path": row["resume_path"],
            "hard_conditions": json.loads(row["hard_conditions"]),
            "status": row["status"],
            "version": current_version,
        }
        if preferences is None:
            preferences = PreferenceService().ranked(goal_id)
        result = rank_jobs(
            goal, jobs, strategy, preferences=preferences, budget=budget
        )
        result["goal_id"] = goal_id
        result["version"] = target
        result["current_version"] = current_version
        return result
