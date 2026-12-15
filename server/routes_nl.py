"""YS-25：自然语言检索解析路由与目标创建幂等包装。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src import app_paths
from src.goal_service import GoalService
from src.nl_parse_service import (
    GoalRequestDeduplicator,
    NLParseService,
    ParseError,
)

router = APIRouter(tags=["nl-parse"])

_service = NLParseService()
_goal_requests = GoalRequestDeduplicator(scope_provider=app_paths.data_root)


def set_nl_parse_service(service: NLParseService | None) -> None:
    """替换解析服务；测试注入网关、时钟或超时时用。"""
    global _service
    _service = service or NLParseService()


def get_nl_parse_service() -> NLParseService:
    return _service


class ParseBody(BaseModel):
    text: str


def _error_response(exc: ParseError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "code": exc.code,
        "error": exc.message,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.get("/api/discovery/parse/status")
def api_nl_parse_status():
    return {"ok": True, **_service.status()}


@router.post("/api/discovery/parse")
def api_nl_parse(body: ParseBody):
    """只解析条件并返回可编辑预览；不搜索、不写目标。"""
    try:
        return {"ok": True, **_service.parse(body.text)}
    except ParseError as exc:
        return _error_response(exc)


@router.delete("/api/discovery/parse/{preview_id}")
def api_nl_parse_cancel(preview_id: str):
    """取消预览只释放内存项，不改目标，也不代表一次保存。"""
    return {"ok": True, "cancelled": _service.cancel_preview(preview_id)}


def goal_create_response(goal_service: GoalService, body: Any) -> dict[str, Any]:
    """供现有 ``POST /api/goals`` 调用；不带 request_id 时行为不变。"""
    goal, replayed = _goal_requests.create(body, goal_service.create)
    payload: dict[str, Any] = {"ok": True, "goal": goal}
    if replayed:
        payload["replayed"] = True
    return payload


__all__ = [
    "ParseBody",
    "get_nl_parse_service",
    "goal_create_response",
    "router",
    "set_nl_parse_service",
]
