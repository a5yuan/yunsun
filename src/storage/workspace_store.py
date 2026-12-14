"""工作台 SQLite 初始化、版本迁移与在线备份。

数据根由 :func:`src.app_paths.data_root` 决定（``BOSS_DATA_DIR`` 可覆盖），
库名固定为 ``workspace.sqlite3``。GUI 与 CLI 只调用
:meth:`WorkspaceStore.prepare`；调用方不能指定数据库路径，也不能传入 SQL。
迁移清单只来自发行包内的 ``src/storage/migrations/NNN_*.sql``。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src import app_paths

DB_FILENAME = "workspace.sqlite3"
LOCK_FILENAME = "workspace.lock"
BACKUP_DIRNAME = "backups"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
LOCK_TIMEOUT_SECONDS = 15.0
BUSY_TIMEOUT_MS = 15000

_MIGRATION_FILE = re.compile(r"^(\d{3,})_.+\.sql$")
_BACKUP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

SCHEMA_MIGRATIONS_DDL = """\
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY CHECK(version > 0),
    checksum TEXT NOT NULL CHECK(length(checksum) = 64),
    applied_at INTEGER NOT NULL CHECK(typeof(applied_at) = 'integer')
)"""


class StoreError(Exception):
    """带稳定错误码的存储失败。调用方按 ``code`` 分支，不解析文案。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str
    checksum: str


def load_migrations(directory: str | os.PathLike | None = None) -> list[Migration]:
    """读取有序迁移清单；编号允许跳号，重复编号直接拒绝。"""
    root = Path(directory) if directory is not None else MIGRATIONS_DIR
    if not root.is_dir():
        raise StoreError("NO_MIGRATIONS", f"迁移目录不存在: {root}")

    found: dict[int, Migration] = {}
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        if path.suffix.lower() != ".sql":
            continue
        match = _MIGRATION_FILE.match(path.name)
        if not match:
            raise StoreError("INVALID_MIGRATION_FILE", f"迁移文件名不合规: {path.name}")
        version = int(match.group(1))
        if version in found:
            raise StoreError(
                "DUPLICATE_MIGRATION",
                f"版本 {version} 重复: {found[version].name}, {path.name}",
            )
        raw = path.read_bytes()
        try:
            sql = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise StoreError("INVALID_MIGRATION_FILE", f"{path.name} 不是 UTF-8: {exc}") from exc
        found[version] = Migration(
            version=version,
            name=path.name,
            path=path,
            sql=sql,
            checksum=hashlib.sha256(raw).hexdigest(),
        )

    if not found:
        raise StoreError("NO_MIGRATIONS", f"迁移目录为空: {root}")
    return [found[version] for version in sorted(found)]


def split_sql_statements(sql: str) -> list[str]:
    """按分号拆分迁移语句，跳过字符串与注释里的分号。

    生产执行器逐条 ``execute``，不用 ``executescript``——后者可能提前提交，
    把「整批一个事务」的保证破坏掉。
    """
    statements: list[str] = []
    start = 0
    has_token = False
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    index = 0

    while index < len(sql):
        char = sql[index]
        following = sql[index + 1] if index + 1 < len(sql) else ""

        if in_line_comment:
            if char == "\n":
                in_line_comment = False
        elif in_block_comment:
            if char == "*" and following == "/":
                in_block_comment = False
                index += 1
        elif in_single:
            if char == "'":
                if following == "'":
                    index += 1
                else:
                    in_single = False
        elif in_double:
            if char == '"':
                if following == '"':
                    index += 1
                else:
                    in_double = False
        elif char == "-" and following == "-":
            in_line_comment = True
            index += 1
        elif char == "/" and following == "*":
            in_block_comment = True
            index += 1
        elif char == "'":
            in_single = True
            has_token = True
        elif char == '"':
            in_double = True
            has_token = True
        elif char == ";":
            candidate = sql[start:index + 1]
            # 触发器体内也有分号；complete_statement 为 False 时先不拆。
            if candidate.lstrip().upper().startswith("CREATE TRIGGER") \
                    and not sqlite3.complete_statement(candidate):
                index += 1
                continue
            if has_token:
                statements.append(candidate.strip())
            start = index + 1
            has_token = False
        elif not char.isspace():
            has_token = True
        index += 1

    if has_token:
        raise StoreError("MIGRATION_SQL_INVALID", "迁移脚本末尾缺少分号")
    return statements


class _ProcessLock:
    """数据目录的跨进程独占锁。锁文件留在原地，避免删除竞态。"""

    def __init__(self, path: Path, timeout: float):
        self.path = path
        self.timeout = timeout
        self._handle = None

    def __enter__(self) -> "_ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+b")
        try:
            if self._handle.seek(0, os.SEEK_END) == 0:
                self._handle.write(b"lock\n")
                self._handle.flush()
            self._handle.seek(0)
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    self._acquire()
                    return self
                except OSError:
                    if time.monotonic() >= deadline:
                        raise StoreError("LOCK_TIMEOUT", f"等待数据目录锁超时: {self.path}")
                    time.sleep(0.05)
        except BaseException:
            self._handle.close()
            self._handle = None
            raise

    def _acquire(self) -> None:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, exc_type, exc, traceback) -> bool:
        handle = self._handle
        self._handle = None
        if handle is None:
            return False
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            # 关连接/释放锁失败不改变调用方对数据状态的判断（ADR-0008）。
            pass
        finally:
            handle.close()
        return False


class WorkspaceStore:
    """工作台库的唯一初始化入口；实例不保存路径，``prepare`` 时再解析。"""

    def db_path(self) -> Path:
        return Path(app_paths.data_root()) / DB_FILENAME

    def prepare(self) -> dict[str, Any]:
        """建库或升级到发行包内的最新版本。

        成功返回 ``state=ready``；提交后校验失败但快照恢复成功时返回
        ``state=restored`` 且带 ``error=POST_COMMIT_CHECK_FAILED``。
        其他失败返回 ``state=error`` 与稳定错误码。
        """
        try:
            root = Path(app_paths.data_root())
            root.mkdir(parents=True, exist_ok=True)
            with _ProcessLock(root / LOCK_FILENAME, LOCK_TIMEOUT_SECONDS):
                return self._prepare_locked(root)
        except StoreError as exc:
            return _error_result(exc.code, exc.detail, db_path=str(Path(app_paths.data_root()) / DB_FILENAME))
        except Exception as exc:  # noqa: BLE001 - 返回错误码，不把异常抛给 GUI/CLI
            return _error_result(
                "UNEXPECTED",
                f"{type(exc).__name__}: {exc}",
                db_path=str(Path(app_paths.data_root()) / DB_FILENAME),
            )

    def status(self) -> dict[str, Any]:
        """只读检查，不建库、不迁移、不备份。"""
        root = Path(app_paths.data_root())
        db_path = root / DB_FILENAME
        try:
            migrations = load_migrations()
            if not _has_content(db_path):
                return {
                    "state": "absent",
                    "db_path": str(db_path),
                    "checked_at": int(time.time()),
                    "versions": [],
                    "pending": [migration.version for migration in migrations],
                    "backups": _list_backups(root),
                }
            connection = _open_db(db_path, readonly=True)
            try:
                tables = _user_tables(connection)
                if "schema_migrations" not in tables:
                    others = sorted(tables)
                    if others:
                        raise StoreError(
                            "UNTRACKED_SCHEMA",
                            "发现无版本记录的业务表: " + ", ".join(others),
                        )
                    return {
                        "state": "empty",
                        "db_path": str(db_path),
                        "checked_at": int(time.time()),
                        "versions": [],
                        "pending": [migration.version for migration in migrations],
                        "backups": _list_backups(root),
                    }
                recorded = _read_versions(connection)
            finally:
                connection.close()
            _check_recorded(recorded, migrations)
            pending = [m.version for m in migrations if m.version not in recorded]
            return {
                "state": "migration_pending" if pending else "ready",
                "db_path": str(db_path),
                "checked_at": int(time.time()),
                "versions": sorted(recorded),
                "pending": pending,
                "backups": _list_backups(root),
            }
        except StoreError as exc:
            return _error_result(exc.code, exc.detail, db_path=str(db_path), backups=_list_backups(root))
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                "UNEXPECTED",
                f"{type(exc).__name__}: {exc}",
                db_path=str(db_path),
            )

    def restore(self, backup_id: str, *, force: bool = False) -> dict[str, Any]:
        """用已验证的快照恢复。默认拒绝覆盖快照之后的版本或写入。"""
        try:
            if not backup_id or not _BACKUP_ID.match(backup_id):
                raise StoreError("BACKUP_NOT_FOUND", f"非法 backup_id: {backup_id!r}")
            root = Path(app_paths.data_root())
            root.mkdir(parents=True, exist_ok=True)
            with _ProcessLock(root / LOCK_FILENAME, LOCK_TIMEOUT_SECONDS):
                return self._restore_locked(root, backup_id, force)
        except StoreError as exc:
            return _error_result(exc.code, exc.detail, db_path=str(Path(app_paths.data_root()) / DB_FILENAME))
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                "UNEXPECTED",
                f"{type(exc).__name__}: {exc}",
                db_path=str(Path(app_paths.data_root()) / DB_FILENAME),
            )

    def _prepare_locked(self, root: Path) -> dict[str, Any]:
        migrations = load_migrations()
        db_path = root / DB_FILENAME
        if not _has_content(db_path):
            return self._build_fresh(db_path, migrations)
        return self._prepare_existing(db_path, migrations)

    def _build_fresh(self, db_path: Path, migrations: list[Migration]) -> dict[str, Any]:
        """首次建库：同目录临时文件完成验证后再原子发布。"""
        temporary = db_path.with_name(
            f"{db_path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        connection = None
        try:
            connection = _open_db(temporary)
            _ensure_migrations_table(connection)
            applied = _apply_batch(connection, migrations)
            _validate_db(connection, migrations, {m.version for m in migrations})
            connection.close()
            connection = None
            _cleanup_sidecars(temporary)
            _cleanup_sidecars(db_path)
            os.replace(temporary, db_path)
            return _result(
                "ready",
                applied=applied,
                backup_id=None,
                writable=True,
                db_path=str(db_path),
                created=True,
            )
        except StoreError:
            if connection is not None:
                connection.close()
            _remove_sqlite_files(temporary)
            raise
        except Exception as exc:  # noqa: BLE001
            if connection is not None:
                connection.close()
            _remove_sqlite_files(temporary)
            raise StoreError("DB_CREATE_FAILED", f"{type(exc).__name__}: {exc}") from exc

    def _prepare_existing(self, db_path: Path, migrations: list[Migration]) -> dict[str, Any]:
        connection = None
        try:
            connection = _open_db(db_path)
            tables = _user_tables(connection)
            if "schema_migrations" not in tables:
                if tables:
                    raise StoreError(
                        "UNTRACKED_SCHEMA",
                        "发现无版本记录的业务表: " + ", ".join(sorted(tables)),
                    )
                connection.close()
                connection = None
                return self._build_fresh(db_path, migrations)

            _check_migrations_table(connection)
            recorded = _read_versions(connection)
            if not recorded:
                others = sorted(tables - {"schema_migrations"})
                if others:
                    raise StoreError(
                        "UNTRACKED_SCHEMA",
                        "已有业务表却无版本记录: " + ", ".join(others),
                    )
                connection.close()
                connection = None
                return self._build_fresh(db_path, migrations)

            _check_recorded(recorded, migrations)
            pending = [migration for migration in migrations if migration.version not in recorded]
            if not pending:
                _validate_db(connection, migrations, set(recorded))
                return _result(
                    "ready",
                    applied=[],
                    backup_id=None,
                    writable=True,
                    db_path=str(db_path),
                )

            connection.close()
            connection = None
            return self._upgrade(db_path, migrations, recorded, pending)
        finally:
            if connection is not None:
                connection.close()

    def _upgrade(
        self,
        db_path: Path,
        migrations: list[Migration],
        recorded: dict[int, tuple[str, int]],
        pending: list[Migration],
    ) -> dict[str, Any]:
        root = db_path.parent
        backup_id, backup_path, backup_digest = self._create_backup(
            db_path, migrations, recorded
        )

        connection = None
        try:
            connection = _open_db(db_path)
            applied = _apply_batch(connection, pending)
        except StoreError:
            if connection is not None:
                connection.close()
            raise
        except Exception as exc:  # noqa: BLE001
            if connection is not None:
                connection.close()
            raise StoreError("MIGRATION_FAILED", f"{type(exc).__name__}: {exc}") from exc

        try:
            self._validate_after_commit(
                connection,
                migrations,
                set(recorded) | {migration.version for migration in pending},
            )
        except StoreError as exc:
            connection.close()
            connection = None
            return self._restore_after_failure(
                root,
                db_path,
                backup_id,
                backup_path,
                backup_digest,
                recorded,
                migrations,
                exc,
            )
        except Exception as exc:  # noqa: BLE001
            connection.close()
            connection = None
            return self._restore_after_failure(
                root,
                db_path,
                backup_id,
                backup_path,
                backup_digest,
                recorded,
                migrations,
                StoreError("POST_COMMIT_CHECK_FAILED", f"{type(exc).__name__}: {exc}"),
            )
        finally:
            if connection is not None:
                connection.close()

        return _result(
            "ready",
            applied=applied,
            backup_id=backup_id,
            writable=True,
            db_path=str(db_path),
        )

    def _validate_after_commit(
        self,
        connection: sqlite3.Connection,
        migrations: list[Migration],
        expected_versions: set[int],
    ) -> None:
        """提交后的完整性/版本校验；单独成方法便于故障注入测试。"""
        _validate_db(connection, migrations, expected_versions)

    def _restore_after_failure(
        self,
        root: Path,
        db_path: Path,
        backup_id: str,
        backup_path: Path,
        backup_digest: str,
        recorded: dict[int, tuple[str, int]],
        migrations: list[Migration],
        cause: StoreError,
    ) -> dict[str, Any]:
        isolated, _moved = _isolate_db(db_path, marker="failed")
        detail = f"{cause.code}: {cause.detail}" if cause.detail else cause.code
        try:
            _verify_backup(backup_path, backup_digest, set(recorded), migrations)
            _copy_atomic(backup_path, db_path)
            connection = _open_db(db_path)
            try:
                _validate_db(connection, migrations, set(recorded))
            finally:
                connection.close()
        except StoreError as exc:
            code = "BACKUP_CORRUPT" if exc.code == "BACKUP_CORRUPT" else "RESTORE_FAILED"
            return _error_result(
                code,
                f"提交后校验失败（{detail}）；{exc.code}: {exc.detail}；"
                f"故障库已隔离: {isolated}",
                backup_id=backup_id,
                db_path=str(db_path),
                isolated=str(isolated),
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                "RESTORE_FAILED",
                f"提交后校验失败（{detail}）；{type(exc).__name__}: {exc}；"
                f"故障库已隔离: {isolated}",
                backup_id=backup_id,
                db_path=str(db_path),
                isolated=str(isolated),
            )

        return _result(
            "restored",
            applied=[],
            backup_id=backup_id,
            writable=True,
            db_path=str(db_path),
            error="POST_COMMIT_CHECK_FAILED",
            detail=detail,
            isolated=str(isolated),
            restored_versions=sorted(recorded),
        )

    def _create_backup(
        self,
        db_path: Path,
        migrations: list[Migration],
        recorded: dict[int, tuple[str, int]],
    ) -> tuple[str, Path, str]:
        backups_dir = db_path.parent / BACKUP_DIRNAME
        try:
            backups_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreError("BACKUP_FAILED", f"无法创建备份目录: {exc}") from exc

        backup_id = (
            time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            + "-"
            + uuid.uuid4().hex[:12]
        )
        backup_path = backups_dir / f"{backup_id}.sqlite3"
        meta_path = backups_dir / f"{backup_id}.json"

        try:
            source = _open_db(db_path)
            try:
                target = sqlite3.connect(str(backup_path))
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()

            _verify_backup(backup_path, None, set(recorded), migrations)
            digest = _sha256_file(backup_path)
            _write_json_atomic(
                meta_path,
                {
                    "backup_id": backup_id,
                    "file": backup_path.name,
                    "sha256": digest,
                    "created_at": int(time.time()),
                    "versions": sorted(recorded),
                    "source_mtime_ns": db_path.stat().st_mtime_ns,
                },
            )
        except StoreError:
            _remove_files(backup_path, meta_path)
            raise
        except Exception as exc:  # noqa: BLE001
            _remove_files(backup_path, meta_path)
            raise StoreError("BACKUP_FAILED", f"{type(exc).__name__}: {exc}") from exc

        return backup_id, backup_path, digest

    def _restore_locked(self, root: Path, backup_id: str, force: bool) -> dict[str, Any]:
        migrations = load_migrations()
        backups_dir = root / BACKUP_DIRNAME
        backup_path = backups_dir / f"{backup_id}.sqlite3"
        meta_path = backups_dir / f"{backup_id}.json"
        if not backup_path.is_file() or not meta_path.is_file():
            raise StoreError("BACKUP_NOT_FOUND", f"找不到快照 {backup_id}")

        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise StoreError("BACKUP_CORRUPT", f"快照元数据不可读: {exc}") from exc
        if not isinstance(meta, dict):
            raise StoreError("BACKUP_CORRUPT", "快照元数据不是对象")
        if meta.get("backup_id") != backup_id or meta.get("file") != backup_path.name:
            raise StoreError("BACKUP_CORRUPT", "快照元数据与文件名不一致")
        digest = str(meta.get("sha256") or "")
        versions = meta.get("versions")
        if not digest or not isinstance(versions, list) \
                or not all(isinstance(item, int) for item in versions):
            raise StoreError("BACKUP_CORRUPT", "快照元数据缺少摘要或版本清单")
        source_mtime_ns = meta.get("source_mtime_ns")
        if source_mtime_ns is not None and not isinstance(source_mtime_ns, int):
            raise StoreError("BACKUP_CORRUPT", "快照元数据里的 source_mtime_ns 不是整数")

        _verify_backup(backup_path, digest, set(versions), migrations)

        db_path = root / DB_FILENAME
        isolated: Path | None = None
        moved: list[tuple[Path, Path]] = []
        if _has_content(db_path):
            if not force:
                _ensure_restore_allowed(
                    db_path,
                    set(versions),
                    int(meta.get("created_at") or 0),
                    source_mtime_ns,
                )
            isolated, moved = _isolate_db(db_path, marker="pre-restore")

        try:
            _copy_atomic(backup_path, db_path)
            connection = _open_db(db_path)
            try:
                _validate_db(connection, migrations, set(versions))
            finally:
                connection.close()
        except Exception as exc:  # noqa: BLE001
            # 恢复失败时把原库放回去，不能因为一次失败的恢复再丢数据。
            try:
                _remove_sqlite_files(db_path)
                for source, target in moved:
                    if source.exists():
                        os.replace(source, target)
            except OSError:
                pass
            if isinstance(exc, StoreError):
                raise
            raise StoreError("RESTORE_FAILED", f"{type(exc).__name__}: {exc}") from exc

        return _result(
            "restored",
            applied=[],
            backup_id=backup_id,
            writable=True,
            db_path=str(db_path),
            versions=sorted(versions),
            isolated=str(isolated) if isolated is not None else None,
        )


def _open_db(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
    else:
        connection = sqlite3.connect(
            str(path),
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
    try:
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
        enabled = connection.execute("PRAGMA foreign_keys").fetchone()
        if not enabled or enabled[0] != 1:
            raise StoreError("FOREIGN_KEYS_OFF", f"无法为 {path} 开启外键")
        if not readonly:
            connection.execute("PRAGMA synchronous = FULL")
    except BaseException:
        connection.close()
        raise
    return connection


def _ensure_migrations_table(connection: sqlite3.Connection) -> None:
    connection.execute(SCHEMA_MIGRATIONS_DDL)


def _check_migrations_table(connection: sqlite3.Connection) -> None:
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(schema_migrations)").fetchall()
    }
    required = {"version", "checksum", "applied_at"}
    if not required.issubset(columns):
        raise StoreError(
            "SCHEMA_MIGRATIONS_INVALID",
            f"schema_migrations 缺少字段: {sorted(required - columns)}",
        )


def _read_versions(connection: sqlite3.Connection) -> dict[int, tuple[str, int]]:
    try:
        rows = connection.execute(
            "SELECT version, checksum, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
    except sqlite3.Error as exc:
        raise StoreError("SCHEMA_MIGRATIONS_INVALID", str(exc)) from exc
    return {
        int(version): (str(checksum), int(applied_at))
        for version, checksum, applied_at in rows
    }


def _check_recorded(
    recorded: dict[int, tuple[str, int]],
    migrations: list[Migration],
) -> None:
    known = {migration.version: migration for migration in migrations}
    for version in sorted(recorded):
        if version not in known:
            raise StoreError("UNKNOWN_VERSION", f"版本 {version} 不在发行包清单里")
        if recorded[version][0] != known[version].checksum:
            raise StoreError("CHECKSUM_MISMATCH", f"版本 {version} 的脚本摘要已变化")

    recorded_versions = sorted(recorded)
    expected_prefix = [migration.version for migration in migrations[:len(recorded_versions)]]
    if recorded_versions != expected_prefix:
        highest = max(recorded_versions)
        missing = [
            migration.version
            for migration in migrations
            if migration.version < highest and migration.version not in recorded
        ]
        raise StoreError(
            "MISSING_MIGRATION",
            f"已登记版本 {recorded_versions} 缺少前置迁移 {missing}",
        )


def _apply_batch(connection: sqlite3.Connection, batch: list[Migration]) -> list[int]:
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise StoreError("DB_BUSY", f"无法开始写事务: {exc}") from exc

    applied: list[int] = []
    try:
        applied_at = int(time.time())
        for migration in batch:
            for statement in split_sql_statements(migration.sql):
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, checksum, applied_at) "
                "VALUES (?, ?, ?)",
                (migration.version, migration.checksum, applied_at),
            )
            applied.append(migration.version)

        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise StoreError(
                "FOREIGN_KEY_CHECK_FAILED",
                f"提交前外键检查失败: {foreign_keys[:5]}",
            )
        connection.execute("COMMIT")
        return applied
    except Exception as exc:  # noqa: BLE001
        if connection.in_transaction:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        if isinstance(exc, StoreError):
            raise
        if isinstance(exc, sqlite3.Error):
            raise StoreError("MIGRATION_FAILED", f"{exc}") from exc
        raise StoreError("MIGRATION_FAILED", f"{type(exc).__name__}: {exc}") from exc


def _validate_db(
    connection: sqlite3.Connection,
    migrations: list[Migration],
    expected_versions: set[int],
) -> None:
    _check_integrity(connection, "DB_INTEGRITY_FAILED")
    _check_foreign_keys(connection, "FOREIGN_KEY_CHECK_FAILED")
    recorded = _read_versions(connection)
    try:
        _check_recorded(recorded, migrations)
    except StoreError as exc:
        raise StoreError("DB_VERSION_CHECK_FAILED", str(exc)) from exc
    if set(recorded) != expected_versions:
        raise StoreError(
            "DB_VERSION_CHECK_FAILED",
            f"库内版本 {sorted(recorded)} 与预期 {sorted(expected_versions)} 不一致",
        )


def _check_integrity(connection: sqlite3.Connection, code: str) -> None:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        raise StoreError(code, f"integrity_check: {rows[:5]}")


def _check_foreign_keys(connection: sqlite3.Connection, code: str) -> None:
    rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    if rows:
        raise StoreError(code, f"foreign_key_check: {rows[:5]}")


def _verify_backup(
    path: Path,
    expected_digest: str | None,
    expected_versions: set[int],
    migrations: list[Migration],
) -> None:
    if not path.is_file():
        raise StoreError("BACKUP_CORRUPT", f"快照不存在: {path.name}")
    if expected_digest is not None and _sha256_file(path) != expected_digest:
        raise StoreError("BACKUP_CORRUPT", "快照摘要不一致")

    try:
        connection = _open_db(path, readonly=True)
    except Exception as exc:  # noqa: BLE001
        raise StoreError("BACKUP_CORRUPT", f"无法打开快照: {exc}") from exc
    try:
        _check_integrity(connection, "BACKUP_CORRUPT")
        _check_foreign_keys(connection, "BACKUP_CORRUPT")
        if "schema_migrations" not in _user_tables(connection):
            raise StoreError("BACKUP_CORRUPT", "快照缺少 schema_migrations")
        recorded = _read_versions(connection)
    finally:
        connection.close()

    try:
        _check_recorded(recorded, migrations)
    except StoreError as exc:
        raise StoreError("BACKUP_CORRUPT", str(exc)) from exc
    if set(recorded) != expected_versions:
        raise StoreError(
            "BACKUP_CORRUPT",
            f"快照版本 {sorted(recorded)} 与预期 {sorted(expected_versions)} 不一致",
        )


def _ensure_restore_allowed(
    db_path: Path,
    backup_versions: set[int],
    backup_created_at: int,
    backup_source_mtime_ns: int | None = None,
) -> None:
    try:
        current_mtime_ns = db_path.stat().st_mtime_ns
    except OSError as exc:
        raise StoreError("RESTORE_TARGET_UNREADABLE", str(exc)) from exc
    try:
        connection = _open_db(db_path, readonly=True)
    except Exception as exc:  # noqa: BLE001
        raise StoreError("RESTORE_TARGET_UNREADABLE", str(exc)) from exc
    try:
        tables = _user_tables(connection)
        if "schema_migrations" not in tables:
            if tables:
                raise StoreError(
                    "RESTORE_REQUIRES_FORCE",
                    "当前库没有版本记录，恢复会覆盖未知结构",
                )
            return
        current = _read_versions(connection)
    finally:
        connection.close()

    extra = set(current) - backup_versions
    if extra:
        raise StoreError(
            "RESTORE_REQUIRES_FORCE",
            f"当前库有快照之后新增的版本 {sorted(extra)}",
        )
    if any(applied_at >= backup_created_at for _checksum, applied_at in current.values()):
        raise StoreError("RESTORE_REQUIRES_FORCE", "当前库在快照之后仍有写入")
    if backup_source_mtime_ns is not None and current_mtime_ns > backup_source_mtime_ns:
        raise StoreError("RESTORE_REQUIRES_FORCE", "当前库文件在快照之后有改动")


def _isolate_db(db_path: Path, *, marker: str) -> tuple[Path, list[tuple[Path, Path]]]:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
    isolated = db_path.with_name(f"{db_path.name}.{marker}-{stamp}")
    moved: list[tuple[Path, Path]] = []
    for suffix in ("", "-journal", "-wal", "-shm"):
        source = db_path.with_name(db_path.name + suffix)
        if not source.exists():
            continue
        target = isolated.with_name(isolated.name + suffix)
        os.replace(source, target)
        moved.append((target, source))
    return isolated, moved


def _copy_atomic(source: Path, target: Path) -> None:
    temporary = target.with_name(f"{target.name}.copy-{uuid.uuid4().hex[:8]}")
    try:
        with open(source, "rb") as src, open(temporary, "wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        _cleanup_sidecars(target)
        os.replace(temporary, target)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_content(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _user_tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def _cleanup_sidecars(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            path.with_name(path.name + suffix).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _remove_sqlite_files(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    _cleanup_sidecars(path)


def _remove_files(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _list_backups(root: Path) -> list[dict[str, Any]]:
    backups_dir = root / BACKUP_DIRNAME
    if not backups_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for meta_path in sorted(backups_dir.glob("*.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 状态页跳过坏元数据
            continue
        if not isinstance(meta, dict):
            continue
        items.append(
            {
                "backup_id": meta.get("backup_id"),
                "file": meta.get("file"),
                "sha256": meta.get("sha256"),
                "created_at": meta.get("created_at"),
                "versions": meta.get("versions"),
            }
        )
    def created_at(item: dict[str, Any]) -> int:
        try:
            return int(item.get("created_at") or 0)
        except (TypeError, ValueError):
            return 0

    items.sort(key=created_at, reverse=True)
    return items


def _result(
    state: str,
    *,
    applied: list[int] | None = None,
    backup_id: str | None = None,
    writable: bool = False,
    db_path: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "state": state,
        "applied": list(applied or []),
        "backup_id": backup_id,
        "checked_at": int(time.time()),
        "writable": writable,
    }
    if db_path:
        result["db_path"] = db_path
    result.update({key: value for key, value in extra.items() if value is not None})
    return result


def _error_result(
    code: str,
    detail: str = "",
    *,
    backup_id: str | None = None,
    db_path: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result = _result(
        "error",
        backup_id=backup_id,
        writable=False,
        db_path=db_path,
        **extra,
    )
    result["error"] = code
    if detail:
        result["detail"] = detail
    return result
