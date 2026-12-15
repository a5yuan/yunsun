"""YS-21：上下文对话预览与目标变更确认 HTTP 路由。

只做参数解析与响应包装；字段白名单、岗位关联、预览凭据、幂等回执与
原子写入全部在 :class:`ChatService`。失败沿用 ``{ok:false, code, error, ...}``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.chat_service import DEFAULT_SESSION, ChatError, ChatService

router = APIRouter(prefix="/api", tags=["chat"])

_service = ChatService()


def set_chat_service(service: ChatService) -> None:
    """测试/宿主替换服务实例；路由函数每次调用都读模块级变量。"""
    global _service
    _service = service


def _error_response(exc: ChatError) -> JSONResponse:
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


def _has(body: Any, *names: str) -> bool:
    return isinstance(body, dict) and any(name in body for name in names)


@router.post("/chat/preview")
def post_chat_preview(body: dict[str, Any]):
    """生成候选变更预览；带 previewId + patch 时由服务重新签发预览凭据。"""
    try:
        result = _service.preview(
            _field(body, "goalId", "goal_id"),
            _field(body, "version"),
            _field(body, "jobId", "job_id"),
            _field(body, "message"),
            session=_field(body, "sessionId", "session_id") or DEFAULT_SESSION,
            preview_id=_field(body, "previewId", "preview_id"),
            edited_patch=(
                _field(body, "patch") if _has(body, "patch") else None
            ),
        )
    except ChatError as exc:
        return _error_response(exc)
    return {"ok": True, **result}


@router.post("/goals/{goal_id}/confirm")
def post_goal_confirm(goal_id: str, body: dict[str, Any]):
    """用户确认后将硬条件变更与回执、审计、旧计划废弃原子提交。"""
    body_goal = _field(body, "goalId", "goal_id")
    if body_goal is not None and body_goal != goal_id:
        return _error_response(
            ChatError("GOAL_MISMATCH", "请求体目标与路径不一致", status_code=400)
        )
    try:
        result = _service.confirm(
            goal_id,
            preview_id=_field(body, "previewId", "preview_id"),
            request_id=_field(body, "requestId", "request_id"),
            expected_version=_field(body, "expectedVersion", "expected_version"),
            patch=_field(body, "patch"),
            session=_field(body, "sessionId", "session_id") or DEFAULT_SESSION,
        )
    except ChatError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
