"""YS-18：技能目录与方法正文按需加载。

技能只声明「匹配方法」和输入/输出模式（ADR-0020 决策 14）。目录本身是
程序内固定常量，``list()`` 不读任何方法正文；只有选中某个技能版本后，
``load_method`` 才读取对应文件并核对 SHA-256。摘要不符或文件缺失时该技能
停用，其他注册项不受影响。

方法文件放在 ``prompts/skills/``（打包后跟可执行文件走）。校验和按
「统一换行后的 UTF-8 文本」计算，避免 Windows/Unix 检出差异导致误报。
"""
from __future__ import annotations

import copy
import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.tool_registry import ToolDeclaration

# 打包（PyInstaller）后 prompts/ 跟着可执行文件走，源码模式在项目根。
# 与 src/ai/prompts.py 的 PROMPTS_DIR 保持同一规则，别让两处算出不同目录。
if getattr(sys, "frozen", False):
    PROMPTS_DIR = os.path.join(
        os.path.dirname(os.path.abspath(sys.executable)), "prompts"
    )
else:
    # 本文件在 src/ 下：上两级是项目根（src/ai/prompts.py 在 src/ai/ 下，
    # 那里是三级；两条路径必须都落到同一个项目根）。
    _PROJECT_DIR = os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))
    )
    PROMPTS_DIR = os.path.join(_PROJECT_DIR, "prompts")

SKILLS_DIR = "skills"


class SkillError(Exception):
    """带稳定错误码的技能失败。API 层按 ``code`` 分支，不解析文案。"""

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
class SkillSpec:
    """一个技能版本的元数据；正文不在启动时读取。"""

    name: str
    version: int
    summary: str
    requires: tuple[ToolDeclaration, ...]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    method_file: str
    method_sha256: str


_SKILL_INPUT = {
    "type": "object",
    "required": [
        "skill",
        "skillVersion",
        "goalId",
        "goalVersion",
        "jobId",
        "taskId",
    ],
    "properties": {
        "skill": {"type": "string"},
        "skillVersion": {"type": "integer"},
        "goalId": {"type": "string"},
        "goalVersion": {"type": "integer"},
        "jobId": {"type": "string"},
        "taskId": {"type": "string"},
    },
    "additionalProperties": False,
}
_SKILL_OUTPUT = {
    "type": "object",
    "required": ["score", "reasons"],
    "properties": {
        "score": {"type": "integer"},
        "reasons": {"type": "array"},
        "unknown": {"type": "array"},
    },
    "additionalProperties": False,
}

# 程序内固定目录：新增技能版本必须同时补方法文件与校验和。
_SKILLS: dict[tuple[str, int], SkillSpec] = {
    ("job.match", 1): SkillSpec(
        name="job.match",
        version=1,
        summary="按目标硬条件与岗位字段给出匹配分、依据和待核实项",
        requires=(
            ToolDeclaration(name="goal.read", version=1),
            ToolDeclaration(name="job.read", version=1),
        ),
        input_schema=_SKILL_INPUT,
        output_schema=_SKILL_OUTPUT,
        method_file="job.match.v1.md",
        method_sha256=(
            "6226ae427d5f9d1441d12dcf4117f78b43e5e72a6c6e5bbef1a5671c247b606b"
        ),
    ),
}


def _public(spec: SkillSpec) -> dict[str, Any]:
    """只暴露目录元数据，不包含方法正文、路径或校验和细节。"""
    return {
        "name": spec.name,
        "version": spec.version,
        "summary": spec.summary,
        "requires": [
            {"name": item.name, "version": item.version}
            for item in spec.requires
        ],
        "input": copy.deepcopy(spec.input_schema),
        "output": copy.deepcopy(spec.output_schema),
    }


def list() -> list[dict[str, Any]]:  # noqa: A001 - 契约名就叫 list
    """技能目录；启动与列目录都不读方法正文。"""
    return [_public(_SKILLS[key]) for key in sorted(_SKILLS)]


def get(name: str, version: int) -> SkillSpec:
    """按名称与版本取声明；未知组合抛 ``SKILL_NOT_FOUND``。"""
    if not isinstance(name, str) or not name.strip():
        raise SkillError("SKILL_NOT_FOUND", "技能名称不存在", status_code=404)
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
    ):
        raise SkillError("SKILL_NOT_FOUND", "技能版本不存在", status_code=404)
    spec = _SKILLS.get((name.strip(), version))
    if spec is None:
        raise SkillError(
            "SKILL_NOT_FOUND",
            f"技能 {name}@{version} 不存在",
            status_code=404,
            extra={"skill": name, "version": version},
        )
    return spec


def _read_text(path: Path) -> str:
    """读取方法正文；独立成函数便于测试统计启动时读取次数。"""
    return path.read_text(encoding="utf-8")


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def method_path(spec: SkillSpec) -> Path:
    return Path(PROMPTS_DIR) / SKILLS_DIR / spec.method_file


def load_method(name: str, version: int) -> str:
    """只在选中该技能版本后读取正文，并核对摘要；失败即停用该技能。"""
    spec = get(name, version)
    path = method_path(spec)
    try:
        text = _read_text(path)
    except OSError as exc:
        raise SkillError(
            "METHOD_MISSING",
            f"技能 {spec.name}@{spec.version} 的方法文件缺失，已停用",
            status_code=503,
            extra={"skill": spec.name, "version": spec.version},
        ) from exc
    digest = hashlib.sha256(
        _normalize(text).encode("utf-8")
    ).hexdigest()
    if digest != spec.method_sha256:
        raise SkillError(
            "METHOD_CHECKSUM",
            f"技能 {spec.name}@{spec.version} 的方法摘要不符，已停用",
            status_code=503,
            extra={
                "skill": spec.name,
                "version": spec.version,
                "expected": spec.method_sha256,
                "actual": digest,
            },
        )
    return text
