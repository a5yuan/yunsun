"""YS-14 A 切片：桌面运行时命令接口。

``server.app`` 只负责 ``include_router``；运行状态由桌面外壳在启动时通过
:func:`set_desktop_runtime` 注入。没有注入时返回 503，避免第二个内核被
误启动（第二个实例只应通知现有实例 ``show``）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.desktop_runtime import (
    CLOSE_BEHAVIORS,
    DesktopRuntime,
    RuntimeCommandError,
)

router = APIRouter(prefix="/api/runtime", tags=["runtime"])

_runtime: DesktopRuntime | None = None


def set_desktop_runtime(runtime: DesktopRuntime | None) -> None:
    """由桌面入口注入当前进程的运行时；测试也用它替换假实现。"""
    global _runtime
    _runtime = runtime


def get_desktop_runtime() -> DesktopRuntime | None:
    return _runtime


class RuntimeCommandBody(BaseModel):
    request_id: str
    action: str
    run_id: str | None = None


class CloseBehaviorBody(BaseModel):
    behavior: str


def _require_runtime() -> DesktopRuntime:
    runtime = _runtime
    if runtime is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "RUNTIME_UNAVAILABLE", "message": "桌面运行时尚未就绪"},
        )
    return runtime


@router.post("/command")
def runtime_command(body: RuntimeCommandBody) -> dict[str, Any]:
    runtime = _require_runtime()
    try:
        return runtime.command(body.model_dump())
    except RuntimeCommandError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@router.get("/state")
def runtime_state() -> dict[str, Any]:
    return _require_runtime().state()


@router.post("/close-behavior")
def save_close_behavior(body: CloseBehaviorBody):
    """记住关窗偏好；只写 ``desktop.close_behavior``，不动其他配置段。

    偏好本身不依赖桌面运行时，服务尚未注入时也允许保存；非法值或写盘失败
    返回稳定的 ``{ok:false, code, error}``，前端不会误以为已经记住。
    """
    from src import config

    behavior = str(body.behavior or "").strip().lower()
    if behavior not in CLOSE_BEHAVIORS:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "code": "INVALID_BEHAVIOR",
                "error": "behavior 只允许 ask / tray / quit",
            },
        )
    if not config.save_close_behavior(behavior):
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "code": "SAVE_FAILED",
                "error": "关窗偏好没能写入配置",
            },
        )
    return {"ok": True, "behavior": behavior}
