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
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, unquote, urlsplit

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


# 原平台白名单：详情接口只把「明确属于该平台」的公开 HTTPS 地址交给桌面壳。
# 平台键与输出目录 / 适配器键一致（boss / zhaopin / xhs）。
_PLATFORM_DOMAINS = {
    "boss": ("zhipin.com",),
    "zhipin": ("zhipin.com",),
    "zhaopin": ("zhaopin.com",),
    "xhs": ("xiaohongshu.com",),
    "xiaohongshu": ("xiaohongshu.com",),
}
_BOSS_DETAIL_TEMPLATE = "https://www.zhipin.com/job_detail/{}.html"


def _host_matches(hostname: str | None, domains: tuple[str, ...]) -> bool:
    host = (hostname or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _snapshot_time(fields: dict[str, Any]) -> str | None:
    """快照采集时间；缺失或空串就是未知，不拿入库时间冒充。"""
    value = fields.get("collected_at")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _parse_snapshot_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    # Python 3.10 的 fromisoformat 不认尾缀 Z；先换成显式时区。
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _validated_original_url(
    raw: str, platform: str, source_id: str
) -> str | None:
    """同时满足才返回原文：https、平台域名、平台一致、URL 带稳定 id。"""
    domains = _PLATFORM_DOMAINS.get(platform)
    if domains is None or not source_id:
        return None
    text = raw.strip()
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if not _host_matches(parsed.hostname, domains):
        return None
    # 稳定 id 必须是一个完整的路径段：列表页 / 搜索页链接不算某条岗位的原文，
    # `fake-<id>` 这种包含关系也不算。允许平台给 id 加 `.html` / `.htm` 后缀。
    segments = [unquote(part) for part in (parsed.path or "").split("/") if part]
    if not any(
        segment == source_id or segment.startswith(source_id + ".")
        for segment in segments
    ):
        return None
    return text


def _original_url(
    fields: dict[str, Any], platform: str, source_id: str
) -> str | None:
    """确定这条岗位的公开原文地址；拿不准返回 ``None``，不造假链接。

    快照没有显式链接时，只有 BOSS 的稳定 id（``encryptJobId``）能确定成
    公开详情页，与 ``server/app.py:api_focus`` 打开的是同一形态。其他平台
    不猜 URL 模板，缺链接就是缺链接。
    """
    name = (platform or "").strip().lower()
    stable_id = (source_id or "").strip()
    if not stable_id:
        return None
    explicit = fields.get("url")
    if isinstance(explicit, str) and explicit.strip():
        # 有链接但校验不过就拒绝，不拿模板顶替一个「看起来像」的地址。
        return _validated_original_url(explicit, name, stable_id)
    if name in ("boss", "zhipin"):
        built = _BOSS_DETAIL_TEMPLATE.format(quote(stable_id, safe=""))
        return _validated_original_url(built, name, stable_id)
    return None


def _candidate(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "file": item["file"],
        "row_no": item["row_no"],
        "snapshot_at": item["snapshot_at"],
    }


def _pick_snapshot(
    occurrences: list[dict[str, Any]],
) -> tuple[dict[str, Any], str | None, list[dict[str, Any]] | None]:
    """选一份快照，返回 ``(chosen, snapshot_at, candidates)``。

    最新时间唯一就用最新那份；时间并列 / 缺失 / 不可解析说明多版本先后
    不确定，``candidates`` 列出全部来源供调用方选，字段仍只来自一份。
    """
    if len(occurrences) == 1:
        only = occurrences[0]
        return only, only["snapshot_at"], None

    parsed = [
        (_parse_snapshot_time(item["snapshot_at"]), item) for item in occurrences
    ]
    if all(stamp is not None for stamp, _ in parsed):
        try:
            latest = max(stamp for stamp, _ in parsed)
        except TypeError:
            # 时区感知与 naive 时间混在一起，无法比较先后。
            latest = None
        if latest is not None:
            tied = [item for stamp, item in parsed if stamp == latest]
            chosen = tied[0]
            candidates = (
                [_candidate(item) for item in occurrences] if len(tied) > 1 else None
            )
            return chosen, chosen["snapshot_at"], candidates

    return occurrences[0], None, [_candidate(item) for item in occurrences]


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
        """只读详情：单份快照 + 最新采集时间 + 提交事实 + 评估 + 原文校验。

        同一岗位有多份 occurrence 时：每份 ``collected_at`` 都能解析且最新
        时间唯一，就取该份；最新时间并列、或时间缺失 / 不可解析时无法确定
        先后，字段仍只来自按 ``(file_key, row_no)`` 排序的第一份，同时返回
        ``candidates`` 供调用方选来源，**不拼接**不同版本。

        没有 occurrence 返回 ``NOT_FOUND``，不拿岗位头冒充快照。
        """
        key = _text(job_id, "job_id")
        if not key:
            raise LibraryError("INVALID_FIELD", "job_id 不能为空")
        with self._read() as connection:
            head = connection.execute(
                "SELECT j.id AS job_id, j.platform, j.source_id, j.title, "
                "j.updated_at, "
                "COALESCE(r.drafted, 0) AS drafted, "
                "COALESCE(r.submitted, 0) AS submitted, "
                "a.state AS claim_state "
                "FROM jobs j "
                "LEFT JOIN job_reviews r ON r.job_id = j.id "
                "LEFT JOIN application_claims a ON a.job_id = j.id "
                "WHERE j.id = ?",
                (key,),
            ).fetchone()
            occurrence_rows = connection.execute(
                "SELECT file_key, row_no, fields_json FROM job_occurrences "
                "WHERE job_id = ? ORDER BY file_key, row_no",
                (key,),
            ).fetchall()
            evaluation_rows = connection.execute(
                "SELECT goal_id, goal_version, score, reasons_json, updated_at "
                "FROM evaluations WHERE job_id = ? "
                "ORDER BY score DESC, goal_id",
                (key,),
            ).fetchall()

        if head is None:
            raise LibraryError("NOT_FOUND", "岗位不存在", status_code=404)
        if not occurrence_rows:
            raise LibraryError("NOT_FOUND", "岗位没有本地快照", status_code=404)

        occurrences: list[dict[str, Any]] = []
        for row in occurrence_rows:
            try:
                fields = json.loads(row["fields_json"])
            except (TypeError, ValueError) as exc:
                raise LibraryError(
                    "DB_ERROR", f"岗位快照不可读: {exc}", status_code=500
                ) from exc
            if not isinstance(fields, dict):
                raise LibraryError("DB_ERROR", "岗位快照不是对象", status_code=500)
            occurrences.append(
                {
                    "file": row["file_key"],
                    "row_no": int(row["row_no"]),
                    "fields": fields,
                    "snapshot_at": _snapshot_time(fields),
                }
            )

        chosen, snapshot_at, candidates = _pick_snapshot(occurrences)
        fields = chosen["fields"]

        submitted = bool(head["submitted"])
        drafted = bool(head["drafted"])
        claim_state = head["claim_state"]
        platform = head["platform"]
        source_id = head["source_id"]

        evaluations: list[dict[str, Any]] = []
        for row in evaluation_rows:
            try:
                reasons = json.loads(row["reasons_json"])
            except (TypeError, ValueError) as exc:
                raise LibraryError(
                    "DB_ERROR", f"岗位评估不可读: {exc}", status_code=500
                ) from exc
            if not isinstance(reasons, list):
                raise LibraryError("DB_ERROR", "岗位评估理由不是数组", status_code=500)
            evaluations.append(
                {
                    "goal_id": row["goal_id"],
                    "goal_version": int(row["goal_version"]),
                    "score": int(row["score"]),
                    "reasons": reasons,
                    "evaluated_at": int(row["updated_at"]),
                }
            )

        original_url = _original_url(fields, platform, source_id)
        snapshot_title = fields.get("title")
        if not isinstance(snapshot_title, str) or not snapshot_title.strip():
            snapshot_title = head["title"]
        else:
            snapshot_title = snapshot_title.strip()
        result = dict(fields)
        result.update(
            {
                "job_id": head["job_id"],
                "platform": platform,
                "source_id": source_id,
                # 标题跟着选中的快照走；快照缺失时才退回岗位头。
                "title": snapshot_title,
                "updated_at": int(head["updated_at"]),
                # 采集时间未知就是 None，不拿 updated_at 冒充。
                "snapshot_at": snapshot_at,
                "source": {"file": chosen["file"], "row_no": chosen["row_no"]},
                "submitted": submitted,
                "drafted": drafted,
                "claim_state": claim_state,
                "status": _delivery_status(submitted, drafted, claim_state),
                "evaluations": evaluations,
                "can_open_original": original_url is not None,
            }
        )
        # 缺链接 / 域名不符就不返回地址键，前端据此显示「缺少原平台链接」。
        if original_url is not None:
            result["original_url"] = original_url
        if candidates is not None:
            result["candidates"] = candidates
        return result
