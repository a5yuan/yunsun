"""YS-07 首轮新手复测：隔离夹具 + 主持记录 + 4/5 发布判定。

目标（工单）：邀请 **5 名从未使用云隼的人**，不给教程、密钥或真实简历，
验证他们能否在 180 秒内独立确认意图并开始。

- 真人模式：为每位参与者创建全新的 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``，
  打印主持话术与计时点，交互记录主持人的当场观察，写入
  ``docs/evidence/ys07-retest-<timestamp>.md``。**不启动 GUI、不联网**。
- ``--dry-run``：只验证夹具与记录流程（五套隔离目录 + 表格列），
  不是真人复测结果，不产生达标判定。
- 判定：至少 4 人独立通过（≤180 秒、未被指导、已看到任务受理/进度）；
  否则「未达标，阻断该体验发布，保留旧入口」。未记录 / 超时 / 被指导均不通过。
- 不覆盖旧记录；每轮复测生成新文件。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from textwrap import dedent

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import onboarding_baseline as base  # noqa: E402  复用隔离夹具与假数据

PROJECT_ROOT = os.path.dirname(_HERE)
EVIDENCE_DIR = os.path.join(PROJECT_ROOT, "docs", "evidence")
PARTICIPANTS = ("P01", "P02", "P03", "P04", "P05")
PASS_NEEDED = 4
TASK_LIMIT_SECONDS = 180
TABLE_HEADERS = ("编号", "确认秒/开始秒", "步骤/必填数", "卡点原话/提示", "独立通过")
AUX_HEADERS = ("编号", "空列表回应", "断网重试保留输入", "未登录说明", "备注")
MAIN_PROMPT = "你想在杭州找产品助理，请从桌面打开应用，按你的意愿确认条件并开始找工作。"
HELP_REPLY = "请按你的理解操作"
NO_HELP = {"", "无", "无求助", "—", "-", "none", "n/a"}


@dataclass(frozen=True)
class RetestRow:
    pid: str
    timing: str
    steps: str
    blocker: str
    passed: str

    def cells(self) -> tuple[str, str, str, str, str]:
        return (self.pid, self.timing, self.steps, self.blocker, self.passed)


@dataclass(frozen=True)
class AuxRow:
    pid: str
    empty_reply: str
    retry_keeps_input: str
    login_hint: str
    note: str

    def cells(self) -> tuple[str, str, str, str, str]:
        return (self.pid, self.empty_reply, self.retry_keeps_input, self.login_hint, self.note)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass


def _md_cell(value: str) -> str:
    text = str(value).replace("\r\n", "\n").replace("\n", "<br>")
    return text.replace("|", "\\|")


def render_table(headers: tuple[str, ...], rows: list) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(cell) for cell in row.cells()) + " |")
    return "\n".join(lines)


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _cleanup_text(root: str) -> str:
    return dedent(
        f"""\
        Remove-Item -LiteralPath {_ps_quote(root)} -Recurse -Force
        Remove-Item Env:BOSS_DATA_DIR -ErrorAction SilentlyContinue
        Remove-Item Env:BOSS_APPDATA_DIR -ErrorAction SilentlyContinue
        """
    ).strip()


def prepare_workspace(pid: str, root_base: str = "") -> base.Workspace:
    """每位参与者一套全新的隔离目录；只写假数据，不读真实 %APPDATA%。"""
    if root_base:
        root = os.path.join(os.path.abspath(root_base), pid)
        if os.path.exists(root):
            if not os.path.isdir(root):
                raise OSError(f"不是目录：{root}")
            if os.listdir(root):
                raise OSError(f"工作目录非空，拒绝覆盖：{root}")
        else:
            os.makedirs(root, exist_ok=False)
    else:
        root = tempfile.mkdtemp(prefix=f"ys07-retest-{pid}-")

    data_dir = os.path.join(root, "data")
    appdata_dir = os.path.join(root, "appdata")
    output_dir = os.path.join(data_dir, "output")
    jobs_dir = os.path.join(output_dir, "boss")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(appdata_dir, exist_ok=True)
    os.makedirs(jobs_dir, exist_ok=True)

    config_path = os.path.join(data_dir, "config.yaml")
    with open(config_path, "w", encoding="utf-8") as fh:
        fh.write(base._fake_config_text(data_dir).replace("YS-01", "YS-07"))

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    jobs_path = os.path.join(jobs_dir, f"jobs_{stamp}.json")
    with open(jobs_path, "w", encoding="utf-8") as fh:
        json.dump(base._fake_jobs(), fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    appdata_readme = os.path.join(appdata_dir, "README-ys07.txt")
    with open(appdata_readme, "w", encoding="utf-8") as fh:
        fh.write("YS-07 隔离目录：这里没有真实凭据、简历或邮件记录。\n")

    return base.Workspace(
        root=root,
        data_dir=data_dir,
        appdata_dir=appdata_dir,
        config_path=config_path,
        jobs_path=jobs_path,
        appdata_readme=appdata_readme,
    )


def guide_text(ws: base.Workspace) -> str:
    return "\n".join(
        [
            "### 本参与者的隔离实例",
            "",
            "在项目根目录打开 PowerShell，执行（每位参与者都用全新的目录）：",
            "",
            "```powershell",
            f"$env:BOSS_DATA_DIR = {_ps_quote(ws.data_dir)}",
            f"$env:BOSS_APPDATA_DIR = {_ps_quote(ws.appdata_dir)}",
            r".venv\Scripts\python.exe run_gui.py",
            "```",
            "",
            f"- 假配置：`{ws.config_path}`（邮箱 example.com、姓名 {base._FAKE_NAME}、简历 C:/Users/demo/...）",
            f"- 假岗位：`{ws.jobs_path}`（两条，公司名不同）",
            "- 不提供教程、密钥或真实简历；真实 `%APPDATA%` 本脚本未读取、未写入。",
            "",
            "### 主任务（只读这一个问题）",
            "",
            f"“{MAIN_PROMPT}”",
            "",
            "- 双击 / 打开应用起计，**风险告知和等待时间都计入**。",
            "- 参与者求助时只答：“" + HELP_REPLY + "”。记录原话与停留页面。",
            "- 观察到 `POST /api/start` 回 `{\"ok\":true,\"task_id\":\"t1\"}` 且界面出现任务进度才登记“开始秒”。",
            "  **只保存参数不算开始。**",
            "- 满 180 秒到点停止评分；主动放弃也保留该行（不通过）。",
            "- 被指导、超时、未启动、缺确认入口、未记录均不通过。",
            "",
            "### 评分后辅助核对（不计入主任务时间）",
            "",
            "依次模拟空列表、断网、未登录，逐次问：“发生了什么？接下来怎么办？”",
            "核对重试是否保留已填输入；把参与者的原话填进辅助表。",
        ]
    )


def has_help(help_text: str) -> bool:
    return str(help_text).strip().lower() not in NO_HELP


def parse_start(raw: str) -> int | None:
    text = str(raw).strip()
    if re.fullmatch(r"\d{1,4}", text):
        return int(text)
    return None


def evaluate(
    confirm_raw: str,
    start_raw: str,
    help_text: str,
    independent: bool,
) -> tuple[bool, str]:
    """独立通过必须同时满足：确认非缺失、开始秒 ≤180、未被指导、主持人判独立。"""
    reasons: list[str] = []
    start = parse_start(start_raw)
    if start is None:
        reasons.append("未启动")
    elif start > TASK_LIMIT_SECONDS:
        reasons.append(f"超时（{start}s > {TASK_LIMIT_SECONDS}s）")
    if str(confirm_raw).strip() in {"", "缺失", "—", "-"}:
        reasons.append("缺确认入口")
    if has_help(help_text):
        reasons.append("被指导")
    if not independent:
        reasons.append("主持人未判独立完成")
    if reasons:
        return False, "不通过（" + "；".join(reasons) + "）"
    return True, "通过"


def verdict(passed_count: int, total: int = len(PARTICIPANTS)) -> str:
    if total != len(PARTICIPANTS):
        return f"未达标（样本 {total} 人，不足 {len(PARTICIPANTS)} 人）"
    if passed_count >= PASS_NEEDED:
        return f"达标（{passed_count}/{total} 独立通过，门槛 {PASS_NEEDED}/{total}）"
    return f"未达标（{passed_count}/{total} 独立通过，门槛 {PASS_NEEDED}/{total}）"


def _ask(prompt: str, default: str = "", allow_quit: bool = True) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            raw = input(f"{prompt}{suffix}: ").strip()
        except EOFError as exc:
            raise base.TaskAborted("输入结束（EOF）") from exc
        if allow_quit and raw.lower() in {"q", "quit", "退出"}:
            raise base.TaskAborted("主动退出")
        if raw:
            return raw
        if default:
            return default
        print("不能为空；没有就写“无”或“未记录”。")


def _ask_int(prompt: str, default: int) -> int:
    while True:
        raw = _ask(prompt, str(default))
        try:
            value = int(raw)
        except ValueError:
            print("请输入整数。")
            continue
        if value < 0:
            print("不能是负数。")
            continue
        return value


def _ask_yes_no(prompt: str, default: str = "n") -> bool:
    while True:
        raw = _ask(prompt, default).strip().lower()
        if raw in {"y", "yes", "是", "1", "true"}:
            return True
        if raw in {"n", "no", "否", "0", "false"}:
            return False
        print("请输入 y 或 n。")


def _collect_main(pid: str) -> RetestRow:
    print(f"\n=== {pid} 主任务 ===")
    print(f"主持话术：“{MAIN_PROMPT}”")
    print(f"求助时只答：“{HELP_REPLY}”；满 {TASK_LIMIT_SECONDS}s 到点停止评分。")
    confirm_raw = _ask("确认秒（看到确认页 / 点确认的秒；没有确认入口写“缺失”）", "缺失")
    start_raw = _ask("开始秒（看到任务受理/进度的秒；未启动写“未启动”）", "未启动")
    steps = _ask_int("步骤数（每次点击或填完一栏计一步）", 0)
    required = _ask("必填项数（留空会被阻断的字段才算）", "未记录")
    help_text = _ask("卡点原话/提示（如 83s：“…”；没有写“无”）", "无")
    independent = _ask_yes_no("主持人判定：是否独立完成且已在 180s 内看到任务进度？(y/n)", "n")
    passed, reason = evaluate(confirm_raw, start_raw, help_text, independent)
    if independent and not passed:
        print(f"注意：选择了 y 但不满足独立通过条件 → 已按「{reason}」记不通过。")
    return RetestRow(
        pid=pid,
        timing=f"{confirm_raw} / {start_raw}",
        steps=f"{steps} 步 / {required}",
        blocker=help_text,
        passed=reason,
    )


def _collect_aux(pid: str) -> AuxRow:
    print(f"\n=== {pid} 评分后辅助核对（不计入主任务时间）===")
    empty = _ask("空列表：问“发生了什么？接下来怎么办？”记录原话", "未记录")
    retry = _ask("断网：首次报错后恢复，重试是否保留输入（是/否/未记录）", "未记录")
    login = _ask("未登录：说明原因与下一步的原话", "未记录")
    note = _ask("备注（停留页面等；可空）", "无")
    return AuxRow(pid, empty, retry, login, note)


def _unique_evidence_path(stamp: str) -> str:
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    path = os.path.join(EVIDENCE_DIR, f"ys07-retest-{stamp}.md")
    suffix = 1
    while os.path.exists(path):
        suffix += 1
        path = os.path.join(EVIDENCE_DIR, f"ys07-retest-{stamp}-{suffix}.md")
    return path


def write_evidence(
    meta: dict[str, str],
    rows: list[RetestRow],
    aux_rows: list[AuxRow],
    workspaces: list[base.Workspace],
) -> str:
    """写完整个证据文件；不覆盖旧记录（时间戳命名 + 重名后缀）。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = _unique_evidence_path(stamp)
    passed_count = sum(1 for row in rows if row.passed == "通过")
    verdict_text = verdict(passed_count, len(rows))
    content = "\n".join(
        [
            "# YS-07 首轮新手复测记录",
            "",
            "> 只记录主持人当场听到 / 看到的内容。未观察到的状态不补写；",
            "> 超时、被指导、未启动、主动退出的行保留且不通过。",
            "",
            "## 环境",
            "",
            f"- 记录时间：{datetime.now().isoformat(timespec='seconds')}",
            f"- 构建号：{meta['version']}",
            f"- 系统：{meta['os']}",
            f"- 屏幕缩放：{meta['scaling']}",
            f"- 主持人：{meta['facilitator']}",
            f"- 现场备注：{meta['notes']}",
            f"- 参与者：{', '.join(meta['participants'])}（{len(rows)} 人）",
            "- 前提：从未使用过云隼；不提供教程、密钥或真实简历；每人全新隔离目录。",
            "",
            "## 主持指引",
            "",
            guide_text(workspaces[0]) if workspaces else "",
            "",
            "## 主任务记录（180 秒门槛）",
            "",
            render_table(TABLE_HEADERS, rows),
            "",
            "## 辅助核对（空列表 / 断网 / 未登录；不计入主任务时间）",
            "",
            render_table(AUX_HEADERS, aux_rows),
            "",
            "## 发布判定",
            "",
            f"**{verdict_text}**",
            "",
            "规则：至少 4 人在 180 秒内独立确认意图并开始才达标；否则阻断该体验发布，保留旧入口。",
            "",
            "## 修复清单（未达标时填写；按页面 / 复现步骤 / 影响人数 / 修复责任人 / 回归用例）",
            "",
            "| 页面 | 复现步骤 | 影响人数 | 修复责任人 | 回归用例 |",
            "|---|---|---|---|---|",
            "| — | — | — | — | — |",
            "",
            "修复后另招 5 人同法复测，不覆盖本记录。",
            "",
            "## 清理",
            "",
            "```powershell",
        ]
        + [_cleanup_text(ws.root) for ws in workspaces]
        + ["```", ""]
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def _dry_run_rows() -> list[RetestRow]:
    return [
        RetestRow(
            pid,
            "0-20 / 12",
            "3 步 / 2",
            "无（脚本自检不模拟真人）",
            "脚本自检（不计入真人达标）",
        )
        for pid in PARTICIPANTS
    ]


def run_dry(root_base: str) -> int:
    workspaces = [prepare_workspace(pid, root_base) for pid in PARTICIPANTS]
    rows = _dry_run_rows()
    table = render_table(TABLE_HEADERS, rows)
    table_path = os.path.join(os.path.dirname(workspaces[0].root), "ys07-dry-run-table.md")
    with open(table_path, "w", encoding="utf-8") as fh:
        fh.write("# YS-07 dry-run\n\n> dry-run = 脚本自检，不是真人复测结果；不产生达标判定。\n\n")
        fh.write(table)
        fh.write("\n")

    print("YS-07 首轮新手复测 · dry-run")
    print("dry-run = 脚本自检，不是真人复测结果；不产生达标判定")
    print(f"隔离目录数: {len(workspaces)}（P01-P05，每人一套全新 BOSS_DATA_DIR / BOSS_APPDATA_DIR）")
    for ws in workspaces:
        print(f"  {os.path.basename(ws.root)}: {ws.root}")
    print("真实 %APPDATA% 未读取、未写入；本进程只使用上面的临时目录。")
    print()
    print(table)
    print()
    print(f"DRY_RUN_TABLE: {table_path}")
    print("清理：")
    for ws in workspaces:
        print(_cleanup_text(ws.root))
    return 0


def run_real(root_base: str) -> int:
    print("YS-07 首轮新手复测（真人模式）")
    print("脚本只准备隔离假数据并记录主持人的当场观察，不启动 GUI、不联网。")
    print("前提：5 名从未使用过云隼的人；不给教程、密钥或真实简历。")
    print()

    try:
        version = _ask("构建号", base._detect_version(), allow_quit=False)
        os_name = _ask("系统", platform.platform(), allow_quit=False)
        scaling = _ask("屏幕缩放（如 125%）", "未记录", allow_quit=False)
        facilitator = _ask("主持人（可空）", "未记录", allow_quit=False)
        notes = _ask("现场备注（可空）", "无", allow_quit=False)
    except (base.TaskAborted, KeyboardInterrupt) as exc:
        print(f"\n未完成环境信息收集：{exc}", file=sys.stderr)
        return 130

    meta = {
        "version": version,
        "os": os_name,
        "scaling": scaling,
        "facilitator": facilitator,
        "notes": notes,
        "participants": ", ".join(PARTICIPANTS),
    }
    workspaces: list[base.Workspace] = []
    rows: list[RetestRow] = []
    aux_rows: list[AuxRow] = []

    for pid in PARTICIPANTS:
        try:
            ws = prepare_workspace(pid, root_base)
        except OSError as exc:
            print(f"{pid} 准备工作目录失败：{exc}", file=sys.stderr)
            rows.append(RetestRow(pid, "未开始", "未开始", "工作目录准备失败", "不通过（未开始）"))
            aux_rows.append(AuxRow(pid, "未记录", "未记录", "未记录", "未开始"))
            continue
        workspaces.append(ws)
        print("\n" + "=" * 72)
        print(f"参与者 {pid}：请为 TA 打开全新的隔离实例")
        print("=" * 72)
        print(guide_text(ws))
        print()

        try:
            rows.append(_collect_main(pid))
            aux_rows.append(_collect_aux(pid))
        except base.TaskAborted as exc:
            rows.append(
                RetestRow(pid, "未记录", "未记录", f"{exc.reason}（失败行保留）", "不通过（主动退出）")
            )
            aux_rows.append(AuxRow(pid, "未记录", "未记录", "未记录", f"{exc.reason}"))
            print(f"{pid} 已按主动退出记录（不通过），继续下一位。")
        except KeyboardInterrupt:
            rows.append(RetestRow(pid, "未记录", "未记录", "主持人中断（失败行保留）", "不通过（中断）"))
            aux_rows.append(AuxRow(pid, "未记录", "未记录", "未记录", "主持人中断"))
            for rest in PARTICIPANTS[len(rows):]:
                rows.append(RetestRow(rest, "未记录", "未记录", "未执行（主持中断）", "不通过（未执行）"))
                aux_rows.append(AuxRow(rest, "未记录", "未记录", "未记录", "未执行"))
            break

    if not workspaces:
        print("没有任何参与者完成工作目录准备，无法写证据。", file=sys.stderr)
        return 1

    try:
        path = write_evidence(meta, rows, aux_rows, workspaces)
    except OSError as exc:
        print(f"写证据文件失败：{exc}", file=sys.stderr)
        return 1

    passed_count = sum(1 for row in rows if row.passed == "通过")
    print()
    print(f"证据文件：{path}")
    print(f"判定：{verdict(passed_count, len(rows))}")
    print("清理：")
    for ws in workspaces:
        print(_cleanup_text(ws.root))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="YS-07 首轮新手复测：5 人隔离环境、主持记录与 4/5 发布判定"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只验证夹具与记录流程，不是真人复测结果、不产生达标判定",
    )
    parser.add_argument(
        "--root",
        default="",
        help="隔离目录的父目录（会创建 P01..P05 五个子目录）；省略时用系统临时目录",
    )
    args = parser.parse_args(argv)
    _configure_stdio()
    if args.root:
        os.makedirs(args.root, exist_ok=True)
    if args.dry_run:
        try:
            return run_dry(args.root)
        except OSError as exc:
            print(f"准备工作目录失败：{exc}", file=sys.stderr)
            return 2
    return run_real(args.root)


if __name__ == "__main__":
    sys.exit(main())
