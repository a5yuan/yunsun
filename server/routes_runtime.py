"""YS-14 A 切片：桌面运行时命令接口。

``server.app`` 只负责 ``include_router``；运行状态由桌面外壳在启动时通过
:func:`set_desktop_runtime` 注入。没有注入时返回 503，避免第二个内核被
误启动（第二个实例只应通知现有实例 ``show``）。
"""

from __future__ import annotations

from fastapi import APIRouter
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


def _runtime_unavailable() -> JSONResponse:
    """运行时未注入：沿用前端 ``approvalFetch`` 约定的 ``{ok:false, code, error}``。

    界面读状态/发命令走 ``approvalFetch``：``ok !== true`` 就当失败，错误码取
    顶层 ``code``、文案取 ``error``。用 FastAPI 的 ``{"detail": {...}}`` 会让
    界面永远看到 HTTP_503 / HTTP_409，拿不到 RUNTIME_UNAVAILABLE / STALE_RUN。
    """
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "code": "RUNTIME_UNAVAILABLE",
            "error": "桌面运行时尚未就绪",
        },
    )


@router.post("/command")
def runtime_command(body: RuntimeCommandBody):
    runtime = _runtime
    if runtime is None:
        return _runtime_unavailable()
    try:
        state = runtime.command(body.model_dump())
    except RuntimeCommandError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, "code": exc.code, "error": exc.message},
        )
    return {"ok": True, **state}


@router.get("/state")
def runtime_state():
    runtime = _runtime
    if runtime is None:
        return _runtime_unavailable()
    # close_behavior 不是状态机字段，是配置里的关窗偏好；前端「设置 → 窗口」
    # 靠它回显已保存的值（缺了会永远显示默认 ask）。
    from src import config

    return {
        "ok": True,
        **runtime.state(),
        "close_behavior": config.load_close_behavior(),
    }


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
