"""YS-17：结构化记忆与偏好 HTTP 路由。

只做参数解析与响应包装；目标归属、学习开关、修订冲突和软删全部在
:class:`PreferenceService`。失败沿用 ``{ok:false, code, error}``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.preference_service import PreferenceError, PreferenceService

router = APIRouter(prefix="/api", tags=["preferences"])

_service = PreferenceService()


def set_preference_service(service: PreferenceService) -> None:
    """测试/宿主替换服务实例；路由函数每次调用都读模块级变量。"""
    global _service
    _service = service


def _error_response(exc: PreferenceError) -> JSONResponse:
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


@router.get("/goals/{goal_id}/preferences")
def list_preferences(goal_id: str):
    """返回目标当前确认项与推测项；推测附来源、初始/当前可信度。"""
    try:
        preferences = _service.list(goal_id)
        state = _service.learning()
    except PreferenceError as exc:
        return _error_response(exc)
    return {
        "ok": True,
        "goal_id": goal_id,
        "learning": state["learning"],
        "learning_enabled_at": state["enabled_at"],
        "preferences": preferences,
    }


@router.post("/goals/{goal_id}/preferences/change")
def change_preference(goal_id: str, body: dict[str, Any]):
    """确认 / 纠正；``revert`` 与 ``delete`` 也有独立入口。"""
    try:
        result = _service.change(
            goal_id,
            _field(body, "entry_id", "entryId", "id"),
            _field(body, "revision", "expected_revision", "expectedRevision"),
            _field(body, "op", "action"),
            _field(body, "value"),
        )
    except PreferenceError as exc:
        return _error_response(exc)
    return {"ok": True, "preference": result}


@router.post("/goals/{goal_id}/preferences/revert")
def revert_preference(goal_id: str, body: dict[str, Any]):
    """撤销最近一次纠正，复制上一版为新修订；首版则移除。"""
    try:
        result = _service.revert(
            goal_id,
            _field(body, "entry_id", "entryId", "id"),
            _field(body, "revision", "expected_revision", "expectedRevision"),
        )
    except PreferenceError as exc:
        return _error_response(exc)
    return {"ok": True, "preference": result}


@router.post("/goals/{goal_id}/preferences/delete")
def delete_preference(goal_id: str, body: dict[str, Any]):
    """软删除一条偏好；历史保留供核对，原复核记录不动。"""
    try:
        result = _service.delete(
            goal_id,
            _field(body, "entry_id", "entryId", "id"),
            _field(body, "revision", "expected_revision", "expectedRevision"),
        )
    except PreferenceError as exc:
        return _error_response(exc)
    return {"ok": True, "preference": result}


@router.post("/preferences/learning")
def set_preferences_learning(body: dict[str, Any]):
    """学习开关，默认关闭；关闭后拒绝新的推测。"""
    try:
        result = _service.set_learning(_field(body, "learning", "enabled"))
    except PreferenceError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
