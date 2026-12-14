"""桌面运行生命周期（YS-14 A 切片）：窗口显隐、显式退出与运行记录。

本模块**不 import pywebview / tk**。桌面外壳通过注入回调完成三件事：
窗口显隐（``window_callback``）、在途步骤协作停止（``stop_callback``）、
待确认数量（``pending_provider``）。这样测试可以用假时钟、假窗口和
FakeTray 跑完整状态机，绝不真杀进程。

状态机：``starting → active → stopping → stopped | interrupted``。
``hide`` / ``show`` 只改窗口可见标记，不重建队列或调度器；``quit`` 首次进入
``stopping`` 并返回在途数，同一 ``request_id`` 重放只读当前进度。
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

LIVE_PHASES = ("starting", "active", "stopping")
FINAL_PHASES = ("stopped", "interrupted")
ACTIONS = ("hide", "show", "quit")
CONTROL_SCOPE = "global"
CLOSE_BEHAVIORS = ("ask", "tray", "quit")
DEFAULT_CLOSE_BEHAVIOR = "ask"

WindowCallback = Callable[[bool], None]
StopCallback = Callable[[], Any]
PendingProvider = Callable[[], int]


class RuntimeCommandError(Exception):
    """带稳定错误码的命令失败；路由按 ``status_code`` / ``code`` 返回。"""

    def __init__(self, code: str, message: str = "", status_code: int = 400):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.status_code = status_code


def resolve_close_action(behavior: str, *, tray_available: bool) -> str:
    """关窗偏好 → 实际动作：``hide`` / ``quit`` / ``ask``。

    ``tray`` 偏好但托盘不可用时退化为 ``quit``——不允许无入口常驻。
    """
    behavior = (behavior or DEFAULT_CLOSE_BEHAVIOR).strip().lower()
    if behavior == "quit":
        return "quit"
    if behavior == "tray":
        return "hide" if tray_available else "quit"
    return "ask"


class DesktopRuntime:
    """单实例桌面运行状态机；所有公开方法线程安全。"""

    def __init__(
        self,
        *,
        clock: Callable[[], int] | None = None,
        stop_callback: StopCallback | None = None,
        pending_provider: PendingProvider | None = None,
        window_callback: WindowCallback | None = None,
        tray_available: bool = True,
    ) -> None:
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._stop_callback = stop_callback if stop_callback is not None else (lambda: {"inflight": 0})
        self._pending_provider = pending_provider if pending_provider is not None else (lambda: 0)
        self._window_callback = window_callback if window_callback is not None else (lambda visible: None)
        self._tray_available = bool(tray_available)

        self._lock = threading.RLock()
        self._run_id: str | None = None
        self._phase = "stopped"
        self._window = "visible"
        self._event_seq = 0
        self._inflight = 0
        self._requests: dict[str, str] = {}
        self._ready_path: str | None = None

    # ── 存储管线（与 task_service / approval_service 同口径）──────────────

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise RuntimeCommandError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
            )
        self._ready_path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        connection = sqlite3.connect(
            self._db_path(),
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    # ── 生命周期 ──────────────────────────────────────────────────────

    def start(self) -> dict[str, Any]:
        """登记一次新运行；遗留的未结束记录在同一事务里标为中断。

        进程锁保证这里是唯一的内核。查询不过滤时间：时钟回拨时
        ``started_at <= now`` 会漏掉未来时间的记录，未结束状态本身才是依据。
        """
        with self._lock:
            if self._phase in LIVE_PHASES and self._run_id is not None:
                return self._snapshot()

            now = int(self._clock())
            run_id = uuid.uuid4().hex
            with self._transaction() as connection:
                leftovers = connection.execute(
                    "SELECT id FROM runtime_runs WHERE phase IN (?, ?, ?)",
                    LIVE_PHASES,
                ).fetchall()
                for row in leftovers:
                    connection.execute(
                        "UPDATE runtime_runs SET phase = 'interrupted', ended_at = ?, "
                        "exit_reason = COALESCE(exit_reason, 'interrupted') WHERE id = ?",
                        (now, row["id"]),
                    )
                connection.execute(
                    "INSERT INTO runtime_runs(id, phase, started_at) VALUES(?, 'starting', ?)",
                    (run_id, now),
                )
            self._run_id = run_id
            self._phase = "starting"
            self._window = "visible"
            self._inflight = 0
            self._requests.clear()
            self._event_seq += 1
            return self._snapshot()

    def activate(self) -> dict[str, Any]:
        """恢复完成，进入活动状态；重复调用幂等。"""
        with self._lock:
            if self._phase != "starting":
                return self._snapshot()
            self._update_run(phase="active")
            self._phase = "active"
            self._event_seq += 1
            return self._snapshot()

    def finish_stop(self, *, inflight: int | None = None, exit_reason: str = "quit") -> dict[str, Any]:
        """在途步骤全部停止后落到 ``stopped``；仍有在途时只更新进度。"""
        with self._lock:
            if self._phase != "stopping":
                return self._snapshot()
            if inflight is not None:
                self._inflight = max(0, int(inflight))
            if self._inflight > 0:
                return self._snapshot()
            now = int(self._clock())
            self._update_run(phase="stopped", ended_at=now, exit_reason=exit_reason)
            self._phase = "stopped"
            self._event_seq += 1
            return self._snapshot()

    # ── 命令入口 ──────────────────────────────────────────────────────

    def command(self, payload: dict[str, Any]) -> dict[str, Any]:
        """处理 ``{request_id, action, run_id}``；返回状态快照（quit 带 inflight）。"""
        with self._lock:
            request_id = str(payload.get("request_id") or "").strip()
            action = str(payload.get("action") or "").strip().lower()
            run_id = payload.get("run_id")

            if not request_id:
                raise RuntimeCommandError("INVALID_REQUEST", "缺少 request_id", status_code=400)
            if action not in ACTIONS:
                raise RuntimeCommandError("INVALID_ACTION", f"未知动作: {action}", status_code=400)
            if run_id is not None and str(run_id) != self._run_id:
                raise RuntimeCommandError(
                    "STALE_RUN", "运行编号已过期，请刷新状态", status_code=409
                )

            replay_action = self._requests.get(request_id)
            if replay_action is not None:
                return self._result(replay_action)

            self._requests[request_id] = action
            if action == "hide":
                return self._hide()
            if action == "show":
                return self._show()
            return self._quit()

    def notify_show(self) -> dict[str, Any]:
        """第二实例只通知现有实例显示窗口：不登记新运行、不动调度器。"""
        with self._lock:
            return self._show()

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot()

    def set_tray_available(self, available: bool) -> dict[str, Any]:
        """托盘丢失且窗口已隐藏时，立刻恢复窗口——不允许无入口常驻。"""
        with self._lock:
            self._tray_available = bool(available)
            if not self._tray_available and self._window == "hidden":
                self._set_window("visible")
            return self._snapshot()

    # ── 动作实现 ──────────────────────────────────────────────────────

    def _hide(self) -> dict[str, Any]:
        if not self._tray_available:
            # 没有托盘入口就不能藏窗口；保持可见并把托盘状态告诉调用方。
            return self._result("hide")
        self._set_window("hidden")
        return self._result("hide")

    def _show(self) -> dict[str, Any]:
        self._set_window("visible")
        return self._result("show")

    def _quit(self) -> dict[str, Any]:
        if self._phase in FINAL_PHASES:
            self._inflight = 0
            return self._result("quit")
        if self._phase == "stopping":
            # 已在退出流程中：只读进度，不再触发协作停止。
            return self._result("quit")

        now = int(self._clock())
        self._update_run(phase="stopping", stop_requested_at=now)
        self._phase = "stopping"
        self._event_seq += 1

        inflight = self._cancel_inflight()
        self._inflight = inflight
        if inflight == 0:
            stopped_at = int(self._clock())
            self._update_run(phase="stopped", ended_at=stopped_at, exit_reason="quit")
            self._phase = "stopped"
            self._event_seq += 1
        return self._result("quit")

    def _cancel_inflight(self) -> int:
        """调用注入的协作停止；结果不明按仍有在途处理，不能谎报已停。"""
        try:
            result = self._stop_callback()
        except Exception as exc:  # noqa: BLE001 - 停止失败必须留下痕迹并保守处理
            print(f"[runtime] 协作停止失败，按仍有在途处理: {exc}")
            return 1
        if isinstance(result, dict):
            try:
                return max(0, int(result.get("inflight", 0)))
            except (TypeError, ValueError):
                return 1
        try:
            return max(0, int(result or 0))
        except (TypeError, ValueError):
            return 1

    def _set_window(self, visible: str) -> None:
        if self._window == visible:
            return
        self._window = visible
        self._event_seq += 1
        try:
            self._window_callback(visible == "visible")
        except Exception as exc:  # noqa: BLE001 - 窗口可能正在销毁
            print(f"[runtime] 应用窗口可见性失败: {exc}")

    def _result(self, action: str) -> dict[str, Any]:
        snapshot = self._snapshot()
        if action == "quit":
            snapshot["inflight"] = self._inflight
        return snapshot

    def _snapshot(self) -> dict[str, Any]:
        return {
            "run_id": self._run_id,
            "phase": self._phase,
            "window": self._window,
            "paused": self._read_paused(),
            "pending": self._pending(),
            "event_seq": self._event_seq,
            "tray_available": self._tray_available,
        }

    def _pending(self) -> int:
        try:
            return max(0, int(self._pending_provider() or 0))
        except Exception as exc:  # noqa: BLE001 - 计数失败显示 0，不影响命令
            print(f"[runtime] 待确认数量读取失败: {exc}")
            return 0

    def _read_paused(self) -> bool:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT paused FROM dispatch_control WHERE scope = ?",
                    (CONTROL_SCOPE,),
                ).fetchone()
        except Exception as exc:  # noqa: BLE001 - 读不到按暂停处理（失败关闭）
            print(f"[runtime] 读取全局暂停失败，按已暂停处理: {exc}")
            return True
        if row is None:
            return True  # 缺行按暂停处理，与 approval_service 同口径
        return int(row["paused"]) == 1

    def _update_run(self, **fields: Any) -> None:
        if not self._run_id:
            raise RuntimeCommandError("NO_RUN", "尚未登记运行", status_code=409)
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = list(fields.values())
        values.append(self._run_id)
        with self._transaction() as connection:
            cursor = connection.execute(
                f"UPDATE runtime_runs SET {assignments} WHERE id = ?", values
            )
            if cursor.rowcount != 1:
                raise RuntimeCommandError("RUN_NOT_FOUND", "运行记录不存在", status_code=409)
