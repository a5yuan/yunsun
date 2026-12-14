"""YS-08 工作台库自检：prepare / status / restore。

数据根由 ``BOSS_DATA_DIR`` 控制；本脚本不接收任意数据库路径或 SQL。

    python scripts/check_ys08.py prepare
    python scripts/check_ys08.py status
    python scripts/check_ys08.py restore <backup_id> [--force]

成功输出 JSON 到 stdout；``prepare`` / ``restore`` 失败返回退出码 2。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.storage.workspace_store import WorkspaceStore  # noqa: E402


def _print(result: dict) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YS-08 工作台 SQLite 初始化 / 状态 / 恢复")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("prepare", help="建库或升级到发行包最新版本")
    subparsers.add_parser("status", help="只读检查版本与待执行迁移")
    restore = subparsers.add_parser("restore", help="用已验证快照恢复")
    restore.add_argument("backup_id", help="备份目录里的快照编号")
    restore.add_argument("--force", action="store_true", help="允许覆盖快照之后的版本或写入")

    args = parser.parse_args(argv)
    store = WorkspaceStore()
    if args.command == "prepare":
        result = store.prepare()
        _print(result)
        return 0 if result.get("state") in ("ready", "restored") else 2
    if args.command == "status":
        result = store.status()
        _print(result)
        return 0 if result.get("state") not in ("error", "untracked_schema") else 2
    result = store.restore(args.backup_id, force=args.force)
    _print(result)
    return 0 if result.get("state") == "restored" else 2


if __name__ == "__main__":
    sys.exit(main())
