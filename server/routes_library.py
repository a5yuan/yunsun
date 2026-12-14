"""YS-24 R2：历史岗位检索 HTTP 路由。

只做 HTTP 参数解析与响应包装，查询逻辑全部在 :class:`LibraryService`。
列表与详情都返回 ``{ok: true, ...}``；失败沿用现有 API 约定
``{ok: false, code, error}``，不把 traceback 抛给前端。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.library_service import DEFAULT_LIMIT, LibraryError, LibraryService

router = APIRouter(prefix="/api/library", tags=["library"])

_library_service = LibraryService()

# 服务层的错误码描述「哪里不对」，HTTP 契约用更稳定的短码。
_API_CODES = {
    "INVALID_CURSOR": "BAD_CURSOR",
    "INVALID_LIMIT": "BAD_LIMIT",
    "INVALID_STATUS": "BAD_STATUS",
    "INVALID_FIELD": "BAD_REQUEST",
}


def _error_response(exc: LibraryError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "error": exc.message,
        "code": _API_CODES.get(exc.code, exc.code),
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


def _parse_limit(raw: str | None) -> int:
    """查询串里的 limit 自己解析，非法值统一回 400 而不是 FastAPI 的 422。"""
    if raw is None or raw.strip() == "":
        return DEFAULT_LIMIT
    try:
        limit = int(raw.strip())
    except (TypeError, ValueError) as exc:
        raise LibraryError("INVALID_LIMIT", "limit 必须是整数") from exc
    return limit


@router.get("/jobs")
def list_library_jobs(
    q: str = "",
    status: str = "",
    platform: str = "",
    limit: str | None = None,
    cursor: str | None = None,
):
    """按关键词 / 状态 / 平台检索历史岗位；未知查询参数直接忽略。"""
    try:
        result = _library_service.search(
            q=q,
            status=status,
            platform=platform,
            limit=_parse_limit(limit),
            cursor=cursor,
        )
    except LibraryError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.get("/jobs/{job_id}")
def get_library_job(job_id: str):
    """最小详情：岗位快照 + 来源 + 共享提交事实，供 YS-26 后续扩展。"""
    try:
        job = _library_service.detail(job_id)
    except LibraryError as exc:
        return _error_response(exc)
    return {"ok": True, "job": job}


@router.get("/jobs/{job_id}/detail")
def get_library_job_detail(job_id: str):
    """YS-26：岗位详情 + 最新快照时间 + 评估 + 平台校验过的原文地址。

    原文地址只在这里计算：``can_open_original`` 为 false 时连
    ``original_url`` 键都不返回，前端不能拿半成品链接去打开。
    """
    try:
        detail = _library_service.detail(job_id)
    except LibraryError as exc:
        return _error_response(exc)
    return {"ok": True, "detail": detail}
