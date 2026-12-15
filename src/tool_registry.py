"""YS-18：工具注册表、一次性声明解析与受限执行。

工具是原子操作（ADR-0020 决策 14）：每项声明名称、版本、输入/输出模式、
权限、超时和处理函数。首版只注册只读的 ``goal.read`` / ``job.read``。

边界：

- **一次解析，全量拒绝**：``resolve`` 先检查整组声明；任一未注册、重复、
  写权限或跨目标，整次抛错，不执行任何合法子集，``handler`` 调用数为 0。
- **权限取交集**：用户/任务/工作流的允许集写在 :class:`TaskScope`，
  工具声明写权限也只在 ``allow_write`` 时才放行；方法正文不能提权。
- **超时丢弃迟到结果**：处理函数在守护线程里执行，超时后结果不再取用。
- **异常不泄露内部路径**：处理函数抛出的原始异常只保留类型名，不把
  ``str(exc)`` 透给调用方；``ToolError`` 这类带稳定错误码的例外原样上抛。

本模块不读写数据库；默认处理函数复用 ``GoalService`` / ``LibraryService``。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

READ = "read"
WRITE = "write"
_PERMISSIONS = (READ, WRITE)


class ToolError(Exception):
    """带稳定错误码的工具失败。API 层按 ``code`` 分支，不解析文案。"""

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


@dataclass(frozen=True)
class ToolSpec:
    """一个工具的完整声明；``handler`` 只接收已通过输入校验的对象。"""

    name: str
    version: int
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    permission: str
    timeout: float
    handler: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class ToolDeclaration:
    """调用方声明的工具与版本；``goal_id`` 用于跨目标越权检查。"""

    name: str
    version: int
    goal_id: str | None = None


@dataclass(frozen=True)
class TaskScope:
    """一次调用实际获得的权限，取用户授权、任务范围和工作流允许集的交集。

    ``allowed_tools`` 为 ``None`` 表示不额外限制（仅限已注册的只读工具）；
    空集合表示什么都不允许。``goal_id`` 是本次任务的当前目标，声明的
    ``goal_id`` 与它不一致即跨目标越权。
    """

    allowed_tools: frozenset[tuple[str, int]] | None = None
    allow_write: bool = False
    goal_id: str | None = None


def _check_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "null":
        return value is None
    if expected == "any":
        return True
    # 未识别的类型关键字不冒充校验通过以外的东西：按失败处理。
    return False


def _validate(
    schema: Mapping[str, Any] | None,
    value: Any,
    *,
    code: str,
    label: str,
    tool: str,
) -> None:
    """最小 JSON Schema 子集：type / required / properties / additionalProperties。"""
    if not isinstance(schema, Mapping):
        return
    expected = schema.get("type")
    if isinstance(expected, str) and not _check_type(value, expected):
        raise ToolError(
            code,
            f"{label} 类型必须是 {expected}",
            extra={"tool": tool, "path": f"/{label}"},
        )
    if not isinstance(value, dict):
        return

    required = schema.get("required") or ()
    if isinstance(required, (list, tuple)):
        for key in required:
            if isinstance(key, str) and key not in value:
                raise ToolError(
                    code,
                    f"{label} 缺少必填字段 {key}",
                    extra={"tool": tool, "path": f"/{label}/{key}"},
                )

    properties = schema.get("properties") or {}
    if not isinstance(properties, Mapping):
        properties = {}
    for key, item in value.items():
        child = properties.get(key)
        if child is None:
            if schema.get("additionalProperties") is False:
                raise ToolError(
                    code,
                    f"{label} 不接受额外字段 {key}",
                    extra={"tool": tool, "path": f"/{label}/{key}"},
                )
            continue
        _validate(
            child,
            item,
            code=code,
            label=f"{label}.{key}",
            tool=tool,
        )


_MISSING = object()


def _run_with_timeout(
    handler: Callable[[dict[str, Any]], Any],
    payload: dict[str, Any],
    timeout: float,
    *,
    tool: str,
) -> Any:
    """守护线程执行处理函数；超时后抛 ``TOOL_TIMEOUT``，迟到结果被丢弃。"""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = handler(payload)
        except BaseException as exc:  # noqa: BLE001 - 统一转成稳定错误码
            box["error"] = exc

    thread = threading.Thread(
        target=target,
        name=f"tool-{tool}",
        daemon=True,
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise ToolError(
            "TOOL_TIMEOUT",
            f"工具 {tool} 执行超时",
            status_code=504,
            extra={"tool": tool, "timeout": timeout},
        )
    if "error" in box:
        exc = box["error"]
        if isinstance(exc, ToolError):
            raise exc
        # 只保留类型名：异常文本可能带本机路径或内部实现细节。
        raise ToolError(
            "TOOL_FAILED",
            f"工具 {tool} 执行失败（{type(exc).__name__}）",
            status_code=500,
            extra={"tool": tool},
        ) from exc
    if "value" not in box:
        raise ToolError(
            "TOOL_FAILED",
            f"工具 {tool} 没有返回结果",
            status_code=500,
            extra={"tool": tool},
        )
    return box["value"]


@dataclass(frozen=True)
class ResolvedTool:
    """已通过全量解析的工具；``invoke`` 前后分别校验输入与输出。"""

    spec: ToolSpec

    def invoke(self, payload: dict[str, Any]) -> Any:
        if not isinstance(payload, dict):
            raise ToolError(
                "INVALID_TOOL_INPUT",
                "工具输入必须是对象",
                extra={"tool": self.spec.name, "path": "/"},
            )
        _validate(
            self.spec.input_schema,
            payload,
            code="INVALID_TOOL_INPUT",
            label="input",
            tool=self.spec.name,
        )
        result = _run_with_timeout(
            self.spec.handler,
            payload,
            float(self.spec.timeout),
            tool=self.spec.name,
        )
        _validate(
            self.spec.output_schema,
            result,
            code="INVALID_TOOL_OUTPUT",
            label="output",
            tool=self.spec.name,
        )
        return result


def _declaration(raw: ToolDeclaration | Mapping[str, Any]) -> ToolDeclaration:
    if isinstance(raw, ToolDeclaration):
        return raw
    if not isinstance(raw, Mapping):
        raise ToolError("INVALID_DECLARATION", "工具声明必须是对象")
    name = raw.get("name")
    version = raw.get("version")
    goal_id = raw.get("goalId", raw.get("goal_id"))
    if not isinstance(name, str) or not name.strip():
        raise ToolError("INVALID_DECLARATION", "工具声明缺少 name")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
    ):
        raise ToolError(
            "INVALID_DECLARATION",
            f"工具 {name} 的 version 必须是 >= 1 的整数",
        )
    if goal_id is not None and (
        not isinstance(goal_id, str) or not goal_id.strip()
    ):
        raise ToolError(
            "INVALID_DECLARATION",
            f"工具 {name} 的 goalId 必须是非空字符串",
        )
    return ToolDeclaration(
        name=name.strip(),
        version=version,
        goal_id=goal_id.strip() if isinstance(goal_id, str) else None,
    )


def _key(name: str, version: int) -> tuple[str, int]:
    return (name, version)


def _pair(key: tuple[str, int]) -> dict[str, Any]:
    return {"name": key[0], "version": key[1]}


class ToolRegistry:
    """程序内固定注册表；实例可按测试需要单独构造。

    同名同版本重复注册时该项整体不可用（``DUPLICATE_TOOL``），后到的声明
    不覆盖先到的声明；其他工具不受影响。
    """

    def __init__(self) -> None:
        self._specs: dict[tuple[str, int], ToolSpec] = {}
        self._duplicates: set[tuple[str, int]] = set()

    # ── 注册 ──────────────────────────────────────────────────────

    def register(self, spec: ToolSpec) -> None:
        if not isinstance(spec, ToolSpec):
            raise TypeError("register 只接受 ToolSpec")
        if not isinstance(spec.name, str) or not spec.name.strip():
            raise ValueError("ToolSpec.name 必须是非空字符串")
        if (
            not isinstance(spec.version, int)
            or isinstance(spec.version, bool)
            or spec.version < 1
        ):
            raise ValueError("ToolSpec.version 必须是 >= 1 的整数")
        key = _key(spec.name.strip(), spec.version)
        if key in self._specs or key in self._duplicates:
            # 重复声明使该项不可用，且绝不覆盖已有处理函数。
            self._duplicates.add(key)
            self._specs.pop(key, None)
            return
        self._specs[key] = spec

    def get(self, name: str, version: int) -> ToolSpec | None:
        """返回已注册的工具声明；重复或未知都返回 ``None``。"""
        key = _key(name, version)
        if key in self._duplicates:
            return None
        return self._specs.get(key)

    def registered(self) -> list[dict[str, Any]]:
        keys = sorted(key for key in self._specs if key not in self._duplicates)
        return [_pair(key) for key in keys]

    def duplicate_keys(self) -> list[dict[str, Any]]:
        return [_pair(key) for key in sorted(self._duplicates)]

    # ── 解析 ──────────────────────────────────────────────────────

    def resolve(
        self,
        declarations: Iterable[ToolDeclaration | Mapping[str, Any]],
        task_scope: TaskScope | None = None,
    ) -> list[ResolvedTool]:
        """一次性解析整组声明；任一不合法就整次拒绝，不返回部分结果。"""
        if task_scope is None:
            task_scope = TaskScope()
        if not isinstance(task_scope, TaskScope):
            raise ToolError("INVALID_SCOPE", "task_scope 必须是 TaskScope")

        parsed: list[ToolDeclaration] = []
        seen: set[tuple[str, int]] = set()
        for raw in declarations:
            declaration = _declaration(raw)
            key = _key(declaration.name, declaration.version)
            if key in seen:
                raise ToolError(
                    "DUPLICATE_TOOL",
                    f"工具 {declaration.name}@{declaration.version} 在本次声明中重复",
                    status_code=409,
                    extra={"tool": declaration.name, "version": declaration.version},
                )
            seen.add(key)
            parsed.append(declaration)

        resolved: list[ResolvedTool] = []
        for declaration in parsed:
            key = _key(declaration.name, declaration.version)
            if key in self._duplicates:
                raise ToolError(
                    "DUPLICATE_TOOL",
                    f"工具 {declaration.name}@{declaration.version} 注册重复，不可用",
                    status_code=409,
                    extra={"tool": declaration.name, "version": declaration.version},
                )
            spec = self._specs.get(key)
            if spec is None:
                raise ToolError(
                    "UNKNOWN_TOOL",
                    f"未注册的工具 {declaration.name}@{declaration.version}",
                    extra={
                        "tool": declaration.name,
                        "version": declaration.version,
                    },
                )
            if spec.permission not in _PERMISSIONS:
                raise ToolError(
                    "TOOL_INVALID",
                    f"工具 {spec.name} 的权限声明无效",
                    status_code=500,
                    extra={"tool": spec.name, "permission": spec.permission},
                )
            if spec.permission == WRITE and not task_scope.allow_write:
                raise ToolError(
                    "SCOPE_DENIED",
                    f"任务未授权写工具 {spec.name}",
                    status_code=403,
                    extra={"tool": spec.name, "reason": "write_permission"},
                )
            if (
                task_scope.allowed_tools is not None
                and key not in task_scope.allowed_tools
            ):
                raise ToolError(
                    "SCOPE_DENIED",
                    f"任务允许集不包含工具 {spec.name}@{spec.version}",
                    status_code=403,
                    extra={"tool": spec.name, "reason": "not_in_task_scope"},
                )
            if (
                declaration.goal_id is not None
                and task_scope.goal_id is not None
                and declaration.goal_id != task_scope.goal_id
            ):
                raise ToolError(
                    "SCOPE_DENIED",
                    f"工具 {spec.name} 不能跨目标读取",
                    status_code=403,
                    extra={
                        "tool": spec.name,
                        "reason": "cross_goal",
                        "goal_id": declaration.goal_id,
                    },
                )
            resolved.append(ResolvedTool(spec))
        return resolved


# ── 首版固定注册的两个只读工具 ──────────────────────────────────────


def _read_goal(payload: dict[str, Any]) -> dict[str, Any]:
    from src.goal_service import GoalService

    goal = GoalService().get(payload["goal_id"])
    if goal is None:
        raise ToolError("NOT_FOUND", "目标不存在", status_code=404)
    return goal


def _read_job(payload: dict[str, Any]) -> dict[str, Any]:
    from src.library_service import LibraryError, LibraryService

    try:
        return LibraryService().detail(payload["job_id"])
    except LibraryError as exc:
        raise ToolError(
            exc.code,
            exc.message,
            status_code=exc.status_code,
            extra=exc.extra,
        ) from exc


_GOAL_INPUT = {
    "type": "object",
    "required": ["goal_id"],
    "properties": {"goal_id": {"type": "string"}},
    "additionalProperties": False,
}
_GOAL_OUTPUT = {
    "type": "object",
    "required": ["id", "version", "status"],
    "properties": {
        "id": {"type": "string"},
        "version": {"type": "integer"},
        "status": {"type": "string"},
    },
    "additionalProperties": True,
}
_JOB_INPUT = {
    "type": "object",
    "required": ["job_id"],
    "properties": {"job_id": {"type": "string"}},
    "additionalProperties": False,
}
_JOB_OUTPUT = {
    "type": "object",
    "required": ["job_id", "platform", "title"],
    "properties": {
        "job_id": {"type": "string"},
        "platform": {"type": "string"},
        "title": {"type": "string"},
    },
    "additionalProperties": True,
}


def default_registry() -> ToolRegistry:
    """程序启动时固定注册首版只读工具；每次调用返回独立实例。"""
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="goal.read",
            version=1,
            input_schema=_GOAL_INPUT,
            output_schema=_GOAL_OUTPUT,
            permission=READ,
            timeout=5.0,
            handler=_read_goal,
        )
    )
    registry.register(
        ToolSpec(
            name="job.read",
            version=1,
            input_schema=_JOB_INPUT,
            output_schema=_JOB_OUTPUT,
            permission=READ,
            timeout=5.0,
            handler=_read_job,
        )
    )
    return registry
