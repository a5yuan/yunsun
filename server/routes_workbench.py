"""YS-27-A：批量复核与投递工作台 HTTP 路由。

只做参数解析与响应包装，批次校验 / 幂等 / 看板分桶全部在
:class:`WorkbenchService`。失败沿用现有 API 约定 ``{ok:false, code, error}``。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.workbench_service import (
    DEFAULT_LIMIT,
    WorkbenchError,
    WorkbenchService,
)

router = APIRouter(prefix="/api/workbench", tags=["workbench"])

_workbench_service = WorkbenchService()

# 服务层的错误码描述「哪里不对」，HTTP 契约用更稳定的短码。
_API_CODES = {
    "INVALID_FIELD": "BAD_REQUEST",
    "INVALID_ACTION": "BAD_ACTION",
    "INVALID_LIMIT": "BAD_LIMIT",
    "INVALID_CURSOR": "BAD_CURSOR",
    "INVALID_BUCKET": "BAD_BUCKET",
}


class BatchBody(BaseModel):
    request_id: str = ""
    action: str = ""
    job_ids: list[str] = Field(default_factory=list)


def _error_response(exc: WorkbenchError) -> JSONResponse:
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
        raise WorkbenchError("INVALID_LIMIT", "limit 必须是整数") from exc
    return limit


@router.post("/batches")
def submit_workbench_batch(body: BatchBody):
    """提交一次冻结批次；同号同内容回放，同号异内容 409。"""
    try:
        result = _workbench_service.submit_batch(
            body.request_id, body.job_ids, body.action
        )
    except WorkbenchError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.get("/batches/{request_id}")
def get_workbench_batch(request_id: str):
    try:
        batch = _workbench_service.get_batch(request_id)
    except WorkbenchError as exc:
        return _error_response(exc)
    return {"ok": True, "batch": batch}


@router.get("/board")
def get_workbench_board(
    bucket: str = "",
    limit: str | None = None,
    cursor: str | None = None,
):
    """五桶看板；空 bucket 只返回各桶计数，指定 bucket 返回该桶分页。"""
    try:
        result = _workbench_service.board(
            bucket=bucket,
            limit=_parse_limit(limit),
            cursor=cursor,
        )
    except WorkbenchError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.post("/favorites/{job_id}")
def add_workbench_favorite(job_id: str):
    try:
        result = _workbench_service.add_favorite(job_id)
    except WorkbenchError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.delete("/favorites/{job_id}")
def remove_workbench_favorite(job_id: str):
    try:
        result = _workbench_service.remove_favorite(job_id)
    except WorkbenchError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
