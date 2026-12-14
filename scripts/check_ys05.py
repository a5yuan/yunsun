"""YS-05 自检：平台占用登记 + 采集 / 独立填充互斥。

默认在隔离目录里跑行为断言，服务层用桩替换，不启动真实采集、不联网：

    BOSS_DATA_DIR=D:/tmp/bh-charlie-data BOSS_APPDATA_DIR=D:/tmp/bh-charlie-appdata \
      .venv/Scripts/python.exe scripts/check_ys05.py

``--serve`` 用同一套桩启动 uvicorn :8765，供 curl 证据复现接口行为：

    .venv/Scripts/python.exe scripts/check_ys05.py --serve --seconds 60

为什么用桩：真实采集要连浏览器、会向目标站点发出真实请求，证据脚本必须
零外发。桩只替换 ``run_collection`` / ``dispatch``，HTTP 层、Session、
占用登记表都走真实代码。真实浏览器行为不在本脚本覆盖范围内。
"""
import argparse
import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _isolate() -> None:
    """在 import 应用模块前固定隔离目录，绝不读写真实配置 / 凭据。"""
    os.environ.setdefault("BOSS_DATA_DIR", "D:/tmp/bh-charlie-data")
    os.environ.setdefault("BOSS_APPDATA_DIR", "D:/tmp/bh-charlie-appdata")
    os.environ.setdefault("TRACELINK_ENABLED", "0")


class StubRunner:
    """替换 run_collection：只发状态、等 stop；zhaopin 直接抛异常。"""

    def __init__(self):
        self.started: dict[str, threading.Event] = {}
        self.hold = threading.Event()

    def __call__(self, **kwargs):
        site = kwargs.get("site") or "boss"
        ctrl = kwargs["controller"]
        if site == "zhaopin":
            raise RuntimeError("模拟采集启动失败")
        ctrl.status("running")
        self.started.setdefault(site, threading.Event()).set()
        while not self.hold.is_set() and not ctrl.should_stop():
            time.sleep(0.05)
        ctrl.status("stopped")
        return {"json": None}


class StubDispatch:
    """替换 dispatch：记录参数并等待放行，让 fill 保持运行态。"""

    def __init__(self, hold: threading.Event | None = None):
        self.hold = hold
        self.calls: list[dict] = []

    def __call__(self, items, **kwargs):
        self.calls.append(dict(kwargs))
        if self.hold is not None:
            self.hold.wait(120)
        return {"ok": 0, "failed": 0, "skipped": 0,
                "total": len(items), "outcomes": []}


class _NullTracer:
    def start_scope(self, *_a, **_k):
        pass

    def end_scope(self, *_a, **_k):
        pass

    def entry(self, *_a, **_k):
        pass

    def internal(self, *_a, **_k):
        pass

    def span(self, *args, **kwargs):
        fn = kwargs.get("fn")
        if fn is None and len(args) >= 4:
            fn = args[3]
        return fn()


def _install_stubs(runner: StubRunner, dispatch: StubDispatch):
    from unittest import mock
    import server.session as session_module
    import server.tracer as tracer_module
    import server.app as server_app

    patches = [
        mock.patch.object(session_module, "run_collection", runner),
        mock.patch.object(session_module, "ai_after_collect", mock.Mock()),
        mock.patch.object(session_module, "tracer", _NullTracer()),
        mock.patch.object(tracer_module, "tracer", _NullTracer()),
        mock.patch.object(server_app, "tracer", _NullTracer()),
        mock.patch("src.ai.dispatch.dispatch", dispatch),
    ]
    for patcher in patches:
        patcher.start()
    return patches


def _write_plan(platform: str) -> str:
    from src.config import get_config
    out = get_config("chrome", platform=platform)["output_dir"]
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "ai_plan_demo.json")
    plan = {"summary": {}, "items": [{
        "encrypt_job_id": "e1", "security_id": "", "title": "自检岗位",
        "greeting": "您好", "status": "planned", "dispatch": "todo",
    }]}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False)
    return path


def _wait(predicate, timeout=3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _sha_check() -> None:
    """进程内断言：登记表语义 + 两条 HTTP 入口的行为。"""
    from server import app as server_app
    from server.session import Session
    from src.occupancy import Occupancy

    # 1) 登记表：双击只有一个赢家，跨平台互不影响，旧清理删不掉新登记。
    occ = Occupancy()
    winners = []
    barrier = threading.Barrier(8)
    lock = threading.Lock()

    def attempt(index):
        barrier.wait(2)
        conflict = occ.acquire("boss", f"t{index}", "collect")
        if conflict is None:
            with lock:
                winners.append(index)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    assert len(winners) == 1, f"同平台并发应只有一个赢家，实际 {winners}"
    assert occ.acquire("xhs", "x1", "fill") is None, "跨平台应可并行"
    winner = occ.holder("boss")["task_id"]
    assert occ.release("boss", "not-owner") is False, "错误持有者不能释放"
    assert occ.release("boss", winner) is True
    assert occ.release("boss", winner) is False, "重复释放应无效"
    print("PASS registry: 双击唯一赢家 / 跨平台并行 / 按持有者释放")

    # 2) API：同平台第二次拒绝、跨平台受理、异常退出后释放、采集与填充互斥。
    runner = StubRunner()
    dispatch = StubDispatch()
    patches = _install_stubs(runner, dispatch)
    session = Session()
    occupancy = Occupancy()
    with mock_session(server_app, session, occupancy):
        _write_plan("boss")
        _write_plan("xhs")

        first = server_app.api_start(server_app.StartParams(site="boss", count=2))
        assert first["ok"], first
        assert runner.started["boss"].wait(2), "boss 采集未进入运行态"
        second = server_app.api_start(server_app.StartParams(site="boss", count=2))
        assert not second["ok"] and "采集" in second["error"], second
        other = server_app.api_start(server_app.StartParams(site="xhs", count=2))
        assert other["ok"], other
        assert runner.started["xhs"].wait(2), "xhs 采集未进入运行态"
        print("PASS collect: 同平台第二次拒绝 / 跨平台两路受理")

        # 小红书采集停下（BOSS 继续跑），用来验证「跨平台填充不被 BOSS 拦住」。
        session.stop(other["task_id"])
        assert _wait(lambda: occupancy.holder("xhs") is None), "xhs 停止后占用未释放"

        # 采集在跑时同平台填充被拒，别的平台填充受理。
        blocked = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="boss"))
        assert not blocked["ok"] and "采集" in blocked["error"], blocked
        fill = server_app.api_ai_fill(server_app.AiFillBody(
            file="demo.json", platform="xhs"))
        assert fill["ok"], fill
        assert _wait(lambda: (server_app._fill_state(fill["task_id"]) or {}).get("finished"))
        print("PASS fill: 同平台被采集拦住 / 跨平台受理")

        # 停掉采集，等清理完成释放占用。
        session.stop(first["task_id"])
        assert _wait(lambda: occupancy.holder("boss") is None), "停止后占用未释放"
        retry = server_app.api_start(server_app.StartParams(site="boss", count=2))
        assert retry["ok"], retry
        session.stop(retry["task_id"])

        # 运行异常（zhaopin 桩直接抛）同样按清理完成释放。
        failed = server_app.api_start(server_app.StartParams(site="zhaopin", count=1))
        assert failed["ok"], failed
        assert _wait(lambda: occupancy.holder("zhaopin") is None), "异常退出后占用未释放"
        again = server_app.api_start(server_app.StartParams(site="zhaopin", count=1))
        assert again["ok"], again
        session.stop(again["task_id"])
        print("PASS release: 用户停止 / 运行异常后都能重新启动")

        runner.hold.set()
        for task in list(session.tasks.values()):
            thread = task.get("thread")
            if thread is not None:
                thread.join(3)

    for patcher in reversed(patches):
        patcher.stop()
    print("ALL PASS (in-process)")


class mock_session:
    """临时把 app 的 session / 占用表替换成隔离实例。"""

    def __init__(self, app, session, occupancy):
        self.app, self.session, self.occupancy = app, session, occupancy

    def __enter__(self):
        self._old_session = self.app.session
        self._old_occupancy = self.app._occupancy
        self.app.session = self.session
        self.app._occupancy = self.occupancy
        return self

    def __exit__(self, *_exc):
        self.app.session = self._old_session
        self.app._occupancy = self._old_occupancy


def _serve(seconds: int) -> None:
    import uvicorn
    import server.app as server_app

    runner = StubRunner()
    dispatch = StubDispatch(threading.Event())  # 永不主动放行：保持 fill 运行态
    _install_stubs(runner, dispatch)
    server_app._occupancy.clear()
    _write_plan("boss")
    _write_plan("xhs")

    config = uvicorn.Config(server_app.app, host="127.0.0.1", port=8765,
                            log_level="warning")
    server = uvicorn.Server(config)

    def _stop_later():
        time.sleep(seconds)
        server.should_exit = True

    threading.Thread(target=_stop_later, daemon=True).start()
    print(f"READY http://127.0.0.1:8765 (stub run_collection/dispatch, {seconds}s)",
          flush=True)
    server.run()


def main() -> int:
    parser = argparse.ArgumentParser(description="YS-05 平台占用自检")
    parser.add_argument("--serve", action="store_true", help="启动带桩的 uvicorn")
    parser.add_argument("--seconds", type=int, default=45, help="serve 自动退出秒数")
    args = parser.parse_args()

    _isolate()
    if args.serve:
        _serve(args.seconds)
        return 0
    _sha_check()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
