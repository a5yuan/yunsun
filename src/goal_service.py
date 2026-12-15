"""目标服务：创建、列出、编辑、暂停/恢复与硬条件版本快照。

目标头 ``goals`` 保存当前内容与状态；每次硬条件变化追加一行 ``goal_versions``。
``title`` / ``city`` / ``query`` / ``work_mode`` / ``resume_path`` 属于非硬字段，
只更新当前目标，不产生新版本。表结构由
``src/storage/migrations/0002_goals.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与校验。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

_STATUSES = ("active", "paused")
_TEXT_FIELDS = ("city", "query", "work_mode", "resume_path")
_MISSING = object()


class GoalError(Exception):
    """带稳定错误码的目标失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _first(body: dict[str, Any], *names: str) -> Any:
    """按顺序取第一个非 None 字段；用于首次引导的字段别名。"""
    for name in names:
        if body.get(name) is not None:
            return body[name]
    return None


def _text(value: Any, field: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise GoalError("INVALID_FIELD", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        raise GoalError("INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise GoalError("INVALID_FIELD", f"{field} 不能为空")
        return None
    return text


def _hard_conditions(value: Any) -> dict[str, Any]:
    """规范化硬条件：必须是 JSON 对象；键排序后去掉无关空白。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise GoalError("INVALID_FIELD", "hard_conditions 必须是对象")
    try:
        normalized = json.loads(
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )
    except (TypeError, ValueError) as exc:
        raise GoalError("INVALID_FIELD", f"hard_conditions 不是合法 JSON: {exc}") from exc
    if not isinstance(normalized, dict):
        raise GoalError("INVALID_FIELD", "hard_conditions 必须是对象")
    return normalized


def _dump(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _diff(old: dict[str, Any], new: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """返回变化的键和逐项差异；缺失与显式 null 视为不同。"""
    changed: list[str] = []
    diff: list[dict[str, Any]] = []
    for key in sorted(set(old) | set(new)):
        before = old.get(key, _MISSING)
        after = new.get(key, _MISSING)
        if before == after:
            continue
        changed.append(key)
        diff.append(
            {
                "key": key,
                "from": None if before is _MISSING else before,
                "to": None if after is _MISSING else after,
            }
        )
    return changed, diff


def _goal(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "platform": row["platform"],
        "city": row["city"],
        "query": row["query"],
        "work_mode": row["work_mode"],
        "resume_path": row["resume_path"],
        "hard_conditions": json.loads(row["hard_conditions"]),
        "status": row["status"],
        "version": int(row["version"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


class GoalService:
    """目标读写入口；实例可按需新建，数据只落在 ``workspace.sqlite3``。"""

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
            raise GoalError(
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
                raise GoalError(
                    "FOREIGN_KEYS_OFF", "无法开启外键", status_code=500
                )
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except GoalError:
                raise
            except sqlite3.Error as exc:
                raise GoalError(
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
                raise GoalError(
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
                    raise GoalError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM goals ORDER BY created_at, id"
            ).fetchall()
        return [_goal(row) for row in rows]

    def get(self, goal_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        return _goal(row) if row is not None else None

    def create(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise GoalError("INVALID_REQUEST", "请求体必须是对象")
        title = _text(body.get("title"), "title", required=True)
        # 首次引导直接提交 site / city_name / keyword_search，这里做别名兼容；
        # 固定契约的 platform / city / work_mode 优先。
        platform = _text(_first(body, "platform", "site"), "platform", required=True)
        fields = {
            "city": _text(_first(body, "city", "city_name"), "city"),
            "query": _text(body.get("query"), "query"),
            "work_mode": _text(body.get("work_mode"), "work_mode"),
            "resume_path": _text(body.get("resume_path"), "resume_path"),
        }
        if fields["work_mode"] is None and "keyword_search" in body:
            fields["work_mode"] = (
                "keyword_search" if body.get("keyword_search") is True else "manual"
            )
        hard = _hard_conditions(body.get("hard_conditions"))

        now = int(time.time())
        goal_id = f"goal-{uuid.uuid4().hex[:16]}"
        hard_json = _dump(hard)
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO goals("
                "id, title, platform, city, query, work_mode, resume_path, "
                "hard_conditions, status, version, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)",
                (
                    goal_id,
                    title,
                    platform,
                    fields["city"],
                    fields["query"],
                    fields["work_mode"],
                    fields["resume_path"],
                    hard_json,
                    now,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO goal_versions(goal_id, version, hard_conditions, created_at) "
                "VALUES(?, 1, ?, ?)",
                (goal_id, hard_json, now),
            )
            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        return _goal(row)

    def patch(self, goal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise GoalError("INVALID_REQUEST", "请求体必须是对象")
        if "status" in body and body.get("status") not in _STATUSES:
            raise GoalError("INVALID_STATUS", "status 只允许 active 或 paused")
        title = _text(body.get("title"), "title", required=True) if "title" in body else _MISSING
        fields = {
            name: _text(body.get(name), name)
            for name in _TEXT_FIELDS
            if name in body
        }
        has_hard = "hard_conditions" in body
        hard = _hard_conditions(body.get("hard_conditions")) if has_hard else None
        confirm = body.get("confirm") is True
        expected = body.get("expected_version")
        if expected is not None and (
            not isinstance(expected, int) or isinstance(expected, bool)
        ):
            raise GoalError("INVALID_FIELD", "expected_version 必须是整数")

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if row is None:
                raise GoalError("NOT_FOUND", "目标不存在", status_code=404)
            current = _goal(row)
            if expected is not None and expected != current["version"]:
                raise GoalError(
                    "VERSION_CONFLICT",
                    "目标已被修改，请刷新后重试",
                    status_code=409,
                    extra={"current_version": current["version"]},
                )

            hard_changed = has_hard and hard != current["hard_conditions"]
            if hard_changed and not confirm:
                changed, diff = _diff(current["hard_conditions"], hard)
                raise GoalError(
                    "NEED_CONFIRM",
                    "修改硬条件需要确认",
                    status_code=200,
                    extra={
                        "changed": changed,
                        "diff": diff,
                        "current_version": current["version"],
                        "next_version": current["version"] + 1,
                    },
                )

            now = int(time.time())
            updates = ["updated_at = ?"]
            params: list[Any] = [now]
            if hard_changed:
                next_version = current["version"] + 1
                hard_json = _dump(hard)
                connection.execute(
                    "INSERT INTO goal_versions("
                    "goal_id, version, hard_conditions, created_at"
                    ") VALUES(?, ?, ?, ?)",
                    (goal_id, next_version, hard_json, now),
                )
                # 升版本与废弃旧计划同一事务：旧计划不能继续执行或冒充当前版本。
                connection.execute(
                    "UPDATE goal_plans SET state = 'obsolete' "
                    "WHERE goal_id = ? "
                    "AND state IN ('ready', 'running', 'paused')",
                    (goal_id,),
                )
                # YS-28：硬条件升版继承前版策略；前版缺行按默认 balanced。
                strategy_row = connection.execute(
                    "SELECT strategy FROM goal_search_strategy "
                    "WHERE goal_id = ? AND version = ?",
                    (goal_id, current["version"]),
                ).fetchone()
                inherited = (
                    strategy_row["strategy"]
                    if strategy_row is not None
                    else "balanced"
                )
                connection.execute(
                    "INSERT INTO goal_search_strategy(goal_id, version, strategy) "
                    "VALUES(?, ?, ?)",
                    (goal_id, next_version, inherited),
                )
                updates.extend(["version = ?", "hard_conditions = ?"])
                params.extend([next_version, hard_json])
            if title is not _MISSING:
                updates.append("title = ?")
                params.append(title)
            for name, value in fields.items():
                updates.append(f"{name} = ?")
                params.append(value)
            if "status" in body:
                updates.append("status = ?")
                params.append(body["status"])
            params.append(goal_id)
            connection.execute(
                f"UPDATE goals SET {', '.join(updates)} WHERE id = ?", params
            )
            row = connection.execute(
                "SELECT * FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        return _goal(row)

    def set_paused(self, goal_id: str, paused: bool) -> dict[str, Any]:
        """暂停/恢复的语义化入口；不改内容版本。"""
        return self.patch(goal_id, {"status": "paused" if paused else "active"})

    def versions(self, goal_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if exists is None:
                raise GoalError("NOT_FOUND", "目标不存在", status_code=404)
            rows = connection.execute(
                "SELECT version, hard_conditions, created_at FROM goal_versions "
                "WHERE goal_id = ? ORDER BY version DESC",
                (goal_id,),
            ).fetchall()
        return [
            {
                "version": int(row["version"]),
                "hard_conditions": json.loads(row["hard_conditions"]),
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ]
