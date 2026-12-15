"""YS-16：模型网关的授权、额度与用量接口。

只做参数解析与响应包装；选路、预占、结算都在 :class:`ModelGateway`。
失败沿用现有 API 约定 ``{ok:false, code, error}``，凭据永不回传。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.config import load_ai_config
from src.model_gateway import GatewayError, ModelGateway

router = APIRouter(prefix="/api/ai", tags=["ai-gateway"])

# 路由模块持有进程内单例：短期缓存与「重启遗留预留」判定都以实例为准。
gateway = ModelGateway()


class GatewayBody(BaseModel):
    providers: dict[str, Any] | None = None
    routes: dict[str, Any] | None = None
    authorized: dict[str, Any] | None = None
    limits: dict[str, Any] | None = None
    goal_limits: dict[str, Any] | None = None
    goalLimits: dict[str, Any] | None = None
    frozen: list[str] | None = None


def _error_response(exc: GatewayError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "code": exc.code,
        "error": exc.message,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.get("/gateway")
def get_gateway():
    """当前授权、额度与路由。凭据来源单独给出，密钥本身绝不回传。"""
    try:
        source = load_ai_config().get("source", "none")
        return {"ok": True, "gateway": gateway.gateway_config(), "credentialsSource": source}
    except GatewayError as exc:
        return _error_response(exc)


@router.put("/gateway")
def put_gateway(body: GatewayBody):
    """按传入字段合并保存；默认未授权，用户显式勾选才会产生付费调用。"""
    try:
        fields = body.model_dump(exclude_none=True)
        return {"ok": True, "gateway": gateway.authorize(fields)}
    except GatewayError as exc:
        return _error_response(exc)


@router.get("/usage")
def get_usage():
    """日 / 月 / 目标用量；已结算、预留与剩余分列，按 UTC 换日换月。"""
    try:
        return {"ok": True, "usage": gateway.usage()}
    except GatewayError as exc:
        return _error_response(exc)
