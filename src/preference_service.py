"""YS-17：结构化记忆与偏好。

偏好只表示某个目标下的软排序倾向，不是事实、硬条件或投递授权。

- ``preference_history`` 每个 ``(goal_id, entry_id)`` 按修订号追加；
  当前值取最大 ``revision``。删除用 tombstone 软删，保留历史供核对。
- 推测条目必须带 ``feedback_id``；同一 ``(goal_id, feedback_id)`` 重复写入
  幂等。不同目标即使指向同一岗位也各写各的，不按岗位广播。
- 衰减公式：``confidence * 0.5 ** ((now - observed_at) / 2592000)``；
  未来时间返回 ``INVALID_TIME``。
- 学习开关默认关闭。关闭时拒绝新反馈，重新开启只接收开启时间之后的反馈。

表结构由 ``src/storage/migrations/0015_preference_history.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

MONTH_SECONDS = 2592000
MIN_WEIGHT = 0.1

# 只允许软排序字段。硬条件从 goals.hard_conditions 读取；即使这里列了
# 同名字段，只要目标当前版本把它当硬条件，写入仍然会被拒绝。
SOFT_KEYS = frozenset(
    {
        "work_mode",
        "job_type",
        "company_size",
        "company_stage",
        "industry",
        "salary",
        "salary_range",
        "benefits",
        "shift",
        "overtime",
        "travel",
        "remote",
        "team_size",
        "management",
    }
)

OPS = frozenset({"confirm", "correct", "revert", "delete"})

# 软删墓碑：正常写入不允许空值或 confirmed + 0 置信度，因此可以安全识别。
_DELETED_VALUE = ""


class PreferenceError(Exception):
    """带稳定错误码的偏好失败。API 层按 ``code`` 分支，不解析文案。"""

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
        raise PreferenceError("INVALID_FIELD", f"{field} 必须是非空字符串")
    return value.strip()


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, field)


def _integer(value: Any, field: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise PreferenceError("INVALID_FIELD", f"{field} 必须是整数")
    if value < minimum:
        raise PreferenceError("INVALID_FIELD", f"{field} 不能小于 {minimum}")
    return value


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PreferenceError("INVALID_FIELD", "confidence 必须是 0 到 1 之间的数字")
    result = float(value)
    if result < 0 or result > 1:
        raise PreferenceError("INVALID_FIELD", "confidence 必须在 0 到 1 之间")
    return result


def weight(confidence: Any, observed_at: Any, now: Any) -> float:
    """按 30 天半衰期计算推测权重；未来观察时间视为异常。"""
    conf = _confidence(confidence)
    observed = _integer(observed_at, "observed_at")
    moment = _integer(now, "now")
    if observed > moment:
        raise PreferenceError("INVALID_TIME", "observed_at 不能晚于当前时间")
    return conf * 0.5 ** ((moment - observed) / MONTH_SECONDS)


def _hard_keys(goal: dict[str, Any]) -> set[str]:
    value = goal.get("hard_conditions")
    if not isinstance(value, dict):
        return set()
    return {str(key) for key in value}


def _is_tombstone(row: sqlite3.Row) -> bool:
    return (
        row["kind"] == "confirmed"
        and row["pref_value"] == _DELETED_VALUE
        and float(row["confidence"]) == 0.0
    )


def _source(row: sqlite3.Row, *, inferred: bool) -> dict[str, Any] | None:
    job_id = row["job_id"]
    feedback_id = row["feedback_id"]
    if job_id is None and feedback_id is None:
        return None
    job_available = job_id is not None and row["live_job_id"] is not None
    if inferred:
        available = bool(job_available and feedback_id)
    else:
        available = job_id is None or job_available
    return {
        "job_id": job_id,
        "feedback_id": feedback_id,
        "available": bool(available),
    }


class PreferenceService:
    """目标偏好的唯一读写入口；实例可按需新建，数据只落在工作台库。"""

    def __init__(self, *, clock: Callable[[], int | float] | None = None) -> None:
        self._clock = clock if clock is not None else time.time
        self._ready_path: str | None = None

    @staticmethod
    def weight(confidence: Any, observed_at: Any, now: Any) -> float:
        return weight(confidence, observed_at, now)

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise PreferenceError(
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
                raise PreferenceError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except PreferenceError:
                raise
            except sqlite3.Error as exc:
                raise PreferenceError(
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
                raise PreferenceError(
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
                    raise PreferenceError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def _require_goal(self, connection: sqlite3.Connection, goal_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT id, status, version, hard_conditions FROM goals WHERE id = ?",
            (goal_id,),
        ).fetchone()
        if row is None:
            raise PreferenceError("NOT_FOUND", "目标不存在", status_code=404)
        try:
            hard = json.loads(row["hard_conditions"] or "{}")
        except (TypeError, ValueError) as exc:
            raise PreferenceError(
                "DB_ERROR", f"目标硬条件不是合法 JSON: {exc}", status_code=500
            ) from exc
        return {
            "id": row["id"],
            "status": row["status"],
            "version": int(row["version"]),
            "hard_conditions": hard,
        }

    def _require_job(self, connection: sqlite3.Connection, job_id: str) -> None:
        row = connection.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise PreferenceError("NOT_FOUND", "岗位不存在", status_code=404)

    def _require_soft_key(self, goal: dict[str, Any], key: str) -> None:
        if key in _hard_keys(goal):
            raise PreferenceError(
                "HARD_CONDITION",
                f"{key} 是目标当前版本的硬条件，只能回目标编辑页修改",
                status_code=409,
                extra={"key": key},
            )
        if key not in SOFT_KEYS:
            raise PreferenceError(
                "HARD_CONDITION",
                f"{key} 不在软偏好白名单内，不能写入偏好",
                status_code=409,
                extra={"key": key},
            )

    def _read_learning(
        self, connection: sqlite3.Connection
    ) -> tuple[bool, int | None]:
        row = connection.execute(
            "SELECT learning, enabled_at FROM preference_settings WHERE scope = 'global'"
        ).fetchone()
        if row is None:
            return False, None
        enabled_at = row["enabled_at"]
        return bool(row["learning"]), (
            int(enabled_at) if enabled_at is not None else None
        )

    def learning(self) -> dict[str, Any]:
        with self._connect() as connection:
            enabled, enabled_at = self._read_learning(connection)
        return {"learning": enabled, "enabled_at": enabled_at}

    def set_learning(self, enabled: Any) -> dict[str, Any]:
        """关闭后拒绝新反馈；重新开启只接受开启时间之后的观察。"""
        if type(enabled) is not bool:
            raise PreferenceError("INVALID_FIELD", "learning 必须是布尔值")
        now = _integer(int(self._clock()), "now")
        with self._transaction() as connection:
            current = connection.execute(
                "SELECT learning, enabled_at FROM preference_settings "
                "WHERE scope = 'global'"
            ).fetchone()
            if enabled:
                if current is not None and bool(current["learning"]):
                    enabled_at = current["enabled_at"]
                    if enabled_at is None:
                        enabled_at = now
                else:
                    enabled_at = now
            else:
                enabled_at = None
            connection.execute(
                "INSERT INTO preference_settings(scope, learning, enabled_at, updated_at) "
                "VALUES('global', ?, ?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET "
                "learning = excluded.learning, "
                "enabled_at = excluded.enabled_at, "
                "updated_at = excluded.updated_at",
                (1 if enabled else 0, enabled_at, now),
            )
        return {
            "learning": bool(enabled),
            "enabled_at": int(enabled_at) if enabled_at is not None else None,
        }

    def _current_rows(
        self,
        connection: sqlite3.Connection,
        goal_id: str,
        *,
        entry_id: str | None = None,
    ) -> list[sqlite3.Row]:
        sql = (
            "SELECT p.*, j.id AS live_job_id FROM preference_history p "
            "LEFT JOIN jobs j ON j.id = p.job_id "
            "WHERE p.goal_id = ? "
            "AND p.revision = ("
            "  SELECT max(h.revision) FROM preference_history h "
            "  WHERE h.goal_id = p.goal_id AND h.entry_id = p.entry_id"
            ")"
        )
        params: list[Any] = [goal_id]
        if entry_id is not None:
            sql += " AND p.entry_id = ?"
            params.append(entry_id)
        sql += " ORDER BY p.entry_id"
        return connection.execute(sql, params).fetchall()

    def _entries(
        self,
        rows: list[sqlite3.Row],
        goal: dict[str, Any],
        *,
        now: int,
        learning: bool,
    ) -> list[dict[str, Any]]:
        hard_keys = _hard_keys(goal)
        confirmed_keys = {
            str(row["pref_key"])
            for row in rows
            if not _is_tombstone(row) and row["kind"] == "confirmed"
        }
        entries: list[dict[str, Any]] = []
        for row in rows:
            if _is_tombstone(row):
                continue
            key = str(row["pref_key"])
            kind = str(row["kind"])
            inferred = kind == "inferred"
            initial = float(row["confidence"])
            current = (
                weight(initial, int(row["observed_at"]), now) if inferred else 1.0
            )
            source = _source(row, inferred=inferred)
            blocked: list[str] = []
            if key in hard_keys:
                blocked.append("HARD_CONDITION")
            if inferred:
                if not learning:
                    blocked.append("LEARNING_OFF")
                if source is None or not source["available"]:
                    blocked.append("SOURCE_UNAVAILABLE")
                if current < MIN_WEIGHT:
                    blocked.append("LOW_WEIGHT")
                if key in confirmed_keys:
                    blocked.append("CONFIRMED_PREFERENCE")
            usable = not blocked
            entries.append(
                {
                    "id": row["entry_id"],
                    "goal_id": row["goal_id"],
                    "revision": int(row["revision"]),
                    "kind": kind,
                    "key": key,
                    "pref_key": key,
                    "value": row["pref_value"],
                    "pref_value": row["pref_value"],
                    "source": source,
                    "confidence": initial,
                    "initial_confidence": initial,
                    "weight": current,
                    "current_confidence": current,
                    "observed_at": int(row["observed_at"]),
                    "usable": usable,
                    "blocked_by": blocked,
                }
            )
        entries.sort(
            key=lambda item: (
                0 if item["kind"] == "confirmed" else 1,
                item["key"],
                -item["observed_at"],
                item["id"],
            )
        )
        return entries

    def _entry(
        self,
        connection: sqlite3.Connection,
        goal: dict[str, Any],
        entry_id: str,
        *,
        now: int,
    ) -> dict[str, Any]:
        rows = self._current_rows(connection, goal["id"], entry_id=entry_id)
        learning, _ = self._read_learning(connection)
        for item in self._entries(rows, goal, now=now, learning=learning):
            if item["id"] == entry_id:
                return item
        raise PreferenceError("NOT_FOUND", "偏好条目不存在", status_code=404)

    def list(self, goal_id: str) -> list[dict[str, Any]]:
        """返回目标下所有当前修订；推测条目附来源、初始与当前可信度。"""
        goal_id = _required_text(goal_id, "goal_id")
        now = _integer(int(self._clock()), "now")
        with self._connect() as connection:
            goal = self._require_goal(connection, goal_id)
            learning, _ = self._read_learning(connection)
            rows = self._current_rows(connection, goal_id)
        return self._entries(rows, goal, now=now, learning=learning)

    def ranked(self, goal_id: str) -> list[dict[str, Any]]:
        """只返回可参与排序的条目，供 YS-19 消费；低权重/关闭学习不出现。"""
        return [item for item in self.list(goal_id) if item["usable"]]

    def record_feedback(
        self,
        goal_id: str,
        feedback_id: str,
        key: str,
        value: str,
        confidence: float,
        *,
        job_id: str | None = None,
        observed_at: int | None = None,
    ) -> dict[str, Any]:
        """写一条推测；同一目标下同一 feedback 重复调用返回原条目。"""
        goal_id = _required_text(goal_id, "goal_id")
        feedback_id = _required_text(feedback_id, "feedback_id")
        key = _required_text(key, "key")
        value = _required_text(value, "value")
        conf = _confidence(confidence)
        job = _optional_text(job_id, "job_id")
        now = _integer(int(self._clock()), "now")
        observed = now if observed_at is None else _integer(observed_at, "observed_at")
        if observed > now:
            raise PreferenceError("INVALID_TIME", "observed_at 不能晚于当前时间")

        entry_id = (
            "pref-"
            + hashlib.sha1(f"{goal_id}\0{feedback_id}".encode("utf-8")).hexdigest()[:16]
        )
        with self._transaction() as connection:
            goal = self._require_goal(connection, goal_id)
            self._require_soft_key(goal, key)

            history = connection.execute(
                "SELECT * FROM preference_history "
                "WHERE goal_id = ? AND feedback_id = ? "
                "ORDER BY revision",
                (goal_id, feedback_id),
            ).fetchall()
            if history:
                origin = history[0]
                latest = history[-1]
                if _is_tombstone(latest):
                    raise PreferenceError(
                        "CONFLICT",
                        "该反馈对应的偏好已删除，不能重新写入",
                        status_code=409,
                        extra={
                            "entry_id": latest["entry_id"],
                            "current_revision": int(latest["revision"]),
                            "deleted": True,
                        },
                    )
                same = (
                    origin["pref_key"] == key
                    and origin["pref_value"] == value
                    and abs(float(origin["confidence"]) - conf) < 1e-9
                )
                if not same:
                    raise PreferenceError(
                        "CONFLICT",
                        "同一 feedback 已写入不同的偏好内容",
                        status_code=409,
                        extra={
                            "entry_id": latest["entry_id"],
                            "current_revision": int(latest["revision"]),
                        },
                    )
                return self._entry(connection, goal, latest["entry_id"], now=now)

            learning, enabled_at = self._read_learning(connection)
            if not learning:
                raise PreferenceError(
                    "LEARNING_DISABLED",
                    "学习已关闭，不写入新的推测",
                    status_code=409,
                )
            if enabled_at is not None and observed < enabled_at:
                raise PreferenceError(
                    "LEARNING_DISABLED",
                    "反馈早于本次学习开启时间，不回放关闭期间的行为",
                    status_code=409,
                    extra={"enabled_at": int(enabled_at), "observed_at": observed},
                )

            if job is not None:
                self._require_job(connection, job)
            try:
                connection.execute(
                    "INSERT INTO preference_history("
                    "goal_id, entry_id, revision, pref_key, pref_value, kind, "
                    "job_id, feedback_id, confidence, observed_at"
                    ") VALUES(?, ?, 1, ?, ?, 'inferred', ?, ?, ?, ?)",
                    (goal_id, entry_id, key, value, job, feedback_id, conf, observed),
                )
            except sqlite3.IntegrityError as exc:
                raise PreferenceError(
                    "CONFLICT",
                    f"偏好写入冲突: {exc}",
                    status_code=409,
                    extra={"entry_id": entry_id},
                ) from exc
            return self._entry(connection, goal, entry_id, now=now)

    def _insert_revision(
        self,
        connection: sqlite3.Connection,
        *,
        goal_id: str,
        entry_id: str,
        revision: int,
        key: str,
        value: str,
        kind: str,
        job_id: str | None,
        feedback_id: str | None,
        confidence: float,
        observed_at: int,
    ) -> None:
        try:
            connection.execute(
                "INSERT INTO preference_history("
                "goal_id, entry_id, revision, pref_key, pref_value, kind, "
                "job_id, feedback_id, confidence, observed_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    goal_id,
                    entry_id,
                    revision,
                    key,
                    value,
                    kind,
                    job_id,
                    feedback_id,
                    confidence,
                    observed_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PreferenceError(
                "CONFLICT",
                f"偏好修订冲突: {exc}",
                status_code=409,
                extra={"entry_id": entry_id, "current_revision": revision - 1},
            ) from exc

    def change(
        self,
        goal_id: str,
        entry_id: str,
        revision: int,
        op: str,
        value: str | None = None,
    ) -> dict[str, Any]:
        """乐观锁修改：确认、纠正、撤销上一版或软删除。"""
        goal_id = _required_text(goal_id, "goal_id")
        entry_id = _required_text(entry_id, "entry_id")
        expected = _integer(revision, "revision", minimum=1)
        if not isinstance(op, str) or op.strip().lower() not in OPS:
            raise PreferenceError(
                "INVALID_OP", "op 只允许 confirm / correct / revert / delete"
            )
        action = op.strip().lower()
        if action in ("confirm", "correct"):
            new_value = _optional_text(value, "value")
            if action == "correct" and new_value is None:
                raise PreferenceError("INVALID_FIELD", "correct 必须提供 value")
        else:
            new_value = None

        now = _integer(int(self._clock()), "now")
        with self._transaction() as connection:
            goal = self._require_goal(connection, goal_id)
            rows = self._current_rows(connection, goal_id, entry_id=entry_id)
            row = rows[0] if rows else None
            if row is None or _is_tombstone(row):
                raise PreferenceError("NOT_FOUND", "偏好条目不存在", status_code=404)
            self._require_soft_key(goal, str(row["pref_key"]))
            current_revision = int(row["revision"])
            if current_revision != expected:
                raise PreferenceError(
                    "CONFLICT",
                    "偏好已被修改，请刷新后重试",
                    status_code=409,
                    extra={
                        "entry_id": entry_id,
                        "current_revision": current_revision,
                    },
                )

            if action in ("confirm", "correct"):
                chosen = new_value if new_value is not None else row["pref_value"]
                if not chosen:
                    raise PreferenceError("INVALID_FIELD", "value 不能为空")
                self._insert_revision(
                    connection,
                    goal_id=goal_id,
                    entry_id=entry_id,
                    revision=current_revision + 1,
                    key=str(row["pref_key"]),
                    value=chosen,
                    kind="confirmed",
                    job_id=row["job_id"],
                    feedback_id=row["feedback_id"],
                    confidence=1.0,
                    observed_at=now,
                )
                return self._entry(connection, goal, entry_id, now=now)

            if action == "revert":
                if current_revision == 1:
                    connection.execute(
                        "DELETE FROM preference_history "
                        "WHERE goal_id = ? AND entry_id = ?",
                        (goal_id, entry_id),
                    )
                    return {
                        "id": entry_id,
                        "goal_id": goal_id,
                        "deleted": True,
                        "mode": "removed",
                        "revision": current_revision,
                    }
                previous = connection.execute(
                    "SELECT * FROM preference_history "
                    "WHERE goal_id = ? AND entry_id = ? AND revision = ?",
                    (goal_id, entry_id, current_revision - 1),
                ).fetchone()
                if previous is None or _is_tombstone(previous):
                    raise PreferenceError(
                        "DB_ERROR", "偏好上一版缺失，无法撤销", status_code=500
                    )
                self._insert_revision(
                    connection,
                    goal_id=goal_id,
                    entry_id=entry_id,
                    revision=current_revision + 1,
                    key=str(previous["pref_key"]),
                    value=str(previous["pref_value"]),
                    kind=str(previous["kind"]),
                    job_id=previous["job_id"],
                    feedback_id=previous["feedback_id"],
                    confidence=float(previous["confidence"]),
                    observed_at=int(previous["observed_at"]),
                )
                return self._entry(connection, goal, entry_id, now=now)

            # delete：追加墓碑，保留历史供核对，list 不再返回该条。
            self._insert_revision(
                connection,
                goal_id=goal_id,
                entry_id=entry_id,
                revision=current_revision + 1,
                key=str(row["pref_key"]),
                value=_DELETED_VALUE,
                kind="confirmed",
                job_id=row["job_id"],
                feedback_id=row["feedback_id"],
                confidence=0.0,
                observed_at=now,
            )
            return {
                "id": entry_id,
                "goal_id": goal_id,
                "deleted": True,
                "mode": "soft",
                "revision": current_revision + 1,
            }

    def confirm(
        self,
        goal_id: str,
        entry_id: str,
        revision: int,
        value: str | None = None,
    ) -> dict[str, Any]:
        return self.change(goal_id, entry_id, revision, "confirm", value)

    def revert(self, goal_id: str, entry_id: str, revision: int) -> dict[str, Any]:
        return self.change(goal_id, entry_id, revision, "revert")

    def delete(self, goal_id: str, entry_id: str, revision: int) -> dict[str, Any]:
        return self.change(goal_id, entry_id, revision, "delete")
