"""YS-23-A：多平台岗位检索路由。

``server.app`` 只负责 ``include_router``。检索会话在进程内，服务实例可被
测试通过 :func:`set_discovery_service` 替换；路由只做参数转换与响应包装。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.config import DEFAULT_PLATFORM
from src.discovery_service import DiscoveryError, DiscoveryService

router = APIRouter(prefix="/api/discovery", tags=["discovery"])

_service = DiscoveryService()


def set_discovery_service(service: DiscoveryService | None) -> None:
    """替换全局服务；测试或脚本注入桩 runner 时用。"""
    global _service
    _service = service or DiscoveryService()


def get_discovery_service() -> DiscoveryService:
    return _service


class SearchBody(BaseModel):
    query: str = ""
    city: str | None = None
    platforms: list[str] = Field(default_factory=lambda: [DEFAULT_PLATFORM])
    min_monthly_cny: int | None = None
    max_monthly_cny: int | None = None
    job_type: str | None = None
    degrees: list[str] = Field(default_factory=list)
    experience: list[str] = Field(default_factory=list)


class RetryBody(BaseModel):
    platforms: list[str] | None = None


class CancelBody(BaseModel):
    platform: str | None = None


def _error_response(exc: DiscoveryError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "error": exc.message,
        "code": exc.code,
    }
    if exc.extra:
        payload["detail"] = exc.extra
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.post("/search")
def api_discovery_search(body: SearchBody):
    """按确认后的条件快照启动多来源检索，逐来源返回状态。"""
    try:
        return {"ok": True, **_service.start(body.model_dump())}
    except DiscoveryError as exc:
        return _error_response(exc)


@router.get("/search/{search_id}")
def api_discovery_status(search_id: str):
    """检索状态 + 本次关联的各来源结果（不读全库）。"""
    try:
        return {"ok": True, **_service.results(search_id)}
    except DiscoveryError as exc:
        return _error_response(exc)


@router.post("/search/{search_id}/retry")
def api_discovery_retry(search_id: str, body: RetryBody | None = None):
    """只重试失败 / 未登录的来源；成功与手动路线不动。"""
    try:
        return {
            "ok": True,
            **_service.retry(search_id, body.platforms if body else None),
        }
    except DiscoveryError as exc:
        return _error_response(exc)


@router.post("/search/{search_id}/cancel")
def api_discovery_cancel(
    search_id: str,
    body: CancelBody | None = None,
    platform: str | None = None,
):
    """取消本次检索；传 platform 时只停该来源。"""
    target = platform or (body.platform if body else None)
    try:
        return {"ok": True, **_service.cancel(search_id, target)}
    except DiscoveryError as exc:
        return _error_response(exc)
