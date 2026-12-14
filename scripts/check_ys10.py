"""YS-10 黑盒验收：目标增改暂停、硬条件版本化与重启保留。

只经 HTTP（``fastapi.testclient``）调用 ``/api/goals``，不 import
``src.goal_service``。数据目录由临时 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``
隔离；``--probe`` 子进程用同一数据目录重开 app，验证进程重启后仍能读回。

    python scripts/check_ys10.py            # 人类可读
    python scripts/check_ys10.py --json     # 机器可读
    python scripts/check_ys10.py --probe <goal_id>
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEMO_RESUME_A = "C:/Users/demo/resumes/frontend.pdf"
DEMO_RESUME_B = "C:/Users/demo/resumes/backend.pdf"
MISSING_GOAL_ID = "ys10-missing-goal"


def _require(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _body(response: Any) -> dict:
    try:
        payload = response.json()
    except ValueError as exc:
        raise AssertionError(
            f"响应不是 JSON（HTTP {response.status_code}）：{response.text[:300]}"
        ) from exc
    _require(isinstance(payload, dict), f"响应不是对象：{payload!r}")
    return payload


def _prepare_db() -> None:
    """按 YS-08 的公开入口建库；不碰 goal service 内部状态。"""
    from src.storage.workspace_store import WorkspaceStore

    result = WorkspaceStore().prepare()
    _require(
        result.get("state") in ("ready", "restored"),
        f"工作台库未就绪：{result}",
    )


def _isolate() -> Path:
    """在 import server.config 之前设置目录覆盖，避免读写真实用户数据。"""
    root = Path(tempfile.mkdtemp(prefix="ys10-acceptance-"))
    os.environ["BOSS_DATA_DIR"] = str(root / "data")
    os.environ["BOSS_APPDATA_DIR"] = str(root / "appdata")
    Path(os.environ["BOSS_DATA_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(os.environ["BOSS_APPDATA_DIR"]).mkdir(parents=True, exist_ok=True)
    return root


def _get_goals(client: Any) -> list[dict]:
    response = client.get("/api/goals")
    _require(
        response.status_code == 200,
        f"GET /api/goals 返回 HTTP {response.status_code}：{response.text[:300]}",
    )
    body = _body(response)
    _require(body.get("ok") is True, f"GET /api/goals 失败：{body}")
    goals = body.get("goals")
    _require(isinstance(goals, list), f"GET /api/goals 的 goals 不是数组：{body}")
    return goals


def _find_goal(goals: list[dict], goal_id: str) -> dict:
    for goal in goals:
        if goal.get("id") == goal_id:
            return goal
    raise AssertionError(f"GET /api/goals 找不到目标 {goal_id}")


def _versions(client: Any, goal_id: str) -> list[dict]:
    response = client.get(f"/api/goals/{goal_id}/versions")
    _require(
        response.status_code == 200,
        f"GET /api/goals/{goal_id}/versions 返回 HTTP "
        f"{response.status_code}：{response.text[:300]}",
    )
    body = _body(response)
    _require(body.get("ok") is True, f"版本列表失败：{body}")
    versions = body.get("versions")
    _require(isinstance(versions, list), f"版本列表不是数组：{body}")
    return versions


def _version_numbers(versions: list[dict]) -> list[int]:
    numbers = []
    for item in versions:
        _require(isinstance(item, dict), f"版本项不是对象：{item!r}")
        number = item.get("version")
        _require(isinstance(number, int), f"版本号不是整数：{item!r}")
        _require(isinstance(item.get("created_at"), int), f"版本缺少 created_at：{item!r}")
        numbers.append(number)
    return sorted(numbers)


def _hard_at(versions: list[dict], version: int) -> dict | None:
    for item in versions:
        if item.get("version") == version:
            value = item.get("hard_conditions")
            _require(isinstance(value, dict), f"版本 {version} 的 hard_conditions 不是对象")
            return value
    return None


def _changed_names(changed: Any) -> set[str]:
    """accept 字符串字段名，也 accept 带 field 的对象或子键。"""
    names: set[str] = set()
    if not isinstance(changed, list):
        return names
    for item in changed:
        if isinstance(item, str):
            names.add(item)
        elif isinstance(item, dict):
            for key in ("field", "name", "key"):
                if isinstance(item.get(key), str):
                    names.add(item[key])
            names.update(str(key) for key in item)
    return names


def _create_goal(client: Any, title: str, resume_path: str) -> dict:
    payload = {
        "title": title,
        "platform": "boss",
        "city": "杭州",
        "query": "前端开发",
        "work_mode": "fulltime",
        "resume_path": resume_path,
        "hard_conditions": {"city": "杭州", "salary_min": 20000},
    }
    response = client.post("/api/goals", json=payload)
    body = _body(response)
    _require(
        response.status_code == 200,
        f"POST /api/goals 返回 HTTP {response.status_code}：{body}",
    )
    _require(body.get("ok") is True, f"POST /api/goals 失败：{body}")
    goal = body.get("goal")
    _require(isinstance(goal, dict), f"POST /api/goals 缺少 goal：{body}")
    _require(bool(goal.get("id")), f"goal.id 为空：{goal}")
    _require(isinstance(goal.get("version"), int), f"goal.version 不是整数：{goal}")
    _require(goal.get("status") == "active", f"新目标 status 不是 active：{goal}")
    _require(goal.get("platform") == "boss", f"goal.platform 不是 boss：{goal}")
    _require(
        goal.get("resume_path") == resume_path,
        f"goal.resume_path 未按请求保存：{goal}",
    )
    _require(isinstance(goal.get("created_at"), int), f"goal.created_at 不是整数：{goal}")
    _require(isinstance(goal.get("updated_at"), int), f"goal.updated_at 不是整数：{goal}")
    return goal


def _run_probe(goal_id: str) -> int:
    """子进程模式：同一数据目录重新 import app，读回目标与版本。"""
    try:
        _prepare_db()
        from fastapi.testclient import TestClient

        from server.app import app

        with TestClient(app, raise_server_exceptions=False) as client:
            goal = _find_goal(_get_goals(client), goal_id)
            versions = _versions(client, goal_id)
    except Exception as exc:  # noqa: BLE001 - 探针边界，失败要变成结构化输出
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        )
        return 2

    print(json.dumps({"ok": True, "goal": goal, "versions": versions}, ensure_ascii=False))
    return 0


def _last_json(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _run_probe_subprocess(goal_id: str) -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--probe", goal_id],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    payload = _last_json(completed.stdout)
    _require(
        payload is not None,
        "重启探针没有输出 JSON"
        f"（退出码 {completed.returncode}）：stderr={completed.stderr[-500:]}",
    )
    _require(
        completed.returncode == 0,
        f"重启探针失败（退出码 {completed.returncode}）：{payload}",
    )
    _require(payload.get("ok") is True, f"重启探针读回失败：{payload}")
    return payload


class _Runner:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def check(self, name: str, action: Callable[[], str | None]) -> bool:
        try:
            detail = action()
        except Exception as exc:  # noqa: BLE001 - 验收脚本要收集所有失败项
            self.checks.append(
                {
                    "name": name,
                    "ok": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
            return False
        self.checks.append({"name": name, "ok": True, "detail": detail or ""})
        return True

    def ok(self) -> bool:
        return bool(self.checks) and all(item["ok"] for item in self.checks)


def _write_legacy_config() -> Path:
    data_dir = Path(os.environ["BOSS_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "config.yaml"
    config_path.write_text(
        "start_params:\n"
        "  boss:\n"
        "    count: 37\n"
        "    query: 旧配置哨兵\n"
        "ai:\n"
        "  model: sentinel-model\n",
        encoding="utf-8",
    )
    return config_path


def _run_acceptance(root: Path) -> dict:
    runner = _Runner()
    config_path = _write_legacy_config()
    try:
        _prepare_db()
        from fastapi.testclient import TestClient

        from server.app import app
    except Exception as exc:  # noqa: BLE001 - 启动失败要成为验收结果
        return {
            "ok": False,
            "implemented": None,
            "checks": runner.checks,
            "error": f"启动失败：{type(exc).__name__}: {exc}",
            "data_root": str(root),
        }

    with TestClient(app, raise_server_exceptions=False) as client:
        first = client.get("/api/goals")
        if first.status_code == 404:
            return {
                "ok": False,
                "implemented": False,
                "checks": runner.checks,
                "error": "GET /api/goals 尚未实现（HTTP 404）",
                "data_root": str(root),
            }

        def legacy_user() -> str:
            before = config_path.read_bytes()
            goals = _get_goals(client)
            _require(goals == [], f"旧用户 goals 应为空数组，实际 {goals!r}")
            after = config_path.read_bytes()
            _require(after == before, "GET /api/goals 改写了 config.yaml")
            return "goals=[]，config.yaml 字节未变"

        runner.check("旧用户：GET 返回空数组，不改 config.yaml", legacy_user)

        state: dict[str, Any] = {}

        def create_two_goals() -> str:
            first_goal = _create_goal(client, "目标甲", DEMO_RESUME_A)
            second_goal = _create_goal(client, "目标乙", DEMO_RESUME_B)
            listed = _get_goals(client)
            first_listed = _find_goal(listed, first_goal["id"])
            second_listed = _find_goal(listed, second_goal["id"])
            _require(
                first_listed["resume_path"] == DEMO_RESUME_A,
                f"目标甲简历被覆盖：{first_listed}",
            )
            _require(
                second_listed["resume_path"] == DEMO_RESUME_B,
                f"目标乙简历被覆盖：{second_listed}",
            )
            _require(
                first_listed["platform"] == second_listed["platform"] == "boss",
                f"两目标未共享 platform：{first_listed} / {second_listed}",
            )
            state["first_id"] = first_goal["id"]
            state["first_version"] = first_goal["version"]
            state["first_hard"] = first_goal["hard_conditions"]
            return f"两个目标都在，platform=boss，resume_path={DEMO_RESUME_A} / {DEMO_RESUME_B}"

        runner.check("两个目标共享 platform、各自 resume_path，互不覆盖", create_two_goals)

        def hard_without_confirm() -> str:
            goal_id = state["first_id"]
            before = _versions(client, goal_id)
            first_entry = _find_goal(_get_goals(client), goal_id)
            current_version = first_entry["version"]
            old_hard = first_entry["hard_conditions"]
            new_hard = {"city": "上海", "salary_min": 25000}
            state["first_new_hard"] = new_hard

            response = client.patch(
                f"/api/goals/{goal_id}", json={"hard_conditions": new_hard}
            )
            body = _body(response)
            _require(body.get("ok") is False, f"未确认硬条件却成功：{body}")
            _require(body.get("code") == "NEED_CONFIRM", f"错误码不是 NEED_CONFIRM：{body}")
            _require(
                body.get("current_version") == current_version,
                f"current_version 不对：{body}",
            )
            _require(
                body.get("next_version") == current_version + 1,
                f"next_version 不对：{body}",
            )
            changed = _changed_names(body.get("changed"))
            _require(
                "hard_conditions" in changed or {"city", "salary_min"} & changed,
                f"changed 没指出硬条件：{body}",
            )

            current = _find_goal(_get_goals(client), goal_id)
            _require(
                current["version"] == current_version,
                f"未确认却改了版本：{current}",
            )
            _require(
                current["hard_conditions"] == old_hard,
                f"未确认却改了硬条件：{current}",
            )
            after = _versions(client, goal_id)
            _require(
                _version_numbers(after) == _version_numbers(before),
                f"未确认却新增版本：{before} -> {after}",
            )
            state["hard_base_version"] = current_version
            return (
                f"NEED_CONFIRM，current={current_version}，"
                f"next={current_version + 1}，版本未增"
            )

        runner.check("硬条件无 confirm：NEED_CONFIRM 且数据库无新版本", hard_without_confirm)

        def hard_confirm_once() -> str:
            goal_id = state["first_id"]
            base = state["hard_base_version"]
            old_hard = state["first_hard"]
            new_hard = state["first_new_hard"]
            response = client.patch(
                f"/api/goals/{goal_id}",
                json={"hard_conditions": new_hard, "confirm": True},
            )
            body = _body(response)
            _require(body.get("ok") is True, f"确认后没有成功：{body}")
            goal = body.get("goal")
            _require(isinstance(goal, dict), f"确认响应缺少 goal：{body}")
            _require(goal.get("version") == base + 1, f"版本未 +1：{goal}")
            _require(goal.get("hard_conditions") == new_hard, f"新硬条件未保存：{goal}")

            versions = _versions(client, goal_id)
            _require(_hard_at(versions, base) == old_hard, f"/versions 查不到旧值：{versions}")
            _require(
                _hard_at(versions, base + 1) == new_hard,
                f"/versions 查不到新值：{versions}",
            )
            state["second_version"] = base + 1
            state["second_hard"] = new_hard
            return f"version {base} -> {base + 1}，旧值仍在 /versions"

        runner.check("硬条件 confirm：version+1，/versions 能查到旧值", hard_confirm_once)

        def hard_confirm_again() -> str:
            goal_id = state["first_id"]
            base = state["second_version"]
            newer = {"city": "北京", "salary_min": 30000}
            response = client.patch(
                f"/api/goals/{goal_id}", json={"hard_conditions": newer}
            )
            body = _body(response)
            _require(body.get("ok") is False, f"第二次未确认却成功：{body}")
            _require(body.get("code") == "NEED_CONFIRM", f"第二次错误码不对：{body}")
            _require(body.get("current_version") == base, f"第二次 current_version 不对：{body}")
            _require(body.get("next_version") == base + 1, f"第二次 next_version 不对：{body}")

            response = client.patch(
                f"/api/goals/{goal_id}",
                json={"hard_conditions": newer, "confirm": True},
            )
            body = _body(response)
            _require(body.get("ok") is True, f"第二次确认失败：{body}")
            goal = body.get("goal")
            _require(isinstance(goal, dict), f"第二次确认缺少 goal：{body}")
            _require(goal.get("version") == base + 1, f"第二次版本未 +1：{goal}")

            versions = _versions(client, goal_id)
            _require(
                _hard_at(versions, state["hard_base_version"]) == state["first_hard"],
                f"第一次旧值丢失：{versions}",
            )
            _require(
                _hard_at(versions, state["second_version"]) == state["second_hard"],
                f"第二次旧值丢失：{versions}",
            )
            _require(
                _hard_at(versions, base + 1) == newer,
                f"最新值没进 /versions：{versions}",
            )
            state["third_version"] = base + 1
            state["third_hard"] = newer
            return f"version {base} -> {base + 1}，共两次硬条件确认"

        runner.check("再改一次并确认：version 再 +1", hard_confirm_again)

        def non_hard_change() -> str:
            goal_id = state["first_id"]
            before = _find_goal(_get_goals(client), goal_id)
            before_versions = _version_numbers(_versions(client, goal_id))
            response = client.patch(
                f"/api/goals/{goal_id}",
                json={"title": "目标甲（改）", "city": "苏州"},
            )
            body = _body(response)
            _require(body.get("ok") is True, f"改 title/city 失败：{body}")
            goal = body.get("goal")
            _require(isinstance(goal, dict), f"改 title/city 缺少 goal：{body}")
            _require(goal.get("title") == "目标甲（改）", f"title 未更新：{goal}")
            _require(goal.get("city") == "苏州", f"city 未更新：{goal}")
            _require(goal.get("version") == before["version"], f"非硬条件却增版：{goal}")
            after_versions = _version_numbers(_versions(client, goal_id))
            _require(
                after_versions == before_versions,
                f"非硬条件却新增版本：{before_versions} -> {after_versions}",
            )
            state["final_title"] = "目标甲（改）"
            state["final_city"] = "苏州"
            return f"version 保持 {before['version']}"

        runner.check("只改 title/city（非硬条件）：版本不变", non_hard_change)

        def pause_and_resume() -> str:
            goal_id = state["first_id"]
            before = _find_goal(_get_goals(client), goal_id)
            response = client.patch(f"/api/goals/{goal_id}", json={"status": "paused"})
            body = _body(response)
            _require(body.get("ok") is True, f"暂停失败：{body}")
            paused = body.get("goal")
            _require(isinstance(paused, dict), f"暂停响应缺少 goal：{body}")
            _require(paused.get("status") == "paused", f"暂停后 status 不对：{paused}")
            _require(paused.get("version") == before["version"], f"暂停改了版本：{paused}")

            response = client.patch(f"/api/goals/{goal_id}", json={"status": "active"})
            body = _body(response)
            _require(body.get("ok") is True, f"恢复失败：{body}")
            resumed = body.get("goal")
            _require(isinstance(resumed, dict), f"恢复响应缺少 goal：{body}")
            _require(resumed.get("status") == "active", f"恢复后 status 不对：{resumed}")
            _require(resumed.get("version") == before["version"], f"恢复改了版本：{resumed}")
            state["final_version"] = resumed["version"]
            return f"paused -> active，version 保持 {before['version']}"

        runner.check("暂停 → paused 且版本不变；恢复 → active", pause_and_resume)

        def invalid_status() -> str:
            goal_id = state["first_id"]
            before = _find_goal(_get_goals(client), goal_id)
            response = client.patch(f"/api/goals/{goal_id}", json={"status": "sleeping"})
            _require(response.status_code < 500, f"非法 status 返回 5xx：{response.text[:300]}")
            body = _body(response)
            _require(body.get("ok") is False, f"非法 status 未返回 ok:false：{body}")
            after = _find_goal(_get_goals(client), goal_id)
            _require(after.get("status") == before.get("status"), f"非法 status 改了状态：{after}")
            _require(after.get("version") == before.get("version"), f"非法 status 改了版本：{after}")
            return "status=sleeping 被拒绝，原状态和版本未变"

        runner.check("非法 status：ok:false 且状态不变", invalid_status)

        def unknown_id() -> str:
            response = client.patch(
                f"/api/goals/{MISSING_GOAL_ID}", json={"title": "不存在"}
            )
            _require(response.status_code == 404, f"未知 id PATCH 不是 404：{response.status_code}")
            body = _body(response)
            _require(body.get("ok") is False, f"未知 id PATCH 未返回 ok:false：{body}")

            response = client.get(f"/api/goals/{MISSING_GOAL_ID}/versions")
            _require(
                response.status_code == 404,
                f"未知 id /versions 不是 404：{response.status_code}",
            )
            body = _body(response)
            _require(body.get("ok") is False, f"未知 id /versions 未返回 ok:false：{body}")
            return "PATCH 与 /versions 均 404 + ok:false"

        runner.check("未知 id：404 且 ok:false", unknown_id)

        def restart_keeps_state() -> str:
            payload = _run_probe_subprocess(state["first_id"])
            goal = payload["goal"]
            versions = payload["versions"]
            _require(
                goal.get("version") == state["final_version"],
                f"重启后版本不对：{goal}",
            )
            _require(goal.get("status") == "active", f"重启后状态不对：{goal}")
            _require(
                goal.get("hard_conditions") == state["third_hard"],
                f"重启后硬条件不对：{goal}",
            )
            _require(goal.get("title") == state["final_title"], f"重启后 title 不对：{goal}")
            _require(goal.get("city") == state["final_city"], f"重启后 city 不对：{goal}")
            _require(
                _hard_at(versions, state["hard_base_version"]) == state["first_hard"],
                f"重启后旧版本丢失：{versions}",
            )
            _require(
                _hard_at(versions, state["third_version"]) == state["third_hard"],
                f"重启后最新版本丢失：{versions}",
            )
            return (
                f"新进程读回 id={state['first_id']}，"
                f"version={state['final_version']}，共 {len(versions)} 个快照"
            )

        runner.check("进程重启：目标与版本仍在", restart_keeps_state)

    return {
        "ok": runner.ok(),
        "implemented": True,
        "checks": runner.checks,
        "data_root": str(root),
    }


def _emit(payload: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for check in payload.get("checks", []):
            mark = "PASS" if check.get("ok") else "FAIL"
            detail = f" — {check['detail']}" if check.get("detail") else ""
            print(f"{mark} {check['name']}{detail}")
        if payload.get("error"):
            print(f"ERROR {payload['error']}")
        print(f"数据目录：{payload.get('data_root', '')}")
        print("验收通过" if payload.get("ok") else "验收未通过")
    return 0 if payload.get("ok") else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YS-10 目标版本化黑盒验收")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--probe", metavar="GOAL_ID", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.probe:
        return _run_probe(args.probe)

    root = _isolate()
    payload = _run_acceptance(root)
    if payload.get("ok"):
        shutil.rmtree(root, ignore_errors=True)
    return _emit(payload, args.json)


if __name__ == "__main__":
    sys.exit(main())
