"""YS-24-A：历史岗位检索底座（服务层）。

只读 ``workspace.sqlite3`` 的 ``jobs`` / ``job_occurrences`` /
``job_company_index`` / ``job_reviews`` / ``application_claims``。搜索在同一
个只读事务内计算 ``total`` 与当前页；不写库，也不碰 HTTP / 前端。

表结构由 ``src/storage/migrations/0012_library.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与版本校验。
"""
from __future__ import annotations

import base64
import binascii
import json
import sqlite3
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
_FILTER_STATUSES = {"", "all", "submitted", "drafted", "unknown"}


class LibraryError(Exception):
    """带稳定错误码的检索失败。API 层按 ``code`` 分支，不解析文案。"""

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


def _text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LibraryError("INVALID_FIELD", f"{field} 必须是字符串")
    return value.strip()


def _filter_status(value: Any) -> str:
    name = _text(value, "status").lower()
    if name not in _FILTER_STATUSES:
        raise LibraryError(
            "INVALID_STATUS",
            "status 只允许 submitted / drafted / unknown",
        )
    return "" if name == "all" else name


def _page_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if not isinstance(value, int) or isinstance(value, bool):
        raise LibraryError("INVALID_LIMIT", "limit 必须是整数")
    if value < 1 or value > MAX_LIMIT:
        raise LibraryError(
            "INVALID_LIMIT",
            f"limit 必须在 1 到 {MAX_LIMIT} 之间",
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
        raise LibraryError("INVALID_CURSOR", "cursor 必须是非空字符串")
    text = cursor.strip()
    padding = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + padding)
        value = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise LibraryError("INVALID_CURSOR", "cursor 不是有效的分页位置") from exc
    if not isinstance(value, dict):
        raise LibraryError("INVALID_CURSOR", "cursor 不是有效的分页位置")
    updated_at = value.get("updated_at")
    job_id = value.get("id")
    if (
        not isinstance(updated_at, int)
        or isinstance(updated_at, bool)
        or not isinstance(job_id, str)
        or not job_id
    ):
        raise LibraryError("INVALID_CURSOR", "cursor 不是有效的分页位置")
    return updated_at, job_id


def _delivery_status(
    submitted: bool,
    drafted: bool,
    claim_state: str | None,
) -> str:
    """共享提交事实优先；unknown 单独成一档，不混进「未投」。"""
    if submitted:
        return "submitted"
    if claim_state == "unknown":
        return "unknown"
    if claim_state == "pending":
        return "pending"
    if drafted:
        return "drafted"
    return "new"


def _item(row: sqlite3.Row) -> dict[str, Any]:
    submitted = bool(row["submitted"])
    drafted = bool(row["drafted"])
    claim_state = row["claim_state"]
    return {
        "job_id": row["job_id"],
        "platform": row["platform"],
        "source_id": row["source_id"],
        "title": row["title"],
        "company": row["company"],
        "updated_at": int(row["updated_at"]),
        "submitted": submitted,
        "drafted": drafted,
        "claim_state": claim_state,
        "status": _delivery_status(submitted, drafted, claim_state),
    }


class LibraryService:
    """历史岗位检索入口；实例可按需新建，数据只在工作台库。"""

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
            raise LibraryError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
                extra={"detail": result.get("detail", "")},
            )
        self._ready_path = path

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """一个只读事务覆盖 total 与当前页，避免两次查询看到不同快照。"""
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
                raise LibraryError(
                    "DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503
                ) from exc
            try:
                yield connection
            except LibraryError:
                raise
            except sqlite3.Error as exc:
                raise LibraryError(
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

    def search(
        self,
        q: str = "",
        status: str = "",
        platform: str = "",
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """按职位/公司关键词、平台与投递状态检索；返回 items/total/next_cursor。

        ``q`` 去首尾空格，大小写不敏感地匹配 ``jobs.title`` 或公司投影。
        分页游标只编码上一页末尾的 ``(updated_at, id)``；过滤条件改变时
        调用方必须传空 cursor，服务不替调用方猜旧过滤条件。
        """
        keyword = _text(q, "q")
        status_name = _filter_status(status)
        platform_name = _text(platform, "platform")
        page_size = _page_limit(limit)
        if cursor is None or (isinstance(cursor, str) and not cursor.strip()):
            position = None
        else:
            position = _decode_cursor(cursor)

        clauses: list[str] = []
        params: list[Any] = []
        if keyword:
            clauses.append(
                "(instr(lower(j.title), lower(?)) > 0 "
                "OR instr(lower(COALESCE(c.company, '')), lower(?)) > 0)"
            )
            params.extend([keyword, keyword])
        if platform_name:
            clauses.append("j.platform = ?")
            params.append(platform_name)
        if status_name == "submitted":
            clauses.append("COALESCE(r.submitted, 0) = 1")
        elif status_name == "drafted":
            # 草稿不是提交；有任何未决占用（pending / unknown）都不算草稿。
            clauses.append(
                "COALESCE(r.submitted, 0) = 0 "
                "AND COALESCE(r.drafted, 0) = 1 "
                "AND a.state IS NULL"
            )
        elif status_name == "unknown":
            clauses.append("a.state = 'unknown'")

        where = " AND ".join(clauses) if clauses else "1 = 1"
        page_clauses = list(clauses)
        page_params = list(params)
        if position is not None:
            page_clauses.append(
                "(j.updated_at < ? OR (j.updated_at = ? AND j.id < ?))"
            )
            page_params.extend([position[0], position[0], position[1]])
        page_where = " AND ".join(page_clauses) if page_clauses else "1 = 1"

        joins = (
            "FROM jobs j "
            "LEFT JOIN job_company_index c ON c.job_id = j.id "
            "LEFT JOIN job_reviews r ON r.job_id = j.id "
            "LEFT JOIN application_claims a ON a.job_id = j.id "
        )
        with self._read() as connection:
            total = int(
                connection.execute(
                    "SELECT COUNT(*) " + joins + "WHERE " + where,
                    params,
                ).fetchone()[0]
            )
            rows = connection.execute(
                "SELECT j.id AS job_id, j.platform, j.source_id, j.title, "
                "j.updated_at, COALESCE(c.company, '') AS company, "
                "COALESCE(r.drafted, 0) AS drafted, "
                "COALESCE(r.submitted, 0) AS submitted, "
                "a.state AS claim_state "
                + joins
                + "WHERE "
                + page_where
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
            "items": [_item(row) for row in page_rows],
            "total": total,
            "next_cursor": next_cursor,
        }

    def detail(self, job_id: str) -> dict[str, Any]:
        """最小只读详情：job 字段 + 快照字段 + 提交事实。

        同一岗位有多份 occurrence 时取 ``(file_key, row_no)`` 最早的一份，
        不拼接不同版本；``source`` 告诉调用方用的是哪份快照。没有
        occurrence 返回 ``NOT_FOUND``，不拿岗位头冒充快照。
        """
        key = _text(job_id, "job_id")
        if not key:
            raise LibraryError("INVALID_FIELD", "job_id 不能为空")
        with self._read() as connection:
            row = connection.execute(
                "SELECT j.id AS job_id, j.platform, j.source_id, j.title, "
                "j.updated_at, o.file_key, o.row_no, o.fields_json, "
                "COALESCE(r.drafted, 0) AS drafted, "
                "COALESCE(r.submitted, 0) AS submitted, "
                "a.state AS claim_state "
                "FROM jobs j "
                "LEFT JOIN job_reviews r ON r.job_id = j.id "
                "LEFT JOIN application_claims a ON a.job_id = j.id "
                "LEFT JOIN job_occurrences o ON o.job_id = j.id "
                "WHERE j.id = ? "
                "ORDER BY o.file_key, o.row_no LIMIT 1",
                (key,),
            ).fetchone()

        if row is None:
            raise LibraryError("NOT_FOUND", "岗位不存在", status_code=404)
        if row["fields_json"] is None:
            raise LibraryError("NOT_FOUND", "岗位没有本地快照", status_code=404)
        try:
            fields = json.loads(row["fields_json"])
        except (TypeError, ValueError) as exc:
            raise LibraryError(
                "DB_ERROR", f"岗位快照不可读: {exc}", status_code=500
            ) from exc
        if not isinstance(fields, dict):
            raise LibraryError("DB_ERROR", "岗位快照不是对象", status_code=500)

        submitted = bool(row["submitted"])
        drafted = bool(row["drafted"])
        claim_state = row["claim_state"]
        collected_at = fields.get("collected_at")
        snapshot_at = (
            collected_at.strip()
            if isinstance(collected_at, str) and collected_at.strip()
            else None
        )
        result = dict(fields)
        result.update(
            {
                "job_id": row["job_id"],
                "platform": row["platform"],
                "source_id": row["source_id"],
                "title": row["title"],
                "updated_at": int(row["updated_at"]),
                # 采集时间未知就是 None，不拿 updated_at 冒充。
                "snapshot_at": snapshot_at,
                "source": {
                    "file": row["file_key"],
                    "row_no": int(row["row_no"]),
                },
                "submitted": submitted,
                "drafted": drafted,
                "claim_state": claim_state,
                "status": _delivery_status(submitted, drafted, claim_state),
            }
        )
        return result
