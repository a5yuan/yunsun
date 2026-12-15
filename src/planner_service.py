"""YS-19：单主控生成计划与重规划。

一个目标同一时刻只允许一份活动计划。调度器在首次开始、计划到期、有效反馈
或上游任务完成时投递唯一事件；本服务合并同目标待处理事件、忽略本计划自身的
完成通知，并且在「没有新输入且未到期」时**不调用模型网关**。

边界：

- 提案由模型网关的 ``plan`` 能力产生，只喂当前版本硬条件、授权候选摘要和
  有效偏好；解析或校验失败一律 ``INVALID_PLAN``，整份不执行、不落库。
- 程序校验步数上限、技能注册表、候选归属、目标版本和依赖无环；任一步非法
  整份拒绝。
- 执行前重读目标、预算、全局暂停位；步骤任务按 ``plan_runs`` 复用，已完成
  步骤不重跑；版本变化或新事件把旧计划置 ``obsolete``，迟到结果丢弃。
- 匹配结果由 :class:`SkillRunner` 经 :class:`EvaluationService` 保存，本服务
  不直接写评估表。

表结构由 ``src/storage/migrations/0016_plans.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths, skill_catalog
from src.approval_service import ApprovalService
from src.model_gateway import GatewayError, ModelGateway
from src.preference_service import PreferenceError, PreferenceService
from src.skill_catalog import SkillError
from src.skill_runner import SkillRunner
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

MAX_STEPS = 20
DEFAULT_DUE_SECONDS = 86400
CAPABILITY = "plan"
PROMPT_VERSION = "ys19-plan.v1"
MAX_OUTPUT = 2000

ACTIVE_STATES = ("ready", "running", "paused")
TERMINAL_STATES = ("obsolete", "done", "failed")

# 本计划自身的完成通知不能反过来触发新一轮生成。
COMPLETION_CAUSES = frozenset(
    {"plan_done", "plan.done", "plan_completed", "plan.completed"}
)
# 这些原因即使没有候选也代表新输入（例如用户显式开始/反馈）。
NEW_INPUT_CAUSES = frozenset(
    {"start", "due", "feedback", "upstream_completed", "upstream.done", "manual"}
)
# 只用于空闲巡检：既不是新输入，也不会触发网关。
IDLE_CAUSES = frozenset({"tick", "idle"})

logger = logging.getLogger(__name__)


class PlannerError(Exception):
    """带稳定错误码的计划失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _text(value: Any, field: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise PlannerError("INVALID_FIELD", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        raise PlannerError("INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise PlannerError("INVALID_FIELD", f"{field} 不能为空")
        return None
    return text


def _integer(value: Any, field: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise PlannerError("INVALID_FIELD", f"{field} 必须是 >= {minimum} 的整数")
    return value


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _invalid(message: str, path: str, **extra: Any) -> PlannerError:
    return PlannerError(
        "INVALID_PLAN",
        message,
        status_code=422,
        extra={"stage": "validate", "path": path, **extra},
    )


def _parse_proposal(raw: Any) -> dict[str, Any]:
    """把模型输出解析为对象；代码围栏与前后空白容忍，其余一律拒绝。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise PlannerError(
                "INVALID_PLAN",
                "提案不是合法 JSON",
                status_code=422,
                extra={"stage": "parse"},
            ) from exc
        if isinstance(parsed, dict):
            return parsed
    raise PlannerError(
        "INVALID_PLAN",
        "提案必须是 JSON 对象",
        status_code=422,
        extra={"stage": "parse"},
    )


def _has_cycle(graph: dict[str, list[str]]) -> str | None:
    """返回成环的步骤 ID；无环返回 None。"""
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str) -> str | None:
        if node in done:
            return None
        if node in visiting:
            return node
        visiting.add(node)
        for parent in graph.get(node, []):
            found = visit(parent)
            if found is not None:
                return found
        visiting.remove(node)
        done.add(node)
        return None

    for node in graph:
        found = visit(node)
        if found is not None:
            return found
    return None


class PlannerService:
    """计划生成、校验、执行与重规划的唯一入口。"""

    def __init__(
        self,
        *,
        gateway: ModelGateway | None = None,
        skill_runner: SkillRunner | None = None,
        preferences: PreferenceService | None = None,
        approvals: ApprovalService | None = None,
        clock: Callable[[], int] | None = None,
        due_seconds: int = DEFAULT_DUE_SECONDS,
    ) -> None:
        self._gateway = gateway if gateway is not None else ModelGateway()
        self._skill_runner = skill_runner if skill_runner is not None else SkillRunner()
        self._preferences = preferences if preferences is not None else PreferenceService()
        self._approvals = approvals if approvals is not None else ApprovalService()
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._due_seconds = max(1, int(due_seconds))
        self._pending: dict[str, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._ready_path: str | None = None

    # ── 存储管线 ──────────────────────────────────────────────────────

    def _now(self) -> int:
        return int(self._clock())

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise PlannerError(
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
                raise PlannerError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except PlannerError:
                raise
            except sqlite3.Error as exc:
                raise PlannerError(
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
                raise PlannerError(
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
                    raise PlannerError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    # ── 读取 ──────────────────────────────────────────────────────────

    @staticmethod
    def _plan(row: sqlite3.Row, runs: dict[str, str] | None = None) -> dict[str, Any]:
        data = json.loads(row["steps_json"])
        if isinstance(data, dict):
            steps = data.get("steps") or []
            rationale = data.get("rationale")
        else:
            steps = data
            rationale = None
        return {
            "id": row["id"],
            "goalId": row["goal_id"],
            "goalVersion": int(row["goal_version"]),
            "eventId": row["event_id"],
            "state": row["state"],
            "createdAt": int(row["created_at"]),
            "dueAt": int(row["due_at"]),
            "steps": steps,
            "rationale": rationale,
            "runs": dict(runs or {}),
        }

    def _runs(self, connection: sqlite3.Connection, plan_id: str) -> dict[str, str]:
        rows = connection.execute(
            "SELECT step_id, task_id FROM plan_runs WHERE plan_id = ? ORDER BY step_id",
            (plan_id,),
        ).fetchall()
        return {row["step_id"]: row["task_id"] for row in rows}

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        plan_id = _text(plan_id, "plan_id")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                return None
            return self._plan(row, self._runs(connection, plan_id))

    def list_plans(self, goal_id: str) -> list[dict[str, Any]]:
        goal_id = _text(goal_id, "goal_id")
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if exists is None:
                raise PlannerError("NOT_FOUND", "目标不存在", status_code=404)
            rows = connection.execute(
                "SELECT * FROM goal_plans WHERE goal_id = ? "
                "ORDER BY created_at DESC, id DESC",
                (goal_id,),
            ).fetchall()
            runs = {row["id"]: self._runs(connection, row["id"]) for row in rows}
        return [self._plan(row, runs[row["id"]]) for row in rows]

    def _goal(self, connection: sqlite3.Connection, goal_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM goals WHERE id = ?", (goal_id,)
        ).fetchone()
        if row is None:
            raise PlannerError("NOT_FOUND", "目标不存在", status_code=404)
        return row

    def _existing_for_event(
        self, connection: sqlite3.Connection, goal_id: str, event_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM goal_plans WHERE goal_id = ? AND event_id = ?",
            (goal_id, event_id),
        ).fetchone()

    def _active(
        self, connection: sqlite3.Connection, goal_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM goal_plans WHERE goal_id = ? "
            "AND state IN ('ready', 'running', 'paused') "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (goal_id,),
        ).fetchone()

    # ── 事件入口 ──────────────────────────────────────────────────────

    @staticmethod
    def _event(body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise PlannerError("INVALID_REQUEST", "事件必须是对象")
        event_id = _text(body.get("eventId", body.get("event_id")), "eventId")
        goal_id = _text(body.get("goalId", body.get("goal_id")), "goalId")
        version = _integer(body.get("version"), "version", minimum=1)
        cause = _text(body.get("cause"), "cause")
        candidates = body.get("candidates")
        if candidates is None:
            candidates = []
        if not isinstance(candidates, list) or not all(
            isinstance(item, str) and item.strip() for item in candidates
        ):
            raise PlannerError("INVALID_FIELD", "candidates 必须是岗位 ID 数组")
        seen: set[str] = set()
        normalized: list[str] = []
        for item in candidates:
            key = item.strip()
            if key not in seen:
                seen.add(key)
                normalized.append(key)
        return {
            "eventId": event_id,
            "goalId": goal_id,
            "version": version,
            "cause": cause,
            "candidates": normalized,
            "planId": body.get("planId", body.get("plan_id")),
        }

    def on_event(self, body: Any) -> dict[str, Any]:
        """调度器事件入口：合并、去重、按需生成，空闲时不调网关。"""
        event = self._event(body)
        if event["cause"] in COMPLETION_CAUSES:
            return {
                "ok": True,
                "generated": False,
                "ignored": True,
                "reason": "own_completion",
                "planId": event["planId"],
            }
        if self._approvals.paused():
            raise PlannerError(
                "PAUSED", "已全局暂停，计划不生成", status_code=409
            )

        with self._pending_lock:
            merged = self._merge_pending(event)
            with self._connect() as connection:
                goal = self._goal(connection, merged["goalId"])
                if goal["status"] != "active":
                    raise PlannerError("GOAL_PAUSED", "目标已暂停", status_code=409)
                if int(goal["version"]) != merged["version"]:
                    raise PlannerError(
                        "STALE_GOAL",
                        "目标版本已变化，请刷新后重新生成计划",
                        status_code=409,
                        extra={"currentVersion": int(goal["version"])},
                    )
                replay = self._existing_for_event(
                    connection, merged["goalId"], merged["eventId"]
                )
                if replay is not None:
                    self._pending.pop(merged["goalId"], None)
                    return {
                        "ok": True,
                        "generated": False,
                        "replayed": True,
                        "plan": self._plan(
                            replay, self._runs(connection, replay["id"])
                        ),
                    }
                active = self._active(connection, merged["goalId"])
                now = self._now()
                has_input = bool(merged["candidates"]) or (
                    merged["cause"] in NEW_INPUT_CAUSES
                )
                if active is None and not has_input:
                    self._pending.pop(merged["goalId"], None)
                    return {
                        "ok": True,
                        "generated": False,
                        "plan": None,
                        "waiting": "idle",
                    }
                if (
                    active is not None
                    and not has_input
                    and now < int(active["due_at"])
                ):
                    self._pending.pop(merged["goalId"], None)
                    return {
                        "ok": True,
                        "generated": False,
                        "plan": self._plan(
                            active, self._runs(connection, active["id"])
                        ),
                        "waiting": "no_new_input",
                    }
                if not merged["candidates"]:
                    # 没有授权候选就没有可校验的步骤，不浪费一次模型调用；
                    # 等调度器投递带候选的事件。
                    self._pending.pop(merged["goalId"], None)
                    return {
                        "ok": True,
                        "generated": False,
                        "plan": (
                            self._plan(active, self._runs(connection, active["id"]))
                            if active is not None
                            else None
                        ),
                        "waiting": "no_candidates",
                    }

            try:
                plan = self.generate(
                    merged["goalId"],
                    merged["version"],
                    merged["eventId"],
                    merged["candidates"],
                )
            finally:
                self._pending.pop(merged["goalId"], None)
            return {"ok": True, "generated": True, "plan": plan}

    def _merge_pending(self, event: dict[str, Any]) -> dict[str, Any]:
        """同目标未处理事件合并：最新事件 ID/原因，候选取并集。"""
        previous = self._pending.get(event["goalId"])
        if previous is None:
            merged = dict(event)
        else:
            merged = {
                **event,
                "candidates": list(
                    dict.fromkeys(event["candidates"] + previous["candidates"])
                ),
            }
        self._pending[event["goalId"]] = merged
        return merged

    def tick(self, goal_id: str | None = None, *, now: int | None = None) -> dict[str, Any]:
        """空闲巡检：只看活动计划是否到期，不调用网关。

        到期重规划由调度器投递带候选的 ``due`` 事件完成；巡检本身永不生成，
        因此空闲 N 次 tick 的供应商调用恒为 0。
        """
        moment = self._now() if now is None else _integer(now, "now", minimum=0)
        with self._connect() as connection:
            if goal_id is None:
                goals = connection.execute(
                    "SELECT id FROM goals ORDER BY id"
                ).fetchall()
                goal_ids = [row["id"] for row in goals]
            else:
                goal_ids = [_text(goal_id, "goal_id")]
            plans: list[dict[str, Any]] = []
            for key in goal_ids:
                row = self._active(connection, key)
                if row is None:
                    continue
                plans.append(
                    {
                        "goalId": key,
                        "planId": row["id"],
                        "dueAt": int(row["due_at"]),
                        "due": moment >= int(row["due_at"]),
                    }
                )
        return {
            "ok": True,
            "generated": False,
            "plans": plans,
            "waiting": [item for item in plans if item["due"]],
        }

    # ── 生成与校验 ────────────────────────────────────────────────────

    def _candidate_summaries(
        self, connection: sqlite3.Connection, candidates: list[str]
    ) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for job_id in candidates:
            head = connection.execute(
                "SELECT id, platform, title FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if head is None:
                raise PlannerError(
                    "INVALID_PLAN",
                    f"候选岗位不存在: {job_id}",
                    status_code=422,
                    extra={"stage": "generate", "path": "/candidates"},
                )
            fields: dict[str, Any] = {}
            occurrence = connection.execute(
                "SELECT fields_json FROM job_occurrences WHERE job_id = ? "
                "ORDER BY file_key, row_no LIMIT 1",
                (job_id,),
            ).fetchone()
            if occurrence is not None:
                try:
                    value = json.loads(occurrence["fields_json"])
                except (TypeError, ValueError):
                    value = None
                if isinstance(value, dict):
                    fields = value
            summaries.append(
                {
                    "jobId": head["id"],
                    "platform": head["platform"],
                    "title": head["title"],
                    "location": fields.get("location"),
                    "salary": fields.get("salary"),
                    "degree": fields.get("degree"),
                    "experience": fields.get("experience"),
                    "skills": fields.get("skills"),
                }
            )
        return summaries

    def _payload(self, goal: sqlite3.Row, candidates: list[str]) -> dict[str, Any]:
        with self._connect() as connection:
            summaries = self._candidate_summaries(connection, candidates)
        try:
            preferences = self._preferences.ranked(goal["id"])
        except PreferenceError as exc:
            raise PlannerError(
                exc.code,
                "偏好读取失败，计划不生成",
                status_code=exc.status_code,
                extra={**exc.extra, "stage": "generate"},
            ) from exc
        valid_preferences = [
            {
                "key": item["key"],
                "value": item["value"],
                "kind": item["kind"],
                "weight": item["weight"],
            }
            for item in preferences
            if item.get("usable")
        ]
        return {
            "goal": {
                "goalId": goal["id"],
                "version": int(goal["version"]),
                "city": goal["city"],
                "query": goal["query"],
                "hardConditions": json.loads(goal["hard_conditions"]),
            },
            "candidates": summaries,
            "preferences": valid_preferences,
            "constraints": {
                "maxSteps": MAX_STEPS,
                "skills": _registered_skills(),
                "outputShape": {
                    "goalId": "string",
                    "version": "integer",
                    "steps": [
                        {
                            "id": "string",
                            "skill": "job.match",
                            "jobId": "string",
                            "after": ["step id"],
                        }
                    ],
                },
            },
        }

    def generate(
        self,
        goal_id: str,
        version: int,
        event_id: str,
        candidates: list[str],
        *,
        cause: str = "manual",
    ) -> dict[str, Any]:
        """调用模型网关生成提案；解析/校验失败时整份拒绝且不落库。"""
        goal_id = _text(goal_id, "goal_id")
        event_id = _text(event_id, "event_id")
        version = _integer(version, "version", minimum=1)
        if not isinstance(candidates, list):
            raise PlannerError("INVALID_FIELD", "candidates 必须是数组")
        normalized_candidates = sorted(
            {item.strip() for item in candidates if isinstance(item, str) and item.strip()}
        )
        if self._approvals.paused():
            raise PlannerError("PAUSED", "已全局暂停，计划不生成", status_code=409)

        with self._connect() as connection:
            goal = self._goal(connection, goal_id)
            if goal["status"] != "active":
                raise PlannerError("GOAL_PAUSED", "目标已暂停", status_code=409)
            if int(goal["version"]) != version:
                raise PlannerError(
                    "STALE_GOAL",
                    "目标版本已变化，请刷新后重新生成计划",
                    status_code=409,
                    extra={"currentVersion": int(goal["version"])},
                )
            replay = self._existing_for_event(connection, goal_id, event_id)
            if replay is not None:
                return self._plan(replay, self._runs(connection, replay["id"]))

        payload = self._payload(goal, normalized_candidates)
        request = {
            "requestId": self._request_id(goal_id, event_id),
            "goalId": goal_id,
            "version": version,
            "capability": CAPABILITY,
            "resumeVersion": str(goal["resume_path"] or "none"),
            "promptVersion": PROMPT_VERSION,
            "maxOutput": MAX_OUTPUT,
            "payload": payload,
        }
        try:
            response = self._gateway.invoke(request)
        except GatewayError as exc:
            if exc.code == "PROVIDER_UNAVAILABLE":
                # 明确未计费，最多再试一次；其他失败不重发（ADR-0008）。
                try:
                    response = self._gateway.invoke(
                        {**request, "requestId": request["requestId"] + "-retry"}
                    )
                except GatewayError as retry_exc:
                    raise PlannerError(
                        retry_exc.code,
                        retry_exc.message,
                        status_code=retry_exc.status_code,
                        extra=retry_exc.extra,
                    ) from retry_exc
            else:
                raise PlannerError(
                    exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
                ) from exc
        if response.get("state") != "settled" or "result" not in response:
            raise PlannerError(
                "MODEL_UNKNOWN",
                "模型结果未知，计划不生成，请人工核实",
                status_code=502,
                extra={"requestId": response.get("requestId")},
            )

        proposal = _parse_proposal(response["result"])
        validated = self.validate(
            proposal,
            goal_id=goal_id,
            version=version,
            candidates=normalized_candidates,
        )
        return self._persist(goal_id, version, event_id, validated)

    def validate(
        self,
        plan: Any,
        *,
        goal_id: str | None = None,
        version: int | None = None,
        candidates: list[str] | None = None,
    ) -> dict[str, Any]:
        """校验完整提案；任一步非法整份拒绝，返回规范化副本。"""
        if not isinstance(plan, dict):
            raise _invalid("提案必须是对象", "/")
        plan_goal = plan.get("goalId", plan.get("goal_id"))
        if plan_goal is not None:
            plan_goal = _text(plan_goal, "goalId")
            if goal_id is not None and plan_goal != goal_id:
                raise _invalid("提案目标与事件目标不一致", "/goalId")
        resolved_goal = goal_id or plan_goal
        if resolved_goal is None:
            raise _invalid("提案缺少目标", "/goalId")

        plan_version = plan.get("version", version)
        if plan_version is None:
            raise _invalid("提案缺少目标版本", "/version")
        if not isinstance(plan_version, int) or isinstance(plan_version, bool):
            raise _invalid("提案版本必须是整数", "/version")
        if version is not None and plan_version != version:
            raise _invalid("提案版本与事件版本不一致", "/version")

        current_version = version
        if current_version is None or candidates is None:
            with self._connect() as connection:
                goal = self._goal(connection, resolved_goal)
                if current_version is None:
                    current_version = int(goal["version"])
        if plan_version != current_version:
            raise _invalid(
                "提案版本不是目标当前版本",
                "/version",
                currentVersion=current_version,
            )

        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            raise _invalid("提案必须包含步骤数组", "/steps")
        if len(steps) > MAX_STEPS:
            raise _invalid(
                f"步骤数不能超过 {MAX_STEPS}", "/steps", count=len(steps)
            )

        authorized = None if candidates is None else set(candidates)
        seen: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for index, step in enumerate(steps):
            base = f"/steps/{index}"
            if not isinstance(step, dict):
                raise _invalid("步骤必须是对象", base)
            step_id = step.get("id")
            if not isinstance(step_id, str) or not step_id.strip():
                raise _invalid("步骤 id 必须是非空字符串", f"{base}/id")
            step_id = step_id.strip()
            if step_id in seen:
                raise _invalid("步骤 id 重复", f"{base}/id")
            seen.add(step_id)

            skill = step.get("skill")
            if not isinstance(skill, str) or not skill.strip():
                raise _invalid("步骤技能必须是非空字符串", f"{base}/skill")
            skill_version = step.get("skillVersion", step.get("skill_version", 1))
            try:
                spec = skill_catalog.get(skill.strip(), int(skill_version))
            except (SkillError, TypeError, ValueError):
                raise _invalid(
                    "技能不在注册表",
                    f"{base}/skill",
                    skill=skill,
                    skillVersion=skill_version,
                ) from None
            if spec.name != "job.match":
                # 首版只允许只读匹配技能；其他注册技能也不能进入计划。
                raise _invalid(
                    "首版计划只允许 job.match", f"{base}/skill", skill=spec.name
                )

            job_id = step.get("jobId", step.get("job_id"))
            if not isinstance(job_id, str) or not job_id.strip():
                raise _invalid("步骤必须指向候选岗位", f"{base}/jobId")
            job_id = job_id.strip()
            if authorized is not None and job_id not in authorized:
                raise _invalid(
                    "岗位不在本次授权候选内",
                    f"{base}/jobId",
                    jobId=job_id,
                )

            after = step.get("after", [])
            if not isinstance(after, list) or not all(
                isinstance(item, str) and item.strip() for item in after
            ):
                raise _invalid("after 必须是步骤 ID 数组", f"{base}/after")
            normalized.append(
                {
                    "id": step_id,
                    "skill": spec.name,
                    "skillVersion": spec.version,
                    "jobId": job_id,
                    "after": [item.strip() for item in after],
                }
            )

        ids = {item["id"] for item in normalized}
        graph: dict[str, list[str]] = {}
        for index, step in enumerate(normalized):
            for parent in step["after"]:
                if parent not in ids:
                    raise _invalid(
                        "依赖的步骤不存在",
                        f"/steps/{index}/after",
                        stepId=parent,
                    )
                if parent == step["id"]:
                    raise _invalid(
                        "步骤不能依赖自身", f"/steps/{index}/after", stepId=parent
                    )
            graph[step["id"]] = list(step["after"])
        cycle = _has_cycle(graph)
        if cycle is not None:
            raise _invalid("步骤依赖存在环路", "/steps", stepId=cycle)

        rationale = plan.get("rationale")
        if rationale is not None and not isinstance(rationale, str):
            raise _invalid("rationale 必须是字符串", "/rationale")
        return {
            "goalId": resolved_goal,
            "version": plan_version,
            "rationale": rationale.strip() if isinstance(rationale, str) else None,
            "steps": normalized,
        }

    def _request_id(self, goal_id: str, event_id: str) -> str:
        raw = f"plan-{goal_id}-{event_id}"
        if len(raw) <= 128:
            return raw
        import hashlib

        return "plan-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:100]

    def _persist(
        self,
        goal_id: str,
        version: int,
        event_id: str,
        validated: dict[str, Any],
    ) -> dict[str, Any]:
        now = self._now()
        payload = {
            "steps": validated["steps"],
            "rationale": validated["rationale"],
        }
        with self._transaction() as connection:
            goal = self._goal(connection, goal_id)
            if goal["status"] != "active":
                raise PlannerError("GOAL_PAUSED", "目标已暂停", status_code=409)
            if int(goal["version"]) != version:
                raise PlannerError(
                    "STALE_GOAL",
                    "目标版本在生成期间已变化，提案作废",
                    status_code=409,
                    extra={"currentVersion": int(goal["version"])},
                )
            replay = self._existing_for_event(connection, goal_id, event_id)
            if replay is not None:
                return self._plan(replay, self._runs(connection, replay["id"]))
            # 相同版本重规划也先停旧计划再原子替换；版本变化则按工单 SQL 废弃。
            connection.execute(
                "UPDATE goal_plans SET state = 'obsolete' "
                "WHERE goal_id = ? AND state IN ('ready', 'running', 'paused')",
                (goal_id,),
            )
            plan_id = f"plan-{uuid.uuid4().hex[:16]}"
            connection.execute(
                "INSERT INTO goal_plans("
                "id, goal_id, goal_version, event_id, steps_json, state, "
                "created_at, due_at"
                ") VALUES(?, ?, ?, ?, ?, 'ready', ?, ?)",
                (
                    plan_id,
                    goal_id,
                    version,
                    event_id,
                    _dump(payload),
                    now,
                    now + self._due_seconds,
                ),
            )
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan_id,)
            ).fetchone()
            return self._plan(row, {})

    # ── 状态机 ────────────────────────────────────────────────────────

    def pause(self, plan_id: str) -> dict[str, Any]:
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
        if plan["state"] in TERMINAL_STATES:
            raise PlannerError(
                "INVALID_STATE",
                f"计划处于 {plan['state']}，不能暂停",
                status_code=409,
                extra={"state": plan["state"]},
            )
        return self._transition(plan_id, "paused", ACTIVE_STATES)

    def resume(self, plan_id: str) -> dict[str, Any]:
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
        if plan["state"] != "paused":
            raise PlannerError(
                "INVALID_STATE",
                f"计划处于 {plan['state']}，不能恢复",
                status_code=409,
                extra={"state": plan["state"]},
            )
        return self._transition(plan_id, "ready", ("paused",))

    def _transition(
        self, plan_id: str, state: str, from_states: tuple[str, ...]
    ) -> dict[str, Any]:
        placeholders = ", ".join("?" for _ in from_states)
        with self._transaction() as connection:
            cursor = connection.execute(
                f"UPDATE goal_plans SET state = ? WHERE id = ? "
                f"AND state IN ({placeholders})",
                (state, plan_id, *from_states),
            )
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
            if cursor.rowcount != 1 and row["state"] != state:
                raise PlannerError(
                    "INVALID_STATE",
                    f"计划已处于 {row['state']}，不能转为 {state}",
                    status_code=409,
                    extra={"state": row["state"]},
                )
            return self._plan(row, self._runs(connection, plan_id))

    # ── 执行 ──────────────────────────────────────────────────────────

    def _guard(self, plan: dict[str, Any]) -> str | None:
        """执行前重读计划、目标、暂停位和预算；返回停止原因或 None。"""
        plan_id = plan["id"]
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
            state = str(row["state"])
            if state in TERMINAL_STATES:
                return f"plan_{state}"
            if state == "paused":
                return "paused"
            goal = connection.execute(
                "SELECT status, version FROM goals WHERE id = ?",
                (row["goal_id"],),
            ).fetchone()
            if goal is None:
                self._set_state(plan_id, "obsolete")
                return "goal_missing"
            if goal["status"] != "active":
                self._set_state(plan_id, "paused")
                return "goal_paused"
            if int(goal["version"]) != int(row["goal_version"]):
                self._set_state(plan_id, "obsolete")
                return "stale_version"
        if self._approvals.paused():
            self._set_state(plan_id, "paused")
            return "global_paused"
        if self._budget_exhausted(plan["goalId"]):
            self._set_state(plan_id, "paused")
            return "budget_exhausted"
        return None

    def _late_guard(self, plan: dict[str, Any]) -> str | None:
        """技能返回后的迟到检查：只丢弃「计划已废止 / 目标版本已变」的结果。

        用户暂停或预算耗尽只停止后续步骤，已提交的步骤结果保留。
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan["id"],)
            ).fetchone()
            if row is None:
                return "plan_missing"
            if row["state"] == "obsolete":
                return "obsolete"
            goal = connection.execute(
                "SELECT version FROM goals WHERE id = ?", (row["goal_id"],)
            ).fetchone()
            if goal is None:
                self._set_state(plan["id"], "obsolete")
                return "goal_missing"
            if int(goal["version"]) != int(row["goal_version"]):
                self._set_state(plan["id"], "obsolete")
                return "stale_version"
        return None

    def _set_state(self, plan_id: str, state: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE goal_plans SET state = ? WHERE id = ? "
                "AND state IN ('ready', 'running', 'paused')",
                (state, plan_id),
            )

    def _budget_exhausted(self, goal_id: str) -> bool:
        """目标额度大于 0 且已用尽时暂停；未配置额度不算耗尽。"""
        try:
            usage = self._gateway.usage()
        except GatewayError as exc:
            # 预算读不到时不能把「可用」当结论；暂停等人工核实（ADR-0008）。
            logger.warning(
                "预算读取失败（%s），计划暂停等待人工核实", type(exc).__name__
            )
            return True
        for item in usage.get("goals", []):
            if item.get("goalId") == goal_id:
                limit = int(item.get("limitMicro") or 0)
                return limit > 0 and int(item.get("remainingMicro") or 0) <= 0
        return False

    def _start_step(
        self, plan: dict[str, Any], step_id: str
    ) -> tuple[str, str | None]:
        """原子地创建步骤任务；已执行过的步骤返回 exists，不重复创建。"""
        now = self._now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM goal_plans WHERE id = ?", (plan["id"],)
            ).fetchone()
            if row is None:
                raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
            if row["state"] not in ("ready", "running"):
                return "stop", row["state"]
            goal = connection.execute(
                "SELECT status, version, platform FROM goals WHERE id = ?",
                (row["goal_id"],),
            ).fetchone()
            if goal is None:
                connection.execute(
                    "UPDATE goal_plans SET state = 'obsolete' WHERE id = ?",
                    (plan["id"],),
                )
                return "stop", "goal_missing"
            if goal["status"] != "active":
                connection.execute(
                    "UPDATE goal_plans SET state = 'paused' WHERE id = ?",
                    (plan["id"],),
                )
                return "stop", "goal_paused"
            if int(goal["version"]) != int(row["goal_version"]):
                connection.execute(
                    "UPDATE goal_plans SET state = 'obsolete' WHERE id = ?",
                    (plan["id"],),
                )
                return "stop", "stale_version"
            existing = connection.execute(
                "SELECT task_id FROM plan_runs WHERE plan_id = ? AND step_id = ?",
                (plan["id"], step_id),
            ).fetchone()
            if existing is not None:
                return "exists", str(existing["task_id"])
            task_id = f"task-{uuid.uuid4().hex[:16]}"
            connection.execute(
                "INSERT INTO tasks("
                "id, goal_id, goal_version, platform, owner, state, rev, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, ?, 'assistant', 'running', 0, ?, ?)",
                (
                    task_id,
                    row["goal_id"],
                    int(row["goal_version"]),
                    goal["platform"],
                    now,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO plan_runs(plan_id, step_id, task_id) VALUES(?, ?, ?)",
                (plan["id"], step_id, task_id),
            )
        return "started", task_id

    def _finish_task(self, task_id: str, state: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE tasks SET state = ?, rev = rev + 1, updated_at = ? "
                "WHERE id = ? AND state = 'running'",
                (state, self._now(), task_id),
            )

    def _handle_skill_error(self, plan: dict[str, Any], exc: SkillError) -> str | None:
        if exc.code == "STALE_GOAL":
            self._set_state(plan["id"], "obsolete")
            return "stale_version"
        if exc.code in ("PAUSED", "GOAL_PAUSED"):
            self._set_state(plan["id"], "paused")
            return "paused"
        return None

    def run(self, plan_id: str) -> dict[str, Any]:
        """逐步执行计划；已完成步骤跳过，版本变化或暂停时立即停止。"""
        plan_id = _text(plan_id, "plan_id")
        if not self._run_lock.acquire(blocking=False):
            raise PlannerError("PLAN_BUSY", "已有计划在运行", status_code=409)
        try:
            plan = self.get_plan(plan_id)
            if plan is None:
                raise PlannerError("NOT_FOUND", "计划不存在", status_code=404)
            if plan["state"] == "paused":
                raise PlannerError("PAUSED", "计划已暂停", status_code=409)
            if plan["state"] not in ("ready", "running"):
                raise PlannerError(
                    "INVALID_STATE",
                    f"计划处于 {plan['state']}，不能运行",
                    status_code=409,
                    extra={"state": plan["state"]},
                )
            self._transition(plan_id, "running", ("ready", "running"))

            results: list[dict[str, Any]] = []
            stopped: str | None = None
            for step in plan["steps"]:
                stopped = self._guard(plan)
                if stopped is not None:
                    break
                outcome, task_id = self._start_step(plan, step["id"])
                if outcome == "exists":
                    results.append(
                        {
                            "stepId": step["id"],
                            "taskId": task_id,
                            "skipped": True,
                            "reason": "already_run",
                        }
                    )
                    continue
                if outcome == "stop":
                    stopped = str(task_id)
                    break

                started = time.monotonic()
                try:
                    result = self._skill_runner.run(
                        {
                            "skill": step["skill"],
                            "skillVersion": step["skillVersion"],
                            "goalId": plan["goalId"],
                            "goalVersion": plan["goalVersion"],
                            "jobId": step["jobId"],
                            "taskId": task_id,
                        }
                    )
                except SkillError as exc:
                    self._finish_task(str(task_id), "failed")
                    results.append(
                        {
                            "stepId": step["id"],
                            "taskId": task_id,
                            "error": exc.code,
                            "message": exc.message,
                        }
                    )
                    stopped = self._handle_skill_error(plan, exc)
                    if stopped is None:
                        self._set_state(plan["id"], "failed")
                        stopped = "step_failed"
                    break
                except Exception:  # noqa: BLE001 - 未知失败必须留痕并停止
                    self._finish_task(str(task_id), "failed")
                    results.append(
                        {
                            "stepId": step["id"],
                            "taskId": task_id,
                            "error": "INTERNAL",
                            "message": "技能执行失败",
                        }
                    )
                    self._set_state(plan["id"], "failed")
                    stopped = "step_failed"
                    break

                # 迟到结果：返回时计划已被废弃或目标版本已变，丢弃结果。
                late = self._late_guard(plan)
                if late is not None:
                    results.append(
                        {
                            "stepId": step["id"],
                            "taskId": task_id,
                            "discarded": True,
                            "reason": late,
                        }
                    )
                    stopped = late
                    break
                self._finish_task(str(task_id), "done")
                results.append(
                    {
                        "stepId": step["id"],
                        "taskId": task_id,
                        "discarded": False,
                        "score": result.get("score"),
                        "reasons": result.get("reasons"),
                        "evaluation": result.get("evaluation"),
                        "durationMs": int((time.monotonic() - started) * 1000),
                    }
                )

            if stopped is None:
                # 最后一步完成时用户可能刚点暂停；所有步骤已结束，收尾为 done。
                try:
                    final = self._transition(
                        plan["id"], "done", ("ready", "running", "paused")
                    )
                except PlannerError as exc:
                    if exc.code != "INVALID_STATE":
                        raise
                    return {
                        "ok": True,
                        "plan": self.get_plan(plan_id),
                        "steps": results,
                        "stopped": "plan_changed",
                    }
                return {"ok": True, "plan": final, "steps": results}

            return {
                "ok": True,
                "plan": self.get_plan(plan_id),
                "steps": results,
                "stopped": stopped,
            }
        finally:
            self._run_lock.release()


def _registered_skills() -> list[dict[str, Any]]:
    """当前技能目录；只给模型看名称/版本/摘要，不读方法正文。"""
    try:
        return [
            {"name": item["name"], "version": item["version"], "summary": item["summary"]}
            for item in skill_catalog.list()
        ]
    except Exception as exc:  # noqa: BLE001 - 目录不可读时仍可生成受控提案
        logger.warning(
            "技能目录读取失败（%s），提示词只带 job.match", type(exc).__name__
        )
        return [{"name": "job.match", "version": 1, "summary": "岗位匹配"}]
