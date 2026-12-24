"""Tests for Checkpoint 4.4.4 WP-B1 privilege-separated Windows auth service & Named Pipe IPC.

Explicitly separates:
- Real Windows kernel API tests (live Named Pipe creation, kernel DACL verification,
  first-instance collision blocking, real fail-closed unavailable pipe client).
- Unit / mocked-transport / synthetic DACL tests (strict JSON IPC schema validation,
  one-time bootstrap secret + concurrency, RBAC/last-admin across IPC, WAL/SHM/journal
  ACL enforcement, existing permissive ACE detection, and Streamlit fail-closed UI).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import streamlit as st

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from src.auth import (
    AuthService,
    AuthServiceUnavailableError,
    AuthenticationError,
    AuthorizationError,
    BootstrapError,
    InitialSetupError,
    LastAdminError,
    PipeSecurityError,
    RateLimitError,
    StorageSecurityError,
    UserRole,
    cleanup_consumed_bootstrap_file,
)
from src.auth_ipc import (
    MAX_IPC_MESSAGE_BYTES,
    AuthIPCHandler,
    AuthPipeServer,
    InvalidIPCRequestError,
    NamedPipeAuthClient,
    validate_ipc_request,
)
import src.auth_service_win as auth_service_win
from src.auth_service_win import build_verified_service_runtime
if os.name == "nt":
    from src.auth_service_win import SE_AI_VSM_AuthService
from src.config import (
    APP_USER_PRINCIPALS_ENV_VAR,
    AUTH_DB_ENV_VAR,
    AUTH_MODE_ENV_VAR,
    AUTH_PIPE_ENV_VAR,
    ENV_FILE_ENV_VAR,
    RuntimeConfigError,
    get_service_env_file,
    resolve_runtime_env_path,
)
import src.dashboard as dash
import src.db_loader as db_loader
from src.windows_security import (
    CLIENT_PIPE_ACCESS_MASK,
    CONFIG_DIR_READ_TRAVERSE_MASK,
    CONFIG_FILE_READ_MASK,
    DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS,
    DISALLOWED_INSTALL_WRITE_BITS,
    FILE_CREATE_PIPE_INSTANCE_BIT,
    INSTALL_READ_EXECUTE_MASK,
    SID_ADMINISTRATORS,
    SID_ANONYMOUS,
    SID_AUTHENTICATED_USERS,
    SID_EVERYONE,
    SID_SYSTEM,
    SID_USERS,
    STORAGE_FULL_ACCESS_MASK,
    AceRecord,
    DaclSnapshot,
    auth_db_sidecar_paths,
    collect_install_runtime_targets,
    create_secure_named_pipe,
    find_pywin32_service_artifacts,
    find_secret_bearing_files,
    get_current_process_user_sid_str,
    harden_and_verify_auth_storage,
    harden_and_verify_external_config,
    harden_and_verify_install_tree,
    is_user_profile_path,
    read_pipe_dacl_snapshot,
    resolve_authorized_app_principals,
    resolve_strict_service_sid,
    stage_pywin32_service_runtime,
    validate_machine_wide_python_runtime,
    verify_external_config_dacl_snapshot,
    verify_install_tree_dacl_snapshot,
    verify_pipe_dacl_snapshot,
    verify_running_process_identity,
    verify_runtime_sidecar_dacl,
    verify_storage_dacl_snapshot,
)
from scripts.install_auth_service import (
    build_service_environment,
    cleanup_bootstrap_secret_if_consumed,
    configure_service_failure_recovery,
    install_windows_service,
    provision_external_config_acls,
    provision_storage_and_bootstrap,
    register_or_upgrade_service_in_scm,
    verify_all_deployment_acls,
)


ADMIN_PW = "Admin#VSM!2026Strong"
USER_PW = "Operator#VSM!2026Safe"
BOOTSTRAP_SECRET = "BootSecret#2026_Random_Token_Value_XYZ"


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class TestWindowsNamedPipeAndACLSecurity(unittest.TestCase):
    """Tests for real Windows Named Pipe kernel DACLs and SID-based ACL enforcement."""

    def test_01_client_pipe_mask_never_grants_create_pipe_instance_or_generic_write(self) -> None:
        """Verify client access mask strictly excludes FILE_CREATE_PIPE_INSTANCE (0x4) & FILE_GENERIC_WRITE."""
        self.assertEqual(CLIENT_PIPE_ACCESS_MASK & FILE_CREATE_PIPE_INSTANCE_BIT, 0)
        if os.name == "nt":
            import ntsecuritycon
            self.assertNotEqual(
                CLIENT_PIPE_ACCESS_MASK & ntsecuritycon.FILE_GENERIC_WRITE,
                ntsecuritycon.FILE_GENERIC_WRITE,
            )

    @unittest.skipUnless(os.name == "nt", "Windows Named Pipe kernel test requires Windows")
    def test_02_real_windows_named_pipe_dacl_and_first_instance_protection(self) -> None:
        """REAL WINDOWS API: Verify kernel pipe DACL and competing server instance rejection."""
        import pywintypes
        import win32file
        from src.windows_security import get_current_process_user_sid_str

        pipe_name = rf"\\.\pipe\SE_AI_VSM_WPB1_Test_{os.getpid()}"
        owner_sid = get_current_process_user_sid_str()
        server_sids = (SID_SYSTEM, SID_ADMINISTRATORS, owner_sid)
        client_sids = (SID_AUTHENTICATED_USERS, SID_USERS)

        handle = create_secure_named_pipe(
            pipe_name,
            first_instance=True,
            server_sids=server_sids,
            client_sids=client_sids,
            verify_dacl=True,
        )
        try:
            # Inspect REAL Windows kernel DACL on the live pipe handle
            snap = read_pipe_dacl_snapshot(handle)
            verify_pipe_dacl_snapshot(
                snap,
                allowed_server_sids=server_sids,
                allowed_client_sids=client_sids,
            )
            client_aces = [a for a in snap.aces if a.sid_str in client_sids]
            self.assertEqual(len(client_aces), 2)
            for ace in client_aces:
                self.assertEqual(ace.access_mask & FILE_CREATE_PIPE_INSTANCE_BIT, 0)

            # Competing pipe server creation with FIRST_PIPE_INSTANCE must fail
            with self.assertRaises(pywintypes.error) as exc_ctx:
                create_secure_named_pipe(
                    pipe_name,
                    first_instance=True,
                    server_sids=server_sids,
                    client_sids=client_sids,
                    verify_dacl=False,
                )
            self.assertEqual(exc_ctx.exception.winerror, 5)  # ERROR_ACCESS_DENIED
        finally:
            win32file.CloseHandle(handle)

    def test_03_pipe_dacl_verifier_rejects_file_generic_write_or_everyone(self) -> None:
        """MOCKED DACL: Pipe verifier fails closed on 0x4, FILE_GENERIC_WRITE, Everyone, or unknown SID."""
        server_sids = (SID_SYSTEM, SID_ADMINISTRATORS)
        client_sids = (SID_AUTHENTICATED_USERS, SID_USERS)

        # Granting client FILE_CREATE_PIPE_INSTANCE (0x4) must fail closed
        bad_client_0x4 = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, CLIENT_PIPE_ACCESS_MASK | FILE_CREATE_PIPE_INSTANCE_BIT, SID_USERS),
                AceRecord(0, 0, CLIENT_PIPE_ACCESS_MASK, SID_AUTHENTICATED_USERS),
            ),
        )
        with self.assertRaises(PipeSecurityError):
            verify_pipe_dacl_snapshot(
                bad_client_0x4,
                allowed_server_sids=server_sids,
                allowed_client_sids=client_sids,
            )

        # Granting Everyone in pipe DACL must fail closed
        bad_everyone = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, CLIENT_PIPE_ACCESS_MASK, SID_EVERYONE),
            ),
        )
        with self.assertRaises(PipeSecurityError):
            verify_pipe_dacl_snapshot(
                bad_everyone,
                allowed_server_sids=server_sids,
                allowed_client_sids=client_sids,
            )

        # Anonymous SID or missing server SID must fail closed
        bad_anon = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, CLIENT_PIPE_ACCESS_MASK, SID_ANONYMOUS),
            ),
        )
        with self.assertRaises(PipeSecurityError):
            verify_pipe_dacl_snapshot(
                bad_anon,
                allowed_server_sids=server_sids,
                allowed_client_sids=client_sids,
            )

    def test_04_storage_dacl_verifier_detects_permissive_inherited_and_missing_acls(self) -> None:
        """MOCKED DACL: Storage verifier rejects pre-existing permissive, inherited, or unprotected ACEs."""
        service_sid = "S-1-5-80-1111111111-2222222222-3333333333"
        required = (SID_SYSTEM, SID_ADMINISTRATORS, service_sid)

        # Valid protected directory DACL passes
        valid_dir = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, service_sid),
            ),
        )
        verify_storage_dacl_snapshot(
            valid_dir, required_sids=required, require_inheritance_flags=True
        )

        # Existing explicit BUILTIN\Users ACE fails closed
        permissive_users = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=valid_dir.aces + (AceRecord(0, 0x3, 0x1200A9, SID_USERS),),
        )
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(permissive_users, required_sids=required)

        # Existing explicit Authenticated Users or Everyone fails closed
        for bad_sid in (SID_AUTHENTICATED_USERS, SID_EVERYONE):
            permissive_extra = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=valid_dir.aces + (AceRecord(0, 0x3, 0x120089, bad_sid),),
            )
            with self.assertRaises(StorageSecurityError):
                verify_storage_dacl_snapshot(permissive_extra, required_sids=required)

        # Unprotected DACL (is_protected=False) fails closed
        unprotected = DaclSnapshot(is_protected=False, has_dacl=True, aces=valid_dir.aces)
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(unprotected, required_sids=required)

        # Inherited ACE flag (0x10) fails closed even if SID is allowed
        inherited = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x13, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, service_sid),
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(inherited, required_sids=required)

        # Missing service SID fails closed
        missing_svc = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(missing_svc, required_sids=required)

    def test_05_wal_shm_journal_sidecar_protection_and_service_refuses_on_acl_failure(self) -> None:
        """Verify WAL, SHM, and journal sidecars are protected and service refuses startup on ACL failure."""
        with tempfile.TemporaryDirectory(prefix="wpb1_sidecar_") as tmp_dir:
            auth_dir = Path(tmp_dir) / "auth"
            auth_dir.mkdir(parents=True)
            db_path = auth_dir / "auth.db"
            # Create DB + WAL + SHM + journal files
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
            conn.execute("INSERT INTO t VALUES (1);")
            conn.commit()
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            journal_path = Path(f"{db_path}-journal")
            # Confirm live WAL & SHM exist while connection is open, plus synthetic journal sidecar
            self.assertTrue(wal_path.exists())
            self.assertTrue(shm_path.exists())
            journal_path.touch()

            sidecars = auth_db_sidecar_paths(db_path)
            self.assertEqual(set(sidecars), {db_path, wal_path, shm_path, journal_path})

            # Real fail-closed verification inside restricted sandbox OR mocked storage verification
            service_sid = "S-1-5-80-12345"
            clean_dir_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=tuple(AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, s) for s in (SID_SYSTEM, SID_ADMINISTRATORS, service_sid)),
            )
            clean_file_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=tuple(AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, s) for s in (SID_SYSTEM, SID_ADMINISTRATORS, service_sid)),
            )

            with patch("src.windows_security.set_protected_storage_dacl") as mock_set, \
                 patch("src.windows_security.read_file_dacl_snapshot") as mock_read:
                mock_read.side_effect = lambda p: clean_dir_snap if Path(p).is_dir() else clean_file_snap
                res = harden_and_verify_auth_storage(auth_dir, db_path, service_sid=service_sid)
                self.assertTrue(res["verified"])
                self.assertEqual(
                    set(res["verified_files"]),
                    {"auth.db", "auth.db-wal", "auth.db-shm", "auth.db-journal"},
                )
                self.assertEqual(mock_set.call_count, 5)  # dir + 4 sidecar files

            # If WAL verification detects BUILTIN\Users ACE, service runtime MUST refuse to start
            bad_wal_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=clean_file_snap.aces + (AceRecord(0, 0, 0x1200A9, SID_USERS),),
            )
            with patch("src.windows_security.set_protected_storage_dacl"), \
                 patch("src.windows_security.read_file_dacl_snapshot") as mock_read:
                mock_read.side_effect = (
                    lambda p: clean_dir_snap
                    if Path(p).is_dir()
                    else (bad_wal_snap if str(p).endswith("-wal") else clean_file_snap)
                )
                with self.assertRaises(StorageSecurityError):
                    build_verified_service_runtime(
                        auth_dir=auth_dir, db_path=db_path, service_sid=service_sid
                    )
            conn.close()


class TestIPCClientAndBootstrapSecurity(unittest.TestCase):
    """Tests for strict IPC validation, one-time bootstrap, client RBAC, and fail-closed UI."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="wpb1_ipc_")
        self.db_path = Path(self.temp_dir.name) / "auth.db"
        self.clock = _Clock()
        self.svc = AuthService(
            db_path=self.db_path,
            restrict_dir_permissions=False,
            now_fn=self.clock,
        )
        self.handler = AuthIPCHandler(self.svc)
        self.client = NamedPipeAuthClient(
            transport=lambda raw: self.handler.handle_raw_request(raw)
        )
        for k in list(st.session_state.keys()):
            st.session_state.pop(k, None)

    def tearDown(self) -> None:
        for k in list(st.session_state.keys()):
            st.session_state.pop(k, None)
        self.svc = None  # type: ignore[assignment]
        self.temp_dir.cleanup()

    def test_06_ipc_message_validation_and_secret_non_exposure(self) -> None:
        """IPC rejects malformed/oversized/extra-field payloads and never exposes secrets or paths."""
        for bad_raw in (
            b"",
            b"not-json",
            b'["array"]',
            b"{}",
            b'{"action":"drop_table"}',
            b'{"action":"authenticate","username":"a"}',
            b'{"action":"authenticate","username":"a","password":"b","extra":"evil"}',
            b'{"action":"set_user_active","actor_session_token":"t","target_username":"u","is_active":"yes"}',
            b'{"action":"list_audit_events","actor_session_token":"t","limit":true}',
            b'{"action":"list_audit_events","actor_session_token":"t","limit":999}',
            b"x" * (MAX_IPC_MESSAGE_BYTES + 1),
        ):
            with self.assertRaises(InvalidIPCRequestError):
                validate_ipc_request(bad_raw)

        # Handler converts malformed requests to safe error without exposing DB paths or tracebacks
        err_resp = self.handler.handle_raw_request(b'{"action":"exec_sql","sql":"SELECT 1"}')
        self.assertFalse(err_resp["ok"])
        resp_text = json.dumps(err_resp)
        self.assertNotIn("auth.db", resp_text)
        self.assertNotIn("Traceback", resp_text)

        status = self.client.get_status()
        self.assertEqual(status, {"has_admin": False, "bootstrap_required": True, "bootstrap_secret_provisioned": False})
        self.assertNotIn(str(self.db_path), json.dumps(status))

    def test_07_bootstrap_secret_validation_one_time_consumption_and_concurrency(self) -> None:
        """Bootstrap requires valid one-time secret, rejects duplicates, and prevents concurrent multi-admin."""
        # Cannot bootstrap without provisioned secret
        with self.assertRaises(BootstrapError):
            self.client.bootstrap_initial_admin(
                username="first.admin",
                password=ADMIN_PW,
                confirm_password=ADMIN_PW,
                bootstrap_secret=BOOTSTRAP_SECRET,
            )

        self.svc.provision_bootstrap_secret(BOOTSTRAP_SECRET)
        self.assertTrue(self.client.has_bootstrap_secret())

        # Wrong secret fails cleanly
        with self.assertRaises(BootstrapError):
            self.client.bootstrap_initial_admin(
                username="rogue.admin",
                password=ADMIN_PW,
                confirm_password=ADMIN_PW,
                bootstrap_secret="wrong-secret-token-123",
            )
        self.assertFalse(self.client.has_any_admin())

        # Concurrent bootstrap attempts with valid secret: strictly 1 succeeds
        successes: list[str] = []
        failures: list[type[Exception]] = []
        barrier = threading.Barrier(6)

        def try_boot(idx: int) -> None:
            local_svc = AuthService(db_path=self.db_path, restrict_dir_permissions=False, now_fn=self.clock)
            local_handler = AuthIPCHandler(local_svc)
            local_client = NamedPipeAuthClient(transport=lambda raw: local_handler.handle_raw_request(raw))
            barrier.wait()
            try:
                user = local_client.bootstrap_initial_admin(
                    username=f"boot_admin_{idx}",
                    password=ADMIN_PW,
                    confirm_password=ADMIN_PW,
                    bootstrap_secret=BOOTSTRAP_SECRET,
                )
                successes.append(user.username)
            except (InitialSetupError, BootstrapError) as exc:
                failures.append(type(exc))

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(try_boot, range(6)))

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 5)
        self.assertTrue(self.client.has_any_admin())
        self.assertFalse(self.client.has_bootstrap_secret())

        # Replay of bootstrap secret is permanently rejected
        with self.assertRaises(InitialSetupError):
            self.client.bootstrap_initial_admin(
                username="replay.admin",
                password=ADMIN_PW,
                confirm_password=ADMIN_PW,
                bootstrap_secret=BOOTSTRAP_SECRET,
            )

    def test_08_ipc_rbac_account_creation_last_admin_and_session_expiry(self) -> None:
        """IPC enforces admin/user roles, account creation, last-admin protection, and expired sessions."""
        self.svc.provision_bootstrap_secret(BOOTSTRAP_SECRET)
        admin_rec = self.client.bootstrap_initial_admin(
            username="ipc.admin",
            password=ADMIN_PW,
            confirm_password=ADMIN_PW,
            bootstrap_secret=BOOTSTRAP_SECRET,
        )
        self.assertEqual(admin_rec.role, UserRole.ADMIN)

        admin_login = self.client.authenticate("ipc.admin", ADMIN_PW)
        created_user = self.client.create_user(
            admin_login.session_token,
            username="ipc.user",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        self.assertEqual(created_user.role, UserRole.USER)
        user_login = self.client.authenticate("ipc.user", USER_PW)

        # Standard user unauthorized admin calls fail across IPC
        with self.assertRaises(AuthorizationError):
            self.client.list_users(user_login.session_token)
        with self.assertRaises(AuthorizationError):
            self.client.create_user(
                user_login.session_token,
                username="rogue",
                password=USER_PW,
                confirm_password=USER_PW,
            )
        with self.assertRaises(AuthorizationError):
            self.client.change_user_role(
                user_login.session_token,
                target_username="ipc.user",
                new_role=UserRole.ADMIN,
            )

        # Last active admin protection across IPC
        with self.assertRaises(LastAdminError):
            self.client.set_user_active(
                admin_login.session_token,
                target_username="ipc.admin",
                is_active=False,
            )
        with self.assertRaises(LastAdminError):
            self.client.change_user_role(
                admin_login.session_token,
                target_username="ipc.admin",
                new_role=UserRole.USER,
            )

        # Session validation, logout, and idle expiration across IPC
        self.assertEqual(self.client.validate_session(user_login.session_token).username, "ipc.user")
        self.client.logout(user_login.session_token)
        with self.assertRaises(AuthenticationError):
            self.client.validate_session(user_login.session_token)

        self.clock.advance(2000)
        with self.assertRaises(AuthenticationError):
            self.client.validate_session(admin_login.session_token)

        # Re-authenticate admin to check user list & ensure no password hashes leaked over IPC
        admin_login_2 = self.client.authenticate("ipc.admin", ADMIN_PW)
        raw_list = self.handler.handle_raw_request(
            json.dumps({"action": "list_users", "actor_session_token": admin_login_2.session_token}).encode("utf-8")
        )
        self.assertNotIn("password_hash", json.dumps(raw_list))
        self.assertNotIn("scrypt$", json.dumps(raw_list))

    def test_09_service_unavailable_fails_closed_and_creates_no_local_db(self) -> None:
        """REAL PIPE / UI: Unreachable service pipe fails closed without falling back to local DB or setup."""
        prev_mode = os.environ.get(AUTH_MODE_ENV_VAR)
        prev_pipe = os.environ.get(AUTH_PIPE_ENV_VAR)
        prev_db = os.environ.get(AUTH_DB_ENV_VAR)

        fake_pipe = rf"\\.\pipe\SE_AI_VSM_DoesNotExist_{os.getpid()}"
        os.environ[AUTH_MODE_ENV_VAR] = "service"
        os.environ[AUTH_PIPE_ENV_VAR] = fake_pipe
        local_unused_db = Path(self.temp_dir.name) / "must_never_be_created.db"
        os.environ[AUTH_DB_ENV_VAR] = str(local_unused_db)
        try:
            real_client = NamedPipeAuthClient(pipe_name=fake_pipe)
            with self.assertRaises(AuthServiceUnavailableError):
                real_client.has_any_admin()
            self.assertFalse(local_unused_db.exists())

            st.session_state["_auth_session_token"] = "stale-token"
            st.session_state["analysis_results"] = object()
            with patch.object(AuthService, "portable", side_effect=AssertionError("unexpected fallback")), \
                 patch.object(dash, "render_service_unavailable_screen") as mock_unavail, \
                 patch.object(dash, "render_first_run_setup_screen") as mock_setup, \
                 patch.object(dash, "render_overview_tab") as mock_overview:
                dash.render_dashboard()
                self.assertTrue(mock_unavail.called)
                self.assertFalse(mock_setup.called)
                self.assertFalse(mock_overview.called)
                self.assertNotIn("_auth_session_token", st.session_state)
                self.assertNotIn("analysis_results", st.session_state)
                self.assertFalse(local_unused_db.exists())
        finally:
            if prev_mode is None:
                os.environ.pop(AUTH_MODE_ENV_VAR, None)
            else:
                os.environ[AUTH_MODE_ENV_VAR] = prev_mode
            if prev_pipe is None:
                os.environ.pop(AUTH_PIPE_ENV_VAR, None)
            else:
                os.environ[AUTH_PIPE_ENV_VAR] = prev_pipe
            if prev_db is None:
                os.environ.pop(AUTH_DB_ENV_VAR, None)
            else:
                os.environ[AUTH_DB_ENV_VAR] = prev_db

    def test_10_installer_bootstrap_provisioning_helper_mocked_acls(self) -> None:
        """MOCKED ACLs: Verify provision_storage_and_bootstrap writes secret outside repo without logging."""
        auth_dir = Path(self.temp_dir.name) / "programdata_auth"
        boot_dir = Path(self.temp_dir.name) / "programdata_boot"
        with patch("scripts.install_auth_service.harden_and_verify_auth_storage") as mock_harden, \
             patch("scripts.install_auth_service.harden_and_verify_bootstrap_secret") as mock_boot_harden:
            mock_harden.return_value = {"verified": True, "verified_files": ["auth.db"]}
            mock_boot_harden.return_value = {"verified": True}

            res = provision_storage_and_bootstrap(
                auth_dir=auth_dir,
                bootstrap_dir=boot_dir,
                service_sid="S-1-5-80-999",
            )
            self.assertTrue(res["bootstrap_generated"])
            secret_file = Path(res["bootstrap_secret_file"])
            self.assertTrue(secret_file.is_file())
            secret_val = secret_file.read_text(encoding="utf-8").strip()
            self.assertGreaterEqual(len(secret_val), 32)

            # Audit log in newly created DB must NOT contain the plaintext bootstrap secret
            svc = AuthService(db_path=auth_dir / "auth.db", restrict_dir_permissions=False)
            self.assertTrue(svc.has_bootstrap_secret())
            conn = sqlite3.connect(str(auth_dir / "auth.db"))
            try:
                dump = repr(conn.execute("SELECT * FROM bootstrap_tokens;").fetchall())
                dump += repr(conn.execute("SELECT * FROM auth_audit_log;").fetchall())
                self.assertNotIn(secret_val, dump)
            finally:
                conn.close()


class TestWPB11SecurityAndDeploymentRemediation(unittest.TestCase):
    """WP-B1.1 remediation verification suite (Real Win32 vs Mocked vs Synthetic DACL)."""

    @staticmethod
    def _test_pipe_server_sids(current_sid: str) -> tuple[str, ...]:
        """Include AppContainer package SID ONLY inside Windows AppContainer sandbox runs."""
        import win32file
        import win32pipe

        base = [SID_SYSTEM, SID_ADMINISTRATORS, current_sid]
        probe_name = rf"\\.\pipe\SE_AI_VSM_ACProbe_{os.getpid()}"
        try:
            probe = win32pipe.CreateNamedPipe(
                probe_name,
                win32pipe.PIPE_ACCESS_DUPLEX,
                win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT,
                1,
                4096,
                4096,
                1000,
                None,
            )
            try:
                snap = read_pipe_dacl_snapshot(probe)
                for ace in snap.aces:
                    if ace.sid_str.startswith("S-1-15-2-") and ace.sid_str not in base:
                        base.append(ace.sid_str)
            finally:
                win32file.CloseHandle(probe)
        except Exception:
            pass
        return tuple(base)

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.clock = _Clock()
        self.db_path = self.root / "auth" / "auth.db"
        self.auth_svc = AuthService(
            db_path=self.db_path,
            restrict_dir_permissions=False,
            now_fn=self.clock,
        )
        self.handler = AuthIPCHandler(self.auth_svc)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_11_install_tree_dacl_verifier_rejects_write_modify_and_allows_rx_only(self) -> None:
        """SYNTHETIC DACL: Install-tree verifier enforces SYSTEM/Admins Full and Users/Service RX-only."""
        service_sid = "S-1-5-80-123456-7890"
        oi_ci = 0x3

        valid_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, oi_ci, INSTALL_READ_EXECUTE_MASK, SID_USERS),
                AceRecord(0, oi_ci, INSTALL_READ_EXECUTE_MASK, service_sid),
            ),
        )
        verify_install_tree_dacl_snapshot(valid_snap, service_sid=service_sid)

        # Missing service SID must fail closed
        missing_svc_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, oi_ci, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_install_tree_dacl_snapshot(missing_svc_snap, service_sid=service_sid)

        # Granting Write/Modify bit to Users or service_sid must fail closed
        for bad_sid in (SID_USERS, service_sid):
            bad_mask = INSTALL_READ_EXECUTE_MASK | DISALLOWED_INSTALL_WRITE_BITS
            bad_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=(
                    AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                    AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                    AceRecord(
                        0,
                        oi_ci,
                        bad_mask if bad_sid == SID_USERS else INSTALL_READ_EXECUTE_MASK,
                        SID_USERS,
                    ),
                    AceRecord(
                        0,
                        oi_ci,
                        bad_mask if bad_sid == service_sid else INSTALL_READ_EXECUTE_MASK,
                        service_sid,
                    ),
                ),
            )
            with self.assertRaises(StorageSecurityError):
                verify_install_tree_dacl_snapshot(bad_snap, service_sid=service_sid)

        # Read without Execute must fail closed (venv/python needs Execute)
        read_only_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, oi_ci, INSTALL_READ_EXECUTE_MASK, SID_USERS),
                AceRecord(0, oi_ci, 0x00120089, service_sid),  # FILE_GENERIC_READ missing Execute
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_install_tree_dacl_snapshot(read_only_snap, service_sid=service_sid)

    def test_12_secret_file_discovery_and_isolation_rejects_users_and_service_sid(self) -> None:
        """FILESYSTEM + SYNTHETIC DACL: Secret-bearing files are discovered and restricted to SYSTEM+Admins."""
        install_root = self.root / "install_tree"
        (install_root / "config").mkdir(parents=True)
        (install_root / "tests").mkdir(parents=True)
        (install_root / ".env").write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
        (install_root / ".env.test").write_text("POSTGRES_PASSWORD=test_secret\n", encoding="utf-8")
        (install_root / ".env.example").write_text("POSTGRES_PASSWORD=changeme\n", encoding="utf-8")
        (install_root / "config" / "app.secret").write_text("tok\n", encoding="utf-8")
        (install_root / "tests" / ".env").write_text("ignored\n", encoding="utf-8")

        found = {p.relative_to(install_root).as_posix() for p in find_secret_bearing_files(install_root)}
        self.assertEqual(found, {".env", ".env.test", "config/app.secret"})

        # Verify secret file verifier rejects Users or service SID access
        secret_allowed = (SID_SYSTEM, SID_ADMINISTRATORS)
        service_sid = "S-1-5-80-123456-7890"
        leaked_to_service = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, INSTALL_READ_EXECUTE_MASK, service_sid),
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(
                leaked_to_service,
                required_sids=secret_allowed,
                allowed_sids=secret_allowed,
                target_label=".env",
            )

        leaked_to_users = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            ),
        )
        with self.assertRaises(StorageSecurityError):
            verify_storage_dacl_snapshot(
                leaked_to_users,
                required_sids=secret_allowed,
                allowed_sids=secret_allowed,
                target_label=".env",
            )

    def test_13_machine_wide_python_preflight_rejects_user_profile_and_accepts_program_files(self) -> None:
        """FILESYSTEM PREFLIGHT: Rejects %LOCALAPPDATA% / user-profile base Python; accepts machine-wide base."""
        bad_venv = self.root / "bad_venv"
        (bad_venv / "Scripts").mkdir(parents=True)
        bad_py = bad_venv / "Scripts" / "python.exe"
        bad_py.write_bytes(b"MZ")
        (bad_venv / "pyvenv.cfg").write_text(
            r"home = C:\Users\alice\AppData\Local\Programs\Python\Python312" + "\n",
            encoding="utf-8",
        )
        self.assertTrue(
            is_user_profile_path(Path(r"C:\Users\alice\AppData\Local\Programs\Python\Python312"))
        )
        with self.assertRaises(StorageSecurityError) as ctx:
            validate_machine_wide_python_runtime(bad_py)
        self.assertIn("Program Files", str(ctx.exception))

        good_venv = self.root / "good_venv"
        (good_venv / "Scripts").mkdir(parents=True)
        good_py = good_venv / "Scripts" / "python.exe"
        good_py.write_bytes(b"MZ")
        (good_venv / "pyvenv.cfg").write_text(
            r"home = C:\Program Files\Python312" + "\n",
            encoding="utf-8",
        )
        self.assertFalse(is_user_profile_path(Path(r"C:\Program Files\Python312")))
        res = validate_machine_wide_python_runtime(good_py)
        self.assertTrue(res["machine_wide_verified"])
        self.assertEqual(Path(res["pyvenv_home"]), Path(r"C:\Program Files\Python312"))

    def test_14_pywin32_deterministic_staging_and_no_locate_service_exe(self) -> None:
        """FILESYSTEM + MOCKED INSTALLER: Stages pywin32 inside .venv\\Scripts and never calls LocatePythonServiceExe."""
        venv_dir = self.root / "stage_venv"
        (venv_dir / "Scripts").mkdir(parents=True)
        (venv_dir / "Lib" / "site-packages" / "win32").mkdir(parents=True)
        (venv_dir / "Lib" / "site-packages" / "pywin32_system32").mkdir(parents=True)
        (venv_dir / "Scripts" / "python.exe").write_bytes(b"PY")
        (venv_dir / "Lib" / "site-packages" / "win32" / "pythonservice.exe").write_bytes(b"SVC")
        (venv_dir / "Lib" / "site-packages" / "pywin32_system32" / "pywintypes312.dll").write_bytes(b"WT")
        (venv_dir / "Lib" / "site-packages" / "pywin32_system32" / "pythoncom312.dll").write_bytes(b"COM")

        artifacts = find_pywin32_service_artifacts(venv_dir)
        self.assertEqual(artifacts["service_exe"].name, "pythonservice.exe")
        staged = stage_pywin32_service_runtime(venv_dir)
        self.assertEqual(Path(staged["service_exe"]), (venv_dir / "Scripts" / "pythonservice.exe").resolve())
        self.assertTrue((venv_dir / "Scripts" / "pythonservice.exe").is_file())
        self.assertTrue((venv_dir / "Scripts" / "pywintypes312.dll").is_file())
        self.assertTrue((venv_dir / "Scripts" / "pythoncom312.dll").is_file())

        # Ensure installer source never calls win32serviceutil.LocatePythonServiceExe
        installer_src = (PROJECT_DIR / "scripts" / "install_auth_service.py").read_text(encoding="utf-8")
        self.assertNotIn("LocatePythonServiceExe", installer_src)

    def test_15_strict_service_sid_no_fallback_and_process_identity_mismatch_fails_closed(self) -> None:
        """MOCKED WIN32 IDENTITY: Rejects missing service SID (no current-user fallback) and identity mismatch."""
        auth_dir = self.root / "svc_auth"
        db_path = auth_dir / "auth.db"

        with patch("src.auth_service_win.resolve_strict_service_sid", side_effect=StorageSecurityError("missing service sid")):
            with self.assertRaises(StorageSecurityError):
                build_verified_service_runtime(auth_dir=auth_dir, db_path=db_path)

        with patch("src.auth_service_win.resolve_strict_service_sid", return_value="S-1-5-80-111111"), \
             patch("src.windows_security.get_current_process_user_sid_str", return_value="S-1-5-21-99999-1001"):
            with self.assertRaises(StorageSecurityError) as ctx:
                build_verified_service_runtime(auth_dir=auth_dir, db_path=db_path)
            self.assertIn("identity verification failed", str(ctx.exception))

        # Direct unit check on verify_running_process_identity
        with patch("src.windows_security.get_current_process_user_sid_str", return_value="S-1-5-21-99999-1001"):
            with self.assertRaises(StorageSecurityError):
                verify_running_process_identity("S-1-5-80-111111")

        # Lookup failure in resolve_strict_service_sid raises StorageSecurityError
        with patch("src.windows_security.resolve_account_sid_str", side_effect=RuntimeError("no such account")):
            with self.assertRaises(StorageSecurityError):
                resolve_strict_service_sid("NT SERVICE\\SE_AI_VSM_Auth")

    @unittest.skipUnless(os.name == "nt", "Windows service host requires Windows")
    def test_16_service_lifecycle_reports_start_pending_then_nonzero_stopped_on_failure(self) -> None:
        """MOCKED SCM FRAMEWORK: SvcRun reports START_PENDING before verification and non-zero STOPPED on failure."""
        import win32service
        import winerror

        reported_statuses: list[tuple[int, int, int]] = []

        class _HarnessService(SE_AI_VSM_AuthService):
            def __init__(self) -> None:
                self._pipe_server = None
                self._stop_requested = False

            def ReportServiceStatus(  # type: ignore[override]
                self,
                serviceStatus: int,
                waitHint: int = 5000,
                win32ExitCode: int = 0,
                svcExitCode: int = 0,
            ) -> None:
                reported_statuses.append((int(serviceStatus), int(win32ExitCode), int(svcExitCode)))

        svc = _HarnessService()
        with patch.object(
            auth_service_win,
            "build_verified_service_runtime",
            side_effect=StorageSecurityError("ACL tampered"),
        ), patch.object(auth_service_win.servicemanager, "LogErrorMsg"):
            with self.assertRaises(StorageSecurityError):
                svc.SvcRun()

        self.assertGreaterEqual(len(reported_statuses), 2)
        self.assertEqual(reported_statuses[0][0], win32service.SERVICE_START_PENDING)
        # SERVICE_RUNNING must never be reported if verification fails
        self.assertNotIn(win32service.SERVICE_RUNNING, [s[0] for s in reported_statuses])
        self.assertEqual(
            reported_statuses[-1],
            (win32service.SERVICE_STOPPED, winerror.ERROR_SERVICE_SPECIFIC_ERROR, 1),
        )

    def test_17_real_named_pipe_concurrent_clients_succeed_with_pooled_dacl_verified_handles(self) -> None:
        """REAL WINDOWS NAMED PIPE POOL: Concurrent clients authenticate across pooled DACL-verified handles."""
        self.auth_svc.provision_bootstrap_secret(BOOTSTRAP_SECRET)
        self.auth_svc.bootstrap_initial_admin(
            username="pool.admin",
            password=ADMIN_PW,
            confirm_password=ADMIN_PW,
            bootstrap_secret=BOOTSTRAP_SECRET,
        )
        pipe_name = rf"\\.\pipe\SE_AI_VSM_PoolTest_{os.getpid()}_{id(self)}"
        current_sid = get_current_process_user_sid_str()
        server_sids = self._test_pipe_server_sids(current_sid)
        client_sids = (SID_AUTHENTICATED_USERS, SID_USERS)
        server = AuthPipeServer(
            self.auth_svc,
            pipe_name=pipe_name,
            server_sids=server_sids,
            client_sids=client_sids,
            max_workers=4,
            max_instances=8,
            io_timeout_ms=2000,
        )
        handles = server.initialize_pipe_pool()
        self.assertEqual(len(handles), 4)
        for h in handles:
            snap = read_pipe_dacl_snapshot(h)
            verify_pipe_dacl_snapshot(
                snap,
                allowed_server_sids=server_sids,
                allowed_client_sids=client_sids,
            )

        server_thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"max_requests": 8},
            daemon=True,
        )
        server_thread.start()
        try:
            def _call_status(idx: int) -> bool:
                client = NamedPipeAuthClient(pipe_name=pipe_name, timeout_ms=3000)
                return client.has_any_admin()

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_call_status, range(8)))
            self.assertEqual(results, [True] * 8)
        finally:
            server.stop()
            server_thread.join(timeout=5)
            server.close()

    def test_18_real_named_pipe_stalled_client_timeout_does_not_block_concurrent_clients(self) -> None:
        """REAL WINDOWS NAMED PIPE DoS TEST: Stalled client times out while concurrent clients still succeed."""
        import ntsecuritycon
        import win32con
        import win32file

        pipe_name = rf"\\.\pipe\SE_AI_VSM_StallTest_{os.getpid()}_{id(self)}"
        current_sid = get_current_process_user_sid_str()
        server_sids = self._test_pipe_server_sids(current_sid)
        server = AuthPipeServer(
            self.auth_svc,
            pipe_name=pipe_name,
            server_sids=server_sids,
            client_sids=(SID_AUTHENTICATED_USERS, SID_USERS),
            max_workers=4,
            max_instances=8,
            io_timeout_ms=300,
        )
        server.initialize_pipe_pool()
        server_thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
        )
        server_thread.start()
        stalled_handle = None
        try:
            # Open a client pipe handle and intentionally send zero bytes (stalled/half-open client)
            stalled_handle = win32file.CreateFile(
                pipe_name,
                ntsecuritycon.FILE_READ_DATA | ntsecuritycon.FILE_WRITE_DATA | win32con.SYNCHRONIZE,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )

            # While stalled_handle holds one worker until its 300ms timeout, concurrent valid clients must succeed!
            def _valid_status(_: int) -> dict[str, object]:
                return NamedPipeAuthClient(pipe_name=pipe_name, timeout_ms=2000).get_status()

            with ThreadPoolExecutor(max_workers=3) as pool:
                statuses = list(pool.map(_valid_status, range(6)))
            self.assertEqual(len(statuses), 6)
            self.assertTrue(all("has_admin" in s for s in statuses))

            # Wait past 300ms io_timeout_ms; the stalled client worker should disconnect stalled_handle cleanly
            import time
            time.sleep(0.5)
            additional = NamedPipeAuthClient(pipe_name=pipe_name, timeout_ms=2000).get_status()
            self.assertIn("has_admin", additional)
        finally:
            if stalled_handle is not None:
                try:
                    win32file.CloseHandle(stalled_handle)
                except Exception:
                    pass
            server.stop()
            server_thread.join(timeout=5)
            server.close()

    def test_19_client_pipe_busy_bounded_retry_and_timeout_mocked_win32(self) -> None:
        """MOCKED WIN32 CLIENT: Retries ERROR_PIPE_BUSY up to success and raises AuthServiceUnavailableError past deadline."""
        import pywintypes

        # 1. Busy twice, then WaitNamedPipe succeeds and CreateFile returns handle
        busy_err = pywintypes.error(231, "CreateFile", "All pipe instances are busy.")
        calls = {"create": 0, "wait": 0}

        def _fake_create_then_ok(*args, **kwargs):
            calls["create"] += 1
            if calls["create"] <= 2:
                raise busy_err
            return "FAKE_HANDLE"

        def _fake_wait(*args, **kwargs):
            calls["wait"] += 1
            return 1

        client = NamedPipeAuthClient(pipe_name=r"\\.\pipe\mock_busy", timeout_ms=1000)
        with patch("src.auth_ipc.win32file.CreateFile", side_effect=_fake_create_then_ok), \
             patch("src.auth_ipc.win32pipe.WaitNamedPipe", side_effect=_fake_wait), \
             patch("src.auth_ipc.win32file.CloseHandle"), \
             patch("src.auth_ipc.write_framed_ipc_message"), \
             patch("src.auth_ipc.read_framed_ipc_message", return_value=b'{"ok":true,"data":{"has_admin":false}}'):
            res = client.get_status()
        self.assertEqual(res, {"has_admin": False})
        self.assertEqual(calls["create"], 3)
        self.assertEqual(calls["wait"], 2)

        # 2. Always busy -> times out cleanly with AuthServiceUnavailableError
        always_busy_client = NamedPipeAuthClient(pipe_name=r"\\.\pipe\mock_stuck", timeout_ms=80)
        with patch("src.auth_ipc.win32file.CreateFile", side_effect=busy_err), \
             patch("src.auth_ipc.win32pipe.WaitNamedPipe", return_value=1):
            with self.assertRaises(AuthServiceUnavailableError):
                always_busy_client.get_status()

    def test_20_runtime_sidecar_dacl_verification_rejects_disallowed_sids(self) -> None:
        """SYNTHETIC + FILESYSTEM: verify_runtime_sidecar_dacl accepts protected sidecars and rejects rogue SIDs."""
        auth_dir = self.root / "runtime_auth"
        auth_dir.mkdir(parents=True)
        db_file = auth_dir / "auth.db"
        wal_file = auth_dir / "auth.db-wal"
        db_file.write_bytes(b"sqlite")
        wal_file.write_bytes(b"wal")
        service_sid = "S-1-5-80-5555"

        oi_ci = 0x3
        good_dir = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, oi_ci, STORAGE_FULL_ACCESS_MASK, service_sid),
            ),
        )
        inherited_sidecar = DaclSnapshot(
            is_protected=False,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, service_sid),
            ),
        )
        rogue_wal = DaclSnapshot(
            is_protected=False,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, service_sid),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_USERS),
            ),
        )

        with patch(
            "src.windows_security.read_file_dacl_snapshot",
            side_effect=[good_dir, inherited_sidecar, inherited_sidecar],
        ):
            res = verify_runtime_sidecar_dacl(auth_dir, db_file, service_sid=service_sid)
            self.assertTrue(res["verified"])
            self.assertEqual(res["verified_files"], ["auth.db", "auth.db-wal"])

        with patch(
            "src.windows_security.read_file_dacl_snapshot",
            side_effect=[good_dir, inherited_sidecar, rogue_wal],
        ):
            with self.assertRaises(StorageSecurityError):
                verify_runtime_sidecar_dacl(auth_dir, db_file, service_sid=service_sid)

    def test_21_external_env_path_resolution_programdata_and_override(self) -> None:
        """FILESYSTEM CONFIG: Service mode enforces approved config dir + verified DACL and forbids install-root fallback."""
        proj_root = self.root / "proj"
        proj_root.mkdir()
        (proj_root / ".env").write_text("POSTGRES_PASSWORD=legacy\n", encoding="utf-8")

        prog_cfg = self.root / "ProgramData" / "SE-AI-VSM" / "config"
        prog_cfg.mkdir(parents=True)
        svc_env = prog_cfg / ".env"
        svc_env.write_text("POSTGRES_PASSWORD=external\n", encoding="utf-8")

        approved_override = prog_cfg / "prod.env"
        approved_override.write_text("POSTGRES_PASSWORD=override\n", encoding="utf-8")

        unapproved_outside = self.root / "outside.env"
        unapproved_outside.write_text("POSTGRES_PASSWORD=bad\n", encoding="utf-8")

        app_sid = "S-1-5-21-100-200-300-2001"
        good_dir_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x3, CONFIG_DIR_READ_TRAVERSE_MASK, app_sid),
            ),
        )
        good_file_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
            ),
        )

        prev_pd = os.environ.get("PROGRAMDATA")
        prev_override = os.environ.get(ENV_FILE_ENV_VAR)
        prev_mode = os.environ.get(AUTH_MODE_ENV_VAR)
        prev_db = os.environ.get(AUTH_DB_ENV_VAR)
        prev_app = os.environ.get(APP_USER_PRINCIPALS_ENV_VAR)
        try:
            os.environ["PROGRAMDATA"] = str(self.root / "ProgramData")
            os.environ[AUTH_MODE_ENV_VAR] = "service"
            os.environ[APP_USER_PRINCIPALS_ENV_VAR] = app_sid
            os.environ.pop(AUTH_DB_ENV_VAR, None)
            os.environ.pop(ENV_FILE_ENV_VAR, None)

            with patch("src.windows_security.resolve_authorized_app_principals", return_value=(app_sid,)), \
                 patch("src.windows_security.resolve_strict_service_sid", return_value="S-1-5-80-123456"), \
                 patch("src.windows_security.read_file_dacl_snapshot", side_effect=[good_dir_snap, good_file_snap, good_dir_snap, good_file_snap]):
                self.assertEqual(get_service_env_file().resolve(), svc_env.resolve())
                self.assertEqual(resolve_runtime_env_path(proj_root).resolve(), svc_env.resolve())

                os.environ[ENV_FILE_ENV_VAR] = str(approved_override)
                self.assertEqual(resolve_runtime_env_path(proj_root).resolve(), approved_override.resolve())

            # Outside approved config directory must fail closed in service mode
            os.environ[ENV_FILE_ENV_VAR] = str(unapproved_outside)
            with self.assertRaises(RuntimeConfigError):
                resolve_runtime_env_path(proj_root)

            # Relative SE_AI_VSM_ENV_FILE or missing target must fail closed
            os.environ[ENV_FILE_ENV_VAR] = "relative.env"
            with self.assertRaises(RuntimeConfigError):
                resolve_runtime_env_path(proj_root)

            os.environ[ENV_FILE_ENV_VAR] = str(prog_cfg / "missing.env")
            with self.assertRaises(RuntimeConfigError):
                resolve_runtime_env_path(proj_root)

            # In service mode, removing external config must NOT silently fall back to proj_root/.env
            os.environ.pop(ENV_FILE_ENV_VAR, None)
            svc_env.unlink()
            with self.assertRaises(RuntimeConfigError) as ctx:
                resolve_runtime_env_path(proj_root)
            self.assertIn("prohibited", str(ctx.exception))

            # Explicit direct developer mode preserves fallback cleanly
            os.environ[AUTH_MODE_ENV_VAR] = "direct"
            self.assertEqual(resolve_runtime_env_path(proj_root).resolve(), (proj_root / ".env").resolve())
        finally:
            if prev_pd is None:
                os.environ.pop("PROGRAMDATA", None)
            else:
                os.environ["PROGRAMDATA"] = prev_pd
            if prev_override is None:
                os.environ.pop(ENV_FILE_ENV_VAR, None)
            else:
                os.environ[ENV_FILE_ENV_VAR] = prev_override
            if prev_mode is None:
                os.environ.pop(AUTH_MODE_ENV_VAR, None)
            else:
                os.environ[AUTH_MODE_ENV_VAR] = prev_mode
            if prev_db is None:
                os.environ.pop(AUTH_DB_ENV_VAR, None)
            else:
                os.environ[AUTH_DB_ENV_VAR] = prev_db
            if prev_app is None:
                os.environ.pop(APP_USER_PRINCIPALS_ENV_VAR, None)
            else:
                os.environ[APP_USER_PRINCIPALS_ENV_VAR] = prev_app

    def test_22_invalid_role_and_new_role_rejected_as_invalid_request(self) -> None:
        """UNIT IPC SCHEMA: Invalid role / new_role values map cleanly to INVALID_REQUEST (never INTERNAL_ERROR)."""
        bad_create = json.dumps({
            "action": "create_user",
            "actor_session_token": "tok",
            "username": "alice",
            "password": USER_PW,
            "confirm_password": USER_PW,
            "role": "SUPERADMIN",
        }).encode("utf-8")
        with self.assertRaises(InvalidIPCRequestError):
            validate_ipc_request(bad_create)
        resp_create = self.handler.handle_raw_request(bad_create)
        self.assertFalse(resp_create["ok"])
        self.assertEqual(resp_create["error"]["code"], "INVALID_REQUEST")

        bad_change = json.dumps({
            "action": "change_user_role",
            "actor_session_token": "tok",
            "target_username": "alice",
            "new_role": "OWNER",
        }).encode("utf-8")
        with self.assertRaises(InvalidIPCRequestError):
            validate_ipc_request(bad_change)
        resp_change = self.handler.handle_raw_request(bad_change)
        self.assertFalse(resp_change["ok"])
        self.assertEqual(resp_change["error"]["code"], "INVALID_REQUEST")

    def test_23_post_bootstrap_secret_cleanup_and_audit_on_unlink_failure(self) -> None:
        """FILESYSTEM + DB: Consumed bootstrap secret deletes cleanly; unlink failure audits PENDING without rollback."""
        secret_file = self.root / "boot" / "initial_admin_bootstrap.secret"
        secret_file.parent.mkdir(parents=True)
        secret_file.write_text(BOOTSTRAP_SECRET + "\n", encoding="utf-8")

        self.auth_svc.provision_bootstrap_secret(BOOTSTRAP_SECRET)
        # Fails cleanly before consumption
        with self.assertRaises(RuntimeError):
            cleanup_bootstrap_secret_if_consumed(
                auth_dir=self.db_path.parent,
                secret_file=secret_file,
            )

        # Simulate unlink PermissionError (service intentionally lacks access to SYSTEM+Admin secret dir)
        with patch("src.auth.cleanup_consumed_bootstrap_file", return_value=False):
            admin = self.auth_svc.bootstrap_initial_admin(
                username="boot.cleanup.admin",
                password=ADMIN_PW,
                confirm_password=ADMIN_PW,
                bootstrap_secret=BOOTSTRAP_SECRET,
                bootstrap_secret_file=secret_file,
            )
        self.assertEqual(admin.role, UserRole.ADMIN)
        self.assertTrue(self.auth_svc.is_bootstrap_consumed())
        self.assertTrue(secret_file.exists())

        conn = sqlite3.connect(str(self.db_path))
        try:
            events = conn.execute(
                "SELECT event_type, outcome FROM auth_audit_log ORDER BY event_id;"
            ).fetchall()
            self.assertIn(("BOOTSTRAP_SECRET_CLEANUP_PENDING", "PENDING"), events)
        finally:
            conn.close()

        # Elevated cleanup deletes file cleanly after consumption
        cleanup_res = cleanup_bootstrap_secret_if_consumed(
            auth_dir=self.db_path.parent,
            secret_file=secret_file,
        )
        self.assertTrue(cleanup_res["cleaned"])
        self.assertFalse(secret_file.exists())
        self.assertTrue(cleanup_consumed_bootstrap_file(secret_file))

    def test_24_installer_environment_and_sc_failure_recovery_configuration(self) -> None:
        """UNIT + MOCKED SCM: build_service_environment excludes SE_AI_VSM_ENV_FILE and configures sc failure recovery."""
        venv_dir = self.root / "env_venv"
        (venv_dir / "Scripts").mkdir(parents=True)
        (venv_dir / "Lib" / "site-packages" / "pywin32_system32").mkdir(parents=True)
        base_py = Path(r"C:\Program Files\Python312")

        entries = build_service_environment(
            project_root=PROJECT_DIR,
            venv_root=venv_dir,
            base_prefix=base_py,
        )
        env_map = dict(item.split("=", 1) for item in entries)
        self.assertEqual(env_map["PYTHONPATH"], str(PROJECT_DIR))
        self.assertIn(str(venv_dir / "Scripts"), env_map["PATH"])
        self.assertIn("pywin32_system32", env_map["PATH"])
        self.assertIn(str(base_py), env_map["PATH"])
        self.assertNotIn(ENV_FILE_ENV_VAR, env_map)

        sc_calls: list[list[str]] = []

        class _Proc:
            returncode = 0
            stdout = "SUCCESS"
            stderr = ""

        def _fake_sc(args: list[str]) -> _Proc:
            sc_calls.append(args)
            return _Proc()

        with patch("scripts.install_auth_service._run_sc", side_effect=_fake_sc):
            configure_service_failure_recovery()
        self.assertEqual(sc_calls[0][0], "failure")
        self.assertEqual(sc_calls[1], ["failureflag", "SE_AI_VSM_Auth", "1"])

    def test_25_db_loader_timezone_uses_runtime_resolver_and_respects_service_boundary(self) -> None:
        """CONFIG CALLER TEST: get_configured_timezone uses resolve_runtime_env_path and fails closed in service mode."""
        proj_root = self.root / "dl_proj"
        proj_root.mkdir()
        (proj_root / ".env").write_text("DB_TIMEZONE=America/New_York\n", encoding="utf-8")

        prog_cfg = self.root / "ProgramData" / "SE-AI-VSM" / "config"
        prog_cfg.mkdir(parents=True)
        ext_env = prog_cfg / "prod.env"
        ext_env.write_text("DB_TIMEZONE=Europe/London\n", encoding="utf-8")

        app_sid = "S-1-5-21-100-200-300-2001"
        good_dir_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x3, CONFIG_DIR_READ_TRAVERSE_MASK, app_sid),
            ),
        )
        good_file_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
            ),
        )

        prev_pd = os.environ.get("PROGRAMDATA")
        prev_env = os.environ.get(ENV_FILE_ENV_VAR)
        prev_mode = os.environ.get(AUTH_MODE_ENV_VAR)
        prev_tz = os.environ.get("DB_TIMEZONE")
        prev_app = os.environ.get(APP_USER_PRINCIPALS_ENV_VAR)
        try:
            os.environ["PROGRAMDATA"] = str(self.root / "ProgramData")
            os.environ[AUTH_MODE_ENV_VAR] = "service"
            os.environ[APP_USER_PRINCIPALS_ENV_VAR] = app_sid
            os.environ.pop(ENV_FILE_ENV_VAR, None)
            os.environ.pop("DB_TIMEZONE", None)

            with patch.object(db_loader, "PROJECT_ROOT", proj_root):
                with self.assertRaises(RuntimeConfigError):
                    db_loader.get_configured_timezone()

                os.environ[ENV_FILE_ENV_VAR] = str(ext_env)
                with patch("src.windows_security.resolve_authorized_app_principals", return_value=(app_sid,)), \
                     patch("src.windows_security.resolve_strict_service_sid", return_value="S-1-5-80-123456"), \
                     patch("src.windows_security.read_file_dacl_snapshot", side_effect=[good_dir_snap, good_file_snap]):
                    tz = db_loader.get_configured_timezone()
                    self.assertEqual(str(tz), "Europe/London")
        finally:
            if prev_pd is None:
                os.environ.pop("PROGRAMDATA", None)
            else:
                os.environ["PROGRAMDATA"] = prev_pd
            if prev_env is None:
                os.environ.pop(ENV_FILE_ENV_VAR, None)
            else:
                os.environ[ENV_FILE_ENV_VAR] = prev_env
            if prev_mode is None:
                os.environ.pop(AUTH_MODE_ENV_VAR, None)
            else:
                os.environ[AUTH_MODE_ENV_VAR] = prev_mode
            if prev_tz is None:
                os.environ.pop("DB_TIMEZONE", None)
            else:
                os.environ["DB_TIMEZONE"] = prev_tz
            if prev_app is None:
                os.environ.pop(APP_USER_PRINCIPALS_ENV_VAR, None)
            else:
                os.environ[APP_USER_PRINCIPALS_ENV_VAR] = prev_app

    def test_26_external_config_dacl_provisioning_and_verification_rules(self) -> None:
        """SECURITY ACL POLICY: Refuses missing principals/Users/service SID, refuses fake .env, enforces R-only on .env."""
        cfg_dir = self.root / "ProgramData" / "SE-AI-VSM" / "config"
        env_file = cfg_dir / ".env"
        app_sid = "S-1-5-21-100-200-300-2001"
        svc_sid = "S-1-5-80-123456-7890"

        prev_app = os.environ.pop(APP_USER_PRINCIPALS_ENV_VAR, None)
        try:
            # 1. No configured authorized principals -> fail closed (never guess BUILTIN\Users)
            with self.assertRaises(StorageSecurityError) as ctx:
                resolve_authorized_app_principals(None)
            self.assertIn("BUILTIN\\Users", str(ctx.exception))

            # 2. Disallow BUILTIN\Users, Authenticated Users, Everyone, and service SID
            for bad_sid in (SID_USERS, SID_AUTHENTICATED_USERS, SID_EVERYONE, svc_sid):
                with self.assertRaises(StorageSecurityError):
                    resolve_authorized_app_principals([bad_sid])

            # 3. Valid explicit principal allowed; never auto-creates missing .env
            self.assertEqual(resolve_authorized_app_principals([app_sid]), (app_sid,))
            good_dir_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=(
                    AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                    AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                    AceRecord(0, 0x3, CONFIG_DIR_READ_TRAVERSE_MASK, app_sid),
                ),
            )
            good_file_snap = DaclSnapshot(
                is_protected=True,
                has_dacl=True,
                aces=(
                    AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                    AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                    AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
                ),
            )

            with patch("src.windows_security.resolve_authorized_app_principals", return_value=(app_sid,)), \
                 patch("src.windows_security._apply_external_config_dacl"), \
                 patch("src.windows_security.read_file_dacl_snapshot", return_value=good_dir_snap):
                with self.assertRaises(StorageSecurityError) as missing_ctx:
                    harden_and_verify_external_config(cfg_dir, env_file, apply_acls=True)
                self.assertIn("missing", str(missing_ctx.exception).lower())
                self.assertFalse(env_file.exists())

            # 4. Existing external .env passes with strictly SYSTEM/Admins(F) + app_sid(R-only)
            env_file.write_text("DB_PASSWORD=real\n", encoding="utf-8")
            with patch("src.windows_security.resolve_authorized_app_principals", return_value=(app_sid,)), \
                 patch("src.windows_security._apply_external_config_dacl"), \
                 patch("src.windows_security.read_file_dacl_snapshot", side_effect=[good_dir_snap, good_file_snap]):
                res = provision_external_config_acls(
                    authorized_principals=[app_sid],
                    config_dir=cfg_dir,
                    env_file=env_file,
                    service_sid=svc_sid,
                    apply_acls=True,
                )
                self.assertTrue(res["verified"])

            # 5. DACL verifier rejects service SID, Users write/exec on .env, or inherited ACE
            with self.assertRaises(StorageSecurityError):
                verify_external_config_dacl_snapshot(
                    DaclSnapshot(
                        is_protected=True,
                        has_dacl=True,
                        aces=(
                            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                            AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
                            AceRecord(0, 0, CONFIG_FILE_READ_MASK, svc_sid),
                        ),
                    ),
                    authorized_sids=(app_sid,),
                    service_sid=svc_sid,
                    is_directory=False,
                )
            with self.assertRaises(StorageSecurityError):
                verify_external_config_dacl_snapshot(
                    DaclSnapshot(
                        is_protected=True,
                        has_dacl=True,
                        aces=(
                            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                            AceRecord(0, 0, CONFIG_FILE_READ_MASK | DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS, app_sid),
                        ),
                    ),
                    authorized_sids=(app_sid,),
                    is_directory=False,
                )
        finally:
            if prev_app is not None:
                os.environ[APP_USER_PRINCIPALS_ENV_VAR] = prev_app

    def test_27_install_tree_child_acl_normalization_verification_and_reparse_guards(self) -> None:
        """C-1 REGRESSION: Covers stale child ACE, missing service SID on runtime file, inherited secret ACE, reparse escape, clean tree, and verify-only mode."""
        svc_sid = "S-1-5-80-123456-7890"
        tree = self.root / "app_install"
        (tree / "src" / "sub").mkdir(parents=True)
        (tree / "scripts").mkdir(parents=True)
        (tree / ".venv" / "Scripts").mkdir(parents=True)
        (tree / ".venv" / "Lib" / "site-packages" / "pywin32_system32").mkdir(parents=True)

        (tree / "src" / "auth_service_win.py").write_text("# svc\n", encoding="utf-8")
        (tree / "src" / "auth_ipc.py").write_text("# ipc\n", encoding="utf-8")
        (tree / "src" / "auth.py").write_text("# auth\n", encoding="utf-8")
        (tree / "src" / "config.py").write_text("# cfg\n", encoding="utf-8")
        (tree / "src" / "windows_security.py").write_text("# sec\n", encoding="utf-8")
        (tree / "src" / "sub" / "mod.py").write_text("# mod\n", encoding="utf-8")
        (tree / "scripts" / "install_auth_service.py").write_text("# inst\n", encoding="utf-8")
        (tree / "app.py").write_text("# ui\n", encoding="utf-8")
        (tree / ".venv" / "pyvenv.cfg").write_text("home = C:\\Program Files\\Python312\n", encoding="utf-8")
        (tree / ".venv" / "Scripts" / "python.exe").write_bytes(b"PY")
        (tree / ".venv" / "Scripts" / "pythonservice.exe").write_bytes(b"SVC")
        (tree / ".venv" / "Scripts" / "pywintypes312.dll").write_bytes(b"WT")
        (tree / ".venv" / "Lib" / "site-packages" / "pywin32_system32" / "pythoncom312.dll").write_bytes(b"COM")
        (tree / ".venv" / "Lib" / "site-packages" / "se_ai_vsm_project.pth").write_text(str(tree) + "\n", encoding="utf-8")
        secret_env = tree / ".env"
        secret_env.write_text("DB_PASSWORD=topsecret\n", encoding="utf-8")

        root_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, SID_USERS),
                AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, svc_sid),
            ),
        )
        inherited_child_snap = DaclSnapshot(
            is_protected=False,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, SID_USERS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, svc_sid),
            ),
        )
        stale_child_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_AUTHENTICATED_USERS),
                AceRecord(0, 0, INSTALL_READ_EXECUTE_MASK | DISALLOWED_INSTALL_WRITE_BITS, SID_USERS),
            ),
        )
        missing_svc_file_snap = DaclSnapshot(
            is_protected=False,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            ),
        )
        good_secret_snap = DaclSnapshot(
            is_protected=True,
            has_dacl=True,
            aces=(
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            ),
        )
        inherited_secret_snap = DaclSnapshot(
            is_protected=False,
            has_dacl=True,
            aces=(
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            ),
        )

        # Scenario 1: Stale explicit ACE on child directory normalized cleanly & fails in verify-only mode
        child_src_dir = (tree / "src").resolve()
        normalized_paths: set[Path] = set()

        def _fake_read_1(p: Path) -> DaclSnapshot:
            rp = p.resolve()
            if rp == tree.resolve():
                return root_snap
            if rp == secret_env.resolve():
                return good_secret_snap
            if rp == child_src_dir and rp not in normalized_paths:
                return stale_child_snap
            return inherited_child_snap

        with patch("src.windows_security.read_file_dacl_snapshot", side_effect=_fake_read_1), \
             patch("src.windows_security._apply_install_tree_dacl") as mock_root_acl, \
             patch("src.windows_security._normalize_child_install_acl", side_effect=lambda p: normalized_paths.add(p.resolve())), \
             patch("src.windows_security.set_protected_storage_dacl"):
            with self.assertRaises(StorageSecurityError):
                harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False)
            self.assertFalse(mock_root_acl.called)

            res = harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=True)
            self.assertTrue(res["verified"])
            self.assertIn(child_src_dir, normalized_paths)
            self.assertGreaterEqual(res["verified_runtime_targets"], 10)

        # Scenario 2: Runtime file (pythonservice.exe) missing service SID fails closed
        svc_exe = (tree / ".venv" / "Scripts" / "pythonservice.exe").resolve()

        def _fake_read_2(p: Path) -> DaclSnapshot:
            rp = p.resolve()
            if rp == tree.resolve():
                return root_snap
            if rp == secret_env.resolve():
                return good_secret_snap
            if rp == svc_exe:
                return missing_svc_file_snap
            return inherited_child_snap

        with patch("src.windows_security.read_file_dacl_snapshot", side_effect=_fake_read_2):
            with self.assertRaises(StorageSecurityError):
                harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False)

        # Scenario 3: Secret file with inappropriate inherited ACE fails closed
        def _fake_read_3(p: Path) -> DaclSnapshot:
            rp = p.resolve()
            if rp == tree.resolve():
                return root_snap
            if rp == secret_env.resolve():
                return inherited_secret_snap
            return inherited_child_snap

        with patch("src.windows_security.read_file_dacl_snapshot", side_effect=_fake_read_3):
            with self.assertRaises(StorageSecurityError):
                harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False)

        # Scenario 4: Reparse point / symlink / path escape fails closed before ACL mutation
        evil_target = tree / "src" / "evil_junction"
        evil_target.mkdir()
        with patch("src.windows_security._is_reparse_or_symlink", side_effect=lambda p: p.name == "evil_junction"), \
             patch("src.windows_security._apply_install_tree_dacl") as mock_no_apply:
            with self.assertRaises(StorageSecurityError) as rep_ctx:
                harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=True)
            self.assertIn("reparse point", str(rep_ctx.exception).lower())
            self.assertFalse(mock_no_apply.called)
        evil_target.rmdir()

        # Scenario 5 & 6: Clean already-hardened tree is idempotent & apply_acls=False modifies zero ACLs
        def _fake_read_clean(p: Path) -> DaclSnapshot:
            rp = p.resolve()
            if rp == tree.resolve():
                return root_snap
            if rp == secret_env.resolve():
                return good_secret_snap
            return inherited_child_snap

        with patch("src.windows_security.read_file_dacl_snapshot", side_effect=_fake_read_clean), \
             patch("src.windows_security._apply_install_tree_dacl") as mock_root_acl, \
             patch("src.windows_security._normalize_child_install_acl") as mock_norm, \
             patch("src.windows_security.set_protected_storage_dacl") as mock_secret:
            res_verify = harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False)
            self.assertTrue(res_verify["verified"])
            self.assertFalse(mock_root_acl.called)
            self.assertFalse(mock_norm.called)
            self.assertFalse(mock_secret.called)

            res_idem = harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=True)
            self.assertTrue(res_idem["verified"])
            self.assertFalse(mock_norm.called)  # Already inherited cleanly

    def test_28_scm_fresh_install_upgrade_running_refusal_and_verification(self) -> None:
        """MOCKED SCM: Covers fresh registration, stopped upgrade from stale ImagePath, running refusal, and interactive rejection."""
        import pywintypes
        import win32service
        import win32serviceutil

        new_exe = (self.root / "new_venv" / "Scripts" / "pythonservice.exe").resolve()
        new_exe.parent.mkdir(parents=True)
        new_exe.write_bytes(b"SVC")

        state: dict[str, object] = {
            "exists": False,
            "running": False,
            "bin": "",
            "acct": "",
            "start": 0,
            "type": 0,
            "desc": "",
            "changed": 0,
        }

        def _fake_install_service(**kwargs) -> None:
            if state["exists"]:
                raise pywintypes.error(1073, "CreateService", "The specified service already exists.")
            state["exists"] = True
            state["bin"] = f'"{kwargs["exeName"]}"'
            state["acct"] = kwargs["userName"]
            state["start"] = kwargs["startType"]
            state["type"] = win32service.SERVICE_WIN32_OWN_PROCESS

        def _fake_change_config(h_svc, svc_type, start_type, err_ctrl, bin_path, *rest) -> None:
            state["changed"] = int(state["changed"]) + 1
            state["type"] = svc_type
            state["start"] = start_type
            state["bin"] = bin_path
            state["acct"] = rest[3]

        def _fake_query_status(h_svc):
            return (win32service.SERVICE_WIN32_OWN_PROCESS, win32service.SERVICE_RUNNING if state["running"] else win32service.SERVICE_STOPPED)

        def _fake_query_config(h_svc):
            return (state["type"], state["start"], 1, state["bin"], "", 0, [], state["acct"], "SE-AI-VSM")

        with patch.object(win32serviceutil, "InstallService", side_effect=_fake_install_service), \
             patch.object(win32serviceutil, "InstallPythonClassString"), \
             patch.object(win32service, "OpenSCManager", return_value="SCM") as mock_scm, \
             patch.object(win32service, "OpenService", return_value="SVC") as mock_open_svc, \
             patch.object(win32service, "QueryServiceStatus", side_effect=_fake_query_status), \
             patch.object(win32service, "ChangeServiceConfig", side_effect=_fake_change_config), \
             patch.object(win32service, "ChangeServiceConfig2"), \
             patch.object(win32service, "QueryServiceConfig", side_effect=_fake_query_config), \
             patch.object(win32service, "CloseServiceHandle"):
            # 1. Fresh install
            self.assertEqual(register_or_upgrade_service_in_scm(pythonservice_exe=new_exe), "installed")
            mock_scm.assert_called_with(None, None, win32service.SC_MANAGER_CONNECT)
            expected_rights = (
                win32service.SERVICE_QUERY_STATUS
                | win32service.SERVICE_QUERY_CONFIG
                | win32service.SERVICE_CHANGE_CONFIG
            )
            mock_open_svc.assert_called_with("SCM", "SE_AI_VSM_Auth", expected_rights)

            # 2. Existing service with stale ImagePath while stopped -> upgraded via ChangeServiceConfig
            state["bin"] = r'"C:\Users\alice\AppData\Local\Programs\Python\Python312\pythonservice.exe"'
            self.assertEqual(register_or_upgrade_service_in_scm(pythonservice_exe=new_exe), "upgraded")
            self.assertEqual(state["changed"], 1)
            self.assertEqual(state["bin"], f'"{new_exe}"')

            # 3. Running service -> refuses cleanly before ChangeServiceConfig
            state["running"] = True
            with self.assertRaises(RuntimeError) as run_ctx:
                register_or_upgrade_service_in_scm(pythonservice_exe=new_exe)
            self.assertIn("--stop", str(run_ctx.exception))
            self.assertEqual(state["changed"], 1)

            # 4. Reject interactive account
            with self.assertRaises(ValueError):
                register_or_upgrade_service_in_scm(
                    pythonservice_exe=new_exe,
                    service_account=r"DESKTOP\alice",
                )

    @unittest.skipUnless(os.name == "nt", "Windows service host requires Windows")
    def test_29_svc_stop_reports_wait_hint_10000ms(self) -> None:
        """SERVICE LIFECYCLE: SvcStop sets explicit waitHint=10000 while reporting SERVICE_STOP_PENDING."""
        import win32service

        calls: list[tuple[int, dict[str, object]]] = []

        class _HarnessStop(SE_AI_VSM_AuthService):
            def __init__(self) -> None:
                import win32event
                self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
                self._pipe_server = None
                self._stop_requested = False

            def ReportServiceStatus(self, serviceStatus: int, **kwargs) -> None:  # type: ignore[override]
                calls.append((int(serviceStatus), kwargs))

        svc = _HarnessStop()
        try:
            svc.SvcStop()
        finally:
            import win32file
            win32file.CloseHandle(svc.hWaitStop)
        self.assertEqual(calls[0][0], win32service.SERVICE_STOP_PENDING)
        self.assertEqual(calls[0][1].get("waitHint"), 10000)

    def test_30_external_env_policy_override_boundary_and_verify_acls(self) -> None:
        """WP-A.2 REGRESSION: Covers ProgramData default, approved override, relative/outside/reparse/missing/DACL/principal errors, exact override verification, and zero-mutation --verify-acls."""
        svc_sid = "S-1-5-80-123456-7890"
        app_sid = "S-1-5-21-100-200-300-2001"
        other_sid = "S-1-5-21-100-200-300-9999"

        prog_data = self.root / "ProgramData"
        cfg_dir = prog_data / "SE-AI-VSM" / "config"
        auth_dir = prog_data / "SE-AI-VSM" / "auth"
        cfg_dir.mkdir(parents=True)
        auth_dir.mkdir(parents=True)
        (auth_dir / "auth.db").write_bytes(b"sqlite")
        default_env = cfg_dir / ".env"
        default_env.write_text("DB_PASSWORD=default_secret\n", encoding="utf-8")
        override_env = cfg_dir / "prod.env"
        override_env.write_text("DB_PASSWORD=override_secret\n", encoding="utf-8")
        outside_env = self.root / "rogue.env"
        outside_env.write_text("DB_PASSWORD=rogue_secret\n", encoding="utf-8")

        install_root = self.root / "inst"
        (install_root / "src").mkdir(parents=True)
        (install_root / "scripts").mkdir(parents=True)
        (install_root / ".venv" / "Scripts").mkdir(parents=True)
        (install_root / ".venv" / "Lib" / "site-packages").mkdir(parents=True)
        for rel in (
            Path("src") / "auth_service_win.py",
            Path("src") / "auth_ipc.py",
            Path("src") / "auth.py",
            Path("src") / "config.py",
            Path("src") / "windows_security.py",
            Path("scripts") / "install_auth_service.py",
            Path(".venv") / "pyvenv.cfg",
            Path(".venv") / "Scripts" / "python.exe",
            Path(".venv") / "Scripts" / "pythonservice.exe",
            Path(".venv") / "Scripts" / "pywintypes312.dll",
            Path(".venv") / "Lib" / "site-packages" / "se_ai_vsm_project.pth",
            Path("app.py"),
        ):
            (install_root / rel).write_bytes(b"ok")

        good_auth_dir = DaclSnapshot(True, True, (
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, svc_sid),
        ))
        good_auth_db = DaclSnapshot(True, True, (
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, svc_sid),
        ))
        good_inst_root = DaclSnapshot(True, True, (
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, svc_sid),
        ))
        good_inst_child = DaclSnapshot(False, True, (
            AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, svc_sid),
        ))
        good_cfg_dir = DaclSnapshot(True, True, (
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x3, CONFIG_DIR_READ_TRAVERSE_MASK, app_sid),
        ))
        good_cfg_file = DaclSnapshot(True, True, (
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
        ))
        permissive_cfg_file = DaclSnapshot(True, True, (
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0, CONFIG_FILE_READ_MASK, SID_USERS),
        ))
        svc_leaked_cfg_file = DaclSnapshot(True, True, (
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0, CONFIG_FILE_READ_MASK, app_sid),
            AceRecord(0, 0, CONFIG_FILE_READ_MASK, svc_sid),
        ))
        wrong_principal_file = DaclSnapshot(True, True, (
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0, CONFIG_FILE_READ_MASK, other_sid),
        ))

        file_dacl_overrides: dict[Path, DaclSnapshot] = {}

        def _snap_reader(p: Path) -> DaclSnapshot:
            rp = p.resolve()
            if rp in file_dacl_overrides:
                return file_dacl_overrides[rp]
            if rp == auth_dir.resolve():
                return good_auth_dir
            if rp == (auth_dir / "auth.db").resolve():
                return good_auth_db
            if rp == install_root.resolve():
                return good_inst_root
            if rp == cfg_dir.resolve():
                return good_cfg_dir
            if rp in (default_env.resolve(), override_env.resolve()):
                return good_cfg_file
            return good_inst_child

        prev_pd = os.environ.get("PROGRAMDATA")
        prev_env = os.environ.get(ENV_FILE_ENV_VAR)
        prev_mode = os.environ.get(AUTH_MODE_ENV_VAR)
        prev_app = os.environ.get(APP_USER_PRINCIPALS_ENV_VAR)
        try:
            os.environ["PROGRAMDATA"] = str(prog_data)
            os.environ[AUTH_MODE_ENV_VAR] = "service"
            os.environ[APP_USER_PRINCIPALS_ENV_VAR] = app_sid
            os.environ.pop(ENV_FILE_ENV_VAR, None)

            with patch("src.windows_security.read_file_dacl_snapshot", side_effect=_snap_reader), \
                 patch("src.windows_security.resolve_authorized_app_principals", return_value=(app_sid,)), \
                 patch("src.windows_security.resolve_strict_service_sid", return_value=svc_sid), \
                 patch("src.windows_security._apply_external_config_dacl") as mock_ext_acl, \
                 patch("src.windows_security._apply_install_tree_dacl") as mock_inst_acl, \
                 patch("src.windows_security._normalize_child_install_acl") as mock_norm_acl, \
                 patch("src.windows_security.set_protected_storage_dacl") as mock_sec_acl:
                # 1. Default ProgramData path + zero ACL mutation under verify_all_deployment_acls
                res_default = verify_all_deployment_acls(
                    authorized_principals=[app_sid],
                    install_root=install_root,
                    auth_dir=auth_dir,
                    service_sid=svc_sid,
                )
                self.assertEqual(Path(res_default["external_config"]["env_file"]).resolve(), default_env.resolve())
                self.assertEqual(resolve_runtime_env_path(install_root).resolve(), default_env.resolve())
                self.assertFalse(mock_ext_acl.called)
                self.assertFalse(mock_inst_acl.called)
                self.assertFalse(mock_norm_acl.called)
                self.assertFalse(mock_sec_acl.called)

                # 2 & 9. Explicit approved override verified specifically (even when default .env is missing or bad!)
                file_dacl_overrides[default_env.resolve()] = permissive_cfg_file
                os.environ[ENV_FILE_ENV_VAR] = str(override_env)
                res_override = verify_all_deployment_acls(
                    authorized_principals=[app_sid],
                    install_root=install_root,
                    auth_dir=auth_dir,
                    service_sid=svc_sid,
                )
                self.assertEqual(Path(res_override["external_config"]["env_file"]).resolve(), override_env.resolve())
                self.assertEqual(resolve_runtime_env_path(install_root).resolve(), override_env.resolve())
                file_dacl_overrides.clear()

                # 3. Relative override rejected
                os.environ[ENV_FILE_ENV_VAR] = r"config\prod.env"
                with self.assertRaises(RuntimeConfigError):
                    resolve_runtime_env_path(install_root)
                with self.assertRaises(RuntimeConfigError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                # 4. Path outside approved directory rejected without exposing secret/env value
                os.environ[ENV_FILE_ENV_VAR] = str(outside_env)
                with self.assertRaises(RuntimeConfigError) as out_ctx:
                    resolve_runtime_env_path(install_root)
                self.assertNotIn("rogue.env", str(out_ctx.exception))
                with self.assertRaises(RuntimeConfigError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                # 5. Symlink / reparse point rejected
                os.environ[ENV_FILE_ENV_VAR] = str(override_env)
                with patch("src.config._is_reparse_or_symlink_path", side_effect=lambda p: p.name == "prod.env"):
                    with self.assertRaises(RuntimeConfigError):
                        resolve_runtime_env_path(install_root)
                with patch("src.windows_security._is_reparse_or_symlink", side_effect=lambda p: p.name == "prod.env"):
                    with self.assertRaises(StorageSecurityError):
                        verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                # 6. Missing external config fails cleanly (never auto-creates .env, never skipped)
                os.environ.pop(ENV_FILE_ENV_VAR, None)
                default_env.unlink()
                with self.assertRaises(RuntimeConfigError):
                    resolve_runtime_env_path(install_root)
                with self.assertRaises(StorageSecurityError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)
                self.assertFalse(default_env.exists())
                default_env.write_text("DB_PASSWORD=restored\n", encoding="utf-8")

                # 7. Permissive DACL (BUILTIN\Users) rejected by both resolver & --verify-acls helper
                file_dacl_overrides[default_env.resolve()] = permissive_cfg_file
                with self.assertRaises(RuntimeConfigError):
                    resolve_runtime_env_path(install_root)
                with self.assertRaises(StorageSecurityError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                # 8. Unauthorized principal / service SID rejected by both resolver & --verify-acls helper
                file_dacl_overrides[default_env.resolve()] = svc_leaked_cfg_file
                with self.assertRaises(RuntimeConfigError):
                    resolve_runtime_env_path(install_root)
                with self.assertRaises(StorageSecurityError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                file_dacl_overrides[default_env.resolve()] = wrong_principal_file
                with self.assertRaises(RuntimeConfigError):
                    resolve_runtime_env_path(install_root)
                with self.assertRaises(StorageSecurityError):
                    verify_all_deployment_acls(authorized_principals=[app_sid], install_root=install_root, auth_dir=auth_dir, service_sid=svc_sid)

                # 10. Confirm zero ACL mutation across all --verify-acls checks
                self.assertFalse(mock_ext_acl.called)
                self.assertFalse(mock_inst_acl.called)
                self.assertFalse(mock_norm_acl.called)
                self.assertFalse(mock_sec_acl.called)
        finally:
            if prev_pd is None:
                os.environ.pop("PROGRAMDATA", None)
            else:
                os.environ["PROGRAMDATA"] = prev_pd
            if prev_env is None:
                os.environ.pop(ENV_FILE_ENV_VAR, None)
            else:
                os.environ[ENV_FILE_ENV_VAR] = prev_env
            if prev_mode is None:
                os.environ.pop(AUTH_MODE_ENV_VAR, None)
            else:
                os.environ[AUTH_MODE_ENV_VAR] = prev_mode
            if prev_app is None:
                os.environ.pop(APP_USER_PRINCIPALS_ENV_VAR, None)
            else:
                os.environ[APP_USER_PRINCIPALS_ENV_VAR] = prev_app

    def test_31_required_vs_optional_runtime_targets_and_completeness_checks(self) -> None:
        """WP-B.2 REGRESSION: Covers missing python.exe, pythonservice.exe, pywintypes DLL, service modules, optional target warnings, complete tree, missing service SID, permissive child ACE, read-only check, and reparse guard."""
        svc_sid = "S-1-5-80-123456-7890"
        tree = self.root / "complete_tree"
        (tree / "src").mkdir(parents=True)
        (tree / "scripts").mkdir(parents=True)
        (tree / ".venv" / "Scripts").mkdir(parents=True)
        (tree / ".venv" / "Lib" / "site-packages" / "pywin32_system32").mkdir(parents=True)

        required_files = [
            tree / "src" / "auth_service_win.py",
            tree / "src" / "auth_ipc.py",
            tree / "src" / "auth.py",
            tree / "src" / "config.py",
            tree / "src" / "windows_security.py",
            tree / "scripts" / "install_auth_service.py",
            tree / ".venv" / "pyvenv.cfg",
            tree / ".venv" / "Scripts" / "python.exe",
            tree / ".venv" / "Scripts" / "pythonservice.exe",
            tree / ".venv" / "Scripts" / "pywintypes312.dll",
        ]
        optional_files = [
            tree / "app.py",
            tree / ".venv" / "Scripts" / "pythoncom312.dll",
            tree / ".venv" / "Lib" / "site-packages" / "se_ai_vsm_project.pth",
        ]
        for f in (*required_files, *optional_files):
            f.write_bytes(b"OK")

        root_snap = DaclSnapshot(True, True, (
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x3, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            AceRecord(0, 0x3, INSTALL_READ_EXECUTE_MASK, svc_sid),
        ))
        child_snap = DaclSnapshot(False, True, (
            AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
            AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
            AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, svc_sid),
        ))

        with patch("src.windows_security.read_file_dacl_snapshot", side_effect=lambda p: root_snap if p.resolve() == tree.resolve() else child_snap), \
             patch("src.windows_security._apply_install_tree_dacl") as mock_apply_root, \
             patch("src.windows_security._normalize_child_install_acl") as mock_norm, \
             patch("src.windows_security.set_protected_storage_dacl") as mock_secret:
            # 6 & 9. Complete valid tree passes & read-only mode does zero ACL mutations
            res_ok = harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False, require_complete=True)
            self.assertTrue(res_ok["verified"])
            self.assertEqual(res_ok["warnings"], [])
            self.assertFalse(mock_apply_root.called)
            self.assertFalse(mock_norm.called)
            self.assertFalse(mock_secret.called)

            # 5. Removing optional files (pythoncom312.dll, se_ai_vsm_project.pth, app.py) still succeeds with explicit warnings
            for opt in optional_files:
                opt.unlink()
            res_opt = harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False, require_complete=True)
            self.assertTrue(res_opt["verified"])
            self.assertEqual(len(res_opt["warnings"]), 3)

            # 1-4. Removing any required file fails closed with structured missing-target error
            for req, expected_label in (
                (tree / ".venv" / "Scripts" / "python.exe", "python.exe"),
                (tree / ".venv" / "Scripts" / "pythonservice.exe", "pythonservice.exe"),
                (tree / ".venv" / "Scripts" / "pywintypes312.dll", "pywintypes*.dll"),
                (tree / "src" / "auth_service_win.py", "auth_service_win.py"),
                (tree / "src" / "auth_ipc.py", "auth_ipc.py"),
                (tree / "src" / "auth.py", "auth.py"),
            ):
                backup = req.read_bytes()
                req.unlink()
                try:
                    with self.assertRaises(StorageSecurityError) as err_ctx:
                        harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False, require_complete=True)
                    self.assertIn(expected_label, str(err_ctx.exception))
                finally:
                    req.write_bytes(backup)

            # 7. Missing service SID on required runtime file fails verification
            missing_svc_snap = DaclSnapshot(False, True, (
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, SID_USERS),
            ))
            target_auth_ipc = (tree / "src" / "auth_ipc.py").resolve()
            with patch(
                "src.windows_security.read_file_dacl_snapshot",
                side_effect=lambda p: root_snap if p.resolve() == tree.resolve() else (
                    missing_svc_snap if p.resolve() == target_auth_ipc else child_snap
                ),
            ):
                with self.assertRaises(StorageSecurityError):
                    harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False, require_complete=True)

            # 8. Unexpected permissive child ACE rejected
            permissive_child_snap = DaclSnapshot(False, True, (
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_SYSTEM),
                AceRecord(0, 0x10, STORAGE_FULL_ACCESS_MASK, SID_ADMINISTRATORS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK | DISALLOWED_INSTALL_WRITE_BITS, SID_USERS),
                AceRecord(0, 0x10, INSTALL_READ_EXECUTE_MASK, svc_sid),
            ))
            with patch(
                "src.windows_security.read_file_dacl_snapshot",
                side_effect=lambda p: root_snap if p.resolve() == tree.resolve() else (
                    permissive_child_snap if p.resolve() == target_auth_ipc else child_snap
                ),
            ):
                with self.assertRaises(StorageSecurityError):
                    harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=False, require_complete=True)

            # 10. Reparse-point protection inside runtime subtree fails closed before ACL mutation
            with patch("src.windows_security._is_reparse_or_symlink", side_effect=lambda p: p.name == "auth_ipc.py"):
                with self.assertRaises(StorageSecurityError):
                    harden_and_verify_install_tree(tree, service_sid=svc_sid, apply_acls=True, require_complete=True)
                self.assertFalse(mock_apply_root.called)


if __name__ == "__main__":
    unittest.main()
