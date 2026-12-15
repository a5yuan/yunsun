"""YS-16：模型网关与预算账本。

按 ADR-0020 决策 09、11：应用服务只声明「需要什么能力」，由网关选择已授权
且支持该能力的供应商，并在 SQLite 里先预占额度、后结算。数据库只存请求
摘要与金额；密钥仍走 :func:`src.config.load_ai_config`，授权与额度配置写
回 ``config.yaml`` 的 ``ai.gateway`` 段，都不入账本表。

扣费顺序（与 ``docs/tickets/YS-16.md`` 一致）：

1. ``BEGIN IMMEDIATE``，核对目标版本和配置摘要；
2. 汇总日 / 月 / 目标三项占用，任一超出上限就回滚 —— 此时**外呼次数为 0**；
3. 插入 ``held`` 预留并提交，然后才发起外部调用（等待期间不持锁）；
4. 成功 → ``settled``（按实际用量入账）；异常 / 超时 → ``unknown``
   （保留占用，等人工核账，不自动重发）。

金额统一人民币微元整数，时间统一 UTC 整数秒，换日换月按 UTC。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Protocol

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)

DAY_SECONDS = 86400
DEFAULT_CACHE_LIMIT = 256
MAX_ATTEMPTS_PER_REQUEST = 2  # 主路由 + 一次已授权备用路由


def _dt(fn: str, msg: str, data: dict[str, Any] | None = None) -> None:
    """写一条 tracer；tracer 不可用时不影响网关主流程。"""
    try:
        from server.tracer import tracer

        tracer.entry(f"model_gateway.{fn}", msg, data or {}, scope="model-gateway")
    except Exception:  # noqa: BLE001 - 追踪失败不能改变业务结论
        pass

# 与工单 SQL 完全一致：按预留时间归账，释放的预留不计入任何额度。
_USAGE_SQL = (
    "WITH usage AS ("
    "  SELECT goal_id, started_at, coalesce(actual, held) AS cost"
    "  FROM model_charges WHERE state <> 'released'"
    ") "
    "SELECT coalesce(sum(CASE WHEN started_at >= ? THEN cost END), 0),"
    "       coalesce(sum(CASE WHEN started_at >= ? THEN cost END), 0),"
    "       coalesce(sum(CASE WHEN goal_id = ? THEN cost END), 0) "
    "FROM usage"
)


class GatewayError(Exception):
    """带稳定错误码的网关失败。API 层按 ``code`` 分支，不解析文案。"""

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


class ProviderUnavailable(Exception):
    """明确未计费、可恢复的供应商失败。

    只有这种异常允许释放预留并换一次已授权备用路由；其余异常都可能已经
    产生费用，一律转 ``unknown``，不自动重发。
    """


class Provider(Protocol):
    """供应商适配器：网关只认 ``complete(payload) -> (output, usage)``。"""

    name: str
    model: str

    def complete(self, payload: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        ...


class FakeProvider:
    """测试用供应商：记录调用次数，可注入延迟、异常与用量。"""

    def __init__(
        self,
        name: str = "mockA",
        model: str = "m1",
        output: Any = None,
        usage: dict[str, Any] | None = None,
        error: BaseException | None = None,
        delay: float = 0.0,
        on_call: Any = None,
    ):
        self.name = name
        self.model = model
        self.output = {"ok": True} if output is None else output
        self.usage = dict(usage or {})
        self.error = error
        self.delay = delay
        self.on_call = on_call
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def complete(self, payload: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        with self._lock:
            self.calls.append(payload)
        if self.delay:
            time.sleep(self.delay)
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return self.output, dict(self.usage)


class LLMClientProvider:
    """把现有 :class:`src.ai.client.LLMClient` 适配成网关供应商。

    ``payload`` 里有 ``messages`` 就原样使用，否则整段规范化 JSON 作为一条
    用户消息。费用按返回文本与输入字节估算（客户端目前不回传 token 用量）。
    """

    def __init__(self, client: Any, *, name: str = "llm", model: str = ""):
        self.client = client
        self.name = name
        self.model = model or getattr(client, "model", "")

    def complete(self, payload: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            messages = [{
                "role": "user",
                "content": json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
            }]
        max_output = int(payload.get("maxOutput") or 1200)
        text = self.client.chat(messages, max_tokens=max_output, json_mode=True)
        input_units = len(_canonical(payload).encode("utf-8"))
        output_units = len(str(text or "").encode("utf-8"))
        return text, {"inputUnits": input_units, "outputUnits": output_units}


def _default_provider_factory(name: str, config: dict[str, Any]) -> Provider:
    """默认从用户现有 AI 配置构造客户端；密钥不经过网关存储。"""
    from src.ai.client import LLMClient

    client = LLMClient.from_config()
    return LLMClientProvider(client, name=name, model=str(config.get("model") or ""))


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _utc_periods(now: int) -> tuple[int, int, int, int]:
    """返回 (今日零点, 本月一日零点, 明日零点, 下月一日零点)，全部 UTC 秒。"""
    stamp = datetime.fromtimestamp(int(now), tz=timezone.utc)
    day_start = int(stamp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    month_start = int(stamp.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    if stamp.month == 12:
        next_month_stamp = stamp.replace(
            year=stamp.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0
        )
    else:
        next_month_stamp = stamp.replace(
            month=stamp.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0
        )
    return day_start, month_start, day_start + DAY_SECONDS, int(next_month_stamp.timestamp())


def _micro(units: int, price_per_1k: int) -> int:
    if units <= 0 or price_per_1k <= 0:
        return 0
    return int(math.ceil(units * price_per_1k / 1000.0))


class _DuplicateRequest(Exception):
    """并发下另一个线程已先插入同一请求；携带已有行供 ``invoke`` 回放。"""

    def __init__(self, row: sqlite3.Row):
        self.row = row


class ModelGateway:
    """模型调用的唯一入口：选路、预算预占、结算与用量查询。"""

    def __init__(
        self,
        clock: Any = time.time,
        provider_factory: Any = None,
        cache_limit: int = DEFAULT_CACHE_LIMIT,
    ):
        self._clock = clock
        self._provider_factory = provider_factory or _default_provider_factory
        self._cache: OrderedDict[tuple, Any] = OrderedDict()
        self._cache_limit = max(0, int(cache_limit))
        self._cache_lock = threading.Lock()
        self._ready_path: str | None = None
        self._ready_lock = threading.Lock()
        self._born_at = self._now()
        self._recovered = False
        self._recover_lock = threading.Lock()

    # ── 基础设施 ──────────────────────────────────────────────────────────

    def _now(self) -> int:
        return int(self._clock())

    def _db_path(self) -> str:
        return str(Path(app_paths.data_root()) / DB_FILENAME)

    def _ensure_ready(self) -> None:
        with self._ready_lock:
            path = self._db_path()
            if self._ready_path == path:
                return
            result = WorkspaceStore().prepare()
            if result.get("state") not in ("ready", "restored"):
                raise GatewayError(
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
                raise GatewayError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        except GatewayError:
            raise
        except sqlite3.Error as exc:
            raise GatewayError(
                "DB_ERROR", f"数据库操作失败: {exc}", status_code=500
            ) from exc
        finally:
            connection.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise GatewayError("DB_BUSY", f"数据库忙，请重试: {exc}", status_code=503) from exc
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
                    raise GatewayError("DB_ERROR", f"提交失败: {exc}", status_code=500) from exc

    # ── 配置：授权 / 额度 / 供应商 ───────────────────────────────────────

    def _config_path(self) -> Path:
        return Path(app_paths.config_path())

    def _read_file(self) -> dict[str, Any]:
        path = self._config_path()
        if not path.is_file():
            return {}
        try:
            import yaml

            text = path.read_text(encoding="utf-8")
            data = yaml.safe_load(text) if text.strip() else {}
        except Exception as exc:  # noqa: BLE001 - 解析失败必须让调用方知道
            raise GatewayError(
                "CONFIG_UNREADABLE", f"config.yaml 解析失败: {type(exc).__name__}: {exc}",
                status_code=500,
            ) from exc
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise GatewayError("CONFIG_UNREADABLE", "config.yaml 顶层不是对象", status_code=500)
        return data

    def _read_config(self) -> dict[str, Any]:
        """读网关配置并归一；缺失值按「未授权、零额度」处理。"""
        raw = self._read_file().get("ai") or {}
        section = raw.get("gateway") if isinstance(raw, dict) else None
        if not isinstance(section, dict):
            section = {}

        providers: dict[str, dict[str, Any]] = {}
        for name, item in (section.get("providers") or {}).items():
            if not isinstance(item, dict):
                continue
            caps = item.get("capabilities") or []
            providers[str(name)] = {
                "model": str(item.get("model") or ""),
                "capabilities": [str(cap) for cap in caps if isinstance(cap, str)],
                "input_micro_per_1k": max(0, _as_int(item.get("input_micro_per_1k"), 0)),
                "output_micro_per_1k": max(0, _as_int(item.get("output_micro_per_1k"), 0)),
            }

        routes = section.get("routes") or {}
        if not isinstance(routes, dict):
            routes = {}
        authorized = section.get("authorized") or {}
        if not isinstance(authorized, dict):
            authorized = {}
        limits = section.get("limits") or {}
        if not isinstance(limits, dict):
            limits = {}
        goal_limits = section.get("goal_limits") or {}
        if not isinstance(goal_limits, dict):
            goal_limits = {}
        frozen = section.get("frozen") or []
        if not isinstance(frozen, list):
            frozen = []

        return {
            "providers": providers,
            "routes": {
                "primary": str(routes.get("primary") or ""),
                "fallback": str(routes.get("fallback") or ""),
            },
            "authorized": {str(name): value is True for name, value in authorized.items()},
            "limits": {
                "daily_micro": max(0, _as_int(limits.get("daily_micro"), 0)),
                "monthly_micro": max(0, _as_int(limits.get("monthly_micro"), 0)),
                "goal_micro": max(0, _as_int(limits.get("goal_micro"), 0)),
            },
            "goal_limits": {
                str(goal): max(0, _as_int(value, 0)) for goal, value in goal_limits.items()
            },
            "frozen": [str(name) for name in frozen if isinstance(name, str)],
        }

    def _save_section(self, section: dict[str, Any]) -> None:
        """只替换 ``ai.gateway`` 段，其他配置原样保留；原子写。"""
        try:
            import yaml
        except Exception as exc:  # noqa: BLE001
            raise GatewayError("CONFIG_WRITE_FAILED", f"缺少 yaml 依赖: {exc}", status_code=500) from exc
        data = self._read_file()
        ai = data.get("ai")
        ai = dict(ai) if isinstance(ai, dict) else {}
        ai["gateway"] = section
        data["ai"] = ai
        path = self._config_path()
        temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
            os.replace(temporary, path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise GatewayError("CONFIG_WRITE_FAILED", f"写 config.yaml 失败: {exc}", status_code=500) from exc

    def gateway_config(self) -> dict[str, Any]:
        """当前授权与额度（不含密钥），API 用 camelCase。"""
        section = self._read_config()
        return {
            "providers": {
                name: {
                    "model": item["model"],
                    "capabilities": list(item["capabilities"]),
                    "inputMicroPer1k": item["input_micro_per_1k"],
                    "outputMicroPer1k": item["output_micro_per_1k"],
                }
                for name, item in section["providers"].items()
            },
            "routes": dict(section["routes"]),
            "authorized": dict(section["authorized"]),
            "limits": {
                "dailyMicro": section["limits"]["daily_micro"],
                "monthlyMicro": section["limits"]["monthly_micro"],
                "goalMicro": section["limits"]["goal_micro"],
            },
            "goalLimits": dict(section["goal_limits"]),
            "frozen": list(section["frozen"]),
        }

    def authorize(self, fields: dict[str, Any]) -> dict[str, Any]:
        """合并写回授权 / 额度；撤权会清空进程内缓存。"""
        if not isinstance(fields, dict):
            raise GatewayError("INVALID_REQUEST", "请求体必须是对象")
        current = self._read_config()

        providers = fields.get("providers")
        if providers is not None:
            if not isinstance(providers, dict):
                raise GatewayError("INVALID_FIELD", "providers 必须是对象")
            for name, item in providers.items():
                if not isinstance(item, dict):
                    raise GatewayError("INVALID_FIELD", f"providers.{name} 必须是对象")
                merged = dict(current["providers"].get(str(name)) or {
                    "model": "", "capabilities": [],
                    "input_micro_per_1k": 0, "output_micro_per_1k": 0,
                })
                if "model" in item:
                    merged["model"] = str(item.get("model") or "")
                if "capabilities" in item:
                    caps = item.get("capabilities")
                    if not isinstance(caps, list) or not all(isinstance(cap, str) for cap in caps):
                        raise GatewayError("INVALID_FIELD", "capabilities 必须是字符串数组")
                    merged["capabilities"] = list(caps)
                # GET 返回 camelCase，PUT 用同一套名字；内部仍存 snake_case。
                for key, alias in (("input_micro_per_1k", "inputMicroPer1k"),
                                   ("output_micro_per_1k", "outputMicroPer1k")):
                    if alias in item and key not in item:
                        item = dict(item)
                        item[key] = item[alias]
                    if key in item:
                        value = item[key]
                        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                            raise GatewayError("INVALID_FIELD", f"{key} 必须是非负整数")
                        merged[key] = value
                current["providers"][str(name)] = merged

        routes = fields.get("routes")
        if routes is not None:
            if not isinstance(routes, dict):
                raise GatewayError("INVALID_FIELD", "routes 必须是对象")
            for key in ("primary", "fallback"):
                if key in routes:
                    if not isinstance(routes[key], str):
                        raise GatewayError("INVALID_FIELD", f"routes.{key} 必须是字符串")
                    current["routes"][key] = routes[key].strip()

        authorized = fields.get("authorized")
        if authorized is not None:
            if not isinstance(authorized, dict):
                raise GatewayError("INVALID_FIELD", "authorized 必须是对象")
            for name, value in authorized.items():
                if not isinstance(value, bool):
                    raise GatewayError("INVALID_FIELD", f"authorized.{name} 必须是布尔值")
                current["authorized"][str(name)] = value

        limits = fields.get("limits")
        if limits is not None:
            if not isinstance(limits, dict):
                raise GatewayError("INVALID_FIELD", "limits 必须是对象")
            for key, alias in (("daily_micro", "dailyMicro"),
                               ("monthly_micro", "monthlyMicro"),
                               ("goal_micro", "goalMicro")):
                value = limits[key] if key in limits else limits.get(alias)
                if value is None:
                    continue
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise GatewayError("INVALID_FIELD", f"limits.{key} 必须是非负整数")
                current["limits"][key] = value

        goal_limits = fields.get("goal_limits", fields.get("goalLimits"))
        if goal_limits is not None:
            if not isinstance(goal_limits, dict):
                raise GatewayError("INVALID_FIELD", "goal_limits 必须是对象")
            for goal, value in goal_limits.items():
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise GatewayError("INVALID_FIELD", f"goal_limits.{goal} 必须是非负整数")
                current["goal_limits"][str(goal)] = value

        frozen = fields.get("frozen")
        if frozen is not None:
            if not isinstance(frozen, list) or not all(isinstance(item, str) for item in frozen):
                raise GatewayError("INVALID_FIELD", "frozen 必须是字符串数组")
            current["frozen"] = list(frozen)

        self._save_section(current)
        self.clear_cache()
        return self.gateway_config()

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    # ── 缓存 ──────────────────────────────────────────────────────────────

    def _cache_key(self, request: dict[str, Any], provider: str, model: str) -> tuple:
        return (
            request["goalId"],
            request["version"],
            request["capability"],
            request["resumeVersion"],
            request["promptVersion"],
            request["maxOutput"],
            request["_payloadHash"],
            provider,
            model,
        )

    def _cache_get(self, key: tuple) -> Any:
        with self._cache_lock:
            if key not in self._cache:
                return None
            self._cache.move_to_end(key)
            return self._cache[key]

    def _cache_put(self, key: tuple, output: Any) -> None:
        if self._cache_limit <= 0:
            return
        with self._cache_lock:
            self._cache[key] = output
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_limit:
                self._cache.popitem(last=False)

    # ── 请求校验与价格 ────────────────────────────────────────────────────

    def _validate_request(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            raise GatewayError("INVALID_REQUEST", "请求体必须是对象")
        required = ("requestId", "goalId", "version", "capability",
                    "resumeVersion", "promptVersion", "maxOutput", "payload")
        missing = [key for key in required if key not in request]
        if missing:
            raise GatewayError("INVALID_REQUEST", f"缺少字段: {', '.join(missing)}")
        request_id = request.get("requestId")
        goal_id = request.get("goalId")
        capability = request.get("capability")
        for name, value in (("requestId", request_id), ("goalId", goal_id),
                            ("capability", capability)):
            if not isinstance(value, str) or not value.strip():
                raise GatewayError("INVALID_REQUEST", f"{name} 必须是非空字符串")
            if len(value) > 128:
                raise GatewayError("INVALID_REQUEST", f"{name} 过长")
        version = request.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise GatewayError("INVALID_REQUEST", "version 必须是正整数")
        for name in ("resumeVersion", "promptVersion"):
            if not isinstance(request.get(name), str):
                raise GatewayError("INVALID_REQUEST", f"{name} 必须是字符串")
        max_output = request.get("maxOutput")
        if not isinstance(max_output, int) or isinstance(max_output, bool) or max_output <= 0:
            raise GatewayError(
                "UNPRICEABLE", "maxOutput 必须是正整数；输出上界不确定时拒绝调用"
            )
        payload = request.get("payload")
        if not isinstance(payload, dict):
            raise GatewayError("INVALID_REQUEST", "payload 必须是对象")
        normalized = {
            "requestId": request_id.strip(),
            "goalId": goal_id.strip(),
            "version": version,
            "capability": capability.strip(),
            "resumeVersion": request["resumeVersion"],
            "promptVersion": request["promptVersion"],
            "maxOutput": max_output,
            "payload": payload,
        }
        normalized["_payloadHash"] = _digest(payload)
        normalized["_requestHash"] = _digest({
            key: normalized[key]
            for key in ("requestId", "goalId", "version", "capability",
                        "resumeVersion", "promptVersion", "maxOutput")
        } | {"payloadHash": normalized["_payloadHash"]})
        return normalized

    def _held_micro(self, request: dict[str, Any], provider: dict[str, Any]) -> int:
        input_units = len(_canonical(request["payload"]).encode("utf-8"))
        input_price = provider.get("input_micro_per_1k", 0)
        output_price = provider.get("output_micro_per_1k", 0)
        if input_price <= 0 and output_price <= 0:
            return 0
        return _micro(input_units, input_price) + _micro(request["maxOutput"], output_price)

    def _actual_micro(
        self,
        request: dict[str, Any],
        provider: dict[str, Any],
        output: Any,
        usage: dict[str, Any],
    ) -> int:
        usage = usage or {}
        input_units = usage.get("inputUnits", usage.get("input_units"))
        output_units = usage.get("outputUnits", usage.get("output_units"))
        if input_units is None:
            prompt_tokens = usage.get("promptTokens", usage.get("prompt_tokens"))
            input_units = prompt_tokens if prompt_tokens is not None else len(
                _canonical(request["payload"]).encode("utf-8")
            )
        if output_units is None:
            completion_tokens = usage.get("completionTokens", usage.get("completion_tokens"))
            output_units = completion_tokens if completion_tokens is not None else len(
                str(output or "").encode("utf-8")
            )
        input_units = max(0, _as_int(input_units, 0))
        output_units = max(0, _as_int(output_units, 0))
        return _micro(input_units, provider.get("input_micro_per_1k", 0)) + _micro(
            output_units, provider.get("output_micro_per_1k", 0)
        )

    # ── 选路与恢复 ────────────────────────────────────────────────────────

    def _candidates(
        self, section: dict[str, Any], capability: str
    ) -> list[tuple[str, dict[str, Any]]]:
        ordered: list[str] = []
        for key in ("primary", "fallback"):
            name = section["routes"].get(key) or ""
            if name and name not in ordered:
                ordered.append(name)
        result: list[tuple[str, dict[str, Any]]] = []
        for name in ordered:
            provider = section["providers"].get(name)
            if provider is None:
                continue
            if section["authorized"].get(name) is not True:
                continue
            if name in section["frozen"]:
                continue
            if capability not in provider["capabilities"]:
                continue
            result.append((name, provider))
        return result[:MAX_ATTEMPTS_PER_REQUEST]

    def _recover_stale(self) -> None:
        """把本实例启动前遗留的 held 转 unknown，保留占用。

        单进程假设：本实例启动后的 held 属于正在进行的调用，不能动。
        """
        if self._recovered:
            return
        with self._recover_lock:
            if self._recovered:
                return
            with self._write_tx() as connection:
                connection.execute(
                    "UPDATE model_charges SET state = 'unknown' "
                    "WHERE state = 'held' AND started_at < ?",
                    (self._born_at,),
                )
            self._recovered = True

    # ── 预占 / 结算 ──────────────────────────────────────────────────────

    def _find_request(self, connection: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM model_charges WHERE request_id = ? ORDER BY attempt DESC LIMIT 1",
            (request_id,),
        ).fetchone()

    def _reserve(
        self,
        request: dict[str, Any],
        section: dict[str, Any],
        section_digest: str,
        provider_name: str,
        provider: dict[str, Any],
        held: int,
    ) -> sqlite3.Row:
        with self._write_tx() as connection:
            # 授权配置在拿到快照后被改过：回滚，让调用方重读后再试。
            if _digest(self._read_config()) != section_digest:
                raise GatewayError("CONFIG_CHANGED", "授权或额度刚被修改，请重试", status_code=409)

            goal = connection.execute(
                "SELECT version FROM goals WHERE id = ?", (request["goalId"],)
            ).fetchone()
            if goal is None:
                raise GatewayError(
                    "GOAL_NOT_FOUND", f"目标不存在: {request['goalId']}", status_code=404
                )
            if int(goal["version"]) != request["version"]:
                raise GatewayError(
                    "VERSION_MISMATCH",
                    f"目标版本已变化：请求 {request['version']}，当前 {int(goal['version'])}",
                    status_code=409,
                    extra={"currentVersion": int(goal["version"])},
                )

            prior = self._find_request(connection, request["requestId"])
            if prior is not None:
                if prior["input_hash"] != request["_requestHash"]:
                    raise GatewayError(
                        "REQUEST_CONFLICT",
                        "同一 requestId 的请求内容不同",
                        status_code=409,
                    )
                if prior["state"] != "released":
                    raise _DuplicateRequest(prior)
                attempt = int(prior["attempt"]) + 1
            else:
                attempt = 1

            now = self._now()
            day_start, month_start, _next_day, _next_month = _utc_periods(now)
            used = connection.execute(
                _USAGE_SQL, (day_start, month_start, request["goalId"])
            ).fetchone()
            used_day, used_month, used_goal = (int(used[0]), int(used[1]), int(used[2]))
            goal_limit = section["goal_limits"].get(
                request["goalId"], section["limits"]["goal_micro"]
            )
            checks = (
                ("day", used_day, section["limits"]["daily_micro"], _next_day, True),
                ("month", used_month, section["limits"]["monthly_micro"], _next_month, True),
                ("goal", used_goal, goal_limit, None, False),
            )
            for name, used_micro, limit, reset_at, resets in checks:
                if used_micro + held <= limit:
                    continue
                shortfall = used_micro + held - limit
                raise GatewayError(
                    "INSUFFICIENT",
                    f"{name} 额度不足：已用 {used_micro}，本次需要 {held}，上限 {limit}",
                    status_code=402,
                    extra={
                        "limit": name,
                        "limitMicro": limit,
                        "usedMicro": used_micro,
                        "requestedMicro": held,
                        "shortfallMicro": shortfall,
                        "resetAt": reset_at if resets else None,
                    },
                )

            connection.execute(
                "INSERT INTO model_charges("
                "request_id, attempt, goal_id, input_hash, provider, model, "
                "started_at, held, actual, state"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, NULL, 'held')",
                (
                    request["requestId"],
                    attempt,
                    request["goalId"],
                    request["_requestHash"],
                    provider_name,
                    provider["model"],
                    now,
                    held,
                ),
            )
            row = connection.execute(
                "SELECT * FROM model_charges WHERE request_id = ? AND attempt = ?",
                (request["requestId"], attempt),
            ).fetchone()
            return row

    def _mark_unknown(self, request_id: str, attempt: int) -> None:
        with self._write_tx() as connection:
            connection.execute(
                "UPDATE model_charges SET state = 'unknown' "
                "WHERE request_id = ? AND attempt = ? AND state = 'held'",
                (request_id, attempt),
            )

    def _release(self, request_id: str, attempt: int) -> None:
        with self._write_tx() as connection:
            connection.execute(
                "UPDATE model_charges SET state = 'released' "
                "WHERE request_id = ? AND attempt = ? AND state = 'held'",
                (request_id, attempt),
            )

    def settle(self, request_id: str, attempt: int, actual_micro: int) -> dict[str, Any]:
        """结算一次预留；同一行只允许结算一次，重复回调返回已有结果。"""
        actual = max(0, _as_int(actual_micro, 0))
        provider_name = ""
        with self._write_tx() as connection:
            row = connection.execute(
                "SELECT * FROM model_charges WHERE request_id = ? AND attempt = ?",
                (request_id, attempt),
            ).fetchone()
            if row is None:
                raise GatewayError(
                    "NOT_FOUND", f"找不到预留: {request_id}#{attempt}", status_code=404
                )
            provider_name = str(row["provider"])
            if row["state"] != "settled":
                if row["state"] not in ("held", "unknown"):
                    raise GatewayError(
                        "NOT_SETTLEABLE",
                        f"状态 {row['state']} 不能结算",
                        status_code=409,
                    )
                connection.execute(
                    "UPDATE model_charges SET state = 'settled', actual = ? "
                    "WHERE request_id = ? AND attempt = ? AND state IN ('held', 'unknown')",
                    (actual, request_id, attempt),
                )
            row = connection.execute(
                "SELECT * FROM model_charges WHERE request_id = ? AND attempt = ?",
                (request_id, attempt),
            ).fetchone()
            held = int(row["held"])
            settled_actual = int(row["actual"]) if row["actual"] is not None else actual
        if settled_actual > held and provider_name:
            self._freeze_provider(provider_name)
        return self._row_response(row)

    def _freeze_provider(self, provider_name: str) -> None:
        """实际费用超出预占时冻结该路由：继续用可能持续超支。"""
        try:
            section = self._read_config()
            if provider_name not in section["frozen"]:
                section["frozen"].append(provider_name)
                self._save_section(section)
            self.clear_cache()
        except GatewayError:
            # 冻结失败不能改变「已经按实际入账」这一事实（ADR-0008），
            # 但会改变后续选路，必须留痕，且下一次结算会再次尝试。
            _dt("_freeze_provider", "冻结供应商失败", {"provider": provider_name})

    def _row_response(self, row: sqlite3.Row) -> dict[str, Any]:
        actual = row["actual"]
        response = {
            "requestId": str(row["request_id"]),
            "attempt": int(row["attempt"]),
            "provider": str(row["provider"]),
            "model": str(row["model"]),
            "state": str(row["state"]),
            "reservedMicro": int(row["held"]),
            "actualMicro": int(actual) if actual is not None else None,
            "cached": False,
        }
        if response["state"] == "unknown":
            response["error"] = "UNKNOWN"
        return response

    # ── 主入口 ────────────────────────────────────────────────────────────

    def invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        """预占 → 外呼 → 结算。额度不足时不会产生任何外部调用。"""
        normalized = self._validate_request(request)
        self._ensure_ready()
        self._recover_stale()

        existing = self._existing_response(normalized)
        if existing is not None:
            return existing

        section = self._read_config()
        section_digest = _digest(section)
        candidates = self._candidates(section, normalized["capability"])
        if not candidates:
            raise GatewayError(
                "UNAUTHORIZED",
                f"没有已授权且支持 {normalized['capability']} 的模型路由",
                status_code=403,
            )

        # 命中缓存前已经按当前授权重算过候选；命中不扣费。
        for provider_name, provider in candidates:
            key = self._cache_key(normalized, provider_name, provider["model"])
            cached = self._cache_get(key)
            if cached is not None:
                return {
                    "requestId": normalized["requestId"],
                    "attempt": 0,
                    "provider": provider_name,
                    "model": provider["model"],
                    "state": "settled",
                    "reservedMicro": 0,
                    "actualMicro": 0,
                    "cached": True,
                    "result": cached,
                }

        last_unavailable: GatewayError | None = None
        for index, (provider_name, provider) in enumerate(candidates):
            try:
                adapter = self._provider_factory(provider_name, provider)
            except Exception as exc:  # noqa: BLE001 - 初始化失败时还没预占，不能扣钱
                raise GatewayError(
                    "UNAUTHORIZED",
                    f"无法初始化供应商 {provider_name}: {exc}",
                    status_code=403,
                ) from exc
            held = self._held_micro(normalized, provider)
            try:
                row = self._reserve(
                    normalized, section, section_digest, provider_name, provider, held
                )
            except _DuplicateRequest as duplicate:
                return self._row_response(duplicate.row)

            try:
                output, usage = adapter.complete(normalized["payload"])
            except ProviderUnavailable as exc:
                self._release(normalized["requestId"], int(row["attempt"]))
                last_unavailable = GatewayError(
                    "PROVIDER_UNAVAILABLE",
                    f"供应商 {provider_name} 明确未计费: {exc}",
                    status_code=502,
                    extra={"provider": provider_name, "state": "released"},
                )
                if index + 1 < len(candidates):
                    continue
                raise last_unavailable from exc
            except Exception as exc:  # noqa: BLE001 - 结果未知必须保留占用（ADR-0008）
                self._mark_unknown(normalized["requestId"], int(row["attempt"]))
                response = self._row_response(row)
                response["state"] = "unknown"
                response["error"] = "PROVIDER_FAILED"
                response["detail"] = f"{type(exc).__name__}: {exc}"
                return response

            actual = self._actual_micro(normalized, provider, output, usage)
            settled = self.settle(normalized["requestId"], int(row["attempt"]), actual)
            settled["result"] = output
            self._cache_put(
                self._cache_key(normalized, provider_name, provider["model"]), output
            )
            return settled

        if last_unavailable is not None:
            raise last_unavailable
        raise GatewayError("UNAUTHORIZED", "没有可用的模型路由", status_code=403)

    def _existing_response(self, request: dict[str, Any]) -> dict[str, Any] | None:
        with self._connect() as connection:
            prior = self._find_request(connection, request["requestId"])
        if prior is None:
            return None
        if prior["input_hash"] != request["_requestHash"]:
            raise GatewayError(
                "REQUEST_CONFLICT", "同一 requestId 的请求内容不同", status_code=409
            )
        if prior["state"] == "released":
            return None
        return self._row_response(prior)

    # ── 用量 ─────────────────────────────────────────────────────────────

    def usage(self) -> dict[str, Any]:
        """日 / 月 / 目标三项的已结算、已预留、剩余额度。"""
        self._ensure_ready()
        self._recover_stale()
        section = self._read_config()
        now = self._now()
        day_start, month_start, next_day, next_month = _utc_periods(now)

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT goal_id FROM model_charges WHERE state <> 'released' "
                "UNION SELECT id FROM goals"
            ).fetchall()
            goal_ids = sorted({str(row["goal_id"]) for row in rows} | set(section["goal_limits"]))

            def window(goal_id: str | None, start: int) -> tuple[int, int]:
                if goal_id is None:
                    row = connection.execute(
                        "SELECT "
                        "coalesce(sum(CASE WHEN state='settled' THEN actual ELSE 0 END),0),"
                        "coalesce(sum(CASE WHEN state IN ('held','unknown') THEN held ELSE 0 END),0) "
                        "FROM model_charges WHERE state <> 'released' AND started_at >= ?",
                        (start,),
                    ).fetchone()
                else:
                    row = connection.execute(
                        "SELECT "
                        "coalesce(sum(CASE WHEN state='settled' THEN actual ELSE 0 END),0),"
                        "coalesce(sum(CASE WHEN state IN ('held','unknown') THEN held ELSE 0 END),0) "
                        "FROM model_charges WHERE state <> 'released' AND goal_id = ?",
                        (goal_id,),
                    ).fetchone()
                return int(row[0]), int(row[1])

            day_totals = window(None, day_start)
            month_totals = window(None, month_start)
            goal_totals = {goal_id: window(goal_id, 0) for goal_id in goal_ids}

        def block(settled: int, held: int, limit: int, reset_at: int | None) -> dict[str, Any]:
            remaining = max(0, limit - settled - held)
            return {
                "settledMicro": settled,
                "heldMicro": held,
                "remainingMicro": remaining,
                "limitMicro": limit,
                "resetAt": reset_at,
            }

        goals: list[dict[str, Any]] = []
        for goal_id in goal_ids:
            goal_settled, goal_held = goal_totals[goal_id]
            goal_limit = section["goal_limits"].get(goal_id, section["limits"]["goal_micro"])
            goals.append({
                "goalId": goal_id,
                **block(goal_settled, goal_held, goal_limit, None),
            })

        day_settled, day_held = day_totals
        month_settled, month_held = month_totals

        return {
            "utc": True,
            "now": now,
            "day": {"start": day_start, **block(day_settled, day_held, section["limits"]["daily_micro"], next_day)},
            "month": {"start": month_start, **block(month_settled, month_held, section["limits"]["monthly_micro"], next_month)},
            "goals": goals,
        }
