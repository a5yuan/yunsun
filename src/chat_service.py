"""YS-21：上下文对话预览与目标变更确认。

对话只产生候选变更，不直接写库、不批准平台动作、不绕过手动页字段校验：

- ``preview`` 校验目标访问权与所选岗位关联，只把所选岗位的允许字段投影进
  模型请求（不拼同页其他岗位、整段历史或简历），经
  ``ModelGateway.invoke(capability="chat")`` 取回候选 patch，由程序签发短期
  预览凭据 ``previewId``；编辑后重新签发会令旧凭据失效。
- ``cancel`` 只清内存草稿与预览凭据，零数据库写入。
- ``confirm`` 在 ``BEGIN IMMEDIATE`` 写事务里先查 ``goal_change_receipts``：
  同 request 同内容同标识返回原 ``{goalId, savedVersion}``，否则拒绝；新确认
  校验凭据未过期、会话 / 目标 / 版本 / 最终内容摘要匹配后，在同一事务完成
  目标硬条件升版、``goal_versions`` 追加、旧计划 ``obsolete``、策略继承、
  审计与回执。硬条件必须实际变化（回执约束 ``saved_version=base_version+1``）。

表结构由 ``src/storage/migrations/0017_chat_receipts.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用。时间统一 UTC 整数秒。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.goal_service import (
    GoalError,
    GoalService,
    _dump,
    _goal,
    _hard_conditions,
)
from src.goal_service import _text as _goal_text
from src.library_service import LibraryError, LibraryService
from src.model_gateway import GatewayError, ModelGateway
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

logger = logging.getLogger(__name__)

CAPABILITY = "chat"
PROMPT_VERSION = "ys21-chat-preview-1"
MAX_OUTPUT = 800
MAX_MESSAGE = 2000
PREVIEW_TTL_SECONDS = 300
DEFAULT_SESSION = "local"
MAX_STALE_PREVIEWS = 512

# 对话只能建议修改这些目标字段；status / 审批动作 / 平台操作不在其中。
EDITABLE_FIELDS = ("title", "city", "query", "work_mode", "hard_conditions")
_TEXT_PATCH_FIELDS = ("city", "query", "work_mode")

# 只把所选岗位的这些公开字段交给模型；联系方式、招聘者、链接、原始标识、
# 其他岗位与简历一律不进入 payload。
JOB_ALLOWED_FIELDS = (
    "job_id",
    "title",
    "company",
    "salary",
    "location",
    "city",
    "experience",
    "degree",
    "skills",
    "welfare",
    "industry",
    "company_stage",
    "company_scale",
    "company_intro",
    "jd",
)
_JOB_TEXT_LIMITS = {"jd": 2000, "company_intro": 600}

# 与 goal_service.patch 相同的目标公开字段；不含 resume_path。
_GOAL_PAYLOAD_FIELDS = (
    "id",
    "title",
    "platform",
    "city",
    "query",
    "work_mode",
    "hard_conditions",
    "status",
    "version",
)


class ChatError(Exception):
    """带稳定错误码的对话失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChatError("INVALID_FIELD", f"{field} 必须是非空字符串")
    return value.strip()


def _positive_int(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ChatError("INVALID_FIELD", f"{field} 必须是正整数")
    return value


def _optional_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    return _positive_int(value, field)


def _normalize_patch(patch: Any) -> dict[str, Any]:
    """校验候选变更字段，与手动页字段校验保持同一套规则。"""
    if not isinstance(patch, dict) or not patch:
        raise ChatError("INVALID_PATCH", "patch 必须是非空对象")
    unknown = sorted(set(patch) - set(EDITABLE_FIELDS))
    if unknown:
        raise ChatError(
            "INVALID_PATCH",
            f"patch 包含不允许修改的字段: {', '.join(unknown)}",
        )
    normalized: dict[str, Any] = {}
    try:
        if "title" in patch:
            normalized["title"] = _goal_text(
                patch.get("title"), "title", required=True
            )
        for name in _TEXT_PATCH_FIELDS:
            if name in patch:
                normalized[name] = _goal_text(patch.get(name), name)
        if "hard_conditions" in patch:
            normalized["hard_conditions"] = _hard_conditions(
                patch.get("hard_conditions")
            )
    except GoalError as exc:
        raise ChatError("INVALID_PATCH", exc.message) from exc
    return normalized


def _parse_model_output(raw: Any) -> Any:
    """模型只允许返回候选变更；字符串形式的 JSON 先解析。"""
    value = raw
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            value = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ChatError(
                "INVALID_OUTPUT", "模型返回不是合法 JSON", status_code=502
            ) from exc
    if not isinstance(value, dict):
        raise ChatError("INVALID_OUTPUT", "模型返回必须是对象", status_code=502)
    if "patch" in value:
        value = value.get("patch")
    return value


def _project_job(detail: dict[str, Any]) -> dict[str, Any]:
    """只保留岗位允许字段；缺失 / 空值不写入。"""
    projected: dict[str, Any] = {}
    for name in JOB_ALLOWED_FIELDS:
        if name not in detail:
            continue
        value = detail.get(name)
        if value is None:
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            limit = _JOB_TEXT_LIMITS.get(name)
            projected[name] = text[:limit] if limit else text
        elif isinstance(value, (list, dict)):
            if not value:
                continue
            projected[name] = value
        else:
            projected[name] = value
    return projected


def _project_goal(goal: dict[str, Any]) -> dict[str, Any]:
    return {name: goal.get(name) for name in _GOAL_PAYLOAD_FIELDS}


class ChatService:
    """对话预览与确认入口；实例可按需新建，业务数据只落在工作台库。"""

    def __init__(
        self,
        *,
        gateway: ModelGateway | None = None,
        goals: GoalService | None = None,
        library: LibraryService | None = None,
        clock: Callable[[], int] | None = None,
        preview_ttl: int = PREVIEW_TTL_SECONDS,
    ) -> None:
        self._gateway = (
            gateway if gateway is not None else ModelGateway(cache_limit=0)
        )
        self._goals = goals if goals is not None else GoalService()
        self._library = library if library is not None else LibraryService()
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._preview_ttl = max(1, int(preview_ttl))
        self._ready_path: str | None = None
        self._preview_lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._active_by_scope: dict[tuple[str, str], str] = {}
        # 被新预览取代（编辑重签发 / 同会话同目标新签发）的旧凭据；
        # 确认时返回 PREVIEW_STALE 而不是笼统的 PREVIEW_INVALID。
        self._stale_previews: OrderedDict[str, int] = OrderedDict()
        self._notify_lock = threading.Lock()
        self._subscribers: list[Callable[[dict[str, Any]], Any]] = []
        self._last_notified: dict[str, int] = {}

    # ── 存储管线 ──────────────────────────────────────────────────────────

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
            raise ChatError(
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
                raise ChatError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except ChatError:
                raise
            except sqlite3.Error as exc:
                raise ChatError(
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
                raise ChatError(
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
                    raise ChatError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    # ── 预览存储（仅内存，短期凭据） ─────────────────────────────────────

    def _drop_preview(self, preview_id: str) -> None:
        record = self._previews.pop(preview_id, None)
        if record is None:
            return
        scope = (record["session"], record["goal_id"])
        if self._active_by_scope.get(scope) == preview_id:
            self._active_by_scope.pop(scope, None)

    def _supersede_preview(self, preview_id: str) -> None:
        """旧凭据被新预览取代：记入 stale 并移除活动项。"""
        record = self._previews.get(preview_id)
        if record is None:
            return
        self._stale_previews.pop(preview_id, None)
        self._stale_previews[preview_id] = int(record["expires_at"])
        while len(self._stale_previews) > MAX_STALE_PREVIEWS:
            self._stale_previews.popitem(last=False)
        self._drop_preview(preview_id)

    def _issue_preview(
        self,
        *,
        session: str,
        goal_id: str,
        base_version: int,
        job_id: str | None,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        now = self._now()
        preview_id = f"p-{uuid.uuid4().hex[:16]}"
        record = {
            "preview_id": preview_id,
            "session": session,
            "goal_id": goal_id,
            "base_version": base_version,
            "job_id": job_id,
            "patch": patch,
            "payload_hash": _digest({"goalId": goal_id, "patch": patch}),
            "created_at": now,
            "expires_at": now + self._preview_ttl,
        }
        with self._preview_lock:
            scope = (session, goal_id)
            previous = self._active_by_scope.get(scope)
            if previous:
                self._supersede_preview(previous)
            self._previews[preview_id] = record
            self._active_by_scope[scope] = preview_id
        return record

    def _require_preview(self, preview_id: str) -> dict[str, Any]:
        with self._preview_lock:
            record = self._previews.get(preview_id)
            if record is None:
                if preview_id in self._stale_previews:
                    raise ChatError(
                        "PREVIEW_STALE",
                        "预览凭据已被编辑后的新预览取代，请使用最新预览",
                        status_code=409,
                    )
                raise ChatError(
                    "PREVIEW_INVALID",
                    "预览凭据无效或已被重新签发",
                    status_code=409,
                )
            if self._now() >= int(record["expires_at"]):
                self._drop_preview(preview_id)
                raise ChatError(
                    "PREVIEW_EXPIRED",
                    "预览凭据已过期，请重新生成",
                    status_code=410,
                    extra={"expiresAt": int(record["expires_at"])},
                )
            return dict(record)

    def cancel(self, goal_id: str, preview_id: str, *, session: str = DEFAULT_SESSION) -> dict[str, Any]:
        """取消只清除内存草稿凭据，不打开数据库、不写目标 / 计划 / 审批。"""
        goal_id = _required_text(goal_id, "goalId")
        preview_id = _required_text(preview_id, "previewId")
        session = _required_text(session, "sessionId")
        cancelled = False
        with self._preview_lock:
            record = self._previews.get(preview_id)
            if (
                record is not None
                and record["goal_id"] == goal_id
                and record["session"] == session
            ):
                self._drop_preview(preview_id)
                cancelled = True
        return {"cancelled": cancelled}

    # ── 岗位关联与允许字段 ────────────────────────────────────────────────

    def _load_job(self, goal_id: str, job_id: str) -> dict[str, Any]:
        """校验岗位存在且不归属于别的目标，返回允许字段投影。"""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, title, platform FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise ChatError("JOB_NOT_FOUND", "岗位不存在", status_code=404)
            linked = [
                str(item["goal_id"])
                for item in connection.execute(
                    "SELECT DISTINCT goal_id FROM evaluations WHERE job_id = ?",
                    (job_id,),
                ).fetchall()
            ]
            if linked and goal_id not in linked:
                raise ChatError(
                    "JOB_GOAL_MISMATCH", "岗位不属于当前目标", status_code=409
                )
            head = {
                "job_id": str(row["id"]),
                "title": str(row["title"]),
                "platform": str(row["platform"]),
            }
        try:
            detail = self._library.detail(job_id)
        except LibraryError as exc:
            if exc.code == "NOT_FOUND":
                return _project_job(head)
            raise ChatError(
                exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
            ) from exc
        # 只取一份快照的字段，并经白名单投影；其他岗位 / 历史 / 简历不进请求。
        return _project_job(detail)

    def _active_plan_count(self, goal_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM goal_plans WHERE goal_id = ? "
                "AND state IN ('ready', 'running', 'paused')",
                (goal_id,),
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    # ── 模型预览 ──────────────────────────────────────────────────────────

    def preview(
        self,
        goal_id: Any,
        version: Any,
        job_id: Any,
        message: Any,
        *,
        session: str = DEFAULT_SESSION,
        preview_id: str | None = None,
        edited_patch: Any = None,
    ) -> dict[str, Any]:
        """生成候选变更预览；带 ``preview_id`` + ``edited_patch`` 时重新签发。"""
        goal_id = _required_text(goal_id, "goalId")
        session = _required_text(session or DEFAULT_SESSION, "sessionId")
        requested = _optional_int(version, "version")
        message_text = "" if message is None else message
        if not isinstance(message_text, str):
            raise ChatError("INVALID_FIELD", "message 必须是字符串")
        message_text = message_text.strip()
        if len(message_text) > MAX_MESSAGE:
            raise ChatError("INVALID_FIELD", "message 过长")
        job_key: str | None = None
        if job_id is not None and job_id != "":
            if not isinstance(job_id, str) or not job_id.strip():
                raise ChatError("INVALID_FIELD", "jobId 必须是非空字符串")
            job_key = job_id.strip()

        if edited_patch is not None:
            if not preview_id:
                raise ChatError("INVALID_FIELD", "编辑后重新签发需要 previewId")
            return self._reissue_preview(
                session=session,
                goal_id=goal_id,
                preview_id=preview_id,
                patch=edited_patch,
            )
        if preview_id:
            raise ChatError("INVALID_FIELD", "重新签发需要提供编辑后的 patch")
        if not message_text:
            raise ChatError("INVALID_FIELD", "message 不能为空")

        try:
            goal = self._goals.get(goal_id)
        except GoalError as exc:
            raise ChatError(
                exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
            ) from exc
        if goal is None:
            raise ChatError("GOAL_NOT_FOUND", "目标不存在", status_code=404)
        current_version = int(goal["version"])
        if requested is not None and requested != current_version:
            raise ChatError(
                "VERSION_CONFLICT",
                "目标已被修改，请刷新后重试",
                status_code=409,
                extra={"current_version": current_version},
            )
        base_version = requested if requested is not None else current_version

        job_payload = None
        if job_key is not None:
            job_payload = self._load_job(goal_id, job_key)

        payload = {
            "task": "goal_change_preview",
            "message": message_text,
            "goal": _project_goal(goal),
            "job": job_payload,
        }
        gateway_request = {
            "requestId": f"chat-{uuid.uuid4().hex[:16]}",
            "goalId": goal_id,
            "version": base_version,
            "capability": CAPABILITY,
            "resumeVersion": "none",
            "promptVersion": PROMPT_VERSION,
            "maxOutput": MAX_OUTPUT,
            "payload": payload,
        }
        try:
            response = self._gateway.invoke(gateway_request)
        except GatewayError as exc:
            raise ChatError(
                exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
            ) from exc
        if response.get("state") != "settled" or "result" not in response:
            raise ChatError(
                "MODEL_UNKNOWN",
                "模型结果未知，未生成预览，请重试或手动编辑",
                status_code=502,
                extra={"state": response.get("state")},
            )
        candidate = _parse_model_output(response.get("result"))
        patch = _normalize_patch(candidate)
        record = self._issue_preview(
            session=session,
            goal_id=goal_id,
            base_version=base_version,
            job_id=job_key,
            patch=patch,
        )
        return self._preview_view(goal, record)

    def _reissue_preview(
        self,
        *,
        session: str,
        goal_id: str,
        preview_id: str,
        patch: Any,
    ) -> dict[str, Any]:
        """编辑后由服务重新签发；旧 previewId 立即失效。"""
        old = self._require_preview(preview_id)
        if old["session"] != session:
            raise ChatError(
                "PREVIEW_SESSION_MISMATCH", "预览凭据不属于当前会话", status_code=409
            )
        if old["goal_id"] != goal_id:
            raise ChatError(
                "PREVIEW_GOAL_MISMATCH", "预览凭据不属于当前目标", status_code=409
            )
        try:
            goal = self._goals.get(goal_id)
        except GoalError as exc:
            raise ChatError(
                exc.code, exc.message, status_code=exc.status_code, extra=exc.extra
            ) from exc
        if goal is None:
            raise ChatError("GOAL_NOT_FOUND", "目标不存在", status_code=404)
        current_version = int(goal["version"])
        if current_version != int(old["base_version"]):
            raise ChatError(
                "VERSION_CONFLICT",
                "目标已被修改，请刷新后重试",
                status_code=409,
                extra={"current_version": current_version},
            )
        normalized = _normalize_patch(patch)
        with self._preview_lock:
            self._supersede_preview(preview_id)
            record = self._issue_preview(
                session=session,
                goal_id=goal_id,
                base_version=current_version,
                job_id=old.get("job_id"),
                patch=normalized,
            )
        return self._preview_view(goal, record)

    def _preview_view(
        self, goal: dict[str, Any], record: dict[str, Any]
    ) -> dict[str, Any]:
        patch = record["patch"]
        before = {name: goal.get(name) for name in patch}
        changed = any(patch[name] != goal.get(name) for name in patch)
        hard_changed = (
            "hard_conditions" in patch
            and patch["hard_conditions"] != goal.get("hard_conditions")
        )
        stops_plans = bool(hard_changed and self._active_plan_count(goal["id"]) > 0)
        return {
            "previewId": record["preview_id"],
            "before": before,
            "patch": patch,
            "expiresAt": int(record["expires_at"]),
            "changed": changed,
            "hardChange": hard_changed,
            "requiresConfirm": hard_changed,
            "stopsActivePlans": stops_plans,
        }

    # ── 确认写入 ──────────────────────────────────────────────────────────

    def confirm(
        self,
        goal_id: Any,
        *,
        preview_id: Any,
        request_id: Any,
        expected_version: Any = None,
        patch: Any = None,
        session: str = DEFAULT_SESSION,
    ) -> dict[str, Any]:
        """用户确认后原子提交；同请求重放返回原结果，不重复升版。"""
        goal_id = _required_text(goal_id, "goalId")
        preview_key = _required_text(preview_id, "previewId")
        request_key = _required_text(request_id, "requestId")
        if len(request_key) > 128:
            raise ChatError("INVALID_FIELD", "requestId 过长")
        session = _required_text(session or DEFAULT_SESSION, "sessionId")
        expected = _optional_int(expected_version, "expectedVersion")
        supplied_patch = None if patch is None else _normalize_patch(patch)
        supplied_hash = (
            _digest({"goalId": goal_id, "patch": supplied_patch})
            if supplied_patch is not None
            else None
        )

        with self._transaction() as connection:
            receipts = connection.execute(
                "SELECT request_id, goal_id, preview_id, payload_hash, "
                "base_version, saved_version "
                "FROM goal_change_receipts "
                "WHERE request_id = ? OR preview_id = ?",
                (request_key, preview_key),
            ).fetchall()
            for row in receipts:
                if str(row["request_id"]) == request_key:
                    if (
                        str(row["goal_id"]) != goal_id
                        or str(row["preview_id"]) != preview_key
                        or (
                            supplied_hash is not None
                            and str(row["payload_hash"]) != supplied_hash
                        )
                        or (
                            expected is not None
                            and expected != int(row["base_version"])
                        )
                    ):
                        raise ChatError(
                            "IDEMPOTENCY_CONFLICT",
                            "相同 requestId 对应了不同内容或标识",
                            status_code=409,
                        )
                    return {
                        "goalId": str(row["goal_id"]),
                        "savedVersion": int(row["saved_version"]),
                    }
                if str(row["preview_id"]) == preview_key:
                    raise ChatError(
                        "PREVIEW_CONFLICT",
                        "预览凭据已被其他请求确认",
                        status_code=409,
                    )

            record = self._require_preview(preview_key)
            if record["session"] != session:
                raise ChatError(
                    "PREVIEW_SESSION_MISMATCH",
                    "预览凭据不属于当前会话",
                    status_code=409,
                )
            if record["goal_id"] != goal_id:
                raise ChatError(
                    "PREVIEW_GOAL_MISMATCH",
                    "预览凭据不属于当前目标",
                    status_code=409,
                )
            final_patch = (
                record["patch"] if supplied_patch is None else supplied_patch
            )
            payload_hash = (
                record["payload_hash"]
                if supplied_hash is None
                else supplied_hash
            )
            if payload_hash != record["payload_hash"]:
                raise ChatError(
                    "PREVIEW_PATCH_MISMATCH",
                    "最终内容与预览不一致，请编辑后重新生成预览",
                    status_code=409,
                )
            if expected is not None and expected != int(record["base_version"]):
                raise ChatError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": int(record["base_version"])},
                )

            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if row is None:
                raise ChatError("GOAL_NOT_FOUND", "目标不存在", status_code=404)
            current = _goal(row)
            current_version = int(current["version"])
            if current_version != int(record["base_version"]):
                raise ChatError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": current_version},
                )

            hard_changed = (
                "hard_conditions" in final_patch
                and final_patch["hard_conditions"] != current["hard_conditions"]
            )
            if not hard_changed:
                if all(
                    final_patch[name] == current.get(name) for name in final_patch
                ):
                    raise ChatError(
                        "NO_CHANGE", "内容没有变化，无需确认", status_code=400
                    )
                raise ChatError(
                    "NO_VERSION_BUMP",
                    "对话确认只提交会产生新版本的硬条件变更",
                    status_code=400,
                )

            now = self._now()
            next_version = current_version + 1
            hard_json = _dump(final_patch["hard_conditions"])
            connection.execute(
                "INSERT INTO goal_versions("
                "goal_id, version, hard_conditions, created_at"
                ") VALUES(?, ?, ?, ?)",
                (goal_id, next_version, hard_json, now),
            )
            connection.execute(
                "UPDATE goal_plans SET state = 'obsolete' "
                "WHERE goal_id = ? AND state IN ('ready', 'running', 'paused')",
                (goal_id,),
            )
            strategy_row = connection.execute(
                "SELECT strategy FROM goal_search_strategy "
                "WHERE goal_id = ? AND version = ?",
                (goal_id, current_version),
            ).fetchone()
            inherited = (
                str(strategy_row["strategy"])
                if strategy_row is not None
                else "balanced"
            )
            connection.execute(
                "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                "VALUES(?, ?, ?)",
                (goal_id, next_version, inherited),
            )
            updates = [
                "version = ?",
                "hard_conditions = ?",
                "updated_at = ?",
            ]
            params: list[Any] = [next_version, hard_json, now]
            for name in ("title", "city", "query", "work_mode"):
                if name in final_patch:
                    updates.append(f"{name} = ?")
                    params.append(final_patch[name])
            params.append(goal_id)
            updated = connection.execute(
                f"UPDATE goals SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            if updated.rowcount != 1:
                raise ChatError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": current_version},
                )
            connection.execute(
                "INSERT INTO goal_change_receipts("
                "request_id, preview_id, goal_id, payload_hash, "
                "base_version, saved_version, saved_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    request_key,
                    preview_key,
                    goal_id,
                    payload_hash,
                    current_version,
                    next_version,
                    now,
                ),
            )
            detail = {
                "requestId": request_key,
                "previewId": preview_key,
                "fromVersion": current_version,
                "toVersion": next_version,
                "changed": sorted(final_patch),
                "payloadHash": payload_hash,
            }
            if record.get("job_id"):
                detail["jobId"] = record["job_id"]
            connection.execute(
                "INSERT INTO audit_events("
                "at, actor, action, subject, decision, detail_json"
                ") VALUES(?, ?, ?, ?, ?, ?)",
                (
                    now,
                    "chat",
                    "goal.confirm",
                    goal_id,
                    "saved",
                    _canonical(detail),
                ),
            )

        with self._preview_lock:
            self._drop_preview(preview_key)
        self._notify({"goalId": goal_id, "savedVersion": next_version})
        return {"goalId": goal_id, "savedVersion": next_version}

    # ── 订阅通知 ──────────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        with self._notify_lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._notify_lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def _notify(self, event: dict[str, Any]) -> None:
        """提交成功后通知订阅者；旧版本事件不覆盖新版本，失败只留痕不回滚。"""
        goal_id = str(event["goalId"])
        version = int(event["savedVersion"])
        with self._notify_lock:
            last = int(self._last_notified.get(goal_id, 0))
            if version <= last:
                return
            self._last_notified[goal_id] = version
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(dict(event))
            except Exception as exc:  # noqa: BLE001 - 通知失败不影响已提交结果
                logger.warning(
                    "YS-21 对话确认通知订阅者失败（%s: %s），目标 %s v%s 已提交，可重新加载",
                    type(exc).__name__,
                    exc,
                    goal_id,
                    version,
                )
