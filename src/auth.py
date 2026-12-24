"""Offline multi-user authentication and account management for SE-AI-VSM.

Provides a local SQLite authentication database stored outside the Git
repository, using Python standard-library ``hashlib.scrypt`` password hashing
with per-user random salts, constant-time hash comparison, atomic SQLite
write transactions for initial administrator provisioning and role invariants,
opaque SHA-256-hashed session tokens with idle and absolute expiration,
persistent rate-limited login protection, and non-secret audit logging.
"""

from __future__ import annotations

import base64
import concurrent.futures
import getpass
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TypeVar

from src.config import (
    DEFAULT_AUTH_SESSION_MAX_AGE_SECONDS,
    get_auth_db_path,
    get_default_auth_dir,
    get_auth_idle_timeout_seconds,
)

LOGGER = logging.getLogger("se_ai_vsm.auth")

# Password hashing parameters (stdlib hashlib.scrypt, memory-hard)
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
SCRYPT_VERIFY_MAXMEM = 128 * 1024 * 1024
ALLOWED_VERIFY_SCRYPT_PARAMS: frozenset[tuple[int, int, int]] = frozenset(
    {
        (16384, 8, 1),
        (32768, 8, 1),
        (65536, 8, 1),
    }
)
MIN_VERIFY_SALT_BYTES = 8
MAX_VERIFY_SALT_BYTES = 64
SCRYPT_DKLEN = 64
SALT_BYTES = 16

PASSWORD_HISTORY_RETENTION = 6
DEFAULT_KDF_WORKERS = 3
DEFAULT_KDF_QUEUE_CAPACITY = 1
DEFAULT_KDF_MAX_ADMITTED = DEFAULT_KDF_WORKERS + DEFAULT_KDF_QUEUE_CAPACITY
DEFAULT_KDF_WAIT_TIMEOUT_SECONDS = 3.5

_T = TypeVar("_T")

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")

GENERIC_LOGIN_FAILURE_MSG = "Invalid username or password."
GENERIC_RATE_LIMIT_MSG = (
    "Too many failed sign-in attempts. Please wait briefly before trying again."
)
GENERIC_KDF_BUSY_MSG = "Authentication service is busy. Please try again shortly."

AUTH_SCHEMA_LATEST_VERSION = 2

# Expected column specifications: (name, declared_type_upper, expected_notnull, expected_pk)
# expected_notnull is None for SQLite INTEGER/TEXT PRIMARY KEY where pragma notnull can be 0.
_ColumnSpec = tuple[str, str, Optional[int], int]

_V1_BASELINE_TABLE_SPECS: Dict[str, tuple[_ColumnSpec, ...]] = {
    "users": (
        ("user_id", "INTEGER", None, 1),
        ("username", "TEXT", 1, 0),
        ("role", "TEXT", 1, 0),
        ("password_hash", "TEXT", 1, 0),
        ("is_active", "INTEGER", 1, 0),
        ("created_at", "TEXT", 1, 0),
        ("created_by", "TEXT", 0, 0),
        ("updated_at", "TEXT", 1, 0),
        ("last_login_at", "TEXT", 0, 0),
        ("password_updated_at", "TEXT", 1, 0),
    ),
    "sessions": (
        ("session_id_hash", "TEXT", None, 1),
        ("user_id", "INTEGER", 1, 0),
        ("created_at", "TEXT", 1, 0),
        ("last_seen_at", "TEXT", 1, 0),
        ("expires_at", "TEXT", 1, 0),
        ("revoked_at", "TEXT", 0, 0),
    ),
    "login_attempts": (
        ("attempt_key", "TEXT", None, 1),
        ("failed_count", "INTEGER", 1, 0),
        ("first_failed_at", "TEXT", 0, 0),
        ("last_failed_at", "TEXT", 0, 0),
        ("locked_until", "TEXT", 0, 0),
    ),
    "auth_audit_log": (
        ("event_id", "INTEGER", None, 1),
        ("occurred_at", "TEXT", 1, 0),
        ("event_type", "TEXT", 1, 0),
        ("actor_username", "TEXT", 0, 0),
        ("target_username", "TEXT", 0, 0),
        ("outcome", "TEXT", 1, 0),
        ("detail", "TEXT", 1, 0),
    ),
    "bootstrap_tokens": (
        ("token_id", "INTEGER", None, 1),
        ("token_hash", "TEXT", 1, 0),
        ("created_at", "TEXT", 1, 0),
        ("consumed_at", "TEXT", 0, 0),
        ("consumed_by", "TEXT", 0, 0),
    ),
}

_SCHEMA_MIGRATIONS_SPECS: tuple[_ColumnSpec, ...] = (
    ("version", "INTEGER", None, 1),
    ("applied_at", "TEXT", 1, 0),
    ("description", "TEXT", 1, 0),
)

_V2_MUST_CHANGE_COLUMN_SPEC: _ColumnSpec = ("must_change_password", "INTEGER", 1, 0)

_V2_PASSWORD_HISTORY_SPECS: tuple[_ColumnSpec, ...] = (
    ("history_id", "INTEGER", None, 1),
    ("user_id", "INTEGER", 1, 0),
    ("password_hash", "TEXT", 1, 0),
    ("created_at", "TEXT", 1, 0),
)


class UserRole(str, Enum):
    """Application authorization roles."""

    ADMIN = "ADMIN"
    USER = "USER"

    @property
    def display_name(self) -> str:
        """Human-readable role label for UI display."""
        return "Administrator" if self is UserRole.ADMIN else "Standard User"


# ---------------------------------------------------------------------------
# Explicit Authentication & Authorization Exceptions (never embed secrets)
# ---------------------------------------------------------------------------

class AuthError(Exception):
    """Base error for offline authentication operations."""


class AuthenticationError(AuthError):
    """Raised when credentials or session validation fail."""


class RateLimitError(AuthError):
    """Raised when repeated failed login attempts trigger temporary cooldown."""


class PasswordPolicyError(AuthError):
    """Raised when a password fails strength or confirmation requirements."""


class UsernamePolicyError(AuthError):
    """Raised when a username fails formatting requirements."""


class InitialSetupError(AuthError):
    """Raised when initial administrator setup is invalid or already complete."""


class AuthorizationError(AuthError, PermissionError):
    """Raised when an authenticated user lacks privilege for an action."""


class LastAdminError(AuthError):
    """Raised when an operation would remove the last active administrator."""


class UserAlreadyExistsError(AuthError):
    """Raised when attempting to register a duplicate username."""


class UserNotFoundError(AuthError):
    """Raised when a requested user record does not exist."""


class BootstrapError(AuthError):
    """Raised when initial administrator bootstrap secret validation fails."""


class AuthServiceUnavailableError(AuthError):
    """Raised when the local authentication service Named Pipe is unreachable."""


class StorageSecurityError(AuthError):
    """Raised when authentication storage permissions or DACL verification fail."""


class PipeSecurityError(AuthError):
    """Raised when Named Pipe creation or kernel DACL verification fail."""


# ---------------------------------------------------------------------------
# Public Non-Secret Data Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UserRecord:
    """Sanitized user account representation (never contains password or hash)."""

    user_id: int
    username: str
    role: UserRole
    is_active: bool
    created_at: str
    created_by: Optional[str]
    updated_at: str
    last_login_at: Optional[str]
    password_updated_at: str
    must_change_password: bool = False


@dataclass(frozen=True)
class AuthenticatedSession:
    """Server-validated active user session."""

    user_id: int
    username: str
    role: UserRole
    created_at: str
    last_seen_at: str
    expires_at: str
    idle_timeout_seconds: int
    must_change_password: bool = False


@dataclass(frozen=True)
class LoginResult:
    """Result returned strictly upon successful credential verification."""

    user: UserRecord
    session_token: str
    session: AuthenticatedSession


@dataclass(frozen=True)
class AuthEvent:
    """Non-secret authentication audit log entry."""

    event_id: int
    occurred_at: str
    event_type: str
    actor_username: Optional[str]
    target_username: Optional[str]
    outcome: str
    detail: str


# ---------------------------------------------------------------------------
# Pure Validation, Hashing & Security Helpers
# ---------------------------------------------------------------------------

def _utc_now(now_fn: Optional[Callable[[], datetime]] = None) -> datetime:
    dt = now_fn() if now_fn is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_and_validate_username(username: Any) -> str:
    """Validate username rules and return canonical lowercase username."""
    if not isinstance(username, str):
        raise UsernamePolicyError("Username must be a valid text identifier.")
    cleaned = username.strip()
    if not USERNAME_PATTERN.match(cleaned):
        raise UsernamePolicyError(
            "Username must be 3-64 characters, start with a letter or digit, "
            "and use only letters, digits, '.', '_', or '-'."
        )
    return cleaned.lower()


def validate_password_strength(
    password: Any,
    *,
    username: Optional[str] = None,
    confirm_password: Optional[str] = None,
) -> None:
    """Validate offline password policy without echoing password material."""
    if not isinstance(password, str) or len(password) == 0:
        raise PasswordPolicyError("Password cannot be empty.")
    if confirm_password is not None:
        if not isinstance(confirm_password, str) or not hmac.compare_digest(
            password.encode("utf-8"), confirm_password.encode("utf-8")
        ):
            raise PasswordPolicyError("Password and confirmation do not match.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Password must not exceed {MAX_PASSWORD_LENGTH} characters."
        )
    if username and password.strip().lower() == username.strip().lower():
        raise PasswordPolicyError("Password must not be the same as the username.")

    has_upper = any(ch.isupper() for ch in password)
    has_lower = any(ch.islower() for ch in password)
    has_digit = any(ch.isdigit() for ch in password)
    has_symbol = any(not ch.isalnum() and not ch.isspace() for ch in password)

    if not (has_upper and has_lower and has_digit and has_symbol):
        raise PasswordPolicyError(
            "Password must include uppercase, lowercase, digit, and special symbol characters."
        )


def _derive_scrypt(
    password: str,
    salt: bytes,
    n: int,
    r: int,
    p: int,
    *,
    maxmem: int = SCRYPT_MAXMEM,
) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=maxmem,
        dklen=SCRYPT_DKLEN,
    )


def _parse_and_validate_scrypt_hash(
    stored_hash: str,
) -> Optional[tuple[int, int, int, bytes, bytes]]:
    """Parse and validate a stored scrypt hash against the approved parameter allowlist."""
    if not isinstance(stored_hash, str):
        return None
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
    except (TypeError, ValueError):
        return None

    # Enforce explicit parameter allowlist before decoding payloads or invoking OpenSSL
    if (n, r, p) not in ALLOWED_VERIFY_SCRYPT_PARAMS:
        return None

    try:
        salt = base64.b64decode(parts[4].encode("ascii"), validate=True)
        expected_dk = base64.b64decode(parts[5].encode("ascii"), validate=True)
    except Exception:
        return None

    if not (MIN_VERIFY_SALT_BYTES <= len(salt) <= MAX_VERIFY_SALT_BYTES):
        return None
    if len(expected_dk) != SCRYPT_DKLEN:
        return None
    return n, r, p, salt, expected_dk


def hash_password(password: str) -> str:
    """Hash a password using hashlib.scrypt with a unique random 16-byte salt."""
    if not isinstance(password, str) or not password:
        raise PasswordPolicyError("Password must be a non-empty string.")
    salt = secrets.token_bytes(SALT_BYTES)
    dk = _derive_scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against an allowlisted stored scrypt hash in constant time."""
    if not isinstance(password, str) or not isinstance(stored_hash, str) or not password:
        return False
    parsed = _parse_and_validate_scrypt_hash(stored_hash)
    if parsed is None:
        return False
    n, r, p, salt, expected_dk = parsed
    maxmem = SCRYPT_VERIFY_MAXMEM if n > SCRYPT_N else SCRYPT_MAXMEM
    try:
        computed_dk = _derive_scrypt(password, salt, n, r, p, maxmem=maxmem)
    except (ValueError, OverflowError):
        return False
    return hmac.compare_digest(computed_dk, expected_dk)


# Constant dummy hash computed once at import time to equalize unknown-user timing
_DUMMY_SCRYPT_HASH = hash_password("Dummy-Constant-Timing-Verify#2026!")


def _hash_session_token(session_token: str) -> str:
    return hashlib.sha256(session_token.encode("utf-8")).hexdigest()


def cleanup_consumed_bootstrap_file(secret_file: Path) -> bool:
    """Safely remove a consumed bootstrap secret file; return True if absent or removed."""
    path = Path(secret_file)
    if not path.exists():
        return True
    try:
        path.unlink()
        return not path.exists()
    except OSError:
        return False


def apply_restrictive_directory_permissions(directory: Path) -> Dict[str, Any]:
    """Apply restrictive OS ACLs on the dedicated authentication directory where feasible."""
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        username = getpass.getuser()
        domain = os.environ.get("USERDOMAIN", "").strip()
        principal = f"{domain}\\{username}" if domain else username
        cmd = ["icacls", str(directory), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0 and domain:
                proc = subprocess.run(
                    ["icacls", str(directory), "/inheritance:r", "/grant:r", f"{username}:(OI)(CI)F"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            return {
                "applied": proc.returncode == 0,
                "method": "icacls",
                "detail": "ok" if proc.returncode == 0 else "icacls_nonzero_exit",
            }
        except OSError:
            return {"applied": False, "method": "icacls", "detail": "icacls_unavailable"}
    try:
        os.chmod(directory, 0o700)
        return {"applied": True, "method": "chmod_0700", "detail": "ok"}
    except OSError:
        return {"applied": False, "method": "chmod_0700", "detail": "chmod_failed"}


def verify_password_not_reused(
    candidate_password: str,
    *,
    history_hashes: List[str],
    current_hash: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Reject candidate passwords matching retained password history or current hash."""
    hashes_to_check: List[str] = []
    seen_hashes: set[str] = set()
    for stored_hash in history_hashes:
        if isinstance(stored_hash, str) and stored_hash and stored_hash not in seen_hashes:
            seen_hashes.add(stored_hash)
            hashes_to_check.append(stored_hash)
    if isinstance(current_hash, str) and current_hash and current_hash not in seen_hashes:
        seen_hashes.add(current_hash)
        hashes_to_check.append(current_hash)

    for stored_hash in hashes_to_check:
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError("Password history check cancelled.")
        if verify_password(candidate_password, stored_hash):
            raise PasswordPolicyError(
                f"New password must not reuse your current password or last {PASSWORD_HISTORY_RETENTION} passwords."
            )


class PasswordUpdateOpState(str, Enum):
    """Explicit lifecycle states coordinating password-update cancellation and commit."""

    IN_FLIGHT = "IN_FLIGHT"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"
    COMMITTING = "COMMITTING"
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"


class PasswordUpdateCoordinator:
    """Thread-safe state machine coordinating timeout, cancellation, shutdown, and SQLite commit.

    All state transitions occur strictly under ``_state_lock``:
    - Cancellation/timeout can only win while ``state is IN_FLIGHT``, transitioning
      to ``TIMED_OUT`` or ``CANCELLED`` and signalling ``cancel_event``.
    - SQLite COMMIT requires atomically winning ``IN_FLIGHT -> COMMITTING`` via
      ``begin_commit()``. Once ``COMMITTING`` is entered, subsequent timeout or
      cancellation attempts return ``False`` and cannot flip the state or produce
      a contradictory timeout result while a commit succeeds.
    - Deadlines are tracked with ``time.monotonic()`` during KDF execution, lock
      acquisition, transaction work, and immediately before entering ``COMMITTING``.
      An already-started SQLite ``COMMIT`` cannot be pre-empted by wall-clock expiry
      and therefore resolves deterministically to ``COMMITTED`` or ``FAILED``.
    """

    def __init__(
        self,
        *,
        deadline_monotonic: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        self._state_lock = threading.Lock()
        self._state = PasswordUpdateOpState.IN_FLIGHT
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.deadline_monotonic = (
            float(deadline_monotonic) if deadline_monotonic is not None else None
        )
        self._terminal_error: Optional[str] = None
        if self.cancel_event.is_set():
            self._state = PasswordUpdateOpState.CANCELLED

    @property
    def state(self) -> PasswordUpdateOpState:
        with self._state_lock:
            return self._state

    @property
    def terminal_error(self) -> Optional[str]:
        with self._state_lock:
            return self._terminal_error

    def remaining_seconds(self) -> Optional[float]:
        """Return remaining monotonic seconds until deadline (clamped >= 0.0) or None."""
        if self.deadline_monotonic is None:
            return None
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def _abort_reason_locked(self) -> Optional[str]:
        if self._state is PasswordUpdateOpState.TIMED_OUT:
            return "Password update operation timed out."
        if self._state is PasswordUpdateOpState.CANCELLED:
            return "Password update operation was cancelled."
        if self._state is PasswordUpdateOpState.FAILED:
            return self._terminal_error or "Password update operation failed."
        if self._state is PasswordUpdateOpState.IN_FLIGHT:
            if self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
                self._state = PasswordUpdateOpState.TIMED_OUT
                self.cancel_event.set()
                return "Password update operation exceeded deadline."
            if self.cancel_event.is_set():
                self._state = PasswordUpdateOpState.CANCELLED
                return "Password update operation was cancelled."
        return None

    def check_not_aborted(self) -> None:
        """Raise TimeoutError if operation has already been cancelled, timed out, or expired."""
        with self._state_lock:
            reason = self._abort_reason_locked()
        if reason is not None:
            raise TimeoutError(reason)

    def request_timeout(self) -> bool:
        """Attempt atomic IN_FLIGHT -> TIMED_OUT transition. Return True only if timeout won."""
        with self._state_lock:
            if self._state is PasswordUpdateOpState.IN_FLIGHT:
                self._state = PasswordUpdateOpState.TIMED_OUT
                self.cancel_event.set()
                return True
            return False

    def request_cancel(self) -> bool:
        """Attempt atomic IN_FLIGHT -> CANCELLED transition. Return True only if cancel won."""
        with self._state_lock:
            if self._state is PasswordUpdateOpState.IN_FLIGHT:
                self._state = PasswordUpdateOpState.CANCELLED
                self.cancel_event.set()
                return True
            return False

    def begin_commit(self) -> None:
        """Atomically transition IN_FLIGHT -> COMMITTING or raise TimeoutError if aborted."""
        with self._state_lock:
            reason = self._abort_reason_locked()
            if reason is not None:
                raise TimeoutError(reason)
            if self._state is not PasswordUpdateOpState.IN_FLIGHT:
                raise RuntimeError(
                    f"Cannot enter COMMITTING from state {self._state.value}."
                )
            self._state = PasswordUpdateOpState.COMMITTING

    def mark_committed(self) -> None:
        """Transition COMMITTING -> COMMITTED."""
        with self._state_lock:
            if self._state is not PasswordUpdateOpState.COMMITTING:
                raise RuntimeError(
                    f"Cannot mark COMMITTED from state {self._state.value}."
                )
            self._state = PasswordUpdateOpState.COMMITTED

    def mark_failed(self, error_detail: Optional[str] = None) -> None:
        """Transition IN_FLIGHT or COMMITTING -> FAILED while preserving TIMED_OUT/CANCELLED."""
        with self._state_lock:
            if self._state in (
                PasswordUpdateOpState.IN_FLIGHT,
                PasswordUpdateOpState.COMMITTING,
            ):
                self._state = PasswordUpdateOpState.FAILED
                self._terminal_error = error_detail


class BoundedKDFExecutor:
    """Bounded non-blocking executor isolating CPU/memory-heavy KDF work.

    Limits active OpenSSL scrypt executions to ``max_workers`` (default 3)
    and pending queued operations to ``queue_capacity`` (default 1), capping
    total admitted KDF tasks at ``max_admitted = max_workers + queue_capacity``.
    Excess concurrent requests fail fast without starving non-KDF endpoints,
    and every admitted slot is released strictly once across completion,
    exceptions, timeouts, queue cancellations, and shutdown.
    """

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_KDF_WORKERS,
        queue_capacity: int = DEFAULT_KDF_QUEUE_CAPACITY,
        default_wait_timeout_seconds: float = DEFAULT_KDF_WAIT_TIMEOUT_SECONDS,
    ) -> None:
        if int(max_workers) < 1:
            raise ValueError("max_workers must be >= 1.")
        if int(queue_capacity) < 0:
            raise ValueError("queue_capacity must be >= 0.")
        if float(default_wait_timeout_seconds) <= 0:
            raise ValueError("default_wait_timeout_seconds must be > 0.")

        self.max_workers = int(max_workers)
        self.queue_capacity = int(queue_capacity)
        self.max_admitted = self.max_workers + self.queue_capacity
        self.default_wait_timeout_seconds = float(default_wait_timeout_seconds)

        self._lock = threading.Lock()
        self._admitted_count = 0
        self._running_count = 0
        self._peak_admitted = 0
        self._peak_running = 0
        self._total_submitted = 0
        self._total_rejected = 0
        self._total_completed = 0
        self._total_timed_out = 0
        self._total_released = 0
        self._shutting_down = False
        self._active_cancel_events: set[threading.Event] = set()
        self._active_abort_hooks: Dict[threading.Event, Callable[[], Any]] = {}
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="se_ai_vsm_kdf",
        )

    def stats(self) -> Dict[str, Any]:
        """Return a thread-safe snapshot of executor admission and concurrency metrics."""
        with self._lock:
            return {
                "admitted": self._admitted_count,
                "running": self._running_count,
                "queued": max(0, self._admitted_count - self._running_count),
                "peak_admitted": self._peak_admitted,
                "peak_running": self._peak_running,
                "max_workers": self.max_workers,
                "queue_capacity": self.queue_capacity,
                "max_admitted": self.max_admitted,
                "total_submitted": self._total_submitted,
                "total_rejected": self._total_rejected,
                "total_completed": self._total_completed,
                "total_timed_out": self._total_timed_out,
                "total_released": self._total_released,
                "shutting_down": self._shutting_down,
            }

    def submit(
        self,
        fn: Callable[[threading.Event], _T],
        *,
        cancel_event: Optional[threading.Event] = None,
        on_cancel: Optional[Callable[[], Any]] = None,
    ) -> tuple[concurrent.futures.Future[_T], threading.Event]:
        """Admit a KDF task non-blockingly or reject immediately when saturated."""
        task_cancel_event = cancel_event if cancel_event is not None else threading.Event()
        with self._lock:
            if self._shutting_down:
                raise AuthServiceUnavailableError("Authentication service is shutting down.")
            if self._admitted_count >= self.max_admitted:
                self._total_rejected += 1
                raise RateLimitError(GENERIC_KDF_BUSY_MSG)
            self._admitted_count += 1
            self._total_submitted += 1
            if self._admitted_count > self._peak_admitted:
                self._peak_admitted = self._admitted_count
            self._active_cancel_events.add(task_cancel_event)
            if on_cancel is not None:
                self._active_abort_hooks[task_cancel_event] = on_cancel

        released = False
        release_lock = threading.Lock()

        def _release_once(*_args: Any) -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            with self._lock:
                self._admitted_count = max(0, self._admitted_count - 1)
                self._total_released += 1
                self._active_cancel_events.discard(task_cancel_event)
                self._active_abort_hooks.pop(task_cancel_event, None)

        def _run_task() -> _T:
            try:
                if task_cancel_event.is_set():
                    raise TimeoutError("KDF operation cancelled before execution.")
                with self._lock:
                    self._running_count += 1
                    if self._running_count > self._peak_running:
                        self._peak_running = self._running_count
                try:
                    result = fn(task_cancel_event)
                    with self._lock:
                        self._total_completed += 1
                    return result
                finally:
                    with self._lock:
                        self._running_count = max(0, self._running_count - 1)
            finally:
                _release_once()

        try:
            future = self._executor.submit(_run_task)
        except BaseException as exc:
            _release_once()
            if isinstance(exc, RuntimeError):
                raise AuthServiceUnavailableError("Authentication service is unavailable.") from exc
            raise

        future.add_done_callback(_release_once)
        return future, task_cancel_event

    def run_with_cancel_event(
        self,
        fn: Callable[[threading.Event], _T],
        *,
        timeout_seconds: Optional[float] = None,
        coordinator: Optional[PasswordUpdateCoordinator] = None,
    ) -> tuple[_T, threading.Event]:
        """Execute a bounded KDF task synchronously, returning ``(result, cancel_event)``."""
        wait_timeout = (
            self.default_wait_timeout_seconds
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        if wait_timeout <= 0:
            raise ValueError("timeout_seconds must be > 0.")

        if coordinator is not None:
            rem = coordinator.remaining_seconds()
            if rem is not None:
                if rem <= 0.0:
                    coordinator.request_timeout()
                    raise TimeoutError("Authentication KDF operation timed out.")
                wait_timeout = min(wait_timeout, rem)

        future, cancel_event = self.submit(
            fn,
            cancel_event=coordinator.cancel_event if coordinator is not None else None,
            on_cancel=coordinator.request_cancel if coordinator is not None else None,
        )
        try:
            return future.result(timeout=wait_timeout), cancel_event
        except concurrent.futures.TimeoutError as exc:
            if coordinator is not None:
                coordinator.request_timeout()
            else:
                cancel_event.set()
            future.cancel()
            with self._lock:
                self._total_timed_out += 1
            raise TimeoutError("Authentication KDF operation timed out.") from exc
        except concurrent.futures.CancelledError as exc:
            if coordinator is not None:
                coordinator.request_cancel()
            else:
                cancel_event.set()
            with self._lock:
                self._total_timed_out += 1
            raise TimeoutError("Authentication KDF operation was cancelled.") from exc

    def run(
        self,
        fn: Callable[[threading.Event], _T],
        *,
        timeout_seconds: Optional[float] = None,
    ) -> _T:
        """Execute a bounded KDF task synchronously with timeout and cancellation."""
        result, _ = self.run_with_cancel_event(fn, timeout_seconds=timeout_seconds)
        return result

    def shutdown(self, wait: bool = True, cancel_futures: bool = True) -> None:
        """Cancel pending/in-flight KDF operations and shut down the worker pool."""
        with self._lock:
            self._shutting_down = True
            events = list(self._active_cancel_events)
            hooks = list(self._active_abort_hooks.values())
        for hook in hooks:
            hook()
        for ev in events:
            ev.set()
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)


# ---------------------------------------------------------------------------
# Offline SQLite Authentication Service
# ---------------------------------------------------------------------------

class AuthService:
    """Offline SQLite-backed multi-user authentication & RBAC service."""

    @classmethod
    def portable(cls, *, create: bool = False) -> "AuthService":
        """Reserve a private directory exactly once, never recreate a lost store."""
        directory = get_default_auth_dir() / "portable"
        path = directory / "auth.db"
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            if not apply_restrictive_directory_permissions(directory)["applied"]:
                raise StorageSecurityError("Could not secure portable directory.")
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        if directory.is_symlink() or path.is_symlink() or not path.is_file():
            raise StorageSecurityError("Portable database unavailable.")
        if os.name != "nt" and any(
            item.stat().st_uid != os.getuid() or item.stat().st_mode & 0o077
            for item in (directory, path)
        ):
            raise StorageSecurityError("Portable storage must be private.")
        return cls(path, existing_only=True, initialize_empty=create)

    def __init__(
        self,
        db_path: Optional[Path] = None,
        *,
        idle_timeout_seconds: Optional[int] = None,
        session_max_age_seconds: int = DEFAULT_AUTH_SESSION_MAX_AGE_SECONDS,
        max_failed_attempts: int = 5,
        base_lockout_seconds: int = 30,
        max_lockout_seconds: int = 900,
        attempt_window_seconds: int = 900,
        restrict_dir_permissions: Optional[bool] = None,
        existing_only: bool = False,
        initialize_empty: bool = False,
        now_fn: Optional[Callable[[], datetime]] = None,
        kdf_max_workers: int = DEFAULT_KDF_WORKERS,
        kdf_queue_capacity: int = DEFAULT_KDF_QUEUE_CAPACITY,
        kdf_wait_timeout_seconds: float = DEFAULT_KDF_WAIT_TIMEOUT_SECONDS,
    ) -> None:
        self._existing_only = existing_only
        self._initialize_empty = initialize_empty
        self.db_path = Path(db_path).resolve() if db_path is not None else get_auth_db_path()
        self.idle_timeout_seconds = (
            int(idle_timeout_seconds)
            if idle_timeout_seconds is not None
            else get_auth_idle_timeout_seconds()
        )
        self.session_max_age_seconds = int(session_max_age_seconds)
        self.max_failed_attempts = int(max_failed_attempts)
        self.base_lockout_seconds = int(base_lockout_seconds)
        self.max_lockout_seconds = int(max_lockout_seconds)
        self.attempt_window_seconds = int(attempt_window_seconds)
        self._now_fn = now_fn

        if restrict_dir_permissions is None:
            # Restrict dedicated auth directory permissions automatically, while
            # avoiding altering ACLs on shared system directories (e.g., Temp).
            restrict_dir_permissions = self.db_path.parent.name.lower() == "se-ai-vsm"

        if not existing_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if restrict_dir_permissions:
            self.permission_status = apply_restrictive_directory_permissions(self.db_path.parent)
        else:
            self.permission_status = {"applied": False, "method": "skipped_shared_parent", "detail": "shared_dir"}

        self._kdf_executor = BoundedKDFExecutor(
            max_workers=kdf_max_workers,
            queue_capacity=kdf_queue_capacity,
            default_wait_timeout_seconds=kdf_wait_timeout_seconds,
        )
        self._kdf_finalizer = weakref.finalize(
            self,
            self._kdf_executor.shutdown,
            False,
            True,
        )
        self._coordinators_lock = threading.Lock()
        self._active_update_coordinators: set[PasswordUpdateCoordinator] = set()

        self._initialize_schema()

    def close(self, *, wait: bool = True) -> None:
        """Cleanly signal active password-update cancellations and shut down KDF resources."""
        with self._coordinators_lock:
            active_coords = list(self._active_update_coordinators)
        for coord in active_coords:
            coord.request_cancel()
        if self._kdf_finalizer.alive:
            self._kdf_finalizer.detach()
        self._kdf_executor.shutdown(wait=wait, cancel_futures=True)

    def kdf_stats(self) -> Dict[str, Any]:
        """Return a thread-safe snapshot of BoundedKDFExecutor metrics."""
        return self._kdf_executor.stats()

    def _now(self) -> datetime:
        return _utc_now(self._now_fn)

    def _connect(self, *, timeout_seconds: Optional[float] = None) -> sqlite3.Connection:
        connect_timeout = (
            10.0 if timeout_seconds is None else max(0.001, float(timeout_seconds))
        )
        busy_ms = 5000 if timeout_seconds is None else max(1, int(connect_timeout * 1000))
        conn = sqlite3.connect(
            self.db_path.as_uri() + "?mode=rw" if self._existing_only else str(self.db_path),
            uri=self._existing_only,
            timeout=connect_timeout,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {busy_ms};")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @staticmethod
    def _inspect_table_columns(
        conn: sqlite3.Connection,
        table_name: str,
    ) -> Dict[str, tuple[str, int, Any, int]]:
        rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        return {
            str(r["name"]): (
                str(r["type"] or "").strip().upper(),
                int(r["notnull"]),
                r["dflt_value"],
                int(r["pk"]),
            )
            for r in rows
        }

    @classmethod
    def _validate_table_columns(
        cls,
        conn: sqlite3.Connection,
        table_name: str,
        specs: tuple[_ColumnSpec, ...],
    ) -> Dict[str, tuple[str, int, Any, int]]:
        cols = cls._inspect_table_columns(conn, table_name)
        expected_names = {spec[0] for spec in specs}
        actual_names = set(cols.keys())
        if actual_names != expected_names:
            missing = sorted(expected_names - actual_names)
            extra = sorted(actual_names - expected_names)
            raise StorageSecurityError(
                f"Authentication schema mismatch on '{table_name}': "
                f"missing={missing}, unexpected={extra}."
            )
        for col_name, exp_type, exp_notnull, exp_pk in specs:
            actual_type, actual_notnull, _, actual_pk = cols[col_name]
            if actual_type != exp_type:
                raise StorageSecurityError(
                    f"Authentication schema type mismatch on '{table_name}.{col_name}': "
                    f"expected {exp_type}, found {actual_type or 'NONE'}."
                )
            if actual_pk != exp_pk:
                raise StorageSecurityError(
                    f"Authentication schema primary-key mismatch on '{table_name}.{col_name}': "
                    f"expected pk={exp_pk}, found pk={actual_pk}."
                )
            if exp_notnull is not None and actual_notnull != exp_notnull:
                raise StorageSecurityError(
                    f"Authentication schema NOT NULL mismatch on '{table_name}.{col_name}': "
                    f"expected {exp_notnull}, found {actual_notnull}."
                )
        return cols

    @staticmethod
    def _validate_cascade_fk(
        conn: sqlite3.Connection,
        table_name: str,
        *,
        from_col: str,
        ref_table: str,
        to_col: str,
    ) -> None:
        fks = conn.execute(f"PRAGMA foreign_key_list({table_name});").fetchall()
        matched = any(
            str(fk["table"]) == ref_table
            and str(fk["from"]) == from_col
            and str(fk["to"]) == to_col
            and str(fk["on_delete"]).upper() == "CASCADE"
            for fk in fks
        )
        if not matched:
            raise StorageSecurityError(
                f"Authentication schema missing ON DELETE CASCADE foreign key "
                f"{table_name}.{from_col} -> {ref_table}.{to_col}."
            )

    @staticmethod
    def _validate_index(
        conn: sqlite3.Connection,
        table_name: str,
        index_name: str,
        expected_cols: tuple[str, ...],
        *,
        require_desc_sql: bool = False,
    ) -> None:
        idx_rows = conn.execute(f"PRAGMA index_list({table_name});").fetchall()
        if not any(str(r["name"]) == index_name for r in idx_rows):
            raise StorageSecurityError(
                f"Authentication schema missing required index '{index_name}' on '{table_name}'."
            )
        col_rows = conn.execute(f"PRAGMA index_info({index_name});").fetchall()
        actual_cols = tuple(str(r["name"]) for r in sorted(col_rows, key=lambda r: int(r["seqno"])))
        if actual_cols != expected_cols:
            raise StorageSecurityError(
                f"Authentication schema index '{index_name}' columns {actual_cols} "
                f"do not match {expected_cols}."
            )
        if require_desc_sql:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?;",
                (index_name,),
            ).fetchone()
            sql_text = str(row["sql"] or "") if row else ""
            if "DESC" not in sql_text.upper():
                raise StorageSecurityError(
                    f"Authentication schema index '{index_name}' must sort descending on history_id."
                )

    @classmethod
    def _validate_v1_baseline_schema(
        cls,
        conn: sqlite3.Connection,
        existing_tables: set[str],
        *,
        allow_schema_migrations: bool,
    ) -> None:
        expected_tables = set(_V1_BASELINE_TABLE_SPECS.keys())
        if allow_schema_migrations:
            expected_tables.add("schema_migrations")
        if existing_tables != expected_tables:
            missing = sorted(expected_tables - existing_tables)
            extra = sorted(existing_tables - expected_tables)
            raise StorageSecurityError(
                f"Authentication baseline table verification failed: "
                f"missing={missing}, unexpected={extra}."
            )
        for table_name, specs in _V1_BASELINE_TABLE_SPECS.items():
            cls._validate_table_columns(conn, table_name, specs)
        cls._validate_cascade_fk(
            conn,
            "sessions",
            from_col="user_id",
            ref_table="users",
            to_col="user_id",
        )
        cls._validate_index(conn, "sessions", "idx_sessions_user_id", ("user_id",))
        cls._validate_index(conn, "auth_audit_log", "idx_audit_occurred", ("occurred_at",))

        users_indexes = conn.execute("PRAGMA index_list(users);").fetchall()
        has_unique_username = False
        for idx in users_indexes:
            if int(idx["unique"]) == 1:
                cols = tuple(
                    str(c["name"])
                    for c in conn.execute(f"PRAGMA index_info({idx['name']});").fetchall()
                )
                if cols == ("username",):
                    has_unique_username = True
                    break
        if not has_unique_username:
            raise StorageSecurityError("Authentication schema missing UNIQUE constraint on users.username.")

    @classmethod
    def _validate_schema_migrations_metadata(cls, conn: sqlite3.Connection) -> int:
        cls._validate_table_columns(conn, "schema_migrations", _SCHEMA_MIGRATIONS_SPECS)

        bad_types = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM schema_migrations
                WHERE version IS NULL
                   OR typeof(version) != 'integer'
                   OR applied_at IS NULL
                   OR typeof(applied_at) != 'text'
                   OR length(trim(applied_at)) = 0
                   OR description IS NULL
                   OR typeof(description) != 'text';
                """
            ).fetchone()[0]
        )
        if bad_types > 0:
            raise StorageSecurityError(
                "schema_migrations contains NULL, empty, or invalid SQLite storage-class values."
            )

        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC;"
        ).fetchall()
        versions = [int(r["version"]) for r in rows]
        if not versions:
            raise StorageSecurityError("schema_migrations table is empty.")
        if len(versions) != len(set(versions)):
            raise StorageSecurityError("schema_migrations contains duplicate version records.")
        if versions[-1] > AUTH_SCHEMA_LATEST_VERSION:
            raise StorageSecurityError(
                f"Unsupported future authentication schema version {versions[-1]} "
                f"(max supported: {AUTH_SCHEMA_LATEST_VERSION})."
            )
        if versions != list(range(1, len(versions) + 1)):
            raise StorageSecurityError(
                f"schema_migrations versions {versions} are non-contiguous or do not begin at 1."
            )
        return versions[-1]

    @classmethod
    def _validate_v2_schema_objects(
        cls,
        conn: sqlite3.Connection,
        existing_tables: set[str],
    ) -> None:
        expected_tables = set(_V1_BASELINE_TABLE_SPECS.keys()) | {
            "schema_migrations",
            "password_history",
        }
        if existing_tables != expected_tables:
            missing = sorted(expected_tables - existing_tables)
            extra = sorted(existing_tables - expected_tables)
            raise StorageSecurityError(
                f"Authentication v2 table verification failed: "
                f"missing={missing}, unexpected={extra}."
            )

        users_v2_specs = _V1_BASELINE_TABLE_SPECS["users"] + (_V2_MUST_CHANGE_COLUMN_SPEC,)
        users_cols = cls._validate_table_columns(conn, "users", users_v2_specs)
        _, _, must_change_default, _ = users_cols["must_change_password"]
        if str(must_change_default).strip() != "0":
            raise StorageSecurityError(
                "users.must_change_password must have DEFAULT 0 in v2 schema."
            )
        for table_name, specs in _V1_BASELINE_TABLE_SPECS.items():
            if table_name != "users":
                cls._validate_table_columns(conn, table_name, specs)
        cls._validate_table_columns(conn, "password_history", _V2_PASSWORD_HISTORY_SPECS)
        cls._validate_cascade_fk(
            conn,
            "sessions",
            from_col="user_id",
            ref_table="users",
            to_col="user_id",
        )
        cls._validate_cascade_fk(
            conn,
            "password_history",
            from_col="user_id",
            ref_table="users",
            to_col="user_id",
        )
        cls._validate_index(conn, "sessions", "idx_sessions_user_id", ("user_id",))
        cls._validate_index(conn, "auth_audit_log", "idx_audit_occurred", ("occurred_at",))
        cls._validate_index(
            conn,
            "password_history",
            "idx_password_history_user_order",
            ("user_id", "history_id"),
            require_desc_sql=True,
        )

    @staticmethod
    def _create_v1_baseline_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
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
            """
        )
        conn.execute(
            """
            CREATE TABLE sessions (
                session_id_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE login_attempts (
                attempt_key TEXT PRIMARY KEY,
                failed_count INTEGER NOT NULL DEFAULT 0,
                first_failed_at TEXT,
                last_failed_at TEXT,
                locked_until TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE auth_audit_log (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                actor_username TEXT,
                target_username TEXT,
                outcome TEXT NOT NULL,
                detail TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE bootstrap_tokens (
                token_id INTEGER PRIMARY KEY CHECK (token_id = 1),
                token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                consumed_at TEXT,
                consumed_by TEXT
            );
            """
        )
        conn.execute("CREATE INDEX idx_sessions_user_id ON sessions(user_id);")
        conn.execute("CREATE INDEX idx_audit_occurred ON auth_audit_log(occurred_at);")

    @staticmethod
    def _create_schema_migrations_and_register_v1(
        conn: sqlite3.Connection,
        *,
        applied_at: str,
        description: str,
    ) -> None:
        conn.execute(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL,
                description TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO schema_migrations (version, applied_at, description)
            VALUES (1, ?, ?);
            """,
            (applied_at, description),
        )

    def _record_schema_migrated_audit(
        self,
        conn: sqlite3.Connection,
        *,
        occurred_at: str,
        from_version: int,
        to_version: int,
        backfilled_users: int,
    ) -> None:
        self._record_audit(
            conn,
            occurred_at=occurred_at,
            event_type="AUTH_SCHEMA_MIGRATED",
            actor_username="SYSTEM",
            target_username=None,
            outcome="SUCCESS",
            detail=(
                f"from_version={from_version},to_version={to_version},"
                f"backfilled_users={backfilled_users}"
            ),
        )

    def _apply_v1_to_v2_migration(
        self,
        conn: sqlite3.Connection,
        *,
        applied_at: str,
    ) -> None:
        conn.execute(
            """
            ALTER TABLE users
            ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0
            CHECK (must_change_password IN (0, 1));
            """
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
            """
            CREATE INDEX idx_password_history_user_order
            ON password_history(user_id, history_id DESC);
            """
        )
        backfill_cur = conn.execute(
            """
            INSERT INTO password_history (user_id, password_hash, created_at)
            SELECT u.user_id, u.password_hash, u.password_updated_at
            FROM users u;
            """
        )
        backfilled_count = max(0, int(backfill_cur.rowcount or 0))
        conn.execute(
            """
            INSERT INTO schema_migrations (version, applied_at, description)
            VALUES (2, ?, 'WP-B2 must_change_password and password_history');
            """,
            (applied_at,),
        )
        self._record_schema_migrated_audit(
            conn,
            occurred_at=applied_at,
            from_version=1,
            to_version=2,
            backfilled_users=backfilled_count,
        )

    def _initialize_schema(self) -> None:
        conn = self._connect()
        in_tx = False
        try:
            if self._existing_only and not self._initialize_empty:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )}
                self._validate_schema_migrations_metadata(conn)
                self._validate_v2_schema_objects(conn, tables)
                return
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            in_tx = True

            table_rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%';
                """
            ).fetchall()
            existing_tables = {str(r["name"]) for r in table_rows}
            now_ts = _format_ts(self._now())

            if "schema_migrations" in existing_tables:
                current_version = self._validate_schema_migrations_metadata(conn)
                if current_version == 1:
                    self._validate_v1_baseline_schema(
                        conn,
                        existing_tables,
                        allow_schema_migrations=True,
                    )
                    self._apply_v1_to_v2_migration(conn, applied_at=now_ts)
                else:
                    self._validate_v2_schema_objects(conn, existing_tables)
            elif not existing_tables:
                self._create_v1_baseline_schema(conn)
                baseline_rows = conn.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type = 'table' AND name NOT LIKE 'sqlite_%';
                    """
                ).fetchall()
                baseline_tables = {str(r["name"]) for r in baseline_rows}
                self._validate_v1_baseline_schema(
                    conn,
                    baseline_tables,
                    allow_schema_migrations=False,
                )
                self._create_schema_migrations_and_register_v1(
                    conn,
                    applied_at=now_ts,
                    description="WP-B1 baseline authentication schema",
                )
                self._apply_v1_to_v2_migration(conn, applied_at=now_ts)
            else:
                self._validate_v1_baseline_schema(
                    conn,
                    existing_tables,
                    allow_schema_migrations=False,
                )
                self._create_schema_migrations_and_register_v1(
                    conn,
                    applied_at=now_ts,
                    description="WP-B1 baseline authentication schema verified on migration",
                )
                self._apply_v1_to_v2_migration(conn, applied_at=now_ts)

            if current_tables := {
                str(r["name"])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
                ).fetchall()
            }:
                self._validate_schema_migrations_metadata(conn)
                self._validate_v2_schema_objects(conn, current_tables)

            conn.execute("COMMIT;")
            in_tx = False
        except StorageSecurityError:
            if in_tx:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        except sqlite3.DatabaseError as exc:
            if in_tx:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise StorageSecurityError(
                f"Authentication database schema failed integrity check: {type(exc).__name__}"
            ) from exc
        except Exception:
            if in_tx:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> UserRecord:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        return UserRecord(
            user_id=int(row["user_id"]),
            username=str(row["username"]),
            role=UserRole(str(row["role"])),
            is_active=bool(row["is_active"]),
            created_at=str(row["created_at"]),
            created_by=row["created_by"],
            updated_at=str(row["updated_at"]),
            last_login_at=row["last_login_at"],
            password_updated_at=str(row["password_updated_at"]),
            must_change_password=bool(row["must_change_password"]) if "must_change_password" in keys else False,
        )

    def _record_audit(
        self,
        conn: sqlite3.Connection,
        *,
        occurred_at: str,
        event_type: str,
        actor_username: Optional[str],
        target_username: Optional[str],
        outcome: str,
        detail: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO auth_audit_log (
                occurred_at, event_type, actor_username, target_username, outcome, detail
            ) VALUES (?, ?, ?, ?, ?, ?);
            """,
            (occurred_at, event_type, actor_username, target_username, outcome, detail),
        )
        LOGGER.info(
            "auth_event type=%s actor=%s target=%s outcome=%s detail=%s",
            event_type,
            actor_username or "-",
            target_username or "-",
            outcome,
            detail,
        )

    # ------------------------------------------------------------------
    # First-Run Setup
    # ------------------------------------------------------------------

    def has_any_admin(self) -> bool:
        """Return True once at least one administrator account exists."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM users WHERE role = 'ADMIN') AS has_admin;"
            ).fetchone()
            return bool(row["has_admin"])
        finally:
            conn.close()

    def has_bootstrap_secret(self) -> bool:
        """Return True when an unconsumed one-time bootstrap secret is provisioned."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM bootstrap_tokens WHERE token_id = 1 AND consumed_at IS NULL) AS avail;"
            ).fetchone()
            return bool(row["avail"])
        finally:
            conn.close()

    def is_bootstrap_required(self) -> bool:
        """Return True when initial administrator provisioning has not yet completed."""
        return not self.has_any_admin()

    def provision_bootstrap_secret(self, bootstrap_secret: str) -> None:
        """Store SHA-256 hash of one-time admin bootstrap secret before first admin exists."""
        if not isinstance(bootstrap_secret, str) or len(bootstrap_secret.strip()) < 16:
            raise BootstrapError("Bootstrap secret must be at least 16 characters long.")
        secret_hash = _hash_session_token(bootstrap_secret.strip())
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'ADMIN';"
            ).fetchone()["cnt"]
            if int(admin_count) > 0:
                conn.execute("ROLLBACK;")
                raise InitialSetupError(
                    "Cannot provision bootstrap secret after initial administrator exists."
                )
            existing = conn.execute(
                "SELECT consumed_at FROM bootstrap_tokens WHERE token_id = 1;"
            ).fetchone()
            if existing is not None and existing["consumed_at"] is not None:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Bootstrap secret has already been consumed.")

            conn.execute(
                """
                INSERT INTO bootstrap_tokens (token_id, token_hash, created_at, consumed_at, consumed_by)
                VALUES (1, ?, ?, NULL, NULL)
                ON CONFLICT(token_id) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    created_at = excluded.created_at,
                    consumed_at = NULL,
                    consumed_by = NULL;
                """,
                (secret_hash, now_ts),
            )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="BOOTSTRAP_SECRET_PROVISIONED",
                actor_username="INSTALLER",
                target_username=None,
                outcome="SUCCESS",
                detail="one_time_bootstrap_hash_stored",
            )
            conn.execute("COMMIT;")
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def bootstrap_initial_admin(
        self,
        *,
        username: str,
        password: str,
        confirm_password: str,
        bootstrap_secret: str,
        bootstrap_secret_file: Optional[Path] = None,
    ) -> UserRecord:
        """Atomically verify and consume one-time bootstrap secret to create initial ADMIN."""
        if self.has_any_admin():
            raise InitialSetupError(
                "Initial administrator setup has already been completed."
            )
        if not isinstance(bootstrap_secret, str) or not bootstrap_secret.strip():
            raise BootstrapError("A valid installation bootstrap secret is required.")

        attempt_key = "bootstrap:initial_admin"
        now_dt = self._now()
        now_ts = _format_ts(now_dt)
        candidate_hash = _hash_session_token(bootstrap_secret.strip())

        # Step 1: Verify bootstrap secret and rate-limit failures before password KDF
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'ADMIN';"
            ).fetchone()["cnt"]
            total_count = conn.execute("SELECT COUNT(*) AS cnt FROM users;").fetchone()["cnt"]
            if int(admin_count) > 0 or int(total_count) > 0:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Initial administrator setup has already been completed.")

            attempt_row = conn.execute(
                "SELECT failed_count, first_failed_at, last_failed_at, locked_until "
                "FROM login_attempts WHERE attempt_key = ?;",
                (attempt_key,),
            ).fetchone()
            if attempt_row is not None and attempt_row["locked_until"] is not None:
                if now_dt < _parse_ts(str(attempt_row["locked_until"])):
                    self._record_audit(
                        conn,
                        occurred_at=now_ts,
                        event_type="BOOTSTRAP_LOCKED",
                        actor_username=None,
                        target_username=None,
                        outcome="BLOCKED",
                        detail="bootstrap_rate_limit_active",
                    )
                    conn.execute("COMMIT;")
                    raise RateLimitError(GENERIC_RATE_LIMIT_MSG)

            bt_row = conn.execute(
                "SELECT token_hash, consumed_at FROM bootstrap_tokens WHERE token_id = 1;"
            ).fetchone()
            if bt_row is None:
                conn.execute("ROLLBACK;")
                raise BootstrapError(
                    "Initial bootstrap secret has not been provisioned by an administrator."
                )
            if bt_row["consumed_at"] is not None:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Initial bootstrap secret has already been consumed.")

            if not hmac.compare_digest(candidate_hash, str(bt_row["token_hash"])):
                if attempt_row is None or (now_dt - _parse_ts(str(attempt_row["last_failed_at"]))).total_seconds() > self.attempt_window_seconds:
                    new_count = 1
                    first_ts = now_ts
                else:
                    new_count = int(attempt_row["failed_count"]) + 1
                    first_ts = str(attempt_row["first_failed_at"])
                locked_ts = None
                if new_count >= self.max_failed_attempts:
                    exp = max(0, new_count - self.max_failed_attempts)
                    secs = min(self.max_lockout_seconds, self.base_lockout_seconds * (2 ** exp))
                    locked_ts = _format_ts(now_dt + timedelta(seconds=secs))
                conn.execute(
                    """
                    INSERT INTO login_attempts (attempt_key, failed_count, first_failed_at, last_failed_at, locked_until)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(attempt_key) DO UPDATE SET
                        failed_count = excluded.failed_count,
                        first_failed_at = excluded.first_failed_at,
                        last_failed_at = excluded.last_failed_at,
                        locked_until = excluded.locked_until;
                    """,
                    (attempt_key, new_count, first_ts, now_ts, locked_ts),
                )
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="BOOTSTRAP_REJECTED",
                    actor_username=None,
                    target_username=None,
                    outcome="FAILURE",
                    detail="invalid_bootstrap_secret",
                )
                conn.execute("COMMIT;")
                raise BootstrapError("Invalid bootstrap secret.")

            conn.execute("COMMIT;")
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        # Step 2: Validate username & password strength and derive hash outside write lock
        norm_user = normalize_and_validate_username(username)
        validate_password_strength(
            password,
            username=norm_user,
            confirm_password=confirm_password,
        )
        pw_hash = hash_password(password)
        commit_ts = _format_ts(self._now())

        # Step 3: Atomically re-verify unconsumed token + zero users, consume secret, create ADMIN
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'ADMIN';"
            ).fetchone()["cnt"]
            total_count = conn.execute("SELECT COUNT(*) AS cnt FROM users;").fetchone()["cnt"]
            if int(admin_count) > 0 or int(total_count) > 0:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Initial administrator setup has already been completed.")

            bt_row = conn.execute(
                "SELECT token_hash, consumed_at FROM bootstrap_tokens WHERE token_id = 1;"
            ).fetchone()
            if bt_row is None or bt_row["consumed_at"] is not None:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Initial bootstrap secret has already been consumed.")
            if not hmac.compare_digest(candidate_hash, str(bt_row["token_hash"])):
                conn.execute("ROLLBACK;")
                raise BootstrapError("Invalid bootstrap secret.")

            consume_cur = conn.execute(
                """
                UPDATE bootstrap_tokens
                SET consumed_at = ?, consumed_by = ?, token_hash = 'CONSUMED'
                WHERE token_id = 1 AND consumed_at IS NULL;
                """,
                (commit_ts, norm_user),
            )
            if consume_cur.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise InitialSetupError("Initial bootstrap secret has already been consumed.")

            cursor = conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                ) VALUES (?, ?, ?, 1, ?, 'BOOTSTRAP_SECRET', ?, NULL, ?);
                """,
                (norm_user, UserRole.ADMIN.value, pw_hash, commit_ts, commit_ts, commit_ts),
            )
            user_id = int(cursor.lastrowid)
            self._seed_initial_password_history(
                conn,
                user_id=user_id,
                password_hash=pw_hash,
                created_at=commit_ts,
            )
            conn.execute("DELETE FROM login_attempts WHERE attempt_key = ?;", (attempt_key,))
            self._record_audit(
                conn,
                occurred_at=commit_ts,
                event_type="INITIAL_ADMIN_BOOTSTRAPPED",
                actor_username=norm_user,
                target_username=norm_user,
                outcome="SUCCESS",
                detail="initial_admin_created_and_bootstrap_consumed",
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?;", (user_id,)).fetchone()
            conn.execute("COMMIT;")
            created_user = self._row_to_user(row)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        if bootstrap_secret_file is not None:
            secret_path = Path(bootstrap_secret_file)
            if secret_path.exists():
                cleaned = cleanup_consumed_bootstrap_file(secret_path)
                self._record_bootstrap_cleanup_audit(
                    actor_username=created_user.username,
                    cleaned=cleaned,
                    secret_path=secret_path,
                )
        return created_user

    def _record_bootstrap_cleanup_audit(
        self,
        *,
        actor_username: str,
        cleaned: bool,
        secret_path: Path,
    ) -> None:
        """Record bootstrap plaintext cleanup status in a best-effort separate transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._record_audit(
                conn,
                occurred_at=_format_ts(self._now()),
                event_type="BOOTSTRAP_SECRET_CLEANED" if cleaned else "BOOTSTRAP_SECRET_CLEANUP_PENDING",
                actor_username=actor_username,
                target_username=actor_username,
                outcome="SUCCESS" if cleaned else "PENDING",
                detail=f"path={secret_path.name}",
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        finally:
            conn.close()

    def is_bootstrap_consumed(self) -> bool:
        """Return True if initial bootstrap token has been consumed or an admin already exists."""
        if self.has_any_admin():
            return True
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT consumed_at FROM bootstrap_tokens WHERE token_id = 1;"
            ).fetchone()
            return row is not None and row["consumed_at"] is not None
        finally:
            conn.close()

    def create_initial_admin(
        self,
        username: str,
        password: str,
        confirm_password: str,
    ) -> UserRecord:
        """Atomically create the very first administrator account during first-run setup."""
        if self.has_any_admin():
            raise InitialSetupError(
                "Initial administrator setup has already been completed."
            )

        norm_user = normalize_and_validate_username(username)
        validate_password_strength(
            password,
            username=norm_user,
            confirm_password=confirm_password,
        )
        pw_hash = hash_password(password)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'ADMIN';"
            ).fetchone()["cnt"]
            total_count = conn.execute("SELECT COUNT(*) AS cnt FROM users;").fetchone()["cnt"]

            if int(admin_count) > 0 or int(total_count) > 0:
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="INITIAL_ADMIN_REJECTED",
                    actor_username=None,
                    target_username=norm_user,
                    outcome="BLOCKED",
                    detail="initial_setup_already_completed",
                )
                conn.execute("COMMIT;")
                raise InitialSetupError(
                    "Initial administrator setup has already been completed."
                )

            cursor = conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                ) VALUES (?, ?, ?, 1, ?, 'INITIAL_SETUP', ?, NULL, ?);
                """,
                (norm_user, UserRole.ADMIN.value, pw_hash, now_ts, now_ts, now_ts),
            )
            user_id = int(cursor.lastrowid)
            self._seed_initial_password_history(
                conn,
                user_id=user_id,
                password_hash=pw_hash,
                created_at=now_ts,
            )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="INITIAL_ADMIN_CREATED",
                actor_username=norm_user,
                target_username=norm_user,
                outcome="SUCCESS",
                detail="initial_admin_provisioned",
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?;", (user_id,)).fetchone()
            conn.execute("COMMIT;")
            return self._row_to_user(row)
        except InitialSetupError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Login, Session Validation & Logout
    # ------------------------------------------------------------------

    def authenticate(self, username: str, password: str) -> LoginResult:
        """Verify credentials, enforce rate limiting, and mint an opaque session token."""
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthenticationError(GENERIC_LOGIN_FAILURE_MSG)

        raw_user = username.strip()
        if not raw_user or not password:
            raise AuthenticationError(GENERIC_LOGIN_FAILURE_MSG)

        norm_user = raw_user.lower()
        attempt_key = f"user:{norm_user}"
        now_dt = self._now()
        now_ts = _format_ts(now_dt)

        # Phase 1: Atomically check lockout and reserve an attempt slot before CPU-bound scrypt
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            attempt_row = conn.execute(
                "SELECT failed_count, first_failed_at, last_failed_at, locked_until "
                "FROM login_attempts WHERE attempt_key = ?;",
                (attempt_key,),
            ).fetchone()

            if attempt_row is not None and attempt_row["locked_until"] is not None:
                locked_until_dt = _parse_ts(attempt_row["locked_until"])
                if now_dt < locked_until_dt:
                    self._record_audit(
                        conn,
                        occurred_at=now_ts,
                        event_type="LOGIN_LOCKED",
                        actor_username=norm_user,
                        target_username=norm_user,
                        outcome="BLOCKED",
                        detail="temporary_rate_limit_active",
                    )
                    conn.execute("COMMIT;")
                    raise RateLimitError(GENERIC_RATE_LIMIT_MSG)

            if attempt_row is None:
                reserved_count = 1
                first_failed_ts = now_ts
            else:
                last_failed_dt = _parse_ts(attempt_row["last_failed_at"])
                if (now_dt - last_failed_dt).total_seconds() > self.attempt_window_seconds:
                    reserved_count = 1
                    first_failed_ts = now_ts
                else:
                    reserved_count = int(attempt_row["failed_count"]) + 1
                    first_failed_ts = str(attempt_row["first_failed_at"])

            locked_until_ts: Optional[str] = None
            if reserved_count >= self.max_failed_attempts:
                exponent = max(0, reserved_count - self.max_failed_attempts)
                lock_secs = min(self.max_lockout_seconds, self.base_lockout_seconds * (2 ** exponent))
                locked_until_ts = _format_ts(now_dt + timedelta(seconds=lock_secs))

            conn.execute(
                """
                INSERT INTO login_attempts (
                    attempt_key, failed_count, first_failed_at, last_failed_at, locked_until
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(attempt_key) DO UPDATE SET
                    failed_count = excluded.failed_count,
                    first_failed_at = excluded.first_failed_at,
                    last_failed_at = excluded.last_failed_at,
                    locked_until = excluded.locked_until;
                """,
                (attempt_key, reserved_count, first_failed_ts, now_ts, locked_until_ts),
            )

            user_row = conn.execute(
                "SELECT * FROM users WHERE username = ?;",
                (norm_user,),
            ).fetchone()
            conn.execute("COMMIT;")
        except RateLimitError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        # Perform CPU-bound scrypt verification outside any SQLite write lock
        # through the bounded non-blocking KDF executor.
        def _verify_kdf_step(_cancel_event: threading.Event) -> tuple[bool, str]:
            if user_row is None:
                _ = verify_password(password, _DUMMY_SCRYPT_HASH)
                return False, "unknown_or_invalid_credentials"
            pw_matches = verify_password(password, str(user_row["password_hash"]))
            is_active = bool(user_row["is_active"])
            ok = pw_matches and is_active
            detail = (
                "account_disabled"
                if (pw_matches and not is_active)
                else "invalid_credentials"
            )
            return ok, detail

        try:
            auth_ok, failure_detail = self._kdf_executor.run(_verify_kdf_step)
        except TimeoutError as exc:
            raise RateLimitError(GENERIC_KDF_BUSY_MSG) from exc

        # Phase 2: Persist audit outcome and mint session or keep/restore attempt counter atomically
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if not auth_ok:
                existing_attempt = conn.execute(
                    "SELECT failed_count FROM login_attempts WHERE attempt_key = ?;",
                    (attempt_key,),
                ).fetchone()
                if existing_attempt is None:
                    # Restore failure accounting if a concurrent valid login cleared attempts mid-flight
                    fallback_locked_ts = (
                        _format_ts(now_dt + timedelta(seconds=self.base_lockout_seconds))
                        if self.max_failed_attempts <= 1
                        else None
                    )
                    conn.execute(
                        """
                        INSERT INTO login_attempts (
                            attempt_key, failed_count, first_failed_at, last_failed_at, locked_until
                        ) VALUES (?, 1, ?, ?, ?);
                        """,
                        (attempt_key, now_ts, now_ts, fallback_locked_ts),
                    )
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="LOGIN_FAILURE",
                    actor_username=norm_user,
                    target_username=norm_user,
                    outcome="FAILURE",
                    detail=failure_detail,
                )
                conn.execute("COMMIT;")
                raise AuthenticationError(GENERIC_LOGIN_FAILURE_MSG)

            # Re-check active status inside write lock in case disabled concurrently
            fresh_user = conn.execute(
                "SELECT * FROM users WHERE user_id = ?;",
                (int(user_row["user_id"]),),
            ).fetchone()
            if fresh_user is None or not bool(fresh_user["is_active"]):
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="LOGIN_FAILURE",
                    actor_username=norm_user,
                    target_username=norm_user,
                    outcome="FAILURE",
                    detail="account_disabled",
                )
                conn.execute("COMMIT;")
                raise AuthenticationError(GENERIC_LOGIN_FAILURE_MSG)

            conn.execute("DELETE FROM login_attempts WHERE attempt_key = ?;", (attempt_key,))

            session_token = secrets.token_urlsafe(32)
            token_hash = _hash_session_token(session_token)
            expires_ts = _format_ts(now_dt + timedelta(seconds=self.session_max_age_seconds))

            conn.execute(
                """
                INSERT INTO sessions (
                    session_id_hash, user_id, created_at, last_seen_at, expires_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, NULL);
                """,
                (token_hash, int(fresh_user["user_id"]), now_ts, now_ts, expires_ts),
            )
            conn.execute(
                "UPDATE users SET last_login_at = ?, updated_at = ? WHERE user_id = ?;",
                (now_ts, now_ts, int(fresh_user["user_id"])),
            )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="LOGIN_SUCCESS",
                actor_username=str(fresh_user["username"]),
                target_username=str(fresh_user["username"]),
                outcome="SUCCESS",
                detail=f"role={fresh_user['role']}",
            )
            updated_row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?;",
                (int(fresh_user["user_id"]),),
            ).fetchone()
            conn.execute("COMMIT;")

            user_rec = self._row_to_user(updated_row)
            session_obj = AuthenticatedSession(
                user_id=user_rec.user_id,
                username=user_rec.username,
                role=user_rec.role,
                created_at=now_ts,
                last_seen_at=now_ts,
                expires_at=expires_ts,
                idle_timeout_seconds=self.idle_timeout_seconds,
            )
            return LoginResult(user=user_rec, session_token=session_token, session=session_obj)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def validate_session(self, session_token: Optional[str]) -> AuthenticatedSession:
        """Server-side validation of an active session token on each rerun."""
        if not isinstance(session_token, str) or not session_token.strip():
            raise AuthenticationError("Authentication required.")

        token_hash = _hash_session_token(session_token)
        now_dt = self._now()
        now_ts = _format_ts(now_dt)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT s.session_id_hash, s.user_id, s.created_at, s.last_seen_at,
                       s.expires_at, s.revoked_at, u.username, u.role, u.is_active
                FROM sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.session_id_hash = ?;
                """,
                (token_hash,),
            ).fetchone()

            if row is None:
                conn.execute("COMMIT;")
                raise AuthenticationError("Authentication required.")

            if row["revoked_at"] is not None:
                conn.execute("COMMIT;")
                raise AuthenticationError("Session has ended. Please sign in again.")

            if not bool(row["is_active"]):
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE session_id_hash = ?;",
                    (now_ts, token_hash),
                )
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="SESSION_REVOKED_DISABLED",
                    actor_username=str(row["username"]),
                    target_username=str(row["username"]),
                    outcome="BLOCKED",
                    detail="account_disabled",
                )
                conn.execute("COMMIT;")
                raise AuthenticationError("Account is disabled. Please contact an administrator.")

            expires_dt = _parse_ts(str(row["expires_at"]))
            last_seen_dt = _parse_ts(str(row["last_seen_at"]))
            idle_elapsed = (now_dt - last_seen_dt).total_seconds()

            if now_dt > expires_dt or idle_elapsed > self.idle_timeout_seconds:
                reason = "idle_timeout" if idle_elapsed > self.idle_timeout_seconds else "max_lifetime_expired"
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE session_id_hash = ?;",
                    (now_ts, token_hash),
                )
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="SESSION_EXPIRED",
                    actor_username=str(row["username"]),
                    target_username=str(row["username"]),
                    outcome="BLOCKED",
                    detail=reason,
                )
                conn.execute("COMMIT;")
                raise AuthenticationError(
                    "Your session expired due to inactivity or timeout. Please sign in again."
                )

            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE session_id_hash = ?;",
                (now_ts, token_hash),
            )
            conn.execute("COMMIT;")

            return AuthenticatedSession(
                user_id=int(row["user_id"]),
                username=str(row["username"]),
                role=UserRole(str(row["role"])),
                created_at=str(row["created_at"]),
                last_seen_at=now_ts,
                expires_at=str(row["expires_at"]),
                idle_timeout_seconds=self.idle_timeout_seconds,
            )
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def logout(self, session_token: Optional[str]) -> None:
        """Invalidate the server-side session token immediately."""
        if not isinstance(session_token, str) or not session_token.strip():
            return
        token_hash = _hash_session_token(session_token)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT s.revoked_at, u.username
                FROM sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.session_id_hash = ?;
                """,
                (token_hash,),
            ).fetchone()
            if row is not None and row["revoked_at"] is None:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE session_id_hash = ?;",
                    (now_ts, token_hash),
                )
                self._record_audit(
                    conn,
                    occurred_at=now_ts,
                    event_type="LOGOUT",
                    actor_username=str(row["username"]),
                    target_username=str(row["username"]),
                    outcome="SUCCESS",
                    detail="user_logged_out",
                )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Role-Enforced Administrative Account Management
    # ------------------------------------------------------------------

    def _require_admin(self, actor_session_token: str) -> AuthenticatedSession:
        session = self.validate_session(actor_session_token)
        if session.role is not UserRole.ADMIN:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                self._record_audit(
                    conn,
                    occurred_at=_format_ts(self._now()),
                    event_type="UNAUTHORIZED_ACCESS_BLOCKED",
                    actor_username=session.username,
                    target_username=None,
                    outcome="DENIED",
                    detail="admin_privilege_required",
                )
                conn.execute("COMMIT;")
            finally:
                conn.close()
            raise AuthorizationError("Administrator privileges are required for this action.")
        return session

    def list_users(self, actor_session_token: str) -> List[UserRecord]:
        """List all registered accounts (Administrator only, hashes omitted)."""
        self._require_admin(actor_session_token)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY created_at ASC, username ASC;"
            ).fetchall()
            return [self._row_to_user(r) for r in rows]
        finally:
            conn.close()

    def list_audit_events(self, actor_session_token: str, limit: int = 50) -> List[AuthEvent]:
        """Return recent non-secret authentication audit events (Administrator only)."""
        self._require_admin(actor_session_token)
        safe_limit = max(1, min(int(limit), 200))
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM auth_audit_log ORDER BY event_id DESC LIMIT ?;",
                (safe_limit,),
            ).fetchall()
            return [
                AuthEvent(
                    event_id=int(r["event_id"]),
                    occurred_at=str(r["occurred_at"]),
                    event_type=str(r["event_type"]),
                    actor_username=r["actor_username"],
                    target_username=r["target_username"],
                    outcome=str(r["outcome"]),
                    detail=str(r["detail"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def create_user(
        self,
        actor_session_token: str,
        *,
        username: str,
        password: str,
        confirm_password: str,
        role: UserRole = UserRole.USER,
        is_active: bool = True,
    ) -> UserRecord:
        """Create a new local user account (Administrator only)."""
        actor = self._require_admin(actor_session_token)
        resolved_role = UserRole(role)
        norm_user = normalize_and_validate_username(username)
        validate_password_strength(
            password,
            username=norm_user,
            confirm_password=confirm_password,
        )
        pw_hash = hash_password(password)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT user_id FROM users WHERE username = ?;",
                (norm_user,),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK;")
                raise UserAlreadyExistsError(f"User '{norm_user}' already exists.")

            cursor = conn.execute(
                """
                INSERT INTO users (
                    username, role, password_hash, is_active,
                    created_at, created_by, updated_at, last_login_at, password_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?);
                """,
                (
                    norm_user,
                    resolved_role.value,
                    pw_hash,
                    1 if is_active else 0,
                    now_ts,
                    actor.username,
                    now_ts,
                    now_ts,
                ),
            )
            user_id = int(cursor.lastrowid)
            self._seed_initial_password_history(
                conn,
                user_id=user_id,
                password_hash=pw_hash,
                created_at=now_ts,
            )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="USER_CREATED",
                actor_username=actor.username,
                target_username=norm_user,
                outcome="SUCCESS",
                detail=f"role={resolved_role.value},active={bool(is_active)}",
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?;", (user_id,)).fetchone()
            conn.execute("COMMIT;")
            return self._row_to_user(row)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def set_user_active(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        is_active: bool,
    ) -> UserRecord:
        """Enable or disable a user account while preserving at least one active admin."""
        actor = self._require_admin(actor_session_token)
        norm_target = normalize_and_validate_username(target_username)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            target = conn.execute(
                "SELECT * FROM users WHERE username = ?;",
                (norm_target,),
            ).fetchone()
            if target is None:
                conn.execute("ROLLBACK;")
                raise UserNotFoundError(f"User '{norm_target}' does not exist.")

            if not is_active and target["role"] == UserRole.ADMIN.value and bool(target["is_active"]):
                other_active_admins = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users "
                    "WHERE role = 'ADMIN' AND is_active = 1 AND user_id != ?;",
                    (int(target["user_id"]),),
                ).fetchone()["cnt"]
                if int(other_active_admins) < 1:
                    self._record_audit(
                        conn,
                        occurred_at=now_ts,
                        event_type="LAST_ADMIN_PROTECTION",
                        actor_username=actor.username,
                        target_username=norm_target,
                        outcome="BLOCKED",
                        detail="cannot_disable_last_active_admin",
                    )
                    conn.execute("COMMIT;")
                    raise LastAdminError(
                        "Cannot disable the last active administrator account."
                    )

            conn.execute(
                "UPDATE users SET is_active = ?, updated_at = ? WHERE user_id = ?;",
                (1 if is_active else 0, now_ts, int(target["user_id"])),
            )
            if not is_active:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL;",
                    (now_ts, int(target["user_id"])),
                )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="USER_STATUS_CHANGED",
                actor_username=actor.username,
                target_username=norm_target,
                outcome="SUCCESS",
                detail=f"is_active={bool(is_active)}",
            )
            updated = conn.execute(
                "SELECT * FROM users WHERE user_id = ?;",
                (int(target["user_id"]),),
            ).fetchone()
            conn.execute("COMMIT;")
            return self._row_to_user(updated)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def change_user_role(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        new_role: UserRole,
    ) -> UserRecord:
        """Change a user's role while preventing removal of the last active admin."""
        actor = self._require_admin(actor_session_token)
        resolved_role = UserRole(new_role)
        norm_target = normalize_and_validate_username(target_username)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            target = conn.execute(
                "SELECT * FROM users WHERE username = ?;",
                (norm_target,),
            ).fetchone()
            if target is None:
                conn.execute("ROLLBACK;")
                raise UserNotFoundError(f"User '{norm_target}' does not exist.")

            if (
                target["role"] == UserRole.ADMIN.value
                and resolved_role is not UserRole.ADMIN
                and bool(target["is_active"])
            ):
                other_active_admins = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users "
                    "WHERE role = 'ADMIN' AND is_active = 1 AND user_id != ?;",
                    (int(target["user_id"]),),
                ).fetchone()["cnt"]
                if int(other_active_admins) < 1:
                    self._record_audit(
                        conn,
                        occurred_at=now_ts,
                        event_type="LAST_ADMIN_PROTECTION",
                        actor_username=actor.username,
                        target_username=norm_target,
                        outcome="BLOCKED",
                        detail="cannot_demote_last_active_admin",
                    )
                    conn.execute("COMMIT;")
                    raise LastAdminError(
                        "Cannot demote the last active administrator account."
                    )

            conn.execute(
                "UPDATE users SET role = ?, updated_at = ? WHERE user_id = ?;",
                (resolved_role.value, now_ts, int(target["user_id"])),
            )
            sessions_revoked = 0
            if (
                target["role"] == UserRole.ADMIN.value
                and resolved_role is not UserRole.ADMIN
            ):
                revoke_cursor = conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL;",
                    (now_ts, int(target["user_id"])),
                )
                sessions_revoked = int(revoke_cursor.rowcount or 0)
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="USER_ROLE_CHANGED",
                actor_username=actor.username,
                target_username=norm_target,
                outcome="SUCCESS",
                detail=f"new_role={resolved_role.value},sessions_revoked={sessions_revoked}",
            )
            updated = conn.execute(
                "SELECT * FROM users WHERE user_id = ?;",
                (int(target["user_id"]),),
            ).fetchone()
            conn.execute("COMMIT;")
            return self._row_to_user(updated)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def reset_user_password(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        new_password: str,
        confirm_password: str,
    ) -> UserRecord:
        """Reset a user's password with a fresh salt and revoke that user's active sessions."""
        actor = self._require_admin(actor_session_token)
        norm_target = normalize_and_validate_username(target_username)
        validate_password_strength(
            new_password,
            username=norm_target,
            confirm_password=confirm_password,
        )
        new_hash = hash_password(new_password)
        now_ts = _format_ts(self._now())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            target = conn.execute(
                "SELECT * FROM users WHERE username = ?;",
                (norm_target,),
            ).fetchone()
            if target is None:
                conn.execute("ROLLBACK;")
                raise UserNotFoundError(f"User '{norm_target}' does not exist.")

            conn.execute(
                """
                UPDATE users
                SET password_hash = ?, password_updated_at = ?, updated_at = ?
                WHERE user_id = ?;
                """,
                (new_hash, now_ts, now_ts, int(target["user_id"])),
            )
            conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL;",
                (now_ts, int(target["user_id"])),
            )
            # Clear stale lockout counter after explicit admin password reset
            conn.execute(
                "DELETE FROM login_attempts WHERE attempt_key = ?;",
                (f"user:{norm_target}",),
            )
            self._record_audit(
                conn,
                occurred_at=now_ts,
                event_type="PASSWORD_RESET",
                actor_username=actor.username,
                target_username=norm_target,
                outcome="SUCCESS",
                detail="password_reset_and_sessions_revoked",
            )
            updated = conn.execute(
                "SELECT * FROM users WHERE user_id = ?;",
                (int(target["user_id"]),),
            ).fetchone()
            conn.execute("COMMIT;")
            return self._row_to_user(updated)
        except AuthError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Password History Retention & Bounded Transactional Updates (WP-B2.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _seed_initial_password_history(
        conn: sqlite3.Connection,
        *,
        user_id: int,
        password_hash: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO password_history (user_id, password_hash, created_at)
            VALUES (?, ?, ?);
            """,
            (int(user_id), password_hash, created_at),
        )

    @staticmethod
    def _get_retained_password_history(
        conn: sqlite3.Connection,
        user_id: int,
        *,
        limit: int = PASSWORD_HISTORY_RETENTION,
    ) -> List[str]:
        """Fetch retained password hashes ordered strictly by history_id DESC."""
        rows = conn.execute(
            """
            SELECT password_hash
            FROM password_history
            WHERE user_id = ?
            ORDER BY history_id DESC
            LIMIT ?;
            """,
            (int(user_id), int(limit)),
        ).fetchall()
        return [str(r["password_hash"]) for r in rows]

    @staticmethod
    def _record_password_history_and_prune(
        conn: sqlite3.Connection,
        *,
        user_id: int,
        password_hash: str,
        created_at: str,
        existing_current_hash: Optional[str] = None,
        retain_count: int = PASSWORD_HISTORY_RETENTION,
    ) -> None:
        """Append new password hash and deterministically retain latest N by history_id."""
        uid = int(user_id)
        keep_n = max(1, int(retain_count))
        existing_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM password_history WHERE user_id = ?;",
                (uid,),
            ).fetchone()["cnt"]
        )
        if existing_cnt == 0 and isinstance(existing_current_hash, str) and existing_current_hash:
            conn.execute(
                """
                INSERT INTO password_history (user_id, password_hash, created_at)
                VALUES (?, ?, ?);
                """,
                (uid, existing_current_hash, created_at),
            )

        conn.execute(
            """
            INSERT INTO password_history (user_id, password_hash, created_at)
            VALUES (?, ?, ?);
            """,
            (uid, password_hash, created_at),
        )
        conn.execute(
            """
            DELETE FROM password_history
            WHERE user_id = ?
              AND history_id NOT IN (
                  SELECT history_id
                  FROM password_history
                  WHERE user_id = ?
                  ORDER BY history_id DESC
                  LIMIT ?
              );
            """,
            (uid, uid, keep_n),
        )

    def _commit_checked_password_update(
        self,
        *,
        user_id: int,
        new_password_hash: str,
        expected_current_hash: str,
        cancel_event: Optional[threading.Event] = None,
        coordinator: Optional[PasswordUpdateCoordinator] = None,
        actor_username: Optional[str] = None,
        audit_event_type: str = "PASSWORD_HISTORY_UPDATED",
        audit_detail: str = "password_history_updated",
    ) -> UserRecord:
        """Commit a prepared password update using atomic IN_FLIGHT -> COMMITTING coordination."""
        op_coord = (
            coordinator
            if coordinator is not None
            else PasswordUpdateCoordinator(cancel_event=cancel_event)
        )
        with self._coordinators_lock:
            self._active_update_coordinators.add(op_coord)
        try:
            op_coord.check_not_aborted()

            update_ts = _format_ts(self._now())
            rem = op_coord.remaining_seconds()
            if rem is not None and rem <= 0.0:
                op_coord.request_timeout()
                raise TimeoutError("Password update timed out before opening database connection.")

            conn = self._connect(timeout_seconds=rem)
            in_tx = False
            try:
                # Refresh bounded busy_timeout from actual remaining monotonic budget before lock wait
                rem_lock = op_coord.remaining_seconds()
                if rem_lock is not None:
                    if rem_lock <= 0.0:
                        op_coord.request_timeout()
                        raise TimeoutError("Password update timed out before acquiring database write lock.")
                    conn.execute(f"PRAGMA busy_timeout = {max(1, int(rem_lock * 1000))};")

                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    in_tx = True
                except sqlite3.OperationalError as exc:
                    op_coord.check_not_aborted()
                    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                        rem_after = op_coord.remaining_seconds()
                        if rem_after is not None and rem_after <= 0.0:
                            op_coord.request_timeout()
                            raise TimeoutError("Password update timed out waiting for database write lock.") from exc
                    op_coord.mark_failed(str(exc))
                    raise

                op_coord.check_not_aborted()

                row = conn.execute(
                    "SELECT * FROM users WHERE user_id = ?;",
                    (int(user_id),),
                ).fetchone()
                if row is None:
                    op_coord.mark_failed("account_not_found")
                    conn.execute("ROLLBACK;")
                    in_tx = False
                    raise AuthenticationError("Account not found.")
                if not hmac.compare_digest(str(row["password_hash"]), expected_current_hash):
                    op_coord.mark_failed("concurrent_credentials_mismatch")
                    conn.execute("ROLLBACK;")
                    in_tx = False
                    raise AuthenticationError(
                        "Credentials changed concurrently. Please refresh and try again."
                    )

                op_coord.check_not_aborted()

                conn.execute(
                    """
                    UPDATE users
                    SET password_hash = ?, password_updated_at = ?, updated_at = ?
                    WHERE user_id = ?;
                    """,
                    (new_password_hash, update_ts, update_ts, int(user_id)),
                )
                self._record_password_history_and_prune(
                    conn,
                    user_id=int(user_id),
                    password_hash=new_password_hash,
                    created_at=update_ts,
                    existing_current_hash=expected_current_hash,
                    retain_count=PASSWORD_HISTORY_RETENTION,
                )
                self._record_audit(
                    conn,
                    occurred_at=update_ts,
                    event_type=audit_event_type,
                    actor_username=actor_username or str(row["username"]),
                    target_username=str(row["username"]),
                    outcome="SUCCESS",
                    detail=audit_detail,
                )
                updated = conn.execute(
                    "SELECT * FROM users WHERE user_id = ?;",
                    (int(user_id),),
                ).fetchone()

                # Atomic decision point: must win IN_FLIGHT -> COMMITTING under _state_lock
                # immediately prior to COMMIT so late cancellation cannot return while commit succeeds.
                op_coord.begin_commit()
                conn.execute("COMMIT;")
                in_tx = False
                op_coord.mark_committed()
                return self._row_to_user(updated)
            except TimeoutError:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK;")
                    except Exception:
                        pass
                raise
            except AuthError as exc:
                op_coord.mark_failed(type(exc).__name__)
                if in_tx:
                    try:
                        conn.execute("ROLLBACK;")
                    except Exception:
                        pass
                raise
            except Exception as exc:
                op_coord.mark_failed(type(exc).__name__)
                if in_tx:
                    try:
                        conn.execute("ROLLBACK;")
                    except Exception:
                        pass
                raise
            finally:
                conn.close()
        finally:
            if coordinator is None:
                with self._coordinators_lock:
                    self._active_update_coordinators.discard(op_coord)

    def _update_password_with_history_check(
        self,
        *,
        user_id: int,
        new_password: str,
        confirm_password: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        actor_username: Optional[str] = None,
        coordinator: Optional[PasswordUpdateCoordinator] = None,
    ) -> UserRecord:
        """WP-B2.1.1 primitive: coordinate KDF, deadline, cancellation, and atomic SQLite commit."""
        uid = int(user_id)
        wait_timeout = (
            self._kdf_executor.default_wait_timeout_seconds
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        if wait_timeout <= 0:
            raise ValueError("timeout_seconds must be > 0.")

        op_coord = (
            coordinator
            if coordinator is not None
            else PasswordUpdateCoordinator(
                deadline_monotonic=time.monotonic() + wait_timeout
            )
        )
        with self._coordinators_lock:
            self._active_update_coordinators.add(op_coord)
        try:
            op_coord.check_not_aborted()

            rem_read = op_coord.remaining_seconds()
            if rem_read is not None and rem_read <= 0.0:
                op_coord.request_timeout()
                raise TimeoutError("Password update timed out before reading account state.")

            conn = self._connect(timeout_seconds=rem_read)
            try:
                row = conn.execute(
                    "SELECT user_id, username, password_hash FROM users WHERE user_id = ?;",
                    (uid,),
                ).fetchone()
                if row is None:
                    op_coord.mark_failed("account_not_found")
                    raise AuthenticationError("Account not found.")
                target_username = str(row["username"])
                expected_current_hash = str(row["password_hash"])
                history_hashes = self._get_retained_password_history(
                    conn,
                    uid,
                    limit=PASSWORD_HISTORY_RETENTION,
                )
            except sqlite3.OperationalError as exc:
                op_coord.check_not_aborted()
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    rem_after = op_coord.remaining_seconds()
                    if rem_after is not None and rem_after <= 0.0:
                        op_coord.request_timeout()
                        raise TimeoutError("Password update timed out waiting for database read.") from exc
                op_coord.mark_failed(str(exc))
                raise
            finally:
                conn.close()

            validate_password_strength(
                new_password,
                username=target_username,
                confirm_password=(
                    new_password if confirm_password is None else confirm_password
                ),
            )
            op_coord.check_not_aborted()

            def _kdf_step(cancel_event: threading.Event) -> str:
                verify_password_not_reused(
                    new_password,
                    history_hashes=history_hashes,
                    current_hash=expected_current_hash,
                    cancel_event=cancel_event,
                )
                op_coord.check_not_aborted()
                new_hash = hash_password(new_password)
                op_coord.check_not_aborted()
                return new_hash

            try:
                new_hash, _ = self._kdf_executor.run_with_cancel_event(
                    _kdf_step,
                    timeout_seconds=wait_timeout,
                    coordinator=op_coord,
                )
            except AuthError as exc:
                op_coord.mark_failed(type(exc).__name__)
                raise

            return self._commit_checked_password_update(
                user_id=uid,
                new_password_hash=new_hash,
                expected_current_hash=expected_current_hash,
                coordinator=op_coord,
                actor_username=actor_username or target_username,
            )
        finally:
            with self._coordinators_lock:
                self._active_update_coordinators.discard(op_coord)
