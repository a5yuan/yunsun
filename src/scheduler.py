"""多目标调度：优先级、UTC 整点窗口配额、空闲配额让渡与平台占用。

调度器只处理已经存在的任务，不生成计划、不调用适配器。一次 ``wake`` 在
一个写事务里完成：补队列项、选候选、抢占平台、启动下一步、记账并出队。
生产环境不自动轮询；调用方在计划到期、用户反馈或任务结束时显式唤醒。

表结构由 ``src/storage/migrations/0006_scheduler.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与校验。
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
from src.occupancy import Occupancy
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

WINDOW_SECONDS = 3600
OWN_QUOTA = "own_quota"
BORROW_IDLE = "borrow_idle"


class SchedulerError(Exception):
    """带稳定错误码的调度失败。API 层按 ``code`` 分支，不解析文案。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = dict(extra or {})


def _text(value: Any, field: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise SchedulerError("INVALID_FIELD", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        raise SchedulerError("INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise SchedulerError("INVALID_FIELD", f"{field} 不能为空")
        return None
    return text


def _integer(value: Any, field: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise SchedulerError("INVALID_FIELD", f"{field} 必须是 >= {minimum} 的整数")
    return value


def window_start(now: int) -> int:
    """UTC 整点窗口：Unix 时间按小时向下取整，不依赖本地时区。"""
    return int(now) - int(now) % WINDOW_SECONDS


def _policy(row: sqlite3.Row, *, used: int, borrowed: int, window: int) -> dict[str, Any]:
    return {
        "goal_id": row["goal_id"],
        "priority": int(row["priority"]),
        "quota_per_window": int(row["quota_per_window"]),
        "last_dispatch_at": (
            int(row["last_dispatch_at"])
            if row["last_dispatch_at"] is not None
            else None
        ),
        "updated_at": int(row["updated_at"]),
        "window_start": window,
        "used": used,
        "borrowed": borrowed,
    }


def _queue_item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "goal_id": row["goal_id"],
        "task_id": row["task_id"],
        "platform": row["platform"],
        "enqueued_at": int(row["enqueued_at"]),
        "state": row["state"],
        "charged_to": row["charged_to"],
    }


def _waiting(row: sqlite3.Row, reason: str) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "goal_id": row["goal_id"],
        "platform": row["platform"],
        "reason": reason,
    }


class Scheduler:
    """调度读写入口；实例可按需新建，数据只落在 ``workspace.sqlite3``。

    ``occupancy`` 与任务 / 采集共用同一张进程内登记表；``clock`` 可注入假时钟，
    所有时间都是 UTC 整数秒。连续唤醒由进程内锁和 ``BEGIN IMMEDIATE`` 双重串行。
    """

    def __init__(
        self,
        occupancy: Occupancy | None = None,
        *,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self.occupancy = occupancy if occupancy is not None else Occupancy()
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._ready_path: str | None = None
        self._wake_lock = threading.Lock()

    # ── 存储管线（与 task_service 同口径，刻意不共用实现）──────────────

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise SchedulerError(
                "WORKSPACE_NOT_READY",
                f"本地数据不可用: {result.get('error') or result.get('state')}",
                status_code=503,
                extra={"detail": result.get("detail", "")},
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
            connection.execute("PRAGMA foreign_keys = ON")
            enabled = connection.execute("PRAGMA foreign_keys").fetchone()
            if not enabled or enabled[0] != 1:
                raise SchedulerError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except SchedulerError:
                raise
            except sqlite3.Error as exc:
                raise SchedulerError(
                    "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
                ) from exc
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise SchedulerError(
                    "DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503
                ) from exc
            try:
                yield connection
            except BaseException:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            else:
                try:
                    connection.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise SchedulerError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    # ── 队列维护 ──────────────────────────────────────────────────────

    def _refresh_queue(self, connection: sqlite3.Connection, now: int) -> None:
        """把已存在的 queued 助手任务补进队列；同 task_id 幂等。"""
        rows = connection.execute(
            "SELECT t.id, t.goal_id, t.platform, t.updated_at "
            "FROM tasks t JOIN goals g ON g.id = t.goal_id "
            "WHERE t.state = 'queued' AND t.owner = 'assistant'"
        ).fetchall()
        for row in rows:
            existing = connection.execute(
                "SELECT * FROM dispatch_queue WHERE task_id = ?", (row["id"],)
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO dispatch_queue("
                    "id, goal_id, task_id, platform, enqueued_at, state, charged_to"
                    ") VALUES(?, ?, ?, ?, ?, 'queued', NULL)",
                    (
                        f"dq-{uuid.uuid4().hex[:16]}",
                        row["goal_id"],
                        row["id"],
                        row["platform"],
                        int(row["updated_at"] if row["updated_at"] is not None else now),
                    ),
                )
            elif existing["state"] == "cancelled":
                connection.execute(
                    "UPDATE dispatch_queue SET goal_id = ?, platform = ?, "
                    "enqueued_at = ?, state = 'queued', charged_to = NULL "
                    "WHERE id = ?",
                    (
                        row["goal_id"],
                        row["platform"],
                        int(row["updated_at"] if row["updated_at"] is not None else now),
                        existing["id"],
                    ),
                )
            elif (
                existing["goal_id"] != row["goal_id"]
                or existing["platform"] != row["platform"]
                or int(existing["enqueued_at"])
                != int(row["updated_at"] if row["updated_at"] is not None else now)
            ):
                connection.execute(
                    "UPDATE dispatch_queue SET goal_id = ?, platform = ?, "
                    "enqueued_at = ? WHERE id = ?",
                    (
                        row["goal_id"],
                        row["platform"],
                        int(row["updated_at"] if row["updated_at"] is not None else now),
                        existing["id"],
                    ),
                )

    def enqueue(self, task_id: str, *, now: int | None = None) -> dict[str, Any]:
        """把 queued 助手任务加入队列；已存在则返回原项。"""
        task_id = _text(task_id, "id", required=True)
        moment = int(self._clock()) if now is None else _integer(now, "now", minimum=0)
        with self._transaction() as connection:
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise SchedulerError("NOT_FOUND", "任务不存在", status_code=404)
            if task["state"] != "queued":
                raise SchedulerError(
                    "TASK_NOT_QUEUED", "只有 queued 任务可以入队", status_code=409,
                    extra={"state": task["state"]},
                )
            if task["owner"] != "assistant":
                raise SchedulerError(
                    "NOT_ASSISTANT_TASK", "只有助手任务可以调度", status_code=409,
                    extra={"owner": task["owner"]},
                )
            goal = connection.execute(
                "SELECT 1 FROM goals WHERE id = ?", (task["goal_id"],)
            ).fetchone()
            if goal is None:
                raise SchedulerError(
                    "NOT_FOUND", "任务绑定的目标不存在", status_code=404,
                    extra={"goal_id": task["goal_id"]},
                )
            existing = connection.execute(
                "SELECT * FROM dispatch_queue WHERE task_id = ?", (task_id,)
            ).fetchone()
            if existing is not None:
                if existing["state"] == "cancelled":
                    connection.execute(
                        "UPDATE dispatch_queue SET goal_id = ?, platform = ?, "
                        "enqueued_at = ?, state = 'queued', charged_to = NULL "
                        "WHERE id = ?",
                        (task["goal_id"], task["platform"], moment, existing["id"]),
                    )
                    existing = connection.execute(
                        "SELECT * FROM dispatch_queue WHERE id = ?", (existing["id"],)
                    ).fetchone()
                return _queue_item(existing)
            queue_id = f"dq-{uuid.uuid4().hex[:16]}"
            connection.execute(
                "INSERT INTO dispatch_queue("
                "id, goal_id, task_id, platform, enqueued_at, state, charged_to"
                ") VALUES(?, ?, ?, ?, ?, 'queued', NULL)",
                (
                    queue_id,
                    task["goal_id"],
                    task_id,
                    task["platform"],
                    moment,
                ),
            )
            row = connection.execute(
                "SELECT * FROM dispatch_queue WHERE id = ?", (queue_id,)
            ).fetchone()
            return _queue_item(row)

    # ── 唤醒与派单 ────────────────────────────────────────────────────

    def wake(self, *, now: int | None = None, reason: str = "manual") -> dict[str, Any]:
        """派发当前窗口内可执行的任务；返回派发与等待明细。"""
        moment = int(self._clock()) if now is None else _integer(now, "now", minimum=0)
        window = window_start(moment)
        acquired: list[tuple[str, str]] = []
        with self._wake_lock:
            try:
                with self._transaction() as connection:
                    paused = self._global_paused(connection)
                    self._refresh_queue(connection, moment)
                    rows = connection.execute(
                        "SELECT q.id AS queue_id, q.task_id, q.goal_id, q.platform, "
                        "q.enqueued_at, q.state AS queue_state, q.charged_to, "
                        "t.state AS task_state, t.owner AS task_owner, "
                        "t.goal_version AS task_goal_version, "
                        "g.status AS goal_status, g.version AS goal_version, "
                        "p.priority, p.quota_per_window, p.last_dispatch_at "
                        "FROM dispatch_queue q "
                        "JOIN tasks t ON t.id = q.task_id "
                        "JOIN goals g ON g.id = q.goal_id "
                        "LEFT JOIN goal_dispatch_policy p ON p.goal_id = q.goal_id "
                        "WHERE q.state = 'queued' "
                        "ORDER BY q.enqueued_at, q.task_id"
                    ).fetchall()

                    if paused:
                        waiting = [_waiting(row, "paused_global") for row in rows]
                        return {
                            "dispatched": [],
                            "waiting": waiting,
                            "window_start": window,
                            "paused": True,
                            "reason": "paused_global",
                        }

                    eligible: dict[str, list[sqlite3.Row]] = {}
                    waiting_map: dict[str, dict[str, Any]] = {}
                    for row in rows:
                        blocked: str | None = None
                        if row["task_state"] != "queued":
                            blocked = "task_not_queued"
                        elif row["task_owner"] != "assistant":
                            blocked = "not_assistant_task"
                        elif row["goal_status"] != "active":
                            blocked = "goal_paused"
                        elif row["priority"] is None:
                            blocked = "policy_missing"
                        elif int(row["task_goal_version"]) != int(row["goal_version"]):
                            blocked = "goal_version_changed"
                        if blocked is not None:
                            waiting_map[row["task_id"]] = _waiting(row, blocked)
                        else:
                            eligible.setdefault(row["goal_id"], []).append(row)

                    charges = self._load_charges(connection, window)
                    last_dispatch = {
                        goal_id: int(items[0]["last_dispatch_at"] or 0)
                        for goal_id, items in eligible.items()
                    }
                    dispatched: list[dict[str, Any]] = []
                    while True:
                        candidates = [
                            row
                            for items in eligible.values()
                            for row in items
                        ]
                        if not candidates:
                            break
                        candidates.sort(
                            key=lambda item: (
                                -int(item["priority"]),
                                last_dispatch.get(
                                    item["goal_id"],
                                    int(item["last_dispatch_at"] or 0),
                                ),
                                int(item["enqueued_at"]),
                                item["task_id"],
                            )
                        )
                        chosen: tuple[sqlite3.Row, str, str] | None = None
                        for row in candidates:
                            if self.occupancy.holder(row["platform"]) is not None:
                                waiting_map.setdefault(
                                    row["task_id"],
                                    _waiting(row, "platform_busy"),
                                )
                                continue
                            charge = charges.setdefault(
                                row["goal_id"], {"used": 0, "borrowed": 0}
                            )
                            quota = int(row["quota_per_window"])
                            if charge["used"] < quota:
                                chosen = (row, row["goal_id"], OWN_QUOTA)
                                break
                            if quota > 0 and charge["borrowed"] == 0:
                                lender = self._find_lender(
                                    connection, row, eligible, charges
                                )
                                if lender is not None:
                                    chosen = (row, lender, BORROW_IDLE)
                                    break
                            waiting_map[row["task_id"]] = _waiting(
                                row, "quota_exhausted"
                            )
                        if chosen is None:
                            break

                        row, charged_to, dispatch_reason = chosen
                        conflict = self.occupancy.acquire(
                            row["platform"], row["task_id"], "task"
                        )
                        if conflict:
                            waiting_map[row["task_id"]] = _waiting(
                                row, "platform_busy"
                            )
                            eligible[row["goal_id"]] = [
                                item
                                for item in eligible[row["goal_id"]]
                                if item["task_id"] != row["task_id"]
                            ]
                            continue
                        acquired.append((row["platform"], row["task_id"]))
                        started = self._dispatch(
                            connection,
                            row,
                            charged_to=charged_to,
                            dispatch_reason=dispatch_reason,
                            now=moment,
                            window=window,
                            charges=charges,
                        )
                        eligible[row["goal_id"]] = [
                            item
                            for item in eligible[row["goal_id"]]
                            if item["task_id"] != row["task_id"]
                        ]
                        if not started:
                            self.occupancy.release(row["platform"], row["task_id"])
                            acquired.pop()
                            waiting_map.pop(row["task_id"], None)
                            continue
                        last_dispatch[row["goal_id"]] = moment
                        waiting_map.pop(row["task_id"], None)
                        dispatched.append(
                            {
                                "task_id": row["task_id"],
                                "goal_id": row["goal_id"],
                                "seq": started,
                                "platform": row["platform"],
                                "charged_to": charged_to,
                                "reason": dispatch_reason,
                            }
                        )

                    for goal_id, items in eligible.items():
                        for row in items:
                            waiting_map.setdefault(
                                row["task_id"], _waiting(row, "not_selected")
                            )
                    return {
                        "dispatched": dispatched,
                        "waiting": list(waiting_map.values()),
                        "window_start": window,
                        "paused": False,
                        "reason": str(reason or "manual"),
                    }
            except BaseException:
                # 事务失败时，把本次已经抢占的平台放回去；成功提交则保留。
                for platform, task_id in acquired:
                    self.occupancy.release(platform, task_id)
                raise

    def _dispatch(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        charged_to: str,
        dispatch_reason: str,
        now: int,
        window: int,
        charges: dict[str, dict[str, int]],
    ) -> int | None:
        """启动任务的下一个 pending 步骤；没有步骤时取消队列项并返回 None。"""
        task_id = row["task_id"]
        goal_id = row["goal_id"]
        task = connection.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        goal = connection.execute(
            "SELECT status, version FROM goals WHERE id = ?", (goal_id,)
        ).fetchone()
        if (
            task is None
            or task["state"] != "queued"
            or task["owner"] != "assistant"
            or goal is None
            or goal["status"] != "active"
            or int(task["goal_version"]) != int(goal["version"])
        ):
            raise SchedulerError(
                "TASK_CHANGED", "任务或目标在派发前已变化，请重新唤醒",
                status_code=409,
            )

        steps = connection.execute(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY seq", (task_id,)
        ).fetchall()
        if any(step["state"] == "running" for step in steps):
            raise SchedulerError(
                "STEP_RUNNING", "任务已有在途步骤，不能重复启动", status_code=409
            )
        next_step = next(
            (step for step in steps if step["state"] == "pending"), None
        )
        if next_step is None:
            connection.execute(
                "UPDATE dispatch_queue SET state = 'cancelled' "
                "WHERE id = ? AND state = 'queued'",
                (row["queue_id"],),
            )
            connection.execute(
                "UPDATE tasks SET state = 'done', rev = rev + 1, updated_at = ? "
                "WHERE id = ? AND state = 'queued' AND rev = ?",
                (now, task_id, int(task["rev"])),
            )
            return None

        seq = int(next_step["seq"])
        cursor = connection.execute(
            "UPDATE task_steps SET state = 'running', attempts = attempts + 1, "
            "updated_at = ? WHERE task_id = ? AND seq = ? AND state = 'pending'",
            (now, task_id, seq),
        )
        if cursor.rowcount != 1:
            raise SchedulerError(
                "STEP_CHANGED", "步骤被并发修改，请重新唤醒", status_code=409
            )
        cursor = connection.execute(
            "UPDATE tasks SET state = 'running', rev = rev + 1, updated_at = ? "
            "WHERE id = ? AND state = 'queued' AND rev = ?",
            (now, task_id, int(task["rev"])),
        )
        if cursor.rowcount != 1:
            raise SchedulerError(
                "TASK_CHANGED", "任务被并发修改，请重新唤醒", status_code=409
            )
        cursor = connection.execute(
            "UPDATE dispatch_queue SET state = 'dispatched', charged_to = ?, "
            "platform = ? WHERE id = ? AND state = 'queued'",
            (charged_to, row["platform"], row["queue_id"]),
        )
        if cursor.rowcount != 1:
            raise SchedulerError(
                "QUEUE_CHANGED", "队列项被并发修改，请重新唤醒", status_code=409
            )

        borrower = charges.setdefault(goal_id, {"used": 0, "borrowed": 0})
        if dispatch_reason == OWN_QUOTA:
            borrower["used"] += 1
        else:
            borrower["borrowed"] += 1
            lender = charges.setdefault(charged_to, {"used": 0, "borrowed": 0})
            lender["used"] += 1
        self._write_charge(connection, goal_id, window, borrower["used"],
                           borrower["borrowed"])
        if dispatch_reason == BORROW_IDLE:
            lender = charges[charged_to]
            self._write_charge(connection, charged_to, window, lender["used"],
                               lender["borrowed"])
        connection.execute(
            "UPDATE goal_dispatch_policy SET last_dispatch_at = ? WHERE goal_id = ?",
            (now, goal_id),
        )
        return seq

    def _find_lender(
        self,
        connection: sqlite3.Connection,
        borrower: sqlite3.Row,
        eligible: dict[str, list[sqlite3.Row]],
        charges: dict[str, dict[str, int]],
    ) -> str | None:
        """从本窗口没有就绪工作的 active 目标里借 1 次；不能连环借。"""
        rows = connection.execute(
            "SELECT g.id AS goal_id, p.quota_per_window "
            "FROM goals g JOIN goal_dispatch_policy p ON p.goal_id = g.id "
            "WHERE g.status = 'active' AND g.id != ? "
            "ORDER BY g.id",
            (borrower["goal_id"],),
        ).fetchall()
        for row in rows:
            goal_id = row["goal_id"]
            quota = int(row["quota_per_window"])
            if quota <= 0 or eligible.get(goal_id):
                continue
            charge = charges.get(goal_id, {"used": 0, "borrowed": 0})
            if charge["borrowed"] > 0 or charge["used"] >= quota:
                continue
            return goal_id
        return None

    @staticmethod
    def _global_paused(connection: sqlite3.Connection) -> bool:
        """缺控制行按暂停处理：调度绝不默认放行。"""
        row = connection.execute(
            "SELECT paused FROM dispatch_control WHERE scope = 'global'"
        ).fetchone()
        if row is None:
            return True
        return int(row["paused"]) == 1

    @staticmethod
    def _load_charges(
        connection: sqlite3.Connection, window: int
    ) -> dict[str, dict[str, int]]:
        rows = connection.execute(
            "SELECT goal_id, used, borrowed FROM dispatch_charges "
            "WHERE window_start = ?",
            (window,),
        ).fetchall()
        return {
            row["goal_id"]: {
                "used": int(row["used"]),
                "borrowed": int(row["borrowed"]),
            }
            for row in rows
        }

    @staticmethod
    def _write_charge(
        connection: sqlite3.Connection, goal_id: str, window: int,
        used: int, borrowed: int,
    ) -> None:
        connection.execute(
            "INSERT INTO dispatch_charges(goal_id, window_start, used, borrowed) "
            "VALUES(?, ?, ?, ?) "
            "ON CONFLICT(goal_id, window_start) DO UPDATE SET "
            "used = excluded.used, borrowed = excluded.borrowed",
            (goal_id, window, used, borrowed),
        )

    # ── 查询与策略 ────────────────────────────────────────────────────

    def queue(self, *, now: int | None = None) -> dict[str, Any]:
        """返回队列项与策略；策略附带当前窗口的已用 / 借用次数。"""
        moment = int(self._clock()) if now is None else _integer(now, "now", minimum=0)
        window = window_start(moment)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT q.*, t.state AS task_state, t.rev AS task_rev, "
                "g.status AS goal_status, g.version AS goal_version "
                "FROM dispatch_queue q "
                "LEFT JOIN tasks t ON t.id = q.task_id "
                "LEFT JOIN goals g ON g.id = q.goal_id "
                "ORDER BY q.enqueued_at, q.id"
            ).fetchall()
            queue_items = [
                {
                    **_queue_item(row),
                    "task_state": row["task_state"],
                    "task_rev": (
                        int(row["task_rev"]) if row["task_rev"] is not None else None
                    ),
                    "goal_status": row["goal_status"],
                    "goal_version": (
                        int(row["goal_version"])
                        if row["goal_version"] is not None
                        else None
                    ),
                }
                for row in rows
            ]
            policy_rows = connection.execute(
                "SELECT * FROM goal_dispatch_policy ORDER BY goal_id"
            ).fetchall()
            charges = self._load_charges(connection, window)
            policies = [
                _policy(
                    row,
                    used=charges.get(row["goal_id"], {}).get("used", 0),
                    borrowed=charges.get(row["goal_id"], {}).get("borrowed", 0),
                    window=window,
                )
                for row in policy_rows
            ]
        return {"queue": queue_items, "policies": policies, "window_start": window}

    def set_policy(self, goal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """创建或更新目标策略；未给出的字段沿用原值。"""
        goal_id = _text(goal_id, "goal_id", required=True)
        if not isinstance(body, dict):
            raise SchedulerError("INVALID_REQUEST", "请求体必须是对象")
        with self._transaction() as connection:
            goal = connection.execute(
                "SELECT 1 FROM goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if goal is None:
                raise SchedulerError("NOT_FOUND", "目标不存在", status_code=404)
            existing = connection.execute(
                "SELECT * FROM goal_dispatch_policy WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            priority = (
                _integer(body.get("priority"), "priority", minimum=0)
                if "priority" in body
                else (int(existing["priority"]) if existing is not None else None)
            )
            quota = (
                _integer(body.get("quota_per_window"), "quota_per_window", minimum=0)
                if "quota_per_window" in body
                else (
                    int(existing["quota_per_window"])
                    if existing is not None
                    else None
                )
            )
            if priority is None:
                raise SchedulerError("INVALID_FIELD", "priority 不能为空")
            if priority > 9:
                raise SchedulerError("INVALID_FIELD", "priority 必须在 0 到 9 之间")
            if quota is None:
                raise SchedulerError("INVALID_FIELD", "quota_per_window 不能为空")
            now = int(self._clock())
            connection.execute(
                "INSERT INTO goal_dispatch_policy("
                "goal_id, priority, quota_per_window, last_dispatch_at, updated_at"
                ") VALUES(?, ?, ?, NULL, ?) "
                "ON CONFLICT(goal_id) DO UPDATE SET "
                "priority = excluded.priority, "
                "quota_per_window = excluded.quota_per_window, "
                "updated_at = excluded.updated_at",
                (goal_id, priority, quota, now),
            )
            row = connection.execute(
                "SELECT * FROM goal_dispatch_policy WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            charge = self._load_charges(connection, window_start(now)).get(
                goal_id, {"used": 0, "borrowed": 0}
            )
        return _policy(
            row,
            used=charge["used"],
            borrowed=charge["borrowed"],
            window=window_start(now),
        )
