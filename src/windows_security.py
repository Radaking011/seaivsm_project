"""Windows security descriptor, SID-based DACL verification, and Named Pipe helpers.

Provides defense-in-depth Windows NTFS and Named Pipe security enforcement
using pywin32 (``win32security``, ``win32pipe``, ``win32file``, ``ntsecuritycon``)
for the privilege-separated SE-AI-VSM authentication service.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.auth import PipeSecurityError, StorageSecurityError
from src.config import APP_USER_PRINCIPALS_ENV_VAR

try:
    if os.name != "nt":
        raise ImportError
    import ntsecuritycon
    import pywintypes
    import win32con
    import win32file
    import win32pipe
    import win32security
except ImportError:  # pragma: no cover - non-Windows placeholder types
    ntsecuritycon = None  # type: ignore[assignment]
    pywintypes = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]
    win32file = None  # type: ignore[assignment]
    win32pipe = None  # type: ignore[assignment]
    win32security = None  # type: ignore[assignment]


# Well-known Windows SIDs
SID_EVERYONE = "S-1-1-0"
SID_ANONYMOUS = "S-1-5-7"
SID_AUTHENTICATED_USERS = "S-1-5-11"
SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRATORS = "S-1-5-32-544"
SID_USERS = "S-1-5-32-545"
SID_GUESTS = "S-1-5-32-546"

DISALLOWED_STORAGE_SIDS = frozenset({
    SID_EVERYONE,
    SID_ANONYMOUS,
    SID_AUTHENTICATED_USERS,
    SID_USERS,
    SID_GUESTS,
})

# Named Pipe Windows constants
FILE_FLAG_FIRST_PIPE_INSTANCE = (
    getattr(win32pipe, "FILE_FLAG_FIRST_PIPE_INSTANCE", 0x00080000)
    if os.name == "nt"
    else 0x00080000
)
FILE_FLAG_OVERLAPPED = (
    getattr(win32file, "FILE_FLAG_OVERLAPPED", 0x40000000)
    if os.name == "nt"
    else 0x40000000
)
PIPE_REJECT_REMOTE_CLIENTS = (
    getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 0x00000008)
    if os.name == "nt"
    else 0x00000008
)
DEFAULT_AUTH_SERVICE_ACCOUNT = "NT SERVICE\\SE_AI_VSM_Auth"

# On Windows Named Pipes, FILE_APPEND_DATA (0x4) aliases FILE_CREATE_PIPE_INSTANCE (0x4),
# and FILE_GENERIC_WRITE includes FILE_APPEND_DATA! Never grant clients FILE_GENERIC_WRITE
# or FILE_CREATE_PIPE_INSTANCE.
FILE_CREATE_PIPE_INSTANCE_BIT = 0x00000004
if ntsecuritycon is not None and win32security is not None:
    CLIENT_PIPE_ACCESS_MASK = (
        ntsecuritycon.FILE_READ_DATA
        | ntsecuritycon.FILE_WRITE_DATA
        | ntsecuritycon.FILE_READ_ATTRIBUTES
        | win32con.SYNCHRONIZE
    )
    SERVER_PIPE_ACCESS_MASK = ntsecuritycon.FILE_ALL_ACCESS
    DISALLOWED_CLIENT_PIPE_BITS = (
        FILE_CREATE_PIPE_INSTANCE_BIT
        | ntsecuritycon.FILE_GENERIC_WRITE
        | win32con.GENERIC_WRITE
        | win32con.GENERIC_ALL
        | win32con.WRITE_DAC
        | win32con.WRITE_OWNER
        | win32con.DELETE
    )
    STORAGE_FULL_ACCESS_MASK = ntsecuritycon.FILE_ALL_ACCESS
    INSTALL_READ_EXECUTE_MASK = (
        ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_GENERIC_EXECUTE
    )
    DISALLOWED_INSTALL_WRITE_BITS = (
        ntsecuritycon.FILE_WRITE_DATA
        | ntsecuritycon.FILE_APPEND_DATA
        | ntsecuritycon.FILE_WRITE_EA
        | ntsecuritycon.FILE_WRITE_ATTRIBUTES
        | ntsecuritycon.FILE_DELETE_CHILD
        | win32con.DELETE
        | win32con.WRITE_DAC
        | win32con.WRITE_OWNER
        | win32con.GENERIC_WRITE
        | win32con.GENERIC_ALL
    )
    CONFIG_DIR_READ_TRAVERSE_MASK = (
        ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_EXECUTE
    )
    CONFIG_FILE_READ_MASK = ntsecuritycon.FILE_GENERIC_READ
    DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS = (
        DISALLOWED_INSTALL_WRITE_BITS | ntsecuritycon.FILE_EXECUTE
    )
else:  # pragma: no cover
    CLIENT_PIPE_ACCESS_MASK = 0x100083
    SERVER_PIPE_ACCESS_MASK = 0x1F01FF
    DISALLOWED_CLIENT_PIPE_BITS = 0x10004 | 0x40000000 | 0x10000000 | 0x40000 | 0x80000 | 0x10000
    STORAGE_FULL_ACCESS_MASK = 0x1F01FF
    INSTALL_READ_EXECUTE_MASK = 0x001200A9
    DISALLOWED_INSTALL_WRITE_BITS = 0x500DF0D6
    CONFIG_DIR_READ_TRAVERSE_MASK = 0x001200A9
    CONFIG_FILE_READ_MASK = 0x00120089
    DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS = 0x500DF0F6


@dataclass(frozen=True)
class AceRecord:
    """Normalized representation of a Windows ACE for verification and testing."""

    ace_type: int
    ace_flags: int
    access_mask: int
    sid_str: str


@dataclass(frozen=True)
class DaclSnapshot:
    """Captured security descriptor control + ACE list for effective DACL verification."""

    is_protected: bool
    has_dacl: bool
    aces: Tuple[AceRecord, ...]


def _require_windows_pywin32() -> None:
    if os.name != "nt" or win32security is None:
        raise StorageSecurityError("Windows security enforcement requires Windows + pywin32.")


def resolve_account_sid_str(account_name: str) -> str:
    """Resolve a Windows account name (e.g. 'NT SERVICE\\SE_AI_VSM_Auth') or SID string to SID text."""
    _require_windows_pywin32()
    if account_name.upper().startswith("S-1-"):
        sid = win32security.ConvertStringSidToSid(account_name)
        return str(win32security.ConvertSidToStringSid(sid))
    sid, _, _ = win32security.LookupAccountName(None, account_name)
    return str(win32security.ConvertSidToStringSid(sid))


def get_current_process_user_sid_str() -> str:
    """Return the SID string of the current Windows process token user."""
    _require_windows_pywin32()
    token = win32security.OpenProcessToken(
        win32file.GetCurrentProcess(), win32con.TOKEN_QUERY
    ) if hasattr(win32file, "GetCurrentProcess") else win32security.OpenProcessToken(
        -1, win32con.TOKEN_QUERY
    )
    user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    return str(win32security.ConvertSidToStringSid(user_sid))


def snapshot_from_win32_sd(sd: Any) -> DaclSnapshot:
    """Convert a pywin32 PySECURITY_DESCRIPTOR into a normalized DaclSnapshot."""
    _require_windows_pywin32()
    control_flags, _ = sd.GetSecurityDescriptorControl()
    is_protected = bool(control_flags & win32security.SE_DACL_PROTECTED)
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        return DaclSnapshot(is_protected=is_protected, has_dacl=False, aces=())

    records: List[AceRecord] = []
    for idx in range(dacl.GetAceCount()):
        (ace_type, ace_flags), mask, sid = dacl.GetAce(idx)
        sid_str = str(win32security.ConvertSidToStringSid(sid))
        records.append(
            AceRecord(
                ace_type=int(ace_type),
                ace_flags=int(ace_flags),
                access_mask=int(mask),
                sid_str=sid_str,
            )
        )
    return DaclSnapshot(is_protected=is_protected, has_dacl=True, aces=tuple(records))


def read_file_dacl_snapshot(target_path: Path) -> DaclSnapshot:
    """Read actual Windows filesystem DACL on a file or directory."""
    _require_windows_pywin32()
    sd = win32security.GetNamedSecurityInfo(
        str(target_path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION,
    )
    return snapshot_from_win32_sd(sd)


def read_pipe_dacl_snapshot(pipe_handle: Any) -> DaclSnapshot:
    """Read actual Windows kernel DACL on an open Named Pipe handle."""
    _require_windows_pywin32()
    sd = win32security.GetSecurityInfo(
        pipe_handle,
        win32security.SE_KERNEL_OBJECT,
        win32security.DACL_SECURITY_INFORMATION,
    )
    return snapshot_from_win32_sd(sd)


def verify_storage_dacl_snapshot(
    snapshot: DaclSnapshot,
    *,
    required_sids: Iterable[str],
    allowed_sids: Optional[Iterable[str]] = None,
    require_inheritance_flags: bool = False,
    target_label: str = "storage",
) -> None:
    """Verify a DaclSnapshot enforces strict SID-only protected access (fail closed)."""
    required_set = set(required_sids)
    allowed_set = set(allowed_sids) if allowed_sids is not None else set(required_set)

    if not snapshot.has_dacl or not snapshot.aces:
        raise StorageSecurityError(
            f"Security verification failed for {target_label}: missing or empty DACL."
        )
    if not snapshot.is_protected:
        raise StorageSecurityError(
            f"Security verification failed for {target_label}: DACL inheritance is not protected."
        )

    inherited_flag = getattr(win32security, "INHERITED_ACE", 0x10) if win32security else 0x10
    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0) if win32security else 0
    oi_ci_flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if win32security is not None
        else 0x3
    )

    seen_sids: set[str] = set()
    for ace in snapshot.aces:
        if ace.ace_type != allowed_ace_type:
            raise StorageSecurityError(
                f"Security verification failed for {target_label}: unexpected ACE type {ace.ace_type}."
            )
        if ace.ace_flags & inherited_flag:
            raise StorageSecurityError(
                f"Security verification failed for {target_label}: inherited ACE detected for {ace.sid_str}."
            )
        if ace.sid_str in DISALLOWED_STORAGE_SIDS:
            raise StorageSecurityError(
                f"Security verification failed for {target_label}: disallowed principal SID {ace.sid_str}."
            )
        if ace.sid_str not in allowed_set:
            raise StorageSecurityError(
                f"Security verification failed for {target_label}: unauthorized SID {ace.sid_str}."
            )
        if require_inheritance_flags and (ace.ace_flags & oi_ci_flags) != oi_ci_flags:
            raise StorageSecurityError(
                f"Security verification failed for {target_label}: missing OI/CI inheritance flags for {ace.sid_str}."
            )
        seen_sids.add(ace.sid_str)

    missing = required_set - seen_sids
    if missing:
        raise StorageSecurityError(
            f"Security verification failed for {target_label}: missing required SIDs {sorted(missing)}."
        )


def set_protected_storage_dacl(
    target_path: Path,
    *,
    allowed_sids: Sequence[str],
    is_directory: bool,
) -> None:
    """Apply an explicit protected DACL directly via SetNamedSecurityInfo (never broad /reset)."""
    _require_windows_pywin32()
    dacl = win32security.ACL()
    flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if is_directory
        else 0
    )
    for sid_str in allowed_sids:
        sid = win32security.ConvertStringSidToSid(sid_str)
        if flags:
            dacl.AddAccessAllowedAceEx(
                win32security.ACL_REVISION,
                flags,
                STORAGE_FULL_ACCESS_MASK,
                sid,
            )
        else:
            dacl.AddAccessAllowedAce(
                win32security.ACL_REVISION,
                STORAGE_FULL_ACCESS_MASK,
                sid,
            )

    win32security.SetNamedSecurityInfo(
        str(target_path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        dacl,
        None,
    )


def auth_db_sidecar_paths(db_path: Path) -> Tuple[Path, ...]:
    """Return existing authentication DB and SQLite sidecar files (WAL, SHM, journal)."""
    candidates = [
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
        Path(f"{db_path}-journal"),
    ]
    return tuple(p for p in candidates if p.exists())


def harden_and_verify_auth_storage(
    auth_dir: Path,
    db_path: Path,
    *,
    service_sid: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply and verify protected SID-only DACLs on auth directory and DB/WAL/SHM/journal files."""
    _require_windows_pywin32()
    auth_dir.mkdir(parents=True, exist_ok=True)
    effective_service_sid = service_sid or get_current_process_user_sid_str()
    required_sids = tuple(dict.fromkeys([SID_SYSTEM, SID_ADMINISTRATORS, effective_service_sid]))

    set_protected_storage_dacl(auth_dir, allowed_sids=required_sids, is_directory=True)
    dir_snap = read_file_dacl_snapshot(auth_dir)
    verify_storage_dacl_snapshot(
        dir_snap,
        required_sids=required_sids,
        require_inheritance_flags=True,
        target_label=str(auth_dir),
    )

    verified_files: List[str] = []
    for sidecar in auth_db_sidecar_paths(db_path):
        set_protected_storage_dacl(sidecar, allowed_sids=required_sids, is_directory=False)
        file_snap = read_file_dacl_snapshot(sidecar)
        verify_storage_dacl_snapshot(
            file_snap,
            required_sids=required_sids,
            require_inheritance_flags=False,
            target_label=str(sidecar),
        )
        verified_files.append(sidecar.name)

    return {
        "verified": True,
        "required_sids": list(required_sids),
        "verified_files": verified_files,
    }


def harden_and_verify_bootstrap_secret(
    bootstrap_dir: Path,
    secret_file: Path,
    *,
    installer_sid: Optional[str] = None,
) -> Dict[str, Any]:
    """Protect bootstrap secret directory and file strictly for SYSTEM + Administrators (+ installer)."""
    _require_windows_pywin32()
    bootstrap_dir.mkdir(parents=True, exist_ok=True)
    sids = [SID_SYSTEM, SID_ADMINISTRATORS]
    if installer_sid:
        sids.append(installer_sid)
    required_sids = tuple(dict.fromkeys(sids))

    set_protected_storage_dacl(bootstrap_dir, allowed_sids=required_sids, is_directory=True)
    verify_storage_dacl_snapshot(
        read_file_dacl_snapshot(bootstrap_dir),
        required_sids=required_sids,
        require_inheritance_flags=True,
        target_label=str(bootstrap_dir),
    )
    if secret_file.exists():
        set_protected_storage_dacl(secret_file, allowed_sids=required_sids, is_directory=False)
        verify_storage_dacl_snapshot(
            read_file_dacl_snapshot(secret_file),
            required_sids=required_sids,
            require_inheritance_flags=False,
            target_label=str(secret_file),
        )
    return {"verified": True, "required_sids": list(required_sids)}


def build_auth_pipe_security_attributes(
    *,
    server_sids: Optional[Sequence[str]] = None,
    client_sids: Optional[Sequence[str]] = None,
) -> Tuple[Any, Tuple[str, ...], Tuple[str, ...]]:
    """Build explicit protected SECURITY_ATTRIBUTES for \\\\.\\pipe\\SE_AI_VSM_Auth.

    Grants server principals FILE_ALL_ACCESS and ordinary local client principals
    strictly FILE_READ_DATA | FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | SYNCHRONIZE
    (omitting FILE_CREATE_PIPE_INSTANCE / FILE_APPEND_DATA and FILE_GENERIC_WRITE).
    """
    _require_windows_pywin32()
    if server_sids is None:
        server_sids = (SID_SYSTEM, SID_ADMINISTRATORS, get_current_process_user_sid_str())
    resolved_server = tuple(dict.fromkeys(server_sids))

    if client_sids is None:
        client_sids = (SID_AUTHENTICATED_USERS, SID_USERS)
    resolved_client = tuple(s for s in dict.fromkeys(client_sids) if s not in resolved_server)

    # Assert at construction time that CLIENT_PIPE_ACCESS_MASK excludes FILE_CREATE_PIPE_INSTANCE (0x4)
    if CLIENT_PIPE_ACCESS_MASK & FILE_CREATE_PIPE_INSTANCE_BIT:
        raise PipeSecurityError("Client pipe mask must never include FILE_CREATE_PIPE_INSTANCE.")
    if (CLIENT_PIPE_ACCESS_MASK & ntsecuritycon.FILE_GENERIC_WRITE) == ntsecuritycon.FILE_GENERIC_WRITE:
        raise PipeSecurityError("Client pipe mask must never grant FILE_GENERIC_WRITE.")

    sd = win32security.SECURITY_DESCRIPTOR()
    dacl = win32security.ACL()

    for sid_str in resolved_server:
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION,
            SERVER_PIPE_ACCESS_MASK,
            win32security.ConvertStringSidToSid(sid_str),
        )
    for sid_str in resolved_client:
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION,
            CLIENT_PIPE_ACCESS_MASK,
            win32security.ConvertStringSidToSid(sid_str),
        )

    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    # Mark DACL protected so nothing inherits unexpectedly
    sd.SetSecurityDescriptorControl(
        win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED
    )

    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = False
    return sa, resolved_server, resolved_client


def verify_pipe_dacl_snapshot(
    snapshot: DaclSnapshot,
    *,
    allowed_server_sids: Iterable[str],
    allowed_client_sids: Iterable[str],
) -> None:
    """Verify Named Pipe kernel DACL blocks client pipe-instance creation and unknown principals."""
    server_set = set(allowed_server_sids)
    client_set = set(allowed_client_sids)
    all_allowed = server_set | client_set

    if not snapshot.has_dacl or not snapshot.aces:
        raise PipeSecurityError("Named Pipe security verification failed: missing or empty DACL.")

    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0) if win32security else 0
    seen_server: set[str] = set()
    seen_client: set[str] = set()

    for ace in snapshot.aces:
        if ace.ace_type != allowed_ace_type:
            raise PipeSecurityError(
                f"Named Pipe verification failed: unexpected ACE type {ace.ace_type}."
            )
        if ace.sid_str in (SID_EVERYONE, SID_ANONYMOUS, SID_GUESTS):
            raise PipeSecurityError(
                f"Named Pipe verification failed: disallowed SID {ace.sid_str} in pipe DACL."
            )
        if ace.sid_str not in all_allowed:
            raise PipeSecurityError(
                f"Named Pipe verification failed: unexpected SID {ace.sid_str} in pipe DACL."
            )
        if ace.sid_str in client_set:
            if ace.access_mask & FILE_CREATE_PIPE_INSTANCE_BIT:
                raise PipeSecurityError(
                    f"Named Pipe verification failed: client SID {ace.sid_str} holds FILE_CREATE_PIPE_INSTANCE!"
                )
            if (ace.access_mask & ntsecuritycon.FILE_GENERIC_WRITE) == ntsecuritycon.FILE_GENERIC_WRITE if ntsecuritycon else False:
                raise PipeSecurityError(
                    f"Named Pipe verification failed: client SID {ace.sid_str} holds FILE_GENERIC_WRITE!"
                )
            disallowed_extra = ace.access_mask & ~CLIENT_PIPE_ACCESS_MASK
            if disallowed_extra:
                raise PipeSecurityError(
                    f"Named Pipe verification failed: client SID {ace.sid_str} has excess rights {hex(disallowed_extra)}."
                )
            seen_client.add(ace.sid_str)
        else:
            seen_server.add(ace.sid_str)

    if not seen_server >= server_set:
        raise PipeSecurityError(
            f"Named Pipe verification failed: missing server SIDs {sorted(server_set - seen_server)}."
        )
    if client_set and not seen_client >= client_set:
        raise PipeSecurityError(
            f"Named Pipe verification failed: missing client SIDs {sorted(client_set - seen_client)}."
        )


def create_secure_named_pipe(
    pipe_name: str,
    *,
    first_instance: bool = True,
    overlapped: bool = False,
    max_instances: int = 16,
    buffer_size: int = 65536,
    server_sids: Optional[Sequence[str]] = None,
    client_sids: Optional[Sequence[str]] = None,
    verify_dacl: bool = True,
) -> Any:
    """Create a local-only Named Pipe with verified explicit DACL and fail-closed checks."""
    _require_windows_pywin32()
    sa, resolved_server, resolved_client = build_auth_pipe_security_attributes(
        server_sids=server_sids,
        client_sids=client_sids,
    )
    open_mode = win32pipe.PIPE_ACCESS_DUPLEX
    if first_instance:
        open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE
    if overlapped:
        open_mode |= FILE_FLAG_OVERLAPPED
    pipe_mode = (
        win32pipe.PIPE_TYPE_MESSAGE
        | win32pipe.PIPE_READMODE_MESSAGE
        | win32pipe.PIPE_WAIT
        | PIPE_REJECT_REMOTE_CLIENTS
    )

    handle = win32pipe.CreateNamedPipe(
        pipe_name,
        open_mode,
        pipe_mode,
        max_instances,
        buffer_size,
        buffer_size,
        5000,
        sa,
    )
    try:
        if verify_dacl:
            snap = read_pipe_dacl_snapshot(handle)
            verify_pipe_dacl_snapshot(
                snap,
                allowed_server_sids=resolved_server,
                allowed_client_sids=resolved_client,
            )
        return handle
    except Exception:
        try:
            win32file.CloseHandle(handle)
        except Exception:
            pass
        raise


def resolve_strict_service_sid(account_name: str = DEFAULT_AUTH_SERVICE_ACCOUNT) -> str:
    """Resolve the dedicated Windows service SID strictly with zero interactive fallback."""
    _require_windows_pywin32()
    if not isinstance(account_name, str) or not account_name.strip():
        raise StorageSecurityError("Service account name must be non-empty.")
    cleaned = account_name.strip()
    try:
        sid_str = resolve_account_sid_str(cleaned)
    except Exception as exc:
        raise StorageSecurityError(
            f"Unable to resolve Windows service SID for {cleaned!r}: {exc}. "
            "Install or register the SE_AI_VSM_Auth Windows service before running service checks."
        ) from exc
    if cleaned.upper().startswith("NT SERVICE\\") and not sid_str.upper().startswith("S-1-5-80-"):
        raise StorageSecurityError(
            f"Resolved unexpected non-service SID {sid_str!r} for service account {cleaned!r}."
        )
    return sid_str


def verify_running_process_identity(expected_sid: str) -> str:
    """Verify the current Windows process runs strictly under expected_sid."""
    _require_windows_pywin32()
    actual_sid = get_current_process_user_sid_str()
    if actual_sid.upper() != str(expected_sid).strip().upper():
        raise StorageSecurityError(
            f"Service process identity verification failed: expected SID {expected_sid}, "
            f"actual SID {actual_sid}."
        )
    return actual_sid


def verify_runtime_sidecar_dacl(
    auth_dir: Path,
    db_path: Path,
    *,
    service_sid: str,
) -> Dict[str, Any]:
    """Verify protected parent auth_dir DACL and runtime DB/WAL/SHM/journal sidecar DACLs."""
    _require_windows_pywin32()
    required_sids = tuple(dict.fromkeys([SID_SYSTEM, SID_ADMINISTRATORS, service_sid]))
    required_set = set(required_sids)
    dir_snap = read_file_dacl_snapshot(auth_dir)
    verify_storage_dacl_snapshot(
        dir_snap,
        required_sids=required_sids,
        require_inheritance_flags=True,
        target_label=str(auth_dir),
    )

    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0)
    verified_files: List[str] = []
    for sidecar in auth_db_sidecar_paths(db_path):
        snap = read_file_dacl_snapshot(sidecar)
        if not snap.has_dacl or not snap.aces:
            raise StorageSecurityError(
                f"Runtime sidecar verification failed for {sidecar}: missing or empty DACL."
            )
        seen: set[str] = set()
        for ace in snap.aces:
            if ace.ace_type != allowed_ace_type:
                raise StorageSecurityError(
                    f"Runtime sidecar verification failed for {sidecar}: unexpected ACE type {ace.ace_type}."
                )
            if ace.sid_str in DISALLOWED_STORAGE_SIDS:
                raise StorageSecurityError(
                    f"Runtime sidecar verification failed for {sidecar}: disallowed SID {ace.sid_str}."
                )
            if ace.sid_str not in required_set:
                raise StorageSecurityError(
                    f"Runtime sidecar verification failed for {sidecar}: unauthorized SID {ace.sid_str}."
                )
            seen.add(ace.sid_str)
        missing = required_set - seen
        if missing:
            raise StorageSecurityError(
                f"Runtime sidecar verification failed for {sidecar}: missing SIDs {sorted(missing)}."
            )
        verified_files.append(sidecar.name)

    return {
        "verified": True,
        "required_sids": list(required_sids),
        "verified_files": verified_files,
    }


def _normalized_windows_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def is_user_profile_path(path: Path) -> bool:
    """Return True if path resides inside a Windows user profile or AppData tree."""
    normalized = _normalized_windows_path(path)
    for env_key in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            root = os.path.normcase(os.path.abspath(raw)).rstrip("\\/")
            if normalized == root or normalized.startswith(root + "\\") or normalized.startswith(root + "/"):
                return True
    lower = normalized.replace("/", "\\")
    if "\\appdata\\local\\" in lower or "\\appdata\\roaming\\" in lower:
        return True
    parts = [part for part in lower.split("\\") if part]
    if "users" in parts:
        users_idx = parts.index("users")
        # Any path inside C:\Users\<username>\... except Public
        if len(parts) > users_idx + 1 and parts[users_idx + 1] not in ("public", "default", "all users"):
            return True
    return False


def _read_pyvenv_home(venv_root: Path) -> Optional[Path]:
    cfg_path = venv_root / "pyvenv.cfg"
    if not cfg_path.is_file():
        return None
    for line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() == "home" and value.strip():
            return Path(value.strip())
    return None


def validate_machine_wide_python_runtime(
    python_exe: Path,
    *,
    allow_user_profile_python: bool = False,
) -> Dict[str, Any]:
    """Reject user-profile/AppData base Python runtimes before Windows service registration."""
    resolved_exe = Path(python_exe).resolve()
    if not resolved_exe.is_file():
        raise StorageSecurityError(f"Python executable does not exist: {resolved_exe}")

    venv_root = resolved_exe.parent.parent if resolved_exe.parent.name.lower() == "scripts" else resolved_exe.parent
    pyvenv_home = _read_pyvenv_home(venv_root)
    base_prefix: Optional[Path] = pyvenv_home
    if _normalized_windows_path(resolved_exe) == _normalized_windows_path(Path(sys.executable)):
        base_prefix = Path(sys.base_prefix).resolve()

    candidates: List[Tuple[str, Path]] = []
    if base_prefix is not None:
        candidates.append(("base_prefix", base_prefix))
    if pyvenv_home is not None:
        candidates.append(("pyvenv.cfg home", pyvenv_home))

    if not candidates:
        candidates.append(("python_home", resolved_exe.parent))

    if not allow_user_profile_python:
        for label, candidate in candidates:
            if is_user_profile_path(candidate):
                raise StorageSecurityError(
                    f"Unsupported user-profile Python base runtime detected ({label}={candidate}). "
                    "NT SERVICE\\SE_AI_VSM_Auth cannot reliably access private %LOCALAPPDATA% or "
                    "user-profile Python installations. Install Python machine-wide "
                    "(e.g. C:\\Program Files\\Python312) and recreate .venv."
                )

    return {
        "python_exe": str(resolved_exe),
        "venv_root": str(venv_root),
        "base_prefix": str(base_prefix) if base_prefix is not None else None,
        "pyvenv_home": str(pyvenv_home) if pyvenv_home is not None else None,
        "machine_wide_verified": True,
    }


def find_pywin32_service_artifacts(venv_root: Path) -> Dict[str, Optional[Path]]:
    """Locate pythonservice.exe and mandatory/optional pywin32 DLLs inside venv_root."""
    resolved_venv = Path(venv_root).resolve()
    service_exe_candidates = [
        resolved_venv / "Scripts" / "pythonservice.exe",
        resolved_venv / "pythonservice.exe",
        resolved_venv / "Lib" / "site-packages" / "win32" / "pythonservice.exe",
    ]
    service_exe = next((p for p in service_exe_candidates if p.is_file()), None)
    if service_exe is None:
        raise StorageSecurityError(
            f"pywin32 pythonservice.exe was not found inside virtual environment {resolved_venv}."
        )

    search_dirs = [
        resolved_venv / "Scripts",
        resolved_venv / "Lib" / "site-packages" / "pywin32_system32",
        resolved_venv,
    ]

    def _find_dll(prefix: str, *, required: bool) -> Optional[Path]:
        for directory in search_dirs:
            if not directory.is_dir():
                continue
            matches = sorted(directory.glob(f"{prefix}*.dll"))
            if matches:
                return matches[0]
        if required:
            raise StorageSecurityError(
                f"Required pywin32 runtime DLL ({prefix}*.dll) was not found inside {resolved_venv}."
            )
        return None

    return {
        "service_exe": service_exe,
        "pywintypes_dll": _find_dll("pywintypes", required=True),
        # pythoncom*.dll is NOT imported by pythonservice.exe or servicemanager.pyd;
        # treat as optional so staging succeeds without inventing unused dependencies.
        "pythoncom_dll": _find_dll("pythoncom", required=False),
    }


def stage_pywin32_service_runtime(venv_root: Path) -> Dict[str, Optional[str]]:
    """Stage pythonservice.exe and pywin32 DLLs inside venv_root\\Scripts without modifying host Python."""
    resolved_venv = Path(venv_root).resolve()
    artifacts = find_pywin32_service_artifacts(resolved_venv)
    scripts_dir = resolved_venv / "Scripts"
    if not scripts_dir.is_dir():
        raise StorageSecurityError(
            f"Virtual environment Scripts directory not found: {scripts_dir}"
        )

    staged: Dict[str, Optional[str]] = {}
    for key, src_path in artifacts.items():
        if src_path is None:
            staged[key] = None
            continue
        dest_path = scripts_dir / src_path.name
        if src_path.resolve() != dest_path.resolve():
            needs_copy = (
                not dest_path.exists()
                or dest_path.stat().st_size != src_path.stat().st_size
            )
            if needs_copy:
                shutil.copy2(src_path, dest_path)
        staged[key] = str(dest_path)
    return staged


_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_NON_SECRET_ENV_SUFFIXES = (".example", ".sample", ".template")
_EXCLUDED_SECRET_SCAN_DIRS = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "tests",
})


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symbolic link or Windows NTFS reparse point/junction."""
    try:
        if os.path.islink(path) or path.is_symlink():
            return True
        if os.name == "nt" and win32file is not None and os.path.lexists(path):
            attrs = win32file.GetFileAttributes(str(path))
            if attrs != -1 and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
                return True
    except OSError:
        return True
    return False


def _assert_safe_subtree_path(target: Path, *, root: Path) -> Path:
    """Verify target contains zero symlinks/reparse points and resolves inside root."""
    if _is_reparse_or_symlink(root):
        raise StorageSecurityError(
            f"Security verification failed: reparse point or symlink rejected at {root}."
        )
    abs_root = Path(os.path.abspath(str(root)))
    abs_target = Path(os.path.abspath(str(target)))
    try:
        rel_parts = abs_target.relative_to(abs_root).parts
    except ValueError as exc:
        raise StorageSecurityError(
            f"Security verification failed: path {target} escapes root {root}."
        ) from exc

    cur = abs_root
    for part in rel_parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise StorageSecurityError(
                f"Security verification failed: reparse point or symlink rejected at {cur}."
            )

    resolved_root = abs_root.resolve()
    resolved_target = abs_target.resolve()
    if resolved_target != resolved_root and not resolved_target.is_relative_to(resolved_root):
        raise StorageSecurityError(
            f"Security verification failed: resolved path {resolved_target} escapes root {resolved_root}."
        )
    return resolved_target


def resolve_authorized_app_principals(
    principals: Optional[Sequence[str]] = None,
) -> Tuple[str, ...]:
    """Resolve explicitly configured interactive app-user SIDs; never guess BUILTIN\\Users."""
    _require_windows_pywin32()
    raw_items: List[str] = []
    if principals is not None:
        raw_items = [str(p).strip() for p in principals if str(p).strip()]
    else:
        raw_env = os.environ.get(APP_USER_PRINCIPALS_ENV_VAR, "").strip()
        if raw_env:
            for chunk in raw_env.replace(";", ",").split(","):
                cleaned = chunk.strip()
                if cleaned:
                    raw_items.append(cleaned)

    if not raw_items:
        raise StorageSecurityError(
            "No authorized interactive application-user group or principal was configured for "
            "external PostgreSQL configuration (%PROGRAMDATA%\\SE-AI-VSM\\config\\.env). "
            "Do not grant BUILTIN\\Users, Authenticated Users, or Everyone by default. "
            f"Configure a dedicated group or explicit accounts via {APP_USER_PRINCIPALS_ENV_VAR} "
            "or --app-users before provisioning external config ACLs."
        )

    resolved_sids: List[str] = []
    for item in raw_items:
        try:
            sid_str = resolve_account_sid_str(item)
        except Exception as exc:
            raise StorageSecurityError(
                f"Unable to resolve authorized application principal {item!r}: {exc}"
            ) from exc
        if sid_str in DISALLOWED_STORAGE_SIDS:
            raise StorageSecurityError(
                f"Broad principal SID {sid_str} ({item!r}) is prohibited on external .env storage; "
                "use a dedicated SE-AI-VSM user group or explicit authorized accounts."
            )
        if sid_str.upper().startswith("S-1-5-80-"):
            raise StorageSecurityError(
                f"Authentication service SID {sid_str} ({item!r}) must not be granted access to "
                "external PostgreSQL configuration."
            )
        if sid_str not in resolved_sids:
            resolved_sids.append(sid_str)
    return tuple(resolved_sids)


def _apply_external_config_dacl(
    target_path: Path,
    *,
    authorized_sids: Sequence[str],
    is_directory: bool,
) -> None:
    _require_windows_pywin32()
    dacl = win32security.ACL()
    flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if is_directory
        else 0
    )
    app_mask = CONFIG_DIR_READ_TRAVERSE_MASK if is_directory else CONFIG_FILE_READ_MASK
    entries: List[Tuple[str, int]] = [
        (SID_SYSTEM, STORAGE_FULL_ACCESS_MASK),
        (SID_ADMINISTRATORS, STORAGE_FULL_ACCESS_MASK),
    ]
    for app_sid in authorized_sids:
        if app_sid not in (SID_SYSTEM, SID_ADMINISTRATORS):
            entries.append((app_sid, app_mask))

    for sid_str, access_mask in entries:
        sid = win32security.ConvertStringSidToSid(sid_str)
        if flags:
            dacl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, access_mask, sid)
        else:
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, access_mask, sid)

    win32security.SetNamedSecurityInfo(
        str(target_path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        dacl,
        None,
    )


def verify_external_config_dacl_snapshot(
    snapshot: DaclSnapshot,
    *,
    authorized_sids: Sequence[str],
    service_sid: Optional[str] = None,
    is_directory: bool,
    target_label: str = "external_config",
) -> None:
    """Verify external config dir/.env DACL isolates secrets from Users, Everyone, and service SID."""
    if not snapshot.has_dacl or not snapshot.aces:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: missing or empty DACL."
        )
    if not snapshot.is_protected:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: DACL inheritance is not protected."
        )

    inherited_flag = getattr(win32security, "INHERITED_ACE", 0x10) if win32security else 0x10
    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0) if win32security else 0
    oi_ci_flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if win32security is not None
        else 0x3
    )

    admin_sids = {SID_SYSTEM, SID_ADMINISTRATORS}
    app_set = {s for s in authorized_sids if s not in admin_sids}
    if not app_set and not set(authorized_sids):
        raise StorageSecurityError("Authorized application principal list cannot be empty.")
    allowed_set = admin_sids | set(authorized_sids)
    seen_sids: set[str] = set()

    for ace in snapshot.aces:
        if ace.ace_type != allowed_ace_type:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: unexpected ACE type {ace.ace_type}."
            )
        if ace.ace_flags & inherited_flag:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: inherited ACE detected for {ace.sid_str}."
            )
        if ace.sid_str in DISALLOWED_STORAGE_SIDS:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: disallowed broad SID {ace.sid_str}."
            )
        if ace.sid_str.upper().startswith("S-1-5-80-") or (
            service_sid and ace.sid_str.upper() == service_sid.upper()
        ):
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: auth service SID "
                f"{ace.sid_str} must not access PostgreSQL .env configuration."
            )
        if ace.sid_str not in allowed_set:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: unauthorized SID {ace.sid_str}."
            )
        if is_directory and (ace.ace_flags & oi_ci_flags) != oi_ci_flags:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: missing OI/CI inheritance flags for {ace.sid_str}."
            )
        if ace.sid_str in app_set:
            if is_directory:
                if (ace.access_mask & DISALLOWED_INSTALL_WRITE_BITS) != 0:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: write permission "
                        f"granted to {ace.sid_str}."
                    )
                if (ace.access_mask & CONFIG_DIR_READ_TRAVERSE_MASK) != CONFIG_DIR_READ_TRAVERSE_MASK:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: missing read/traverse "
                        f"permission for {ace.sid_str}."
                    )
            else:
                if (ace.access_mask & DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS) != 0:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: write or execute "
                        f"permission granted to {ace.sid_str} on .env file."
                    )
                if (ace.access_mask & CONFIG_FILE_READ_MASK) != CONFIG_FILE_READ_MASK:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: missing read "
                        f"permission for {ace.sid_str} on .env file."
                    )
        seen_sids.add(ace.sid_str)

    required_set = admin_sids | set(authorized_sids)
    missing = required_set - seen_sids
    if missing:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: missing required SIDs {sorted(missing)}."
        )


def verify_external_config_policy_snapshot(
    snapshot: DaclSnapshot,
    *,
    service_sid: Optional[str] = None,
    is_directory: bool,
    target_label: str = "external_config",
) -> None:
    """Verify structural least-privilege DACL policy when explicit principal list is unset at runtime."""
    if not snapshot.has_dacl or not snapshot.aces:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: missing or empty DACL."
        )
    if not snapshot.is_protected:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: DACL inheritance is not protected."
        )

    inherited_flag = getattr(win32security, "INHERITED_ACE", 0x10) if win32security else 0x10
    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0) if win32security else 0
    oi_ci_flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if win32security is not None
        else 0x3
    )

    admin_sids = {SID_SYSTEM, SID_ADMINISTRATORS}
    seen_admins: set[str] = set()
    seen_non_admins: set[str] = set()
    for ace in snapshot.aces:
        if ace.ace_type != allowed_ace_type:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: unexpected ACE type {ace.ace_type}."
            )
        if ace.ace_flags & inherited_flag:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: inherited ACE detected for {ace.sid_str}."
            )
        if ace.sid_str in DISALLOWED_STORAGE_SIDS:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: disallowed broad SID {ace.sid_str}."
            )
        if ace.sid_str.upper().startswith("S-1-5-80-") or (
            service_sid and ace.sid_str.upper() == service_sid.upper()
        ):
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: auth service SID "
                f"{ace.sid_str} must not access PostgreSQL .env configuration."
            )
        if is_directory and (ace.ace_flags & oi_ci_flags) != oi_ci_flags:
            raise StorageSecurityError(
                f"External config verification failed for {target_label}: missing OI/CI inheritance flags for {ace.sid_str}."
            )
        if ace.sid_str in admin_sids:
            seen_admins.add(ace.sid_str)
        else:
            if is_directory:
                if (ace.access_mask & DISALLOWED_INSTALL_WRITE_BITS) != 0:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: write permission granted to {ace.sid_str}."
                    )
                if (ace.access_mask & CONFIG_DIR_READ_TRAVERSE_MASK) != CONFIG_DIR_READ_TRAVERSE_MASK:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: missing read/traverse permission for {ace.sid_str}."
                    )
            else:
                if (ace.access_mask & DISALLOWED_CONFIG_FILE_WRITE_OR_EXEC_BITS) != 0:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: write or execute permission granted to {ace.sid_str}."
                    )
                if (ace.access_mask & CONFIG_FILE_READ_MASK) != CONFIG_FILE_READ_MASK:
                    raise StorageSecurityError(
                        f"External config verification failed for {target_label}: missing read permission for {ace.sid_str}."
                    )
            seen_non_admins.add(ace.sid_str)

    missing_admins = admin_sids - seen_admins
    if missing_admins:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: missing required SIDs {sorted(missing_admins)}."
        )
    if not seen_non_admins:
        raise StorageSecurityError(
            f"External config verification failed for {target_label}: missing explicit authorized application SID."
        )


def verify_service_runtime_env_security(
    config_dir: Path,
    env_file: Path,
    *,
    service_sid: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only runtime security verification of approved external config directory and .env file."""
    _require_windows_pywin32()
    resolved_dir = _assert_safe_subtree_path(config_dir, root=config_dir)
    resolved_env = _assert_safe_subtree_path(env_file, root=resolved_dir)
    if not resolved_dir.is_dir() or not resolved_env.is_file():
        raise StorageSecurityError(
            "Approved external configuration directory and .env regular file must exist."
        )

    effective_service_sid = service_sid
    if effective_service_sid is None:
        try:
            effective_service_sid = resolve_strict_service_sid(DEFAULT_AUTH_SERVICE_ACCOUNT)
        except Exception:
            effective_service_sid = None

    raw_principals = os.environ.get(APP_USER_PRINCIPALS_ENV_VAR, "").strip()
    dir_snap = read_file_dacl_snapshot(resolved_dir)
    file_snap = read_file_dacl_snapshot(resolved_env)

    if raw_principals:
        app_sids = resolve_authorized_app_principals(None)
        verify_external_config_dacl_snapshot(
            dir_snap,
            authorized_sids=app_sids,
            service_sid=effective_service_sid,
            is_directory=True,
            target_label=str(resolved_dir),
        )
        verify_external_config_dacl_snapshot(
            file_snap,
            authorized_sids=app_sids,
            service_sid=effective_service_sid,
            is_directory=False,
            target_label=str(resolved_env),
        )
        return {"verified": True, "mode": "explicit_principals", "authorized_sids": list(app_sids)}

    verify_external_config_policy_snapshot(
        dir_snap,
        service_sid=effective_service_sid,
        is_directory=True,
        target_label=str(resolved_dir),
    )
    verify_external_config_policy_snapshot(
        file_snap,
        service_sid=effective_service_sid,
        is_directory=False,
        target_label=str(resolved_env),
    )
    return {"verified": True, "mode": "policy_snapshot"}


def harden_and_verify_external_config(
    config_dir: Path,
    env_file: Path,
    *,
    authorized_principals: Optional[Sequence[str]] = None,
    service_sid: Optional[str] = None,
    apply_acls: bool = True,
) -> Dict[str, Any]:
    """Protect & verify %PROGRAMDATA%\\SE-AI-VSM\\config\\ and .env without auto-creating secrets."""
    _require_windows_pywin32()
    app_sids = resolve_authorized_app_principals(authorized_principals)

    if _is_reparse_or_symlink(config_dir):
        raise StorageSecurityError(
            f"External config directory cannot be a symlink or reparse point: {config_dir}"
        )
    if apply_acls:
        config_dir.mkdir(parents=True, exist_ok=True)
        resolved_dir = config_dir.resolve()
        _apply_external_config_dacl(resolved_dir, authorized_sids=app_sids, is_directory=True)
    else:
        if not config_dir.is_dir():
            raise StorageSecurityError(
                f"External configuration directory does not exist: {config_dir}"
            )
        resolved_dir = config_dir.resolve()

    verify_external_config_dacl_snapshot(
        read_file_dacl_snapshot(resolved_dir),
        authorized_sids=app_sids,
        service_sid=service_sid,
        is_directory=True,
        target_label=str(resolved_dir),
    )

    if _is_reparse_or_symlink(env_file):
        raise StorageSecurityError(
            f"External .env configuration cannot be a symlink or reparse point: {env_file}"
        )
    resolved_env = _assert_safe_subtree_path(env_file, root=resolved_dir)
    if not resolved_env.is_file():
        raise StorageSecurityError(
            f"External database configuration file is missing at {resolved_env}. "
            "Create it manually with real PostgreSQL credentials (never copy install-root .env or "
            "auto-generate an empty/placeholder production file)."
        )

    if apply_acls:
        _apply_external_config_dacl(resolved_env, authorized_sids=app_sids, is_directory=False)

    verify_external_config_dacl_snapshot(
        read_file_dacl_snapshot(resolved_env),
        authorized_sids=app_sids,
        service_sid=service_sid,
        is_directory=False,
        target_label=str(resolved_env),
    )

    return {
        "verified": True,
        "config_dir": str(resolved_dir),
        "env_file": str(resolved_env),
        "authorized_sids": list(app_sids),
    }


def find_secret_bearing_files(install_root: Path) -> Tuple[Path, ...]:
    """Discover secret-bearing files (e.g. .env, .env.test, *.secret) safely inside install_root."""
    root = Path(install_root)
    if not root.exists():
        return ()
    resolved_root = _assert_safe_subtree_path(root, root=root)
    found: List[Path] = []
    for current_dir, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current_path = Path(current_dir)
        safe_dirs: List[str] = []
        for dirname in sorted(dirnames):
            if dirname.lower() in _EXCLUDED_SECRET_SCAN_DIRS:
                continue
            sub_dir = current_path / dirname
            _assert_safe_subtree_path(sub_dir, root=resolved_root)
            safe_dirs.append(dirname)
        dirnames[:] = safe_dirs

        for filename in sorted(filenames):
            lower = filename.lower()
            is_env_secret = (
                (lower == ".env" or lower.startswith(".env."))
                and not lower.endswith(_NON_SECRET_ENV_SUFFIXES)
            )
            is_other_secret = (
                lower.endswith(".secret")
                or lower.startswith("bootstrap_secret")
            )
            if is_env_secret or is_other_secret:
                secret_candidate = current_path / filename
                _assert_safe_subtree_path(secret_candidate, root=resolved_root)
                found.append(secret_candidate)
    return tuple(found)


REQUIRED_INSTALL_SOURCE_FILES: Tuple[Path, ...] = (
    Path("src") / "auth_service_win.py",
    Path("src") / "auth_ipc.py",
    Path("src") / "auth.py",
    Path("src") / "config.py",
    Path("src") / "windows_security.py",
    Path("scripts") / "install_auth_service.py",
)

REQUIRED_VENV_FILES: Tuple[Path, ...] = (
    Path("pyvenv.cfg"),
    Path("Scripts") / "python.exe",
    Path("Scripts") / "pythonservice.exe",
)


def collect_install_runtime_targets(
    install_root: Path,
    *,
    venv_root: Optional[Path] = None,
    require_complete: bool = True,
) -> Tuple[Tuple[Path, ...], Tuple[Path, ...], Tuple[str, ...]]:
    """Collect runtime directories, files, and optional-target warnings; fail closed on missing required items."""
    resolved_root = _assert_safe_subtree_path(install_root, root=install_root)
    runtime_dirs: List[Path] = [resolved_root]
    runtime_files: List[Path] = []
    warnings: List[str] = []
    missing_required: List[str] = []
    seen_dirs = {resolved_root}
    seen_files: set[Path] = set()

    def _add_dir(path: Path) -> None:
        resolved = _assert_safe_subtree_path(path, root=resolved_root)
        if resolved not in seen_dirs:
            seen_dirs.add(resolved)
            runtime_dirs.append(resolved)

    def _add_file(path: Path) -> None:
        resolved = _assert_safe_subtree_path(path, root=resolved_root)
        if resolved not in seen_files:
            seen_files.add(resolved)
            runtime_files.append(resolved)

    # Walk runtime source and installation script subtrees cleanly (no unrelated data/outputs)
    for subtree_name in ("src", "scripts"):
        subtree = resolved_root / subtree_name
        if not os.path.lexists(subtree):
            missing_required.append(f"{subtree_name}/")
            continue
        _add_dir(subtree)
        for cur_dir, dirnames, filenames in os.walk(subtree, followlinks=False):
            cur_path = Path(cur_dir)
            dirnames[:] = sorted(d for d in dirnames if d.lower() != "__pycache__")
            for dname in dirnames:
                _add_dir(cur_path / dname)
            for fname in sorted(filenames):
                if fname.endswith((".pyc", ".pyo")):
                    continue
                _add_file(cur_path / fname)

    for rel_src in REQUIRED_INSTALL_SOURCE_FILES:
        req_file = resolved_root / rel_src
        if not os.path.lexists(req_file):
            missing_required.append(rel_src.as_posix())
        else:
            _add_file(req_file)

    app_entry = resolved_root / "app.py"
    if os.path.lexists(app_entry):
        _add_file(app_entry)
    else:
        warnings.append("Optional interactive UI entrypoint missing: app.py")

    # Required .venv runtime dirs & core service executables/DLLs
    target_venv = venv_root if venv_root is not None else (resolved_root / ".venv")
    venv_inside_root = False
    if not os.path.lexists(target_venv):
        missing_required.append(".venv/")
    else:
        try:
            _assert_safe_subtree_path(target_venv, root=resolved_root)
            venv_inside_root = True
        except StorageSecurityError as exc:
            if target_venv == (resolved_root / ".venv") or _is_reparse_or_symlink(target_venv):
                raise
            if not Path(os.path.abspath(str(target_venv))).is_dir():
                raise exc

    if venv_inside_root:
        if not target_venv.is_dir():
            missing_required.append(".venv/")
        else:
            _add_dir(target_venv)
            for rel_dir in (
                Path("Scripts"),
                Path("Lib"),
                Path("Lib") / "site-packages",
                Path("Lib") / "site-packages" / "win32",
                Path("Lib") / "site-packages" / "win32" / "lib",
                Path("Lib") / "site-packages" / "pywin32_system32",
            ):
                cand_dir = target_venv / rel_dir
                if os.path.lexists(cand_dir):
                    _add_dir(cand_dir)

            for rel_file in REQUIRED_VENV_FILES:
                cand_file = target_venv / rel_file
                if not os.path.lexists(cand_file):
                    missing_required.append(f".venv/{rel_file.as_posix()}")
                else:
                    _add_file(cand_file)

            pth_rel = Path("Lib") / "site-packages" / "se_ai_vsm_project.pth"
            pth_file = target_venv / pth_rel
            if os.path.lexists(pth_file):
                _add_file(pth_file)
            else:
                warnings.append(
                    "Optional site-packages path file missing: .venv/Lib/site-packages/se_ai_vsm_project.pth "
                    "(Session 0 relies on Registry PYTHONPATH)."
                )

            scripts_dlls: List[Path] = []
            for dll_dir in (
                target_venv / "Scripts",
                target_venv / "Lib" / "site-packages" / "pywin32_system32",
            ):
                if dll_dir.is_dir():
                    _assert_safe_subtree_path(dll_dir, root=resolved_root)
                    for dll in sorted(dll_dir.glob("*.dll")):
                        if dll.name.lower().startswith(("pywintypes", "pythoncom")):
                            _add_file(dll)
                            if dll_dir == target_venv / "Scripts":
                                scripts_dlls.append(dll)

            # Mandatory runtime DLL check verified from PE imports: pythonservice.exe & servicemanager.pyd
            # directly import pywintypes*.dll in Scripts\; pythoncom*.dll is optional unless COM is loaded.
            if not any(d.name.lower().startswith("pywintypes") for d in scripts_dlls):
                missing_required.append(".venv/Scripts/pywintypes*.dll")
            if not any(d.name.lower().startswith("pythoncom") for d in scripts_dlls) and not (
                (target_venv / "Lib" / "site-packages" / "pywin32_system32").is_dir()
                and any(
                    (target_venv / "Lib" / "site-packages" / "pywin32_system32").glob("pythoncom*.dll")
                )
            ):
                warnings.append(
                    "Optional COM support DLL absent: pythoncom*.dll (not required by pythonservice.exe or servicemanager.pyd)."
                )

    if require_complete and missing_required:
        raise StorageSecurityError(
            "Install-tree verification failed: missing required runtime target(s): "
            f"{missing_required}."
        )

    return tuple(runtime_dirs), tuple(runtime_files), tuple(warnings)


def _normalize_child_install_acl(target_path: Path) -> None:
    """Reset explicit child DACL so target cleanly inherits protected parent install-root ACEs."""
    _require_windows_pywin32()
    empty_dacl = win32security.ACL()
    win32security.SetNamedSecurityInfo(
        str(target_path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.UNPROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        empty_dacl,
        None,
    )


def _apply_install_tree_dacl(target_path: Path, *, service_sid: str, is_directory: bool) -> None:
    _require_windows_pywin32()
    dacl = win32security.ACL()
    flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if is_directory
        else 0
    )
    entries = (
        (SID_SYSTEM, STORAGE_FULL_ACCESS_MASK),
        (SID_ADMINISTRATORS, STORAGE_FULL_ACCESS_MASK),
        (SID_USERS, INSTALL_READ_EXECUTE_MASK),
        (service_sid, INSTALL_READ_EXECUTE_MASK),
    )
    for sid_str, access_mask in entries:
        sid = win32security.ConvertStringSidToSid(sid_str)
        if flags:
            dacl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, access_mask, sid)
        else:
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, access_mask, sid)

    win32security.SetNamedSecurityInfo(
        str(target_path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        dacl,
        None,
    )


def verify_install_tree_dacl_snapshot(
    snapshot: DaclSnapshot,
    *,
    service_sid: str,
    require_inheritance_flags: bool = True,
    require_protected: bool = True,
    allow_inherited: bool = False,
    target_label: str = "install_tree",
) -> None:
    """Verify install-tree DACL grants strictly SYSTEM/Admins full and Users/service_sid RX-only."""
    if not snapshot.has_dacl or not snapshot.aces:
        raise StorageSecurityError(
            f"Install-tree verification failed for {target_label}: missing or empty DACL."
        )
    if require_protected and not snapshot.is_protected:
        raise StorageSecurityError(
            f"Install-tree verification failed for {target_label}: DACL inheritance is not protected."
        )

    inherited_flag = getattr(win32security, "INHERITED_ACE", 0x10) if win32security else 0x10
    allowed_ace_type = getattr(win32security, "ACCESS_ALLOWED_ACE_TYPE", 0) if win32security else 0
    oi_ci_flags = (
        (win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE)
        if win32security is not None
        else 0x3
    )

    admin_sids = {SID_SYSTEM, SID_ADMINISTRATORS}
    rx_sids = {SID_USERS, service_sid}
    allowed_sids = admin_sids | rx_sids
    disallowed_public = {SID_EVERYONE, SID_ANONYMOUS, SID_AUTHENTICATED_USERS, SID_GUESTS}
    seen_sids: set[str] = set()

    for ace in snapshot.aces:
        if ace.ace_type != allowed_ace_type:
            raise StorageSecurityError(
                f"Install-tree verification failed for {target_label}: unexpected ACE type {ace.ace_type}."
            )
        if not allow_inherited and (ace.ace_flags & inherited_flag):
            raise StorageSecurityError(
                f"Install-tree verification failed for {target_label}: inherited ACE detected for {ace.sid_str}."
            )
        if ace.sid_str in disallowed_public:
            raise StorageSecurityError(
                f"Install-tree verification failed for {target_label}: disallowed public SID {ace.sid_str}."
            )
        if ace.sid_str not in allowed_sids:
            raise StorageSecurityError(
                f"Install-tree verification failed for {target_label}: unauthorized SID {ace.sid_str}."
            )
        if require_inheritance_flags and (ace.ace_flags & oi_ci_flags) != oi_ci_flags:
            raise StorageSecurityError(
                f"Install-tree verification failed for {target_label}: missing OI/CI flags for {ace.sid_str}."
            )
        if ace.sid_str in rx_sids:
            if (ace.access_mask & DISALLOWED_INSTALL_WRITE_BITS) != 0:
                raise StorageSecurityError(
                    f"Install-tree verification failed for {target_label}: write/modify permission "
                    f"granted to {ace.sid_str} (mask={hex(ace.access_mask)})."
                )
            if (ace.access_mask & INSTALL_READ_EXECUTE_MASK) != INSTALL_READ_EXECUTE_MASK:
                raise StorageSecurityError(
                    f"Install-tree verification failed for {target_label}: missing read/execute "
                    f"permission for {ace.sid_str} (mask={hex(ace.access_mask)})."
                )
        seen_sids.add(ace.sid_str)

    missing = allowed_sids - seen_sids
    if missing:
        raise StorageSecurityError(
            f"Install-tree verification failed for {target_label}: missing required SIDs {sorted(missing)}."
        )


def _needs_child_acl_normalization(snapshot: DaclSnapshot) -> bool:
    inherited_flag = getattr(win32security, "INHERITED_ACE", 0x10) if win32security else 0x10
    if snapshot.is_protected:
        return True
    return any(not (ace.ace_flags & inherited_flag) for ace in snapshot.aces)


def harden_and_verify_install_tree(
    install_root: Path,
    *,
    service_sid: str,
    venv_root: Optional[Path] = None,
    apply_acls: bool = True,
    require_complete: bool = True,
) -> Dict[str, Any]:
    """Harden and verify install-root + runtime child ACLs (Users+service RX) and isolate secrets."""
    _require_windows_pywin32()
    if not Path(install_root).is_dir():
        raise StorageSecurityError(f"Install root does not exist: {install_root}")
    resolved_root = _assert_safe_subtree_path(install_root, root=install_root)

    runtime_dirs, runtime_files, warnings = collect_install_runtime_targets(
        resolved_root,
        venv_root=venv_root,
        require_complete=require_complete,
    )
    secret_files = find_secret_bearing_files(resolved_root)
    secret_set = {p.resolve() for p in secret_files}
    runtime_dirs = tuple(d for d in runtime_dirs if d.resolve() not in secret_set)
    runtime_files = tuple(f for f in runtime_files if f.resolve() not in secret_set)

    if apply_acls:
        _apply_install_tree_dacl(resolved_root, service_sid=service_sid, is_directory=True)
        for child_path in (*runtime_dirs[1:], *runtime_files):
            child_snap = read_file_dacl_snapshot(child_path)
            if _needs_child_acl_normalization(child_snap):
                _normalize_child_install_acl(child_path)

    verify_install_tree_dacl_snapshot(
        read_file_dacl_snapshot(resolved_root),
        service_sid=service_sid,
        require_inheritance_flags=True,
        require_protected=True,
        allow_inherited=False,
        target_label=str(resolved_root),
    )

    verified_children: List[str] = []
    for child_path in (*runtime_dirs[1:], *runtime_files):
        verify_install_tree_dacl_snapshot(
            read_file_dacl_snapshot(child_path),
            service_sid=service_sid,
            require_inheritance_flags=False,
            require_protected=False,
            allow_inherited=True,
            target_label=str(child_path),
        )
        verified_children.append(str(child_path))

    protected_secrets: List[str] = []
    secret_sids = (SID_SYSTEM, SID_ADMINISTRATORS)
    for secret_path in secret_files:
        if apply_acls:
            set_protected_storage_dacl(secret_path, allowed_sids=secret_sids, is_directory=False)
        verify_storage_dacl_snapshot(
            read_file_dacl_snapshot(secret_path),
            required_sids=secret_sids,
            allowed_sids=secret_sids,
            require_inheritance_flags=False,
            target_label=str(secret_path),
        )
        protected_secrets.append(str(secret_path))

    return {
        "verified": True,
        "install_root": str(resolved_root),
        "service_sid": service_sid,
        "verified_runtime_targets": len(verified_children) + 1,
        "warnings": list(warnings),
        "secret_files_isolated": protected_secrets,
    }
