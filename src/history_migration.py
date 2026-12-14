"""YS-09-A：旧岗位与复核历史的只读检查与候选区导入。

边界：

- ``inspect`` 只扫描 ``output/{platform}/jobs_*.json`` 和
  ``output/{platform}/tracking.json``，不建库、不写库、不删源文件。
- ``stage`` 只写 ``jobs`` / ``job_occurrences`` / ``job_reviews`` 候选区，
  不写 ``history_route``，不做切换、回退和跨进程单写锁（YS-09-B）。
- BOSS 的稳定标识是 ``encrypt_job_id``；只有易变的 ``security_id`` 时
  列入 ``unrecognized`` 待核实，不猜、不导入。

表结构由 ``src/storage/migrations/0003_history.sql`` 提供，必须经
:meth:`WorkspaceStore.prepare` 应用，不绕开 YS-08 的锁、备份与版本校验。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src import app_paths
from src.storage.workspace_store import (
    BUSY_TIMEOUT_MS,
    DB_FILENAME,
    WorkspaceStore,
)
from src.tracking import VALID_STATUS

# 只把这组字段写进岗位快照；凭据、登录态和易变 ID 一律不带入。
JOB_FIELD_WHITELIST = (
    "title",
    "salary",
    "company",
    "location",
    "area",
    "experience",
    "degree",
    "address",
    "skills",
    "welfare",
    "job_labels",
    "company_labels",
    "company_stage",
    "company_scale",
    "industry",
    "boss_name",
    "boss_title",
    "boss_active",
    "jd",
    "company_intro",
    "url",
    "platform",
    "collected_at",
)

# tracking.json 里允许进入 job_reviews.review_json 的复核字段。
REVIEW_FIELD_WHITELIST = (
    "status",
    "note",
    "updated_at",
    "reply_kind",
    "reply_label",
    "replied_at",
)

# 旧口径：shortlisted 是「已标记 / 草稿待投」，applied 才是明确提交。
_DRAFTED_STATUSES = {"shortlisted"}
_SUBMITTED_STATUSES = {"applied"}
_READ_ERROR = object()


class HistoryError(Exception):
    """带稳定错误码的历史导入失败。API 层按 ``code`` 分支，不解析文案。"""

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        status_code: int = 400,
    ):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.status_code = status_code


@dataclass
class SourceJob:
    platform: str
    source_id: str
    job_id: str
    title: str
    fields: dict[str, Any]
    occurrences: list[tuple[str, int]] = field(default_factory=list)
    drafted: int = 0
    submitted: int = 0
    review: dict[str, Any] = field(default_factory=dict)


@dataclass
class Scan:
    files: list[dict[str, Any]] = field(default_factory=list)
    jobs: dict[tuple[str, str], SourceJob] = field(default_factory=dict)
    unrecognized: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    batch_id: str = ""
    platforms: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Target:
    jobs: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    occurrences_by_job: dict[str, set[tuple[str, int]]] = field(default_factory=dict)
    reviews: dict[str, dict[str, Any]] = field(default_factory=dict)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _job_id(platform: str, source_id: str) -> str:
    """平台 + 稳定键生成可复用的内部 ID；跨平台相同来源 ID 不合并。"""
    payload = f"{platform}\0{source_id}".encode("utf-8")
    return "job-" + hashlib.sha256(payload).hexdigest()[:24]


def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {key: job[key] for key in JOB_FIELD_WHITELIST if key in job}


def _review_from_record(record: dict[str, Any]) -> tuple[int, int, dict[str, Any]]:
    status = str(record.get("status") or "")
    if status not in VALID_STATUS:
        raise ValueError(f"非法状态: {status!r}")
    drafted = 1 if status in _DRAFTED_STATUSES else 0
    submitted = 1 if status in _SUBMITTED_STATUSES else 0
    review = {
        key: record[key]
        for key in REVIEW_FIELD_WHITELIST
        if key in record
    }
    return drafted, submitted, review


class HistoryMigration:
    """历史导入服务；实例不保存路径，调用时再解析数据根。"""

    def __init__(self, output_dir: str | os.PathLike | None = None):
        self._output_dir = os.fspath(output_dir) if output_dir is not None else None

    def _root(self) -> Path:
        return Path(app_paths.data_root())

    def _output_root(self) -> Path:
        if self._output_dir is not None:
            return Path(self._output_dir)
        return Path(app_paths.default_output_dir())

    def inspect(self) -> dict[str, Any]:
        """只读扫描源文件，并与当前候选库做双向比对。"""
        scan = self._scan()
        target = self._load_target()
        diffs = self._diff(scan, target)
        can_switch = bool(scan.jobs) and not diffs \
            and not scan.unrecognized and not scan.errors
        return {
            "batch_id": scan.batch_id,
            "writer": "legacy",
            "checked_at": int(time.time()),
            "platforms": scan.platforms,
            "files": scan.files,
            "jobs": len(scan.jobs),
            "unrecognized": scan.unrecognized,
            "diffs": diffs,
            "can_switch": can_switch,
        }

    def stage(self, batch_id: str) -> dict[str, Any]:
        """把 ``batch_id`` 对应的快照幂等写入候选区。

        只处理该快照：源文件在 inspect 之后发生变化时返回 ``SOURCE_CHANGED``，
        不把两个版本的记录拼在一起。重复 stage 同一批会整体替换候选区，
        岗位数、出现次数和复核状态完全一致。
        """
        scan = self._scan()
        if scan.errors:
            raise HistoryError(
                "SOURCE_UNREADABLE",
                "；".join(scan.errors),
                status_code=409,
            )
        if not any(item.get("kind") == "jobs" for item in scan.files):
            raise HistoryError("NO_SOURCE", "没有找到可导入的 jobs_*.json")
        if not batch_id:
            raise HistoryError("INVALID_BATCH", "缺少 batch_id")
        if batch_id != scan.batch_id:
            raise HistoryError(
                "SOURCE_CHANGED",
                "源文件在检查后发生变化，请重新检查历史",
                status_code=409,
            )

        prepared = WorkspaceStore().prepare()
        if prepared.get("state") not in ("ready", "restored"):
            raise HistoryError(
                "WORKSPACE_NOT_READY",
                str(prepared.get("error") or prepared.get("state") or ""),
                status_code=503,
            )

        db_path = self._root() / DB_FILENAME
        now = int(time.time())
        connection = None
        try:
            connection = sqlite3.connect(
                str(db_path),
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys = ON")
            enabled = connection.execute("PRAGMA foreign_keys").fetchone()
            if not enabled or enabled[0] != 1:
                raise HistoryError("FOREIGN_KEYS_OFF", "无法开启外键", status_code=500)
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                route = connection.execute(
                    "SELECT writer FROM history_route WHERE singleton = 1"
                ).fetchone()
                if route is not None and route["writer"] == "sqlite":
                    raise HistoryError(
                        "ALREADY_ACTIVE",
                        "工作台已切换到 SQLite，不能再覆盖候选区",
                        status_code=409,
                    )

                connection.execute("DELETE FROM job_reviews")
                connection.execute("DELETE FROM job_occurrences")
                connection.execute("DELETE FROM jobs")

                for job in sorted(
                    scan.jobs.values(),
                    key=lambda item: (item.platform, item.source_id),
                ):
                    connection.execute(
                        "INSERT INTO jobs(id, platform, source_id, title, updated_at) "
                        "VALUES(?, ?, ?, ?, ?)",
                        (job.job_id, job.platform, job.source_id, job.title, now),
                    )
                    fields_json = _dump(job.fields)
                    for file_key, row_no in sorted(job.occurrences):
                        connection.execute(
                            "INSERT INTO job_occurrences("
                            "file_key, row_no, job_id, fields_json"
                            ") VALUES(?, ?, ?, ?)",
                            (file_key, row_no, job.job_id, fields_json),
                        )
                    connection.execute(
                        "INSERT INTO job_reviews("
                        "job_id, drafted, submitted, review_json, updated_at"
                        ") VALUES(?, ?, ?, ?, ?)",
                        (
                            job.job_id,
                            job.drafted,
                            job.submitted,
                            _dump(job.review),
                            now,
                        ),
                    )

                foreign_keys = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if foreign_keys:
                    raise HistoryError(
                        "FOREIGN_KEY_CHECK_FAILED",
                        f"候选区外键检查失败: {foreign_keys[:5]}",
                        status_code=500,
                    )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
        except HistoryError:
            raise
        except sqlite3.Error as exc:
            raise HistoryError(
                "DB_ERROR",
                f"写入候选区失败: {exc}",
                status_code=500,
            ) from exc
        finally:
            if connection is not None:
                connection.close()

        return {
            "batch_id": scan.batch_id,
            "staged": [item["file"] for item in scan.files],
            "jobs": len(scan.jobs),
            "occurrences": sum(len(job.occurrences) for job in scan.jobs.values()),
            "unrecognized": len(scan.unrecognized),
            "platforms": scan.platforms,
        }

    # ── 扫描 ──────────────────────────────────────────────────────────

    def _scan(self) -> Scan:
        scan = Scan()
        platform_sources = self._platform_sources()
        for platform, job_paths, tracking_path in platform_sources:
            for path in job_paths:
                self._scan_jobs_file(scan, platform, path)
            if tracking_path is not None:
                self._scan_tracking_file(scan, platform, tracking_path)

        tracking_entries = [
            item for item in scan.unrecognized if item.get("kind") == "tracking"
        ]
        for entry in tracking_entries:
            key = str(entry.get("key") or "")
            platform = str(entry.get("platform") or "")
            job = scan.jobs.get((platform, key))
            if job is not None and "record" in entry:
                try:
                    drafted, submitted, review = _review_from_record(entry["record"])
                except ValueError:
                    continue
                job.drafted = drafted
                job.submitted = submitted
                job.review = review
                scan.unrecognized.remove(entry)

        # 只有 security_id 的旧岗位已被列为待核实；它对应的 tracking 键
        # 不再重复报成孤立项，但两者都会继续阻断切换。
        security_ids = {
            str(item.get("security_id") or "")
            for item in scan.unrecognized
            if item.get("kind") == "job"
        }
        kept: list[dict[str, Any]] = []
        for item in scan.unrecognized:
            if item.get("kind") == "tracking" and str(item.get("key") or "") in security_ids:
                continue
            kept.append(item)
        scan.unrecognized = kept

        counts: dict[str, int] = {}
        for job in scan.jobs.values():
            counts[job.platform] = counts.get(job.platform, 0) + 1
        platform_names = sorted({
            str(item["platform"]) for item in scan.files
        } | set(counts))
        scan.platforms = [
            {
                "platform": name,
                "files": sum(
                    1
                    for item in scan.files
                    if item["platform"] == name and item.get("kind") == "jobs"
                ),
                "jobs": counts.get(name, 0),
            }
            for name in platform_names
        ]
        scan.batch_id = self._batch_id(scan.files)
        scan.unrecognized.sort(
            key=lambda item: (
                str(item.get("platform") or ""),
                str(item.get("kind") or ""),
                str(item.get("file") or ""),
                int(item.get("row_no") or -1),
                str(item.get("key") or ""),
            )
        )
        return scan

    def _platform_sources(
        self,
    ) -> list[tuple[str, list[Path], Path | None]]:
        """返回 ``(platform, jobs 文件, tracking 文件)``。

        只读 ``output/{platform}/``；BOSS 的根级 ``tracking.json`` 仅在新路径
        不存在时作为旧兼容入口读取，避免把已复制的记录算两遍。
        """
        root = self._output_root()
        sources: list[tuple[str, list[Path], Path | None]] = []
        if not root.is_dir():
            return sources

        for entry in sorted(root.iterdir(), key=lambda item: item.name):
            if not entry.is_dir():
                continue
            job_paths = sorted(entry.glob("jobs_*.json"), key=lambda item: item.name)
            tracking_path = entry / "tracking.json"
            if not job_paths and not tracking_path.is_file():
                continue
            sources.append(
                (entry.name, job_paths, tracking_path if tracking_path.is_file() else None)
            )

        legacy_tracking = root / "tracking.json"
        if legacy_tracking.is_file():
            boss_tracking = root / "boss" / "tracking.json"
            if not boss_tracking.is_file():
                for index, (platform, job_paths, tracking_path) in enumerate(sources):
                    if platform == "boss" and tracking_path is None:
                        sources[index] = (platform, job_paths, legacy_tracking)
                        break
                else:
                    sources.append(("boss", [], legacy_tracking))
        return sources

    def _read_json_file(
        self,
        scan: Scan,
        platform: str,
        path: Path,
        *,
        kind: str,
    ) -> Any:
        relative = self._relative(path)
        try:
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
        except OSError as exc:
            message = f"读取 {relative} 失败: {exc}"
            scan.errors.append(message)
            scan.unrecognized.append(
                {
                    "kind": "file",
                    "platform": platform,
                    "file": relative,
                    "reason": "read_error",
                }
            )
            scan.files.append(
                {
                    "file": relative,
                    "platform": platform,
                    "kind": kind,
                    "rows": 0,
                    "sha256": "",
                }
            )
            return _READ_ERROR
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            message = f"解析 {relative} 失败: {exc}"
            scan.errors.append(message)
            scan.unrecognized.append(
                {
                    "kind": "file",
                    "platform": platform,
                    "file": relative,
                    "reason": "invalid_json",
                }
            )
            scan.files.append(
                {
                    "file": relative,
                    "platform": platform,
                    "kind": kind,
                    "rows": 0,
                    "sha256": digest,
                }
            )
            return _READ_ERROR
        scan.files.append(
            {
                "file": relative,
                "platform": platform,
                "kind": kind,
                "rows": len(value) if isinstance(value, (list, dict)) else 0,
                "sha256": digest,
            }
        )
        return value

    def _scan_jobs_file(self, scan: Scan, platform: str, path: Path) -> None:
        value = self._read_json_file(scan, platform, path, kind="jobs")
        if value is _READ_ERROR:
            return
        relative = self._relative(path)
        if not isinstance(value, list):
            scan.errors.append(f"{relative} 顶层不是数组")
            scan.unrecognized.append(
                {
                    "kind": "file",
                    "platform": platform,
                    "file": relative,
                    "reason": "invalid_shape",
                }
            )
            return

        for row_no, row in enumerate(value):
            if not isinstance(row, dict):
                scan.unrecognized.append(
                    {
                        "kind": "job",
                        "platform": platform,
                        "file": relative,
                        "row_no": row_no,
                        "security_id": "",
                        "reason": "invalid_row",
                    }
                )
                continue
            source_id = str(row.get("encrypt_job_id") or "").strip()
            security_id = str(row.get("security_id") or "").strip()
            if not source_id:
                scan.unrecognized.append(
                    {
                        "kind": "job",
                        "platform": platform,
                        "file": relative,
                        "row_no": row_no,
                        "security_id": security_id,
                        "reason": "missing_encrypt_job_id",
                    }
                )
                continue

            fields = _snapshot(row)
            key = (platform, source_id)
            job = scan.jobs.get(key)
            if job is None:
                scan.jobs[key] = SourceJob(
                    platform=platform,
                    source_id=source_id,
                    job_id=_job_id(platform, source_id),
                    title=str(row.get("title") or ""),
                    fields=fields,
                    occurrences=[(relative, row_no)],
                )
                continue

            job.occurrences.append((relative, row_no))
            if fields != job.fields:
                scan.unrecognized.append(
                    {
                        "kind": "job",
                        "platform": platform,
                        "file": relative,
                        "row_no": row_no,
                        "security_id": security_id,
                        "source_id": source_id,
                        "reason": "conflicting_content",
                    }
                )

    def _scan_tracking_file(self, scan: Scan, platform: str, path: Path) -> None:
        value = self._read_json_file(scan, platform, path, kind="tracking")
        if value is _READ_ERROR:
            return
        relative = self._relative(path)
        if not isinstance(value, dict):
            scan.errors.append(f"{relative} 顶层不是对象")
            scan.unrecognized.append(
                {
                    "kind": "file",
                    "platform": platform,
                    "file": relative,
                    "reason": "invalid_shape",
                }
            )
            return

        for key, record in value.items():
            if not isinstance(record, dict):
                scan.unrecognized.append(
                    {
                        "kind": "tracking",
                        "platform": platform,
                        "file": relative,
                        "key": str(key),
                        "reason": "invalid_record",
                    }
                )
                continue
            status = str(record.get("status") or "")
            if status not in VALID_STATUS:
                scan.unrecognized.append(
                    {
                        "kind": "tracking",
                        "platform": platform,
                        "file": relative,
                        "key": str(key),
                        "status": status,
                        "reason": "unknown_status",
                    }
                )
                continue
            known = (platform, str(key)) in scan.jobs
            scan.unrecognized.append(
                {
                    "kind": "tracking",
                    "platform": platform,
                    "file": relative,
                    "key": str(key),
                    "status": status,
                    "record": record,
                    "reason": "" if known else "orphan_tracking",
                }
            )

    def _batch_id(self, files: list[dict[str, Any]]) -> str:
        digest = hashlib.sha256()
        for item in sorted(files, key=lambda entry: entry["file"]):
            digest.update(str(item["file"]).encode("utf-8"))
            digest.update(b"\0")
            digest.update(str(item.get("sha256") or "").encode("ascii"))
            digest.update(b"\0")
        return "b" + digest.hexdigest()[:16]

    def _relative(self, path: Path) -> str:
        root = self._root().resolve()
        try:
            relative = path.resolve().relative_to(root)
        except ValueError:
            relative = Path(os.path.relpath(path.resolve(), root))
        return relative.as_posix()

    # ── 候选库读取与比对 ──────────────────────────────────────────────

    def _load_target(self) -> Target:
        target = Target()
        path = self._root() / DB_FILENAME
        try:
            exists = path.is_file()
            size = path.stat().st_size if exists else 0
        except OSError as exc:
            raise HistoryError(
                "DB_UNREADABLE",
                f"无法检查工作台库: {exc}",
                status_code=500,
            ) from exc
        if not exists or size == 0:
            return target
        try:
            connection = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=BUSY_TIMEOUT_MS / 1000,
            )
        except sqlite3.Error as exc:
            raise HistoryError(
                "DB_UNREADABLE",
                f"无法只读打开工作台库: {exc}",
                status_code=500,
            ) from exc

        try:
            connection.row_factory = sqlite3.Row
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            needed = {"jobs", "job_occurrences", "job_reviews"}
            if not needed.issubset(tables):
                return target

            for row in connection.execute(
                "SELECT id, platform, source_id, title FROM jobs"
            ).fetchall():
                target.jobs[(str(row["platform"]), str(row["source_id"]))] = {
                    "id": str(row["id"]),
                    "platform": str(row["platform"]),
                    "source_id": str(row["source_id"]),
                    "title": str(row["title"]),
                    "fields_json": "{}",
                }

            occurrences: dict[str, list[tuple[str, int, str]]] = {}
            for row in connection.execute(
                "SELECT file_key, row_no, job_id, fields_json "
                "FROM job_occurrences"
            ).fetchall():
                file_key = str(row["file_key"])
                row_no = int(row["row_no"])
                job_id = str(row["job_id"])
                target.occurrences_by_job.setdefault(job_id, set()).add(
                    (file_key, row_no)
                )
                occurrences.setdefault(job_id, []).append(
                    (file_key, row_no, str(row["fields_json"]))
                )

            for job_id, items in occurrences.items():
                first = sorted(items, key=lambda item: (item[0], item[1]))[0]
                for job in target.jobs.values():
                    if job["id"] == job_id:
                        job["fields_json"] = first[2]
                        break

            for row in connection.execute(
                "SELECT job_id, drafted, submitted, review_json FROM job_reviews"
            ).fetchall():
                target.reviews[str(row["job_id"])] = {
                    "drafted": int(row["drafted"]),
                    "submitted": int(row["submitted"]),
                    "review_json": str(row["review_json"]),
                }
        except sqlite3.Error as exc:
            raise HistoryError(
                "DB_UNREADABLE",
                f"读取工作台候选区失败: {exc}",
                status_code=500,
            ) from exc
        finally:
            connection.close()
        return target

    def _diff(self, scan: Scan, target: Target) -> list[dict[str, Any]]:
        diffs: list[dict[str, Any]] = []
        for key in sorted(scan.jobs):
            job = scan.jobs[key]
            stored = target.jobs.get(key)
            if stored is None:
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "job",
                        "source": "present",
                        "target": "missing",
                    }
                )
                continue

            source_occurrences = set(job.occurrences)
            target_occurrences = target.occurrences_by_job.get(stored["id"], set())
            for file_key, row_no in sorted(source_occurrences - target_occurrences):
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "occurrence",
                        "file_key": file_key,
                        "row_no": row_no,
                        "source": 1,
                        "target": 0,
                    }
                )
            for file_key, row_no in sorted(target_occurrences - source_occurrences):
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "occurrence",
                        "file_key": file_key,
                        "row_no": row_no,
                        "source": 0,
                        "target": 1,
                    }
                )

            try:
                stored_fields = json.loads(stored["fields_json"])
            except (TypeError, ValueError) as exc:
                raise HistoryError(
                    "DB_UNREADABLE",
                    f"{job.platform}/{job.source_id} 的 fields_json 不可读: {exc}",
                    status_code=500,
                ) from exc
            if stored_fields != job.fields:
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "content",
                        "source": job.fields,
                        "target": stored_fields,
                    }
                )

            review = target.reviews.get(stored["id"])
            if review is None:
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "review",
                        "source": {
                            "drafted": job.drafted,
                            "submitted": job.submitted,
                            "review": job.review,
                        },
                        "target": None,
                    }
                )
                continue
            if review["drafted"] != job.drafted:
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "drafted",
                        "source": job.drafted,
                        "target": review["drafted"],
                    }
                )
            if review["submitted"] != job.submitted:
                diffs.append(
                    {
                        "platform": job.platform,
                        "source_id": job.source_id,
                        "field": "submitted",
                        "source": job.submitted,
                        "target": review["submitted"],
                    }
                )

        for key in sorted(set(target.jobs) - set(scan.jobs)):
            stored = target.jobs[key]
            diffs.append(
                {
                    "platform": stored["platform"],
                    "source_id": stored["source_id"],
                    "field": "job",
                    "source": "missing",
                    "target": "present",
                }
            )

        diffs.sort(
            key=lambda item: (
                str(item.get("platform") or ""),
                str(item.get("source_id") or ""),
                str(item.get("field") or ""),
                str(item.get("file_key") or ""),
                int(item.get("row_no") or -1),
            )
        )
        return diffs
