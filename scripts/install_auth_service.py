"""Windows Administrator installation and ACL provisioning utility for SE_AI_VSM_Auth.

This utility prepares protected machine-wide authentication storage under
``%PROGRAMDATA%\\SE-AI-VSM\\auth\\``, provisions an Administrator-only one-time
bootstrap secret under ``%PROGRAMDATA%\\SE-AI-VSM\\bootstrap\\``, registers the
``SE_AI_VSM_Auth`` Windows Service under virtual account
``NT SERVICE\\SE_AI_VSM_Auth``, and verifies protected SID-only DACLs.

IMPORTANT: Do not run elevated installation commands automatically inside automated
tests; tests validate the helper functions against isolated temporary paths.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.auth import AuthService, cleanup_consumed_bootstrap_file
from src.config import (
    AUTH_SERVICE_ACCOUNT,
    AUTH_SERVICE_DISPLAY_NAME,
    AUTH_SERVICE_NAME,
    get_bootstrap_secret_dir,
    get_bootstrap_secret_file,
    get_service_auth_dir,
    get_service_config_dir,
    get_service_env_file,
    resolve_service_external_env_paths,
)
from src.windows_security import (
    harden_and_verify_auth_storage,
    harden_and_verify_bootstrap_secret,
    harden_and_verify_external_config,
    harden_and_verify_install_tree,
    resolve_strict_service_sid,
    stage_pywin32_service_runtime,
    validate_machine_wide_python_runtime,
    verify_runtime_sidecar_dacl,
)


def is_windows_admin() -> bool:
    """Return True strictly when running with Windows Administrator elevation."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def provision_storage_and_bootstrap(
    *,
    auth_dir: Optional[Path] = None,
    bootstrap_dir: Optional[Path] = None,
    service_sid: Optional[str] = None,
    installer_sid: Optional[str] = None,
) -> Dict[str, Any]:
    """Initialize hardened auth DB and generate one-time Administrator bootstrap secret."""
    target_auth_dir = (auth_dir or get_service_auth_dir()).resolve()
    target_db = target_auth_dir / "auth.db"
    target_boot_dir = (bootstrap_dir or get_bootstrap_secret_dir()).resolve()
    target_secret_file = target_boot_dir / "initial_admin_bootstrap.secret"

    # 1. Harden auth dir (and any pre-existing DB files) BEFORE SQLite access
    harden_and_verify_auth_storage(target_auth_dir, target_db, service_sid=service_sid)

    # 2. Initialize auth schema and re-verify newly created DB/WAL/SHM files
    auth_svc = AuthService(db_path=target_db, restrict_dir_permissions=False)
    storage_res = harden_and_verify_auth_storage(target_auth_dir, target_db, service_sid=service_sid)

    bootstrap_generated = False
    if not auth_svc.has_any_admin() and not auth_svc.has_bootstrap_secret():
        secret_token = secrets.token_urlsafe(32)
        target_boot_dir.mkdir(parents=True, exist_ok=True)
        harden_and_verify_bootstrap_secret(
            target_boot_dir,
            target_secret_file,
            installer_sid=installer_sid,
        )
        target_secret_file.write_text(secret_token + "\n", encoding="utf-8")
        harden_and_verify_bootstrap_secret(
            target_boot_dir,
            target_secret_file,
            installer_sid=installer_sid,
        )
        auth_svc.provision_bootstrap_secret(secret_token)
        bootstrap_generated = True

    return {
        "auth_dir": str(target_auth_dir),
        "bootstrap_secret_file": str(target_secret_file),
        "bootstrap_generated": bootstrap_generated,
        "verified_files": storage_res["verified_files"],
    }


def _run_sc(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sc.exe", *args], capture_output=True, text=True, check=False)


def build_service_environment(
    *,
    project_root: Path,
    venv_root: Path,
    base_prefix: Optional[Path] = None,
) -> list[str]:
    """Build deterministic Session 0 Multi-SZ environment entries for SE_AI_VSM_Auth."""
    path_parts = [
        str(venv_root / "Scripts"),
        str(venv_root / "Lib" / "site-packages" / "pywin32_system32"),
    ]
    if base_prefix is not None:
        path_parts.append(str(base_prefix))
    existing_sys_path = os.environ.get("SystemRoot", r"C:\Windows")
    path_parts.extend([f"{existing_sys_path}\\System32", existing_sys_path])

    deduped_path = ";".join(dict.fromkeys(p for p in path_parts if p))
    return [
        f"PYTHONPATH={project_root}",
        f"PATH={deduped_path}",
    ]


def register_or_upgrade_service_in_scm(
    *,
    pythonservice_exe: Path,
    python_class: str = "src.auth_service_win.SE_AI_VSM_AuthService",
    service_name: str = AUTH_SERVICE_NAME,
    display_name: str = AUTH_SERVICE_DISPLAY_NAME,
    service_account: str = AUTH_SERVICE_ACCOUNT,
    description: str = (
        "Privilege-separated local offline authentication and account management "
        "service for SE-AI-VSM."
    ),
) -> str:
    """Install SE_AI_VSM_Auth or safely upgrade an existing stopped registration via ChangeServiceConfig."""
    import win32service
    import win32serviceutil

    acct_upper = service_account.strip().upper()
    if not acct_upper.startswith(("NT SERVICE\\", "NT AUTHORITY\\", "LOCALSYSTEM")):
        raise ValueError(
            f"Refusing non-service account {service_account!r} for SE_AI_VSM_Auth SCM registration."
        )

    resolved_exe = Path(pythonservice_exe).resolve()
    expected_bin_path = f'"{resolved_exe}"'
    action = "installed"

    try:
        win32serviceutil.InstallService(
            pythonClassString=python_class,
            serviceName=service_name,
            displayName=display_name,
            startType=win32service.SERVICE_AUTO_START,
            userName=service_account,
            password=None,
            exeName=str(resolved_exe),
            description=description,
        )
    except Exception as exc:
        win_err = getattr(exc, "winerror", None)
        if win_err != 1073 and "1073" not in str(exc):
            raise
        action = "upgraded"

    h_scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        access = (
            win32service.SERVICE_QUERY_STATUS
            | win32service.SERVICE_QUERY_CONFIG
            | win32service.SERVICE_CHANGE_CONFIG
        )
        h_svc = win32service.OpenService(h_scm, service_name, access)
        try:
            if action == "upgraded":
                status_tuple = win32service.QueryServiceStatus(h_svc)
                current_state = int(status_tuple[1])
                if current_state != win32service.SERVICE_STOPPED:
                    raise RuntimeError(
                        f"Service '{service_name}' is not stopped (state={current_state}). "
                        "Stop the service cleanly first (--stop) before upgrading configuration."
                    )

                win32service.ChangeServiceConfig(
                    h_svc,
                    win32service.SERVICE_WIN32_OWN_PROCESS,
                    win32service.SERVICE_AUTO_START,
                    win32service.SERVICE_ERROR_NORMAL,
                    expected_bin_path,
                    None,
                    0,
                    None,
                    service_account,
                    None,
                    display_name,
                )
                win32service.ChangeServiceConfig2(
                    h_svc,
                    win32service.SERVICE_CONFIG_DESCRIPTION,
                    description,
                )
                win32serviceutil.InstallPythonClassString(python_class, service_name)

            cfg = win32service.QueryServiceConfig(h_svc)
            cfg_type = int(cfg[0])
            cfg_start = int(cfg[1])
            cfg_bin = str(cfg[3]).strip()
            cfg_account = str(cfg[7]).strip()

            normalized_actual_exe = os.path.normcase(cfg_bin.strip('"'))
            normalized_expected_exe = os.path.normcase(str(resolved_exe))
            if cfg_type != win32service.SERVICE_WIN32_OWN_PROCESS:
                raise RuntimeError(f"SCM verification failed: unexpected serviceType {cfg_type}.")
            if cfg_start != win32service.SERVICE_AUTO_START:
                raise RuntimeError(f"SCM verification failed: unexpected startType {cfg_start}.")
            if normalized_actual_exe != normalized_expected_exe:
                raise RuntimeError(
                    f"SCM verification failed: ImagePath={cfg_bin!r}, expected {expected_bin_path!r}."
                )
            if cfg_account.upper() != acct_upper:
                raise RuntimeError(
                    f"SCM verification failed: ObjectName={cfg_account!r}, expected {service_account!r}."
                )
        finally:
            win32service.CloseServiceHandle(h_svc)
    finally:
        win32service.CloseServiceHandle(h_scm)

    return action


def provision_external_config_acls(
    *,
    authorized_principals: Optional[list[str]] = None,
    config_dir: Optional[Path] = None,
    env_file: Optional[Path] = None,
    service_sid: Optional[str] = None,
    apply_acls: bool = True,
) -> Dict[str, Any]:
    """Harden or verify the exact service-mode external config directory & .env DACL."""
    if config_dir is not None or env_file is not None:
        target_dir = (config_dir or get_service_config_dir()).resolve()
        target_env = (env_file or get_service_env_file()).resolve()
    else:
        target_dir, target_env = resolve_service_external_env_paths()
    return harden_and_verify_external_config(
        target_dir,
        target_env,
        authorized_principals=authorized_principals,
        service_sid=service_sid,
        apply_acls=apply_acls,
    )


def verify_all_deployment_acls(
    *,
    authorized_principals: Optional[list[str]] = None,
    install_root: Path = PROJECT_ROOT,
    auth_dir: Optional[Path] = None,
    service_sid: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only verification of auth storage, install tree, and exact runtime external config."""
    effective_service_sid = service_sid or resolve_strict_service_sid(AUTH_SERVICE_ACCOUNT)
    target_auth_dir = (auth_dir or get_service_auth_dir()).resolve()
    storage_res = verify_runtime_sidecar_dacl(
        target_auth_dir,
        target_auth_dir / "auth.db",
        service_sid=effective_service_sid,
    )
    install_res = harden_and_verify_install_tree(
        install_root,
        service_sid=effective_service_sid,
        apply_acls=False,
        require_complete=True,
    )
    config_res = provision_external_config_acls(
        authorized_principals=authorized_principals,
        service_sid=effective_service_sid,
        apply_acls=False,
    )
    return {
        "storage": storage_res,
        "install_tree": install_res,
        "external_config": config_res,
    }


def configure_service_failure_recovery(service_name: str = AUTH_SERVICE_NAME) -> None:
    """Configure Windows SCM automatic restart actions on non-zero service exits."""
    res_fail = _run_sc([
        "failure",
        service_name,
        "reset=",
        "86400",
        "actions=",
        "restart/5000/restart/15000/restart/30000",
    ])
    if res_fail.returncode != 0:
        raise RuntimeError(f"sc.exe failure failed: {res_fail.stderr or res_fail.stdout}")

    res_flag = _run_sc(["failureflag", service_name, "1"])
    if res_flag.returncode != 0:
        raise RuntimeError(f"sc.exe failureflag failed: {res_flag.stderr or res_flag.stdout}")


def cleanup_bootstrap_secret_if_consumed(
    *,
    auth_dir: Optional[Path] = None,
    secret_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Delete consumed plaintext bootstrap secret after initial admin creation."""
    target_auth_dir = (auth_dir or get_service_auth_dir()).resolve()
    target_db = target_auth_dir / "auth.db"
    target_secret = (secret_file or get_bootstrap_secret_file()).resolve()
    if not target_db.exists():
        raise FileNotFoundError(f"Authentication database does not exist: {target_db}")

    auth_svc = AuthService(db_path=target_db, restrict_dir_permissions=False)
    if not auth_svc.is_bootstrap_consumed():
        raise RuntimeError(
            "Initial bootstrap secret has not been consumed yet; refusing cleanup before initial setup."
        )
    removed = cleanup_consumed_bootstrap_file(target_secret)
    if not removed:
        raise PermissionError(f"Unable to delete bootstrap secret file: {target_secret}")
    return {
        "cleaned": True,
        "secret_file": str(target_secret),
    }


def install_windows_service(*, python_exe: Optional[Path] = None) -> None:
    """Register SE_AI_VSM_Auth Windows service under NT SERVICE\\SE_AI_VSM_Auth."""
    if not is_windows_admin():
        raise PermissionError(
            "Elevated Windows Administrator privileges are required to install SE_AI_VSM_Auth."
        )

    import win32api
    import win32con
    import win32service
    import win32serviceutil

    venv_py = (python_exe or Path(sys.executable)).resolve()
    runtime_info = validate_machine_wide_python_runtime(venv_py)
    venv_root = Path(runtime_info["venv_root"]).resolve()
    base_prefix = Path(runtime_info["base_prefix"]).resolve() if runtime_info.get("base_prefix") else None

    staged = stage_pywin32_service_runtime(venv_root)
    pythonservice_exe = Path(staged["service_exe"]).resolve()

    # Register dotted import path via site-packages .pth so Session 0 resolves src.auth_service_win
    site_pkgs = venv_root / "Lib" / "site-packages"
    if site_pkgs.is_dir():
        (site_pkgs / "se_ai_vsm_project.pth").write_text(str(PROJECT_ROOT) + "\n", encoding="utf-8")

    scm_action = register_or_upgrade_service_in_scm(
        pythonservice_exe=pythonservice_exe,
        python_class="src.auth_service_win.SE_AI_VSM_AuthService",
        service_name=AUTH_SERVICE_NAME,
        display_name=AUTH_SERVICE_DISPLAY_NAME,
        service_account=AUTH_SERVICE_ACCOUNT,
    )

    # Configure unrestricted virtual service SID so NT SERVICE\SE_AI_VSM_Auth resolves in DACLs
    res_sid = _run_sc(["sidtype", AUTH_SERVICE_NAME, "unrestricted"])
    if res_sid.returncode != 0:
        raise RuntimeError(f"sc.exe sidtype failed: {res_sid.stderr or res_sid.stdout}")

    configure_service_failure_recovery(AUTH_SERVICE_NAME)

    # Ensure service environment keeps PYTHONPATH and deterministic PATH in Session 0
    env_entries = build_service_environment(
        project_root=PROJECT_ROOT,
        venv_root=venv_root,
        base_prefix=base_prefix,
    )
    key_path = f"SYSTEM\\CurrentControlSet\\Services\\{AUTH_SERVICE_NAME}"
    reg_key = win32api.RegOpenKeyEx(win32con.HKEY_LOCAL_MACHINE, key_path, 0, win32con.KEY_SET_VALUE)
    try:
        win32api.RegSetValueEx(
            reg_key,
            "Environment",
            0,
            win32con.REG_MULTI_SZ,
            env_entries,
        )
    finally:
        win32api.RegCloseKey(reg_key)

    service_sid = resolve_strict_service_sid(AUTH_SERVICE_ACCOUNT)
    install_acl_info = harden_and_verify_install_tree(
        PROJECT_ROOT,
        service_sid=service_sid,
        venv_root=venv_root,
        apply_acls=True,
    )
    info = provision_storage_and_bootstrap(service_sid=service_sid)

    print(f"[INSTALL] SE_AI_VSM_Auth Windows service {scm_action} and verified successfully.")
    print(f"  Service Name:    {AUTH_SERVICE_NAME}")
    print(f"  Service Account: {AUTH_SERVICE_ACCOUNT} ({service_sid})")
    print(f"  Python Base:     {runtime_info.get('base_prefix')}")
    print(f"  PythonService:   {pythonservice_exe} (class=src.auth_service_win.SE_AI_VSM_AuthService)")
    print(f"  Runtime Targets: {install_acl_info['verified_runtime_targets']} verified RX")
    print(f"  Auth Storage:    {info['auth_dir']}")
    if install_acl_info["secret_files_isolated"]:
        print(
            "  Secret Files:    Isolated to SYSTEM + Administrators only: "
            + ", ".join(install_acl_info["secret_files_isolated"])
        )
    if info["bootstrap_generated"]:
        print(
            "  Bootstrap File:  "
            f"{info['bootstrap_secret_file']} (Administrator-only ACL verified; "
            "consume once in UI then run --cleanup-bootstrap)"
        )
    else:
        print("  Bootstrap State: Already provisioned or initial administrator exists.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Privileged Windows setup utility for SE-AI-VSM Authentication Service."
    )
    parser.add_argument("--install", action="store_true", help="Register service and harden storage.")
    parser.add_argument("--start", action="store_true", help="Start the Windows service.")
    parser.add_argument("--stop", action="store_true", help="Stop the Windows service.")
    parser.add_argument("--uninstall", action="store_true", help="Stop and remove the Windows service.")
    parser.add_argument("--verify-acls", action="store_true", help="Verify ACLs on service storage and install tree.")
    parser.add_argument(
        "--cleanup-bootstrap",
        action="store_true",
        help="Remove consumed plaintext bootstrap secret file after initial admin creation.",
    )
    parser.add_argument(
        "--harden-config",
        action="store_true",
        help="Apply and verify restrictive ACLs on %PROGRAMDATA%\\SE-AI-VSM\\config\\ and .env.",
    )
    parser.add_argument(
        "--app-users",
        action="append",
        default=None,
        help="Authorized Windows security group or principal for external .env read access (repeatable).",
    )
    args = parser.parse_args()

    if args.verify_acls:
        res = verify_all_deployment_acls(authorized_principals=args.app_users)
        print("DACL Verification Passed:", res)
        return

    if args.harden_config:
        if not is_windows_admin():
            raise PermissionError("Administrator privileges required to harden external config ACLs.")
        service_sid = resolve_strict_service_sid(AUTH_SERVICE_ACCOUNT)
        res = provision_external_config_acls(
            authorized_principals=args.app_users,
            service_sid=service_sid,
            apply_acls=True,
        )
        print("External Config ACLs Verified:", res)
        return

    if args.cleanup_bootstrap:
        if not is_windows_admin():
            raise PermissionError("Administrator privileges required to clean up bootstrap secret.")
        res = cleanup_bootstrap_secret_if_consumed()
        print("Bootstrap Secret Cleaned:", res)
        return

    if args.install:
        install_windows_service()
    if args.start:
        if not is_windows_admin():
            raise PermissionError("Administrator privileges required to start service.")
        proc = _run_sc(["start", AUTH_SERVICE_NAME])
        print(proc.stdout or proc.stderr)
    if args.stop:
        if not is_windows_admin():
            raise PermissionError("Administrator privileges required to stop service.")
        proc = _run_sc(["stop", AUTH_SERVICE_NAME])
        print(proc.stdout or proc.stderr)
    if args.uninstall:
        if not is_windows_admin():
            raise PermissionError("Administrator privileges required to uninstall service.")
        _run_sc(["stop", AUTH_SERVICE_NAME])
        proc = _run_sc(["delete", AUTH_SERVICE_NAME])
        print(proc.stdout or proc.stderr)
    if not any(
        (
            args.install,
            args.start,
            args.stop,
            args.uninstall,
            args.verify_acls,
            args.cleanup_bootstrap,
            args.harden_config,
        )
    ):
        parser.print_help()


if __name__ == "__main__":
    main()
