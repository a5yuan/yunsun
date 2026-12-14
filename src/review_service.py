"""历史岗位与复核状态的共享应用服务（YS-06）。

不依赖 HTTP / WebSocket / 窗口 / 模型：``server/app.py`` 的路由只做参数
转换和响应包装，业务判断（平台解析、历史文件选择、复核校验）都在这里。
助手停掉后，别的入口（脚本 / 测试）仍能调用同一套逻辑。

边界：

- 历史岗位只读平台输出目录下的 ``jobs_*.json``，不写、不删。
- 复核状态只经 ``get_runtime(platform).tracker`` 读写 ``tracking.json``，
  复用 runtime 里同一把锁；不双写、不新建存储。
- 不触发沟通 / 发送，不把 ``drafted`` 转成 ``submitted``。
"""
from __future__ import annotations

import glob
import json
import os

from src.config import get_config
from src.history_migration import HistoryError, HistoryMigration
from src.runtime import get_runtime
from src.tracking import TrackingError, track_key


def list_results(platform: str | None = None, date: str | None = None,
                 output_dir: str | None = None, *, config_fn=None) -> dict:
    """返回 ``{jobs, file, files}``，字段与旧 ``/api/results`` 完全一致。

    平台解析沿用旧优先级：``platform`` > ``output_dir`` > 默认平台。
    ``date`` 只是文件名子串匹配；未命中时仍取排序后的最新文件（旧行为）。

    ``config_fn`` 是为了让调用方（HTTP 层 / 测试）注入配置解析器；
    缺省用 ``src.config.get_config``。
    """
    resolver = config_fn or get_config
    if platform:
        out = resolver("chrome", platform=platform).get("output_dir", "")
    elif output_dir:
        out = output_dir
    else:
        out = resolver("chrome").get("output_dir", "")

    files = sorted(glob.glob(os.path.join(out, "jobs_*.json")), reverse=True)
    if not files:
        return {"jobs": [], "file": None, "files": []}
    target = files[0]
    if date:
        for f in files:
            if date in os.path.basename(f):
                target = f
                break
    result = {
        "file": os.path.basename(target),
        "files": [os.path.basename(x) for x in files],
    }
    try:
        with open(target, "r", encoding="utf-8") as f:
            jobs = json.load(f)
    except Exception as exc:  # noqa: BLE001 - 「文件坏了」和「没有岗位」必须能区分
        # src 不得在模块顶层 import server.*；按约定在函数内延迟 import。
        from server.tracer import tracer
        tracer.entry("review_service.list_results", "读取岗位结果失败",
                     {"exc_type": type(exc).__name__,
                      "file": os.path.basename(target)}, scope="error")
        return {**result, "jobs": [], "read_error": True}
    return {**result, "jobs": jobs}


def list_tracking(platform: str | None = None) -> dict:
    """键到复核记录的映射，形状与旧 ``GET /api/tracking`` 相同。"""
    return get_runtime(platform).tracker.all()


def set_tracking(platform: str | None, security_id: str, encrypt_job_id: str,
                 status: str, note: str = "") -> dict:
    """写一条复核状态，返回 ``{ok, record}`` 或 ``{ok:false, error}``。

    主键沿用 ``track_key``（优先 ``encrypt_job_id``，缺失才用 ``security_id``）。
    缺 ID、非法状态、写盘失败都不抛给调用方，保持旧接口的 ``ok:false`` 形状。

    工作台切到 SQLite 后，旧 ``tracking.json`` 不再是权威写入方：这里在
    跨进程锁内复查路由并返回 ``WRITER_LEGACY_DISABLED``，避免双写。
    """
    key = track_key(security_id, encrypt_job_id)
    if not key:
        return {"ok": False, "error": "缺少岗位 ID"}
    try:
        migration = HistoryMigration()
        with migration.legacy_write_guard(platform) as route:
            if route["writer"] == "sqlite":
                return {
                    "ok": False,
                    "error": "WRITER_LEGACY_DISABLED",
                    "code": "WRITER_LEGACY_DISABLED",
                }
            record = get_runtime(platform or None).tracker.set(key, status, note)
            return {"ok": True, "record": record}
    except HistoryError as exc:
        return {"ok": False, "error": exc.code, "code": exc.code}
    except (ValueError, TrackingError) as exc:
        return {"ok": False, "error": str(exc)}
