"""Explicit, transactional migration utility for legacy 4-table auth databases.

Upgrades an isolated copy of a pre-WP-B1 four-table SQLite authentication
database (``users``, ``sessions``, ``login_attempts``, ``auth_audit_log``) into
the current V2 schema required by ``AuthService`` without mutating the source
database, leaving sidecars in the source directory, overwriting existing
destinations, or exposing sensitive credentials.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import struct
import sys
import tempfile
from typing import Callable, Optional

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.auth import (  # noqa: E402
    AUTH_SCHEMA_LATEST_VERSION,
    AuthService,
    InitialSetupError,
    StorageSecurityError,
    _V1_BASELINE_TABLE_SPECS,
)
from src.config import get_default_auth_dir  # noqa: E402

LEGACY_FOUR_TABLES: frozenset[str] = frozenset(
    {"users", "sessions", "login_attempts", "auth_audit_log"}
)

BOOTSTRAP_TOKENS_DDL = (
    "CREATE TABLE bootstrap_tokens ("
    "token_id INTEGER PRIMARY KEY CHECK (token_id = 1), "
    "token_hash TEXT NOT NULL, "
    "created_at TEXT NOT NULL, "
    "consumed_at TEXT, "
    "consumed_by TEXT"
    ");"
)

_REPARSE_POINT_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_SQLITE_HEADER_PREFIX = b"SQLite format 3\x00"
_WAL_MAGIC_LE_CKSUM = 0x377F0682
_WAL_MAGIC_BE_CKSUM = 0x377F0683
_WAL_FORMAT_VERSION = 3007000
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class LegacyMigrationError(RuntimeError):
    """Base error raised when legacy authentication database migration fails."""


class LegacySourceValidationError(LegacyMigrationError):
    """Raised when the source database fails legacy 4-table schema, WAL, or path checks."""


class DestinationExistsError(LegacyMigrationError):
    """Raised when the migration destination already exists, collides, or is unsafe."""


@dataclass(frozen=True)
class LegacySourceSummary:
    """Validated non-sensitive summary of a legacy 4-table auth database."""

    user_count: int
    active_admin_count: int
    session_count: int
    login_attempt_count: int
    audit_log_count: int
    initial_admin_audit_count: int


@dataclass(frozen=True)
class LegacyMigrationResult:
    """Non-sensitive summary returned after a successful V2 migration."""

    source_db_path: Path
    destination_db_path: Path
    source_schema_version: int
    target_schema_version: int
    migrated_user_count: int
    active_admin_count: int
    preserved_session_count: int
    preserved_login_attempt_count: int
    preserved_audit_log_count: int
    password_history_count: int
    bootstrap_tokens_row_count: int
    has_any_admin: bool
    has_bootstrap_secret: bool


@dataclass(frozen=True)
class _RawFileSnapshot:
    path: Path
    exists: bool
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class _SourceDirSnapshot:
    dir_entries: frozenset[str]
    files: dict[str, _RawFileSnapshot]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stat_reports_unsafe_link(path: Path, st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    if bool(attrs & _REPARSE_POINT_FLAG):
        return True
    is_junction_fn = getattr(os.path, "isjunction", None)
    if is_junction_fn is not None:
        try:
            if bool(is_junction_fn(str(path))):
                return True
        except OSError:
            return True
    return False


def _default_legacy_local_auth_db_path() -> Path:
    return (get_default_auth_dir() / "auth.db").resolve()


def _assert_safe_path_tree(
    raw_path: Path | str,
    *,
    must_exist: bool,
    allow_missing_tail: bool,
    error_cls: type[LegacyMigrationError],
    label: str,
) -> Path:
    """Validate path and all existing ancestor directories against traversal, symlinks, and reparse points."""
    raw_str = str(raw_path)
    if not raw_str or not raw_str.strip():
        raise error_cls(f"{label} path must not be empty.")

    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise error_cls(f"{label} path must not contain '..' traversal segments: {raw_path}")

    for part in candidate.parts:
        if part not in ("\\", "/", ".") and (part.endswith(" ") or part.endswith(".")):
            raise error_cls(
                f"{label} path contains trailing space or dot segment: {raw_path}"
            )

    abs_path = Path(os.path.abspath(candidate))
    if not abs_path.parts:
        raise error_cls(f"{label} path is invalid: {raw_path}")

    # Validate every normalized path component after the root anchor/drive prefix
    # so relative ADS paths (e.g. 'auth.db:ads') and nested streams are rejected
    # uniformly without rejecting legitimate Windows drive prefixes like 'C:\\'.
    for part in abs_path.parts[1:]:
        if ":" in part:
            raise error_cls(f"{label} path contains invalid ':' stream syntax: {raw_path}")
        if part.endswith(" ") or part.endswith("."):
            raise error_cls(
                f"{label} path contains trailing space or dot segment: {raw_path}"
            )

    # Walk every component from anchor down to leaf using lstat so parent symlinks
    # and Windows NTFS junctions are rejected prior to .resolve().
    cur = Path(abs_path.parts[0])
    missing_started = False
    for idx in range(len(abs_path.parts)):
        if idx > 0:
            cur = cur / abs_path.parts[idx]
        is_leaf = idx == (len(abs_path.parts) - 1)
        try:
            st = os.lstat(cur)
        except FileNotFoundError as exc:
            if must_exist:
                raise error_cls(f"{label} path does not exist: {cur}") from exc
            if not allow_missing_tail:
                raise error_cls(f"{label} directory component does not exist: {cur}") from exc
            missing_started = True
            break
        except OSError as exc:
            raise error_cls(f"Unable to safely inspect {label} path component '{cur}': {exc}") from exc

        if _stat_reports_unsafe_link(cur, st):
            raise error_cls(
                f"{label} must not traverse a symbolic link, junction, or reparse point: {cur}"
            )
        if not is_leaf and not stat.S_ISDIR(st.st_mode):
            raise error_cls(f"{label} parent component is not a directory: {cur}")

    if must_exist and missing_started:
        raise error_cls(f"{label} path does not exist: {abs_path}")

    return abs_path


def _sidecar_paths(db_path: Path) -> list[Path]:
    return [Path(f"{db_path}{suffix}") for suffix in _SIDECAR_SUFFIXES]


def _assert_no_destination_or_sidecars(
    dst_abs: Path,
    dst_resolved: Path,
) -> None:
    """Reject any pre-existing destination file, symlink/reparse point, or SQLite sidecars."""
    candidates: list[Path] = []
    for base in (dst_abs, dst_resolved):
        candidates.append(base)
        candidates.extend(_sidecar_paths(base))

    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DestinationExistsError(
                f"Unable to inspect destination path state '{path}': {exc}"
            ) from exc
        raise DestinationExistsError(
            f"Destination path or SQLite sidecar already exists; refusing to overwrite: {path}"
        )


def _nearest_existing_ancestor(path: Path) -> Path:
    cur = path
    while True:
        try:
            os.lstat(cur)
            return cur
        except FileNotFoundError:
            if cur.parent == cur:
                raise
            cur = cur.parent


def _assert_same_filesystem(path_a: Path, path_b: Path, *, label: str) -> None:
    try:
        dev_a = os.lstat(_nearest_existing_ancestor(path_a)).st_dev
        dev_b = os.lstat(_nearest_existing_ancestor(path_b)).st_dev
    except OSError as exc:
        raise LegacyMigrationError(
            f"Unable to verify filesystem device consistency for {label}: {exc}"
        ) from exc
    if dev_a != dev_b:
        raise LegacyMigrationError(
            f"{label} must reside on the same filesystem volume as the destination directory."
        )


def _validate_source_and_destination_paths(
    source_db_path: Path | str,
    destination_db_path: Path | str,
    *,
    staging_dir: Optional[Path | str] = None,
) -> tuple[Path, Path, Path, Path]:
    src_abs = _assert_safe_path_tree(
        source_db_path,
        must_exist=True,
        allow_missing_tail=False,
        error_cls=LegacySourceValidationError,
        label="Source authentication database",
    )
    if not src_abs.is_file():
        raise LegacySourceValidationError(
            f"Source authentication database must be a regular file: {src_abs}"
        )

    dst_abs = _assert_safe_path_tree(
        destination_db_path,
        must_exist=False,
        allow_missing_tail=True,
        error_cls=DestinationExistsError,
        label="Destination authentication database",
    )

    src_resolved = src_abs.resolve(strict=True)
    dst_resolved = dst_abs.resolve(strict=False)

    if src_resolved == dst_resolved:
        raise DestinationExistsError(
            "Destination path must be distinct from the source authentication database."
        )

    default_local_db = _default_legacy_local_auth_db_path()
    if dst_resolved == default_local_db:
        raise DestinationExistsError(
            "Refusing to write a migrated database to the default local auth.db path."
        )

    _assert_no_destination_or_sidecars(dst_abs, dst_resolved)

    # Validate source sidecar paths if present (must be regular files, never links/dirs).
    for sidecar in _sidecar_paths(src_abs):
        try:
            st = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LegacySourceValidationError(
                f"Unable to inspect source sidecar '{sidecar}': {exc}"
            ) from exc
        if _stat_reports_unsafe_link(sidecar, st):
            raise LegacySourceValidationError(
                f"Source SQLite sidecar must not be a symlink or reparse point: {sidecar}"
            )
        if not stat.S_ISREG(st.st_mode):
            raise LegacySourceValidationError(
                f"Source SQLite sidecar must be a regular file: {sidecar}"
            )

    if staging_dir is not None:
        staging_abs = _assert_safe_path_tree(
            staging_dir,
            must_exist=False,
            allow_missing_tail=True,
            error_cls=LegacyMigrationError,
            label="Staging directory",
        )
        temp_parent = staging_abs.resolve(strict=False)
    else:
        temp_parent = dst_resolved.parent

    _assert_same_filesystem(
        temp_parent,
        dst_resolved.parent,
        label="Staging directory",
    )

    return src_resolved, dst_abs, dst_resolved, temp_parent


def _hash_and_stat_file(path: Path, *, allow_locked_shm: bool = False) -> _RawFileSnapshot:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return _RawFileSnapshot(path=path, exists=False, size=0, mtime_ns=0, sha256="")
    except OSError as exc:
        raise LegacySourceValidationError(
            f"Unable to stat source file '{path}': {exc}"
        ) from exc

    if _stat_reports_unsafe_link(path, st) or not stat.S_ISREG(st.st_mode):
        raise LegacySourceValidationError(
            f"Source file is not a regular non-link file: {path}"
        )

    digest = hashlib.sha256()
    sha_value: str
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        sha_value = digest.hexdigest().upper()
    except OSError as exc:
        winerr = getattr(exc, "winerror", None)
        if allow_locked_shm and (isinstance(exc, PermissionError) or winerr in (5, 32, 33)):
            sha_value = "OS_LOCKED_SHM"
        else:
            raise LegacySourceValidationError(
                f"Unable to read source file '{path}': {exc}"
            ) from exc

    return _RawFileSnapshot(
        path=path,
        exists=True,
        size=int(st.st_size),
        mtime_ns=int(st.st_mtime_ns),
        sha256=sha_value,
    )


def _capture_source_dir_snapshot(src_path: Path) -> _SourceDirSnapshot:
    try:
        entries = frozenset(entry.name for entry in os.scandir(src_path.parent))
    except OSError as exc:
        raise LegacySourceValidationError(
            f"Unable to inspect source directory entries: {exc}"
        ) from exc

    tracked_paths = [src_path] + _sidecar_paths(src_path)
    files = {
        p.name: _hash_and_stat_file(p, allow_locked_shm=str(p).endswith("-shm"))
        for p in tracked_paths
    }
    return _SourceDirSnapshot(dir_entries=entries, files=files)


def _verify_source_dir_snapshot_unchanged(
    src_path: Path,
    baseline: _SourceDirSnapshot,
) -> None:
    current = _capture_source_dir_snapshot(src_path)
    if current.dir_entries != baseline.dir_entries:
        raise LegacySourceValidationError(
            "Source directory entries changed during migration; aborting fail-closed."
        )
    if current.files != baseline.files:
        raise LegacySourceValidationError(
            "Source database or sidecar files changed during migration; aborting fail-closed."
        )


def _wal_checksum(
    data: bytes,
    big_endian: bool,
    s0: int = 0,
    s1: int = 0,
) -> tuple[int, int]:
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _validate_raw_sqlite_and_wal_headers(
    src_path: Path,
    wal_path: Path,
    journal_path: Path,
) -> None:
    """Validate SQLite main header, rollback journal absence, and WAL frame checksums strictly."""
    try:
        with open(src_path, "rb") as handle:
            db_hdr = handle.read(100)
    except OSError as exc:
        raise LegacySourceValidationError(
            f"Unable to read source SQLite header: {exc}"
        ) from exc

    if len(db_hdr) < 100 or not db_hdr.startswith(_SQLITE_HEADER_PREFIX):
        raise LegacySourceValidationError(
            "Source file is not a valid SQLite 3 database."
        )

    raw_psize = struct.unpack(">H", db_hdr[16:18])[0]
    page_size = 65536 if raw_psize == 1 else raw_psize
    if page_size < 512 or page_size > 65536 or (page_size & (page_size - 1)) != 0:
        raise LegacySourceValidationError(
            f"Source SQLite database has invalid page size: {page_size}"
        )

    write_ver = int(db_hdr[18])
    read_ver = int(db_hdr[19])
    is_wal_mode = (write_ver == 2 and read_ver == 2)

    if journal_path.exists():
        j_size = journal_path.stat().st_size
        if j_size > 0:
            try:
                with open(journal_path, "rb") as j_handle:
                    j_head = j_handle.read(28)
            except OSError as exc:
                raise LegacySourceValidationError(
                    f"Unable to inspect source rollback journal '{journal_path}': {exc}"
                ) from exc
            if any(byte != 0 for byte in j_head):
                raise LegacySourceValidationError(
                    "Source database has an active or incomplete rollback journal (-journal); "
                    "close active writers or checkpoint before migrating."
                )

    if not wal_path.exists():
        return

    wal_size = wal_path.stat().st_size
    if wal_size == 0:
        if not is_wal_mode:
            raise LegacySourceValidationError(
                "Source database has a -wal sidecar while not configured for WAL journal mode."
            )
        return

    if not is_wal_mode:
        raise LegacySourceValidationError(
            "Inconsistent source database state: non-empty -wal file exists for non-WAL database."
        )
    if wal_size < 32:
        raise LegacySourceValidationError(
            "Source SQLite -wal file is truncated (< 32-byte header)."
        )

    try:
        with open(wal_path, "rb") as w_handle:
            wal_hdr = w_handle.read(32)
            magic, fmt_ver, wal_page_size, _, salt1, salt2, hs0, hs1 = struct.unpack(
                ">IIIIIIII",
                wal_hdr,
            )
            if magic not in (_WAL_MAGIC_LE_CKSUM, _WAL_MAGIC_BE_CKSUM):
                raise LegacySourceValidationError(
                    "Source SQLite -wal file has invalid magic header."
                )
            if fmt_ver != _WAL_FORMAT_VERSION:
                raise LegacySourceValidationError(
                    f"Unsupported source SQLite -wal format version: {fmt_ver}"
                )
            if wal_page_size != page_size:
                raise LegacySourceValidationError(
                    f"Source SQLite -wal page size ({wal_page_size}) does not match DB ({page_size})."
                )

            big_endian = magic == _WAL_MAGIC_BE_CKSUM
            cs0, cs1 = _wal_checksum(wal_hdr[:24], big_endian)
            if (cs0, cs1) != (hs0, hs1):
                raise LegacySourceValidationError(
                    "Source SQLite -wal header checksum failed; WAL may be corrupt."
                )

            frame_size = 24 + page_size
            if (wal_size - 32) % frame_size != 0:
                raise LegacySourceValidationError(
                    "Source SQLite -wal file length is not frame-aligned (truncated WAL frame)."
                )

            while True:
                frame = w_handle.read(frame_size)
                if not frame:
                    break
                if len(frame) != frame_size:
                    raise LegacySourceValidationError(
                        "Source SQLite -wal contains an incomplete trailing frame."
                    )
                fhdr = frame[:24]
                page = frame[24:]
                _, _, fs1, fs2, fhs0, fhs1 = struct.unpack(">IIIIII", fhdr)
                if (fs1, fs2) != (salt1, salt2):
                    # End of active WAL cycle; subsequent frames belong to a previous salt.
                    break
                cs0, cs1 = _wal_checksum(fhdr[:8], big_endian, cs0, cs1)
                cs0, cs1 = _wal_checksum(page, big_endian, cs0, cs1)
                if (cs0, cs1) != (fhs0, fhs1):
                    raise LegacySourceValidationError(
                        "Source SQLite -wal frame checksum verification failed."
                    )
    except OSError as exc:
        raise LegacySourceValidationError(
            f"Unable to read source SQLite -wal file: {exc}"
        ) from exc


def _snapshot_source_to_temp(
    src_path: Path,
    raw_snapshot_dir: Path,
) -> tuple[Path, _SourceDirSnapshot]:
    """Copy source DB and optional WAL into isolated staging via OS binary reads only."""
    raw_snapshot_dir.mkdir(parents=True, exist_ok=True)
    baseline = _capture_source_dir_snapshot(src_path)

    src_wal = Path(f"{src_path}-wal")
    src_journal = Path(f"{src_path}-journal")
    _validate_raw_sqlite_and_wal_headers(src_path, src_wal, src_journal)

    snap_db = raw_snapshot_dir / "source.db"
    snap_wal = Path(f"{snap_db}-wal")

    try:
        with open(src_path, "rb") as src_f, open(snap_db, "wb") as dst_f:
            shutil.copyfileobj(src_f, dst_f, length=65536)
        if src_wal.exists():
            with open(src_wal, "rb") as w_src, open(snap_wal, "wb") as w_dst:
                shutil.copyfileobj(w_src, w_dst, length=65536)
    except OSError as exc:
        raise LegacySourceValidationError(
            f"Failed to snapshot source authentication database cleanly: {exc}"
        ) from exc

    _verify_source_dir_snapshot_unchanged(src_path, baseline)
    return snap_db, baseline


def _open_snapshot_sqlite(snap_db: Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(str(snap_db), timeout=5.0)
    except sqlite3.Error as exc:
        raise LegacySourceValidationError(
            f"Unable to open isolated source snapshot: {exc}"
        ) from exc
    conn.row_factory = sqlite3.Row
    return conn


def _run_integrity_check(conn: sqlite3.Connection, label: str) -> None:
    try:
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
    except sqlite3.Error as exc:
        raise LegacySourceValidationError(
            f"{label} failed SQLite integrity_check: {exc}"
        ) from exc
    if not rows or len(rows) != 1 or str(rows[0][0]).lower() != "ok":
        raise LegacySourceValidationError(
            f"{label} failed SQLite integrity_check."
        )


def _list_user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _validate_unique_column_index(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
) -> None:
    indexes = conn.execute(f"PRAGMA index_list('{table_name}');").fetchall()
    for idx in indexes:
        if not int(idx["unique"]):
            continue
        idx_name = str(idx["name"]).replace("'", "''")
        cols = conn.execute(f"PRAGMA index_info('{idx_name}');").fetchall()
        col_names = [str(col["name"]) for col in cols]
        if col_names == [column_name]:
            return
    raise LegacySourceValidationError(
        f"Legacy table '{table_name}' is missing required UNIQUE constraint/index on '{column_name}'."
    )


def validate_legacy_four_table_source(conn: sqlite3.Connection) -> LegacySourceSummary:
    """Validate that ``conn`` matches the exact 4-table pre-WP-B1 auth schema and invariants."""
    _run_integrity_check(conn, "Source authentication database")

    tables = _list_user_tables(conn)
    if tables != LEGACY_FOUR_TABLES:
        missing = sorted(LEGACY_FOUR_TABLES - tables)
        unexpected = sorted(tables - LEGACY_FOUR_TABLES)
        raise LegacySourceValidationError(
            "Source database does not match the supported 4-table legacy schema "
            f"(missing={missing}, unexpected={unexpected})."
        )

    for table_name in sorted(LEGACY_FOUR_TABLES):
        try:
            AuthService._validate_table_columns(
                conn,
                table_name,
                _V1_BASELINE_TABLE_SPECS[table_name],
            )
        except StorageSecurityError as exc:
            raise LegacySourceValidationError(str(exc)) from exc

    try:
        AuthService._validate_cascade_fk(
            conn,
            "sessions",
            from_col="user_id",
            ref_table="users",
            to_col="user_id",
        )
        _validate_unique_column_index(conn, "users", "username")
        AuthService._validate_index(conn, "sessions", "idx_sessions_user_id", ("user_id",))
        AuthService._validate_index(
            conn,
            "auth_audit_log",
            "idx_audit_occurred",
            ("occurred_at",),
        )
    except StorageSecurityError as exc:
        raise LegacySourceValidationError(str(exc)) from exc

    user_rows = conn.execute(
        "SELECT user_id, role, is_active, password_hash, password_updated_at FROM users;"
    ).fetchall()
    if not user_rows:
        raise LegacySourceValidationError("Source database contains no user accounts.")

    active_admin_count = 0
    for row in user_rows:
        password_hash = row["password_hash"]
        if not isinstance(password_hash, str) or not password_hash.strip():
            raise LegacySourceValidationError(
                "Source database contains a user record with an empty password hash."
            )
        if row["password_updated_at"] is None or not isinstance(row["password_updated_at"], str):
            raise LegacySourceValidationError(
                "Source database contains a user record with invalid password_updated_at."
            )
        if str(row["role"]) == "ADMIN" and int(row["is_active"]) == 1:
            active_admin_count += 1

    if active_admin_count < 1:
        raise LegacySourceValidationError(
            "Source database must contain at least one active ADMIN account."
        )

    initial_admin_audit_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM auth_audit_log "
            "WHERE event_type = 'INITIAL_ADMIN_CREATED' AND outcome = 'SUCCESS';"
        ).fetchone()[0]
    )
    if initial_admin_audit_count < 1:
        raise LegacySourceValidationError(
            "Source database is missing a successful INITIAL_ADMIN_CREATED audit entry."
        )

    session_count = int(conn.execute("SELECT COUNT(*) FROM sessions;").fetchone()[0])
    login_attempt_count = int(conn.execute("SELECT COUNT(*) FROM login_attempts;").fetchone()[0])
    audit_log_count = int(conn.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0])

    return LegacySourceSummary(
        user_count=len(user_rows),
        active_admin_count=active_admin_count,
        session_count=session_count,
        login_attempt_count=login_attempt_count,
        audit_log_count=audit_log_count,
        initial_admin_audit_count=initial_admin_audit_count,
    )


def _apply_staging_migration(
    staging_db_path: Path,
    source_summary: LegacySourceSummary,
    *,
    applied_at: str,
    tx_hook: Optional[Callable[[sqlite3.Connection], None]] = None,
) -> tuple[int, int]:
    """Upgrade an isolated staging copy atomically from legacy 4-table -> V1 -> V2."""
    with closing(sqlite3.connect(str(staging_db_path), timeout=5.0, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")

        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(BOOTSTRAP_TOKENS_DDL)

            v1_tables = _list_user_tables(conn)
            AuthService._validate_v1_baseline_schema(
                conn,
                v1_tables,
                allow_schema_migrations=False,
            )

            AuthService._create_schema_migrations_and_register_v1(
                conn,
                applied_at=applied_at,
                description="WP-B2.0.1 legacy 4-table baseline registration",
            )

            conn.execute(
                "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL "
                "DEFAULT 0 CHECK (must_change_password IN (0, 1));"
            )
            conn.execute(
                """
                CREATE TABLE password_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX idx_password_history_user_order "
                "ON password_history(user_id, history_id DESC);"
            )
            cursor = conn.execute(
                """
                INSERT INTO password_history (user_id, password_hash, created_at)
                SELECT u.user_id, u.password_hash, u.password_updated_at
                FROM users u
                ORDER BY u.user_id ASC;
                """
            )
            backfilled_users = int(cursor.rowcount if cursor.rowcount is not None else 0)
            if backfilled_users != source_summary.user_count:
                raise LegacyMigrationError(
                    "Password history backfill count mismatch "
                    f"(expected={source_summary.user_count}, actual={backfilled_users})."
                )

            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) "
                "VALUES (2, ?, 'WP-B2 must_change_password and password_history');",
                (applied_at,),
            )
            conn.execute(
                """
                INSERT INTO auth_audit_log (
                    occurred_at,
                    event_type,
                    actor_username,
                    target_username,
                    outcome,
                    detail
                )
                VALUES (?, 'AUTH_SCHEMA_MIGRATED', 'SYSTEM', NULL, 'SUCCESS', ?);
                """,
                (
                    applied_at,
                    f"from_version=0,to_version=2,backfilled_users={backfilled_users}",
                ),
            )

            if tx_hook is not None:
                tx_hook(conn)

            final_tables = _list_user_tables(conn)
            detected_version = AuthService._validate_schema_migrations_metadata(conn)
            if detected_version != AUTH_SCHEMA_LATEST_VERSION:
                raise LegacyMigrationError(
                    f"Unexpected post-migration schema version: {detected_version}"
                )
            AuthService._validate_v2_schema_objects(conn, final_tables)
            fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise LegacyMigrationError(
                    "Foreign key integrity violations detected after V2 migration."
                )

            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

        history_count = int(conn.execute("SELECT COUNT(*) FROM password_history;").fetchone()[0])
        bootstrap_count = int(conn.execute("SELECT COUNT(*) FROM bootstrap_tokens;").fetchone()[0])

        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode = DELETE;")

    return history_count, bootstrap_count


def _verify_migrated_auth_service(
    db_path: Path,
    source_summary: LegacySourceSummary,
    *,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> tuple[bool, bool]:
    """Instantiate AuthService read/write checks against an isolated migrated DB."""
    auth_service = AuthService(
        db_path=db_path,
        now_fn=now_fn,
        restrict_dir_permissions=False,
    )
    try:
        has_admin = auth_service.has_any_admin()
        has_secret = auth_service.has_bootstrap_secret()
        if not has_admin:
            raise LegacyMigrationError(
                "Migrated database failed check: has_any_admin() is False."
            )
        if has_secret:
            raise LegacyMigrationError(
                "Migrated database unexpectedly reports an active bootstrap secret."
            )

        try:
            auth_service.provision_bootstrap_secret("Verify#BlockedBootstrap!2026")
        except InitialSetupError:
            pass
        else:
            raise LegacyMigrationError(
                "Migrated database allowed provision_bootstrap_secret() despite existing ADMIN."
            )

        with closing(auth_service._connect()) as conn:
            _run_integrity_check(conn, "Migrated authentication database")
            tables = _list_user_tables(conn)
            version = AuthService._validate_schema_migrations_metadata(conn)
            if version != AUTH_SCHEMA_LATEST_VERSION:
                raise LegacyMigrationError(f"Expected V2 schema version, found {version}.")
            AuthService._validate_v2_schema_objects(conn, tables)

            actual_users = int(conn.execute("SELECT COUNT(*) FROM users;").fetchone()[0])
            actual_sessions = int(conn.execute("SELECT COUNT(*) FROM sessions;").fetchone()[0])
            actual_attempts = int(
                conn.execute("SELECT COUNT(*) FROM login_attempts;").fetchone()[0]
            )
            actual_audits = int(
                conn.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0]
            )
            if (
                actual_users != source_summary.user_count
                or actual_sessions != source_summary.session_count
                or actual_attempts != source_summary.login_attempt_count
                or actual_audits != source_summary.audit_log_count + 1
            ):
                raise LegacyMigrationError("Post-migration row count verification failed.")
    finally:
        auth_service.close(wait=True)

    with closing(sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode = DELETE;")

    return has_admin, has_secret


def _atomic_promote_no_overwrite(staging_db_path: Path, dst_path: Path) -> None:
    """Atomically move ``staging_db_path`` to ``dst_path`` without overwriting existing files."""
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        move_file_ex = kernel32.MoveFileExW
        move_file_ex.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        move_file_ex.restype = ctypes.c_int

        # dwFlags=0 enforces atomic same-volume rename and strictly forbids replacing
        # an existing destination file (ERROR_FILE_EXISTS=80 / ERROR_ALREADY_EXISTS=183).
        ok = move_file_ex(str(staging_db_path), str(dst_path), 0)
        if ok:
            return
        err = ctypes.get_last_error()
        if err in (80, 183):
            raise DestinationExistsError(
                f"Destination database path already exists; refusing overwrite: {dst_path}"
            )
        if err == 5:
            raise DestinationExistsError(
                f"Atomic destination creation refused (access denied or existing target): {dst_path}"
            )
        raise LegacyMigrationError(
            f"Atomic no-overwrite promotion failed with WinError {err}: {ctypes.FormatError(err)}"
        )

    # POSIX atomic no-overwrite creation via hard link + staging unlink.
    try:
        os.link(str(staging_db_path), str(dst_path))
    except FileExistsError as exc:
        raise DestinationExistsError(
            f"Destination database path already exists; refusing overwrite: {dst_path}"
        ) from exc
    except OSError as exc:
        raise LegacyMigrationError(
            f"Atomic no-overwrite promotion failed: {exc}"
        ) from exc

    try:
        os.unlink(str(staging_db_path))
    except OSError:
        # Destination link succeeded; staging directory cleanup will finish unlinking.
        pass


def _capture_missing_dir_chain(target_dir: Path) -> list[Path]:
    """Return missing directories from deepest child up to nearest existing ancestor."""
    missing_chain: list[Path] = []
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        missing_chain.append(probe)
        probe = probe.parent
    return missing_chain


def _cleanup_created_empty_dirs(
    created_dirs: list[Path],
    *,
    preserve: Optional[Path] = None,
) -> None:
    """Remove only empty directories created by the current attempt without masking errors."""
    for created_dir in created_dirs:
        if preserve is not None and created_dir == preserve:
            continue
        try:
            created_dir.rmdir()
        except Exception:
            # Stop unwinding on non-empty, protected, or failing cleanup without masking
            # the original exception or KeyboardInterrupt.
            break


def migrate_legacy_four_table_auth_db(
    source_db_path: Path | str,
    destination_db_path: Path | str,
    *,
    staging_dir: Optional[Path | str] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    _test_tx_hook: Optional[Callable[[sqlite3.Connection], None]] = None,
    _test_pre_promote_hook: Optional[Callable[[Path], None]] = None,
) -> LegacyMigrationResult:
    """Migrate a 4-table legacy SQLite auth DB into a brand-new V2 destination file.

    Source snapshotting reads only raw DB/WAL files via binary OS reads into an
    isolated temporary directory so SQLite never creates or modifies ``-shm`` or
    other sidecars in the source directory. Destination promotion uses a kernel
    no-overwrite rename so concurrent writers cannot overwrite an existing target.
    """
    src_path, dst_abs, dst_path, temp_parent = _validate_source_and_destination_paths(
        source_db_path,
        destination_db_path,
        staging_dir=staging_dir,
    )
    applied_at = (now_fn() if now_fn is not None else datetime.now(timezone.utc)).isoformat()
    if applied_at == "":
        applied_at = _utc_now_iso()

    created_dirs: list[Path] = []
    if not temp_parent.exists():
        created_dirs = _capture_missing_dir_chain(temp_parent)
        temp_parent.mkdir(parents=True, exist_ok=True)

    dst_created_dirs: list[Path] = []
    try:
        _assert_safe_path_tree(
            temp_parent,
            must_exist=True,
            allow_missing_tail=False,
            error_cls=LegacyMigrationError,
            label="Staging parent directory",
        )

        with tempfile.TemporaryDirectory(
            prefix="se_ai_vsm_auth_mig_",
            dir=str(temp_parent),
        ) as tmp_dir:
            tmp_root = Path(tmp_dir)
            _assert_safe_path_tree(
                tmp_root,
                must_exist=True,
                allow_missing_tail=False,
                error_cls=LegacyMigrationError,
                label="Temporary staging directory",
            )
            _assert_same_filesystem(
                tmp_root,
                dst_path.parent,
                label="Temporary staging directory",
            )

            raw_snapshot_dir = tmp_root / "raw_snapshot"
            snap_db, source_snapshot = _snapshot_source_to_temp(src_path, raw_snapshot_dir)

            staging_db_path = tmp_root / "staging_auth.db"
            with closing(_open_snapshot_sqlite(snap_db)) as snap_conn:
                source_summary = validate_legacy_four_table_source(snap_conn)
                with closing(sqlite3.connect(str(staging_db_path), timeout=5.0)) as stage_conn:
                    snap_conn.backup(stage_conn)
                    stage_conn.commit()

            # Stage migration in isolation first so dst_path is untouched on failure.
            history_count, bootstrap_count = _apply_staging_migration(
                staging_db_path,
                source_summary,
                applied_at=applied_at,
                tx_hook=_test_tx_hook,
            )

            has_admin, has_secret = _verify_migrated_auth_service(
                staging_db_path,
                source_summary,
                now_fn=now_fn,
            )

            # Revalidate source immutability, temp staging artifacts, and destination safety
            # immediately prior to atomic promotion.
            _verify_source_dir_snapshot_unchanged(src_path, source_snapshot)
            _assert_safe_path_tree(
                staging_db_path,
                must_exist=True,
                allow_missing_tail=False,
                error_cls=LegacyMigrationError,
                label="Staged database file",
            )
            for staged_sidecar in _sidecar_paths(staging_db_path):
                if staged_sidecar.exists():
                    raise LegacyMigrationError(
                        f"Unexpected staged SQLite sidecar remained before promotion: {staged_sidecar.name}"
                    )

            _assert_safe_path_tree(
                dst_abs,
                must_exist=False,
                allow_missing_tail=True,
                error_cls=DestinationExistsError,
                label="Destination authentication database",
            )
            if not dst_path.parent.exists():
                dst_created_dirs = _capture_missing_dir_chain(dst_path.parent)
                dst_path.parent.mkdir(parents=True, exist_ok=True)
            _assert_safe_path_tree(
                dst_path.parent,
                must_exist=True,
                allow_missing_tail=False,
                error_cls=DestinationExistsError,
                label="Destination parent directory",
            )
            _assert_same_filesystem(
                staging_db_path,
                dst_path.parent,
                label="Staged database file",
            )
            _assert_no_destination_or_sidecars(dst_abs, dst_path)

            if _test_pre_promote_hook is not None:
                _test_pre_promote_hook(dst_path)

            _atomic_promote_no_overwrite(staging_db_path, dst_path)
            _verify_source_dir_snapshot_unchanged(src_path, source_snapshot)

        # Ensure empty newly-created staging scaffolding is removed if destination lives elsewhere.
        _cleanup_created_empty_dirs(created_dirs, preserve=dst_path.parent)
    except BaseException:
        _cleanup_created_empty_dirs(dst_created_dirs)
        _cleanup_created_empty_dirs(created_dirs)
        raise

    return LegacyMigrationResult(
        source_db_path=src_path,
        destination_db_path=dst_path,
        source_schema_version=0,
        target_schema_version=AUTH_SCHEMA_LATEST_VERSION,
        migrated_user_count=source_summary.user_count,
        active_admin_count=source_summary.active_admin_count,
        preserved_session_count=source_summary.session_count,
        preserved_login_attempt_count=source_summary.login_attempt_count,
        preserved_audit_log_count=source_summary.audit_log_count + 1,
        password_history_count=history_count,
        bootstrap_tokens_row_count=bootstrap_count,
        has_any_admin=has_admin,
        has_bootstrap_secret=has_secret,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate an explicit legacy 4-table SE-AI-VSM auth SQLite database "
            "to a new V2 destination file without modifying the source database."
        )
    )
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Path to the legacy 4-table SQLite database (opened read-only).",
    )
    parser.add_argument(
        "--destination",
        required=True,
        type=Path,
        help="Path for the newly created V2 SQLite database (must not already exist).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit non-sensitive migration summary as JSON.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        result = migrate_legacy_four_table_auth_db(args.source, args.destination)
    except LegacyMigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    payload = {
        "source_schema_version": result.source_schema_version,
        "target_schema_version": result.target_schema_version,
        "migrated_user_count": result.migrated_user_count,
        "active_admin_count": result.active_admin_count,
        "preserved_session_count": result.preserved_session_count,
        "preserved_login_attempt_count": result.preserved_login_attempt_count,
        "preserved_audit_log_count": result.preserved_audit_log_count,
        "password_history_count": result.password_history_count,
        "bootstrap_tokens_row_count": result.bootstrap_tokens_row_count,
        "has_any_admin": result.has_any_admin,
        "has_bootstrap_secret": result.has_bootstrap_secret,
        "destination_db_path": str(result.destination_db_path),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            "Legacy 4-table authentication database migration succeeded: "
            f"schema v{result.source_schema_version} -> v{result.target_schema_version}, "
            f"users={result.migrated_user_count}, active_admins={result.active_admin_count}, "
            f"password_history={result.password_history_count}, "
            f"sessions={result.preserved_session_count}, "
            f"audit_rows={result.preserved_audit_log_count}."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
