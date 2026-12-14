"""YS-23-A：多平台岗位检索底座（服务层）。

每个来源（平台）一条独立任务，状态互不牵连：一个来源未登录、失败或被别的
任务占用，不影响其他来源继续返回结果。本切片**不启动浏览器**，生产默认
runner 对所有未接通的来源返回 ``manual_required``，提示用户走原有手动路线。

来源状态机::

    queued → running → ok | failed | login_required | manual_required | cancelled

- ``manual_required``：手动路线，不自动搜索，不算失败。
- ``unsupported``：来源不支持的硬条件逐项列出，不静默丢弃（来源仍按支持
  的部分继续）。
- 结果按 ``search_id`` 隔离，``results`` 只返回本次检索各来源的输出，不拿
  全库冒充新结果。
- 平台占用登记与采集 / 填充共用 :class:`src.occupancy.Occupancy`，同平台
  冲突只让该来源失败，跨平台照常。

runner 契约（测试注入桩 / 以后接真实采集入口）::

    def runner(task: dict) -> dict:
        task = {
            "search_id": str, "platform": str, "task_id": str,
            "conditions": dict,        # query / city / 薪资 / ...
            "cancel": threading.Event, # 用户取消时置位；长任务要轮询
        }
        return {
            "status": "ok" | "failed" | "login_required" | "manual_required",
            "results": [dict, ...],    # 仅本次来源的岗位
            "file": "jobs_xxx.json",   # 可选：来源输出文件
            "message": "给用户看的提示",
            "error": "给用户看的失败原因",
            "code": "稳定错误码",
        }
"""
from __future__ import annotations

import copy
import importlib
import itertools
import pkgutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import src.adapters
from src.adapters.registry import create_adapter
from src.occupancy import Occupancy

SOURCE_STATUSES = (
    "queued",
    "running",
    "ok",
    "failed",
    "login_required",
    "manual_required",
    "cancelled",
)
TERMINAL_STATUSES = {"ok", "failed", "login_required", "manual_required", "cancelled"}
RETRYABLE_STATUSES = {"failed", "login_required"}
RUNNER_STATUSES = {"ok", "failed", "login_required", "manual_required", "cancelled"}

MANUAL_MESSAGE = (
    "自动检索尚未接通：请在平台页面手动搜索并选好结果，再到原有采集入口采集；"
    "本接口不会自动打开浏览器"
)
NO_QUERY_MESSAGE = "手动路线：请先在浏览器里选好结果，本接口不自动发起搜索"


class DiscoveryError(Exception):
    """带稳定错误码的检索失败。API 层按 ``code`` 分支，不解析文案。"""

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


# 平台能力表：与 ``server.app.platform_catalog`` 同一口径（缺省按「支持」），
# 但这里包含 hidden 平台（测试用的 fake 也算真实适配器）。只缓存一次；
# 适配器构造不启动浏览器。
_platform_caps_cache: dict[str, dict[str, Any]] | None = None


def platform_capabilities() -> dict[str, dict[str, Any]]:
    """``{平台: {display_name, supports_*, requires_keyword_search}}``。"""
    global _platform_caps_cache
    if _platform_caps_cache is not None:
        return copy.deepcopy(_platform_caps_cache)

    caps: dict[str, dict[str, Any]] = {}
    for info in pkgutil.iter_modules(src.adapters.__path__):
        try:
            importlib.import_module(f"{src.adapters.__name__}.{info.name}")
            adapter = create_adapter(info.name)
        except Exception:  # noqa: BLE001 - base/registry 等模块不注册适配器
            continue
        caps[info.name] = {
            "display_name": getattr(adapter, "display_name", "") or info.name,
            "supports_city": bool(getattr(adapter, "supports_city", True)),
            "supports_salary": bool(getattr(adapter, "supports_salary", True)),
            "supports_job_nature": bool(getattr(adapter, "supports_job_nature", True)),
            "supports_degree": bool(getattr(adapter, "supports_degree", True)),
            "supports_experience": bool(getattr(adapter, "supports_experience", True)),
            "requires_keyword_search": bool(
                getattr(adapter, "requires_keyword_search", False)
            ),
        }
    _platform_caps_cache = caps
    return copy.deepcopy(caps)


def _optional_text(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DiscoveryError("INVALID_FIELD", f"{field_name} 必须是字符串")
    return value.strip()


def _optional_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise DiscoveryError("INVALID_FIELD", f"{field_name} 必须是整数")
    if value < 0:
        raise DiscoveryError("INVALID_FIELD", f"{field_name} 不能为负数")
    return value


def _text_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DiscoveryError("INVALID_FIELD", f"{field_name} 必须是字符串数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise DiscoveryError("INVALID_FIELD", f"{field_name} 必须是字符串数组")
        text = item.strip()
        if text:
            result.append(text)
    return result


def normalize_conditions(raw: Any) -> dict[str, Any]:
    """校验并归一化一次检索的条件快照。

    ``platforms`` 必须非空；未知平台是输入错误，直接 400，不做「静默跳过」。
    条件字段名沿用工单示例，薪资用 ``min_monthly_cny`` / ``max_monthly_cny``。
    """
    if not isinstance(raw, dict):
        raise DiscoveryError("INVALID_CONDITIONS", "conditions 必须是对象")
    caps = platform_capabilities()

    platforms_raw = raw.get("platforms")
    if not isinstance(platforms_raw, list) or not platforms_raw:
        raise DiscoveryError("INVALID_CONDITIONS", "platforms 必须是非空数组")
    platforms: list[str] = []
    for item in platforms_raw:
        if not isinstance(item, str) or not item.strip():
            raise DiscoveryError("INVALID_CONDITIONS", "platforms 只能包含平台名")
        name = item.strip()
        if name not in caps:
            raise DiscoveryError(
                "UNKNOWN_PLATFORM",
                f"未知平台 {name}；可选：{', '.join(sorted(caps))}",
            )
        if name not in platforms:
            platforms.append(name)

    query = _optional_text(raw.get("query"), "query")
    city = _optional_text(raw.get("city"), "city")
    min_monthly_cny = _optional_int(raw.get("min_monthly_cny"), "min_monthly_cny")
    max_monthly_cny = _optional_int(raw.get("max_monthly_cny"), "max_monthly_cny")
    if (
        min_monthly_cny is not None
        and max_monthly_cny is not None
        and min_monthly_cny > max_monthly_cny
    ):
        raise DiscoveryError(
            "INVALID_CONDITIONS", "min_monthly_cny 不能大于 max_monthly_cny"
        )

    return {
        "query": query,
        "city": city,
        "platforms": platforms,
        "min_monthly_cny": min_monthly_cny,
        "max_monthly_cny": max_monthly_cny,
        "job_type": _optional_text(raw.get("job_type"), "job_type"),
        "degrees": _text_list(raw.get("degrees"), "degrees"),
        "experience": _text_list(raw.get("experience"), "experience"),
    }


def unsupported_conditions(platform: str, conditions: dict[str, Any],
                           caps: dict[str, Any] | None = None) -> list[str]:
    """来源不支持的硬条件，逐项返回条件名（不静默丢弃）。"""
    cap = caps or platform_capabilities().get(platform, {})
    unsupported: list[str] = []
    if conditions.get("city") and not cap.get("supports_city", True):
        unsupported.append("city")
    if (
        conditions.get("min_monthly_cny") is not None
        and not cap.get("supports_salary", True)
    ):
        unsupported.append("min_monthly_cny")
    if (
        conditions.get("max_monthly_cny") is not None
        and not cap.get("supports_salary", True)
    ):
        unsupported.append("max_monthly_cny")
    if conditions.get("job_type") and not cap.get("supports_job_nature", True):
        unsupported.append("job_type")
    if conditions.get("degrees") and not cap.get("supports_degree", True):
        unsupported.append("degrees")
    if conditions.get("experience") and not cap.get("supports_experience", True):
        unsupported.append("experience")
    return unsupported


def default_runner(task: dict[str, Any]) -> dict[str, Any]:
    """生产占位 runner：本切片不启动浏览器，未接通的来源一律手动路线。"""
    cap = platform_capabilities().get(task["platform"], {})
    name = cap.get("display_name") or task["platform"]
    return {
        "status": "manual_required",
        "message": f"{name}：{MANUAL_MESSAGE}",
    }


@dataclass
class _SourceTask:
    platform: str
    task_id: str
    unsupported: list[str] = field(default_factory=list)
    status: str = "queued"
    route: str = "keyword"
    message: str = ""
    error: str = ""
    code: str = ""
    file: str | None = None
    results: list[Any] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Search:
    search_id: str
    conditions: dict[str, Any]
    runner: Callable[[dict[str, Any]], dict[str, Any]]
    created_at: float
    sources: dict[str, _SourceTask] = field(default_factory=dict)


def _summary(source: _SourceTask) -> dict[str, Any]:
    """不含岗位明细的来源快照：start / retry / cancel 的返回形状。"""
    return {
        "platform": source.platform,
        "task_id": source.task_id,
        "status": source.status,
        "route": source.route,
        "unsupported": list(source.unsupported),
        "message": source.message,
        "error": source.error,
        "code": source.code,
        "file": source.file,
        "result_count": len(source.results),
    }


def _detail(source: _SourceTask) -> dict[str, Any]:
    return {**_summary(source), "results": copy.deepcopy(source.results)}


class DiscoveryService:
    """进程内多来源检索会话表；实例可被脚本 / 测试直接调用。"""

    def __init__(
        self,
        occupancy: Occupancy | None = None,
        runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self._lock = threading.RLock()
        self._occupancy = occupancy or Occupancy()
        self._runner = runner or default_runner
        self._clock = clock or time.time
        self._seq = itertools.count(1)
        self._searches: dict[str, _Search] = {}
        self._threads: dict[str, threading.Thread] = {}

    # ── 对外接口 ──────────────────────────────────────────────────────────

    def start(
        self,
        conditions: Any,
        runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """按条件快照逐来源启动独立任务，立即返回各来源状态。

        ``runner`` 只作用于本次检索（重试沿用同一个），测试用计数桩注入。
        """
        normalized = normalize_conditions(conditions)
        run = runner or self._runner
        caps = platform_capabilities()

        with self._lock:
            search_id = f"search-{next(self._seq):06d}"
            search = _Search(
                search_id=search_id,
                conditions=normalized,
                runner=run,
                created_at=self._clock(),
            )
            sources: list[_SourceTask] = []
            for platform in normalized["platforms"]:
                source = _SourceTask(
                    platform=platform,
                    task_id=f"disc-{uuid.uuid4().hex[:12]}",
                    unsupported=unsupported_conditions(platform, normalized, caps[platform]),
                )
                if not normalized["query"]:
                    # 手动路线：不调用 runner，不自动搜索；不是失败。
                    source.status = "manual_required"
                    source.route = "manual"
                    source.message = NO_QUERY_MESSAGE
                    if caps[platform].get("requires_keyword_search"):
                        source.message = "该来源只支持关键词检索：" + NO_QUERY_MESSAGE
                search.sources[platform] = source
                sources.append(source)
            self._searches[search_id] = search

        for source in sources:
            if normalized["query"]:
                self._launch(search, source)

        return {
            "search_id": search_id,
            "query": normalized["query"],
            "sources": [_summary(source) for source in sources],
        }

    def retry(self, search_id: str, platforms: list[str] | None = None) -> dict[str, Any]:
        """只重试失败 / 未登录的来源；成功、手动路线与已取消的来源不动。"""
        search = self._require_search(search_id)
        if platforms is not None:
            if not isinstance(platforms, list) or not platforms:
                raise DiscoveryError("INVALID_CONDITIONS", "platforms 必须是非空数组")
            for name in platforms:
                if not isinstance(name, str) or name.strip() not in search.sources:
                    raise DiscoveryError(
                        "SOURCE_NOT_FOUND", f"本次检索没有来源 {name}", status_code=404
                    )

        with self._lock:
            if platforms is None:
                targets = [
                    source
                    for source in search.sources.values()
                    if source.status in RETRYABLE_STATUSES
                ]
            else:
                wanted = [name.strip() for name in platforms]
                targets = [
                    source
                    for name, source in search.sources.items()
                    if name in wanted and source.status in RETRYABLE_STATUSES
                ]
            for source in targets:
                source.cancel = threading.Event()
                source.status = "queued"
                source.route = "keyword"
                source.message = ""
                source.error = ""
                source.code = ""
                source.file = None
                source.results = []

        for source in targets:
            self._launch(search, source)

        return {
            "search_id": search_id,
            "retried": [source.platform for source in targets],
            "sources": [self._summary_locked(s) for s in search.sources.values()],
        }

    def cancel(self, search_id: str, platform: str | None = None) -> dict[str, Any]:
        """取消本次检索；传 ``platform`` 时只停该来源，其他来源照常。"""
        search = self._require_search(search_id)
        if platform is not None and platform not in search.sources:
            raise DiscoveryError(
                "SOURCE_NOT_FOUND", f"本次检索没有来源 {platform}", status_code=404
            )

        with self._lock:
            targets = (
                [search.sources[platform]]
                if platform is not None
                else list(search.sources.values())
            )
            for source in targets:
                if source.status in TERMINAL_STATUSES:
                    continue
                source.cancel.set()
                source.status = "cancelled"
                source.message = "已取消本次来源检索"
            return {
                "search_id": search_id,
                "cancelled": [
                    source.platform
                    for source in targets
                    if source.status == "cancelled"
                ],
                "sources": [self._summary_locked(s) for s in search.sources.values()],
            }

    def results(self, search_id: str) -> dict[str, Any]:
        """本次检索的各来源结果；不读全库，也不混入别的 ``search_id``。"""
        search = self._require_search(search_id)
        with self._lock:
            sources = [search.sources[name] for name in search.conditions["platforms"]]
            detail = [_detail(source) for source in sources]

        flattened: list[Any] = []
        for source, item in zip(sources, detail):
            for job in item["results"]:
                if isinstance(job, dict):
                    entry = dict(job)
                    entry.setdefault("platform", source.platform)
                    flattened.append(entry)
                else:
                    flattened.append(job)
        return {
            "search_id": search_id,
            "conditions": copy.deepcopy(search.conditions),
            "sources": detail,
            "results": flattened,
        }

    def status(self, search_id: str) -> dict[str, Any]:
        """轻量状态快照（GET 轮询用）；不含岗位明细。"""
        search = self._require_search(search_id)
        with self._lock:
            return {
                "search_id": search_id,
                "query": search.conditions["query"],
                "sources": [
                    _summary(search.sources[name])
                    for name in search.conditions["platforms"]
                ],
            }

    def wait(self, search_id: str, timeout: float = 5.0) -> dict[str, Any]:
        """等所有来源离开 queued / running；超时返回当前快照（测试与脚本用）。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            search = self._require_search(search_id)
            with self._lock:
                pending = any(
                    source.status in {"queued", "running"}
                    for source in search.sources.values()
                )
            if not pending or time.monotonic() >= deadline:
                return self.results(search_id)
            time.sleep(0.005)

    # ── 内部实现 ──────────────────────────────────────────────────────────

    def _require_search(self, search_id: str) -> _Search:
        with self._lock:
            search = self._searches.get(str(search_id or "").strip())
        if search is None:
            raise DiscoveryError(
                "SEARCH_NOT_FOUND", f"没有检索 {search_id}", status_code=404
            )
        return search

    def _summary_locked(self, source: _SourceTask) -> dict[str, Any]:
        with self._lock:
            return _summary(source)

    def _launch(self, search: _Search, source: _SourceTask) -> None:
        """占用平台后启动一个来源线程；占用冲突只让该来源失败。"""
        conflict = self._occupancy.acquire(source.platform, source.task_id, "discovery")
        if conflict:
            with self._lock:
                source.status = "failed"
                source.code = "PLATFORM_OCCUPIED"
                source.error = (
                    f"{source.platform} 正被其他任务占用"
                    f"（{conflict.get('kind') or '运行中'}），结束后再试"
                )
            return

        with self._lock:
            if source.cancel.is_set() or source.status == "cancelled":
                # 启动与取消并发：取消先到就让来源保持 cancelled，别再把
                # runner 拉起来。
                self._occupancy.release(source.platform, source.task_id)
                return
            source.status = "running"
            source.route = "keyword"
            thread = threading.Thread(
                target=self._run_source,
                args=(search, source),
                name=f"discovery:{source.task_id}",
                daemon=True,
            )
            self._threads[source.task_id] = thread
        thread.start()

    def _run_source(self, search: _Search, source: _SourceTask) -> None:
        # None 表示 runner 没正常返回（例如 SystemExit 这类 BaseException），
        # 这种情况必须记失败，不能按空结果当成功。
        outcome: dict[str, Any] | None = None
        try:
            if not source.cancel.is_set():
                task = {
                    "search_id": search.search_id,
                    "platform": source.platform,
                    "task_id": source.task_id,
                    "conditions": {
                        key: copy.deepcopy(value)
                        for key, value in search.conditions.items()
                        if key != "platforms"
                    },
                    "cancel": source.cancel,
                }
                try:
                    outcome = search.runner(task) or {}
                except Exception as exc:  # noqa: BLE001 - 来源失败要落状态并留痕
                    outcome = {"status": "failed", "error": str(exc)}
                    # src 不得在模块顶层 import server.*；按约定函数内延迟 import。
                    from server.tracer import tracer

                    tracer.entry(
                        "discovery_service._run_source",
                        "检索来源失败",
                        {
                            "search_id": search.search_id,
                            "platform": source.platform,
                            "exc_type": type(exc).__name__,
                        },
                        scope="error",
                    )
        finally:
            # 先释放占用，再把终态写回去：retry 期间不会被自己上一轮的占用挡住。
            self._occupancy.release(source.platform, source.task_id)
            with self._lock:
                self._threads.pop(source.task_id, None)
                if source.cancel.is_set():
                    source.status = "cancelled"
                elif outcome is None:
                    source.status = "failed"
                    source.code = "RUNNER_ABORTED"
                    source.error = "runner 异常退出，未返回结果"
                else:
                    self._apply_outcome(source, outcome)

    def _apply_outcome(self, source: _SourceTask, outcome: dict[str, Any]) -> None:
        status = outcome.get("status")
        if status not in RUNNER_STATUSES:
            source.status = "failed"
            source.code = "INVALID_RUNNER_STATUS"
            source.error = f"runner 返回了未知状态 {status!r}"
            return
        results = outcome.get("results")
        if results is None:
            results = []
        if not isinstance(results, list):
            source.status = "failed"
            source.code = "INVALID_RUNNER_RESULT"
            source.error = "runner 返回的 results 必须是数组"
            return
        source.status = status
        source.results = results
        source.file = outcome.get("file") or None
        source.message = str(outcome.get("message") or "")
        source.error = str(outcome.get("error") or "")
        source.code = str(outcome.get("code") or "")
        source.route = str(outcome.get("route") or "keyword")
