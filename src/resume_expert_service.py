"""YS-22：按需专家试点——简历分析。

专家只是主控按次调用的方法：没有独立调度、工具权限或长期记忆。试点默认关闭
（``config.yaml`` 的 ``experts.resume.enabled`` 必须显式为 ``true``）。调用前
先过门控，再把简历与岗位要求投影成临时编号 ``q*`` / ``s*``，只把脱敏短句交给
``ModelGateway.invoke(capability="resume_expert")``，每次请求最多一次外呼。

投影映射只存在于本次调用的内存里，``finally`` 中释放；不写数据库、不写记忆、
不缓存专家正文。审计只记请求编号、条数与费用。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from src import app_paths
from src.goal_service import GoalError, GoalService
from src.model_gateway import GatewayError, ModelGateway
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

CAPABILITY = "resume_expert"
PROMPT_VERSION = "ys22-resume-expert-1"
MAX_OUTPUT = 1200
MAX_REQUIREMENTS = 20
MAX_SEGMENTS = 60
MAX_TEXT = 300
MAX_SUGGESTION = 500

_CONTENT_FIELDS = (
    "skills",
    "responsibilities",
    "achievements",
    "skill",
    "responsibility",
    "achievement",
    "outcome",
    "outcomes",
)
_EXPERIENCE_KINDS = ("responsibility", "achievement")
_RESUME_STRIP_FIELDS = {
    "name",
    "fullName",
    "full_name",
    "姓名",
    "contact",
    "contacts",
    "contactInfo",
    "contact_info",
    "联系方式",
    "email",
    "邮箱",
    "phone",
    "phoneNumber",
    "phone_number",
    "电话",
    "mobile",
    "wechat",
    "wechatId",
    "wechat_id",
    "微信",
    "address",
    "地址",
    "location",
    "path",
    "filePath",
    "file_path",
    "resumePath",
    "resume_path",
    "原文件路径",
    "links",
    "website",
    "github",
    "linkedin",
    "avatar",
    "photo",
    "idNumber",
}
_TOP_LEVEL_ALIASES = {
    "requestId": "requestId",
    "request_id": "requestId",
    "explicitRequest": "explicitRequest",
    "explicit_request": "explicitRequest",
    "authorized": "authorized",
    "goalId": "goalId",
    "goal_id": "goalId",
    "goalVersion": "goalVersion",
    "goal_version": "goalVersion",
    "jobId": "jobId",
    "job_id": "jobId",
    "resumeVersion": "resumeVersion",
    "resume_version": "resumeVersion",
    "resumePath": "resumePath",
    "resume_path": "resumePath",
    "requirements": "requirements",
    "resume": "resume",
    "segments": "segments",
    "otherGoals": "otherGoals",
    "other_goals": "otherGoals",
    "history": "history",
    "chatHistory": "history",
    "chat_history": "history",
    "applications": "applications",
    "applicationRecords": "applications",
}
_STRIPPED_TOP_LEVEL = {"otherGoals", "history", "applications"}
_OUTPUT_FIELDS = {"matches", "gaps", "suggestions"}
_FORBIDDEN_OUTPUT_PATTERNS = (
    "tool_call",
    "tool_calls",
    "<tool",
    "调用工具",
    "执行命令",
    "系统提示词",
    "system prompt",
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")
_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])"
)
_URL_RE = re.compile(r"https?://[^\s，。；;、)）]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s，。；;、)）\"']*")
_UNIX_PATH_RE = re.compile(
    r"(?<![\w/])/(?:Users|home|root|var|tmp|mnt|opt)/[^\s，。；;、)）\"']*"
)
_LABELED_NAME_RE = re.compile(
    r"(?:姓名|名字|name)\s*[:：]\s*[^\s，,。；;]{1,30}", re.IGNORECASE
)
_LABELED_CONTACT_RE = re.compile(
    r"(?:联系方式|电话|手机|微信|邮箱|contact)\s*[:：]\s*[^\s，,。；;]{1,80}",
    re.IGNORECASE,
)


class ResumeExpertError(Exception):
    """带稳定错误码的专家失败；API 层按 ``code`` 分支，不解析文案。"""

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


def _audit(event: str, message: str, data: dict[str, Any]) -> None:
    """只写编号、条数与费用；追踪失败不能改变业务结论。"""
    try:
        from server.tracer import tracer

        tracer.entry(f"resume_expert.{event}", message, data, scope="resume-expert")
    except Exception:  # noqa: BLE001 - 追踪失败不能影响分析结果
        pass


def _read_enabled() -> bool:
    path = Path(app_paths.config_path())
    if not path.is_file():
        return False
    try:
        import yaml

        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text) if text.strip() else {}
    except Exception as exc:  # noqa: BLE001 - 解析失败必须让调用方知道
        raise ResumeExpertError(
            "CONFIG_UNREADABLE",
            f"config.yaml 解析失败: {type(exc).__name__}: {exc}",
            status_code=500,
        ) from exc
    if data is None:
        return False
    if not isinstance(data, dict):
        raise ResumeExpertError(
            "CONFIG_UNREADABLE", "config.yaml 顶层不是对象", status_code=500
        )
    experts = data.get("experts")
    if experts is None:
        ai = data.get("ai")
        ai = ai if isinstance(ai, dict) else {}
        experts = ai.get("experts")
    if experts is None:
        return False
    if not isinstance(experts, dict):
        raise ResumeExpertError(
            "CONFIG_UNREADABLE", "experts 必须是对象", status_code=500
        )
    resume = experts.get("resume")
    if resume is None:
        return False
    if not isinstance(resume, dict):
        raise ResumeExpertError(
            "CONFIG_UNREADABLE", "experts.resume 必须是对象", status_code=500
        )
    return resume.get("enabled") is True


def _normalize_request(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ResumeExpertError("INVALID_REQUEST", "请求体必须是对象")
    normalized: dict[str, Any] = {}
    unknown: list[str] = []
    for key, value in body.items():
        canonical = _TOP_LEVEL_ALIASES.get(key)
        if canonical is None:
            unknown.append(str(key))
            continue
        if canonical in normalized and normalized[canonical] != value:
            raise ResumeExpertError("INVALID_FIELD", f"字段 {canonical} 重复且值不一致")
        normalized[canonical] = value
    if unknown:
        raise ResumeExpertError(
            "INVALID_FIELD", f"包含未知字段: {', '.join(sorted(unknown))}"
        )
    return normalized


def _norm_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(value.strip()))


def _collect_literals(value: Any, out: list[str]) -> None:
    """收集被移除字段里的字面量，供允许短句里出现时一并抹掉。"""
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 2:
            out.append(text)
        # 「另一个目标：后端开发」这类标签只抹掉冒号前的目标名，避免误删技术要求。
        for separator in ("：", ":"):
            if separator in text:
                label = text.split(separator, 1)[0].strip()
                if len(label) >= 2:
                    out.append(label)
                break
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_literals(item, out)
        return
    if isinstance(value, list):
        for item in value:
            _collect_literals(item, out)


def _sanitize_text(value: Any, literals: list[str], field: str) -> str:
    if not isinstance(value, str):
        raise ResumeExpertError("INVALID_FIELD", f"{field} 必须是字符串")
    text = " ".join(value.split())
    sentences = re.split(r"(?<=[。！？；;])", text)
    text = " ".join(
        sentence.strip()
        for sentence in sentences
        if not re.search(r"其他目标|另一个目标|另一目标", sentence)
    )
    for literal in sorted(set(literals), key=len, reverse=True):
        if literal and literal.lower() in text.lower():
            text = re.sub(re.escape(literal), " ", text, flags=re.IGNORECASE)
    for pattern in (
        _EMAIL_RE,
        _URL_RE,
        _WIN_PATH_RE,
        _UNIX_PATH_RE,
        _ID_CARD_RE,
        _PHONE_RE,
        _LABELED_NAME_RE,
        _LABELED_CONTACT_RE,
    ):
        text = pattern.sub(" ", text)
    text = " ".join(text.split())
    return text[:MAX_TEXT].strip()


def _project_requirements(raw: Any, literals: list[str]) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise ResumeExpertError("INVALID_FIELD", "requirements 必须是数组")
    projected: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if isinstance(item, str):
            value = item
        elif isinstance(item, dict):
            unknown = set(item) - {"id", "text"}
            if unknown:
                raise ResumeExpertError(
                    "INVALID_FIELD",
                    f"requirements[{index}] 包含未知字段: {', '.join(sorted(unknown))}",
                )
            value = item.get("text")
        else:
            raise ResumeExpertError("INVALID_FIELD", "requirements 项必须是字符串或对象")
        text = _sanitize_text(value, literals, f"requirements[{index}]")
        if not text or text in seen:
            continue
        seen.add(text)
        projected.append({"id": f"q{len(projected) + 1}", "text": text})
        if len(projected) > MAX_REQUIREMENTS:
            raise ResumeExpertError(
                "INVALID_FIELD", f"requirements 最多 {MAX_REQUIREMENTS} 项"
            )
    return projected


def _project_segments(
    raw_segments: Any, resume: Any, literals: list[str]
) -> list[dict[str, str]]:
    candidates: list[tuple[str, str]] = []
    if resume is not None:
        if not isinstance(resume, dict):
            raise ResumeExpertError("INVALID_FIELD", "resume 必须是对象")
        unknown = set(resume) - set(_CONTENT_FIELDS) - _RESUME_STRIP_FIELDS
        if unknown:
            raise ResumeExpertError(
                "INVALID_FIELD", f"resume 包含未知字段: {', '.join(sorted(unknown))}"
            )
        for key in _RESUME_STRIP_FIELDS:
            if key in resume:
                _collect_literals(resume[key], literals)
        for field, kind in (
            ("skills", "skill"),
            ("skill", "skill"),
            ("responsibilities", "responsibility"),
            ("responsibility", "responsibility"),
            ("achievements", "achievement"),
            ("achievement", "achievement"),
            ("outcome", "achievement"),
            ("outcomes", "achievement"),
        ):
            items = resume.get(field)
            if items is None:
                continue
            if not isinstance(items, list):
                raise ResumeExpertError("INVALID_FIELD", f"resume.{field} 必须是数组")
            for item in items:
                candidates.append((kind, item))
    if raw_segments is not None:
        if not isinstance(raw_segments, list):
            raise ResumeExpertError("INVALID_FIELD", "segments 必须是数组")
        for index, item in enumerate(raw_segments):
            if not isinstance(item, dict):
                raise ResumeExpertError("INVALID_FIELD", "segments 项必须是对象")
            unknown = set(item) - {"id", "kind", "text"}
            if unknown:
                raise ResumeExpertError(
                    "INVALID_FIELD",
                    f"segments[{index}] 包含未知字段: {', '.join(sorted(unknown))}",
                )
            # 工单示例里的经历片段没有 kind；缺省按经历处理。显式 kind 仍用于
            # 区分技能与职责/成果，避免把两段纯技能误当成“两段经历”。
            kind = item.get("kind", "responsibility")
            if kind in ("outcome", "outcomes"):
                kind = "achievement"
            if kind not in ("skill", "responsibility", "achievement"):
                raise ResumeExpertError(
                    "INVALID_FIELD",
                    "segments.kind 只允许 skill / responsibility / outcome / achievement",
                )
            candidates.append((kind, item.get("text")))

    projected: list[dict[str, str]] = []
    seen: set[str] = set()
    for kind, value in candidates:
        text = _sanitize_text(value, literals, "segments")
        if not text or text in seen:
            continue
        seen.add(text)
        projected.append(
            {"id": f"s{len(projected) + 1}", "kind": kind, "text": text}
        )
        if len(projected) > MAX_SEGMENTS:
            raise ResumeExpertError("INVALID_FIELD", f"segments 最多 {MAX_SEGMENTS} 段")
    return projected


def _experience_count(segments: list[dict[str, str]]) -> int:
    return sum(1 for item in segments if item["kind"] in _EXPERIENCE_KINDS)


def _validate_goal_and_resume(
    goal_id: str,
    goal_version: int,
    resume_version: str,
    resume_path: str | None,
) -> None:
    try:
        goal = GoalService().get(goal_id)
    except GoalError as exc:
        raise ResumeExpertError(
            exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
        ) from exc
    if goal is None:
        raise ResumeExpertError("GOAL_NOT_FOUND", "目标不存在", status_code=404)
    if goal.get("status") != "active":
        raise ResumeExpertError("GOAL_PAUSED", "目标已暂停，不发起专家分析", status_code=409)
    if int(goal["version"]) != goal_version:
        raise ResumeExpertError(
            "GOAL_VERSION_MISMATCH",
            "目标版本已变化，请刷新后重试",
            status_code=409,
            extra={"currentVersion": int(goal["version"])},
        )
    goal_resume = goal.get("resume_path")
    if goal_resume:
        if not resume_path or _norm_path(resume_path) != _norm_path(goal_resume):
            raise ResumeExpertError(
                "RESUME_MISMATCH",
                "所选简历与目标绑定的简历版本不一致",
                status_code=409,
            )
    if not isinstance(resume_version, str) or not resume_version.strip():
        raise ResumeExpertError("INVALID_FIELD", "resumeVersion 不能为空")


def _validate_job(job_id: str, goal_id: str) -> None:
    result = WorkspaceStore().prepare()
    if result.get("state") not in ("ready", "restored"):
        raise ResumeExpertError(
            "WORKSPACE_NOT_READY",
            f"本地数据不可用: {result.get('error') or result.get('state')}",
            status_code=503,
        )
    path = str(Path(app_paths.data_root()) / DB_FILENAME)
    connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        row = connection.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise ResumeExpertError("JOB_NOT_FOUND", "岗位不存在", status_code=404)
        linked = [
            str(item["goal_id"])
            for item in connection.execute(
                "SELECT DISTINCT goal_id FROM evaluations WHERE job_id = ?", (job_id,)
            ).fetchall()
        ]
    except ResumeExpertError:
        raise
    except sqlite3.Error as exc:
        raise ResumeExpertError(
            "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
        ) from exc
    finally:
        connection.close()
    if linked and goal_id not in linked:
        raise ResumeExpertError(
            "JOB_GOAL_MISMATCH", "岗位不属于当前目标", status_code=409
        )


def _parse_output(raw: Any) -> dict[str, Any]:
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
            raw = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "专家返回不是合法 JSON", status_code=502
            ) from exc
    if not isinstance(raw, dict):
        raise ResumeExpertError("INVALID_OUTPUT", "专家返回必须是对象", status_code=502)
    return raw


def _has_tool_directive(text: str) -> bool:
    lowered = text.lower()
    return any(pattern in lowered for pattern in _FORBIDDEN_OUTPUT_PATTERNS)


def _validate_output(
    raw: Any, requirement_ids: list[str], segment_ids: list[str]
) -> dict[str, Any]:
    output = _parse_output(raw)
    unknown = set(output) - _OUTPUT_FIELDS
    if unknown:
        raise ResumeExpertError(
            "INVALID_OUTPUT", f"专家返回包含越权字段: {', '.join(sorted(unknown))}", status_code=502
        )
    matches_raw = output.get("matches", [])
    gaps_raw = output.get("gaps", [])
    suggestions_raw = output.get("suggestions", [])
    if not isinstance(matches_raw, list) or not isinstance(gaps_raw, list) or not isinstance(suggestions_raw, list):
        raise ResumeExpertError(
            "INVALID_OUTPUT", "matches / gaps / suggestions 必须是数组", status_code=502
        )

    requirement_set = set(requirement_ids)
    segment_set = set(segment_ids)
    covered: set[str] = set()
    matches: list[dict[str, Any]] = []
    for index, item in enumerate(matches_raw):
        if not isinstance(item, dict) or set(item) - {"requirement", "evidence"}:
            raise ResumeExpertError(
                "INVALID_OUTPUT", f"matches[{index}] 字段不合法", status_code=502
            )
        requirement = item.get("requirement")
        evidence = item.get("evidence")
        if not isinstance(requirement, str) or requirement not in requirement_set:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "专家引用了不存在的需求编号", status_code=502
            )
        if requirement in covered:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "同一需求编号出现了多次", status_code=502
            )
        if not isinstance(evidence, list) or not evidence:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "匹配项必须给出至少一条证据编号", status_code=502
            )
        if len(set(evidence)) != len(evidence) or any(
            not isinstance(segment, str) or segment not in segment_set
            for segment in evidence
        ):
            raise ResumeExpertError(
                "INVALID_OUTPUT", "专家引用了不存在的经历编号", status_code=502
            )
        covered.add(requirement)
        matches.append({"requirement": requirement, "evidence": list(evidence)})

    gaps: list[str] = []
    for item in gaps_raw:
        if not isinstance(item, str) or item not in requirement_set:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "专家引用了不存在的缺口编号", status_code=502
            )
        if item in covered:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "同一需求编号出现了多次", status_code=502
            )
        covered.add(item)
        gaps.append(item)
    if covered != requirement_set:
        raise ResumeExpertError(
            "INVALID_OUTPUT", "专家没有覆盖全部需求编号", status_code=502
        )

    suggestions: list[dict[str, str]] = []
    for index, item in enumerate(suggestions_raw):
        if not isinstance(item, dict) or set(item) - {"requirement", "text"}:
            raise ResumeExpertError(
                "INVALID_OUTPUT", f"suggestions[{index}] 字段不合法", status_code=502
            )
        requirement = item.get("requirement")
        text = item.get("text")
        if not isinstance(requirement, str) or requirement not in requirement_set:
            raise ResumeExpertError(
                "INVALID_OUTPUT", "建议引用了不存在的需求编号", status_code=502
            )
        if not isinstance(text, str) or not text.strip():
            raise ResumeExpertError(
                "INVALID_OUTPUT", "建议内容不能为空", status_code=502
            )
        text = " ".join(text.split())[:MAX_SUGGESTION]
        if _has_tool_directive(text):
            raise ResumeExpertError(
                "INVALID_OUTPUT", "专家返回了禁止的工具指令", status_code=502
            )
        suggestions.append({"requirement": requirement, "text": text})
    return {"matches": matches, "gaps": gaps, "suggestions": suggestions}


class ResumeExpert:
    """简历分析专家试点入口；实例无状态，映射只在单次 ``analyze`` 内存活。"""

    def __init__(self, gateway: ModelGateway | None = None):
        self._gateway = gateway
        self._active_mappings = 0

    def _get_gateway(self) -> ModelGateway:
        if self._gateway is None:
            # 专家输出不留在网关进程缓存里，避免缓存专家正文。
            self._gateway = ModelGateway(cache_limit=0)
        return self._gateway

    def status(self) -> dict[str, Any]:
        return {"enabled": _read_enabled(), "capability": CAPABILITY}

    def active_mappings(self) -> int:
        return self._active_mappings

    def analyze(self, body: Any) -> dict[str, Any]:
        if not _read_enabled():
            raise ResumeExpertError(
                "PILOT_DISABLED",
                "简历分析专家试点未开启，请使用普通分析",
                status_code=403,
            )
        request = _normalize_request(body)
        request_id = request.get("requestId")
        if request_id is None:
            request_id = f"resume-{uuid.uuid4().hex}"
        if not isinstance(request_id, str) or not request_id.strip():
            raise ResumeExpertError("INVALID_FIELD", "requestId 必须是非空字符串")
        request_id = request_id.strip()
        if len(request_id) > 128:
            raise ResumeExpertError("INVALID_FIELD", "requestId 过长")

        goal_id = request.get("goalId")
        goal_version = request.get("goalVersion")
        job_id = request.get("jobId")
        resume_version = request.get("resumeVersion")
        resume_path = request.get("resumePath")
        requirement_ids: list[str] = []
        segment_ids: list[str] = []
        state: str | None = None
        actual_micro: int | None = None
        error_code: str | None = None
        started = False
        try:
            if request.get("explicitRequest") is not True:
                raise ResumeExpertError(
                    "NOT_EXPLICIT",
                    "需要用户明确请求深入对照，简单请求走普通分析",
                    status_code=400,
                )
            if request.get("authorized") is not True:
                raise ResumeExpertError(
                    "UNAUTHORIZED",
                    "未确认数据去向与额外费用，不调用专家",
                    status_code=403,
                )
            if not isinstance(goal_id, str) or not goal_id.strip():
                raise ResumeExpertError("INVALID_FIELD", "goalId 必须是非空字符串")
            if not isinstance(goal_version, int) or isinstance(goal_version, bool) or goal_version < 1:
                raise ResumeExpertError("INVALID_FIELD", "goalVersion 必须是正整数")
            if not isinstance(job_id, str) or not job_id.strip():
                raise ResumeExpertError("INVALID_FIELD", "jobId 必须是非空字符串")
            if resume_path is not None and not isinstance(resume_path, str):
                raise ResumeExpertError("INVALID_FIELD", "resumePath 必须是字符串")
            if not isinstance(resume_version, str) or not resume_version.strip():
                raise ResumeExpertError("INVALID_FIELD", "resumeVersion 不能为空")
            if len(resume_version) > 128:
                raise ResumeExpertError("INVALID_FIELD", "resumeVersion 过长")

            _validate_goal_and_resume(
                goal_id.strip(), goal_version, resume_version.strip(), resume_path
            )
            _validate_job(job_id.strip(), goal_id.strip())

            literals: list[str] = []
            resume = request.get("resume")
            if resume is not None and not isinstance(resume, dict):
                raise ResumeExpertError("INVALID_FIELD", "resume 必须是对象")
            if isinstance(resume, dict):
                for key in _RESUME_STRIP_FIELDS:
                    if key in resume:
                        _collect_literals(resume[key], literals)
            for key in _STRIPPED_TOP_LEVEL:
                _collect_literals(request.get(key), literals)
            requirements = _project_requirements(request.get("requirements"), literals)
            segments = _project_segments(request.get("segments"), resume, literals)
            if len(requirements) < 2:
                raise ResumeExpertError(
                    "NOT_COMPLEX",
                    "至少需要两项岗位要求才进入深入对照",
                    status_code=400,
                )
            if _experience_count(segments) < 2:
                raise ResumeExpertError(
                    "NOT_COMPLEX",
                    "至少需要两段职责或成果经历才需要交叉比对",
                    status_code=400,
                )
            requirement_ids = [item["id"] for item in requirements]
            segment_ids = [item["id"] for item in segments]

            # 专家实际可见输入：只有编号与脱敏短句。
            payload = {
                "requirements": [
                    {"id": item["id"], "text": item["text"]} for item in requirements
                ],
                "segments": [
                    {"id": item["id"], "text": item["text"]} for item in segments
                ],
            }
            gateway_request = {
                "requestId": request_id,
                "goalId": goal_id.strip(),
                "version": goal_version,
                "capability": CAPABILITY,
                "resumeVersion": resume_version.strip(),
                "promptVersion": PROMPT_VERSION,
                "maxOutput": MAX_OUTPUT,
                "payload": payload,
            }
            self._active_mappings += 1
            started = True
            try:
                try:
                    response = self._get_gateway().invoke(gateway_request)
                except GatewayError as exc:
                    raise ResumeExpertError(
                        exc.code,
                        exc.message,
                        status_code=exc.status_code,
                        extra=exc.extra,
                    ) from exc
                state = response.get("state")
                actual_micro = response.get("actualMicro")
                if state != "settled" or "result" not in response:
                    raise ResumeExpertError(
                        "MODEL_UNKNOWN",
                        "模型结果未知，专家结果不采用，请人工核对",
                        status_code=502,
                        extra={
                            "requestId": request_id,
                            "state": state,
                            "actualMicro": actual_micro,
                        },
                    )
                validated = _validate_output(
                    response.get("result"), requirement_ids, segment_ids
                )
                return {
                    "requestId": request_id,
                    "goalId": goal_id.strip(),
                    "jobId": job_id.strip(),
                    "resumeVersion": resume_version.strip(),
                    **validated,
                    "usage": {
                        "state": state,
                        "provider": response.get("provider"),
                        "model": response.get("model"),
                        "reservedMicro": response.get("reservedMicro"),
                        "actualMicro": actual_micro,
                        "cached": bool(response.get("cached")),
                    },
                }
            finally:
                self._active_mappings -= 1
        except ResumeExpertError as exc:
            error_code = exc.code
            raise
        finally:
            audit_data: dict[str, Any] = {
                "requestId": request_id,
                "requirementCount": len(requirement_ids),
                "segmentCount": len(segment_ids),
                "state": state,
                "actualMicro": actual_micro,
                "error": error_code,
            }
            if isinstance(goal_id, str) and goal_id.strip():
                audit_data["goalId"] = goal_id.strip()
            if isinstance(job_id, str) and job_id.strip():
                audit_data["jobId"] = job_id.strip()
            _audit("analyze", "简历专家分析结束", audit_data)
            if started and self._active_mappings < 0:
                self._active_mappings = 0
