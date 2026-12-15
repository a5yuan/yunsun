"""YS-18：首个岗位匹配技能 ``job.match`` 的执行器。

一次 ``run`` 的边界：

1. 只接受声明式输入（技能、版本、目标、岗位、任务），缺 ID 直接
   ``MISSING_INPUT``。
2. 先查全局暂停，再按需读取选中版本的方法正文并核对摘要；目录列表不会
   在启动时读取正文。
3. ``ToolRegistry.resolve`` 一次性解析技能声明的全部工具；任一未注册、
   重复、写权限或跨目标都整次拒绝，处理函数调用数为 0。
4. 只通过 ``goal.read`` / ``job.read`` 读取目标与岗位，核对目标版本和暂停
   状态后生成匹配结果；输出校验失败抛 ``INVALID_OUTPUT`` 并带
   ``stage`` / ``path``。
5. 结果只经 :meth:`EvaluationService.save` 写入，不直接改库；保存前再查
   一次暂停，取消后丢弃迟到结果。
6. 审计复用 YS-12 的 ``audit_events``，只记标识、版本、结果与耗时，不存
   方法正文、岗位原文或简历。审计不可写时停止新的技能调用。

本模块不做真实模型调用、不发起平台动作、不新增数据表。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from src import app_paths, skill_catalog
from src.approval_service import ApprovalService
from src.evaluation_service import EvaluationError, EvaluationService
from src.skill_catalog import SkillError, SkillSpec
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)
from src.tool_registry import (
    TaskScope,
    ToolError,
    ToolRegistry,
    default_registry,
)

logger = logging.getLogger(__name__)

_MISSING = object()
_QUERY_SPLIT = re.compile(r"[\s,，、/|;；]+")
_EVIDENCE_PREFIXES = ("job.", "goal.")
_HARD_FIELD_ALIASES = {
    "city": "location",
    "degree": "degree",
    "experience": "experience",
    "salary": "salary",
    "title": "title",
    "company": "company",
}


class AuditLog:
    """把技能运行事件追加到 YS-12 的 ``audit_events``；失败即停止调用。"""

    def __init__(self) -> None:
        self._ready_path: str | None = None

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> str:
        path = self._db_path()
        if self._ready_path == path:
            return path
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise SkillError(
                "AUDIT_UNAVAILABLE",
                "本地数据不可用，已停止新的技能调用",
                status_code=503,
                extra={"detail": result.get("detail", "")},
            )
        self._ready_path = path
        return path

    def write(self, event: dict[str, Any]) -> None:
        path = self._ensure_ready()
        try:
            connection = sqlite3.connect(
                path,
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            try:
                connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                connection.execute(
                    "INSERT INTO audit_events("
                    "at, actor, action, subject, decision, detail_json"
                    ") VALUES(?, ?, ?, ?, ?, ?)",
                    (
                        int(event["at"]),
                        str(event["actor"]),
                        str(event["action"]),
                        event.get("subject"),
                        event.get("decision"),
                        json.dumps(
                            event.get("detail") or {},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    ),
                )
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise SkillError(
                "AUDIT_UNAVAILABLE",
                "审计不可写，已停止新的技能调用",
                status_code=503,
            ) from exc


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _field(body: dict[str, Any], *names: str) -> Any:
    for name in names:
        if body.get(name) is not None:
            return body[name]
    return None


def _integer(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise SkillError(
            "INVALID_FIELD",
            f"{field} 必须是 >= 1 的整数",
            extra={"field": field},
        )
    return value


def _request(body: Any) -> dict[str, Any]:
    """解析并校验 ``Skill.run`` 的声明式输入；缺 ID 统一报 MISSING_INPUT。"""
    if not isinstance(body, dict):
        raise SkillError("INVALID_REQUEST", "请求体必须是对象")
    values = {
        "skill": _field(body, "skill"),
        "skill_version": _field(body, "skillVersion", "skill_version"),
        "goal_id": _field(body, "goalId", "goal_id"),
        "goal_version": _field(body, "goalVersion", "goal_version"),
        "job_id": _field(body, "jobId", "job_id"),
        "task_id": _field(body, "taskId", "task_id"),
    }
    missing = [name for name, value in values.items() if value is None]
    empty = [
        name
        for name in ("skill", "goal_id", "job_id", "task_id")
        if name not in missing and _text(values[name]) is None
    ]
    if missing or empty:
        raise SkillError(
            "MISSING_INPUT",
            "缺少技能调用所需的标识",
            extra={"fields": sorted(set(missing + empty))},
        )
    return {
        "skill": _text(values["skill"]),
        "skill_version": _integer(values["skill_version"], "skillVersion"),
        "goal_id": _text(values["goal_id"]),
        "goal_version": _integer(values["goal_version"], "goalVersion"),
        "job_id": _text(values["job_id"]),
        "task_id": _text(values["task_id"]),
    }


def _lookup(root: Any, dotted: str) -> Any:
    current = root
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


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


def _score_reason(
    text: str,
    field: str,
    value: Any,
    *,
    matched: bool | None,
    kind: str,
) -> dict[str, Any]:
    return {
        "text": text,
        "evidence": {"field": field, "value": value},
        "matched": matched,
        "kind": kind,
    }


def match_goal_job(goal: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """首版确定性匹配：硬条件先行，关键词补充，缺失字段进 ``unknown``。

    方法正文（``prompts/skills/job.match.v1.md``）描述同一套步骤；本函数
    是当前可执行实现，不调用模型。岗位文本只作数据。
    """
    score = 50
    reasons: list[dict[str, Any]] = []
    unknown: list[str] = []

    city = _text(goal.get("city"))
    location = _text(job.get("location"))
    if city:
        if not location:
            unknown.append("job.location")
            reasons.append(
                _score_reason(
                    f"岗位缺少地点，无法核对目标城市 {city}",
                    "goal.city",
                    goal.get("city"),
                    matched=None,
                    kind="insufficient",
                )
            )
        elif _contains(city, location):
            score += 20
            reasons.append(
                _score_reason(
                    f"目标城市 {city} 与岗位地点一致",
                    "job.location",
                    job.get("location"),
                    matched=True,
                    kind="match",
                )
            )
        else:
            score -= 15
            reasons.append(
                _score_reason(
                    f"目标城市 {city} 与岗位地点 {location} 不一致",
                    "job.location",
                    job.get("location"),
                    matched=False,
                    kind="mismatch",
                )
            )

    hard = goal.get("hard_conditions")
    if isinstance(hard, dict):
        for key in sorted(str(item) for item in hard):
            want = hard.get(key)
            if not _present(want):
                continue
            job_key = _HARD_FIELD_ALIASES.get(key, key)
            actual = job.get(job_key)
            if not _present(actual):
                unknown.append(f"job.{job_key}")
                reasons.append(
                    _score_reason(
                        f"岗位缺少 {job_key}，无法核对硬条件 {key}",
                        "goal.hard_conditions",
                        hard,
                        matched=None,
                        kind="insufficient",
                    )
                )
                continue
            if _contains(want, actual):
                score += 10
                reasons.append(
                    _score_reason(
                        f"硬条件 {key} 符合",
                        f"job.{job_key}",
                        actual,
                        matched=True,
                        kind="match",
                    )
                )
            else:
                score -= 10
                reasons.append(
                    _score_reason(
                        f"硬条件 {key} 与岗位不一致",
                        f"job.{job_key}",
                        actual,
                        matched=False,
                        kind="mismatch",
                    )
                )

    query = _text(goal.get("query"))
    if query:
        tokens = [item for item in _QUERY_SPLIT.split(query) if item]
        title = job.get("title")
        skills = job.get("skills")
        skill_text = "、".join(str(item) for item in skills) if isinstance(skills, list) else ""
        for token in tokens:
            if isinstance(title, str) and token in title:
                score += 10
                reasons.append(
                    _score_reason(
                        f"岗位标题包含目标关键词 {token}",
                        "job.title",
                        title,
                        matched=True,
                        kind="match",
                    )
                )
                break
            if token in skill_text:
                score += 10
                reasons.append(
                    _score_reason(
                        f"岗位技能包含目标关键词 {token}",
                        "job.skills",
                        skills,
                        matched=True,
                        kind="match",
                    )
                )
                break

    return {
        "score": max(0, min(100, score)),
        "reasons": reasons,
        "unknown": unknown,
    }


def _validate_output(
    output: Any,
    goal: dict[str, Any],
    job: dict[str, Any],
    *,
    stage: str,
) -> dict[str, Any]:
    """校验技能输出；分数、理由与依据必须可核对，失败带 stage/path。"""

    def fail(message: str, path: str) -> None:
        raise SkillError(
            "INVALID_OUTPUT",
            message,
            status_code=422,
            extra={"stage": stage, "path": path},
        )

    if not isinstance(output, dict):
        fail("技能输出必须是对象", "/")
    score = output.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100:
        fail("score 必须是 0–100 的整数", "/score")
    reasons = output.get("reasons")
    if not isinstance(reasons, list):
        fail("reasons 必须是数组", "/reasons")

    roots = {"job": job, "goal": goal}
    for index, item in enumerate(reasons):
        base = f"/reasons/{index}"
        if not isinstance(item, dict):
            fail("每条理由必须是对象", base)
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            fail("理由 text 必须是非空字符串", f"{base}/text")
        evidence = item.get("evidence")
        if not isinstance(evidence, dict):
            fail("理由 evidence 必须是对象", f"{base}/evidence")
        field = evidence.get("field")
        if not isinstance(field, str) or not field.strip():
            fail("reason.evidence.field 必须是非空字符串", f"{base}/evidence/field")
        if not field.startswith(_EVIDENCE_PREFIXES) or "." not in field:
            fail("依据字段必须指向 job.* 或 goal.*", f"{base}/evidence/field")
        if "value" not in evidence:
            fail("理由 evidence 缺少 value", f"{base}/evidence/value")
        try:
            json.dumps(evidence["value"], ensure_ascii=False)
        except (TypeError, ValueError):
            fail("理由 evidence.value 必须是 JSON 值", f"{base}/evidence/value")
        prefix, dotted = field.split(".", 1)
        actual = _lookup(roots[prefix], dotted)
        if actual is _MISSING:
            fail("依据不在已读取的岗位或目标里", f"{base}/evidence/field")
        if actual != evidence["value"]:
            fail("依据值与已读取字段不一致", f"{base}/evidence/value")
        if "kind" in item and item["kind"] not in (
            "match",
            "mismatch",
            "insufficient",
        ):
            fail("理由 kind 只允许 match/mismatch/insufficient", f"{base}/kind")
        if "matched" in item and item["matched"] is not None and not isinstance(
            item["matched"], bool
        ):
            fail("理由 matched 必须是布尔值或 null", f"{base}/matched")

    unknown = output.get("unknown")
    if unknown is not None:
        if not isinstance(unknown, list):
            fail("unknown 必须是字段路径数组", "/unknown")
        for index, item in enumerate(unknown):
            if (
                not isinstance(item, str)
                or not item.startswith(_EVIDENCE_PREFIXES)
                or "." not in item
            ):
                fail(
                    "unknown 项必须指向 job.* 或 goal.*",
                    f"/unknown/{index}",
                )
    return output


def _reason_texts(reasons: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for item in reasons:
        evidence = item["evidence"]
        value = evidence["value"]
        rendered = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
        texts.append(f"{item['text'].strip()}（{evidence['field']}={rendered}）")
    return texts


def _as_skill_error(exc: ToolError, *, stage: str) -> SkillError:
    extra = dict(exc.extra)
    extra.setdefault("stage", stage)
    return SkillError(
        exc.code,
        exc.message,
        status_code=exc.status_code,
        extra=extra,
    )


class SkillRunner:
    """``job.match`` 的执行入口；生产路由与测试共用同一实现。"""

    def __init__(
        self,
        *,
        registry: ToolRegistry | None = None,
        evaluations: EvaluationService | None = None,
        approvals: ApprovalService | None = None,
        matcher: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
        | None = None,
        audit_writer: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._registry = registry if registry is not None else default_registry()
        self._evaluations = evaluations or EvaluationService()
        self._approvals = approvals or ApprovalService()
        self._matcher = matcher or match_goal_job
        _audit_log = AuditLog()
        self._audit_writer = (
            audit_writer if audit_writer is not None else _audit_log.write
        )
        self._clock = clock if clock is not None else (lambda: int(time.time()))

    # ── 审计 ──────────────────────────────────────────────────────

    def _event(
        self,
        request: dict[str, Any],
        trace_id: str,
        decision: str,
        *,
        duration_ms: int = 0,
        score: int | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "traceId": trace_id,
            "skill": request["skill"],
            "skillVersion": request["skill_version"],
            "goalId": request["goal_id"],
            "goalVersion": request["goal_version"],
            "jobId": request["job_id"],
            "taskId": request["task_id"],
            "durationMs": int(duration_ms),
        }
        if score is not None:
            detail["result"] = {"score": int(score)}
        if error is not None:
            detail["error"] = error
        return {
            "at": int(self._clock()),
            "actor": "assistant",
            "action": "skill.run",
            "subject": f"{request['skill']}@{request['skill_version']}",
            "decision": decision,
            "detail": detail,
        }

    def _audit_or_stop(
        self, request: dict[str, Any], trace_id: str, decision: str, **kwargs: Any
    ) -> None:
        """写审计；不可写时抛 ``AUDIT_UNAVAILABLE``，调用方不得继续执行。"""
        try:
            self._audit_writer(
                self._event(request, trace_id, decision, **kwargs)
            )
        except SkillError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
            raise SkillError(
                "AUDIT_UNAVAILABLE",
                "审计不可写，已停止新的技能调用",
                status_code=503,
            ) from exc

    def _audit_safely(
        self, request: dict[str, Any], trace_id: str, decision: str, **kwargs: Any
    ) -> None:
        """收尾审计失败不覆盖原始错误，但要留下类型痕迹（ADR-0008）。"""
        try:
            self._audit_or_stop(request, trace_id, decision, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 收尾失败只留痕
            logger.warning(
                "skill.run 收尾审计写入失败（%s），原始结果已返回/上抛",
                type(exc).__name__,
            )

    # ── 主流程 ────────────────────────────────────────────────────

    def run(self, body: dict[str, Any]) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex[:12]
        started = time.monotonic()

        try:
            request = _request(body)
            spec = skill_catalog.get(
                request["skill"], request["skill_version"]
            )
        except SkillError as exc:
            exc.extra.setdefault("traceId", trace_id)
            raise

        # 启动审计先于任何工具调用：审计不可写时不执行任何处理函数。
        self._audit_or_stop(request, trace_id, "started")

        try:
            result = self._execute(request, spec)
        except SkillError as exc:
            exc.extra.setdefault("traceId", trace_id)
            self._audit_safely(
                request,
                trace_id,
                "failed",
                duration_ms=(time.monotonic() - started) * 1000,
                error=exc.code,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 未预期异常也要留审计
            self._audit_safely(
                request,
                trace_id,
                "failed",
                duration_ms=(time.monotonic() - started) * 1000,
                error="INTERNAL",
            )
            raise SkillError(
                "INTERNAL",
                "技能执行失败",
                status_code=500,
            ) from exc

        duration_ms = (time.monotonic() - started) * 1000
        self._audit_safely(
            request,
            trace_id,
            "ok",
            duration_ms=duration_ms,
            score=result["score"],
        )
        result["traceId"] = trace_id
        result["durationMs"] = int(duration_ms)
        return result

    def _execute(
        self, request: dict[str, Any], spec: SkillSpec
    ) -> dict[str, Any]:
        stage = request["skill"]

        if self._approvals.paused():
            raise SkillError(
                "PAUSED",
                "已全局暂停，技能调用不启动",
                status_code=409,
            )

        # 只有选中该技能版本后才读取正文并核对摘要。
        skill_catalog.load_method(spec.name, spec.version)

        scope = TaskScope(
            allowed_tools=frozenset(
                (item.name, item.version) for item in spec.requires
            ),
            allow_write=False,
            goal_id=request["goal_id"],
        )
        try:
            resolved = self._registry.resolve(spec.requires, scope)
        except ToolError as exc:
            raise _as_skill_error(exc, stage=stage) from exc
        tools = {
            (item.spec.name, item.spec.version): item for item in resolved
        }
        goal_tool = tools.get(("goal.read", 1))
        job_tool = tools.get(("job.read", 1))
        if goal_tool is None or job_tool is None:
            raise SkillError(
                "SKILL_INVALID",
                f"技能 {spec.name}@{spec.version} 缺少只读工具声明",
                status_code=500,
                extra={"stage": stage},
            )

        try:
            goal = goal_tool.invoke({"goal_id": request["goal_id"]})
            job = job_tool.invoke({"job_id": request["job_id"]})
        except ToolError as exc:
            raise _as_skill_error(exc, stage=stage) from exc

        if goal.get("status") == "paused":
            raise SkillError(
                "GOAL_PAUSED",
                "目标已暂停，不能运行匹配技能",
                status_code=409,
                extra={"stage": stage, "goalId": request["goal_id"]},
            )
        current_version = goal.get("version")
        if current_version != request["goal_version"]:
            raise SkillError(
                "STALE_GOAL",
                "目标版本已变化，请刷新后重新匹配",
                status_code=409,
                extra={
                    "stage": stage,
                    "currentVersion": current_version,
                },
            )
        # 每步重新检查暂停；读取目标/岗位之后、生成结果之前再查一次。
        if self._approvals.paused():
            raise SkillError(
                "PAUSED",
                "已全局暂停，丢弃本次匹配结果",
                status_code=409,
            )

        output = self._matcher(goal, job)
        _validate_output(output, goal, job, stage=stage)

        # 保存前最后一次检查暂停：取消后不落任何评估。
        if self._approvals.paused():
            raise SkillError(
                "PAUSED",
                "已全局暂停，丢弃本次匹配结果",
                status_code=409,
            )

        reasons = output["reasons"]
        try:
            evaluation = self._evaluations.save(
                request["job_id"],
                request["goal_id"],
                request["goal_version"],
                output["score"],
                reasons,
            )
        except EvaluationError as exc:
            raise SkillError(
                exc.code,
                exc.message,
                status_code=exc.status_code,
                extra={**exc.extra, "stage": stage},
            ) from exc

        return {
            "skill": request["skill"],
            "skillVersion": request["skill_version"],
            "goalId": request["goal_id"],
            "goalVersion": request["goal_version"],
            "jobId": request["job_id"],
            "taskId": request["task_id"],
            "score": output["score"],
            "reasons": output["reasons"],
            "unknown": list(output.get("unknown") or []),
            "evaluation": evaluation,
        }
