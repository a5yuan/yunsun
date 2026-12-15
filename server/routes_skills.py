"""YS-18：技能运行 HTTP 路由。

只做请求/响应包装，执行逻辑全部在 :class:`SkillRunner`。失败沿用现有
``{ok: false, code, error, ...extra}`` 约定；成功返回运行结果与评估记录。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.skill_catalog import SkillError
from src.skill_runner import SkillRunner

router = APIRouter(prefix="/api/skills", tags=["skills"])

_runner = SkillRunner()


def set_skill_runner(runner: SkillRunner) -> None:
    """测试/宿主替换执行器；路由函数每次调用都读模块级变量。"""
    global _runner
    _runner = runner


def _error_response(exc: SkillError) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "error": exc.message,
        "code": exc.code,
    }
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.post("/run")
def run_skill(body: dict[str, Any]):
    """运行一个技能版本；首版只有 ``job.match`` v1。"""
    try:
        result = _runner.run(body)
    except SkillError as exc:
        return _error_response(exc)
    return {"ok": True, **result}
