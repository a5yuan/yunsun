"""YS-19：计划查看与暂停/恢复 HTTP 路由。

生成与执行由调度器驱动，路由只暴露只读查询和人工暂停/恢复。失败沿用
``{ok: false, code, error, ...extra}`` 约定。
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.planner_service import PlannerError, PlannerService

router = APIRouter(prefix="/api", tags=["plans"])

_service = PlannerService()


def set_planner_service(service: PlannerService) -> None:
    """测试/宿主替换服务实例；路由函数每次调用都读模块级变量。"""
    global _service
    _service = service


def _error_response(exc: PlannerError) -> JSONResponse:
    payload = {"ok": False, "error": exc.message, "code": exc.code}
    payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


@router.get("/goals/{goal_id}/plans")
def list_plans(goal_id: str):
    """目标下的计划历史，最新在前；活动计划唯一。"""
    try:
        plans = _service.list_plans(goal_id)
    except PlannerError as exc:
        return _error_response(exc)
    return {"ok": True, "goal_id": goal_id, "plans": plans}


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str):
    """单份计划：步骤、状态、到期时间与步骤任务映射。"""
    try:
        plan = _service.get_plan(plan_id)
    except PlannerError as exc:
        return _error_response(exc)
    if plan is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "code": "NOT_FOUND", "error": "计划不存在"},
        )
    return {"ok": True, "plan": plan}


@router.post("/plans/{plan_id}/pause")
def pause_plan(plan_id: str):
    """人工暂停；正在运行的步骤完成后不再启动下一步。"""
    try:
        plan = _service.pause(plan_id)
    except PlannerError as exc:
        return _error_response(exc)
    return {"ok": True, "plan": plan}


@router.post("/plans/{plan_id}/resume")
def resume_plan(plan_id: str):
    """恢复为 ready；已完成步骤不重跑，从下一步继续。"""
    try:
        plan = _service.resume(plan_id)
    except PlannerError as exc:
        return _error_response(exc)
    return {"ok": True, "plan": plan}
