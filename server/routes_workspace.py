"""YS-20：首页快照 HTTP 路由。

只做查询串解析与错误映射，读取逻辑全部在 :class:`WorkspaceService`。
成功直接返回快照对象（``goalId`` / ``version`` / ``asOf`` / ``assistant`` /
``jobs`` / ``pending`` / ``progress`` / ``errors``）；请求层失败沿用
``{ok: false, code, error}`` 约定。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.workspace_service import DEFAULT_LIMIT, WorkspaceError, WorkspaceService

router = APIRouter(prefix="/api/workspace", tags=["workspace"])

_workspace_service = WorkspaceService()

_API_CODES = {
    "INVALID_LIMIT": "BAD_LIMIT",
    "INVALID_VERSION": "BAD_VERSION",
    "INVALID_CURSOR": "BAD_CURSOR",
    "INVALID_FIELD": "BAD_REQUEST",
}


def _error_response(exc: WorkspaceError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "code": _API_CODES.get(exc.code, exc.code),
        "error": exc.message,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


def _parse_int(raw: str | None, name: str, code: str) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw.strip())
    except (TypeError, ValueError) as exc:
        raise WorkspaceError(code, f"{name} 必须是整数") from exc


@router.get("/snapshot")
def get_workspace_snapshot(
    goalId: str = "",
    version: str | None = None,
    limit: str | None = None,
    jobsCursor: str | None = None,
    pendingCursor: str | None = None,
    progressCursor: str | None = None,
):
    """首页快照：只读、不调模型、不恢复任务、不访问平台。"""
    try:
        page_limit = _parse_int(limit, "limit", "INVALID_LIMIT")
        parsed_version = _parse_int(version, "version", "INVALID_VERSION")
        cursors = {
            "jobs": jobsCursor,
            "pending": pendingCursor,
            "progress": progressCursor,
        }
        result = _workspace_service.snapshot(
            goal_id=goalId,
            version=parsed_version,
            limit=page_limit if page_limit is not None else DEFAULT_LIMIT,
            cursors=cursors,
        )
    except WorkspaceError as exc:
        return _error_response(exc)
    return result
