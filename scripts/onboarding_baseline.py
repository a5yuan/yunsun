"""YS-01 新手基线：隔离夹具 + 可复测记录脚本。

``--dry-run`` 只验证夹具和记录流程：不启动 GUI、不联网、不读真实
``%APPDATA%``。真人模式会创建独立的 ``BOSS_DATA_DIR`` / ``BOSS_APPDATA_DIR``，
打印主持指引，交互收集三项任务的计时与观察，再写入
``docs/evidence/ys01-baseline-<timestamp>.md``。

脚本只记录主持人当场听到 / 看到的内容。dry-run 表格里的“失败”“超时”是
自检占位，不是真人数据；任何模式都不替产品补写“已保存 / 已启动”这类结论。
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

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLE_HEADERS = (
    "人次/任务",
    "起止秒/确认秒",
    "步骤/必填名",
    "求助时刻与原话",
    "中断原因/结果",
)
TASK_LIMIT_SECONDS = 180
FAKE_EMAIL = "zhangsan@example.com"
FAKE_NAME = "张三"
FAKE_RESUME_PATH = "C:/Users/demo/resume/zhangsan.md"


@dataclass(frozen=True)
class Task:
    code: str
    title: str
    prompt: str
    start_hint: str
    stop_hint: str


TASKS = (
    Task(
        "T1",
        "首次启动与确认条件",
        "你想在杭州找产品助理，请从桌面打开应用，按你的意愿确认条件并开始找工作。",
        "双击 / 打开应用起计。",
        "看到明确的任务受理或开始状态时停表；没有明确确认入口就记“缺失”。",
    ),
    Task(
        "T2",
        "找出杭州岗位",
        "找出杭州的那条岗位，告诉我公司名。",
        "主持人出示任务起计。",
        "参与者读出岗位详情里的假公司名时停表；上一步失败则单独加载样本，"
        "并在记录里标明重置。",
    ),
    Task(
        "T3",
        "断网后恢复",
        "刚才没成功，请继续，并说说哪些内容还在。",
        "首次报错出现起计。",
        "列表恢复时停表；核对输入是否丢失，记录报错前后的原话。",
    ),
)


@dataclass(frozen=True)
class Workspace:
    root: str
    data_dir: str
    appdata_dir: str
    config_path: str
    jobs_path: str
    appdata_readme: str


@dataclass(frozen=True)
class BaselineRow:
    who: str
    timing: str
    steps: str
    help_text: str
    result: str

    def cells(self) -> tuple[str, str, str, str, str]:
        return (self.who, self.timing, self.steps, self.help_text, self.result)


class TaskAborted(Exception):
    """主持人在某一项任务里主动退出，或输入流结束。"""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass


def _yaml_quote(value: str) -> str:
    """JSON 字符串也是合法 YAML 双引号标量，省掉对 PyYAML 的依赖。"""
    return json.dumps(str(value), ensure_ascii=False)


def _fake_config_text(data_dir: str) -> str:
    output_dir = os.path.join(data_dir, "output")
    return dedent(
        f"""\
        # YS-01 假配置：只用于隔离基线，不含真实凭据。
        # 邮箱固定 example.com，姓名固定 {_yaml_quote(FAKE_NAME)}，
        # 简历 / 演示素材路径固定 C:/Users/demo/...。
        output:
          dir: {_yaml_quote(output_dir)}
        email:
          host: "smtp.example.com"
          port: 465
          user: {_yaml_quote(FAKE_EMAIL)}
          use_tls: true
          sender_name: {_yaml_quote(FAKE_NAME)}
          github: "https://github.com/example-demo"
          demo_video: "C:/Users/demo/demo/ys01-demo.mp4"
          showcase_image: "C:/Users/demo/demo/ys01-showcase.png"
          daily_limit: 1
          min_interval: 0
        ai:
          enabled: false
          resume_path: {_yaml_quote(FAKE_RESUME_PATH)}
          resumes:
            - label: "示例简历"
              path: {_yaml_quote(FAKE_RESUME_PATH)}
          default_resume: "示例简历"
          min_score: 60
        start_params:
          boss:
            site: "boss"
            count: 2
            city: "杭州"
            query: "产品助理"
            keyword_search: true
            browser_type: "chrome"
        """
    )


def _fake_jobs() -> list[dict]:
    """两条完整假岗位；contacts.email 是 email-send 的必需字段。"""
    return [
        {
            "security_id": "sid-ys01-1",
            "encrypt_job_id": "enc-ys01-1",
            "title": "产品助理",
            "company": "杭州示例科技有限公司",
            "salary": "8-12K",
            "location": "杭州·西湖区",
            "base": "杭州",
            "platform": "boss",
            "author": "示例招聘",
            "skills": ["需求分析", "Excel"],
            "jd": "负责产品需求整理、用户访谈和竞品记录。联系邮箱：hr.one@example.com。",
            "contacts": {
                "email": "hr.one@example.com",
                "emails": ["hr.one@example.com"],
            },
            "company_labels": [],
        },
        {
            "security_id": "sid-ys01-2",
            "encrypt_job_id": "enc-ys01-2",
            "title": "产品助理（增长）",
            "company": "杭州样例网络有限公司",
            "salary": "9-13K",
            "location": "杭州·滨江区",
            "base": "杭州",
            "platform": "boss",
            "author": "样例招聘",
            "skills": ["数据分析", "用户增长"],
            "jd": "负责增长活动复盘和用户反馈整理。联系邮箱：hr.two@example.com。",
            "contacts": {
                "email": "hr.two@example.com",
                "emails": ["hr.two@example.com"],
            },
            "company_labels": [],
        },
    ]


def _prepare_workspace(explicit: str) -> Workspace:
    if explicit:
        root = os.path.abspath(explicit)
        if os.path.exists(root):
            if not os.path.isdir(root):
                raise OSError(f"不是目录：{root}")
            if os.listdir(root):
                raise OSError(f"工作目录非空，拒绝覆盖：{root}")
        else:
            os.makedirs(root, exist_ok=False)
    else:
        root = tempfile.mkdtemp(prefix="ys01-baseline-")

    data_dir = os.path.join(root, "data")
    appdata_dir = os.path.join(root, "appdata")
    output_dir = os.path.join(data_dir, "output")
    jobs_dir = os.path.join(output_dir, "boss")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(appdata_dir, exist_ok=True)
    os.makedirs(jobs_dir, exist_ok=True)

    config_path = os.path.join(data_dir, "config.yaml")
    with open(config_path, "w", encoding="utf-8") as fh:
        fh.write(_fake_config_text(data_dir))

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    jobs_path = os.path.join(jobs_dir, f"jobs_{stamp}.json")
    with open(jobs_path, "w", encoding="utf-8") as fh:
        json.dump(_fake_jobs(), fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    appdata_readme = os.path.join(appdata_dir, "README-ys01.txt")
    with open(appdata_readme, "w", encoding="utf-8") as fh:
        fh.write("YS-01 隔离目录：这里没有真实凭据、简历或邮件记录。\n")

    return Workspace(
        root=root,
        data_dir=data_dir,
        appdata_dir=appdata_dir,
        config_path=config_path,
        jobs_path=jobs_path,
        appdata_readme=appdata_readme,
    )


def _md_cell(value: str) -> str:
    text = str(value).replace("\r\n", "\n").replace("\n", "<br>")
    return text.replace("|", "\\|")


def render_markdown_table(rows: list[BaselineRow]) -> str:
    lines = [
        "| " + " | ".join(TABLE_HEADERS) + " |",
        "|" + "|".join("---" for _ in TABLE_HEADERS) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(cell) for cell in row.cells()) + " |")
    return "\n".join(lines)


def _dry_run_rows() -> list[BaselineRow]:
    return [
        BaselineRow(
            "dry-1 / T1 首次启动与确认",
            "0-18 / 12",
            "3 步 / 2 必填：期望城市、期望岗位",
            "无（脚本自检不模拟求助）",
            "脚本自检：写出记录行（未启动 GUI，非真人结论）",
        ),
        BaselineRow(
            "dry-1 / T2 找出杭州岗位",
            "0-180 / —",
            "2 步 / 0 必填",
            "87s：“这里怎么没有结果？”",
            "失败行保留：模拟 180 秒超时（未启动 GUI，非真人结论）",
        ),
        BaselineRow(
            "dry-1 / T3 断网后恢复",
            "0-46 / —",
            "1 步 / 0 必填",
            "35s：“刚才填的还在吗？”",
            "失败行保留：模拟主动退出（未启动 GUI，非真人结论）",
        ),
    ]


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


def _guide(ws: Workspace) -> str:
    tasks = "\n".join(
        f"{task.code} {task.title}\n"
        f"  主持话术：“{task.prompt}”\n"
        f"  起计：{task.start_hint}\n"
        f"  停表：{task.stop_hint}"
        for task in TASKS
    )
    return "\n".join(
        [
            "## 复测指引",
            "",
            "### 启动隔离实例",
            "",
            "在项目根目录打开 PowerShell，执行：",
            "",
            "```powershell",
            f"$env:BOSS_DATA_DIR = {_ps_quote(ws.data_dir)}",
            f"$env:BOSS_APPDATA_DIR = {_ps_quote(ws.appdata_dir)}",
            r".venv\Scripts\python.exe run_gui.py",
            "```",
            "",
            f"假配置：`{ws.config_path}`",
            f"假岗位：`{ws.jobs_path}`（两条，公司名不同）",
            "真实 `%APPDATA%`：本脚本未读取、未写入；GUI 也必须使用上面两个环境变量。",
            "",
            "### 主持规则",
            "",
            "- 主持人只读引号内的话，不演示按钮、不替参与者操作。",
            "- 每次点击或填完一栏计一步。",
            "- 必填项按“留空会被阻断的字段”计数；没有被阻断就不算必填。",
            "- 记录求助的相对秒和原话，不转述、不润色。",
            "- 每项满 180 秒或参与者主动退出即停，失败行保留。",
            "- 只写当场看到 / 听到的结果；不要补写“已保存”“已启动”这类未观察结论。",
            "",
            "### 三项任务与计时点",
            "",
            tasks,
        ]
    )


def _detect_version() -> str:
    path = os.path.join(PROJECT_ROOT, "src", "_version.py")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return "unknown"
    match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    return match.group(1) if match else "unknown"


def _ask(prompt: str, default: str = "", allow_quit: bool = True) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            raw = input(f"{prompt}{suffix}: ").strip()
        except EOFError as exc:
            raise TaskAborted("输入结束（EOF）") from exc
        if allow_quit and raw.lower() in {"q", "quit", "退出"}:
            raise TaskAborted("主动退出")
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
            print("请输入整数秒 / 步数。")
            continue
        if value < 0:
            print("不能是负数。")
            continue
        return value


def _ask_timing() -> tuple[str, int, bool]:
    pattern = re.compile(r"^\s*(\d{1,4})\s*[-–—~至]\s*(\d{1,4})\s*$")
    while True:
        raw = _ask("起止秒（如 0-42；到上限写 0-180）", "0-0")
        match = pattern.match(raw)
        if not match:
            print("格式应为“起始秒-结束秒”，例如 0-42。")
            continue
        start, end = (int(match.group(1)), int(match.group(2)))
        if end < start:
            print("结束秒不能小于起始秒。")
            continue
        clipped = end - start > TASK_LIMIT_SECONDS
        if clipped:
            end = start + TASK_LIMIT_SECONDS
            print(f"超过 {TASK_LIMIT_SECONDS} 秒，按上限截断为 {start}-{end}。")
        confirm = _ask("确认秒（没有确认入口写“缺失”；可空）", "—")
        return f"{start}-{end} / {confirm}", end - start, clipped


def _ask_result(default: str) -> str:
    while True:
        value = _ask(
            "中断原因/结果（只写当场观察；完成/失败/超时/主动退出）",
            default,
        )
        if any(phrase in value for phrase in ("已保存", "已启动")):
            print("不要写“已保存 / 已启动”这类未观察结论；请改成实际看到的状态。")
            continue
        return value


def _collect_task(task: Task, participant: str) -> BaselineRow:
    print(f"\n--- {task.code} {task.title} ---")
    print(f"主持话术：“{task.prompt}”")
    print(f"起计：{task.start_hint}")
    print(f"停表：{task.stop_hint}")

    timing, _elapsed, clipped = _ask_timing()
    steps = _ask_int("步骤数（每次点击或填完一栏计一步）", 0)
    required = _ask("必填项名（逗号分隔；留空被阻断的字段才算）", "无")
    help_text = _ask("求助时刻与原话（如 83s：“…”；没有写“无”）", "无")

    default_result = (
        f"超时 {TASK_LIMIT_SECONDS}s（失败行保留）"
        if clipped
        else "未记录（主持人未填写）"
    )
    result = _ask_result(default_result)
    if clipped:
        if result.startswith("超时"):
            result = result
        else:
            result = (
                f"超时 {TASK_LIMIT_SECONDS}s（失败行保留；"
                f"主持人原话：{result}）"
            )

    return BaselineRow(
        who=f"{participant} / {task.code} {task.title}",
        timing=timing,
        steps=f"{steps} 步 / {required}",
        help_text=help_text,
        result=result,
    )


def _write_evidence(
    ws: Workspace,
    meta: dict[str, str],
    rows: list[BaselineRow],
) -> str:
    evidence_dir = os.path.join(PROJECT_ROOT, "docs", "evidence")
    os.makedirs(evidence_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(evidence_dir, f"ys01-baseline-{stamp}.md")
    suffix = 1
    while os.path.exists(path):
        suffix += 1
        path = os.path.join(evidence_dir, f"ys01-baseline-{stamp}-{suffix}.md")

    table = render_markdown_table(rows)
    content = "\n".join(
        [
            "# YS-01 新手基线记录（真人模式）",
            "",
            "> 本文件只记录主持人当场观察到的内容。未观察到的状态不得补写；",
            "> 失败 / 超时 / 主动退出的行必须保留。",
            "",
            "## 环境",
            "",
            f"- 记录时间：{datetime.now().isoformat(timespec='seconds')}",
            f"- 参与者：{meta['participant']}",
            f"- 应用版本：{meta['version']}",
            f"- 系统：{meta['os']}",
            f"- 屏幕缩放：{meta['scaling']}",
            f"- 主持人：{meta['facilitator']}",
            f"- 现场备注：{meta['notes']}",
            f"- BOSS_DATA_DIR：`{ws.data_dir}`",
            f"- BOSS_APPDATA_DIR：`{ws.appdata_dir}`",
            f"- 假配置：`{ws.config_path}`",
            f"- 假岗位：`{ws.jobs_path}`",
            "",
            _guide(ws),
            "",
            "## 记录表",
            "",
            table,
            "",
            "## 清理",
            "",
            "```powershell",
            _cleanup_text(ws.root),
            "```",
            "",
        ]
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def _run_dry(ws: Workspace) -> int:
    rows = _dry_run_rows()
    table = render_markdown_table(rows)
    table_path = os.path.join(ws.root, "dry-run-table.md")
    with open(table_path, "w", encoding="utf-8") as fh:
        fh.write("# YS-01 dry-run\n\n> dry-run = 脚本自检，不是真人基线\n\n")
        fh.write(table)
        fh.write("\n")

    print("YS-01 新手基线 · dry-run")
    print("dry-run = 脚本自检，不是真人基线")
    print(f"隔离根目录: {ws.root}")
    print(f"BOSS_DATA_DIR: {ws.data_dir}")
    print(f"BOSS_APPDATA_DIR: {ws.appdata_dir}")
    print(f"FAKE_CONFIG: {ws.config_path}")
    print(f"FAKE_JOBS: {ws.jobs_path}")
    print("真实 %APPDATA% 未读取、未写入；本进程只使用上面的临时目录。")
    print()
    print(table)
    print()
    print(f"DRY_RUN_TABLE: {table_path}")
    print("清理：")
    print(_cleanup_text(ws.root))
    return 0


def _run_real(ws: Workspace, participant_arg: str) -> int:
    print("YS-01 新手基线 · 真人模式")
    print("脚本只准备隔离假数据并记录主持人的观察，不启动 GUI、不联网。")
    print()
    print(_guide(ws))
    print()

    try:
        participant = participant_arg or _ask(
            "参与者编号 / 化名（不要写真实姓名）", "P01", allow_quit=False
        )
        version = _ask("应用版本", _detect_version(), allow_quit=False)
        os_name = _ask("系统", platform.platform(), allow_quit=False)
        scaling = _ask("屏幕缩放（如 125%）", "未记录", allow_quit=False)
        facilitator = _ask("主持人（可空）", "未记录", allow_quit=False)
        notes = _ask("现场备注（可空）", "无", allow_quit=False)
    except TaskAborted as exc:
        print(f"未完成环境信息收集：{exc.reason}", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print("\n已中断环境信息收集。", file=sys.stderr)
        return 130
    meta = {
        "participant": participant,
        "version": version,
        "os": os_name,
        "scaling": scaling,
        "facilitator": facilitator,
        "notes": notes,
    }

    rows: list[BaselineRow] = []
    interrupted = False
    for index, task in enumerate(TASKS):
        try:
            rows.append(_collect_task(task, participant))
        except TaskAborted as exc:
            rows.append(
                BaselineRow(
                    who=f"{participant} / {task.code} {task.title}",
                    timing="未记录",
                    steps="未记录",
                    help_text="未记录",
                    result=f"{exc.reason}（失败行保留）",
                )
            )
            if "EOF" in exc.reason:
                interrupted = True
                for rest in TASKS[index + 1:]:
                    rows.append(
                        BaselineRow(
                            who=f"{participant} / {rest.code} {rest.title}",
                            timing="未记录",
                            steps="未记录",
                            help_text="未记录",
                            result="未执行（输入结束；失败行保留）",
                        )
                    )
                break
            print(f"{task.code} 已按主动退出记录，继续下一项。")
        except KeyboardInterrupt:
            interrupted = True
            rows.append(
                BaselineRow(
                    who=f"{participant} / {task.code} {task.title}",
                    timing="未记录",
                    steps="未记录",
                    help_text="未记录",
                    result="主持人中断（Ctrl+C；失败行保留）",
                )
            )
            for rest in TASKS[index + 1:]:
                rows.append(
                    BaselineRow(
                        who=f"{participant} / {rest.code} {rest.title}",
                        timing="未记录",
                        steps="未记录",
                        help_text="未记录",
                        result="未执行（主持人中断；失败行保留）",
                    )
                )
            break

    try:
        path = _write_evidence(ws, meta, rows)
    except OSError as exc:
        print(f"写证据文件失败：{exc}", file=sys.stderr)
        return 1

    print()
    print(f"证据文件：{path}")
    print("清理：")
    print(_cleanup_text(ws.root))
    return 130 if interrupted else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="YS-01 新手基线：隔离假数据、dry-run 自检、真人计时记录"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="不启动 GUI、不联网，生成假配置/假岗位并输出记录表",
    )
    parser.add_argument(
        "--workspace",
        default="",
        help="指定空的隔离根目录；省略时在系统临时目录新建",
    )
    parser.add_argument(
        "--participant",
        default="",
        help="参与者编号 / 化名（真人模式）",
    )
    args = parser.parse_args(argv)
    _configure_stdio()

    try:
        ws = _prepare_workspace(args.workspace)
    except OSError as exc:
        print(f"准备工作目录失败：{exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        return _run_dry(ws)
    return _run_real(ws, args.participant)


if __name__ == "__main__":
    sys.exit(main())
