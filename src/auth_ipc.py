"""Strict JSON Named Pipe IPC protocol, server, and client for SE-AI-VSM authentication."""

from __future__ import annotations

import json
import os
import struct
import threading
import time
from dataclasses import asdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from src.auth import (
    AuthError,
    AuthEvent,
    AuthService,
    AuthServiceUnavailableError,
    AuthenticatedSession,
    AuthenticationError,
    AuthorizationError,
    BootstrapError,
    InitialSetupError,
    LastAdminError,
    LoginResult,
    PasswordPolicyError,
    RateLimitError,
    UserAlreadyExistsError,
    UserNotFoundError,
    UserRecord,
    UserRole,
    UsernamePolicyError,
)
from src.config import get_auth_pipe_name
from src.windows_security import (
    CLIENT_PIPE_ACCESS_MASK,
    FILE_FLAG_OVERLAPPED,
    SID_ADMINISTRATORS,
    SID_AUTHENTICATED_USERS,
    SID_SYSTEM,
    SID_USERS,
    create_secure_named_pipe,
    get_current_process_user_sid_str,
)

try:
    if os.name != "nt":
        raise ImportError
    import ntsecuritycon
    import pywintypes
    import win32con
    import win32event
    import win32file
    import win32pipe
except ImportError:  # pragma: no cover
    ntsecuritycon = None  # type: ignore[assignment]
    pywintypes = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]
    win32event = None  # type: ignore[assignment]
    win32file = None  # type: ignore[assignment]
    win32pipe = None  # type: ignore[assignment]


MAX_IPC_MESSAGE_BYTES = 65536
DEFAULT_IPC_TIMEOUT_MS = 5000


class InvalidIPCRequestError(AuthError):
    """Raised when an incoming IPC request fails structural or schema validation."""


# Exact allowlist of actions -> (required_keys, optional_keys)
_ACTION_SCHEMAS: Dict[str, Tuple[frozenset[str], frozenset[str]]] = {
    "status": (frozenset(), frozenset()),
    "bootstrap_initial_admin": (
        frozenset({"username", "password", "confirm_password", "bootstrap_secret"}),
        frozenset(),
    ),
    "authenticate": (frozenset({"username", "password"}), frozenset()),
    "validate_session": (frozenset({"session_token"}), frozenset()),
    "logout": (frozenset({"session_token"}), frozenset()),
    "list_users": (frozenset({"actor_session_token"}), frozenset()),
    "list_audit_events": (frozenset({"actor_session_token"}), frozenset({"limit"})),
    "create_user": (
        frozenset({"actor_session_token", "username", "password", "confirm_password"}),
        frozenset({"role", "is_active"}),
    ),
    "set_user_active": (
        frozenset({"actor_session_token", "target_username", "is_active"}),
        frozenset(),
    ),
    "change_user_role": (
        frozenset({"actor_session_token", "target_username", "new_role"}),
        frozenset(),
    ),
    "reset_user_password": (
        frozenset({"actor_session_token", "target_username", "new_password", "confirm_password"}),
        frozenset(),
    ),
}

_ERROR_CODE_MAP: Tuple[Tuple[type[AuthError], str], ...] = (
    (RateLimitError, "RATE_LIMIT_ERROR"),
    (AuthenticationError, "AUTHENTICATION_ERROR"),
    (AuthorizationError, "AUTHORIZATION_ERROR"),
    (PasswordPolicyError, "PASSWORD_POLICY_ERROR"),
    (UsernamePolicyError, "USERNAME_POLICY_ERROR"),
    (BootstrapError, "BOOTSTRAP_ERROR"),
    (InitialSetupError, "INITIAL_SETUP_ERROR"),
    (LastAdminError, "LAST_ADMIN_ERROR"),
    (UserAlreadyExistsError, "USER_EXISTS_ERROR"),
    (UserNotFoundError, "USER_NOT_FOUND_ERROR"),
    (InvalidIPCRequestError, "INVALID_REQUEST"),
)

_CODE_TO_ERROR: Dict[str, type[AuthError]] = {code: cls for cls, code in _ERROR_CODE_MAP}


def _serialize_user(user: UserRecord) -> Dict[str, Any]:
    return {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role.value,
        "is_active": user.is_active,
        "created_at": user.created_at,
        "created_by": user.created_by,
        "updated_at": user.updated_at,
        "last_login_at": user.last_login_at,
        "password_updated_at": user.password_updated_at,
    }


def _deserialize_user(data: Dict[str, Any]) -> UserRecord:
    return UserRecord(
        user_id=int(data["user_id"]),
        username=str(data["username"]),
        role=UserRole(str(data["role"])),
        is_active=bool(data["is_active"]),
        created_at=str(data["created_at"]),
        created_by=data.get("created_by"),
        updated_at=str(data["updated_at"]),
        last_login_at=data.get("last_login_at"),
        password_updated_at=str(data["password_updated_at"]),
    )


def _serialize_session(session: AuthenticatedSession) -> Dict[str, Any]:
    return {
        "user_id": session.user_id,
        "username": session.username,
        "role": session.role.value,
        "created_at": session.created_at,
        "last_seen_at": session.last_seen_at,
        "expires_at": session.expires_at,
        "idle_timeout_seconds": session.idle_timeout_seconds,
    }


def _deserialize_session(data: Dict[str, Any]) -> AuthenticatedSession:
    return AuthenticatedSession(
        user_id=int(data["user_id"]),
        username=str(data["username"]),
        role=UserRole(str(data["role"])),
        created_at=str(data["created_at"]),
        last_seen_at=str(data["last_seen_at"]),
        expires_at=str(data["expires_at"]),
        idle_timeout_seconds=int(data["idle_timeout_seconds"]),
    )


def _serialize_event(event: AuthEvent) -> Dict[str, Any]:
    return asdict(event)


def _deserialize_event(data: Dict[str, Any]) -> AuthEvent:
    return AuthEvent(
        event_id=int(data["event_id"]),
        occurred_at=str(data["occurred_at"]),
        event_type=str(data["event_type"]),
        actor_username=data.get("actor_username"),
        target_username=data.get("target_username"),
        outcome=str(data["outcome"]),
        detail=str(data["detail"]),
    )


def encode_ipc_frame(payload: Dict[str, Any]) -> bytes:
    """Serialize a dict as a bounded 4-byte length-prefixed UTF-8 JSON frame."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_IPC_MESSAGE_BYTES:
        raise InvalidIPCRequestError("IPC message exceeds maximum allowed payload size.")
    return struct.pack("!I", len(encoded)) + encoded


_VALID_USER_ROLES = frozenset({r.value for r in UserRole})


def validate_ipc_request(raw_bytes: bytes) -> Dict[str, Any]:
    """Decode and strictly validate an incoming IPC JSON request against _ACTION_SCHEMAS."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise InvalidIPCRequestError("Empty IPC request payload.")
    if len(raw_bytes) > MAX_IPC_MESSAGE_BYTES:
        raise InvalidIPCRequestError("IPC request exceeds maximum payload size.")
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidIPCRequestError("Malformed JSON IPC request.") from exc

    if not isinstance(obj, dict):
        raise InvalidIPCRequestError("IPC request must be a JSON object.")

    action = obj.get("action")
    if not isinstance(action, str) or action not in _ACTION_SCHEMAS:
        raise InvalidIPCRequestError("Unsupported IPC action.")

    required_keys, optional_keys = _ACTION_SCHEMAS[action]
    payload_keys = set(obj.keys()) - {"action"}
    missing = required_keys - payload_keys
    if missing:
        raise InvalidIPCRequestError(f"Missing required IPC fields: {sorted(missing)}.")
    unexpected = payload_keys - (required_keys | optional_keys)
    if unexpected:
        raise InvalidIPCRequestError(f"Unexpected IPC fields rejected: {sorted(unexpected)}.")

    # Enforce strict field types and reasonable lengths (defense against huge inputs / bool-as-int)
    for key in payload_keys:
        val = obj[key]
        if key in ("is_active",):
            if not isinstance(val, bool):
                raise InvalidIPCRequestError(f"Field '{key}' must be a boolean.")
        elif key == "limit":
            if isinstance(val, bool) or not isinstance(val, int) or val < 1 or val > 200:
                raise InvalidIPCRequestError("Field 'limit' must be an integer between 1 and 200.")
        elif key in ("role", "new_role"):
            if not isinstance(val, str) or val.strip().upper() not in _VALID_USER_ROLES:
                raise InvalidIPCRequestError(
                    f"Field '{key}' must be one of {sorted(_VALID_USER_ROLES)}."
                )
        elif key == "session_token" and action == "logout":
            if val is not None and (not isinstance(val, str) or len(val) > 512):
                raise InvalidIPCRequestError("Invalid session_token field.")
        else:
            if not isinstance(val, str) or len(val) > 512:
                raise InvalidIPCRequestError(f"Field '{key}' must be a bounded string.")
    return obj


class AuthIPCHandler:
    """Validates and dispatches narrow JSON IPC requests onto AuthService."""

    def __init__(self, auth_service: AuthService) -> None:
        self._svc = auth_service

    def handle_raw_request(self, raw_bytes: bytes) -> Dict[str, Any]:
        """Process one JSON request frame and return a sanitized response dict (never leaks secrets)."""
        try:
            req = validate_ipc_request(raw_bytes)
            action = req["action"]

            if action == "status":
                has_admin = self._svc.has_any_admin()
                return {
                    "ok": True,
                    "data": {
                        "has_admin": has_admin,
                        "bootstrap_required": not has_admin,
                        "bootstrap_secret_provisioned": self._svc.has_bootstrap_secret(),
                    },
                }

            if action == "bootstrap_initial_admin":
                user = self._svc.bootstrap_initial_admin(
                    username=req["username"],
                    password=req["password"],
                    confirm_password=req["confirm_password"],
                    bootstrap_secret=req["bootstrap_secret"],
                )
                return {"ok": True, "data": {"user": _serialize_user(user)}}

            if action == "authenticate":
                res: LoginResult = self._svc.authenticate(req["username"], req["password"])
                return {
                    "ok": True,
                    "data": {
                        "user": _serialize_user(res.user),
                        "session_token": res.session_token,
                        "session": _serialize_session(res.session),
                    },
                }

            if action == "validate_session":
                session = self._svc.validate_session(req["session_token"])
                return {"ok": True, "data": {"session": _serialize_session(session)}}

            if action == "logout":
                self._svc.logout(req["session_token"])
                return {"ok": True, "data": {"logged_out": True}}

            if action == "list_users":
                users = self._svc.list_users(req["actor_session_token"])
                return {"ok": True, "data": {"users": [_serialize_user(u) for u in users]}}

            if action == "list_audit_events":
                events = self._svc.list_audit_events(
                    req["actor_session_token"],
                    limit=req.get("limit", 50),
                )
                return {"ok": True, "data": {"events": [_serialize_event(e) for e in events]}}

            if action == "create_user":
                user = self._svc.create_user(
                    req["actor_session_token"],
                    username=req["username"],
                    password=req["password"],
                    confirm_password=req["confirm_password"],
                    role=UserRole(req.get("role", UserRole.USER.value)),
                    is_active=req.get("is_active", True),
                )
                return {"ok": True, "data": {"user": _serialize_user(user)}}

            if action == "set_user_active":
                user = self._svc.set_user_active(
                    req["actor_session_token"],
                    target_username=req["target_username"],
                    is_active=req["is_active"],
                )
                return {"ok": True, "data": {"user": _serialize_user(user)}}

            if action == "change_user_role":
                user = self._svc.change_user_role(
                    req["actor_session_token"],
                    target_username=req["target_username"],
                    new_role=UserRole(req["new_role"]),
                )
                return {"ok": True, "data": {"user": _serialize_user(user)}}

            if action == "reset_user_password":
                user = self._svc.reset_user_password(
                    req["actor_session_token"],
                    target_username=req["target_username"],
                    new_password=req["new_password"],
                    confirm_password=req["confirm_password"],
                )
                return {"ok": True, "data": {"user": _serialize_user(user)}}

            raise InvalidIPCRequestError("Unsupported IPC action.")
        except AuthError as err:
            code = "AUTH_ERROR"
            for exc_cls, mapped_code in _ERROR_CODE_MAP:
                if isinstance(err, exc_cls):
                    code = mapped_code
                    break
            return {"ok": False, "error": {"code": code, "message": str(err)}}
        except Exception:
            # Never leak stack traces, internal database paths, or system internals across IPC
            return {
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Authentication service could not process the request.",
                },
            }


def _wait_for_client_close(handle: Any, *, timeout_ms: int = 500) -> None:
    """Wait briefly in overlapped mode for a client to finish reading and close its handle."""
    event = win32event.CreateEvent(None, True, False, None)
    try:
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = event
        try:
            hr, _ = win32file.ReadFile(handle, 1, ov)
            if hr == 997:
                wait_rc = win32event.WaitForSingleObject(event, max(1, int(timeout_ms)))
                if wait_rc == win32event.WAIT_TIMEOUT:
                    try:
                        win32file.CancelIo(handle)
                    except Exception:
                        pass
                try:
                    win32file.GetOverlappedResult(handle, ov, True)
                except Exception:
                    pass
        except pywintypes.error:
            pass
    finally:
        win32file.CloseHandle(event)


def _overlapped_connect(handle: Any, stop_event: threading.Event) -> bool:
    """Wait for a Named Pipe client connection in interruptible overlapped mode."""
    event = win32event.CreateEvent(None, True, False, None)
    try:
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = event
        try:
            rc = win32pipe.ConnectNamedPipe(handle, ov)
            if rc in (0, 535):  # Connected immediately or ERROR_PIPE_CONNECTED
                return True
            if rc != 997:  # Unexpected non-pending Win32 return code
                raise OSError(f"Unexpected ConnectNamedPipe return code {rc}.")
        except pywintypes.error as err:
            if err.winerror == 535:  # ERROR_PIPE_CONNECTED
                return True
            if err.winerror != 997:  # ERROR_IO_PENDING
                raise

        while not stop_event.is_set():
            wait_rc = win32event.WaitForSingleObject(event, 50)
            if wait_rc == win32event.WAIT_OBJECT_0:
                win32file.GetOverlappedResult(handle, ov, False)
                return True
            if wait_rc != win32event.WAIT_TIMEOUT:
                raise OSError(f"Unexpected WaitForSingleObject result {wait_rc} during ConnectNamedPipe.")

        try:
            win32file.CancelIo(handle)
        except Exception:
            pass
        try:
            win32file.GetOverlappedResult(handle, ov, True)
        except Exception:
            pass
        return False
    finally:
        win32file.CloseHandle(event)


def _read_exact_pipe(
    handle: Any,
    count: int,
    *,
    timeout_ms: int = DEFAULT_IPC_TIMEOUT_MS,
    overlapped: bool = False,
) -> bytes:
    buf = bytearray()
    if not overlapped:
        while len(buf) < count:
            _, chunk = win32file.ReadFile(handle, count - len(buf))
            if not chunk:
                raise EOFError("Pipe closed while reading frame.")
            buf.extend(chunk)
        return bytes(buf)

    deadline = time.monotonic() + (max(1, int(timeout_ms)) / 1000.0)
    event = win32event.CreateEvent(None, True, False, None)
    try:
        while len(buf) < count:
            remaining_bytes = count - len(buf)
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise TimeoutError("IPC pipe read timed out.")
            win32event.ResetEvent(event)
            ov = pywintypes.OVERLAPPED()
            ov.hEvent = event
            try:
                hr, read_buf = win32file.ReadFile(handle, remaining_bytes, ov)
            except pywintypes.error as err:
                if err.winerror in (109, 232, 233):  # broken / no data / disconnected
                    raise EOFError("Pipe closed while reading frame.") from err
                raise

            if hr == 0:
                nread = int(ov.InternalHigh or win32file.GetOverlappedResult(handle, ov, False))
            elif hr == 234:  # ERROR_MORE_DATA (message pipe chunk completed synchronously)
                nread = int(ov.InternalHigh or len(read_buf))
            elif hr == 997:  # ERROR_IO_PENDING
                wait_rc = win32event.WaitForSingleObject(event, max(1, remaining_ms))
                if wait_rc == win32event.WAIT_TIMEOUT:
                    try:
                        win32file.CancelIo(handle)
                    except Exception:
                        pass
                    try:
                        win32file.GetOverlappedResult(handle, ov, True)
                    except Exception:
                        pass
                    raise TimeoutError("IPC pipe read timed out.")
                if wait_rc != win32event.WAIT_OBJECT_0:
                    raise OSError(f"Unexpected WaitForSingleObject result {wait_rc} during ReadFile.")
                try:
                    nread = win32file.GetOverlappedResult(handle, ov, False)
                except pywintypes.error as err:
                    if err.winerror == 234:  # ERROR_MORE_DATA
                        nread = int(ov.InternalHigh or len(read_buf))
                    elif err.winerror in (109, 232, 233):
                        raise EOFError("Pipe closed while reading frame.") from err
                    else:
                        raise
            else:
                raise OSError(f"Unexpected ReadFile result code {hr}.")

            if nread <= 0:
                raise EOFError("Pipe closed while reading frame.")
            buf.extend(bytes(read_buf[:nread]))
        return bytes(buf)
    finally:
        win32file.CloseHandle(event)


def read_framed_ipc_message(
    handle: Any,
    *,
    timeout_ms: int = DEFAULT_IPC_TIMEOUT_MS,
    overlapped: bool = False,
) -> bytes:
    """Read one bounded 4-byte length-prefixed message from a Windows handle."""
    header = _read_exact_pipe(handle, 4, timeout_ms=timeout_ms, overlapped=overlapped)
    (length,) = struct.unpack("!I", header)
    if length == 0 or length > MAX_IPC_MESSAGE_BYTES:
        raise InvalidIPCRequestError("IPC frame length out of allowed bounds.")
    return _read_exact_pipe(handle, length, timeout_ms=timeout_ms, overlapped=overlapped)


def write_framed_ipc_message(
    handle: Any,
    payload: Dict[str, Any],
    *,
    timeout_ms: int = DEFAULT_IPC_TIMEOUT_MS,
    overlapped: bool = False,
) -> None:
    """Write one bounded length-prefixed JSON response to a Windows handle."""
    frame = encode_ipc_frame(payload)
    if not overlapped:
        win32file.WriteFile(handle, frame)
        return

    deadline = time.monotonic() + (max(1, int(timeout_ms)) / 1000.0)
    event = win32event.CreateEvent(None, True, False, None)
    try:
        offset = 0
        while offset < len(frame):
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise TimeoutError("IPC pipe write timed out.")
            win32event.ResetEvent(event)
            ov = pywintypes.OVERLAPPED()
            ov.hEvent = event
            hr, written = win32file.WriteFile(handle, frame[offset:], ov)
            if hr == 0:
                nwritten = win32file.GetOverlappedResult(handle, ov, False) or int(written or 0)
            elif hr == 997:
                wait_rc = win32event.WaitForSingleObject(event, max(1, remaining_ms))
                if wait_rc == win32event.WAIT_TIMEOUT:
                    try:
                        win32file.CancelIo(handle)
                    except Exception:
                        pass
                    try:
                        win32file.GetOverlappedResult(handle, ov, True)
                    except Exception:
                        pass
                    raise TimeoutError("IPC pipe write timed out.")
                if wait_rc != win32event.WAIT_OBJECT_0:
                    raise OSError(f"Unexpected WaitForSingleObject result {wait_rc} during WriteFile.")
                nwritten = win32file.GetOverlappedResult(handle, ov, False)
            else:
                raise OSError(f"Unexpected WriteFile result code {hr}.")
            if nwritten <= 0:
                raise EOFError("Pipe closed while writing frame.")
            offset += int(nwritten)
    finally:
        win32file.CloseHandle(event)


class AuthPipeServer:
    """Bounded overlapped Windows Named Pipe server pool dispatching auth IPC requests."""

    def __init__(
        self,
        auth_service: AuthService,
        *,
        pipe_name: Optional[str] = None,
        server_sids: Optional[Sequence[str]] = None,
        client_sids: Optional[Sequence[str]] = None,
        max_workers: int = 8,
        max_instances: int = 16,
        io_timeout_ms: int = DEFAULT_IPC_TIMEOUT_MS,
    ) -> None:
        self.pipe_name = pipe_name or get_auth_pipe_name()
        self.handler = AuthIPCHandler(auth_service)
        self.server_sids = (
            tuple(server_sids)
            if server_sids is not None
            else (SID_SYSTEM, SID_ADMINISTRATORS, get_current_process_user_sid_str())
        )
        self.client_sids = (
            tuple(client_sids)
            if client_sids is not None
            else (SID_AUTHENTICATED_USERS, SID_USERS)
        )
        self.max_workers = max(1, min(16, int(max_workers)))
        self.max_instances = max(self.max_workers, int(max_instances))
        self.io_timeout_ms = max(50, int(io_timeout_ms))
        self._stop_event = threading.Event()
        self._handles_lock = threading.Lock()
        self._pipe_handles: List[Any] = []
        self._handled_lock = threading.Lock()
        self._handled_count = 0

    @property
    def _first_pipe_handle(self) -> Any:
        return self._pipe_handles[0] if self._pipe_handles else None

    def initialize_pipe_pool(self) -> List[Any]:
        """Pre-create and DACL-verify the bounded pool of overlapped pipe instances."""
        with self._handles_lock:
            if self._pipe_handles:
                return list(self._pipe_handles)
            created: List[Any] = []
            try:
                for idx in range(self.max_workers):
                    handle = create_secure_named_pipe(
                        self.pipe_name,
                        first_instance=(idx == 0),
                        overlapped=True,
                        max_instances=self.max_instances,
                        server_sids=self.server_sids,
                        client_sids=self.client_sids,
                        verify_dacl=True,
                    )
                    created.append(handle)
            except Exception:
                for h in created:
                    try:
                        win32file.CloseHandle(h)
                    except Exception:
                        pass
                raise
            self._pipe_handles = created
            return list(self._pipe_handles)

    def initialize_first_pipe(self) -> Any:
        """Create and DACL-verify the authoritative pipe pool and return handle 0."""
        return self.initialize_pipe_pool()[0]

    def _serve_single_handle(self, handle: Any, *, max_requests: Optional[int]) -> None:
        while not self._stop_event.is_set():
            if not _overlapped_connect(handle, self._stop_event):
                break

            try:
                raw_req = read_framed_ipc_message(
                    handle,
                    timeout_ms=self.io_timeout_ms,
                    overlapped=True,
                )
                resp = self.handler.handle_raw_request(raw_req)
                write_framed_ipc_message(
                    handle,
                    resp,
                    timeout_ms=self.io_timeout_ms,
                    overlapped=True,
                )
                _wait_for_client_close(handle, timeout_ms=min(500, self.io_timeout_ms))
            except (TimeoutError, EOFError):
                pass
            except Exception:
                try:
                    write_framed_ipc_message(
                        handle,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_REQUEST",
                                "message": "Invalid authentication IPC request.",
                            },
                        },
                        timeout_ms=min(500, self.io_timeout_ms),
                        overlapped=True,
                    )
                except Exception:
                    pass
            finally:
                try:
                    win32pipe.DisconnectNamedPipe(handle)
                except Exception:
                    pass

            with self._handled_lock:
                self._handled_count += 1
                if max_requests is not None and self._handled_count >= max_requests:
                    self._stop_event.set()
                    break

    def serve_forever(self, *, max_requests: Optional[int] = None) -> None:
        """Accept concurrent local Named Pipe clients via the bounded worker pool."""
        handles = self.initialize_pipe_pool()
        threads: List[threading.Thread] = []
        try:
            if len(handles) == 1:
                self._serve_single_handle(handles[0], max_requests=max_requests)
            else:
                for idx, handle in enumerate(handles):
                    t = threading.Thread(
                        target=self._serve_single_handle,
                        args=(handle,),
                        kwargs={"max_requests": max_requests},
                        name=f"se-ai-vsm-auth-pipe-{idx}",
                        daemon=True,
                    )
                    threads.append(t)
                    t.start()
                for t in threads:
                    t.join()
        finally:
            self.close()

    def stop(self) -> None:
        """Signal overlapped worker loop termination."""
        self._stop_event.set()

    def close(self) -> None:
        with self._handles_lock:
            handles = list(self._pipe_handles)
            self._pipe_handles = []
        if win32file is not None:
            for handle in handles:
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass


class NamedPipeAuthClient:
    """Unprivileged client delegating all auth/RBAC operations to the Windows service pipe."""

    def __init__(
        self,
        pipe_name: Optional[str] = None,
        *,
        timeout_ms: int = DEFAULT_IPC_TIMEOUT_MS,
        transport: Optional[Callable[[bytes], Dict[str, Any]]] = None,
    ) -> None:
        self.pipe_name = pipe_name or get_auth_pipe_name()
        self.timeout_ms = int(timeout_ms)
        self._transport = transport

    def _send(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        frame_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(frame_bytes) > MAX_IPC_MESSAGE_BYTES:
            raise InvalidIPCRequestError("Request payload exceeds maximum IPC size.")

        if self._transport is not None:
            resp = self._transport(frame_bytes)
        else:
            resp = self._send_over_named_pipe(payload)

        if not isinstance(resp, dict):
            raise AuthServiceUnavailableError("Malformed response from authentication service.")

        if not resp.get("ok"):
            err = resp.get("error") or {}
            code = str(err.get("code", "AUTH_ERROR"))
            msg = str(err.get("message", "Authentication service request failed."))
            exc_cls = _CODE_TO_ERROR.get(code, AuthError)
            raise exc_cls(msg)

        data = resp.get("data")
        if not isinstance(data, dict):
            raise AuthServiceUnavailableError("Malformed payload data from authentication service.")
        return data

    def _send_over_named_pipe(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if os.name != "nt" or win32file is None:
            raise AuthServiceUnavailableError(
                "Windows Named Pipe authentication client requires Windows."
            )

        desired_access = (
            ntsecuritycon.FILE_READ_DATA
            | ntsecuritycon.FILE_WRITE_DATA
            | win32con.SYNCHRONIZE
        )
        handle = None
        deadline = time.monotonic() + (max(50, self.timeout_ms) / 1000.0)
        try:
            while True:
                try:
                    handle = win32file.CreateFile(
                        self.pipe_name,
                        desired_access,
                        0,
                        None,
                        win32file.OPEN_EXISTING,
                        FILE_FLAG_OVERLAPPED,
                        None,
                    )
                    break
                except pywintypes.error as err:
                    if err.winerror == 231:  # ERROR_PIPE_BUSY
                        remaining_ms = int((deadline - time.monotonic()) * 1000)
                        if remaining_ms <= 0:
                            raise AuthServiceUnavailableError(
                                "SE-AI-VSM authentication service pipe remained busy past timeout."
                            ) from err
                        try:
                            win32pipe.WaitNamedPipe(self.pipe_name, min(remaining_ms, 250))
                        except pywintypes.error as wait_err:
                            # ERROR_SEM_TIMEOUT (121), ERROR_PIPE_BUSY (231), or transient
                            # ERROR_FILE_NOT_FOUND (2) while workers cycle Disconnect->Connect
                            if wait_err.winerror not in (2, 121, 231):
                                raise AuthServiceUnavailableError(
                                    "SE-AI-VSM authentication service is not running or unreachable."
                                ) from wait_err
                            time.sleep(0.01)
                        continue
                    raise AuthServiceUnavailableError(
                        "SE-AI-VSM authentication service is not running or unreachable."
                    ) from err

            remaining_io_ms = max(50, int((deadline - time.monotonic()) * 1000))
            write_framed_ipc_message(
                handle,
                payload,
                timeout_ms=remaining_io_ms,
                overlapped=True,
            )
            remaining_io_ms = max(50, int((deadline - time.monotonic()) * 1000))
            raw_resp = read_framed_ipc_message(
                handle,
                timeout_ms=remaining_io_ms,
                overlapped=True,
            )
            return json.loads(raw_resp.decode("utf-8"))
        except AuthError:
            raise
        except TimeoutError as exc:
            raise AuthServiceUnavailableError(
                "SE-AI-VSM authentication service request timed out."
            ) from exc
        except Exception as exc:
            raise AuthServiceUnavailableError(
                "SE-AI-VSM authentication service communication failed."
            ) from exc
        finally:
            if handle is not None:
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass

    def get_status(self) -> Dict[str, Any]:
        return self._send({"action": "status"})

    def has_any_admin(self) -> bool:
        return bool(self.get_status().get("has_admin", False))

    def is_bootstrap_required(self) -> bool:
        return bool(self.get_status().get("bootstrap_required", True))

    def has_bootstrap_secret(self) -> bool:
        return bool(self.get_status().get("bootstrap_secret_provisioned", False))

    def bootstrap_initial_admin(
        self,
        *,
        username: str,
        password: str,
        confirm_password: str,
        bootstrap_secret: str,
    ) -> UserRecord:
        data = self._send({
            "action": "bootstrap_initial_admin",
            "username": username,
            "password": password,
            "confirm_password": confirm_password,
            "bootstrap_secret": bootstrap_secret,
        })
        return _deserialize_user(data["user"])

    def authenticate(self, username: str, password: str) -> LoginResult:
        data = self._send({
            "action": "authenticate",
            "username": username,
            "password": password,
        })
        return LoginResult(
            user=_deserialize_user(data["user"]),
            session_token=str(data["session_token"]),
            session=_deserialize_session(data["session"]),
        )

    def validate_session(self, session_token: Optional[str]) -> AuthenticatedSession:
        if not isinstance(session_token, str) or not session_token.strip():
            raise AuthenticationError("Authentication required.")
        data = self._send({"action": "validate_session", "session_token": session_token})
        return _deserialize_session(data["session"])

    def logout(self, session_token: Optional[str]) -> None:
        if not isinstance(session_token, str) or not session_token.strip():
            return
        self._send({"action": "logout", "session_token": session_token})

    def list_users(self, actor_session_token: str) -> list[UserRecord]:
        data = self._send({"action": "list_users", "actor_session_token": actor_session_token})
        return [_deserialize_user(u) for u in data["users"]]

    def list_audit_events(self, actor_session_token: str, limit: int = 50) -> list[AuthEvent]:
        data = self._send({
            "action": "list_audit_events",
            "actor_session_token": actor_session_token,
            "limit": int(limit),
        })
        return [_deserialize_event(e) for e in data["events"]]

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
        data = self._send({
            "action": "create_user",
            "actor_session_token": actor_session_token,
            "username": username,
            "password": password,
            "confirm_password": confirm_password,
            "role": UserRole(role).value,
            "is_active": bool(is_active),
        })
        return _deserialize_user(data["user"])

    def set_user_active(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        is_active: bool,
    ) -> UserRecord:
        data = self._send({
            "action": "set_user_active",
            "actor_session_token": actor_session_token,
            "target_username": target_username,
            "is_active": bool(is_active),
        })
        return _deserialize_user(data["user"])

    def change_user_role(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        new_role: UserRole,
    ) -> UserRecord:
        data = self._send({
            "action": "change_user_role",
            "actor_session_token": actor_session_token,
            "target_username": target_username,
            "new_role": UserRole(new_role).value,
        })
        return _deserialize_user(data["user"])

    def reset_user_password(
        self,
        actor_session_token: str,
        *,
        target_username: str,
        new_password: str,
        confirm_password: str,
    ) -> UserRecord:
        data = self._send({
            "action": "reset_user_password",
            "actor_session_token": actor_session_token,
            "target_username": target_username,
            "new_password": new_password,
            "confirm_password": confirm_password,
        })
        return _deserialize_user(data["user"])
