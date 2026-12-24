"""Security and functional tests for SE-AI-VSM offline multi-user authentication."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from typing import Optional

import streamlit as st

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from src.auth import (
    ALLOWED_VERIFY_SCRYPT_PARAMS,
    GENERIC_LOGIN_FAILURE_MSG,
    GENERIC_RATE_LIMIT_MSG,
    PASSWORD_HISTORY_RETENTION,
    SCRYPT_DKLEN,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    SCRYPT_VERIFY_MAXMEM,
    AuthService,
    AuthServiceUnavailableError,
    AuthenticationError,
    AuthorizationError,
    BoundedKDFExecutor,
    InitialSetupError,
    LastAdminError,
    PasswordPolicyError,
    PasswordUpdateCoordinator,
    PasswordUpdateOpState,
    RateLimitError,
    StorageSecurityError,
    UserAlreadyExistsError,
    UserRole,
    UsernamePolicyError,
    hash_password,
    verify_password,
    verify_password_not_reused,
)
from src.config import AUTH_DB_ENV_VAR, PROJECT_ROOT, get_auth_db_path
import src.dashboard as dash


ADMIN_PW = "Admin#VSM!2026Strong"
USER_PW = "Operator#VSM!2026Safe"
NEW_USER_PW = "Reset#VSM!2026Better"


class _MutableClock:
    """Deterministic UTC clock for testing idle expiry, lifetime expiry, and lockouts."""

    def __init__(self, initial: Optional[datetime] = None) -> None:
        self.current = initial or datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class TestOfflineAuthentication(unittest.TestCase):
    """Comprehensive security tests for first-run setup, login, RBAC, sessions, and storage."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="seaivsm_auth_test_")
        self.auth_db_path = Path(self.temp_dir.name) / "SE-AI-VSM" / "auth.db"
        self.clock = _MutableClock()
        self.svc = AuthService(
            db_path=self.auth_db_path,
            idle_timeout_seconds=1800,
            session_max_age_seconds=28800,
            max_failed_attempts=5,
            base_lockout_seconds=30,
            max_lockout_seconds=900,
            now_fn=self.clock,
        )
        self._prev_env = os.environ.get(AUTH_DB_ENV_VAR)
        os.environ[AUTH_DB_ENV_VAR] = str(self.auth_db_path)
        for key in list(st.session_state.keys()):
            st.session_state.pop(key, None)

    def tearDown(self) -> None:
        for key in list(st.session_state.keys()):
            st.session_state.pop(key, None)
        if self._prev_env is None:
            os.environ.pop(AUTH_DB_ENV_VAR, None)
        else:
            os.environ[AUTH_DB_ENV_VAR] = self._prev_env
        self.svc = None  # type: ignore[assignment]
        self.temp_dir.cleanup()

    # ------------------------------------------------------------------
    # First-Run Setup Tests
    # ------------------------------------------------------------------

    def test_01_first_run_initial_admin_and_duplicate_rejection(self) -> None:
        """Initial setup works once; duplicate setup is rejected regardless of payload."""
        self.assertFalse(self.svc.has_any_admin())

        with self.assertRaises(PasswordPolicyError):
            self.svc.create_initial_admin("rootadmin", "weak", "weak")

        with self.assertRaises(PasswordPolicyError):
            self.svc.create_initial_admin("rootadmin", ADMIN_PW, "Different#Pass123")

        with self.assertRaises(UsernamePolicyError):
            self.svc.create_initial_admin("bad user!", ADMIN_PW, ADMIN_PW)

        admin = self.svc.create_initial_admin("Plant.Admin", ADMIN_PW, ADMIN_PW)
        self.assertEqual(admin.username, "plant.admin")
        self.assertEqual(admin.role, UserRole.ADMIN)
        self.assertTrue(admin.is_active)
        self.assertTrue(self.svc.has_any_admin())

        with self.assertRaises(InitialSetupError):
            self.svc.create_initial_admin("second.admin", ADMIN_PW, ADMIN_PW)

    def test_02_concurrent_first_run_creates_single_admin_only(self) -> None:
        """Concurrent first-run setup calls can create strictly one administrator."""
        results: list[str] = []
        errors: list[type[Exception]] = []

        def attempt_setup(idx: int) -> None:
            local_svc = AuthService(db_path=self.auth_db_path, now_fn=self.clock)
            try:
                rec = local_svc.create_initial_admin(f"admin_{idx}", ADMIN_PW, ADMIN_PW)
                results.append(rec.username)
            except InitialSetupError as exc:
                errors.append(type(exc))

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(attempt_setup, range(6)))

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 5)

        conn = sqlite3.connect(str(self.auth_db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'ADMIN';").fetchone()[0]
            self.assertEqual(count, 1)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Login, Credential Security & Non-Enumeration Tests
    # ------------------------------------------------------------------

    def test_03_login_success_failures_generic_messages_and_disabled_accounts(self) -> None:
        """Valid login succeeds; bad password, unknown user, and disabled account fail generically."""
        self.svc.create_initial_admin("admin1", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("admin1", ADMIN_PW)
        self.assertEqual(admin_login.user.role, UserRole.ADMIN)
        self.svc.create_user(
            admin_login.session_token,
            username="eng.user",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
            is_active=True,
        )

        # Correct standard user credentials succeed
        user_login = self.svc.authenticate("ENG.USER", USER_PW)
        self.assertEqual(user_login.user.username, "eng.user")
        self.assertEqual(user_login.user.role, UserRole.USER)
        self.assertFalse(hasattr(user_login.user, "password_hash"))

        # Incorrect password returns generic message
        with self.assertRaises(AuthenticationError) as bad_pw_ctx:
            self.svc.authenticate("eng.user", "Wrong#Password999")
        self.assertEqual(str(bad_pw_ctx.exception), GENERIC_LOGIN_FAILURE_MSG)

        # Unknown username returns identical generic failure message
        with self.assertRaises(AuthenticationError) as unknown_ctx:
            self.svc.authenticate("nobody.here", "Wrong#Password999")
        self.assertEqual(str(unknown_ctx.exception), GENERIC_LOGIN_FAILURE_MSG)

        # Disabled user cannot log in even with valid password and gets generic message
        self.svc.set_user_active(admin_login.session_token, target_username="eng.user", is_active=False)
        with self.assertRaises(AuthenticationError) as disabled_ctx:
            self.svc.authenticate("eng.user", USER_PW)
        self.assertEqual(str(disabled_ctx.exception), GENERIC_LOGIN_FAILURE_MSG)

        # Verify passwords and raw session tokens are never stored in plaintext in SQLite
        raw_db_text = self._dump_db_text()
        self.assertNotIn(ADMIN_PW, raw_db_text)
        self.assertNotIn(USER_PW, raw_db_text)
        self.assertNotIn(admin_login.session_token, raw_db_text)
        self.assertNotIn(user_login.session_token, raw_db_text)

    # ------------------------------------------------------------------
    # Role-Based Access Control & Last-Admin Invariants
    # ------------------------------------------------------------------

    def test_04_role_enforcement_and_last_admin_protection(self) -> None:
        """Admins manage accounts; standard users are blocked from all admin operations."""
        self.svc.create_initial_admin("chief.admin", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("chief.admin", ADMIN_PW)
        self.svc.create_user(
            admin_login.session_token,
            username="line.user",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        user_login = self.svc.authenticate("line.user", USER_PW)

        # Standard user cannot perform any account-management operation or self-elevate
        with self.assertRaises(AuthorizationError):
            self.svc.list_users(user_login.session_token)
        with self.assertRaises(AuthorizationError):
            self.svc.list_audit_events(user_login.session_token)
        with self.assertRaises(AuthorizationError):
            self.svc.create_user(
                user_login.session_token,
                username="rogue.user",
                password=USER_PW,
                confirm_password=USER_PW,
            )
        with self.assertRaises(AuthorizationError):
            self.svc.change_user_role(
                user_login.session_token,
                target_username="line.user",
                new_role=UserRole.ADMIN,
            )
        with self.assertRaises(AuthorizationError):
            self.svc.set_user_active(
                user_login.session_token,
                target_username="chief.admin",
                is_active=False,
            )
        with self.assertRaises(AuthorizationError):
            self.svc.reset_user_password(
                user_login.session_token,
                target_username="chief.admin",
                new_password=NEW_USER_PW,
                confirm_password=NEW_USER_PW,
            )

        # Last active administrator cannot be disabled or demoted
        with self.assertRaises(LastAdminError):
            self.svc.set_user_active(
                admin_login.session_token,
                target_username="chief.admin",
                is_active=False,
            )
        with self.assertRaises(LastAdminError):
            self.svc.change_user_role(
                admin_login.session_token,
                target_username="chief.admin",
                new_role=UserRole.USER,
            )

        # Promoting a second admin allows modifying the first, leaving the new one protected
        self.svc.change_user_role(
            admin_login.session_token,
            target_username="line.user",
            new_role=UserRole.ADMIN,
        )
        self.svc.change_user_role(
            admin_login.session_token,
            target_username="chief.admin",
            new_role=UserRole.USER,
        )
        with self.assertRaises(LastAdminError):
            self.svc.set_user_active(
                user_login.session_token,
                target_username="line.user",
                is_active=False,
            )

    # ------------------------------------------------------------------
    # Session Lifecycle, Multi-Session Isolation & Dashboard Gating
    # ------------------------------------------------------------------

    def test_05_session_logout_expiry_disable_reset_and_multi_session_isolation(self) -> None:
        """Sessions enforce logout, idle/max timeout, account disable, pw reset, and user isolation."""
        self.svc.create_initial_admin("admin.one", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("admin.one", ADMIN_PW)
        self.svc.create_user(
            admin_login.session_token,
            username="alice",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        self.svc.create_user(
            admin_login.session_token,
            username="bob",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )

        alice_login = self.svc.authenticate("alice", USER_PW)
        bob_login = self.svc.authenticate("bob", USER_PW)
        self.assertNotEqual(alice_login.session_token, bob_login.session_token)

        # Separate browser session tokens identify distinct users independently
        self.assertEqual(self.svc.validate_session(alice_login.session_token).username, "alice")
        self.assertEqual(self.svc.validate_session(bob_login.session_token).username, "bob")

        # Logging out Alice does not affect Bob
        self.svc.logout(alice_login.session_token)
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(alice_login.session_token)
        self.assertEqual(self.svc.validate_session(bob_login.session_token).username, "bob")

        # Idle timeout invalidates Bob while active admin keeps working if refreshed earlier
        self.clock.advance(1000)
        self.assertEqual(self.svc.validate_session(admin_login.session_token).username, "admin.one")
        self.clock.advance(900)  # Bob idle for 1900s > 1800s; admin idle for 900s <= 1800s
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(bob_login.session_token)
        self.assertEqual(self.svc.validate_session(admin_login.session_token).username, "admin.one")

        # Password reset revokes active user sessions immediately and enforces new password
        alice_login_2 = self.svc.authenticate("alice", USER_PW)
        self.svc.reset_user_password(
            admin_login.session_token,
            target_username="alice",
            new_password=NEW_USER_PW,
            confirm_password=NEW_USER_PW,
        )
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(alice_login_2.session_token)
        with self.assertRaises(AuthenticationError):
            self.svc.authenticate("alice", USER_PW)
        alice_login_3 = self.svc.authenticate("alice", NEW_USER_PW)

        # Disabling Alice immediately invalidates her active session
        self.svc.set_user_active(admin_login.session_token, target_username="alice", is_active=False)
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(alice_login_3.session_token)

        # Absolute session max lifetime expires even with activity
        self.svc.validate_session(admin_login.session_token)
        for _ in range(18):
            self.clock.advance(1600)  # < 1800s idle each step, total > 28800s max age
            try:
                self.svc.validate_session(admin_login.session_token)
            except AuthenticationError:
                break
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(admin_login.session_token)

    def test_06_dashboard_blocks_unauthenticated_and_forged_session_state(self) -> None:
        """Unauthenticated or tampered session_state must never bypass dashboard gates."""
        self.svc.create_initial_admin("gate.admin", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("gate.admin", ADMIN_PW)
        self.svc.create_user(
            admin_login.session_token,
            username="std.user",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        user_login = self.svc.authenticate("std.user", USER_PW)

        # Tampering session_state without a valid server token must NOT authenticate or navigate
        st.session_state["username"] = "gate.admin"
        st.session_state["role"] = "ADMIN"
        st.session_state["target_tab"] = "🔐 Account Management"
        st.session_state["_auth_session_token"] = "forged-token-value"

        with patch.object(dash, "render_login_screen") as mock_login, \
             patch.object(dash, "render_overview_tab") as mock_overview:
            dash.render_dashboard()
            self.assertTrue(mock_login.called)
            self.assertFalse(mock_overview.called)
            self.assertNotIn("_auth_session_token", st.session_state)
            self.assertNotIn("main_dashboard_tabs", st.session_state)

        # Direct call to protected tab functions while unauthenticated must block
        sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
        sample_res = dash.run_in_memory_analysis(sample_path.read_bytes(), sample_path.name)
        with patch.object(dash.st, "error") as mock_err, \
             patch.object(dash.st, "dataframe") as mock_df:
            dash.render_validation_tab(sample_res)
            self.assertTrue(mock_err.called)
            self.assertFalse(mock_df.called)

        # Authenticated Standard User can render dashboard tabs, NOT Account Management
        st.session_state["_auth_session_token"] = user_login.session_token
        with patch.object(dash, "render_account_management_tab") as mock_acct, \
             patch.object(dash.st, "tabs", wraps=dash.st.tabs) as mock_tabs:
            try:
                dash.render_dashboard()
            except Exception:
                pass
            self.assertFalse(mock_acct.called)
            if mock_tabs.called:
                rendered_tab_names = mock_tabs.call_args.args[0]
                self.assertNotIn("🔐 Account Management", rendered_tab_names)

        # Direct call to render_account_management_tab as Standard User must fail closed
        with patch.object(dash.st, "error") as mock_err, \
             patch.object(dash.st, "dataframe") as mock_df:
            dash.render_account_management_tab(self.svc)
            self.assertTrue(mock_err.called)
            self.assertFalse(mock_df.called)

    # ------------------------------------------------------------------
    # Cryptographic Hashing, Rate Limiting, Log Secrecy & Storage Isolation
    # ------------------------------------------------------------------

    def test_07_scrypt_unique_salts_rate_limiting_and_non_secret_logs(self) -> None:
        """Unique salts, temporary rate limit across restarts, and zero secrets in logs/audit."""
        h1 = hash_password(USER_PW)
        h2 = hash_password(USER_PW)
        self.assertNotEqual(h1, h2)
        self.assertTrue(h1.startswith("scrypt$16384$8$1$"))
        self.assertTrue(verify_password(USER_PW, h1))
        self.assertTrue(verify_password(USER_PW, h2))
        self.assertFalse(verify_password(ADMIN_PW, h1))
        self.assertFalse(verify_password("", h1))

        self.svc.create_initial_admin("rate.admin", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("rate.admin", ADMIN_PW)

        auth_logger = logging.getLogger("se_ai_vsm.auth")
        captured_logs: list[str] = []

        class _MemHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured_logs.append(self.format(record))

        handler = _MemHandler()
        auth_logger.addHandler(handler)
        prev_level = auth_logger.level
        auth_logger.setLevel(logging.INFO)
        try:
            # Trigger 5 consecutive failures -> next attempt triggers temporary RateLimitError
            for _ in range(5):
                with self.assertRaises(AuthenticationError):
                    self.svc.authenticate("rate.admin", "Bad#Guess!12345")

            # Re-instantiate service to verify rate-limit persistence across restarts
            restarted_svc = AuthService(
                db_path=self.auth_db_path,
                max_failed_attempts=5,
                base_lockout_seconds=30,
                max_lockout_seconds=900,
                now_fn=self.clock,
            )
            with self.assertRaises(RateLimitError) as rl_ctx:
                restarted_svc.authenticate("rate.admin", ADMIN_PW)
            self.assertEqual(str(rl_ctx.exception), GENERIC_RATE_LIMIT_MSG)

            # Unknown user repeated failures also receive identical generic rate limit
            for _ in range(5):
                with self.assertRaises(AuthenticationError):
                    restarted_svc.authenticate("nonexistent.user", "Bad#Guess!12345")
            with self.assertRaises(RateLimitError) as rl_unknown_ctx:
                restarted_svc.authenticate("nonexistent.user", "Bad#Guess!12345")
            self.assertEqual(str(rl_unknown_ctx.exception), GENERIC_RATE_LIMIT_MSG)

            # Temporary cooldown expires automatically so owner is not permanently locked out
            self.clock.advance(35)
            recovered = restarted_svc.authenticate("rate.admin", ADMIN_PW)
            self.assertEqual(recovered.user.username, "rate.admin")

            # Audit log contains zero plaintext passwords, hashes, or raw tokens
            events = restarted_svc.list_audit_events(admin_login.session_token, limit=50)
            joined_logs = "\n".join(captured_logs)
            joined_events = "\n".join(f"{e.event_type}:{e.detail}" for e in events)
            for secret_val in (ADMIN_PW, "Bad#Guess!12345", h1, h2, admin_login.session_token):
                self.assertNotIn(secret_val, joined_logs)
                self.assertNotIn(secret_val, joined_events)
        finally:
            auth_logger.removeHandler(handler)
            auth_logger.setLevel(prev_level)

    def test_08_default_auth_db_outside_repository_and_restrictive_acl(self) -> None:
        """Default auth.db path resides outside Git repository and restricts directory ACLs."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(AUTH_DB_ENV_VAR, None)
            default_db = get_auth_db_path().resolve()
            self.assertFalse(
                default_db.is_relative_to(PROJECT_ROOT.resolve()),
                f"Default auth DB must reside outside repository root: {default_db}",
            )

        # Verify restrictive permissions were applied to our dedicated SE-AI-VSM auth dir
        self.assertTrue(self.svc.permission_status["applied"])
        if os.name == "nt":
            proc = subprocess.run(
                ["icacls", str(self.auth_db_path.parent)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn("Everyone", proc.stdout)

    # ------------------------------------------------------------------
    # Checkpoint 4.4.2 WP-A Hardening Regression Tests
    # ------------------------------------------------------------------

    def test_09_admin_demotion_revokes_sessions_and_preserves_others(self) -> None:
        """Demoting ADMIN -> USER revokes that user's sessions atomically without affecting others."""
        self.svc.create_initial_admin("admin.a", ADMIN_PW, ADMIN_PW)
        admin_a_login = self.svc.authenticate("admin.a", ADMIN_PW)
        self.svc.create_user(
            admin_a_login.session_token,
            username="admin.b",
            password=ADMIN_PW,
            confirm_password=ADMIN_PW,
            role=UserRole.ADMIN,
        )
        self.svc.create_user(
            admin_a_login.session_token,
            username="std.u",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )

        admin_b_sess_1 = self.svc.authenticate("admin.b", ADMIN_PW)
        admin_b_sess_2 = self.svc.authenticate("admin.b", ADMIN_PW)
        std_sess = self.svc.authenticate("std.u", USER_PW)

        # Verify both admin.b sessions work before demotion
        self.assertEqual(self.svc.validate_session(admin_b_sess_1.session_token).role, UserRole.ADMIN)
        self.assertEqual(self.svc.validate_session(admin_b_sess_2.session_token).role, UserRole.ADMIN)

        # Admin A demotes Admin B to Standard User
        demoted = self.svc.change_user_role(
            admin_a_login.session_token,
            target_username="admin.b",
            new_role=UserRole.USER,
        )
        self.assertEqual(demoted.role, UserRole.USER)

        # All previous session tokens for demoted user are revoked immediately
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(admin_b_sess_1.session_token)
        with self.assertRaises(AuthenticationError):
            self.svc.validate_session(admin_b_sess_2.session_token)

        # Old admin token cannot execute privileged operations or access admin UI
        with self.assertRaises(AuthenticationError):
            self.svc.list_users(admin_b_sess_1.session_token)
        st.session_state["_auth_session_token"] = admin_b_sess_1.session_token
        with patch.object(dash.st, "error") as mock_err, \
             patch.object(dash.st, "dataframe") as mock_df:
            dash.render_account_management_tab(self.svc)
            self.assertTrue(mock_err.called)
            self.assertFalse(mock_df.called)

        # Unrelated admin and standard user sessions remain valid
        self.assertEqual(self.svc.validate_session(admin_a_login.session_token).role, UserRole.ADMIN)
        self.assertEqual(self.svc.validate_session(std_sess.session_token).role, UserRole.USER)

        # Demoted user must authenticate again and now holds Standard User privileges only
        reauth_b = self.svc.authenticate("admin.b", ADMIN_PW)
        self.assertEqual(reauth_b.user.role, UserRole.USER)
        with self.assertRaises(AuthorizationError):
            self.svc.create_user(
                reauth_b.session_token,
                username="bad.attempt",
                password=USER_PW,
                confirm_password=USER_PW,
            )

        # Last active admin still cannot be demoted
        with self.assertRaises(LastAdminError):
            self.svc.change_user_role(
                admin_a_login.session_token,
                target_username="admin.a",
                new_role=UserRole.USER,
            )

    def test_10_user_a_logout_and_user_b_login_clears_sensitive_state(self) -> None:
        """Logout, expiry, and switching users purge uploads, mappings, results, and password state."""
        self.svc.create_initial_admin("user.admin", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("user.admin", ADMIN_PW)
        self.svc.create_user(
            admin_login.session_token,
            username="user.a",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        self.svc.create_user(
            admin_login.session_token,
            username="user.b",
            password=NEW_USER_PW,
            confirm_password=NEW_USER_PW,
            role=UserRole.USER,
        )

        sess_a = self.svc.authenticate("user.a", USER_PW)
        sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
        sample_res = dash.run_in_memory_analysis(sample_path.read_bytes(), sample_path.name)

        # Populate User A session state thoroughly (workspace + uploader + mappings + sliders + passwords)
        st.session_state["_auth_session_token"] = sess_a.session_token
        st.session_state["_auth_session_owner_id"] = sess_a.user.user_id
        st.session_state["analysis_results"] = sample_res
        st.session_state["uploaded_filename"] = "secret_user_a.csv"
        st.session_state["upload_manufacturing_file"] = b"raw-user-a-csv-bytes"
        st.session_state["mapping_select_case_id"] = "order_no"
        st.session_state["mapping_select_activity"] = "operation"
        st.session_state["simulation_scenarios"] = {"Baseline": object()}
        st.session_state["active_future_vsm"] = object()
        st.session_state["slider_ct_0_Turning"] = 25
        st.session_state["slider_queue_0_Turning_Mill"] = 10
        st.session_state["research_bundle"] = object()
        st.session_state["target_tab"] = "🗺️ Current-State VSM"
        st.session_state["main_dashboard_tabs"] = "📂 Data Upload"
        st.session_state["load_notification"] = "Loaded secret file"
        st.session_state["mgmt_create_password"] = "TempSecret#12345"
        st.session_state["mgmt_reset_password_confirm"] = "TempSecret#12345"
        # Shared non-sensitive config key must be preserved
        st.session_state["app_shared_ui_density"] = "comfortable"

        # 1. Simulate expired session on render_dashboard() while User B starts typing username
        st.session_state["_auth_session_token"] = "expired-or-revoked-token"
        st.session_state["login_username"] = "user.b"
        with patch.object(dash, "render_login_screen") as mock_login:
            dash.render_dashboard()
            self.assertTrue(mock_login.called)

        # Verify all User A state & ephemeral passwords were purged without wiping User B's login_username or global state
        for cleared_key in (
            "analysis_results",
            "uploaded_filename",
            "upload_manufacturing_file",
            "mapping_select_case_id",
            "mapping_select_activity",
            "simulation_scenarios",
            "active_future_vsm",
            "slider_ct_0_Turning",
            "slider_queue_0_Turning_Mill",
            "research_bundle",
            "target_tab",
            "main_dashboard_tabs",
            "load_notification",
            "mgmt_create_password",
            "mgmt_reset_password_confirm",
        ):
            self.assertNotIn(cleared_key, st.session_state)
        self.assertEqual(st.session_state.get("login_username"), "user.b")
        self.assertEqual(st.session_state.get("app_shared_ui_density"), "comfortable")

        # 2. Simulate explicit cleanup on user swap (User A active -> token replaced with User B)
        st.session_state["_auth_session_token"] = sess_a.session_token
        dash.render_dashboard()  # Records owner_id = user.a
        st.session_state["analysis_results"] = sample_res
        st.session_state["upload_manufacturing_file"] = b"residual-bytes"
        st.session_state["mapping_select_case_id"] = "secret_col"

        sess_b = self.svc.authenticate("user.b", NEW_USER_PW)
        st.session_state["_auth_session_token"] = sess_b.session_token
        with patch.object(dash, "render_upload_and_mapping_section", return_value=None):
            dash.render_dashboard()
        self.assertNotIn("analysis_results", st.session_state)
        self.assertNotIn("upload_manufacturing_file", st.session_state)
        self.assertNotIn("mapping_select_case_id", st.session_state)
        self.assertEqual(st.session_state.get("_auth_session_owner_id"), sess_b.user.user_id)
        self.assertEqual(st.session_state.get("app_shared_ui_density"), "comfortable")

    def test_11_concurrent_login_rate_limit_prevents_burst_bypass(self) -> None:
        """Concurrent failed login bursts cannot bypass max_failed_attempts before lockout."""
        self.svc.create_initial_admin("burst.admin", ADMIN_PW, ADMIN_PW)
        admin_login = self.svc.authenticate("burst.admin", ADMIN_PW)
        self.svc.create_user(
            admin_login.session_token,
            username="target.user",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )

        # Simultaneous burst of 12 bad guesses against target.user (threshold = 5)
        n_threads = 12
        barrier = threading.Barrier(n_threads)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker_guess(pw_guess: str, target: str) -> None:
            local_svc = AuthService(
                db_path=self.auth_db_path,
                max_failed_attempts=5,
                base_lockout_seconds=30,
                max_lockout_seconds=900,
                now_fn=self.clock,
            )
            barrier.wait()
            try:
                local_svc.authenticate(target, pw_guess)
                res = "SUCCESS"
            except RateLimitError:
                res = "RATE_LIMIT"
            except AuthenticationError:
                res = "AUTH_ERROR"
            with lock:
                outcomes.append(res)

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            list(pool.map(lambda i: worker_guess(f"Bad#Burst!{i}", "target.user"), range(n_threads)))

        auth_errors = outcomes.count("AUTH_ERROR")
        rate_limits = outcomes.count("RATE_LIMIT")
        self.assertLessEqual(auth_errors, 5, f"Burst bypassed threshold: {outcomes}")
        self.assertGreaterEqual(rate_limits, n_threads - 5, f"Expected immediate rate-limiting: {outcomes}")
        self.assertEqual(auth_errors + rate_limits, n_threads)

        # Verify persisted counter did not allow >5 and restarts preserve the lockout
        restarted_svc = AuthService(
            db_path=self.auth_db_path,
            max_failed_attempts=5,
            base_lockout_seconds=30,
            max_lockout_seconds=900,
            now_fn=self.clock,
        )
        with self.assertRaises(RateLimitError):
            restarted_svc.authenticate("target.user", USER_PW)

        # Concurrent burst on unknown username exhibits identical bounded behavior
        barrier_unk = threading.Barrier(n_threads)
        unk_outcomes: list[str] = []

        def worker_unknown(idx: int) -> None:
            local_svc = AuthService(
                db_path=self.auth_db_path,
                max_failed_attempts=5,
                base_lockout_seconds=30,
                max_lockout_seconds=900,
                now_fn=self.clock,
            )
            barrier_unk.wait()
            try:
                local_svc.authenticate("ghost.account", f"Bad#Burst!{idx}")
                res = "SUCCESS"
            except RateLimitError:
                res = "RATE_LIMIT"
            except AuthenticationError:
                res = "AUTH_ERROR"
            with lock:
                unk_outcomes.append(res)

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            list(pool.map(worker_unknown, range(n_threads)))

        self.assertLessEqual(unk_outcomes.count("AUTH_ERROR"), 5)
        self.assertGreaterEqual(unk_outcomes.count("RATE_LIMIT"), n_threads - 5)

        # Legitimate owner is NOT permanently locked out once temporary cooldown elapses
        self.clock.advance(35)
        recovered = restarted_svc.authenticate("target.user", USER_PW)
        self.assertEqual(recovered.user.username, "target.user")

    def _dump_db_text(self) -> str:
        conn = sqlite3.connect(str(self.auth_db_path))
        try:
            chunks = []
            for table in ("users", "sessions", "login_attempts", "auth_audit_log"):
                rows = conn.execute(f"SELECT * FROM {table};").fetchall()
                chunks.append(repr(rows))
            return "\n".join(chunks)
        finally:
            conn.close()


def _create_isolated_v1_database(
    db_path: Path,
    *,
    seed_sample_data: bool = True,
) -> dict[str, object]:
    """Create an isolated WP-B1 five-table SQLite database without schema_migrations."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        AuthService._create_v1_baseline_schema(conn)
        seeded: dict[str, object] = {}
        if seed_sample_data:
            admin_hash = hash_password(ADMIN_PW)
            user_hash = hash_password(USER_PW)
            conn.execute(
                """
                INSERT INTO users (
                    user_id, username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                ) VALUES
                    (1, 'legacy.admin', 'ADMIN', ?, 1, '2026-01-01T00:00:00+00:00', 'BOOTSTRAP_SECRET', '2026-01-02T00:00:00+00:00', '2026-01-05T00:00:00+00:00', '2026-01-02T00:00:00+00:00'),
                    (2, 'legacy.user', 'USER', ?, 0, '2026-01-03T00:00:00+00:00', 'legacy.admin', '2026-01-04T00:00:00+00:00', NULL, '2026-01-04T00:00:00+00:00');
                """,
                (admin_hash, user_hash),
            )
            conn.execute(
                """
                INSERT INTO sessions (session_id_hash, user_id, created_at, last_seen_at, expires_at, revoked_at)
                VALUES ('legacy-session-hash', 1, '2026-01-05T00:00:00+00:00', '2026-01-05T00:10:00+00:00', '2026-01-05T08:00:00+00:00', NULL);
                """
            )
            conn.execute(
                """
                INSERT INTO login_attempts (attempt_key, failed_count, first_failed_at, last_failed_at, locked_until)
                VALUES ('user:legacy.user', 2, '2026-01-04T00:00:00+00:00', '2026-01-04T00:01:00+00:00', NULL);
                """
            )
            conn.execute(
                """
                INSERT INTO auth_audit_log (occurred_at, event_type, actor_username, target_username, outcome, detail)
                VALUES ('2026-01-01T00:00:00+00:00', 'INITIAL_ADMIN_BOOTSTRAPPED', 'legacy.admin', 'legacy.admin', 'SUCCESS', 'legacy_seed');
                """
            )
            conn.execute(
                """
                INSERT INTO bootstrap_tokens (token_id, token_hash, created_at, consumed_at, consumed_by)
                VALUES (1, 'CONSUMED', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'legacy.admin');
                """
            )
            seeded = {
                "admin_hash": admin_hash,
                "user_hash": user_hash,
            }
        conn.commit()
        return seeded
    finally:
        conn.close()


class TestAuthSchemaMigration(unittest.TestCase):
    """WP-B2.0 isolated temporary SQLite schema migration and validation tests."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="seaivsm_mig_test_")
        self.db_path = Path(self.temp_dir.name) / "auth.db"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _connect_ro(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def test_01_fresh_database_initializes_v1_then_migrates_once_to_v2(self) -> None:
        """Fresh DB creates WP-B1 baseline, records v1 & v2, and passes v2 validation."""
        svc = AuthService(db_path=self.db_path, restrict_dir_permissions=False)
        self.assertFalse(svc.has_any_admin())

        conn = self._connect_ro()
        try:
            migrations = conn.execute(
                "SELECT version, applied_at, description FROM schema_migrations ORDER BY version ASC;"
            ).fetchall()
            self.assertEqual([int(r["version"]) for r in migrations], [1, 2])
            self.assertTrue(all(str(r["applied_at"]).strip() for r in migrations))

            user_cols = {
                str(r["name"]): r
                for r in conn.execute("PRAGMA table_info(users);").fetchall()
            }
            self.assertIn("must_change_password", user_cols)
            self.assertEqual(str(user_cols["must_change_password"]["type"]).upper(), "INTEGER")
            self.assertEqual(int(user_cols["must_change_password"]["notnull"]), 1)
            self.assertEqual(str(user_cols["must_change_password"]["dflt_value"]), "0")

            hist_cols = [
                (str(r["name"]), str(r["type"]).upper(), int(r["notnull"]), int(r["pk"]))
                for r in conn.execute("PRAGMA table_info(password_history);").fetchall()
            ]
            self.assertEqual(
                hist_cols,
                [
                    ("history_id", "INTEGER", 0, 1),
                    ("user_id", "INTEGER", 1, 0),
                    ("password_hash", "TEXT", 1, 0),
                    ("created_at", "TEXT", 1, 0),
                ],
            )

            idx_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_password_history_user_order';"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            self.assertIn("user_id, history_id DESC", str(idx_row["sql"]))

            # Backfill count on fresh DB is 0, and AUTH_SCHEMA_MIGRATED is recorded once
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM password_history;").fetchone()[0], 0)
            mig_audits = conn.execute(
                "SELECT event_type, outcome, detail FROM auth_audit_log WHERE event_type = 'AUTH_SCHEMA_MIGRATED';"
            ).fetchall()
            self.assertEqual(len(mig_audits), 1)
            self.assertEqual(mig_audits[0]["outcome"], "SUCCESS")
            self.assertIn("backfilled_users=0", str(mig_audits[0]["detail"]))
        finally:
            conn.close()

    def test_02_legacy_v1_migrates_atomically_preserves_users_backfills_history_and_check_constraint(self) -> None:
        """Legacy v1 DB migrates to v2 preserving hashes/states/audits, sets must_change_password=0, and backfills password_history."""
        seeded = _create_isolated_v1_database(self.db_path, seed_sample_data=True)
        svc = AuthService(db_path=self.db_path, restrict_dir_permissions=False)

        conn = self._connect_ro()
        try:
            migrations = [
                int(r["version"])
                for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version;").fetchall()
            ]
            self.assertEqual(migrations, [1, 2])

            users = conn.execute("SELECT * FROM users ORDER BY user_id ASC;").fetchall()
            self.assertEqual(len(users), 2)
            self.assertEqual(str(users[0]["username"]), "legacy.admin")
            self.assertEqual(str(users[0]["role"]), "ADMIN")
            self.assertEqual(int(users[0]["is_active"]), 1)
            self.assertEqual(str(users[0]["password_hash"]), seeded["admin_hash"])
            self.assertEqual(int(users[0]["must_change_password"]), 0)

            self.assertEqual(str(users[1]["username"]), "legacy.user")
            self.assertEqual(str(users[1]["role"]), "USER")
            self.assertEqual(int(users[1]["is_active"]), 0)
            self.assertEqual(str(users[1]["password_hash"]), seeded["user_hash"])
            self.assertEqual(int(users[1]["must_change_password"]), 0)

            # CHECK (must_change_password IN (0, 1)) rejects invalid integers
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE users SET must_change_password = 2 WHERE user_id = 1;")

            # Password history backfilled 1:1 with exact existing password_hash and password_updated_at
            hist_rows = conn.execute(
                "SELECT user_id, password_hash, created_at FROM password_history ORDER BY user_id ASC;"
            ).fetchall()
            self.assertEqual(len(hist_rows), 2)
            self.assertEqual(int(hist_rows[0]["user_id"]), 1)
            self.assertEqual(str(hist_rows[0]["password_hash"]), seeded["admin_hash"])
            self.assertEqual(str(hist_rows[0]["created_at"]), "2026-01-02T00:00:00+00:00")
            self.assertEqual(int(hist_rows[1]["user_id"]), 2)
            self.assertEqual(str(hist_rows[1]["password_hash"]), seeded["user_hash"])
            self.assertEqual(str(hist_rows[1]["created_at"]), "2026-01-04T00:00:00+00:00")

            # Existing sessions, login_attempts, bootstrap_tokens, and audit log rows remain intact
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM sessions WHERE session_id_hash = 'legacy-session-hash';").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT failed_count FROM login_attempts WHERE attempt_key = 'user:legacy.user';").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT consumed_by FROM bootstrap_tokens WHERE token_id = 1;").fetchone()[0],
                "legacy.admin",
            )
            audits = conn.execute("SELECT event_type, detail FROM auth_audit_log ORDER BY event_id ASC;").fetchall()
            self.assertEqual(audits[0]["event_type"], "INITIAL_ADMIN_BOOTSTRAPPED")
            self.assertEqual(audits[-1]["event_type"], "AUTH_SCHEMA_MIGRATED")
            self.assertIn("backfilled_users=2", str(audits[-1]["detail"]))
        finally:
            conn.close()

        # Legacy active admin can authenticate normally and appears with must_change_password=False
        login_res = svc.authenticate("legacy.admin", ADMIN_PW)
        self.assertFalse(login_res.user.must_change_password)
        listed = svc.list_users(login_res.session_token)
        self.assertTrue(all(not u.must_change_password for u in listed))

    def test_03_cascade_delete_and_migration_idempotency(self) -> None:
        """ON DELETE CASCADE cleans password_history rows and repeated init does not duplicate history or audits."""
        _create_isolated_v1_database(self.db_path, seed_sample_data=True)
        AuthService(db_path=self.db_path, restrict_dir_permissions=False)
        # Re-initialize repeatedly
        AuthService(db_path=self.db_path, restrict_dir_permissions=False)
        AuthService(db_path=self.db_path, restrict_dir_permissions=False)

        conn = self._connect_ro()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_migrations;").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM password_history;").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM auth_audit_log WHERE event_type = 'AUTH_SCHEMA_MIGRATED';").fetchone()[0],
                1,
            )

            # Verify ON DELETE CASCADE removes child password_history entries
            conn.execute("DELETE FROM users WHERE user_id = 2;")
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM password_history WHERE user_id = 2;").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM password_history WHERE user_id = 1;").fetchone()[0], 1)
        finally:
            conn.close()

    def test_04_missing_or_malformed_baseline_and_partial_v2_rejected(self) -> None:
        """Missing tables, missing columns, bad FKs, missing indexes, and partial v2 objects fail closed."""
        # 1. Missing baseline table (4 of 5 tables)
        _create_isolated_v1_database(self.db_path, seed_sample_data=False)
        with contextlib.closing(self._connect_ro()) as conn:
            conn.execute("DROP TABLE bootstrap_tokens;")
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=self.db_path, restrict_dir_permissions=False)

        # 2. Missing baseline column in users
        db2 = Path(self.temp_dir.name) / "missing_col.db"
        with contextlib.closing(sqlite3.connect(str(db2))) as conn:
            conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE);")
            conn.execute("CREATE TABLE sessions (session_id_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT);")
            conn.execute("CREATE TABLE login_attempts (attempt_key TEXT PRIMARY KEY, failed_count INTEGER NOT NULL, first_failed_at TEXT, last_failed_at TEXT, locked_until TEXT);")
            conn.execute("CREATE TABLE auth_audit_log (event_id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL, event_type TEXT NOT NULL, actor_username TEXT, target_username TEXT, outcome TEXT NOT NULL, detail TEXT NOT NULL);")
            conn.execute("CREATE TABLE bootstrap_tokens (token_id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL, created_at TEXT NOT NULL, consumed_at TEXT, consumed_by TEXT);")
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=db2, restrict_dir_permissions=False)

        # 3. Partial v2 (password_history already exists without schema_migrations)
        db3 = Path(self.temp_dir.name) / "partial_v2_no_meta.db"
        _create_isolated_v1_database(db3, seed_sample_data=False)
        with contextlib.closing(sqlite3.connect(str(db3))) as conn:
            conn.execute(
                "CREATE TABLE password_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL);"
            )
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=db3, restrict_dir_permissions=False)

        # 4. Partial v2 (must_change_password already added without schema_migrations)
        db4 = Path(self.temp_dir.name) / "partial_v2_col.db"
        _create_isolated_v1_database(db4, seed_sample_data=False)
        with contextlib.closing(sqlite3.connect(str(db4))) as conn:
            conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0;")
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=db4, restrict_dir_permissions=False)

        # 5. Missing baseline index
        db5 = Path(self.temp_dir.name) / "missing_idx.db"
        _create_isolated_v1_database(db5, seed_sample_data=False)
        with contextlib.closing(sqlite3.connect(str(db5))) as conn:
            conn.execute("DROP INDEX idx_audit_occurred;")
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=db5, restrict_dir_permissions=False)

    def test_05_schema_migrations_metadata_validation_and_physical_mismatch_rejected(self) -> None:
        """Malformed metadata, invalid storage classes, gaps, duplicates, future versions, and physical mismatches fail closed."""
        def make_v1_with_meta(name: str, meta_sql: str, rows_sql: tuple[str, ...]) -> Path:
            p = Path(self.temp_dir.name) / f"{name}.db"
            _create_isolated_v1_database(p, seed_sample_data=False)
            with contextlib.closing(sqlite3.connect(str(p))) as conn:
                conn.execute(meta_sql)
                for stmt in rows_sql:
                    conn.execute(stmt)
                conn.commit()
            return p

        # 1. Missing primary key / duplicate version possible
        p_nopk = make_v1_with_meta(
            "meta_nopk",
            "CREATE TABLE schema_migrations (version INTEGER NOT NULL, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z', 'v1');",),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_nopk, restrict_dir_permissions=False)

        # 2. Missing NOT NULL on applied_at
        p_null = make_v1_with_meta(
            "meta_nonotnull",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z', 'v1');",),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_null, restrict_dir_permissions=False)

        # 3. Wrong declared type on version (TEXT instead of INTEGER) + invalid storage class
        p_badtype = make_v1_with_meta(
            "meta_badtype",
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES ('1', '2026-01-01T00:00:00Z', 'v1');",),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_badtype, restrict_dir_permissions=False)

        # 4. Invalid SQLite runtime storage class inside INTEGER/TEXT columns (BLOB / REAL)
        p_badstorage = make_v1_with_meta(
            "meta_badstorage",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES (1, x'deadbeef', 'v1');",),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_badstorage, restrict_dir_permissions=False)

        # 5. Non-contiguous versions (missing 1, or starting at 2)
        p_start2 = make_v1_with_meta(
            "meta_start2",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES (2, '2026-01-01T00:00:00Z', 'v2');",),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_start2, restrict_dir_permissions=False)

        # 6. Empty schema_migrations
        p_empty = make_v1_with_meta(
            "meta_empty",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            (),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_empty, restrict_dir_permissions=False)

        # 7. Unsupported future version (version 3)
        p_future = make_v1_with_meta(
            "meta_future",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            (
                "INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z', 'v1');",
                "INSERT INTO schema_migrations VALUES (2, '2026-01-02T00:00:00Z', 'v2');",
                "INSERT INTO schema_migrations VALUES (3, '2026-01-03T00:00:00Z', 'future');",
            ),
        )
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_future, restrict_dir_permissions=False)

        # 8. Physical mismatch: schema_migrations says v2, but password_history is missing
        p_mismatch = Path(self.temp_dir.name) / "meta_v2_missing_hist.db"
        AuthService(db_path=p_mismatch, restrict_dir_permissions=False)
        with contextlib.closing(sqlite3.connect(str(p_mismatch))) as conn:
            conn.execute("DROP TABLE password_history;")
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_mismatch, restrict_dir_permissions=False)

        # 9. Physical mismatch: schema_migrations says v1, but partial v2 password_history exists
        p_v1_partial = make_v1_with_meta(
            "meta_v1_partial_v2",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL);",
            ("INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z', 'v1');",),
        )
        with contextlib.closing(sqlite3.connect(str(p_v1_partial))) as conn:
            conn.execute(
                "CREATE TABLE password_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL);"
            )
            conn.commit()
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_v1_partial, restrict_dir_permissions=False)

        # 10. Corrupt non-SQLite database file fails closed
        p_corrupt = Path(self.temp_dir.name) / "corrupt.db"
        p_corrupt.write_bytes(b"NOT A VALID SQLITE FILE")
        with self.assertRaises(StorageSecurityError):
            AuthService(db_path=p_corrupt, restrict_dir_permissions=False)

    def test_06_induced_migration_failure_rolls_back_atomically_and_preserves_legacy_data(self) -> None:
        """Mid-migration failure rolls back DDL + backfill cleanly, preserving v1 data, and allows clean retry."""
        seeded = _create_isolated_v1_database(self.db_path, seed_sample_data=True)

        with patch.object(
            AuthService,
            "_record_schema_migrated_audit",
            side_effect=RuntimeError("simulated crash during migration audit"),
        ):
            with self.assertRaises(RuntimeError):
                AuthService(db_path=self.db_path, restrict_dir_permissions=False)

        # Verify SQLite rolled back schema_migrations, password_history, and must_change_password completely
        conn = self._connect_ro()
        try:
            tables = {
                str(r["name"])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
                ).fetchall()
            }
            self.assertEqual(
                tables,
                {"users", "sessions", "login_attempts", "auth_audit_log", "bootstrap_tokens"},
            )
            user_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(users);").fetchall()}
            self.assertNotIn("must_change_password", user_cols)

            # Verify pre-existing v1 users, password hashes, sessions, attempts, bootstrap tokens untouched
            users = conn.execute("SELECT username, password_hash, is_active FROM users ORDER BY user_id;").fetchall()
            self.assertEqual(
                [(str(u["username"]), str(u["password_hash"]), int(u["is_active"])) for u in users],
                [
                    ("legacy.admin", seeded["admin_hash"], 1),
                    ("legacy.user", seeded["user_hash"], 0),
                ],
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions;").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM login_attempts;").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bootstrap_tokens;").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0], 1)
        finally:
            conn.close()

        # Subsequent clean initialization retries and succeeds atomically without duplicate-column errors
        svc = AuthService(db_path=self.db_path, restrict_dir_permissions=False)
        login_res = svc.authenticate("legacy.admin", ADMIN_PW)
        self.assertEqual(login_res.user.username, "legacy.admin")
        self.assertFalse(login_res.user.must_change_password)
        svc.close()


class TestPasswordHistoryAndBoundedKDF(unittest.TestCase):
    """Focused WP-B2.1 tests for password history, scrypt allowlist, and BoundedKDFExecutor."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "auth_b2_1.db"
        self.services: list[AuthService] = []

    def tearDown(self) -> None:
        for svc in self.services:
            svc.close(wait=True)
        self.temp_dir.cleanup()

    def _new_service(self, **kwargs) -> AuthService:
        svc = AuthService(db_path=self.db_path, restrict_dir_permissions=False, **kwargs)
        self.services.append(svc)
        return svc

    def _connect_ro(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def test_01_password_reuse_rejection_retention_and_eviction_by_history_id(self) -> None:
        """Reuse within last 6 retained passwords fails; after 6 distinct updates oldest is evicted and allowed."""
        svc = self._new_service()
        admin = svc.create_initial_admin("root.admin", ADMIN_PW, ADMIN_PW)
        admin_login = svc.authenticate("root.admin", ADMIN_PW)
        operator = svc.create_user(
            admin_login.session_token,
            username="operator.hist",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )

        # Initial creation seeds 1 history entry; reusing initial password fails
        with self.assertRaises(PasswordPolicyError):
            svc._update_password_with_history_check(
                user_id=operator.user_id,
                new_password=USER_PW,
            )

        # Rotate through 5 distinct passwords (total 6 in retained history: initial + pw1..pw5)
        passwords = [f"Rotate#Pass!{i:02d}_Strong" for i in range(1, 7)]
        for pw in passwords[:5]:
            svc._update_password_with_history_check(
                user_id=operator.user_id,
                new_password=pw,
            )

        conn = self._connect_ro()
        try:
            hist_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM password_history WHERE user_id = ?;",
                    (operator.user_id,),
                ).fetchone()["cnt"]
            )
            self.assertEqual(hist_count, PASSWORD_HISTORY_RETENTION)
        finally:
            conn.close()

        # Reusing initial USER_PW or any of pw1..pw5 fails while retained in last 6
        for blocked_pw in [USER_PW, *passwords[:5]]:
            with self.assertRaises(PasswordPolicyError):
                svc._update_password_with_history_check(
                    user_id=operator.user_id,
                    new_password=blocked_pw,
                )

        # Applying 6th update (pw6) pushes total updates past 6, evicting initial USER_PW
        svc._update_password_with_history_check(
            user_id=operator.user_id,
            new_password=passwords[5],
        )

        conn = self._connect_ro()
        try:
            rows = conn.execute(
                "SELECT history_id FROM password_history WHERE user_id = ? ORDER BY history_id DESC;",
                (operator.user_id,),
            ).fetchall()
            self.assertEqual(len(rows), PASSWORD_HISTORY_RETENTION)
        finally:
            conn.close()

        # Reusing pw1..pw6 is still blocked, while evicted initial USER_PW now succeeds
        with self.assertRaises(PasswordPolicyError):
            svc._update_password_with_history_check(
                user_id=operator.user_id,
                new_password=passwords[0],
            )
        updated = svc._update_password_with_history_check(
            user_id=operator.user_id,
            new_password=USER_PW,
        )
        self.assertEqual(updated.username, "operator.hist")
        # Latest password authenticates; stale password fails
        auth_ok = svc.authenticate("operator.hist", USER_PW)
        self.assertEqual(auth_ok.user.user_id, operator.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("operator.hist", passwords[5])

    def test_02_legacy_blank_created_at_history_compatibility(self) -> None:
        """Legacy v1 migration with blank password_updated_at works using history_id DESC without timestamp parsing."""
        v1_created = _create_isolated_v1_database(
            self.db_path,
            seed_sample_data=True,
        )
        conn_blank = sqlite3.connect(str(self.db_path))
        try:
            conn_blank.execute(
                "UPDATE users SET password_updated_at = '' WHERE username = 'legacy.admin';"
            )
            conn_blank.commit()
        finally:
            conn_blank.close()
        svc = self._new_service()

        conn = self._connect_ro()
        try:
            user_row = conn.execute(
                "SELECT user_id FROM users WHERE username = 'legacy.admin';"
            ).fetchone()
            uid = int(user_row["user_id"])
            hist_rows = conn.execute(
                "SELECT history_id, created_at FROM password_history WHERE user_id = ?;",
                (uid,),
            ).fetchall()
            self.assertEqual(len(hist_rows), 1)
            self.assertEqual(str(hist_rows[0]["created_at"]), "")
        finally:
            conn.close()

        # Current password with blank created_at still prevents reuse
        with self.assertRaises(PasswordPolicyError):
            svc._update_password_with_history_check(user_id=uid, new_password=ADMIN_PW)

        # Updating 6 times prunes strictly by history_id DESC even with mixed blank/valid created_at
        new_pws = [f"LegacyBlank#{i:02d}!Strong" for i in range(1, 7)]
        for pw in new_pws[:5]:
            svc._update_password_with_history_check(user_id=uid, new_password=pw)
        with self.assertRaises(PasswordPolicyError):
            svc._update_password_with_history_check(user_id=uid, new_password=ADMIN_PW)

        svc._update_password_with_history_check(user_id=uid, new_password=new_pws[5])
        # Oldest blank-timestamp row has now been evicted; reuse succeeds cleanly
        svc._update_password_with_history_check(user_id=uid, new_password=ADMIN_PW)
        self.assertEqual(svc.authenticate("legacy.admin", ADMIN_PW).user.user_id, uid)
        _ = v1_created

    def test_03_scrypt_allowlist_acceptance_and_pre_openssl_rejection(self) -> None:
        """Allowlisted (16384/32768/65536, 8, 1) verify correctly; disallowed tuples fail before OpenSSL."""
        self.assertEqual((SCRYPT_N, SCRYPT_R, SCRYPT_P), (16384, 8, 1))
        self.assertEqual(
            ALLOWED_VERIFY_SCRYPT_PARAMS,
            frozenset({(16384, 8, 1), (32768, 8, 1), (65536, 8, 1)}),
        )

        # Active hash creation stays N=16384 with unique salts
        h1 = hash_password(USER_PW)
        h2 = hash_password(USER_PW)
        self.assertNotEqual(h1, h2)
        self.assertTrue(h1.startswith("scrypt$16384$8$1$"))
        self.assertTrue(verify_password(USER_PW, h1))

        # Allowlisted N=32768 and N=65536 verify successfully (N=65536 uses SCRYPT_VERIFY_MAXMEM)
        for n_val in (32768, 65536):
            salt = secrets.token_bytes(16)
            dk = hashlib.scrypt(
                USER_PW.encode("utf-8"),
                salt=salt,
                n=n_val,
                r=8,
                p=1,
                maxmem=SCRYPT_VERIFY_MAXMEM,
                dklen=SCRYPT_DKLEN,
            )
            encoded = (
                f"scrypt${n_val}$8$1$"
                f"{base64.b64encode(salt).decode('ascii')}$"
                f"{base64.b64encode(dk).decode('ascii')}"
            )
            self.assertTrue(verify_password(USER_PW, encoded))
            self.assertFalse(verify_password("Wrong#Pass!2026Strong", encoded))

        # Disallowed parameter tuples, short/long salts, bad dklen MUST fail before calling OpenSSL
        salt_16 = base64.b64encode(b"S" * 16).decode("ascii")
        dk_64 = base64.b64encode(b"D" * SCRYPT_DKLEN).decode("ascii")
        rejected_hashes = [
            f"scrypt$1024$8$1${salt_16}${dk_64}",       # Too weak N
            f"scrypt$131072$8$1${salt_16}${dk_64}",     # Disallowed excessive N
            f"scrypt$16384$16$1${salt_16}${dk_64}",     # Disallowed r
            f"scrypt$16384$8$2${salt_16}${dk_64}",      # Disallowed p
            f"scrypt$16384$8$1${base64.b64encode(b'short').decode('ascii')}${dk_64}",
            f"scrypt$16384$8$1${base64.b64encode(b'x' * 65).decode('ascii')}${dk_64}",
            f"scrypt$16384$8$1${salt_16}${base64.b64encode(b'shortdk').decode('ascii')}",
            "bcrypt$12$invalid$format",
        ]
        with patch("src.auth._derive_scrypt") as derive_spy:
            for bad_hash in rejected_hashes:
                self.assertFalse(verify_password(USER_PW, bad_hash))
            self.assertEqual(derive_spy.call_count, 0)

    def test_04_bounded_kdf_saturation_nonblocking_rejection_and_exact_once_release(self) -> None:
        """BoundedKDFExecutor caps workers=3, queue=1, max_admitted=4, rejects 5th immediately, and releases once."""
        executor = BoundedKDFExecutor(max_workers=3, queue_capacity=1, default_wait_timeout_seconds=5.0)
        try:
            running_barrier = threading.Barrier(3, timeout=5.0)
            release_workers = threading.Event()
            worker_finished = threading.Event()
            fourth_started = threading.Event()

            def _blocking_job(idx: int):
                def _inner(_cancel_event: threading.Event) -> int:
                    if idx < 3:
                        running_barrier.wait()
                        release_workers.wait(timeout=5.0)
                    else:
                        fourth_started.set()
                        worker_finished.wait(timeout=5.0)
                    return idx
                return _inner

            futures = [executor.submit(_blocking_job(i))[0] for i in range(4)]
            # Wait for 3 running workers to hit barrier and 4th to sit in queue
            deadline = time.monotonic() + 2.0
            while executor.stats()["running"] < 3 and time.monotonic() < deadline:
                time.sleep(0.01)

            snap = executor.stats()
            self.assertEqual(snap["admitted"], 4)
            self.assertEqual(snap["running"], 3)
            self.assertEqual(snap["queued"], 1)
            self.assertLessEqual(snap["peak_running"], 3)

            # 5th and 6th submissions MUST reject immediately without blocking
            t0 = time.perf_counter()
            with self.assertRaises(RateLimitError):
                executor.submit(_blocking_job(99))
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.25)

            release_workers.set()
            worker_finished.set()
            results = [f.result(timeout=5.0) for f in futures]
            self.assertEqual(results, [0, 1, 2, 3])
            self.assertTrue(fourth_started.is_set())

            final_snap = executor.stats()
            self.assertEqual(final_snap["admitted"], 0)
            self.assertEqual(final_snap["running"], 0)
            self.assertEqual(final_snap["total_submitted"], 4)
            self.assertEqual(final_snap["total_released"], 4)
            self.assertEqual(final_snap["total_rejected"], 1)
            self.assertEqual(final_snap["total_completed"], 4)

            # Exception path also releases slot exactly once
            def _raising_job(_ev: threading.Event) -> None:
                raise ValueError("simulated kdf failure")

            with self.assertRaises(ValueError):
                executor.run(_raising_job)
            err_snap = executor.stats()
            self.assertEqual(err_snap["admitted"], 0)
            self.assertEqual(err_snap["running"], 0)
            self.assertEqual(err_snap["total_submitted"], err_snap["total_released"])

            # Queued item cancelled via timeout never executes and releases slot once
            q_barrier = threading.Barrier(3, timeout=5.0)
            q_release = threading.Event()
            queued_executed = threading.Event()

            def _worker_hold(idx: int):
                def _inner(_ev: threading.Event) -> None:
                    if idx < 3:
                        q_barrier.wait()
                    q_release.wait(timeout=5.0)
                return _inner

            hold_futs = [executor.submit(_worker_hold(i))[0] for i in range(3)]
            deadline = time.monotonic() + 2.0
            while executor.stats()["running"] < 3 and time.monotonic() < deadline:
                time.sleep(0.01)

            with self.assertRaises(TimeoutError):
                executor.run(lambda _ev: queued_executed.set(), timeout_seconds=0.05)

            q_release.set()
            for f in hold_futs:
                f.result(timeout=5.0)
            self.assertFalse(queued_executed.is_set())
            q_snap = executor.stats()
            self.assertEqual(q_snap["admitted"], 0)
            self.assertEqual(q_snap["total_submitted"], q_snap["total_released"])
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

    def test_05_timeout_cancellation_and_prevention_of_late_database_commits(self) -> None:
        """Timed-out/cancelled password updates set cancel_event, avoid late commits, and preserve prior credentials."""
        svc = self._new_service(kdf_wait_timeout_seconds=5.0)
        admin = svc.create_initial_admin("timeout.admin", ADMIN_PW, ADMIN_PW)
        entered_hash = threading.Event()
        unblock_hash = threading.Event()
        seen_cancel_events: list[threading.Event] = []

        orig_hash_password = hash_password

        def _slow_hash_password(pw: str) -> str:
            entered_hash.set()
            unblock_hash.wait(timeout=5.0)
            return orig_hash_password(pw)

        with patch("src.auth.hash_password", side_effect=_slow_hash_password):
            with self.assertRaises(TimeoutError):
                svc._update_password_with_history_check(
                    user_id=admin.user_id,
                    new_password=NEW_USER_PW,
                    timeout_seconds=0.35,
                )

        # Allow stalled worker to resume AFTER timeout fired
        self.assertTrue(entered_hash.is_set())
        unblock_hash.set()

        # Wait briefly for worker thread to exit cleanly and release capacity
        deadline = time.monotonic() + 2.0
        while svc.kdf_stats()["admitted"] > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        snap = svc.kdf_stats()
        self.assertEqual(snap["admitted"], 0)
        self.assertEqual(snap["total_submitted"], snap["total_released"])

        # Old password must still authenticate; timed-out NEW_USER_PW must NOT have committed
        self.assertEqual(svc.authenticate("timeout.admin", ADMIN_PW).user.user_id, admin.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("timeout.admin", NEW_USER_PW)

        # Even invoking commit helper directly with an already-set cancel_event MUST fail closed and roll back
        cancelled_ev = threading.Event()
        cancelled_ev.set()
        seen_cancel_events.append(cancelled_ev)
        conn = self._connect_ro()
        try:
            current_hash = str(
                conn.execute(
                    "SELECT password_hash FROM users WHERE user_id = ?;",
                    (admin.user_id,),
                ).fetchone()["password_hash"]
            )
            hist_before = [
                (int(r["history_id"]), str(r["password_hash"]))
                for r in conn.execute(
                    "SELECT history_id, password_hash FROM password_history WHERE user_id = ? ORDER BY history_id;",
                    (admin.user_id,),
                ).fetchall()
            ]
            audit_count_before = int(
                conn.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0]
            )
        finally:
            conn.close()

        late_hash = orig_hash_password(NEW_USER_PW)
        with self.assertRaises(TimeoutError):
            svc._commit_checked_password_update(
                user_id=admin.user_id,
                new_password_hash=late_hash,
                expected_current_hash=current_hash,
                cancel_event=cancelled_ev,
            )

        # B-1 boundary reproduction (Test A): pause worker AFTER transaction work (including _record_audit)
        # and BEFORE atomic IN_FLIGHT -> COMMITTING transition, then trigger timeout & shutdown paths.
        paused_before_commit = threading.Event()
        release_before_commit = threading.Event()
        coord_a = PasswordUpdateCoordinator()
        orig_record_audit = svc._record_audit
        worker_a_errors: list[Exception] = []

        def _pause_on_update_audit(conn_arg, **kwargs):
            orig_record_audit(conn_arg, **kwargs)
            if kwargs.get("event_type") == "PASSWORD_HISTORY_UPDATED":
                paused_before_commit.set()
                release_before_commit.wait(timeout=5.0)

        def _worker_a():
            with patch.object(svc, "_record_audit", side_effect=_pause_on_update_audit):
                try:
                    svc._commit_checked_password_update(
                        user_id=admin.user_id,
                        new_password_hash=late_hash,
                        expected_current_hash=current_hash,
                        coordinator=coord_a,
                    )
                except Exception as exc:
                    worker_a_errors.append(exc)

        t_a = threading.Thread(target=_worker_a)
        t_a.start()
        self.assertTrue(paused_before_commit.wait(timeout=5.0))
        self.assertIs(coord_a.state, PasswordUpdateOpState.IN_FLIGHT)
        self.assertTrue(coord_a.request_timeout())
        self.assertIs(coord_a.state, PasswordUpdateOpState.TIMED_OUT)
        release_before_commit.set()
        t_a.join(timeout=5.0)

        self.assertEqual(len(worker_a_errors), 1)
        self.assertIsInstance(worker_a_errors[0], TimeoutError)
        self.assertIs(coord_a.state, PasswordUpdateOpState.TIMED_OUT)

        # Also verify AuthService.close() shutdown cancels in-flight Phase 3 updates safely before COMMITTING
        svc_sd = self._new_service(kdf_wait_timeout_seconds=5.0)
        paused_sd = threading.Event()
        release_sd = threading.Event()
        coord_sd = PasswordUpdateCoordinator()
        sd_errors: list[Exception] = []
        orig_sd_audit = svc_sd._record_audit

        def _pause_sd_audit(conn_arg, **kwargs):
            orig_sd_audit(conn_arg, **kwargs)
            if kwargs.get("event_type") == "PASSWORD_HISTORY_UPDATED":
                paused_sd.set()
                release_sd.wait(timeout=5.0)

        def _worker_sd():
            with patch.object(svc_sd, "_record_audit", side_effect=_pause_sd_audit):
                try:
                    svc_sd._commit_checked_password_update(
                        user_id=admin.user_id,
                        new_password_hash=late_hash,
                        expected_current_hash=current_hash,
                        coordinator=coord_sd,
                    )
                except Exception as exc:
                    sd_errors.append(exc)

        t_sd = threading.Thread(target=_worker_sd)
        t_sd.start()
        self.assertTrue(paused_sd.wait(timeout=5.0))
        svc_sd.close(wait=False)
        self.assertIs(coord_sd.state, PasswordUpdateOpState.CANCELLED)
        release_sd.set()
        t_sd.join(timeout=5.0)
        self.assertEqual(len(sd_errors), 1)
        self.assertIsInstance(sd_errors[0], TimeoutError)

        conn = self._connect_ro()
        try:
            hist_after = [
                (int(r["history_id"]), str(r["password_hash"]))
                for r in conn.execute(
                    "SELECT history_id, password_hash FROM password_history WHERE user_id = ? ORDER BY history_id;",
                    (admin.user_id,),
                ).fetchall()
            ]
            audit_count_after = int(
                conn.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0]
            )
            self.assertEqual(hist_after, hist_before)
            self.assertEqual(audit_count_after, audit_count_before)
        finally:
            conn.close()

        # verify_password_not_reused also aborts when cancel_event is signalled
        with self.assertRaises(TimeoutError):
            verify_password_not_reused(
                NEW_USER_PW,
                history_hashes=[current_hash],
                cancel_event=cancelled_ev,
            )
        self.assertEqual(svc.authenticate("timeout.admin", ADMIN_PW).user.user_id, admin.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("timeout.admin", NEW_USER_PW)

    def test_06_concurrent_kdf_burst_non_starvation_optimistic_concurrency_and_clean_shutdown(self) -> None:
        """8 concurrent KDF tasks saturate cleanly without starving validate_session/logout; concurrent updates stay consistent."""
        svc = self._new_service(kdf_max_workers=3, kdf_queue_capacity=1, kdf_wait_timeout_seconds=5.0)
        admin = svc.create_initial_admin("burst.admin", ADMIN_PW, ADMIN_PW)
        login_res = svc.authenticate("burst.admin", ADMIN_PW)
        session_token = login_res.session_token

        workers_ready = threading.Barrier(3, timeout=5.0)
        release_kdf = threading.Event()

        def _held_kdf(idx: int):
            def _fn(cancel_event: threading.Event) -> int:
                if idx < 3:
                    workers_ready.wait()
                    release_kdf.wait(timeout=5.0)
                else:
                    if not cancel_event.is_set():
                        release_kdf.wait(timeout=5.0)
                return idx
            return _fn

        # Saturate 3 running + 1 queued directly on service executor, then fire 4 more simultaneously
        burst_threads: list[threading.Thread] = []
        burst_outcomes: list[str] = []
        outcome_lock = threading.Lock()

        def _submit_one(idx: int) -> None:
            try:
                svc._kdf_executor.run(_held_kdf(idx), timeout_seconds=5.0)
                res = "ok"
            except RateLimitError:
                res = "rate_limited"
            except Exception as exc:
                res = f"err:{type(exc).__name__}"
            with outcome_lock:
                burst_outcomes.append(res)

        for i in range(4):
            t = threading.Thread(target=_submit_one, args=(i,))
            t.start()
            burst_threads.append(t)

        deadline = time.monotonic() + 2.0
        while svc.kdf_stats()["admitted"] < 4 and time.monotonic() < deadline:
            time.sleep(0.01)

        # Fire 4 extra simultaneous requests while pool is saturated
        for i in range(4, 8):
            t = threading.Thread(target=_submit_one, args=(i,))
            t.start()
            burst_threads.append(t)

        deadline = time.monotonic() + 2.0
        while True:
            with outcome_lock:
                done_so_far = len(burst_outcomes)
            if done_so_far >= 4 or time.monotonic() >= deadline:
                break
            time.sleep(0.01)

        # Non-KDF endpoints (validate_session and a secondary user's logout) MUST stay responsive < 150 ms
        u2 = svc.create_user(
            session_token,
            username="burst.user2",
            password=USER_PW,
            confirm_password=USER_PW,
            role=UserRole.USER,
        )
        # Log in second user BEFORE testing validate_session & logout during saturation
        release_kdf.set()
        for t in burst_threads:
            t.join(timeout=5.0)

        # Reset and hold pool again to measure validate_session & logout during full KDF saturation
        release_kdf2 = threading.Event()
        barrier2 = threading.Barrier(3, timeout=5.0)
        u2_login_token = "pre-sat-login"
        del u2_login_token
        u2_session = svc.authenticate("burst.user2", USER_PW)

        def _held_kdf2(idx: int):
            def _fn(_ev: threading.Event) -> int:
                if idx < 3:
                    barrier2.wait()
                release_kdf2.wait(timeout=5.0)
                return idx
            return _fn

        sat_threads = [threading.Thread(target=lambda idx=i: svc._kdf_executor.run(_held_kdf2(idx), timeout_seconds=5.0)) for i in range(4)]
        for t in sat_threads:
            t.start()
        deadline = time.monotonic() + 2.0
        while svc.kdf_stats()["running"] < 3 and time.monotonic() < deadline:
            time.sleep(0.01)

        # Excess request is rejected cleanly, and existing caller session stays intact
        with self.assertRaises(RateLimitError):
            svc._kdf_executor.run(_held_kdf2(99), timeout_seconds=0.5)

        t_val = time.perf_counter()
        validated = svc.validate_session(session_token)
        val_elapsed = time.perf_counter() - t_val
        self.assertEqual(validated.username, "burst.admin")
        self.assertLess(val_elapsed, 0.2)

        t_out = time.perf_counter()
        svc.logout(u2_session.session_token)
        out_elapsed = time.perf_counter() - t_out
        self.assertLess(out_elapsed, 0.2)

        release_kdf2.set()
        for t in sat_threads:
            t.join(timeout=5.0)

        # Optimistic concurrency: two concurrent commits targeting same expected_current_hash; only one succeeds
        conn = self._connect_ro()
        try:
            u2_hash = str(
                conn.execute("SELECT password_hash FROM users WHERE user_id = ?;", (u2.user_id,)).fetchone()["password_hash"]
            )
        finally:
            conn.close()

        ev_ok1 = threading.Event()
        ev_ok2 = threading.Event()
        h_a = hash_password("Concurrent#A!2026Strong")
        h_b = hash_password("Concurrent#B!2026Strong")
        conc_results: list[str] = []
        conc_barrier = threading.Barrier(2, timeout=5.0)

        def _race_commit(h_new: str, ev: threading.Event) -> None:
            conc_barrier.wait()
            try:
                svc._commit_checked_password_update(
                    user_id=u2.user_id,
                    new_password_hash=h_new,
                    expected_current_hash=u2_hash,
                    cancel_event=ev,
                )
                with outcome_lock:
                    conc_results.append("committed")
            except AuthenticationError:
                with outcome_lock:
                    conc_results.append("conflict")

        r1 = threading.Thread(target=_race_commit, args=(h_a, ev_ok1))
        r2 = threading.Thread(target=_race_commit, args=(h_b, ev_ok2))
        r1.start()
        r2.start()
        r1.join(timeout=5.0)
        r2.join(timeout=5.0)
        self.assertEqual(sorted(conc_results), ["committed", "conflict"])

        # Shutdown drains cleanly, releases all slots, and fails closed afterwards
        snap_final = svc.kdf_stats()
        self.assertEqual(snap_final["admitted"], 0)
        self.assertEqual(snap_final["running"], 0)
        self.assertEqual(snap_final["total_submitted"], snap_final["total_released"])
        self.assertGreaterEqual(burst_outcomes.count("rate_limited"), 4)
        self.assertLessEqual(snap_final["peak_running"], 3)
        self.assertEqual(snap_final["peak_admitted"], 4)

        svc.close(wait=True)
        kdf_threads_after_close = [
            th for th in threading.enumerate() if th.name.startswith("se_ai_vsm_kdf")
        ]
        self.assertEqual(kdf_threads_after_close, [])
        with self.assertRaises(AuthServiceUnavailableError):
            svc._kdf_executor.run(lambda _ev: None)

    def test_07_commit_wins_before_timeout_and_prevents_contradictory_timeout(self) -> None:
        """Test B: once worker transitions atomically to COMMITTING, late timeout/cancel fails and commit succeeds."""
        svc = self._new_service(kdf_wait_timeout_seconds=5.0)
        admin = svc.create_initial_admin("commit.admin", ADMIN_PW, ADMIN_PW)
        conn_ro = self._connect_ro()
        try:
            orig_hash = str(
                conn_ro.execute(
                    "SELECT password_hash FROM users WHERE user_id = ?;",
                    (admin.user_id,),
                ).fetchone()["password_hash"]
            )
        finally:
            conn_ro.close()

        coord = PasswordUpdateCoordinator()
        entered_committing = threading.Event()
        release_commit = threading.Event()
        worker_results: list[object] = []
        orig_connect = svc._connect

        class _HookedCommitConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def execute(self, sql: str, *args, **kwargs):
                if sql.strip().upper() == "COMMIT;":
                    entered_committing.set()
                    release_commit.wait(timeout=5.0)
                return self._inner.execute(sql, *args, **kwargs)

        new_hash = hash_password(NEW_USER_PW)

        def _worker():
            with patch.object(
                svc,
                "_connect",
                side_effect=lambda **kw: _HookedCommitConn(orig_connect(**kw)),
            ):
                res = svc._commit_checked_password_update(
                    user_id=admin.user_id,
                    new_password_hash=new_hash,
                    expected_current_hash=orig_hash,
                    coordinator=coord,
                )
                worker_results.append(res)

        t = threading.Thread(target=_worker)
        t.start()
        self.assertTrue(entered_committing.wait(timeout=5.0))
        self.assertIs(coord.state, PasswordUpdateOpState.COMMITTING)

        # Concurrent timeout & cancel attempts after COMMITTING MUST return False and preserve state
        self.assertFalse(coord.request_timeout())
        self.assertFalse(coord.request_cancel())
        self.assertIs(coord.state, PasswordUpdateOpState.COMMITTING)

        release_commit.set()
        t.join(timeout=5.0)

        self.assertEqual(len(worker_results), 1)
        self.assertIs(coord.state, PasswordUpdateOpState.COMMITTED)
        self.assertEqual(worker_results[0].username, "commit.admin")
        self.assertEqual(svc.authenticate("commit.admin", NEW_USER_PW).user.user_id, admin.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("commit.admin", ADMIN_PW)

        conn_ro = self._connect_ro()
        try:
            hist_hashes = [
                str(r["password_hash"])
                for r in conn_ro.execute(
                    "SELECT password_hash FROM password_history WHERE user_id = ? ORDER BY history_id DESC;",
                    (admin.user_id,),
                ).fetchall()
            ]
            self.assertEqual(len(hist_hashes), 2)
            self.assertEqual(hist_hashes[0], new_hash)
            self.assertEqual(hist_hashes[1], orig_hash)
        finally:
            conn_ro.close()

    def test_08_sqlite_lock_acquisition_respects_remaining_deadline(self) -> None:
        """Test C: competing SQLite write lock causes deadline-bounded TimeoutError without late commit."""
        svc = self._new_service(kdf_wait_timeout_seconds=5.0)
        admin = svc.create_initial_admin("lock.admin", ADMIN_PW, ADMIN_PW)
        coord = PasswordUpdateCoordinator(deadline_monotonic=time.monotonic() + 0.35)

        blocker = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE;")
            t0 = time.perf_counter()
            with self.assertRaises(TimeoutError):
                svc._update_password_with_history_check(
                    user_id=admin.user_id,
                    new_password=NEW_USER_PW,
                    timeout_seconds=0.35,
                    coordinator=coord,
                )
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 2.0)
            self.assertIn(
                coord.state,
                (PasswordUpdateOpState.TIMED_OUT, PasswordUpdateOpState.CANCELLED),
            )
        finally:
            try:
                blocker.execute("ROLLBACK;")
            except Exception:
                pass
            blocker.close()

        # Verify original credentials and 1-entry history remained intact after lock timeout
        self.assertEqual(svc.authenticate("lock.admin", ADMIN_PW).user.user_id, admin.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("lock.admin", NEW_USER_PW)
        conn_ro = self._connect_ro()
        try:
            cnt = int(
                conn_ro.execute(
                    "SELECT COUNT(*) FROM password_history WHERE user_id = ?;",
                    (admin.user_id,),
                ).fetchone()[0]
            )
            self.assertEqual(cnt, 1)
        finally:
            conn_ro.close()

    def test_09_mid_transaction_failure_rolls_back_and_cleans_up(self) -> None:
        """Test D: exception after UPDATE users rolls back password, history, and audit log cleanly."""
        svc = self._new_service(kdf_wait_timeout_seconds=5.0)
        admin = svc.create_initial_admin("midfail.admin", ADMIN_PW, ADMIN_PW)
        coord = PasswordUpdateCoordinator(deadline_monotonic=time.monotonic() + 5.0)

        conn_ro = self._connect_ro()
        try:
            audit_before = int(
                conn_ro.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0]
            )
            hist_before = [
                str(r["password_hash"])
                for r in conn_ro.execute(
                    "SELECT password_hash FROM password_history WHERE user_id = ? ORDER BY history_id;",
                    (admin.user_id,),
                ).fetchall()
            ]
        finally:
            conn_ro.close()

        with patch.object(
            svc,
            "_record_password_history_and_prune",
            side_effect=RuntimeError("simulated mid-tx history write failure"),
        ):
            with self.assertRaises(RuntimeError):
                svc._update_password_with_history_check(
                    user_id=admin.user_id,
                    new_password=NEW_USER_PW,
                    coordinator=coord,
                )

        self.assertIs(coord.state, PasswordUpdateOpState.FAILED)

        conn_ro = self._connect_ro()
        try:
            audit_after = int(
                conn_ro.execute("SELECT COUNT(*) FROM auth_audit_log;").fetchone()[0]
            )
            hist_after = [
                str(r["password_hash"])
                for r in conn_ro.execute(
                    "SELECT password_hash FROM password_history WHERE user_id = ? ORDER BY history_id;",
                    (admin.user_id,),
                ).fetchall()
            ]
            self.assertEqual(audit_after, audit_before)
            self.assertEqual(hist_after, hist_before)
        finally:
            conn_ro.close()

        self.assertEqual(svc.authenticate("midfail.admin", ADMIN_PW).user.user_id, admin.user_id)
        with self.assertRaises(AuthenticationError):
            svc.authenticate("midfail.admin", NEW_USER_PW)

        # Connection and locks cleaned up cleanly: subsequent update succeeds normally
        svc._update_password_with_history_check(
            user_id=admin.user_id,
            new_password=NEW_USER_PW,
        )
        self.assertEqual(svc.authenticate("midfail.admin", NEW_USER_PW).user.user_id, admin.user_id)


class PortableStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enter_patch = patch("src.auth.get_default_auth_dir", return_value=self.root)
        self.enter_patch.start()
        self.addCleanup(self.enter_patch.stop)

    def test_exclusive_setup(self):
        def enroll(_):
            try:
                svc = AuthService.portable(create=True)
            except FileExistsError:
                return False
            try:
                svc.create_initial_admin("owner", "Strong#Test123", "Strong#Test123")
                if os.name != "nt":
                    self.assertEqual(svc.db_path.parent.stat().st_mode & 0o777, 0o700)
                return True
            finally:
                svc.close()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(enroll, range(2))), 1)
        self.assertFalse(enroll(0))
        with contextlib.closing(AuthService.portable()) as svc:
            self.assertTrue(svc.has_any_admin())

    def test_missing_and_corrupt(self):
        with self.assertRaises(StorageSecurityError):
            AuthService.portable()
        with contextlib.closing(AuthService.portable(create=True)) as svc:
            svc.db_path.unlink()
            with self.assertRaises(sqlite3.Error):
                svc.has_any_admin()
            self.assertFalse(svc.db_path.exists())
            svc.db_path.write_bytes(b"invalid database" * 10)
            svc.db_path.chmod(0o600)
            with self.assertRaises(StorageSecurityError):
                AuthService.portable()


if __name__ == "__main__":
    unittest.main()
