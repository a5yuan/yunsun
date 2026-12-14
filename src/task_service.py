"""任务服务：任务底座、步骤检查点与暂停/恢复（YS-11 A 切片）。

任务代表一次执行，计划固定目标版本和步骤顺序。``start`` 只做四件事：
校验输入并按幂等口径返回原任务、登记平台占用、在同一事务里写任务头和连续
步骤、返回快照。真正调用适配器不在本切片内。

表结构由 ``src/storage/migrations/0004_tasks.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与校验。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.occupancy import Occupancy
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

OWNERS = ("manual", "assistant")
TASK_STATES = ("queued", "running", "paused", "blocked", "done", "failed")
TERMINAL_STATES = frozenset(("done", "failed"))


class TaskError(Exception):
    """带稳定错误码的任务失败。API 层按 ``code`` 分支，不解析文案。"""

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
            raise TaskError("INVALID_FIELD", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        raise TaskError("INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise TaskError("INVALID_FIELD", f"{field} 不能为空")
        return None
    return text


def _expected_rev(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TaskError("INVALID_FIELD", "rev 必须是非负整数")
    return value


def _normalize_start(body: Any) -> dict[str, Any]:
    """把创建请求收敛成可比较的规格；不信任传入的步骤分类。"""
    if not isinstance(body, dict):
        raise TaskError("INVALID_REQUEST", "请求体必须是对象")
    task_id = _text(body.get("id"), "id", required=True)
    platform = _text(body.get("platform"), "platform", required=True)
    owner = _text(body.get("owner"), "owner") or "manual"
    if owner not in OWNERS:
        raise TaskError("INVALID_FIELD", "owner 只允许 manual 或 assistant")
    goal_id = _text(body.get("goal_id"), "goal_id")
    goal_version = body.get("goal_version")
    if goal_version is not None and (
        not isinstance(goal_version, int)
        or isinstance(goal_version, bool)
        or goal_version < 1
    ):
        raise TaskError("INVALID_FIELD", "goal_version 必须是正整数")
    if (goal_id is None) != (goal_version is None):
        raise TaskError("INVALID_FIELD", "goal_id 与 goal_version 必须同时给出")
    if owner == "assistant" and goal_id is None:
        raise TaskError("INVALID_FIELD", "助手任务必须绑定目标")

    raw_steps = body.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise TaskError("INVALID_FIELD", "steps 必须是非空数组")
    actions: list[str] = []
    for index, step in enumerate(raw_steps, start=1):
        if not isinstance(step, dict):
            raise TaskError("INVALID_FIELD", f"steps[{index}] 必须是对象")
        action = _text(
            step.get("action") if "action" in step else step.get("op"),
            f"steps[{index}].action",
            required=True,
        )
        actions.append(action)

    return {
        "id": task_id,
        "goal_id": goal_id,
        "goal_version": goal_version,
        "platform": platform,
        "owner": owner,
        "actions": actions,
    }


def _snapshot(row: sqlite3.Row, steps: list[sqlite3.Row]) -> dict[str, Any]:
    ordered = sorted(steps, key=lambda item: int(item["seq"]))
    completed = [int(item["seq"]) for item in ordered if item["state"] == "done"]
    next_seq = next(
        (int(item["seq"]) for item in ordered if item["state"] != "done"), None
    )
    return {
        "id": row["id"],
        "rev": int(row["rev"]),
        "state": row["state"],
        "owner": row["owner"],
        "draining": row["state"] == "draining",
        "completed": completed,
        "next": next_seq,
        "updated_at": int(row["updated_at"]),
    }


def _same_input(
    row: sqlite3.Row, steps: list[sqlite3.Row], spec: dict[str, Any]
) -> bool:
    """比较任务头与步骤顺序；不同即视为另一个创建请求。"""
    if (
        row["platform"] != spec["platform"]
        or row["owner"] != spec["owner"]
        or row["goal_id"] != spec["goal_id"]
        or row["goal_version"] != spec["goal_version"]
    ):
        return False
    actions = [item["action"] for item in sorted(steps, key=lambda s: int(s["seq"]))]
    return actions == spec["actions"]


def _rev_conflict(row: sqlite3.Row, expected: int) -> TaskError:
    return TaskError(
        "REV_CONFLICT",
        "任务已被其他操作修改，请刷新后重试",
        status_code=409,
        extra={"current_rev": int(row["rev"])},
    )


class TaskService:
    """任务读写入口；实例可按需新建，数据只落在 ``workspace.sqlite3``。

    ``occupancy`` 与采集 / 填充共用同一张进程内登记表；``clock`` 可注入假时钟，
    所有时间都是 UTC 整数秒。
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
        self._start_lock = threading.Lock()

    # ── 存储管线 ──────────────────────────────────────────────────────

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise TaskError(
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
                raise TaskError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except TaskError:
                raise
            except sqlite3.Error as exc:
                raise TaskError(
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
                raise TaskError(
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
                    raise TaskError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def _load(
        self, connection: sqlite3.Connection, task_id: str
    ) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        steps = connection.execute(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY seq", (task_id,)
        ).fetchall()
        return row, steps

    # ── 对外操作 ──────────────────────────────────────────────────────

    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        """创建或幂等返回任务；同 id 异输入报 ``409 INPUT_CHANGED``。"""
        spec = _normalize_start(body)
        task_id = spec["id"]
        with self._start_lock:
            with self._connect() as connection:
                found = self._load(connection, task_id)
            if found is not None:
                return self._resolve_existing(found, spec)

            platform = spec["platform"]
            conflict = self.occupancy.acquire(platform, task_id, "task")
            if conflict:
                raise TaskError(
                    "PLATFORM_BUSY",
                    f"平台 {platform} 正被任务 {conflict['task_id']} 占用",
                    status_code=409,
                    extra={"holder": conflict},
                )
            try:
                now = int(self._clock())
                with self._transaction() as connection:
                    found = self._load(connection, task_id)
                    if found is not None:
                        # 极小概率的竞态：另一路已创建同一任务。释放本次抢占，
                        # 按幂等口径返回已存在的任务。
                        self.occupancy.release(platform, task_id)
                        return self._resolve_existing(found, spec)
                    connection.execute(
                        "INSERT INTO tasks("
                        "id, goal_id, goal_version, platform, owner, state, rev, "
                        "created_at, updated_at"
                        ") VALUES(?, ?, ?, ?, ?, 'running', 0, ?, ?)",
                        (
                            task_id,
                            spec["goal_id"],
                            spec["goal_version"],
                            platform,
                            spec["owner"],
                            now,
                            now,
                        ),
                    )
                    for seq, action in enumerate(spec["actions"], start=1):
                        first = seq == 1
                        connection.execute(
                            "INSERT INTO task_steps("
                            "task_id, seq, action, state, attempts, updated_at"
                            ") VALUES(?, ?, ?, ?, ?, ?)",
                            (
                                task_id,
                                seq,
                                action,
                                "running" if first else "pending",
                                1 if first else 0,
                                now,
                            ),
                        )
                    found = self._load(connection, task_id)
                    assert found is not None
                    return _snapshot(*found)
            except BaseException:
                self.occupancy.release(platform, task_id)
                raise

    def snapshot(self, task_id: str) -> dict[str, Any]:
        """单任务快照；旧任务不自动继续，调用方只读。"""
        with self._connect() as connection:
            found = self._load(connection, _text(task_id, "id", required=True))
        if found is None:
            raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
        return _snapshot(*found)

    def scan(self) -> list[dict[str, Any]]:
        """启动时扫描未完成任务；只返回快照，不触发任何执行。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE state NOT IN ('done', 'failed') "
                "ORDER BY updated_at DESC, id"
            ).fetchall()
            return [
                _snapshot(row, connection.execute(
                    "SELECT * FROM task_steps WHERE task_id = ? ORDER BY seq",
                    (row["id"],),
                ).fetchall())
                for row in rows
            ]

    def pause(self, task_id: str, expected_rev: Any) -> dict[str, Any]:
        """暂停；暂停标记先落盘再返回，落盘后不允许推进下一步。"""
        task_id = _text(task_id, "id", required=True)
        rev = _expected_rev(expected_rev)
        release_after = False
        with self._transaction() as connection:
            found = self._load(connection, task_id)
            if found is None:
                raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
            row, _steps = found
            current = int(row["rev"])
            if current != rev:
                raise _rev_conflict(row, rev)
            if row["state"] in TERMINAL_STATES:
                raise TaskError(
                    "TASK_FINISHED", "任务已结束，不能暂停", status_code=409,
                    extra={"state": row["state"], "current_rev": current},
                )
            if row["state"] == "draining":
                # 接管后任务已经由用户操作，暂停不再改写归属或状态。
                return _snapshot(*found)
            if row["state"] == "paused":
                result = _snapshot(*found)
                release_after = True
            else:
                now = int(self._clock())
                cursor = connection.execute(
                    "UPDATE tasks SET state = 'paused', rev = rev + 1, updated_at = ? "
                    "WHERE id = ? AND rev = ?",
                    (now, task_id, current),
                )
                if cursor.rowcount != 1:
                    raise _rev_conflict(row, rev)
                found = self._load(connection, task_id)
                assert found is not None
                result = _snapshot(*found)
                release_after = True
        if release_after:
            # 暂停是运行出口：在途步骤由执行器收尾，占用先释放给其他任务。
            self.occupancy.release(row["platform"], task_id)
        return result

    def takeover(self, task_id: str, expected_rev: Any) -> dict[str, Any]:
        """把助手任务原子切给用户：owner=manual、state=draining。

        同时删除调度队列项、作废尚未消费的审批并写审计。重复接管返回现状；
        其他操作已经改过修订号时返回 ``409 REV_CONFLICT``。占用不在这里释放：
        用户可能正在同一个浏览器里收尾，不能让助手立刻在另一任务上复用平台。
        """
        task_id = _text(task_id, "id", required=True)
        rev = _expected_rev(expected_rev)
        with self._transaction() as connection:
            found = self._load(connection, task_id)
            if found is None:
                raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
            row, _steps = found
            current = int(row["rev"])
            if row["owner"] == "manual" and row["state"] == "draining":
                return _snapshot(*found)
            if current != rev:
                raise _rev_conflict(row, rev)
            if row["state"] in TERMINAL_STATES:
                raise TaskError(
                    "TASK_FINISHED", "任务已结束，不能接管", status_code=409,
                    extra={"state": row["state"], "current_rev": current},
                )
            if row["owner"] != "assistant":
                raise TaskError(
                    "NOT_ASSISTANT_TASK", "只有助手任务可以接管",
                    status_code=409, extra={"owner": row["owner"]},
                )

            now = int(self._clock())
            cursor = connection.execute(
                "UPDATE tasks SET owner = 'manual', state = 'draining', "
                "rev = rev + 1, updated_at = ? "
                "WHERE id = ? AND rev = ? AND state NOT IN ('done', 'failed')",
                (now, task_id, current),
            )
            if cursor.rowcount != 1:
                raise _rev_conflict(row, rev)
            connection.execute(
                "DELETE FROM dispatch_queue WHERE task_id = ?", (task_id,)
            )
            connection.execute(
                "UPDATE approvals SET status = 'invalid' "
                "WHERE task_id = ? AND status IN ('pending', 'approved')",
                (task_id,),
            )
            connection.execute(
                "INSERT INTO audit_events("
                "at, actor, action, subject, decision, detail_json"
                ") VALUES(?, 'manual', 'task.takeover', ?, 'manual', ?)",
                (
                    now,
                    task_id,
                    json.dumps(
                        {
                            "task_id": task_id,
                            "previous_rev": current,
                            "rev": current + 1,
                            "draining": True,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            found = self._load(connection, task_id)
            assert found is not None
            return _snapshot(*found)

    def resume(self, task_id: str, expected_rev: Any) -> dict[str, Any]:
        """恢复任务；修订号不匹配报 ``409 REV_CONFLICT``。"""
        task_id = _text(task_id, "id", required=True)
        rev = _expected_rev(expected_rev)
        with self._connect() as connection:
            found = self._load(connection, task_id)
        if found is None:
            raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
        row, _steps = found
        if row["state"] != "paused":
            raise TaskError(
                "TASK_NOT_PAUSED", "只有已暂停的任务可以恢复", status_code=409,
                extra={"state": row["state"], "current_rev": int(row["rev"])},
            )
        if int(row["rev"]) != rev:
            raise _rev_conflict(row, rev)

        platform = row["platform"]
        conflict = self.occupancy.acquire(platform, task_id, "task")
        if conflict:
            raise TaskError(
                "PLATFORM_BUSY",
                f"平台 {platform} 正被任务 {conflict['task_id']} 占用",
                status_code=409,
                extra={"holder": conflict},
            )
        try:
            with self._transaction() as connection:
                found = self._load(connection, task_id)
                if found is None:
                    raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
                row, _steps = found
                if int(row["rev"]) != rev:
                    raise _rev_conflict(row, rev)
                if row["state"] != "paused":
                    raise TaskError(
                        "TASK_NOT_PAUSED", "只有已暂停的任务可以恢复",
                        status_code=409,
                        extra={"state": row["state"], "current_rev": int(row["rev"])},
                    )
                now = int(self._clock())
                cursor = connection.execute(
                    "UPDATE tasks SET state = 'running', rev = rev + 1, updated_at = ? "
                    "WHERE id = ? AND rev = ?",
                    (now, task_id, rev),
                )
                if cursor.rowcount != 1:
                    raise _rev_conflict(row, rev)
                found = self._load(connection, task_id)
                assert found is not None
                result = _snapshot(*found)
        except BaseException:
            self.occupancy.release(platform, task_id)
            raise
        return result

    def advance(self, task_id: str, expected_rev: Any | None = None) -> dict[str, Any]:
        """把当前 running 步骤记为完成并启动下一步；结束则释放占用。

        A 切片不接执行器，此方法供检查点语义与测试使用；任务不是 running
        （例如暂停标记已落盘）时拒绝推进。
        """
        task_id = _text(task_id, "id", required=True)
        rev = _expected_rev(expected_rev) if expected_rev is not None else None
        release_after = False
        with self._transaction() as connection:
            found = self._load(connection, task_id)
            if found is None:
                raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
            row, steps = found
            current = int(row["rev"])
            if rev is not None and current != rev:
                raise _rev_conflict(row, rev)
            if row["state"] != "running":
                raise TaskError(
                    "TASK_NOT_RUNNING",
                    f"任务当前为 {row['state']}，不能推进下一步",
                    status_code=409,
                    extra={"state": row["state"], "current_rev": current},
                )
            running = [item for item in steps if item["state"] == "running"]
            if len(running) != 1:
                raise TaskError(
                    "NO_RUNNING_STEP", "任务没有唯一的在途步骤", status_code=409
                )
            now = int(self._clock())
            cursor = connection.execute(
                "UPDATE task_steps SET state = 'done', updated_at = ? "
                "WHERE task_id = ? AND seq = ? AND state = 'running'",
                (now, task_id, running[0]["seq"]),
            )
            if cursor.rowcount != 1:
                raise TaskError(
                    "NO_RUNNING_STEP", "在途步骤已被其他操作修改", status_code=409
                )
            pending = next(
                (item for item in sorted(steps, key=lambda s: int(s["seq"]))
                 if item["state"] == "pending"),
                None,
            )
            if pending is not None:
                cursor = connection.execute(
                    "UPDATE task_steps SET state = 'running', attempts = attempts + 1, "
                    "updated_at = ? WHERE task_id = ? AND seq = ? AND state = 'pending'",
                    (now, task_id, pending["seq"]),
                )
                if cursor.rowcount != 1:
                    raise TaskError(
                        "NO_PENDING_STEP", "下一步骤已被其他操作修改", status_code=409
                    )
                state = "running"
            else:
                state = "done"
                release_after = True
            cursor = connection.execute(
                "UPDATE tasks SET state = ?, rev = rev + 1, updated_at = ? "
                "WHERE id = ? AND rev = ?",
                (state, now, task_id, current),
            )
            if cursor.rowcount != 1:
                raise _rev_conflict(row, current)
            found = self._load(connection, task_id)
            assert found is not None
            result = _snapshot(*found)
            platform = row["platform"]
        if release_after:
            self.occupancy.release(platform, task_id)
        return result

    def finish(self, task_id: str, state: str = "done") -> dict[str, Any]:
        """结束任务（done / failed）并释放占用；重复回执幂等。"""
        if state not in TERMINAL_STATES:
            raise TaskError("INVALID_FIELD", "state 只允许 done 或 failed")
        task_id = _text(task_id, "id", required=True)
        release_after = False
        with self._transaction() as connection:
            found = self._load(connection, task_id)
            if found is None:
                raise TaskError("NOT_FOUND", "任务不存在", status_code=404)
            row, _steps = found
            if row["state"] in TERMINAL_STATES:
                if row["state"] != state:
                    raise TaskError(
                        "TASK_FINISHED", "任务已以其他状态结束", status_code=409,
                        extra={"state": row["state"]},
                    )
                result = _snapshot(*found)
            else:
                now = int(self._clock())
                step_state = "failed" if state == "failed" else "done"
                connection.execute(
                    "UPDATE task_steps SET state = ?, updated_at = ? "
                    "WHERE task_id = ? AND state = 'running'",
                    (step_state, now, task_id),
                )
                cursor = connection.execute(
                    "UPDATE tasks SET state = ?, rev = rev + 1, updated_at = ? "
                    "WHERE id = ? AND rev = ?",
                    (state, now, task_id, int(row["rev"])),
                )
                if cursor.rowcount != 1:
                    raise _rev_conflict(row, int(row["rev"]))
                found = self._load(connection, task_id)
                assert found is not None
                result = _snapshot(*found)
                release_after = True
            platform = row["platform"]
        if release_after:
            self.occupancy.release(platform, task_id)
        return result

    # ── 内部辅助 ──────────────────────────────────────────────────────

    def _resolve_existing(
        self,
        found: tuple[sqlite3.Row, list[sqlite3.Row]],
        spec: dict[str, Any],
    ) -> dict[str, Any]:
        row, steps = found
        if not _same_input(row, steps, spec):
            raise TaskError(
                "INPUT_CHANGED",
                "任务编号已存在且输入不同",
                status_code=409,
                extra={"current_rev": int(row["rev"]), "state": row["state"]},
            )
        return _snapshot(row, steps)
