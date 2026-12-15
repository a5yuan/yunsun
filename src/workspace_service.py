"""YS-20：首页快照服务（只读）。

首页只回答三个问题：有哪些岗位、什么需要确认、目前做到哪里。本服务在
**同一个只读事务**里向 ``jobs`` / ``evaluations`` / ``approvals`` / ``tasks``
取数，不调用模型、不恢复任务、不访问平台，也不写任何业务表。

- ``goal_id`` 为空：未归类手动视图，只取未绑定任何目标的记录；不内连接
  计划过滤，手动任务不要求关联计划。
- ``goal_id`` 非空：岗位限定当前目标的当前版本评估；版本不符时返回最新
  版本并按最新版本取数，不拼旧版本的评估 / 任务。
- 三个区各自 ``limit``，按更新时间 + 稳定标识倒序，独立分页。
- 单区失败只把可重试错误码放进 ``errors``，其它区保持可用。

表结构由发行包内迁移提供，必须经 :meth:`WorkspaceStore.prepare` 应用。
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.model_gateway import ModelGateway
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
SECTIONS = ("jobs", "pending", "progress")


class WorkspaceError(Exception):
    """带稳定错误码的快照请求失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _goal_key(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WorkspaceError("INVALID_FIELD", "goalId 必须是字符串")
    text = value.strip()
    return text or None


def _page_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if not isinstance(value, int) or isinstance(value, bool):
        raise WorkspaceError("INVALID_LIMIT", "limit 必须是整数")
    if value < 1 or value > MAX_LIMIT:
        raise WorkspaceError("INVALID_LIMIT", f"limit 必须在 1 到 {MAX_LIMIT} 之间")
    return value


def _version(value: Any) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise WorkspaceError("INVALID_VERSION", "version 必须是正整数")
    return value


def _encode_cursor(
    section: str, goal_id: str | None, version: int | None, time_value: int, item_id: str
) -> str:
    raw = json.dumps(
        {
            "s": section,
            "g": goal_id or "",
            "v": version,
            "t": int(time_value),
            "i": item_id,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(
    raw: str,
    section: str,
    goal_id: str | None,
    version: int | None,
) -> tuple[int, str]:
    """游标绑定分区、目标（含手动视图的空目标）、目标版本、排序时间与标识。"""
    if not isinstance(raw, str) or not raw.strip():
        raise WorkspaceError("INVALID_CURSOR", "cursor 必须是非空字符串")
    text = raw.strip()
    padding = "=" * (-len(text) % 4)
    try:
        value = json.loads(
            base64.urlsafe_b64decode(text + padding).decode("utf-8")
        )
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise WorkspaceError("INVALID_CURSOR", "cursor 不是有效的分页位置") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("INVALID_CURSOR", "cursor 不是有效的分页位置")
    time_value = value.get("t")
    item_id = value.get("i")
    if (
        value.get("s") != section
        or value.get("g") != (goal_id or "")
        or value.get("v") != version
        or not isinstance(time_value, int)
        or isinstance(time_value, bool)
        or not isinstance(item_id, str)
        or not item_id
    ):
        raise WorkspaceError("INVALID_CURSOR", "cursor 与当前目标或分区不匹配")
    return time_value, item_id


def _delivery_status(
    submitted: bool, drafted: bool, claim_state: str | None
) -> str:
    """共享提交事实优先；unknown 单列，草稿不算提交。"""
    if submitted:
        return "submitted"
    if claim_state == "unknown":
        return "unknown"
    if claim_state == "pending":
        return "pending"
    if drafted:
        return "drafted"
    return "new"


def _section_error(section: str, exc: BaseException) -> dict[str, Any]:
    return {
        "section": section,
        "code": "RETRYABLE",
        "retryable": True,
        "message": f"{type(exc).__name__}: {exc}",
    }


def _reasons(raw: Any) -> list[Any]:
    if raw is None:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"reasons_json 不可读: {exc}") from exc
    if not isinstance(value, list):
        raise ValueError("reasons_json 不是数组")
    return value


class WorkspaceService:
    """首页快照；实例可按需新建，数据只读自 ``workspace.sqlite3``。"""

    def __init__(
        self,
        *,
        clock: Callable[[], int] | None = None,
        gateway: ModelGateway | None = None,
    ) -> None:
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._gateway = gateway if gateway is not None else ModelGateway()
        self._ready_path: str | None = None

    # ── 存储管线 ──────────────────────────────────────────────────────

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise WorkspaceError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
                extra={"detail": result.get("detail", "")},
            )
        self._ready_path = path

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """一个只读事务覆盖三个区，读取同一快照。"""
        self._ensure_ready()
        path = Path(self._db_path())
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys = ON")
            try:
                connection.execute("BEGIN")
            except sqlite3.Error as exc:
                raise WorkspaceError(
                    "DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503
                ) from exc
            try:
                yield connection
            except WorkspaceError:
                raise
            except sqlite3.Error as exc:
                raise WorkspaceError(
                    "DB_ERROR", f"数据库操作失败: {exc}", status_code=503
                ) from exc
            finally:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
        finally:
            connection.close()

    # ── 助手开关 ──────────────────────────────────────────────────────

    def _assistant_available(self) -> bool:
        """网关已配置且路由到的供应商已授权才为 true；读不到按未配置处理。"""
        try:
            config = self._gateway.gateway_config()
        except Exception as exc:  # noqa: BLE001 - 配置坏了不能拖垮首页
            logger.warning(
                "读取模型网关配置失败（%s），首页按未配置处理", type(exc).__name__
            )
            return False
        providers = config.get("providers") or {}
        authorized = config.get("authorized") or {}
        routes = config.get("routes") or {}
        for key in ("primary", "fallback"):
            name = str(routes.get(key) or "").strip()
            if not name:
                continue
            provider = providers.get(name)
            if not isinstance(provider, dict):
                continue
            model = str(provider.get("model") or "").strip()
            if authorized.get(name) is True and model:
                return True
        return False

    # ── 对外入口 ──────────────────────────────────────────────────────

    def snapshot(
        self,
        goal_id: str | None = None,
        version: int | None = None,
        limit: int = DEFAULT_LIMIT,
        *,
        cursors: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """读取首页快照；只读、零模型调用、零任务恢复、零平台访问。"""
        goal_key = _goal_key(goal_id)
        requested_version = _version(version)
        page_limit = _page_limit(limit)
        cursor_map = dict(cursors or {})
        as_of = int(self._clock())
        assistant = self._assistant_available()
        errors: list[dict[str, Any]] = []

        with self._read() as connection:
            effective_version: int | None = None
            if goal_key is not None:
                goal_row = connection.execute(
                    "SELECT version FROM goals WHERE id = ?", (goal_key,)
                ).fetchone()
                if goal_row is None:
                    raise WorkspaceError(
                        "GOAL_NOT_FOUND", "目标不存在或已删除", status_code=404
                    )
                effective_version = int(goal_row["version"])

            # 版本不符：直接按最新版本重新取数，不拼接旧版本的评估 / 任务。
            conflict = (
                requested_version is not None
                and effective_version is not None
                and requested_version != effective_version
            )
            if conflict:
                logger.info(
                    "快照目标 %s 版本 %s 已过期，返回最新版本 %s",
                    goal_key,
                    requested_version,
                    effective_version,
                )

            decoded: dict[str, tuple[int, str] | None] = {}
            for section in SECTIONS:
                raw = None if conflict else cursor_map.get(section)
                if raw:
                    decoded[section] = _decode_cursor(
                        raw, section, goal_key, effective_version
                    )
                else:
                    decoded[section] = None

            sections: dict[str, list[dict[str, Any]]] = {}
            for section, query in (
                ("jobs", self._jobs_section),
                ("pending", self._pending_section),
                ("progress", self._progress_section),
            ):
                savepoint = f"snapshot_{section}"
                connection.execute(f"SAVEPOINT {savepoint}")
                try:
                    sections[section] = query(
                        connection,
                        goal_key,
                        effective_version,
                        page_limit,
                        decoded[section],
                        as_of,
                    )
                except Exception as exc:  # noqa: BLE001 - 单区失败不拖垮其它区
                    try:
                        connection.execute(f"ROLLBACK TO {savepoint}")
                        connection.execute(f"RELEASE {savepoint}")
                    except sqlite3.Error:
                        pass
                    logger.warning(
                        "首页快照分区 %s 读取失败（%s）", section, type(exc).__name__
                    )
                    errors.append(_section_error(section, exc))
                    sections[section] = []
                else:
                    connection.execute(f"RELEASE {savepoint}")

        return {
            "goalId": goal_key,
            "version": effective_version,
            "asOf": as_of,
            "assistant": assistant,
            "jobs": sections.get("jobs", []),
            "pending": sections.get("pending", []),
            "progress": sections.get("progress", []),
            "errors": errors,
        }

    # ── 三区查询 ──────────────────────────────────────────────────────

    def _jobs_section(
        self,
        connection: sqlite3.Connection,
        goal_id: str | None,
        version: int | None,
        limit: int,
        cursor: tuple[int, str] | None,
        as_of: int,
    ) -> list[dict[str, Any]]:
        if goal_id is None:
            # 未归类手动视图：没有绑定任何目标评估的岗位；不内连接计划过滤。
            clauses = [
                "NOT EXISTS ("
                "SELECT 1 FROM evaluations e WHERE e.job_id = j.id"
                ")"
            ]
            params: list[Any] = []
            select = (
                "SELECT j.id AS job_id, j.platform, j.title, j.updated_at, "
                "COALESCE(c.company, '') AS company, "
                "COALESCE(r.drafted, 0) AS drafted, "
                "COALESCE(r.submitted, 0) AS submitted, "
                "a.state AS claim_state, NULL AS score, "
                "NULL AS reasons_json, NULL AS evaluated_at "
            )
            joins = (
                "FROM jobs j "
                "LEFT JOIN job_company_index c ON c.job_id = j.id "
                "LEFT JOIN job_reviews r ON r.job_id = j.id "
                "LEFT JOIN application_claims a ON a.job_id = j.id "
            )
            evaluation_source = False
        else:
            select = (
                "SELECT j.id AS job_id, j.platform, j.title, j.updated_at, "
                "COALESCE(c.company, '') AS company, "
                "COALESCE(r.drafted, 0) AS drafted, "
                "COALESCE(r.submitted, 0) AS submitted, "
                "a.state AS claim_state, e.score AS score, "
                "e.reasons_json AS reasons_json, "
                "e.updated_at AS evaluated_at "
            )
            joins = (
                "FROM evaluations e "
                "JOIN jobs j ON j.id = e.job_id "
                "LEFT JOIN job_company_index c ON c.job_id = j.id "
                "LEFT JOIN job_reviews r ON r.job_id = j.id "
                "LEFT JOIN application_claims a ON a.job_id = j.id "
            )
            clauses = ["e.goal_id = ?", "e.goal_version = ?"]
            params = [goal_id, version]
            evaluation_source = True

        if cursor is not None:
            clauses.append(
                "(j.updated_at < ? OR (j.updated_at = ? AND j.id < ?))"
            )
            params.extend([cursor[0], cursor[0], cursor[1]])
        where = " AND ".join(clauses) if clauses else "1 = 1"
        rows = connection.execute(
            select
            + joins
            + "WHERE "
            + where
            + " ORDER BY j.updated_at DESC, j.id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()

        assistant_jobs: set[str] = set()
        if evaluation_source and goal_id is not None:
            assistant_jobs = self._plan_job_ids(connection, goal_id, version)

        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            job_id = row["job_id"]
            if job_id in seen:
                continue
            seen.add(job_id)
            submitted = bool(row["submitted"])
            drafted = bool(row["drafted"])
            if goal_id is None:
                source = "manual"
            else:
                source = "assistant" if job_id in assistant_jobs else "manual"
            items.append(
                {
                    "jobId": job_id,
                    "source": source,
                    "title": row["title"],
                    "platform": row["platform"],
                    "company": row["company"],
                    "score": (
                        int(row["score"]) if row["score"] is not None else None
                    ),
                    "reasons": _reasons(row["reasons_json"]),
                    "status": _delivery_status(
                        submitted, drafted, row["claim_state"]
                    ),
                    "submitted": submitted,
                    "drafted": drafted,
                    "updatedAt": int(row["updated_at"]),
                    "evaluatedAt": (
                        int(row["evaluated_at"])
                        if row["evaluated_at"] is not None
                        else None
                    ),
                }
            )
        return items

    @staticmethod
    def _plan_job_ids(
        connection: sqlite3.Connection, goal_id: str, version: int
    ) -> set[str]:
        """当前目标版本的计划步骤引用过的岗位 = 助手推荐来源。"""
        rows = connection.execute(
            "SELECT steps_json FROM goal_plans "
            "WHERE goal_id = ? AND goal_version = ?",
            (goal_id, version),
        ).fetchall()
        found: set[str] = set()
        for row in rows:
            data = json.loads(row["steps_json"])
            steps = data.get("steps") if isinstance(data, dict) else data
            if not isinstance(steps, list):
                continue
            for step in steps:
                if isinstance(step, dict):
                    job_id = step.get("jobId")
                    if isinstance(job_id, str) and job_id.strip():
                        found.add(job_id.strip())
        return found

    def _pending_section(
        self,
        connection: sqlite3.Connection,
        goal_id: str | None,
        version: int | None,
        limit: int,
        cursor: tuple[int, str] | None,
        as_of: int,
    ) -> list[dict[str, Any]]:
        clauses = ["a.status = 'pending'"]
        params: list[Any] = []
        if goal_id is None:
            clauses.append("t.goal_id IS NULL")
        else:
            clauses.append("t.goal_id = ?")
            clauses.append("t.goal_version = ?")
            params.extend([goal_id, version])
        if cursor is not None:
            clauses.append(
                "(a.created_at < ? OR (a.created_at = ? AND a.id < ?))"
            )
            params.extend([cursor[0], cursor[0], cursor[1]])
        rows = connection.execute(
            "SELECT a.id, a.task_id, a.seq, a.op_json, a.created_at, a.expires_at "
            "FROM approvals a JOIN tasks t ON t.id = a.task_id "
            "WHERE "
            + " AND ".join(clauses)
            + " ORDER BY a.created_at DESC, a.id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            approval_id = row["id"]
            if approval_id in seen:
                continue
            seen.add(approval_id)
            try:
                op = json.loads(row["op_json"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"op_json 不可读: {exc}") from exc
            if not isinstance(op, dict):
                raise ValueError("op_json 不是对象")
            reason = op.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                action = op.get("action") or op.get("kind") or ""
                reason = str(action).strip() or "待确认"
            target = op.get("target")
            if not isinstance(target, str) or not target.strip():
                to = op.get("to")
                if isinstance(to, list):
                    target = ", ".join(str(item) for item in to)
                elif isinstance(to, str):
                    target = to
                else:
                    target = ""
            items.append(
                {
                    "approvalId": approval_id,
                    "taskId": row["task_id"],
                    "reason": reason.strip(),
                    "target": target.strip(),
                    "action": str(op.get("action") or op.get("kind") or "").strip(),
                    "seq": int(row["seq"]),
                    "createdAt": int(row["created_at"]),
                    "expiresAt": int(row["expires_at"]),
                    "expired": int(row["expires_at"]) <= as_of,
                }
            )
        return items

    def _progress_section(
        self,
        connection: sqlite3.Connection,
        goal_id: str | None,
        version: int | None,
        limit: int,
        cursor: tuple[int, str] | None,
        as_of: int,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if goal_id is None:
            # 手动任务的 goal_id 为空，不要求关联计划。
            clauses.append("t.goal_id IS NULL")
        else:
            # 直接绑定该目标版本的任务，加上当前计划（goal_plans / plan_runs）
            # 引用的任务；用 OR 合并，不内连接计划过滤手动绑定任务。
            clauses.append(
                "(t.goal_id = ? AND t.goal_version = ? "
                "OR t.id IN (SELECT r.task_id FROM goal_plans p "
                "JOIN plan_runs r ON r.plan_id = p.id "
                "WHERE p.goal_id = ? AND p.goal_version = ?))"
            )
            params.extend([goal_id, version, goal_id, version])
        if cursor is not None:
            clauses.append(
                "(t.updated_at < ? OR (t.updated_at = ? AND t.id < ?))"
            )
            params.extend([cursor[0], cursor[0], cursor[1]])
        rows = connection.execute(
            "SELECT t.id, t.owner, t.state, t.updated_at, "
            "(SELECT COUNT(*) FROM task_steps s WHERE s.task_id = t.id) AS total, "
            "(SELECT COUNT(*) FROM task_steps s WHERE s.task_id = t.id "
            " AND s.state = 'done') AS done "
            "FROM tasks t WHERE "
            + " AND ".join(clauses)
            + " ORDER BY t.updated_at DESC, t.id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            task_id = row["id"]
            if task_id in seen:
                continue
            seen.add(task_id)
            blocked_reason = None
            if row["state"] in ("blocked", "failed"):
                failed = connection.execute(
                    "SELECT action FROM task_steps WHERE task_id = ? "
                    "AND state = 'failed' ORDER BY seq LIMIT 1",
                    (task_id,),
                ).fetchone()
                blocked_reason = failed["action"] if failed is not None else None
            items.append(
                {
                    "taskId": task_id,
                    "done": int(row["done"]),
                    "total": int(row["total"]),
                    "state": row["state"],
                    "owner": row["owner"],
                    "blockedReason": blocked_reason,
                    "updatedAt": int(row["updated_at"]),
                }
            )
        return items
