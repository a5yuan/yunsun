"""YS-15-A：统一岗位库的分目标评估与申请占用。

评估回答「这个岗位适合当前目标吗」，不表示已经投递；一个岗位在不同目标下
各有一条评分，而 ``job_reviews.submitted`` 是唯一的共享提交事实。

边界：

- 只读写 ``workspace.sqlite3`` 的 ``evaluations`` / ``application_claims``
  与 ``jobs`` / ``goals`` / ``job_reviews``；表结构由
  ``src/storage/migrations/0010_evaluations.sql`` 提供，必须经
  :meth:`WorkspaceStore.prepare` 应用。
- ``claim`` 只负责占用与结果登记，真正的通道由调用方注入 ``executor``；
  生产路由不接真实发送能力。
- 不修改岗位、复核或目标内容，不替调用方决定重试。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)


class EvaluationError(Exception):
    """带稳定错误码的评估/占用失败。API 层按 ``code`` 分支，不解析文案。"""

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
        raise EvaluationError("INVALID_FIELD", f"{field} 必须是非空字符串")
    return value.strip()


def _integer(value: Any, field: str, *, minimum: int, maximum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise EvaluationError("INVALID_FIELD", f"{field} 必须是整数")
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is None:
            raise EvaluationError("INVALID_FIELD", f"{field} 不能小于 {minimum}")
        raise EvaluationError(
            "INVALID_FIELD", f"{field} 必须在 {minimum} 到 {maximum} 之间"
        )
    return value


def _reasons(value: Any) -> list[Any]:
    """理由既可以是历史文本，也可以是带 matched/kind 的结构化对象。"""
    if not isinstance(value, list):
        raise EvaluationError("INVALID_FIELD", "reasons 必须是数组")
    normalized: list[Any] = []
    for item in value:
        if isinstance(item, str):
            if not item.strip():
                raise EvaluationError("INVALID_FIELD", "reasons 的每一项都必须是非空字符串")
            normalized.append(item.strip())
            continue
        if not isinstance(item, dict):
            raise EvaluationError(
                "INVALID_FIELD", "reasons 的每一项都必须是非空字符串或理由对象"
            )
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise EvaluationError("INVALID_FIELD", "理由对象的 text 必须是非空字符串")
        if "kind" in item and item["kind"] not in (
            "match",
            "mismatch",
            "insufficient",
        ):
            raise EvaluationError(
                "INVALID_FIELD", "理由 kind 只允许 match/mismatch/insufficient"
            )
        if (
            "matched" in item
            and item["matched"] is not None
            and not isinstance(item["matched"], bool)
        ):
            raise EvaluationError("INVALID_FIELD", "理由 matched 必须是布尔值或 null")
        entry = dict(item)
        entry["text"] = text.strip()
        normalized.append(entry)
    return normalized


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _evaluation(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["job_id"],
        "goal_id": row["goal_id"],
        "goal_version": int(row["goal_version"]),
        "score": int(row["score"]),
        "reasons": json.loads(row["reasons_json"]),
        "evaluated_at": int(row["updated_at"]),
    }


def _claim(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["job_id"],
        "goal_id": row["goal_id"],
        "goal_version": int(row["goal_version"]),
        "state": row["state"],
        "channel": row["channel"],
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


class EvaluationService:
    """岗位评分与申请占用的唯一写入口；实例可按需新建，数据只在工作台库。"""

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
            raise EvaluationError(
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
                raise EvaluationError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except EvaluationError:
                raise
            except sqlite3.Error as exc:
                raise EvaluationError(
                    "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
                ) from exc
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务；``BEGIN IMMEDIATE`` 让同一岗位的并发 claim 串行。"""
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise EvaluationError(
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
                    raise EvaluationError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def _require_goal(
        self, connection: sqlite3.Connection, goal_id: str, goal_version: int
    ) -> None:
        goal = connection.execute(
            "SELECT status, version FROM goals WHERE id = ?", (goal_id,)
        ).fetchone()
        if goal is None:
            raise EvaluationError("NOT_FOUND", "目标不存在", status_code=404)
        if goal["status"] == "paused":
            raise EvaluationError("GOAL_PAUSED", "目标已暂停", status_code=409)
        if goal_version != int(goal["version"]):
            raise EvaluationError(
                "STALE_INPUT",
                "目标版本已变化，请刷新后重新评分",
                status_code=409,
                extra={
                    "current_version": int(goal["version"]),
                    "goal_version": goal_version,
                },
            )

    def _require_job(self, connection: sqlite3.Connection, job_id: str) -> None:
        job = connection.execute(
            "SELECT 1 FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            raise EvaluationError("NOT_FOUND", "岗位不存在", status_code=404)

    def _require_review(
        self, connection: sqlite3.Connection, job_id: str
    ) -> int:
        """返回共享提交标记；复核行缺失是数据异常，绝不按未提交处理。"""
        review = connection.execute(
            "SELECT submitted FROM job_reviews WHERE job_id = ?", (job_id,)
        ).fetchone()
        if review is None:
            raise EvaluationError(
                "REVIEW_MISSING",
                "岗位复核记录缺失，禁止按未提交处理",
                status_code=500,
            )
        return int(review["submitted"])

    def save(
        self,
        job_id: str,
        goal_id: str,
        goal_version: int,
        score: int,
        reasons: list[Any],
    ) -> dict[str, Any]:
        """写一个「岗位 × 目标」的当前评分；同组合 upsert，不碰其他目标。"""
        job_id = _required_text(job_id, "job_id")
        goal_id = _required_text(goal_id, "goal_id")
        goal_version = _integer(goal_version, "goal_version", minimum=1)
        score = _integer(score, "score", minimum=0, maximum=100)
        normalized = _reasons(reasons)

        now = int(time.time())
        with self._transaction() as connection:
            self._require_job(connection, job_id)
            self._require_goal(connection, goal_id, goal_version)

            stored = connection.execute(
                "SELECT id FROM evaluations WHERE job_id = ? AND goal_id = ?",
                (job_id, goal_id),
            ).fetchone()
            if stored is None:
                connection.execute(
                    "INSERT INTO evaluations("
                    "id, job_id, goal_id, goal_version, score, reasons_json, "
                    "created_at, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"eval-{uuid.uuid4().hex[:16]}",
                        job_id,
                        goal_id,
                        goal_version,
                        score,
                        _dump(normalized),
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE evaluations SET "
                    "goal_version = ?, score = ?, reasons_json = ?, updated_at = ? "
                    "WHERE id = ?",
                    (goal_version, score, _dump(normalized), now, stored["id"]),
                )
            row = connection.execute(
                "SELECT * FROM evaluations WHERE job_id = ? AND goal_id = ?",
                (job_id, goal_id),
            ).fetchone()
        return _evaluation(row)

    @staticmethod
    def _strategy_for(
        connection: sqlite3.Connection, goal_id: str, goal_version: int
    ) -> str:
        """读取指定目标版本的策略；缺行按默认 balanced。"""
        row = connection.execute(
            "SELECT COALESCE(s.strategy, 'balanced') AS strategy "
            "FROM goals g LEFT JOIN goal_search_strategy s "
            "ON s.goal_id = g.id AND s.version = ? "
            "WHERE g.id = ?",
            (goal_version, goal_id),
        ).fetchone()
        if row is None:
            raise EvaluationError("NOT_FOUND", "目标不存在", status_code=404)
        return str(row["strategy"])

    def cache_key(
        self,
        job_id: str,
        goal_id: str,
        goal_version: int,
        strategy: str | None = None,
    ) -> str:
        """评估缓存键：岗位 + 目标 + 目标版本 + 策略。

        策略单独入键，同一版本显式换策略也会未命中；未显式传入时读取该
        目标版本已保存的策略（历史缺行按默认 balanced）。
        """
        job_id = _required_text(job_id, "job_id")
        goal_id = _required_text(goal_id, "goal_id")
        goal_version = _integer(goal_version, "goal_version", minimum=1)
        if strategy is not None:
            if not isinstance(strategy, str) or strategy.strip() not in (
                "broad",
                "balanced",
                "precise",
            ):
                raise EvaluationError(
                    "INVALID_FIELD", "strategy 只允许 broad / balanced / precise"
                )
            chosen = strategy.strip()
            with self._connect() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM goals WHERE id = ?", (goal_id,)
                ).fetchone()
                if exists is None:
                    raise EvaluationError(
                        "NOT_FOUND", "目标不存在", status_code=404
                    )
        else:
            with self._connect() as connection:
                chosen = self._strategy_for(connection, goal_id, goal_version)
        raw = f"{job_id}\x00{goal_id}\x00{goal_version}\x00{chosen}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def current_cache_key(self, job_id: str, goal_id: str) -> str:
        """按目标当前版本与当前策略生成缓存键。"""
        goal_id = _required_text(goal_id, "goal_id")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT version FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
        if row is None:
            raise EvaluationError("NOT_FOUND", "目标不存在", status_code=404)
        return self.cache_key(job_id, goal_id, int(row["version"]))

    def list_for_job(self, job_id: str) -> dict[str, Any]:
        """返回岗位在每个目标下的当前评分与共享提交事实；无评分不编造。"""
        job_id = _required_text(job_id, "job_id")
        with self._connect() as connection:
            self._require_job(connection, job_id)
            submitted = bool(self._require_review(connection, job_id))
            rows = connection.execute(
                "SELECT e.* FROM evaluations e "
                "JOIN goals g ON g.id = e.goal_id "
                "WHERE e.job_id = ? "
                "ORDER BY g.created_at, g.id",
                (job_id,),
            ).fetchall()
        return {
            "job_id": job_id,
            "submitted": submitted,
            "evaluations": [_evaluation(row) for row in rows],
        }

    def claim(
        self,
        job_id: str,
        goal_id: str,
        goal_version: int,
        channel: str,
        executor: Callable[[dict[str, Any]], Any] | None,
    ) -> dict[str, Any]:
        """占用岗位并调用注入的通道；成功写共享提交事实并清占用。

        ``begin immediate`` 事务内完成「查已提交 / 查占用 / 插入 pending」后
        立即提交，再在事务外调用 ``executor``，不持数据库锁等外部结果。
        执行抛异常时把占用转为 ``unknown`` 并保留，重启不自动解锁，调用方
        不得据此推断「没有提交」。

        返回的 ``state`` 为 ``submitted``（成功）、``unknown``（结果未知）；
        已提交 / 已有占用抛 ``ALREADY_CLAIMED``，两类都拒绝再次执行。
        """
        job_id = _required_text(job_id, "job_id")
        goal_id = _required_text(goal_id, "goal_id")
        goal_version = _integer(goal_version, "goal_version", minimum=1)
        channel = _required_text(channel, "channel")
        if executor is None:
            # 生产路由只返回 CHANNEL_DISABLED；首版不新增真实发送能力。
            raise EvaluationError(
                "CHANNEL_DISABLED",
                "当前版本未接入真实投递通道",
                status_code=409,
            )

        claim_id = f"claim-{uuid.uuid4().hex[:16]}"
        now = int(time.time())
        with self._transaction() as connection:
            self._require_job(connection, job_id)
            submitted = self._require_review(connection, job_id)
            if submitted:
                raise EvaluationError(
                    "ALREADY_CLAIMED",
                    "该岗位已提交，不能再次申请",
                    status_code=409,
                    extra={"state": "submitted", "submitted": True},
                )
            existing = connection.execute(
                "SELECT id, state FROM application_claims WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if existing is not None:
                raise EvaluationError(
                    "ALREADY_CLAIMED",
                    "该岗位已有未决申请，请先核实上次操作",
                    status_code=409,
                    extra={
                        "state": str(existing["state"]),
                        "claim_id": str(existing["id"]),
                        "submitted": False,
                    },
                )
            self._require_goal(connection, goal_id, goal_version)
            connection.execute(
                "INSERT INTO application_claims("
                "id, job_id, goal_id, goal_version, state, channel, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, ?, 'pending', ?, ?, ?)",
                (claim_id, job_id, goal_id, goal_version, channel, now, now),
            )

        context = {
            "claim_id": claim_id,
            "job_id": job_id,
            "goal_id": goal_id,
            "goal_version": goal_version,
            "channel": channel,
        }
        try:
            executor(context)
        except Exception:
            # 结果未知必须留下持久痕迹：占用转 unknown，不删除、不回滚。
            # 调用方读到的 state=unknown 就是「请先核实上次操作」的依据。
            failed_at = int(time.time())
            with self._transaction() as connection:
                connection.execute(
                    "UPDATE application_claims SET state = 'unknown', updated_at = ? "
                    "WHERE id = ?",
                    (failed_at, claim_id),
                )
            return {
                **context,
                "id": claim_id,
                "state": "unknown",
                "created_at": now,
                "updated_at": failed_at,
            }

        finished_at = int(time.time())
        with self._transaction() as connection:
            updated = connection.execute(
                "UPDATE job_reviews SET submitted = 1, updated_at = ? WHERE job_id = ?",
                (finished_at, job_id),
            )
            if updated.rowcount != 1:
                raise EvaluationError(
                    "REVIEW_MISSING",
                    "岗位复核记录缺失，无法登记提交",
                    status_code=500,
                )
            connection.execute(
                "DELETE FROM application_claims WHERE id = ?", (claim_id,)
            )
        return {
            **context,
            "id": claim_id,
            "state": "submitted",
            "created_at": now,
            "updated_at": finished_at,
        }
