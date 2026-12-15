"""YS-25：自然语言检索解析与目标创建请求去重。

解析只把用户输入转换成可编辑的检索条件预览，不启动检索、不创建或修改目标。
预览只存在当前进程内并带 TTL，不保存原话。模型调用统一经过
``ModelGateway.invoke(capability="parse")``，不向模型发送简历。
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable

from src.goal_service import GoalError, GoalService
from src.model_gateway import GatewayError, ModelGateway

CAPABILITY = "parse"
PROMPT_VERSION = "ys25-parse-v1"
MANUAL_FALLBACK = "MANUAL_FALLBACK"

DEFAULT_PREVIEW_TTL_SECONDS = 300.0
DEFAULT_PARSE_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_PREVIEWS = 256
MAX_TEXT_LENGTH = 2000
MAX_QUERY_LENGTH = 200
MAX_CITY_LENGTH = 80
MAX_LIST_ITEMS = 30
MAX_LIST_ITEM_LENGTH = 80
MAX_MONTHLY_CNY = 1_000_000
MAX_MAX_OUTPUT = 800
MAX_REMEMBERED_GOAL_REQUESTS = 1024

_CONDITION_FIELDS = (
    "query",
    "city",
    "min_monthly_cny",
    "exclusions",
    "unresolved",
)
_CONDITION_FIELD_SET = set(_CONDITION_FIELDS)

_PARSE_INSTRUCTION = """你是岗位检索条件解析器。只做解析，不搜索、不保存、不索取用户资料。
只返回 JSON，字段白名单严格为：
query（字符串）、city（字符串）、min_monthly_cny（正整数或 null）、
exclusions（字符串数组）、unresolved（字符串数组）。
min_monthly_cny 只表示明确的税前月薪下限，单位为人民币元；薪资周期或单位不明确时
不要猜，填 null 并把 min_monthly_cny 写进 unresolved。不要返回任何其他字段。"""

_SALARY_PERIOD_RE = re.compile(
    r"(月薪|每月|/月|月入|一个月|年薪|每年|/年|年包)"
)
_SALARY_UNIT_RE = re.compile(r"(元|块|千|万|[kKwW])")
_STANDALONE_RANGE_RE = re.compile(
    r"^\s*(?:至少|不少于|最低)?\s*\d+(?:\.\d+)?\s*"
    r"(?:以上|以下|以内|起)\s*$"
)
_SALARY_CONTEXT_RANGE_RE = re.compile(
    r"(?:月薪|年薪|薪资|工资|收入|待遇|薪)[^，。；;\n]{0,12}"
    r"\d+(?:\.\d+)?\s*(?:以上|以下|以内|起)"
)


class ParseError(Exception):
    """带稳定错误码的解析失败；API 层按 ``code`` 分支。"""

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


def _trace(event: str, message: str, data: dict[str, Any] | None = None) -> None:
    """记录解析失败；追踪不可用时不改变业务结果。"""
    try:
        from server.tracer import tracer

        tracer.entry(f"nl_parse.{event}", message, data or {}, scope="nl-parse")
    except Exception:  # noqa: BLE001 - 追踪失败不能改变解析结论
        pass


def _empty_conditions() -> dict[str, Any]:
    return {
        "query": "",
        "city": "",
        "min_monthly_cny": None,
        "exclusions": [],
        "unresolved": [],
    }


def _manual_fallback(reason: str) -> dict[str, Any]:
    """模型不可用或超时时退回手填；不回传原话，也不生成预览。"""
    return {
        "status": "manual_fallback",
        "fallback": True,
        "code": MANUAL_FALLBACK,
        "reason": reason,
        "preview_id": None,
        "expires_at": None,
        **_empty_conditions(),
    }


def _clean_text(value: Any, field: str, maximum: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ParseError(
            "INVALID_OUTPUT", f"模型返回的 {field} 必须是字符串", status_code=502
        )
    text = " ".join(value.split())
    if len(text) > maximum:
        raise ParseError(
            "INVALID_OUTPUT", f"模型返回的 {field} 过长", status_code=502
        )
    return text


def _clean_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ParseError(
            "INVALID_OUTPUT", f"模型返回的 {field} 必须是字符串数组", status_code=502
        )
    if len(value) > MAX_LIST_ITEMS:
        raise ParseError(
            "INVALID_OUTPUT", f"模型返回的 {field} 项数过多", status_code=502
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ParseError(
                "INVALID_OUTPUT",
                f"模型返回的 {field} 必须是字符串数组",
                status_code=502,
            )
        text = " ".join(item.split())
        if not text:
            continue
        if len(text) > MAX_LIST_ITEM_LENGTH:
            raise ParseError(
                "INVALID_OUTPUT", f"模型返回的 {field} 项过长", status_code=502
            )
        if text not in result:
            result.append(text)
    return result


def _clean_amount(value: Any) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ParseError(
            "INVALID_AMOUNT", "min_monthly_cny 必须是整数或 null", status_code=502
        )
    if value <= 0 or value > MAX_MONTHLY_CNY:
        raise ParseError(
            "INVALID_AMOUNT",
            f"min_monthly_cny 必须在 1 到 {MAX_MONTHLY_CNY} 之间",
            status_code=502,
        )
    return value


def _salary_period_unclear(text: str, proposed_amount: int | None) -> bool:
    """没有明确周期（月/年）时，金额不能直接当作月薪。"""
    if not _SALARY_PERIOD_RE.search(text):
        if _STANDALONE_RANGE_RE.match(text) or _SALARY_CONTEXT_RANGE_RE.search(text):
            return True
        return proposed_amount is not None
    if proposed_amount is None or _SALARY_UNIT_RE.search(text):
        return False
    numbers = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", text)]
    return not numbers or max(numbers) < 1000


def validate_parse_output(text: str, raw: Any) -> dict[str, Any]:
    """按白名单与范围校验模型输出；非法字段整份拒绝，不做静默拼接。"""
    if isinstance(raw, str):
        candidate = raw.strip()
        if candidate.startswith("```"):
            lines = candidate.splitlines()
            if len(lines) >= 3 and lines[-1].strip() == "```":
                candidate = "\n".join(lines[1:-1]).strip()
        try:
            raw = json.loads(candidate)
        except ValueError as exc:
            raise ParseError(
                "INVALID_OUTPUT", f"模型返回的不是合法 JSON: {exc}", status_code=502
            ) from exc
    if not isinstance(raw, dict):
        raise ParseError(
            "INVALID_OUTPUT", "模型返回必须是 JSON 对象", status_code=502
        )

    unknown = sorted(set(raw) - _CONDITION_FIELD_SET)
    if unknown:
        raise ParseError(
            "INVALID_OUTPUT",
            f"模型返回包含白名单外字段: {', '.join(unknown)}",
            status_code=502,
        )

    conditions = {
        "query": _clean_text(raw.get("query"), "query", MAX_QUERY_LENGTH),
        "city": _clean_text(raw.get("city"), "city", MAX_CITY_LENGTH),
        "min_monthly_cny": _clean_amount(raw.get("min_monthly_cny")),
        "exclusions": _clean_list(raw.get("exclusions"), "exclusions"),
        "unresolved": _clean_list(raw.get("unresolved"), "unresolved"),
    }

    if _salary_period_unclear(text, conditions["min_monthly_cny"]):
        conditions["min_monthly_cny"] = None
        if "min_monthly_cny" not in conditions["unresolved"]:
            conditions["unresolved"].append("min_monthly_cny")
    return conditions


class NLParseService:
    """解析预览服务；实例内保存短时预览，不落库、不触发检索或目标写入。"""

    def __init__(
        self,
        gateway: ModelGateway | None = None,
        goal_service: GoalService | None = None,
        *,
        clock: Callable[[], float] | None = None,
        preview_ttl: float = DEFAULT_PREVIEW_TTL_SECONDS,
        timeout: float = DEFAULT_PARSE_TIMEOUT_SECONDS,
        max_previews: int = DEFAULT_MAX_PREVIEWS,
        enabled: bool = True,
    ):
        if preview_ttl <= 0:
            raise ValueError("preview_ttl 必须大于 0")
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        self._gateway = gateway
        self._goal_service = goal_service
        self._clock = clock or time.time
        self._preview_ttl = float(preview_ttl)
        self._timeout = float(timeout)
        self._max_previews = max(1, int(max_previews))
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._previews: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _get_gateway(self) -> ModelGateway:
        if self._gateway is None:
            self._gateway = ModelGateway()
        return self._gateway

    def _get_goal_service(self) -> GoalService:
        if self._goal_service is None:
            self._goal_service = GoalService()
        return self._goal_service

    def status(self) -> dict[str, Any]:
        return {"enabled": self._enabled, "capability": CAPABILITY}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    def set_enabled(self, enabled: bool) -> None:
        """只控制解析入口，不删除已存目标，也不改动已有预览。"""
        self._enabled = bool(enabled)

    def _budget_anchor(self) -> tuple[str, int]:
        """找已有目标作为网关预算归属；只读，不创建或修改目标。"""
        try:
            goals = self._get_goal_service().list()
        except Exception as exc:  # noqa: BLE001 - 无库时仍可交给网关决定是否回退
            _trace(
                "budget_anchor",
                "读取预算归属失败",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            goals = []
        for goal in goals:
            if goal.get("status") == "active":
                return str(goal["id"]), int(goal["version"])
        if goals:
            return str(goals[0]["id"]), int(goals[0]["version"])
        # 网关要求 goalId 形状。没有目标时不创建目标，真实网关会返回
        # GOAL_NOT_FOUND 并由解析入口降级；注入网关的离线测试仍能验证调用契约。
        return "nl-parse-no-goal", 1

    def _invoke_with_timeout(self, request: dict[str, Any]) -> dict[str, Any]:
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def call() -> None:
            try:
                outcome["response"] = self._get_gateway().invoke(request)
            except BaseException as exc:  # noqa: BLE001 - 传回调用线程按稳定错误分支处理
                outcome["error"] = exc
            finally:
                done.set()

        worker = threading.Thread(target=call, name="ys25-nl-parse", daemon=True)
        worker.start()
        if not done.wait(self._timeout):
            raise TimeoutError(f"解析超过 {self._timeout:g} 秒")
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("response") or {}

    def parse(self, text: Any) -> dict[str, Any]:
        """解析一句话为条件预览；成功才生成短时内存预览。"""
        if not isinstance(text, str):
            raise ParseError("INVALID_FIELD", "text 必须是字符串", status_code=400)
        normalized_text = text.strip()
        if not normalized_text:
            raise ParseError("INVALID_FIELD", "text 不能为空", status_code=400)
        if len(normalized_text) > MAX_TEXT_LENGTH:
            raise ParseError(
                "INVALID_FIELD",
                f"text 不能超过 {MAX_TEXT_LENGTH} 个字符",
                status_code=400,
            )
        if not self._enabled:
            return _manual_fallback("PARSE_DISABLED")

        goal_id, goal_version = self._budget_anchor()
        request = {
            "requestId": f"nl-parse-{uuid.uuid4().hex}",
            "goalId": goal_id,
            "version": goal_version,
            "capability": CAPABILITY,
            "resumeVersion": "none",
            "promptVersion": PROMPT_VERSION,
            "maxOutput": MAX_MAX_OUTPUT,
            "payload": {
                "messages": [
                    {"role": "system", "content": _PARSE_INSTRUCTION},
                    {"role": "user", "content": normalized_text},
                ]
            },
        }
        try:
            response = self._invoke_with_timeout(request)
        except TimeoutError:
            _trace("parse", "解析超时，退回手填", {"reason": "TIMEOUT"})
            return _manual_fallback("TIMEOUT")
        except GatewayError as exc:
            _trace(
                "parse",
                "模型网关不可用，退回手填",
                {"code": exc.code, "status": exc.status_code},
            )
            return _manual_fallback(exc.code)
        except Exception as exc:  # noqa: BLE001 - 外部调用失败不阻断手动入口
            _trace(
                "parse",
                "解析调用异常，退回手填",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            return _manual_fallback("PARSE_FAILED")

        if (
            not isinstance(response, dict)
            or response.get("state") != "settled"
            or "result" not in response
        ):
            reason = (
                str(response.get("error") or "MODEL_UNKNOWN")
                if isinstance(response, dict)
                else "MODEL_UNKNOWN"
            )
            _trace("parse", "模型结果不可用，退回手填", {"reason": reason})
            return _manual_fallback(reason)

        conditions = validate_parse_output(normalized_text, response.get("result"))
        now = float(self._clock())
        preview_id = f"nlp-{uuid.uuid4().hex}"
        expires_at = now + self._preview_ttl
        preview = {
            "preview_id": preview_id,
            "created_at": now,
            "expires_at": expires_at,
            **copy.deepcopy(conditions),
        }
        with self._lock:
            self._purge_expired(now)
            self._previews[preview_id] = preview
            while len(self._previews) > self._max_previews:
                self._previews.popitem(last=False)
        return {
            "status": "parsed",
            "preview_id": preview_id,
            "expires_at": expires_at,
            **copy.deepcopy(conditions),
        }

    def _purge_expired(self, now: float) -> None:
        expired = [
            preview_id
            for preview_id, preview in self._previews.items()
            if float(preview["expires_at"]) <= now
        ]
        for preview_id in expired:
            self._previews.pop(preview_id, None)

    def get_preview(self, preview_id: str) -> dict[str, Any] | None:
        """读取未过期预览；过期即删，不保留可恢复历史。"""
        if not isinstance(preview_id, str) or not preview_id.strip():
            return None
        now = float(self._clock())
        with self._lock:
            self._purge_expired(now)
            preview = self._previews.get(preview_id.strip())
            if preview is None:
                return None
            return copy.deepcopy(preview)

    def cancel_preview(self, preview_id: str) -> bool:
        """取消/关闭预览；只删内存项，不改目标或任何已存表单。"""
        if not isinstance(preview_id, str) or not preview_id.strip():
            return False
        with self._lock:
            self._purge_expired(float(self._clock()))
            return self._previews.pop(preview_id.strip(), None) is not None


class GoalRequestDeduplicator:
    """进程内请求去重，供 ``POST /api/goals`` 防双击重复创建。

    ``request_id`` 可选；提供时同内容重放返回同一目标，同 id 不同内容报
    ``REQUEST_CONFLICT``。缓存按工作台数据目录隔离，测试切换临时目录不会串数据。
    """

    def __init__(
        self,
        max_entries: int = MAX_REMEMBERED_GOAL_REQUESTS,
        scope_provider: Callable[[], str] | None = None,
    ):
        self._max_entries = max(1, int(max_entries))
        self._scope_provider = scope_provider
        self._lock = threading.RLock()
        self._created: OrderedDict[tuple[str, str], tuple[str, dict[str, Any]]] = (
            OrderedDict()
        )

    def _scope(self) -> str:
        if self._scope_provider is None:
            return ""
        try:
            return str(self._scope_provider())
        except Exception:  # noqa: BLE001 - 隔离失败时退化为仅进程内键
            return ""

    @staticmethod
    def _digest(body: dict[str, Any]) -> str:
        return json.dumps(
            body,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def create(
        self, body: Any, create: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> tuple[dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise GoalError("INVALID_REQUEST", "请求体必须是对象")
        request_id = body.get("request_id")
        if request_id is None:
            return create(body), False
        if not isinstance(request_id, str) or not request_id.strip():
            raise GoalError("INVALID_FIELD", "request_id 必须是非空字符串")
        request_id = request_id.strip()
        if len(request_id) > 128:
            raise GoalError("INVALID_FIELD", "request_id 过长")

        payload = dict(body)
        payload.pop("request_id", None)
        try:
            digest = self._digest(payload)
        except (TypeError, ValueError) as exc:
            raise GoalError("INVALID_FIELD", f"请求体不是合法 JSON: {exc}") from exc
        key = (self._scope(), request_id)

        with self._lock:
            prior = self._created.get(key)
            if prior is not None:
                if prior[0] != digest:
                    raise GoalError(
                        "REQUEST_CONFLICT",
                        "同一 request_id 的创建内容不同",
                        status_code=409,
                    )
                self._created.move_to_end(key)
                return copy.deepcopy(prior[1]), True

            goal = create(payload)
            self._created[key] = (digest, copy.deepcopy(goal))
            while len(self._created) > self._max_entries:
                self._created.popitem(last=False)
            return goal, False


NLParseError = ParseError
ParseService = NLParseService
NlParseService = NLParseService


__all__ = [
    "CAPABILITY",
    "MANUAL_FALLBACK",
    "NlParseService",
    "NLParseError",
    "NLParseService",
    "ParseService",
    "ParseError",
    "GoalRequestDeduplicator",
    "validate_parse_output",
]
