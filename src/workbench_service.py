"""YS-27-A：批量复核与投递工作台（服务层）。

一次请求冻结 ``(request_id, action, job_ids)``，逐项重新校验共享提交事实、
未决占用与动作幂等，只记录内部处理结果。本切片**不发送任何外部消息**：
``enqueue`` 只写工作台标记，不调用邮件 / 投递通道，也不创建
``application_claims`` 占用。

职责边界：

- ``workbench_batches`` / ``workbench_items`` 是请求与逐项结果的审计记录；
  表结构由 ``src/storage/migrations/0013_workbench.sql`` 提供，必须经
  :meth:`WorkspaceStore.prepare` 应用。
- 业务事实仍以原服务为准：``job_reviews.submitted`` 是唯一提交事实，
  ``application_claims`` 是唯一未决占用；``prepare`` 原子写入
  本地模板正文与 ``job_reviews.drafted=1``，不把草稿当成提交。
- ``review`` 只写工作台内部复核标记（``workbench_items`` 里
  ``action='review' AND result='done'``）；权威复核仍归 YS-06，
  本服务不碰 ``review_service`` / ``tracking.json``。
- 不依赖 HTTP / 前端 / 浏览器；路由层只做参数解析和错误码映射。
"""
from __future__ import annotations

import base64
import binascii
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
MAX_BATCH_SIZE = 500
MAX_REQUEST_ID = 128
ACTIONS = ("review", "favorite", "prepare", "enqueue")
BUCKETS = ("review", "prepare", "enqueue", "verify", "submitted")

# 动作成功时写入 reason 的稳定短码；跳过 / 失败也用短码，前端按 code 翻译。
_DONE_REASONS = {
    "review": "REVIEWED",
    "favorite": "FAVORITED",
    "prepare": "DRAFTED",
    "enqueue": "ENQUEUED",
}


class WorkbenchError(Exception):
    """带稳定错误码的工作台失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _request_id(value: Any) -> str:
    if not isinstance(value, str):
        raise WorkbenchError("INVALID_FIELD", "request_id 必须是字符串")
    text = value.strip()
    if not text:
        raise WorkbenchError("INVALID_FIELD", "request_id 不能为空")
    if len(text) > MAX_REQUEST_ID:
        raise WorkbenchError(
            "INVALID_FIELD", f"request_id 不能超过 {MAX_REQUEST_ID} 个字符"
        )
    return text


def _action(value: Any) -> str:
    if not isinstance(value, str):
        raise WorkbenchError("INVALID_ACTION", "action 必须是字符串")
    name = value.strip().lower()
    if name not in ACTIONS:
        raise WorkbenchError(
            "INVALID_ACTION", "action 只允许 review / favorite / prepare / enqueue"
        )
    return name


def _job_ids(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise WorkbenchError("INVALID_FIELD", "job_ids 必须是非空数组")
    if len(value) > MAX_BATCH_SIZE:
        raise WorkbenchError(
            "INVALID_FIELD", f"job_ids 最多 {MAX_BATCH_SIZE} 个"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise WorkbenchError(
                "INVALID_FIELD", "job_ids 的每一项都必须是非空字符串"
            )
        job_id = item.strip()
        if job_id in seen:
            raise WorkbenchError(
                "DUPLICATE_JOB_ID", f"job_ids 含重复岗位: {job_id}"
            )
        seen.add(job_id)
        normalized.append(job_id)
    return normalized


def _bucket(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise WorkbenchError("INVALID_BUCKET", "bucket 必须是字符串")
    name = value.strip().lower()
    if not name:
        return ""
    if name not in BUCKETS:
        raise WorkbenchError(
            "INVALID_BUCKET",
            "bucket 只允许 review / prepare / enqueue / verify / submitted",
        )
    return name


def _page_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if not isinstance(value, int) or isinstance(value, bool):
        raise WorkbenchError("INVALID_LIMIT", "limit 必须是整数")
    if value < 1 or value > MAX_LIMIT:
        raise WorkbenchError(
            "INVALID_LIMIT", f"limit 必须在 1 到 {MAX_LIMIT} 之间"
        )
    return value


def _encode_cursor(updated_at: int, job_id: str) -> str:
    raw = json.dumps(
        {"updated_at": int(updated_at), "id": job_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[int, str]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise WorkbenchError("INVALID_CURSOR", "cursor 必须是非空字符串")
    text = cursor.strip()
    padding = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + padding)
        value = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise WorkbenchError("INVALID_CURSOR", "cursor 不是有效的分页位置") from exc
    if not isinstance(value, dict):
        raise WorkbenchError("INVALID_CURSOR", "cursor 不是有效的分页位置")
    updated_at = value.get("updated_at")
    job_id = value.get("id")
    if (
        not isinstance(updated_at, int)
        or isinstance(updated_at, bool)
        or not isinstance(job_id, str)
        or not job_id
    ):
        raise WorkbenchError("INVALID_CURSOR", "cursor 不是有效的分页位置")
    return updated_at, job_id


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _delivery_status(
    submitted: bool, drafted: bool, claim_state: str | None
) -> str:
    if submitted:
        return "submitted"
    if claim_state == "unknown":
        return "unknown"
    if claim_state == "pending":
        return "pending"
    if drafted:
        return "drafted"
    return "new"


# 看板分桶条件互斥，按「最靠后的流程状态」归类。未决占用（pending）既不
# 属于待投递也不属于待核实：它正在执行中，必须等结果，不能再次入队，也不
# 在本切片的五个桶里展示（没有第六个桶）。详设见 docs/subsystems/workbench.md。
_REVIEWED_MARK = (
    "EXISTS (SELECT 1 FROM workbench_items wi "
    "WHERE wi.job_id = j.id AND wi.action = 'review' AND wi.result = 'done')"
)
_ENQUEUED_MARK = (
    "EXISTS (SELECT 1 FROM workbench_items wi "
    "WHERE wi.job_id = j.id AND wi.action = 'enqueue' AND wi.result = 'done')"
)
_BUCKET_WHERE = {
    "review": (
        "COALESCE(r.submitted, 0) = 0 AND COALESCE(r.drafted, 0) = 0 "
        "AND a.state IS NULL AND NOT " + _REVIEWED_MARK
    ),
    "prepare": (
        "COALESCE(r.submitted, 0) = 0 AND COALESCE(r.drafted, 0) = 0 "
        "AND a.state IS NULL AND " + _REVIEWED_MARK
    ),
    "enqueue": (
        "COALESCE(r.submitted, 0) = 0 AND COALESCE(r.drafted, 0) = 1 "
        "AND a.state IS NULL"
    ),
    "verify": "COALESCE(r.submitted, 0) = 0 AND a.state = 'unknown'",
    "submitted": "COALESCE(r.submitted, 0) = 1",
}
_JOINS = (
    "FROM jobs j "
    "LEFT JOIN job_reviews r ON r.job_id = j.id "
    "LEFT JOIN application_claims a ON a.job_id = j.id "
)
_ITEM_SELECT = (
    "SELECT j.id AS job_id, j.platform, j.title, j.updated_at, "
    "COALESCE(c.company, '') AS company, "
    "COALESCE(r.drafted, 0) AS drafted, "
    "COALESCE(r.submitted, 0) AS submitted, "
    "a.state AS claim_state, "
    "EXISTS (SELECT 1 FROM job_favorites f WHERE f.job_id = j.id) AS favorited, "
    + _REVIEWED_MARK + " AS reviewed, "
    + _ENQUEUED_MARK + " AS enqueued "
    + _JOINS
    + "LEFT JOIN job_company_index c ON c.job_id = j.id "
)


def _batch_item(row: sqlite3.Row) -> dict[str, Any]:
    item = {
        "job_id": row["job_id"],
        "result": row["result"],
        "reason": row["reason"],
        "updated_at": int(row["updated_at"]),
    }
    if row["reason"] in ("DRAFTED", "ALREADY_DRAFTED"):
        draft_text = _review_draft(row["review_json"])
        if draft_text:
            item["draft_text"] = draft_text
        else:
            item["result"] = "failed"
            item["reason"] = "DRAFT_MISSING"
    return item


def _draft_content(title: Any) -> str:
    """Build a factual local template from the job title only."""
    job_title = title.strip() if isinstance(title, str) else ""
    if not job_title:
        return ""
    return f"您好，想了解一下「{job_title}」岗位的工作内容和招聘流程，方便进一步沟通吗？"


def _review_draft(review_json: Any) -> str:
    try:
        value = json.loads(review_json or "{}")
    except (TypeError, ValueError):
        return ""
    text = value.get("workbench_draft") if isinstance(value, dict) else None
    return text.strip() if isinstance(text, str) else ""


def _with_review_draft(review_json: Any, draft: str) -> str:
    try:
        value = json.loads(review_json or "{}")
    except (TypeError, ValueError):
        value = {"legacy_review_json": review_json}
    if not isinstance(value, dict):
        value = {"legacy_review_json": review_json}
    value["workbench_draft"] = draft
    return _dump(value)


def _board_item(row: sqlite3.Row, bucket: str) -> dict[str, Any]:
    submitted = bool(row["submitted"])
    drafted = bool(row["drafted"])
    claim_state = row["claim_state"]
    return {
        "job_id": row["job_id"],
        "platform": row["platform"],
        "title": row["title"],
        "company": row["company"],
        "updated_at": int(row["updated_at"]),
        "submitted": submitted,
        "drafted": drafted,
        "claim_state": claim_state,
        "status": _delivery_status(submitted, drafted, claim_state),
        "favorited": bool(row["favorited"]),
        "reviewed": bool(row["reviewed"]),
        "enqueued": bool(row["enqueued"]),
        "bucket": bucket,
    }


class WorkbenchService:
    """批量复核 / 收藏 / 准备草稿 / 入待投；实例可按需新建。"""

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
            raise WorkbenchError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
                extra={"detail": result.get("detail", "")},
            )
        self._ready_path = path

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """一个只读事务覆盖批次明细与看板计数，避免两次查询看到不同快照。"""
        self._ensure_ready()
        connection = sqlite3.connect(
            Path(self._db_path()).resolve().as_uri() + "?mode=ro",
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
                raise WorkbenchError(
                    "DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503
                ) from exc
            try:
                yield connection
            except WorkbenchError:
                raise
            except sqlite3.Error as exc:
                raise WorkbenchError(
                    "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
                ) from exc
            finally:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务；``BEGIN IMMEDIATE`` 让同号请求与同岗位动作串行。"""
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
                raise WorkbenchError(
                    "FOREIGN_KEYS_OFF", "无法开启外键", status_code=500
                )
            connection.execute("PRAGMA synchronous = FULL")
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise WorkbenchError(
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
                    raise WorkbenchError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc
        finally:
            connection.close()

    def submit_batch(
        self, request_id: Any, job_ids: Any, action: Any
    ) -> dict[str, Any]:
        """冻结并执行一次批次；同号同内容回放，同号异内容 409。

        整个批次在一个 ``BEGIN IMMEDIATE`` 事务里完成：并发同号请求只有
        一个能写入批次头，另一个在锁释放后看到已有头并按 ``replayed`` 返回。
        每项处理都是本地 SQLite 写，不调用任何外部发送通道。
        """
        key = _request_id(request_id)
        name = _action(action)
        # 冻结排序后的 ID 列表：同一集合以不同顺序重发仍算同一请求；
        # 只有 action 或集合本身变化才是 REQUEST_CONFLICT。
        ids = sorted(_job_ids(job_ids))
        now = int(time.time())

        with self._transaction() as connection:
            head = connection.execute(
                "SELECT action, job_ids_json FROM workbench_batches "
                "WHERE request_id = ?",
                (key,),
            ).fetchone()
            if head is not None:
                stored = json.loads(head["job_ids_json"])
                if head["action"] != name or stored != ids:
                    raise WorkbenchError(
                        "REQUEST_CONFLICT",
                        "同一 request_id 已提交过不同的 action 或 job_ids",
                        status_code=409,
                    )
                return {"replayed": True, "batch": self._batch(connection, key)}

            connection.execute(
                "INSERT INTO workbench_batches("
                "request_id, action, job_ids_json, created_at"
                ") VALUES(?, ?, ?, ?)",
                (key, name, _dump(ids), now),
            )
            for job_id in ids:
                result, reason = self._apply_item(connection, job_id, name, now)
                connection.execute(
                    "INSERT INTO workbench_items("
                    "request_id, job_id, action, result, reason, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?)",
                    (key, job_id, name, result, reason, now),
                )
            batch = self._batch(connection, key)
        return {"replayed": False, "batch": batch}

    def get_batch(self, request_id: Any) -> dict[str, Any]:
        key = _request_id(request_id)
        with self._read() as connection:
            return self._batch(connection, key)

    def board(
        self,
        bucket: Any = "",
        limit: Any = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """五桶看板；空 bucket 只返回各桶计数，指定 bucket 时返回该桶分页。

        排序与 YS-24 一致：``updated_at DESC, id DESC``，游标是
        ``(updated_at, id)`` 的 URL-safe base64，严格小于、不重不漏。
        """
        name = _bucket(bucket)
        page_size = _page_limit(limit)
        if cursor is None or (isinstance(cursor, str) and not cursor.strip()):
            position = None
        else:
            position = _decode_cursor(cursor)

        with self._read() as connection:
            counts = self._bucket_counts(connection)
            if not name:
                return {
                    "bucket": "",
                    "items": [],
                    "total": 0,
                    "next_cursor": None,
                    "counts": counts,
                }
            condition = _BUCKET_WHERE[name]
            total = int(
                connection.execute(
                    "SELECT COUNT(*) " + _JOINS + "WHERE " + condition
                ).fetchone()[0]
            )
            page_condition = condition
            page_params: list[Any] = []
            if position is not None:
                page_condition = (
                    "(" + condition + ") AND "
                    "(j.updated_at < ? OR (j.updated_at = ? AND j.id < ?))"
                )
                page_params = [position[0], position[0], position[1]]
            rows = connection.execute(
                _ITEM_SELECT
                + "WHERE "
                + page_condition
                + " ORDER BY j.updated_at DESC, j.id DESC LIMIT ?",
                [*page_params, page_size + 1],
            ).fetchall()

        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = _encode_cursor(last["updated_at"], last["job_id"])
        return {
            "bucket": name,
            "items": [_board_item(row, name) for row in page_rows],
            "total": total,
            "next_cursor": next_cursor,
            "counts": counts,
        }

    def add_favorite(self, job_id: Any) -> dict[str, Any]:
        key = _job_id_value(job_id)
        now = int(time.time())
        with self._transaction() as connection:
            self._require_job(connection, key)
            existing = connection.execute(
                "SELECT 1 FROM job_favorites WHERE job_id = ?", (key,)
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO job_favorites(job_id, created_at) VALUES(?, ?)",
                    (key, now),
                )
        return {"job_id": key, "favorited": True, "created": existing is None}

    def remove_favorite(self, job_id: Any) -> dict[str, Any]:
        key = _job_id_value(job_id)
        with self._transaction() as connection:
            self._require_job(connection, key)
            removed = connection.execute(
                "DELETE FROM job_favorites WHERE job_id = ?", (key,)
            ).rowcount
        return {"job_id": key, "favorited": False, "removed": removed > 0}

    def _apply_item(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        action: str,
        now: int,
    ) -> tuple[str, str | None]:
        """按固定顺序逐项校验，返回 ``(result, reason)``。

        顺序：岗位存在 → 已提交 → 占用中 → 结果未知 → 动作幂等 → 执行。
        复核行缺失按「未提交、未草稿」处理；``prepare`` 会补建该行。
        """
        job = connection.execute(
            "SELECT title FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            return "failed", "NOT_FOUND"

        review = connection.execute(
            "SELECT drafted, submitted, review_json FROM job_reviews WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        submitted = bool(review["submitted"]) if review is not None else False
        drafted = bool(review["drafted"]) if review is not None else False
        if submitted:
            return "skipped", "ALREADY_SUBMITTED"

        claim = connection.execute(
            "SELECT state FROM application_claims WHERE job_id = ?", (job_id,)
        ).fetchone()
        if claim is not None:
            if claim["state"] == "pending":
                return "skipped", "CLAIM_PENDING"
            if claim["state"] == "unknown":
                return "skipped", "NEEDS_VERIFICATION"

        if action == "favorite":
            exists = connection.execute(
                "SELECT 1 FROM job_favorites WHERE job_id = ?", (job_id,)
            ).fetchone()
            if exists is not None:
                return "skipped", "ALREADY_FAVORITE"
            connection.execute(
                "INSERT INTO job_favorites(job_id, created_at) VALUES(?, ?)",
                (job_id, now),
            )
            return "done", _DONE_REASONS[action]

        if action == "prepare":
            current_json = review["review_json"] if review is not None else "{}"
            draft = _review_draft(current_json)
            if drafted and draft:
                return "skipped", "ALREADY_DRAFTED"
            draft = draft or _draft_content(job["title"]).strip()
            if not draft:
                return "failed", "DRAFT_EMPTY"
            review_json = _with_review_draft(current_json, draft)
            if review is None:
                connection.execute(
                    "INSERT INTO job_reviews("
                    "job_id, drafted, submitted, review_json, updated_at"
                    ") VALUES(?, 1, 0, ?, ?)",
                    (job_id, review_json, now),
                )
            else:
                connection.execute(
                    "UPDATE job_reviews SET drafted = 1, review_json = ?, updated_at = ? "
                    "WHERE job_id = ?",
                    (review_json, now, job_id),
                )
            saved = connection.execute(
                "SELECT drafted, review_json FROM job_reviews WHERE job_id = ?", (job_id,)
            ).fetchone()
            if not saved or not saved["drafted"] or _review_draft(saved["review_json"]) != draft:
                raise WorkbenchError("DRAFT_WRITE_FAILED", "草稿写入失败", status_code=500)
            return "done", _DONE_REASONS[action]

        if action == "enqueue":
            if self._has_marker(connection, job_id, "enqueue"):
                return "skipped", "ALREADY_ENQUEUED"
            # 只靠本批写入的 workbench_items 行标记，不调用发送 / claim。
            return "done", _DONE_REASONS[action]

        # action == "review"
        if self._has_marker(connection, job_id, "review"):
            return "skipped", "ALREADY_REVIEWED"
        # 只写工作台内部标记；权威复核状态仍归 YS-06。
        return "done", _DONE_REASONS[action]

    def _has_marker(
        self, connection: sqlite3.Connection, job_id: str, action: str
    ) -> bool:
        row = connection.execute(
            "SELECT 1 FROM workbench_items "
            "WHERE job_id = ? AND action = ? AND result = 'done' LIMIT 1",
            (job_id, action),
        ).fetchone()
        return row is not None

    def _require_job(self, connection: sqlite3.Connection, job_id: str) -> None:
        job = connection.execute(
            "SELECT 1 FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            raise WorkbenchError("NOT_FOUND", "岗位不存在", status_code=404)

    def _batch(
        self, connection: sqlite3.Connection, request_id: str
    ) -> dict[str, Any]:
        head = connection.execute(
            "SELECT request_id, action, job_ids_json, created_at "
            "FROM workbench_batches WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if head is None:
            raise WorkbenchError("NOT_FOUND", "批次不存在", status_code=404)
        rows = connection.execute(
            "SELECT wi.job_id, wi.result, wi.reason, wi.updated_at, "
            "jr.review_json FROM workbench_items wi "
            "LEFT JOIN job_reviews jr ON jr.job_id = wi.job_id AND jr.drafted = 1 "
            "WHERE wi.request_id = ? ORDER BY wi.job_id",
            (request_id,),
        ).fetchall()
        items = [_batch_item(row) for row in rows]
        counts = {"total": len(items), "done": 0, "skipped": 0, "failed": 0}
        pending = 0
        for item in items:
            result = item["result"]
            if result == "pending":
                pending += 1
            else:
                counts[result] += 1
        if pending:
            state = "pending"
        elif counts["done"] == counts["total"]:
            state = "done"
        elif counts["done"] == 0 and counts["failed"] == 0:
            state = "skipped"
        elif counts["done"] == 0:
            state = "failed"
        else:
            state = "partial"
        return {
            "request_id": head["request_id"],
            "action": head["action"],
            "job_ids": json.loads(head["job_ids_json"]),
            "created_at": int(head["created_at"]),
            "state": state,
            "counts": counts,
            "items": items,
        }

    def _bucket_counts(self, connection: sqlite3.Connection) -> dict[str, int]:
        columns = []
        for name in BUCKETS:
            columns.append(
                "SUM(CASE WHEN " + _BUCKET_WHERE[name] + " THEN 1 ELSE 0 END)"
                " AS " + name
            )
        row = connection.execute(
            "SELECT " + ", ".join(columns) + " " + _JOINS
        ).fetchone()
        return {name: int(row[name] or 0) for name in BUCKETS}


def _job_id_value(value: Any) -> str:
    if not isinstance(value, str):
        raise WorkbenchError("INVALID_FIELD", "job_id 必须是字符串")
    key = value.strip()
    if not key:
        raise WorkbenchError("INVALID_FIELD", "job_id 不能为空")
    return key
