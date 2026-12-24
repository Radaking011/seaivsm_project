"""Windows Service host (SE_AI_VSM_Auth) for privilege-separated offline authentication.

Runs under dedicated service identity ``NT SERVICE\\SE_AI_VSM_Auth``, hardens and
verifies SID-only DACLs on ``%PROGRAMDATA%\\SE-AI-VSM\\auth\\`` (and DB/WAL/SHM/
journal files), verifies kernel DACL on ``\\\\.\\pipe\\SE_AI_VSM_Auth``, and serves
strict JSON authentication IPC requests cleanly without exposing SQLite files
to ordinary Windows user sessions.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

from src.auth import AuthService
from src.auth_ipc import AuthPipeServer
from src.config import (
    AUTH_SERVICE_ACCOUNT,
    AUTH_SERVICE_DISPLAY_NAME,
    AUTH_SERVICE_NAME,
    get_auth_pipe_name,
    get_service_auth_db_path,
    get_service_auth_dir,
)
from src.windows_security import (
    harden_and_verify_auth_storage,
    resolve_strict_service_sid,
    verify_running_process_identity,
    verify_runtime_sidecar_dacl,
)

LOGGER = logging.getLogger("se_ai_vsm.auth_service")

if os.name == "nt":
    import servicemanager
    import win32event
    import win32service
    import win32serviceutil
    import winerror
else:  # pragma: no cover
    servicemanager = None  # type: ignore[assignment]
    win32event = None  # type: ignore[assignment]
    win32service = None  # type: ignore[assignment]
    win32serviceutil = None  # type: ignore[assignment]
    winerror = None  # type: ignore[assignment]


def build_verified_service_runtime(
    *,
    auth_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
    pipe_name: Optional[str] = None,
    service_sid: Optional[str] = None,
) -> tuple[AuthService, AuthPipeServer]:
    """Initialize hardened auth DB + verified Named Pipe worker pool (fails closed)."""
    target_dir = (auth_dir or get_service_auth_dir()).resolve()
    target_db = (db_path or (target_dir / "auth.db")).resolve()
    target_pipe = pipe_name or get_auth_pipe_name()

    if service_sid is None:
        # Production startup must resolve the dedicated service SID strictly and verify
        # the process token actually runs under that identity — zero interactive fallback.
        service_sid = resolve_strict_service_sid(AUTH_SERVICE_ACCOUNT)
        verify_running_process_identity(service_sid)

    # 1. Harden and verify auth directory + any pre-existing DB/WAL/SHM/journal files BEFORE opening SQLite
    harden_and_verify_auth_storage(target_dir, target_db, service_sid=service_sid)

    # 2. Initialize SQLite schema + WAL files
    auth_svc = AuthService(db_path=target_db, restrict_dir_permissions=False)

    # 3. Harden and re-verify newly created DB/WAL/SHM sidecar files (strictly SID-only)
    harden_and_verify_auth_storage(target_dir, target_db, service_sid=service_sid)
    verify_runtime_sidecar_dacl(target_dir, target_db, service_sid=service_sid)

    # 4. Create bounded overlapped Named Pipe worker pool and verify every handle DACL
    pipe_server = AuthPipeServer(auth_svc, pipe_name=target_pipe)
    pipe_server.initialize_pipe_pool()
    return auth_svc, pipe_server


if os.name == "nt" and win32serviceutil is not None:

    class SE_AI_VSM_AuthService(win32serviceutil.ServiceFramework):
        """Windows Service Framework host for SE-AI-VSM offline authentication."""

        _svc_name_ = AUTH_SERVICE_NAME
        _svc_display_name_ = AUTH_SERVICE_DISPLAY_NAME
        _svc_description_ = (
            "Privilege-separated local offline authentication and account management "
            "service for SE-AI-VSM."
        )

        def __init__(self, args: list[str]) -> None:
            win32serviceutil.ServiceFramework.__init__(self, args)
            self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
            self._pipe_server: Optional[AuthPipeServer] = None
            self._stop_requested = False

        def SvcStop(self) -> None:
            self._stop_requested = True
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=10000)
            if self._pipe_server is not None:
                self._pipe_server.stop()
            win32event.SetEvent(self.hWaitStop)

        def _cleanup_pipe_server(self) -> None:
            if self._pipe_server is not None:
                try:
                    self._pipe_server.stop()
                except Exception:
                    pass
                try:
                    self._pipe_server.close()
                except Exception:
                    pass
                self._pipe_server = None

        def _report_fatal_failure(self, exc: Exception, *, phase: str) -> None:
            self._cleanup_pipe_server()
            LOGGER.error("SE_AI_VSM_AuthService failed closed during %s: %s", phase, type(exc).__name__)
            if servicemanager is not None:
                servicemanager.LogErrorMsg(
                    f"SE_AI_VSM_AuthService {phase} failure: {type(exc).__name__}"
                )
            specific_err = getattr(winerror, "ERROR_SERVICE_SPECIFIC_ERROR", 1066) if winerror else 1066
            self.ReportServiceStatus(
                win32service.SERVICE_STOPPED,
                win32ExitCode=specific_err,
                svcExitCode=1,
            )

        def SvcRun(self) -> None:
            """Verify runtime security BEFORE reporting SERVICE_RUNNING; fail non-zero on error."""
            self.ReportServiceStatus(win32service.SERVICE_START_PENDING, waitHint=10000)
            try:
                _, pipe_server = build_verified_service_runtime(
                    auth_dir=get_service_auth_dir(),
                    db_path=get_service_auth_db_path(),
                    pipe_name=get_auth_pipe_name(),
                )
                self._pipe_server = pipe_server
            except Exception as exc:
                self._report_fatal_failure(exc, phase="startup")
                raise

            self.ReportServiceStatus(win32service.SERVICE_RUNNING)
            servicemanager.LogMsg(
                servicemanager.EVENTLOG_INFORMATION_TYPE,
                servicemanager.PYS_SERVICE_STARTED,
                (self._svc_name_, ""),
            )
            try:
                self.SvcDoRun()
            except Exception as exc:
                self._report_fatal_failure(exc, phase="runtime")
                raise
            finally:
                self._cleanup_pipe_server()
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)

        def SvcDoRun(self) -> None:
            if self._pipe_server is None:
                raise RuntimeError("Verified authentication pipe server is not initialized.")
            self._pipe_server.serve_forever()


def main() -> None:
    if os.name != "nt" or win32serviceutil is None:
        print("SE_AI_VSM_AuthService requires Windows with pywin32.", file=sys.stderr)
        sys.exit(1)
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(SE_AI_VSM_AuthService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(SE_AI_VSM_AuthService)


if __name__ == "__main__":
    main()
