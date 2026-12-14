"""审批服务：外部动作申请、人工决定、一次性消费与全局暂停（YS-12 A 切片）。

外部动作（例如发邮件）必须先 ``request`` 生成摘要，由可信用户入口 ``decide``，
执行器只能在未过期、未消费且全局未暂停时 ``consume`` 一次。助手可以申请，
不能批准、不能解除暂停。所有申请/决定/暂停/消费都写 ``audit_events``，
审计只记摘要与状态，不存收件人、正文或附件内容。

表结构由 ``src/storage/migrations/0005_approvals.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与校验。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src import app_paths
from src.storage.workspace_store import BUSY_TIMEOUT_MS, DB_FILENAME, WorkspaceStore

ACTORS = ("manual", "assistant")
APPROVAL_TTL_SECONDS = 15 * 60
CONTROL_SCOPE = "global"

# 规范化 JSON 的顶层固定字段序；未列出的键排在后面并按名称升序。
# 嵌套对象同样按名称升序，数组保持原顺序（收件人与附件顺序有语义）。
CANONICAL_FIELD_ORDER = (
    "kind",
    "action",
    "op",
    "task_id",
    "seq",
    "draft_rev",
    "platform",
    "account",
    "target",
    "to",
    "cc",
    "bcc",
    "subject",
    "body",
    "attachments",
    "steps",
    "args",
)


class ApprovalError(Exception):
    """带稳定错误码的审批失败。API 层按 ``code`` 分支，不解析文案。"""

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
            raise ApprovalError("INVALID_FIELD", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        raise ApprovalError("INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise ApprovalError("INVALID_FIELD", f"{field} 不能为空")
        return None
    return text


def _integer(value: Any, field: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ApprovalError("INVALID_FIELD", f"{field} 必须是 >= {minimum} 的整数")
    return value


def _actor(value: Any) -> str:
    actor = _text(value, "actor") or "manual"
    if actor not in ACTORS:
        raise ApprovalError("INVALID_FIELD", "actor 只允许 manual 或 assistant")
    return actor


def _canonical(value: Any) -> Any:
    """递归收敛为确定顺序的结构；非法类型直接拒绝，不交给 json 猜。"""
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ApprovalError("INVALID_FIELD", "op 的键必须是字符串")
        ordered: dict[str, Any] = {}
        for key in CANONICAL_FIELD_ORDER:
            if key in value:
                ordered[key] = _canonical(value[key])
        for key in sorted(key for key in value if key not in CANONICAL_FIELD_ORDER):
            ordered[key] = _canonical(value[key])
        return ordered
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ApprovalError("INVALID_FIELD", f"op 含不支持的类型: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """固定字段序的 UTF-8 JSON 文本；相同内容的不同键序得到相同结果。"""
    try:
        return json.dumps(
            _canonical(value),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ApprovalError("INVALID_FIELD", f"op 不是合法 JSON: {exc}") from exc


def approval_digest(op: Any) -> str:
    """动作内容的 SHA-256；覆盖收件人、正文与附件摘要，不允许只比路径。"""
    return hashlib.sha256(canonical_json(op).encode("utf-8")).hexdigest()


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "seq": int(row["seq"]),
        "draft_rev": int(row["draft_rev"]),
        "digest": row["digest"],
        "status": row["status"],
        "expires_at": int(row["expires_at"]),
        "decided_at": (
            int(row["decided_at"]) if row["decided_at"] is not None else None
        ),
        "decided_by": row["decided_by"],
        "consumed_at": (
            int(row["consumed_at"]) if row["consumed_at"] is not None else None
        ),
        "created_at": int(row["created_at"]),
    }


class ApprovalService:
    """审批与全局暂停的唯一读写入口；实例可按需新建，数据只在工作台库。

    ``clock`` 可注入假时钟，所有时间都是 UTC 整数秒。
    """

    def __init__(self, *, clock: Callable[[], int] | None = None) -> None:
        self._clock = clock if clock is not None else (lambda: int(time.time()))
        self._ready_path: str | None = None

    # ── 存储管线（与 task_service 同口径，不共用实现以免跨工单耦合）──────

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        path = self._db_path()
        if self._ready_path == path:
            return
        result = WorkspaceStore().prepare()
        if result.get("state") not in ("ready", "restored"):
            raise ApprovalError(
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
                raise ApprovalError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            try:
                yield connection
            except ApprovalError:
                raise
            except sqlite3.Error as exc:
                raise ApprovalError(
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
                raise ApprovalError(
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
                    raise ApprovalError(
                        "DB_ERROR", f"提交失败: {exc}", status_code=500
                    ) from exc

    def _audit(
        self,
        connection: sqlite3.Connection,
        *,
        actor: str,
        action: str,
        subject: str | None,
        decision: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """同一事务内追加审计；detail 只允许摘要类字段，调用方负责不传原文。"""
        connection.execute(
            "INSERT INTO audit_events(at, actor, action, subject, decision, detail_json) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (
                int(self._clock()),
                actor,
                action,
                subject,
                decision,
                json.dumps(detail or {}, ensure_ascii=False, separators=(",", ":")),
            ),
        )

    @staticmethod
    def _load(connection: sqlite3.Connection, approval_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if row is None:
            raise ApprovalError("NOT_FOUND", "审批记录不存在", status_code=404)
        return row

    @staticmethod
    def _paused(connection: sqlite3.Connection) -> bool:
        """缺控制行按暂停处理：失败关闭，绝不默认放行。"""
        row = connection.execute(
            "SELECT paused FROM dispatch_control WHERE scope = ?", (CONTROL_SCOPE,)
        ).fetchone()
        if row is None:
            return True
        return int(row["paused"]) == 1

    # ── 对外操作 ──────────────────────────────────────────────────────

    def request(
        self, body: dict[str, Any], *, actor: str = "manual"
    ) -> dict[str, Any]:
        """申请审批；同一任务步骤内容变更时旧待审/已批记录立即作废。"""
        if not isinstance(body, dict):
            raise ApprovalError("INVALID_REQUEST", "请求体必须是对象")
        actor = _actor(actor)
        task_id = _text(body.get("task_id"), "task_id", required=True)
        seq = _integer(body.get("seq"), "seq", minimum=1)
        draft_rev = _integer(body.get("draft_rev"), "draft_rev", minimum=0)
        op = body.get("op")
        if not isinstance(op, dict) or not op:
            raise ApprovalError("INVALID_FIELD", "op 必须是非空对象")
        canonical = canonical_json(op)
        digest = approval_digest(op)

        with self._transaction() as connection:
            step = connection.execute(
                "SELECT 1 FROM task_steps WHERE task_id = ? AND seq = ?",
                (task_id, seq),
            ).fetchone()
            if step is None:
                raise ApprovalError(
                    "NOT_FOUND", "任务步骤不存在", status_code=404,
                    extra={"task_id": task_id, "seq": seq},
                )

            now = int(self._clock())
            live = connection.execute(
                "SELECT * FROM approvals WHERE task_id = ? AND seq = ? "
                "AND status IN ('pending', 'approved')",
                (task_id, seq),
            ).fetchone()
            if live is not None:
                same = (
                    live["digest"] == digest
                    and int(live["draft_rev"]) == draft_rev
                    and live["status"] == "pending"
                )
                if same and int(live["expires_at"]) > now:
                    return _public(live)
                connection.execute(
                    "UPDATE approvals SET status = 'invalid' WHERE id = ? "
                    "AND status IN ('pending', 'approved')",
                    (live["id"],),
                )
                self._audit(
                    connection,
                    actor="system",
                    action="approval.invalidated",
                    subject=live["id"],
                    decision="invalid",
                    detail={
                        "task_id": task_id,
                        "seq": seq,
                        "previous_digest": live["digest"],
                        "digest": digest,
                        "draft_rev": draft_rev,
                    },
                )

            approval_id = "a" + uuid.uuid4().hex[:16]
            expires_at = now + APPROVAL_TTL_SECONDS
            connection.execute(
                "INSERT INTO approvals("
                "id, task_id, seq, draft_rev, op_json, digest, status, "
                "expires_at, decided_at, decided_by, consumed_at, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, NULL, ?)",
                (
                    approval_id,
                    task_id,
                    seq,
                    draft_rev,
                    canonical,
                    digest,
                    expires_at,
                    now,
                ),
            )
            self._audit(
                connection,
                actor=actor,
                action="approval.requested",
                subject=approval_id,
                decision="pending",
                detail={
                    "task_id": task_id,
                    "seq": seq,
                    "draft_rev": draft_rev,
                    "digest": digest,
                    "expires_at": expires_at,
                },
            )
            row = self._load(connection, approval_id)
            return _public(row)

    def list(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """按任务列出审批记录；供待确认列表与审计核对。"""
        with self._connect() as connection:
            if task_id is None:
                rows = connection.execute(
                    "SELECT * FROM approvals ORDER BY created_at DESC, id"
                ).fetchall()
            else:
                task_id = _text(task_id, "task_id", required=True)
                rows = connection.execute(
                    "SELECT * FROM approvals WHERE task_id = ? "
                    "ORDER BY created_at DESC, id",
                    (task_id,),
                ).fetchall()
        return [_public(row) for row in rows]

    def decide(
        self,
        approval_id: str,
        body: dict[str, Any],
        *,
        actor: str = "manual",
    ) -> dict[str, Any]:
        """人工决定；助手调用直接 403，且不改变审批状态。"""
        approval_id = _text(approval_id, "id", required=True)
        if not isinstance(body, dict):
            raise ApprovalError("INVALID_REQUEST", "请求体必须是对象")
        actor = _actor(actor)
        decision = _text(body.get("decision"), "decision", required=True)
        if decision not in ("approve", "reject"):
            raise ApprovalError("INVALID_FIELD", "decision 只允许 approve 或 reject")
        draft_rev = _integer(body.get("draft_rev"), "draft_rev", minimum=0)
        supplied_digest = _text(body.get("digest"), "digest")

        if actor != "manual":
            with self._transaction() as connection:
                self._audit(
                    connection,
                    actor=actor,
                    action="approval.decide_denied",
                    subject=approval_id,
                    decision="forbidden",
                    detail={"reason": "ASSISTANT_CANNOT_DECIDE"},
                )
            raise ApprovalError(
                "FORBIDDEN", "助手不能批准或拒绝审批", status_code=403
            )

        with self._transaction() as connection:
            row = self._load(connection, approval_id)
            now = int(self._clock())
            if row["status"] == "pending" and now >= int(row["expires_at"]):
                connection.execute(
                    "UPDATE approvals SET status = 'expired' WHERE id = ? "
                    "AND status = 'pending'",
                    (approval_id,),
                )
                self._audit(
                    connection,
                    actor="system",
                    action="approval.expired",
                    subject=approval_id,
                    decision="expired",
                    detail={
                        "task_id": row["task_id"],
                        "seq": int(row["seq"]),
                        "draft_rev": int(row["draft_rev"]),
                        "digest": row["digest"],
                    },
                )
                # 先让事务提交过期标记，再在事务外报 410；否则异常会回滚标记。
                expired = True
            else:
                expired = False
                if row["status"] == "expired":
                    raise ApprovalError(
                        "EXPIRED", "审批已过期，请重新预览", status_code=410
                    )
                if row["status"] != "pending":
                    raise ApprovalError(
                        "ALREADY_DECIDED", "审批已处理", status_code=409,
                        extra={"status": row["status"]},
                    )
                if int(row["draft_rev"]) != draft_rev:
                    raise ApprovalError(
                        "DRAFT_CHANGED", "草稿已修改，请重新预览", status_code=409,
                        extra={"current_draft_rev": int(row["draft_rev"])},
                    )
                recomputed = approval_digest(json.loads(row["op_json"]))
                if recomputed != row["digest"] or (
                    supplied_digest is not None and supplied_digest != row["digest"]
                ):
                    raise ApprovalError(
                        "DIGEST_CHANGED", "审批内容摘要不一致，请重新预览",
                        status_code=409,
                    )
                status = "approved" if decision == "approve" else "rejected"
                cursor = connection.execute(
                    "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, now, actor, approval_id),
                )
                if cursor.rowcount != 1:
                    raise ApprovalError(
                        "ALREADY_DECIDED", "审批已处理", status_code=409
                    )
                self._audit(
                    connection,
                    actor=actor,
                    action=f"approval.{status}",
                    subject=approval_id,
                    decision=status,
                    detail={
                        "task_id": row["task_id"],
                        "seq": int(row["seq"]),
                        "draft_rev": int(row["draft_rev"]),
                        "digest": row["digest"],
                    },
                )
                result = _public(self._load(connection, approval_id))
        if expired:
            raise ApprovalError(
                "EXPIRED", "审批已过期，请重新预览", status_code=410
            )
        return result

    def consume(
        self,
        approval_id: str,
        body: dict[str, Any],
        *,
        actor: str = "executor",
    ) -> dict[str, Any]:
        """执行前消费审批；条件更新必须恰好命中一行，重复消费至多一次成功。"""
        approval_id = _text(approval_id, "id", required=True)
        if not isinstance(body, dict):
            raise ApprovalError("INVALID_REQUEST", "请求体必须是对象")
        digest = _text(body.get("digest"), "digest", required=True)
        draft_rev = _integer(body.get("draft_rev"), "draft_rev", minimum=0)

        with self._transaction() as connection:
            row = self._load(connection, approval_id)
            now = int(self._clock())
            expired = False
            if row["status"] in ("pending", "approved") \
                    and now >= int(row["expires_at"]):
                connection.execute(
                    "UPDATE approvals SET status = 'expired' WHERE id = ? "
                    "AND status IN ('pending', 'approved')",
                    (approval_id,),
                )
                self._audit(
                    connection,
                    actor="system",
                    action="approval.expired",
                    subject=approval_id,
                    decision="expired",
                    detail={
                        "task_id": row["task_id"],
                        "seq": int(row["seq"]),
                        "draft_rev": int(row["draft_rev"]),
                        "digest": row["digest"],
                    },
                )
                expired = True
            elif row["status"] == "expired":
                expired = True
            else:
                if digest != row["digest"]:
                    raise ApprovalError(
                        "DIGEST_CHANGED", "审批内容摘要不一致，拒绝执行",
                        status_code=409,
                    )
                if int(row["draft_rev"]) != draft_rev:
                    raise ApprovalError(
                        "DRAFT_CHANGED", "草稿已修改，请重新预览", status_code=409,
                        extra={"current_draft_rev": int(row["draft_rev"])},
                    )
                if row["status"] == "consumed":
                    raise ApprovalError(
                        "ALREADY_CONSUMED", "审批已消费", status_code=409,
                        extra={"consumed_at": int(row["consumed_at"])},
                    )
                if row["status"] != "approved":
                    raise ApprovalError(
                        "NOT_APPROVED", "审批未批准，拒绝执行", status_code=409,
                        extra={"status": row["status"]},
                    )
                if self._paused(connection):
                    raise ApprovalError(
                        "PAUSED", "已全部暂停，暂不执行外部动作", status_code=409
                    )

                cursor = connection.execute(
                    "UPDATE approvals SET status = 'consumed', consumed_at = ? "
                    "WHERE id = ? AND status = 'approved' AND digest = ? "
                    "AND draft_rev = ? AND expires_at > ? "
                    "AND EXISTS (SELECT 1 FROM dispatch_control "
                    "            WHERE scope = ? AND paused = 0)",
                    (now, approval_id, digest, draft_rev, now, CONTROL_SCOPE),
                )
                if cursor.rowcount != 1:
                    # 预检查到更新之间被并发改变：按当前事实返回，不假装成功。
                    current = self._load(connection, approval_id)
                    if current["status"] == "consumed":
                        raise ApprovalError(
                            "ALREADY_CONSUMED", "审批已消费", status_code=409
                        )
                    if self._paused(connection):
                        raise ApprovalError(
                            "PAUSED", "已全部暂停，暂不执行外部动作", status_code=409
                        )
                    raise ApprovalError(
                        "CONFLICT", "审批状态已变化，请刷新后重试", status_code=409,
                        extra={"status": current["status"]},
                    )
                self._audit(
                    connection,
                    actor=actor,
                    action="approval.consumed",
                    subject=approval_id,
                    decision="consumed",
                    detail={
                        "task_id": row["task_id"],
                        "seq": int(row["seq"]),
                        "draft_rev": int(row["draft_rev"]),
                        "digest": row["digest"],
                    },
                )
                result = _public(self._load(connection, approval_id))
        if expired:
            raise ApprovalError(
                "EXPIRED", "审批已过期，请重新预览", status_code=410
            )
        return result

    # ── 全局暂停 ──────────────────────────────────────────────────────

    def paused(self) -> bool:
        with self._connect() as connection:
            return self._paused(connection)

    def pause_all(self, *, actor: str = "manual") -> dict[str, Any]:
        """置全局暂停；写入成功后才返回，重启后仍生效。"""
        actor = _actor(actor)
        with self._transaction() as connection:
            now = int(self._clock())
            cursor = connection.execute(
                "UPDATE dispatch_control SET paused = 1, updated_at = ? "
                "WHERE scope = ?",
                (now, CONTROL_SCOPE),
            )
            if cursor.rowcount == 0:
                connection.execute(
                    "INSERT INTO dispatch_control(scope, paused, updated_at) "
                    "VALUES(?, 1, ?)",
                    (CONTROL_SCOPE, now),
                )
            self._audit(
                connection,
                actor=actor,
                action="control.pause_all",
                subject=CONTROL_SCOPE,
                decision="paused",
                detail={"paused": 1},
            )
        return {"paused": True}

    def resume_all(self, *, actor: str = "manual") -> dict[str, Any]:
        """解除全局暂停；助手不能解除。"""
        actor = _actor(actor)
        if actor != "manual":
            with self._transaction() as connection:
                self._audit(
                    connection,
                    actor=actor,
                    action="control.resume_denied",
                    subject=CONTROL_SCOPE,
                    decision="forbidden",
                    detail={"reason": "ASSISTANT_CANNOT_RESUME"},
                )
            raise ApprovalError(
                "FORBIDDEN", "助手不能解除全部暂停", status_code=403
            )
        with self._transaction() as connection:
            now = int(self._clock())
            cursor = connection.execute(
                "UPDATE dispatch_control SET paused = 0, updated_at = ? "
                "WHERE scope = ?",
                (now, CONTROL_SCOPE),
            )
            if cursor.rowcount == 0:
                raise ApprovalError(
                    "CONTROL_MISSING", "暂停控制行缺失，拒绝放行", status_code=503
                )
            self._audit(
                connection,
                actor=actor,
                action="control.resume_all",
                subject=CONTROL_SCOPE,
                decision="running",
                detail={"paused": 0},
            )
        return {"paused": False}
