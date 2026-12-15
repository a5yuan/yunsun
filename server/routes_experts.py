"""YS-22：简历分析专家试点的 HTTP 路由。

只做请求体解析与响应包装；门控、投影、外呼与输出校验都在
:class:`src.resume_expert_service.ResumeExpert`。失败沿用 ``{ok: false, code, error}``。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from src.resume_expert_service import ResumeExpert, ResumeExpertError

router = APIRouter(prefix="/api/experts/resume", tags=["experts"])

_resume_expert = ResumeExpert()


def _error_response(exc: ResumeExpertError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "code": exc.code,
        "error": exc.message,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.get("/status")
def get_resume_expert_status():
    """试点开关状态；默认关闭。"""
    try:
        return {"ok": True, **_resume_expert.status()}
    except ResumeExpertError as exc:
        return _error_response(exc)


@router.post("/analyze")
async def analyze_resume_expert(request: Request):
    """按次调用专家；未通过门控或未授权时不会产生模型调用。"""
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _error_response(
            ResumeExpertError("INVALID_REQUEST", "请求体不是合法 JSON", status_code=400)
        )
    try:
        result = await run_in_threadpool(_resume_expert.analyze, body)
    except ResumeExpertError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
