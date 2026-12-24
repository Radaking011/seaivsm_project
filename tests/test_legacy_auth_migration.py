"""Isolated tests for WP-B2.0.1 and WP-B2.0.2 legacy 4-table auth DB migration."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts.migrate_legacy_auth_db import (
    AUTH_SCHEMA_LATEST_VERSION,
    DestinationExistsError,
    LegacyMigrationError,
    LegacySourceValidationError,
    _atomic_promote_no_overwrite,
    main as migrate_cli_main,
    migrate_legacy_four_table_auth_db,
)
from src.auth import (
    AuthError,
    AuthService,
    InitialSetupError,
    PasswordPolicyError,
    UserRole,
    hash_password,
)

LEGACY_ADMIN_USER = "legacy.admin"
LEGACY_ADMIN_PASS = "Legacy#AdminPass!2026"
LEGACY_USER_NAME = "legacy.operator"
LEGACY_USER_PASS = "Legacy#UserPass!2026"
LEGACY_DISABLED_NAME = "legacy.disabled"
LEGACY_DISABLED_PASS = "Legacy#Disabled!2026"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _create_legacy_four_table_db(
    db_path: Path,
    *,
    include_bootstrap_audit: bool = True,
    include_active_admin: bool = True,
    include_extra_users: bool = True,
    blank_admin_password_updated_at: bool = False,
    sessions_cascade_fk: bool = True,
) -> dict[str, object]:
    """Build an isolated synthetic pre-WP-B1 four-table SQLite auth database."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 10, 1, 9, 0, 0, tzinfo=timezone.utc)
    admin_updated_at = "" if blank_admin_password_updated_at else now.isoformat()
    admin_hash = hash_password(LEGACY_ADMIN_PASS)
    user_hash = hash_password(LEGACY_USER_PASS)
    disabled_hash = hash_password(LEGACY_DISABLED_PASS)

    active_session_token = "legacy-active-session-token-for-test-only"
    active_session_hash = hashlib.sha256(active_session_token.encode("utf-8")).hexdigest()
    expired_session_hash = hashlib.sha256(b"legacy-expired-token").hexdigest()
    revoked_session_hash = hashlib.sha256(b"legacy-revoked-token").hexdigest()

    fk_clause = (
        "REFERENCES users(user_id) ON DELETE CASCADE"
        if sessions_cascade_fk
        else "REFERENCES users(user_id)"
    )

    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(
            f"""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                role TEXT NOT NULL CHECK (role IN ('ADMIN', 'USER')),
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL,
                created_by TEXT,
                updated_at TEXT NOT NULL,
                last_login_at TEXT,
                password_updated_at TEXT NOT NULL
            );

            CREATE TABLE sessions (
                session_id_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL {fk_clause},
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );

            CREATE TABLE login_attempts (
                attempt_key TEXT PRIMARY KEY,
                failed_count INTEGER NOT NULL DEFAULT 0,
                first_failed_at TEXT,
                last_failed_at TEXT,
                locked_until TEXT
            );

            CREATE TABLE auth_audit_log (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                actor_username TEXT,
                target_username TEXT,
                outcome TEXT NOT NULL,
                detail TEXT NOT NULL
            );

            CREATE INDEX idx_sessions_user_id ON sessions(user_id);
            CREATE INDEX idx_audit_occurred ON auth_audit_log(occurred_at);
            """
        )

        admin_id: int | None = None
        if include_active_admin:
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                )
                VALUES (?, 'ADMIN', ?, 1, ?, ?, ?, ?, ?);
                """,
                (
                    LEGACY_ADMIN_USER,
                    admin_hash,
                    now.isoformat(),
                    LEGACY_ADMIN_USER,
                    now.isoformat(),
                    now.isoformat(),
                    admin_updated_at,
                ),
            )
            admin_id = int(cur.lastrowid)

        user_id: int | None = None
        if include_extra_users:
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                )
                VALUES (?, 'USER', ?, 1, ?, ?, ?, NULL, ?);
                """,
                (
                    LEGACY_USER_NAME,
                    user_hash,
                    now.isoformat(),
                    LEGACY_ADMIN_USER,
                    now.isoformat(),
                    (now + timedelta(minutes=5)).isoformat(),
                ),
            )
            user_id = int(cur.lastrowid)

            conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                )
                VALUES (?, 'USER', ?, 0, ?, ?, ?, NULL, ?);
                """,
                (
                    LEGACY_DISABLED_NAME,
                    disabled_hash,
                    now.isoformat(),
                    LEGACY_ADMIN_USER,
                    now.isoformat(),
                    (now + timedelta(minutes=10)).isoformat(),
                ),
            )

        session_owner = admin_id if admin_id is not None else user_id
        if session_owner is not None:
            recent_dt = datetime.now(timezone.utc) - timedelta(minutes=2)
            future_exp = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()
            past_exp = (now - timedelta(hours=1)).isoformat()
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id_hash, user_id, created_at, last_seen_at, expires_at, revoked_at
                )
                VALUES (?, ?, ?, ?, ?, NULL);
                """,
                (
                    active_session_hash,
                    session_owner,
                    recent_dt.isoformat(),
                    recent_dt.isoformat(),
                    future_exp,
                ),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id_hash, user_id, created_at, last_seen_at, expires_at, revoked_at
                )
                VALUES (?, ?, ?, ?, ?, NULL);
                """,
                (expired_session_hash, session_owner, now.isoformat(), now.isoformat(), past_exp),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id_hash, user_id, created_at, last_seen_at, expires_at, revoked_at
                )
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    revoked_session_hash,
                    session_owner,
                    now.isoformat(),
                    now.isoformat(),
                    future_exp,
                    now.isoformat(),
                ),
            )

        conn.execute(
            """
            INSERT INTO login_attempts (
                attempt_key, failed_count, first_failed_at, last_failed_at, locked_until
            )
            VALUES (?, 0, NULL, NULL, NULL);
            """,
            (LEGACY_ADMIN_USER,),
        )
        conn.execute(
            """
            INSERT INTO login_attempts (
                attempt_key, failed_count, first_failed_at, last_failed_at, locked_until
            )
            VALUES (?, 2, ?, ?, NULL);
            """,
            (LEGACY_USER_NAME, now.isoformat(), (now + timedelta(minutes=1)).isoformat()),
        )

        if include_bootstrap_audit:
            conn.execute(
                """
                INSERT INTO auth_audit_log (
                    occurred_at, event_type, actor_username, target_username, outcome, detail
                )
                VALUES (?, 'INITIAL_ADMIN_CREATED', ?, ?, 'SUCCESS', 'legacy local bootstrap');
                """,
                (now.isoformat(), LEGACY_ADMIN_USER, LEGACY_ADMIN_USER),
            )
        conn.execute(
            """
            INSERT INTO auth_audit_log (
                occurred_at, event_type, actor_username, target_username, outcome, detail
            )
            VALUES (?, 'LOGIN', ?, ?, 'SUCCESS', 'legacy interactive login');
            """,
            ((now + timedelta(minutes=2)).isoformat(), LEGACY_ADMIN_USER, LEGACY_ADMIN_USER),
        )
        conn.commit()

    return {
        "admin_hash": admin_hash,
        "user_hash": user_hash,
        "disabled_hash": disabled_hash,
        "active_session_token": active_session_token,
        "expired_session_hash": expired_session_hash,
        "revoked_session_hash": revoked_session_hash,
        "admin_updated_at": admin_updated_at,
    }


class TestLegacyFourTableAuthMigration(unittest.TestCase):
    """Comprehensive isolated verification for WP-B2.0.1 and WP-B2.0.2."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source_db = self.root / "legacy_src" / "auth.db"
        self.dest_db = self.root / "service_dst" / "auth.db"
        self.services: list[AuthService] = []

    def tearDown(self) -> None:
        for svc in self.services:
            svc.close(wait=True)
        self.temp_dir.cleanup()

    def _open_migrated(self, path: Path, *, restrict_dir_permissions: bool = False) -> AuthService:
        svc = AuthService(db_path=path, restrict_dir_permissions=restrict_dir_permissions)
        self.services.append(svc)
        return svc

    def test_01_successful_migration_preserves_users_history_sessions_and_source_immutability(self) -> None:
        seeded = _create_legacy_four_table_db(self.source_db)
        src_sha_before = _sha256_file(self.source_db)
        src_mtime_before = self.source_db.stat().st_mtime_ns
        src_entries_before = sorted(p.name for p in self.source_db.parent.iterdir())

        result = migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)

        self.assertEqual(result.source_schema_version, 0)
        self.assertEqual(result.target_schema_version, AUTH_SCHEMA_LATEST_VERSION)
        self.assertEqual(result.migrated_user_count, 3)
        self.assertEqual(result.active_admin_count, 1)
        self.assertEqual(result.preserved_session_count, 3)
        self.assertEqual(result.preserved_login_attempt_count, 2)
        self.assertEqual(result.preserved_audit_log_count, 3)
        self.assertEqual(result.password_history_count, 3)
        self.assertEqual(result.bootstrap_tokens_row_count, 0)
        self.assertTrue(result.has_any_admin)
        self.assertFalse(result.has_bootstrap_secret)

        # Source DB and directory remain completely unchanged.
        self.assertEqual(_sha256_file(self.source_db), src_sha_before)
        self.assertEqual(self.source_db.stat().st_mtime_ns, src_mtime_before)
        self.assertEqual(sorted(p.name for p in self.source_db.parent.iterdir()), src_entries_before)

        svc = self._open_migrated(self.dest_db, restrict_dir_permissions=True)
        self.assertTrue(svc.has_any_admin())
        self.assertFalse(svc.has_bootstrap_secret())
        with self.assertRaises(InitialSetupError):
            svc.provision_bootstrap_secret("Test#BlockedBootstrap!2026")
        with self.assertRaises(InitialSetupError):
            svc.create_initial_admin("another.admin", LEGACY_ADMIN_PASS, LEGACY_ADMIN_PASS)

        legacy_sess = svc.validate_session(str(seeded["active_session_token"]))
        self.assertEqual(legacy_sess.username, LEGACY_ADMIN_USER)
        self.assertEqual(legacy_sess.role, UserRole.ADMIN)
        self.assertFalse(legacy_sess.must_change_password)

        admin_sess = svc.authenticate(LEGACY_ADMIN_USER, LEGACY_ADMIN_PASS)
        self.assertEqual(admin_sess.user.role, UserRole.ADMIN)
        self.assertFalse(admin_sess.user.must_change_password)
        created_user = svc.create_user(
            admin_sess.session_token,
            username="post.migration.user",
            password="PostMig#User!2026Strong",
            confirm_password="PostMig#User!2026Strong",
            role=UserRole.USER,
        )
        self.assertEqual(created_user.role, UserRole.USER)
        self.assertTrue(created_user.is_active)
        new_user_sess = svc.authenticate("post.migration.user", "PostMig#User!2026Strong")
        self.assertEqual(new_user_sess.user.role, UserRole.USER)
        self.assertFalse(new_user_sess.user.must_change_password)

        user_sess = svc.authenticate(LEGACY_USER_NAME, LEGACY_USER_PASS)
        self.assertEqual(user_sess.user.role, UserRole.USER)
        self.assertFalse(user_sess.user.must_change_password)
        with self.assertRaises(AuthError):
            svc.authenticate(LEGACY_DISABLED_NAME, LEGACY_DISABLED_PASS)

        with contextlib.closing(sqlite3.connect(f"{self.dest_db.as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
                ).fetchall()
            }
            self.assertEqual(
                tables,
                {
                    "users",
                    "sessions",
                    "login_attempts",
                    "auth_audit_log",
                    "bootstrap_tokens",
                    "schema_migrations",
                    "password_history",
                },
            )
            mig_versions = [
                int(r["version"])
                for r in conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version ASC;"
                ).fetchall()
            ]
            self.assertEqual(mig_versions, [1, 2])

            hist_rows = conn.execute(
                """
                SELECT u.username, ph.password_hash, ph.created_at, u.password_hash AS current_hash,
                       u.password_updated_at, u.must_change_password
                FROM password_history ph
                JOIN users u ON u.user_id = ph.user_id
                WHERE u.username IN (?, ?, ?)
                ORDER BY ph.history_id ASC;
                """,
                (LEGACY_ADMIN_USER, LEGACY_USER_NAME, LEGACY_DISABLED_NAME),
            ).fetchall()
            self.assertEqual(len(hist_rows), 3)
            for row in hist_rows:
                self.assertEqual(row["password_hash"], row["current_hash"])
                self.assertEqual(row["created_at"], row["password_updated_at"])
                self.assertEqual(int(row["must_change_password"]), 0)

            exp_row = conn.execute(
                "SELECT revoked_at FROM sessions WHERE session_id_hash = ?;",
                (seeded["expired_session_hash"],),
            ).fetchone()
            rev_row = conn.execute(
                "SELECT revoked_at FROM sessions WHERE session_id_hash = ?;",
                (seeded["revoked_session_hash"],),
            ).fetchone()
            self.assertIsNotNone(exp_row)
            self.assertIsNotNone(rev_row)
            self.assertIsNotNone(rev_row["revoked_at"])

            mig_audit = conn.execute(
                "SELECT actor_username, target_username, outcome, detail "
                "FROM auth_audit_log WHERE event_type = 'AUTH_SCHEMA_MIGRATED';"
            ).fetchone()
            self.assertIsNotNone(mig_audit)
            self.assertEqual(mig_audit["actor_username"], "SYSTEM")
            self.assertIsNone(mig_audit["target_username"])
            self.assertEqual(mig_audit["outcome"], "SUCCESS")
            self.assertEqual(mig_audit["detail"], "from_version=0,to_version=2,backfilled_users=3")

    def test_02_migrated_user_cannot_reuse_legacy_password_and_blank_timestamp_survives(self) -> None:
        _create_legacy_four_table_db(self.source_db, blank_admin_password_updated_at=True)
        migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)
        svc = self._open_migrated(self.dest_db)

        admin_sess = svc.authenticate(LEGACY_ADMIN_USER, LEGACY_ADMIN_PASS)
        with self.assertRaises(PasswordPolicyError):
            svc._update_password_with_history_check(
                user_id=admin_sess.user.user_id,
                new_password=LEGACY_ADMIN_PASS,
            )

        svc._update_password_with_history_check(
            user_id=admin_sess.user.user_id,
            new_password="Fresh#AdminPass!2027",
        )
        new_sess = svc.authenticate(LEGACY_ADMIN_USER, "Fresh#AdminPass!2027")
        self.assertEqual(new_sess.user.role, UserRole.ADMIN)

    def test_03_rejects_missing_corrupt_non_legacy_or_bad_fk_sources(self) -> None:
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(self.root / "missing.db", self.dest_db)

        corrupt_path = self.root / "corrupt.db"
        corrupt_path.write_bytes(b"NOT A SQLITE DATABASE")
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(corrupt_path, self.dest_db)
        self.assertFalse(self.dest_db.exists())

        v2_path = self.root / "already_v2.db"
        v2_svc = AuthService(db_path=v2_path, restrict_dir_permissions=False)
        v2_svc.close(wait=True)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(v2_path, self.dest_db)

        no_admin_path = self.root / "no_admin.db"
        _create_legacy_four_table_db(no_admin_path, include_active_admin=False)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(no_admin_path, self.dest_db)

        no_audit_path = self.root / "no_bootstrap_audit.db"
        _create_legacy_four_table_db(no_audit_path, include_bootstrap_audit=False)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(no_audit_path, self.dest_db)

        extra_table_path = self.root / "extra_table.db"
        _create_legacy_four_table_db(extra_table_path)
        with contextlib.closing(sqlite3.connect(str(extra_table_path))) as conn:
            conn.execute("CREATE TABLE rogue_table (id INTEGER PRIMARY KEY);")
            conn.commit()
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(extra_table_path, self.dest_db)

        bad_col_path = self.root / "bad_cols.db"
        _create_legacy_four_table_db(bad_col_path)
        with contextlib.closing(sqlite3.connect(str(bad_col_path))) as conn:
            conn.execute("ALTER TABLE users DROP COLUMN password_updated_at;")
            conn.commit()
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(bad_col_path, self.dest_db)

        v1_five_path = self.root / "v1_five.db"
        _create_legacy_four_table_db(v1_five_path)
        with contextlib.closing(sqlite3.connect(str(v1_five_path))) as conn:
            conn.execute(
                "CREATE TABLE bootstrap_tokens ("
                "token_id INTEGER PRIMARY KEY CHECK (token_id = 1), "
                "token_hash TEXT NOT NULL, created_at TEXT NOT NULL, "
                "consumed_at TEXT, consumed_by TEXT);"
            )
            conn.commit()
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(v1_five_path, self.dest_db)

        no_idx_path = self.root / "no_idx.db"
        _create_legacy_four_table_db(no_idx_path)
        with contextlib.closing(sqlite3.connect(str(no_idx_path))) as conn:
            conn.execute("DROP INDEX idx_sessions_user_id;")
            conn.commit()
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(no_idx_path, self.dest_db)

        empty_hash_path = self.root / "empty_hash.db"
        _create_legacy_four_table_db(empty_hash_path)
        with contextlib.closing(sqlite3.connect(str(empty_hash_path))) as conn:
            conn.execute("UPDATE users SET password_hash = '' WHERE username = ?;", (LEGACY_USER_NAME,))
            conn.commit()
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(empty_hash_path, self.dest_db)

        # C-3: Missing ON DELETE CASCADE foreign key on sessions.user_id
        bad_fk_path = self.root / "bad_fk.db"
        _create_legacy_four_table_db(bad_fk_path, sessions_cascade_fk=False)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(bad_fk_path, self.dest_db)

        self.assertFalse(self.dest_db.exists())

    def test_04_destination_safety_sidecar_collisions_and_default_local_protection(self) -> None:
        _create_legacy_four_table_db(self.source_db)

        with self.assertRaises(DestinationExistsError):
            migrate_legacy_four_table_auth_db(self.source_db, self.source_db)

        self.dest_db.parent.mkdir(parents=True, exist_ok=True)
        self.dest_db.write_bytes(b"existing-protected-data")
        dst_sha_before = _sha256_file(self.dest_db)
        with self.assertRaises(DestinationExistsError):
            migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)
        self.assertEqual(_sha256_file(self.dest_db), dst_sha_before)

        zero_dst = self.root / "zero_dst.db"
        zero_dst.write_bytes(b"")
        with self.assertRaises(DestinationExistsError):
            migrate_legacy_four_table_auth_db(self.source_db, zero_dst)

        # C-1: Pre-existing -wal, -shm, and -journal sidecar collisions are rejected untouched.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar_dst = self.root / f"sidecar_{suffix[1:]}" / "auth.db"
            sidecar_dst.parent.mkdir(parents=True, exist_ok=True)
            sidecar_file = Path(f"{sidecar_dst}{suffix}")
            sidecar_file.write_bytes(b"preexisting-sidecar")
            sidecar_sha = _sha256_file(sidecar_file)
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, sidecar_dst)
            self.assertFalse(sidecar_dst.exists())
            self.assertEqual(_sha256_file(sidecar_file), sidecar_sha)

        fake_localappdata = self.root / "fake_localappdata"
        protected_default = fake_localappdata / "SE-AI-VSM" / "auth.db"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_localappdata)}):
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, protected_default)
        self.assertFalse(protected_default.exists())

    def test_05_mid_tx_rollback_pre_promote_race_and_cross_device_fail_closed(self) -> None:
        _create_legacy_four_table_db(self.source_db)
        src_sha_before = _sha256_file(self.source_db)

        def fail_mid_tx(conn: sqlite3.Connection) -> None:
            raise RuntimeError("Simulated mid-migration failure")

        with self.assertRaisesRegex(RuntimeError, "Simulated mid-migration failure"):
            migrate_legacy_four_table_auth_db(
                self.source_db,
                self.dest_db,
                _test_tx_hook=fail_mid_tx,
            )

        self.assertFalse(self.dest_db.exists())
        self.assertEqual(_sha256_file(self.source_db), src_sha_before)
        leftover = list(self.dest_db.parent.iterdir()) if self.dest_db.parent.exists() else []
        self.assertEqual(leftover, [])

        # C-1: Destination appears immediately before atomic promotion -> loser fails closed,
        # winner's file is untouched, staging artifacts are cleaned, and os.replace is never called.
        race_dst = self.root / "race_dst" / "auth.db"

        def create_winner_right_before_promote(target: Path) -> None:
            target.write_bytes(b"WINNER-SENTINEL-DB")

        with patch("os.replace", side_effect=AssertionError("os.replace must never be called")):
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(
                    self.source_db,
                    race_dst,
                    _test_pre_promote_hook=create_winner_right_before_promote,
                )

        self.assertEqual(race_dst.read_bytes(), b"WINNER-SENTINEL-DB")
        self.assertEqual(sorted(p.name for p in race_dst.parent.iterdir()), ["auth.db"])

        # C-1: Direct atomic promotion refuses overwrite and cross-device failure never falls back.
        s_file = self.root / "stage_direct.db"
        d_file = self.root / "dst_direct.db"
        s_file.write_bytes(b"NEW")
        d_file.write_bytes(b"EXISTING")
        with patch("os.replace", side_effect=AssertionError("os.replace must never be called")):
            with self.assertRaises(DestinationExistsError):
                _atomic_promote_no_overwrite(s_file, d_file)
        self.assertEqual(d_file.read_bytes(), b"EXISTING")

        # Simulate mismatched filesystem st_dev between staging_dir and dst_path.parent
        cross_staging = self.root / "cross_stage"
        cross_staging.mkdir()
        real_lstat = os.lstat

        def fake_lstat(path: Path | str, *args, **kwargs):
            st_res = real_lstat(path, *args, **kwargs)
            if os.path.abspath(path).lower() == os.path.abspath(cross_staging).lower():
                class _CrossDevStatProxy:
                    def __init__(self, base):
                        self._base = base
                        self.st_dev = int(base.st_dev) + 9999
                        self.st_file_attributes = getattr(base, "st_file_attributes", 0) or 0

                    def __getattr__(self, name):
                        return getattr(self._base, name)

                return _CrossDevStatProxy(st_res)
            return st_res

        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=fake_lstat):
            with self.assertRaisesRegex(LegacyMigrationError, "same filesystem"):
                migrate_legacy_four_table_auth_db(
                    self.source_db,
                    self.root / "cross_dst" / "auth.db",
                    staging_dir=cross_staging,
                )

    def test_06_concurrent_migrations_exactly_one_wins_and_loser_preserves_winner(self) -> None:
        _create_legacy_four_table_db(self.source_db)
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, object]] = []

        def worker(tag: str) -> None:
            def sync_before_promote(_dst: Path) -> None:
                barrier.wait(timeout=10.0)

            try:
                res = migrate_legacy_four_table_auth_db(
                    self.source_db,
                    self.dest_db,
                    _test_pre_promote_hook=sync_before_promote,
                )
                outcomes.append(("ok", res))
            except Exception as exc:  # noqa: BLE001
                outcomes.append(("err", exc))

        with patch("os.replace", side_effect=AssertionError("os.replace must never be called")):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(worker, "w1")
                f2 = pool.submit(worker, "w2")
                f1.result(timeout=20.0)
                f2.result(timeout=20.0)

        wins = [item for item in outcomes if item[0] == "ok"]
        losses = [item for item in outcomes if item[0] == "err"]
        self.assertEqual(len(wins), 1, f"Expected 1 winner, got {outcomes}")
        self.assertEqual(len(losses), 1, f"Expected 1 loser, got {outcomes}")
        self.assertIsInstance(losses[0][1], DestinationExistsError)

        # Winner DB must open cleanly, authenticate legacy ADMIN, and leave zero staging leftovers.
        self.assertEqual(sorted(p.name for p in self.dest_db.parent.iterdir()), ["auth.db"])
        svc = self._open_migrated(self.dest_db)
        login_res = svc.authenticate(LEGACY_ADMIN_USER, LEGACY_ADMIN_PASS)
        self.assertEqual(login_res.user.role, UserRole.ADMIN)

    def test_07_c2_wal_and_rollback_modes_no_source_sidecars_and_rejects_corrupt_wal(self) -> None:
        # 1. Rollback-journal mode with explicit verification that sqlite3.connect never targets src dir
        _create_legacy_four_table_db(self.source_db)
        src_dir_before = sorted(p.name for p in self.source_db.parent.iterdir())
        real_connect = sqlite3.connect

        def guarded_connect(database, *args, **kwargs):
            db_str = str(database)
            if str(self.source_db.parent) in db_str or str(self.source_db) in db_str:
                raise AssertionError(f"SQLite must never open inside source directory: {db_str}")
            return real_connect(database, *args, **kwargs)

        with patch("scripts.migrate_legacy_auth_db.sqlite3.connect", side_effect=guarded_connect):
            res_rb = migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)
        self.assertEqual(res_rb.migrated_user_count, 3)
        self.assertEqual(sorted(p.name for p in self.source_db.parent.iterdir()), src_dir_before)

        # 2. WAL mode with both -wal and -shm present + committed uncheckpointed user
        wal_src = self.root / "wal_with_shm" / "auth.db"
        _create_legacy_four_table_db(wal_src)
        wal_conn = sqlite3.connect(str(wal_src))
        wal_conn.execute("PRAGMA journal_mode = WAL;")
        wal_conn.execute("PRAGMA wal_autocheckpoint = 0;")
        now_ts = datetime.now(timezone.utc).isoformat()
        wal_conn.execute(
            """
            INSERT INTO users (
                username, role, password_hash, is_active,
                created_at, created_by, updated_at, last_login_at, password_updated_at
            )
            VALUES (?, 'USER', ?, 1, ?, ?, ?, NULL, ?);
            """,
            (
                "wal.committed.user",
                hash_password("Wal#Committed!2026Strong"),
                now_ts,
                LEGACY_ADMIN_USER,
                now_ts,
                now_ts,
            ),
        )
        wal_conn.commit()
        # Add an uncommitted transaction frame to confirm uncommitted data is NOT promoted.
        wal_conn.execute(
            "INSERT INTO login_attempts VALUES ('uncommitted.probe', 9, ?, ?, NULL);",
            (now_ts, now_ts),
        )

        wal_file = Path(f"{wal_src}-wal")
        shm_file = Path(f"{wal_src}-shm")
        self.assertTrue(wal_file.exists())
        self.assertTrue(shm_file.exists())
        src_sha_wal = _sha256_file(wal_src)
        wal_sha = _sha256_file(wal_file)
        entries_wal = sorted(p.name for p in wal_src.parent.iterdir())

        wal_dst = self.root / "wal_with_shm_dst" / "auth.db"
        try:
            res_wal = migrate_legacy_four_table_auth_db(wal_src, wal_dst)
            self.assertEqual(_sha256_file(wal_src), src_sha_wal)
            self.assertEqual(_sha256_file(wal_file), wal_sha)
            self.assertEqual(sorted(p.name for p in wal_src.parent.iterdir()), entries_wal)
        finally:
            wal_conn.rollback()
            wal_conn.close()

        self.assertEqual(res_wal.migrated_user_count, 4)
        self.assertEqual(res_wal.preserved_login_attempt_count, 2)

        svc_wal = self._open_migrated(wal_dst)
        wal_login = svc_wal.authenticate("wal.committed.user", "Wal#Committed!2026Strong")
        self.assertEqual(wal_login.user.role, UserRole.USER)

        # 3. WAL mode with missing -shm: committed WAL preserved AND NO -shm created beside source
        orphan_dir = self.root / "wal_no_shm"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        orphan_src = orphan_dir / "auth.db"
        orphan_wal = Path(f"{orphan_src}-wal")
        shutil_src_conn = sqlite3.connect(str(wal_src))
        shutil_src_conn.close()
        # Re-seed clean WAL with uncheckpointed committed row, snapshot db + -wal without -shm
        seed_no_shm = self.root / "seed_no_shm" / "auth.db"
        _create_legacy_four_table_db(seed_no_shm)
        c2 = sqlite3.connect(str(seed_no_shm))
        c2.execute("PRAGMA journal_mode = WAL;")
        c2.execute("PRAGMA wal_autocheckpoint = 0;")
        c2.execute(
            "INSERT INTO login_attempts VALUES ('wal.no.shm.attempt', 1, ?, ?, NULL);",
            (now_ts, now_ts),
        )
        c2.commit()
        orphan_src.write_bytes(seed_no_shm.read_bytes())
        orphan_wal.write_bytes(Path(f"{seed_no_shm}-wal").read_bytes())
        c2.close()

        self.assertFalse(Path(f"{orphan_src}-shm").exists())
        entries_before_no_shm = sorted(p.name for p in orphan_dir.iterdir())
        orphan_dst = self.root / "wal_no_shm_dst" / "auth.db"
        with patch("scripts.migrate_legacy_auth_db.sqlite3.connect", side_effect=guarded_connect):
            res_no_shm = migrate_legacy_four_table_auth_db(orphan_src, orphan_dst)
        self.assertEqual(res_no_shm.preserved_login_attempt_count, 3)
        self.assertEqual(sorted(p.name for p in orphan_dir.iterdir()), entries_before_no_shm)
        self.assertFalse(Path(f"{orphan_src}-shm").exists())

        # 4. Inconsistent / corrupt WAL and active rollback journal states rejected
        # 4a: Corrupt WAL magic bytes
        bad_wal_dir = self.root / "bad_wal_magic"
        bad_wal_dir.mkdir(parents=True, exist_ok=True)
        bad_wal_src = bad_wal_dir / "auth.db"
        bad_wal_src.write_bytes(orphan_src.read_bytes())
        Path(f"{bad_wal_src}-wal").write_bytes(b"CORRUPT_WAL_HEADER" + b"\x00" * 64)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(bad_wal_src, self.root / "bad_wal_dst1" / "auth.db")
        self.assertEqual(sorted(p.name for p in bad_wal_dir.iterdir()), ["auth.db", "auth.db-wal"])

        # 4b: Corrupt WAL frame checksum
        bad_cksum_dir = self.root / "bad_wal_cksum"
        bad_cksum_dir.mkdir(parents=True, exist_ok=True)
        bad_cksum_src = bad_cksum_dir / "auth.db"
        bad_cksum_src.write_bytes(orphan_src.read_bytes())
        wal_mut = bytearray(orphan_wal.read_bytes())
        wal_mut[-10] ^= 0xFF
        Path(f"{bad_cksum_src}-wal").write_bytes(bytes(wal_mut))
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(bad_cksum_src, self.root / "bad_wal_dst2" / "auth.db")

        # 4c: -wal present on rollback-mode DB
        mismatch_dir = self.root / "wal_mismatch"
        mismatch_dir.mkdir(parents=True, exist_ok=True)
        mismatch_src = mismatch_dir / "auth.db"
        mismatch_src.write_bytes(self.source_db.read_bytes())
        Path(f"{mismatch_src}-wal").write_bytes(orphan_wal.read_bytes())
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(mismatch_src, self.root / "bad_wal_dst3" / "auth.db")

        # 4d: Active non-zero rollback -journal present
        hot_j_dir = self.root / "hot_journal"
        hot_j_dir.mkdir(parents=True, exist_ok=True)
        hot_j_src = hot_j_dir / "auth.db"
        hot_j_src.write_bytes(self.source_db.read_bytes())
        Path(f"{hot_j_src}-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 512)
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(hot_j_src, self.root / "bad_wal_dst4" / "auth.db")

    def test_08_c3_path_traversal_symlinks_and_reparse_point_protection(self) -> None:
        _create_legacy_four_table_db(self.source_db)

        # Path traversal & stream syntax rejected
        with self.assertRaises(LegacySourceValidationError):
            migrate_legacy_four_table_auth_db(
                self.root / "legacy_src" / ".." / "legacy_src" / "auth.db",
                self.dest_db,
            )
        with self.assertRaises(DestinationExistsError):
            migrate_legacy_four_table_auth_db(
                self.source_db,
                self.root / "service_dst" / ".." / "service_dst" / "auth.db",
            )
        with self.assertRaises(DestinationExistsError):
            migrate_legacy_four_table_auth_db(
                self.source_db,
                self.root / "service_dst" / "auth.db:stream",
            )

        # Deterministic mocked lstat checks for leaf/parent symlinks, junctions, and staging_dir
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        real_lstat = os.lstat

        def make_reparse_lstat(blocked_target: Path, *, as_symlink: bool = False):
            target_str = os.path.abspath(blocked_target).lower()

            def _fake_lstat(path: Path | str, *args, **kwargs):
                if os.path.abspath(path).lower() == target_str:
                    try:
                        base = real_lstat(path, *args, **kwargs)
                    except FileNotFoundError:
                        base = real_lstat(self.source_db)

                    class _ReparseStatProxy:
                        def __init__(self, orig):
                            self._orig = orig
                            self.st_mode = (
                                (stat.S_IFLNK | 0o777) if as_symlink else orig.st_mode
                            )
                            self.st_file_attributes = (
                                (getattr(orig, "st_file_attributes", 0) or 0)
                                | (0 if as_symlink else reparse_flag)
                            )

                        def __getattr__(self, name):
                            return getattr(self._orig, name)

                    return _ReparseStatProxy(base)
                return real_lstat(path, *args, **kwargs)

            return _fake_lstat

        # Source leaf symlink
        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=make_reparse_lstat(self.source_db, as_symlink=True)):
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)

        # Source parent directory reparse point / junction
        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=make_reparse_lstat(self.source_db.parent)):
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)

        # Destination leaf symlink
        dst_leaf_link = self.root / "dst_leaf_link.db"
        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=make_reparse_lstat(dst_leaf_link, as_symlink=True)):
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, dst_leaf_link)

        # Destination parent directory reparse point / junction
        self.dest_db.parent.mkdir(parents=True, exist_ok=True)
        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=make_reparse_lstat(self.dest_db.parent)):
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, self.dest_db)

        # Staging directory reparse point
        unsafe_staging = self.root / "unsafe_staging"
        unsafe_staging.mkdir(parents=True, exist_ok=True)
        with patch("scripts.migrate_legacy_auth_db.os.lstat", side_effect=make_reparse_lstat(unsafe_staging)):
            with self.assertRaises(LegacyMigrationError):
                migrate_legacy_four_table_auth_db(
                    self.source_db,
                    self.root / "clean_dst" / "auth.db",
                    staging_dir=unsafe_staging,
                )

    def test_09_c3_real_windows_symlink_and_junction_when_permitted(self) -> None:
        _create_legacy_four_table_db(self.source_db)
        real_src_dir = self.source_db.parent
        junc_dir = self.root / "src_junction_dir"
        sym_file = self.root / "src_leaf_symlink.db"

        tested_real_feature = False
        # Test real NTFS junction if permitted by environment/sandbox
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_dir), str(real_src_dir)],
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0 and junc_dir.exists():
                tested_real_feature = True
                with self.assertRaises(LegacySourceValidationError):
                    migrate_legacy_four_table_auth_db(junc_dir / "auth.db", self.dest_db)
                with self.assertRaises(DestinationExistsError):
                    migrate_legacy_four_table_auth_db(self.source_db, junc_dir / "new_auth.db")

        # Test real symlink if privilege allows
        try:
            os.symlink(str(self.source_db), str(sym_file))
        except OSError:
            sym_file = None
        if sym_file is not None:
            tested_real_feature = True
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db(sym_file, self.dest_db)
            dst_sym = self.root / "dst_leaf_sym.db"
            os.symlink(str(self.dest_db), str(dst_sym))
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, dst_sym)

        if not tested_real_feature:
            self.skipTest(
                "Windows environment/sandbox does not permit unprivileged NTFS junction or symlink creation "
                "(lstat-mocked reparse/symlink tests in test_08 cover the exact detection paths)."
            )

    def test_10_cli_json_and_plaintext_outputs_emit_no_secrets(self) -> None:
        seeded = _create_legacy_four_table_db(self.source_db)

        # JSON output
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            rc = migrate_cli_main(
                [
                    "--source",
                    str(self.source_db),
                    "--destination",
                    str(self.dest_db),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        rendered = stdout_buf.getvalue()
        payload = json.loads(rendered)
        self.assertEqual(payload["source_schema_version"], 0)
        self.assertEqual(payload["target_schema_version"], AUTH_SCHEMA_LATEST_VERSION)
        self.assertEqual(payload["migrated_user_count"], 3)
        self.assertEqual(payload["password_history_count"], 3)
        self.assertTrue(payload["has_any_admin"])
        self.assertFalse(payload["has_bootstrap_secret"])

        # Plain-text stdout mode (without --json)
        plain_dst = self.root / "plain_dst" / "auth.db"
        plain_out = io.StringIO()
        plain_err = io.StringIO()
        with contextlib.redirect_stdout(plain_out), contextlib.redirect_stderr(plain_err):
            plain_rc = migrate_cli_main(
                [
                    "--source",
                    str(self.source_db),
                    "--destination",
                    str(plain_dst),
                ]
            )
        self.assertEqual(plain_rc, 0)
        self.assertEqual(plain_err.getvalue(), "")
        plain_text = plain_out.getvalue()
        self.assertIn("migration succeeded", plain_text)
        self.assertIn("schema v0 -> v2", plain_text)

        for output_str in (rendered, plain_text):
            for sensitive in (
                LEGACY_ADMIN_USER,
                LEGACY_USER_NAME,
                LEGACY_DISABLED_NAME,
                LEGACY_ADMIN_PASS,
                str(seeded["admin_hash"]),
                str(seeded["active_session_token"]),
            ):
                self.assertNotIn(sensitive, output_str)

        bad_dst = self.root / "cli_fail_dst" / "auth.db"
        err_out = io.StringIO()
        err_err = io.StringIO()
        with contextlib.redirect_stdout(err_out), contextlib.redirect_stderr(err_err):
            bad_rc = migrate_cli_main(
                ["--source", str(self.root / "does_not_exist.db"), "--destination", str(bad_dst)]
            )
        self.assertEqual(bad_rc, 1)
        self.assertIn("ERROR:", err_err.getvalue())
        self.assertFalse(bad_dst.exists())

    def test_11_m1_relative_and_absolute_ads_and_valid_paths(self) -> None:
        _create_legacy_four_table_db(self.source_db)
        src_sha_before = _sha256_file(self.source_db)

        orig_cwd = os.getcwd()
        ads_cwd = self.root / "ads_cwd"
        ads_cwd.mkdir(parents=True, exist_ok=True)
        try:
            os.chdir(ads_cwd)

            # Relative ADS destination ('auth.db:ads') rejected before any FS mutation
            with patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run before ADS rejection")):
                with self.assertRaises(DestinationExistsError):
                    migrate_legacy_four_table_auth_db(self.source_db, "auth.db:ads")

            # Relative nested ADS destination ('folder/auth.db:ads') rejected before mkdir
            with patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run before ADS rejection")):
                with self.assertRaises(DestinationExistsError):
                    migrate_legacy_four_table_auth_db(self.source_db, Path("folder/auth.db:ads"))
            self.assertFalse((ads_cwd / "folder").exists())

            # Relative ADS source ('auth.db:ads' and 'folder/auth.db:ads') rejected
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db("auth.db:ads", self.dest_db)
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db(Path("folder/auth.db:ads"), self.dest_db)

            # Relative ADS staging_dir rejected
            with self.assertRaises(LegacyMigrationError):
                migrate_legacy_four_table_auth_db(
                    self.source_db,
                    self.dest_db,
                    staging_dir="stage_dir:ads",
                )

            # Trailing dot segment rejected even before Win32 normalization
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, "trailing_dot.")

            # Absolute ADS destination and source paths rejected
            with self.assertRaises(DestinationExistsError):
                migrate_legacy_four_table_auth_db(self.source_db, self.root / "abs_dst" / "auth.db:ads")
            with self.assertRaises(LegacySourceValidationError):
                migrate_legacy_four_table_auth_db(self.root / "legacy_src" / "auth.db:ads", self.dest_db)

            # Normal relative source and relative destination remain valid
            local_src = ads_cwd / "clean_src" / "auth.db"
            local_src.parent.mkdir(parents=True, exist_ok=True)
            local_src.write_bytes(self.source_db.read_bytes())
            res_rel = migrate_legacy_four_table_auth_db(
                Path("clean_src/auth.db"),
                Path("clean_dst/migrated.db"),
            )
            self.assertTrue((ads_cwd / "clean_dst" / "migrated.db").exists())
            self.assertEqual(res_rel.migrated_user_count, 3)

            # Valid Windows drive-letter absolute path succeeds cleanly
            abs_drive_dst = self.root / "abs_drive_dst" / "auth.db"
            res_abs = migrate_legacy_four_table_auth_db(self.source_db, abs_drive_dst)
            self.assertTrue(abs_drive_dst.exists())
            self.assertEqual(res_abs.migrated_user_count, 3)
        finally:
            os.chdir(orig_cwd)

        self.assertEqual(_sha256_file(self.source_db), src_sha_before)

    def test_12_l1_keyboard_interrupt_and_cleanup_failure_preservation(self) -> None:
        _create_legacy_four_table_db(self.source_db)

        # 1. Pre-existing ancestor remains; newly created multi-level empty dirs removed on KeyboardInterrupt
        existing_root = self.root / "existing_root"
        existing_root.mkdir(parents=True, exist_ok=True)
        ki_dst = existing_root / "new_level_1" / "new_level_2" / "auth.db"

        def raise_ki_tx(_conn: sqlite3.Connection) -> None:
            raise KeyboardInterrupt("simulated-user-ctrl-c")

        with self.assertRaises(KeyboardInterrupt) as ki_ctx:
            migrate_legacy_four_table_auth_db(
                self.source_db,
                ki_dst,
                _test_tx_hook=raise_ki_tx,
            )
        self.assertIn("simulated-user-ctrl-c", str(ki_ctx.exception))
        self.assertTrue(existing_root.exists())
        self.assertFalse((existing_root / "new_level_1").exists())
        self.assertEqual(list(existing_root.iterdir()), [])

        # 2. Normal Exception cleanup also removes multi-level empty dirs while keeping pre-existing parent
        err_dst = existing_root / "err_l1" / "err_l2" / "auth.db"

        def raise_runtime_pre_promote(_dst: Path) -> None:
            raise RuntimeError("simulated-pre-promote-failure")

        with self.assertRaisesRegex(RuntimeError, "simulated-pre-promote-failure"):
            migrate_legacy_four_table_auth_db(
                self.source_db,
                err_dst,
                _test_pre_promote_hook=raise_runtime_pre_promote,
            )
        self.assertTrue(existing_root.exists())
        self.assertFalse((existing_root / "err_l1").exists())

        # 3. Non-empty newly-created directory (with concurrent sibling file) is preserved intact
        nonempty_dst = existing_root / "keep_parent" / "keep_child" / "auth.db"

        def create_sibling_and_interrupt(dst_path: Path) -> None:
            (dst_path.parent.parent / "sibling_keep.txt").write_bytes(b"keep-me")
            raise KeyboardInterrupt("interrupt-with-sibling")

        with self.assertRaises(KeyboardInterrupt):
            migrate_legacy_four_table_auth_db(
                self.source_db,
                nonempty_dst,
                _test_pre_promote_hook=create_sibling_and_interrupt,
            )
        # Empty child 'keep_child' is removed, while non-empty 'keep_parent' and sibling remain!
        self.assertFalse(nonempty_dst.parent.exists())
        self.assertTrue((existing_root / "keep_parent" / "sibling_keep.txt").exists())

        # 4. Cleanup failure during KeyboardInterrupt must NOT mask original KeyboardInterrupt
        mask_dst = existing_root / "mask_l1" / "mask_l2" / "auth.db"

        with patch("pathlib.Path.rmdir", side_effect=PermissionError("simulated rmdir denial")):
            with self.assertRaises(KeyboardInterrupt) as mask_ctx:
                migrate_legacy_four_table_auth_db(
                    self.source_db,
                    mask_dst,
                    _test_tx_hook=raise_ki_tx,
                )
        self.assertIn("simulated-user-ctrl-c", str(mask_ctx.exception))
