"""YS-28：按目标版本的求职策略 HTTP 路由。

只做参数解析与响应包装；版本冲突、策略校验、升版与旧计划废弃全部在
:class:`StrategyService`。失败沿用 ``{ok:false, code, error, ...extra}``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.strategy_service import StrategyError, StrategyService

router = APIRouter(prefix="/api", tags=["strategy"])

_service = StrategyService()


def set_strategy_service(service: StrategyService) -> None:
    """测试/宿主替换服务实例；路由函数每次调用都读模块级变量。"""
    global _service
    _service = service


def _error_response(exc: StrategyError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "error": exc.message,
        "code": exc.code,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


def _field(body: Any, *names: str) -> Any:
    if not isinstance(body, dict):
        return None
    for name in names:
        if body.get(name) is not None:
            return body[name]
    return None


@router.get("/goals/{goal_id}/strategy")
def get_goal_strategy(goal_id: str, version: str | None = None):
    """读取当前或指定版本的策略；历史缺行返回 balanced。"""
    try:
        result = _service.get(goal_id, version)
    except StrategyError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.put("/goals/{goal_id}/strategy")
def put_goal_strategy(goal_id: str, body: dict[str, Any]):
    """写入新版本策略；``expected_version`` 不一致返回 409 VERSION_CONFLICT。"""
    try:
        result = _service.set_strategy(
            goal_id,
            _field(body, "expected_version", "expectedVersion"),
            _field(body, "strategy"),
        )
    except StrategyError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
