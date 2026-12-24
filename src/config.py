import ctypes
import os
from pathlib import Path
from typing import Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"
OUTPUT_DIR = PROJECT_ROOT / "outputs"

# Authentication Configuration (Local Offline Auth Store & Windows Service)
AUTH_DB_ENV_VAR = "SE_AI_VSM_AUTH_DB"
AUTH_MODE_ENV_VAR = "SE_AI_VSM_AUTH_MODE"
AUTH_PIPE_ENV_VAR = "SE_AI_VSM_AUTH_PIPE"
AUTH_SERVICE_AUTH_DIR_ENV_VAR = "SE_AI_VSM_SERVICE_AUTH_DIR"
AUTH_BOOTSTRAP_DIR_ENV_VAR = "SE_AI_VSM_BOOTSTRAP_DIR"
ENV_FILE_ENV_VAR = "SE_AI_VSM_ENV_FILE"
APP_USER_PRINCIPALS_ENV_VAR = "SE_AI_VSM_APP_PRINCIPALS"
AUTH_IDLE_TIMEOUT_ENV_VAR = "SE_AI_VSM_AUTH_IDLE_TIMEOUT_SECONDS"


class RuntimeConfigError(RuntimeError):
    """Raised when runtime environment configuration is missing, unsafe, or invalid."""
DEFAULT_AUTH_IDLE_TIMEOUT_SECONDS = 1800
DEFAULT_AUTH_SESSION_MAX_AGE_SECONDS = 28800

AUTH_SERVICE_NAME = "SE_AI_VSM_Auth"
AUTH_SERVICE_DISPLAY_NAME = "SE-AI-VSM Offline Authentication Service"
AUTH_SERVICE_ACCOUNT = r"NT SERVICE\SE_AI_VSM_Auth"
AUTH_PIPE_NAME = r"\\.\pipe\SE_AI_VSM_Auth"


def get_default_auth_dir() -> Path:
    """Return the user-private local application-data directory outside the repository."""
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base_dir = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    else:
        xdg_data_home = os.environ.get("XDG_DATA_HOME")
        base_dir = Path(xdg_data_home) if xdg_data_home else (Path.home() / ".local" / "share")
    return (base_dir / "SE-AI-VSM").resolve()


def get_auth_db_path() -> Path:
    """Resolve the SQLite authentication database path outside the Git repository by default."""
    configured = os.environ.get(AUTH_DB_ENV_VAR, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return get_default_auth_dir() / "auth.db"


def get_program_data_root() -> Path:
    """Return shared machine program-data directory (e.g., C:\\ProgramData\\SE-AI-VSM)."""
    if os.name == "nt":
        program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        return (Path(program_data) / "SE-AI-VSM").resolve()
    return (Path("/var/lib") / "se-ai-vsm").resolve()


def get_service_auth_dir() -> Path:
    """Return the privilege-separated service authentication storage directory."""
    configured = os.environ.get(AUTH_SERVICE_AUTH_DIR_ENV_VAR, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return get_program_data_root() / "auth"


def get_service_auth_db_path() -> Path:
    """Return the service-owned SQLite authentication database path."""
    return get_service_auth_dir() / "auth.db"


def get_bootstrap_secret_dir() -> Path:
    """Return the Windows-Administrator-only directory storing the bootstrap secret."""
    configured = os.environ.get(AUTH_BOOTSTRAP_DIR_ENV_VAR, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return get_program_data_root() / "bootstrap"


def get_bootstrap_secret_file() -> Path:
    """Return path to the one-time initial administrator bootstrap secret file."""
    return get_bootstrap_secret_dir() / "initial_admin_bootstrap.secret"


def get_service_config_dir() -> Path:
    """Return the protected machine-level configuration directory outside install root."""
    return get_program_data_root() / "config"


def get_service_env_file() -> Path:
    """Return the preferred outside-install-root .env path for shared hosts."""
    return get_service_config_dir() / ".env"


def _is_reparse_or_symlink_path(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS reparse point."""
    try:
        if os.path.islink(path) or path.is_symlink():
            return True
        if os.name == "nt" and os.path.lexists(path):
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs != -1 and (attrs & 0x0400):  # FILE_ATTRIBUTE_REPARSE_POINT
                return True
    except OSError:
        return True
    return False


def resolve_service_external_env_paths() -> Tuple[Path, Path]:
    """Resolve approved (config_dir, env_file) in service mode, rejecting escapes & reparse points."""
    approved_dir_raw = get_service_config_dir()
    if _is_reparse_or_symlink_path(approved_dir_raw):
        raise RuntimeConfigError(
            "Approved configuration directory cannot be a symlink or reparse point."
        )
    approved_dir = approved_dir_raw.resolve()

    explicit = os.environ.get(ENV_FILE_ENV_VAR, "").strip()
    if explicit:
        candidate_raw = Path(explicit).expanduser()
        if not candidate_raw.is_absolute():
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} must be an absolute path inside the approved configuration directory."
            )
        abs_raw = Path(os.path.abspath(str(candidate_raw)))
        try:
            rel_parts = abs_raw.relative_to(Path(os.path.abspath(str(approved_dir)))).parts
        except ValueError as exc:
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} must reside inside the approved configuration directory."
            ) from exc
        if not rel_parts:
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} must identify a file inside the approved configuration directory."
            )
        cur = approved_dir
        for part in rel_parts:
            cur = cur / part
            if _is_reparse_or_symlink_path(cur):
                raise RuntimeConfigError(
                    f"{ENV_FILE_ENV_VAR} path cannot contain symlinks or reparse points."
                )
        candidate = abs_raw.resolve()
        if candidate == approved_dir or not candidate.is_relative_to(approved_dir):
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} must resolve inside the approved configuration directory."
            )
        if candidate.exists() and not candidate.is_file():
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} target must be a regular file."
            )
        return approved_dir, candidate

    default_raw = approved_dir / ".env"
    if _is_reparse_or_symlink_path(default_raw):
        raise RuntimeConfigError(
            "External service configuration file cannot be a symlink or reparse point."
        )
    resolved_default = default_raw.resolve()
    if resolved_default == approved_dir or not resolved_default.is_relative_to(approved_dir):
        raise RuntimeConfigError(
            "External service configuration file must resolve inside the approved configuration directory."
        )
    return approved_dir, resolved_default


def resolve_runtime_env_path(
    project_root: Path = PROJECT_ROOT,
    *,
    auth_mode: Optional[str] = None,
    verify_dacl: bool = True,
) -> Path:
    """Resolve runtime .env path fail-closed in service mode without install-root fallback."""
    effective_mode = (auth_mode or get_auth_mode()).strip().lower()

    if effective_mode == "service":
        approved_dir, target_env = resolve_service_external_env_paths()
        if not approved_dir.is_dir():
            raise RuntimeConfigError(
                "Approved service configuration directory does not exist."
            )
        if not target_env.is_file() or _is_reparse_or_symlink_path(target_env):
            raise RuntimeConfigError(
                "Service mode requires a regular external database configuration file inside "
                "the approved configuration directory; silent fallback to installation-root .env is prohibited."
            )
        if verify_dacl:
            from src.windows_security import verify_service_runtime_env_security

            try:
                verify_service_runtime_env_security(approved_dir, target_env)
            except Exception as exc:
                raise RuntimeConfigError(
                    f"External database configuration security verification failed: {exc}"
                ) from exc
        return target_env

    explicit = os.environ.get(ENV_FILE_ENV_VAR, "").strip()
    if explicit:
        candidate_raw = Path(explicit).expanduser()
        if not candidate_raw.is_absolute():
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} must specify an absolute path to a configuration file."
            )
        if _is_reparse_or_symlink_path(candidate_raw):
            raise RuntimeConfigError(
                f"{ENV_FILE_ENV_VAR} cannot reference a symlink or reparse point."
            )
        candidate = candidate_raw.resolve()
        if not candidate.is_file():
            raise RuntimeConfigError(
                f"Configured {ENV_FILE_ENV_VAR} target does not exist or is not a regular file."
            )
        return candidate

    service_env = get_service_env_file()
    if service_env.exists() and service_env.is_file() and not _is_reparse_or_symlink_path(service_env):
        return service_env.resolve()

    fallback = (project_root / ".env").resolve()
    if not fallback.is_absolute():
        raise RuntimeConfigError("Resolved fallback configuration path must be absolute.")
    return fallback


def get_auth_pipe_name() -> str:
    """Return the Windows Named Pipe path used by clients and the auth service."""
    configured = os.environ.get(AUTH_PIPE_ENV_VAR, "").strip()
    return configured if configured else AUTH_PIPE_NAME


def validate_portable_config() -> None:
    mode = os.environ.get(AUTH_MODE_ENV_VAR, "").strip().lower()
    overrides = (AUTH_DB_ENV_VAR, AUTH_PIPE_ENV_VAR, AUTH_SERVICE_AUTH_DIR_ENV_VAR,
                 AUTH_BOOTSTRAP_DIR_ENV_VAR)
    if mode not in ("", "portable") or any(os.environ.get(k, "").strip() for k in overrides):
        raise RuntimeConfigError("Portable authentication conflicts with existing authentication settings.")


def get_auth_mode() -> str:
    """Return active auth client mode (managed service by default)."""
    explicit_mode = os.environ.get(AUTH_MODE_ENV_VAR, "").strip().lower()
    if explicit_mode == "portable":
        validate_portable_config()
        return explicit_mode
    if explicit_mode in ("service", "direct"):
        return explicit_mode
    if os.environ.get(AUTH_DB_ENV_VAR, "").strip():
        return "direct"
    return "service"


def get_auth_idle_timeout_seconds() -> int:
    """Return validated idle-session timeout in seconds."""
    raw = os.environ.get(AUTH_IDLE_TIMEOUT_ENV_VAR, "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 60 <= parsed <= 86400:
                return parsed
        except ValueError:
            pass
    return DEFAULT_AUTH_IDLE_TIMEOUT_SECONDS

RANDOM_SEED = 42
NUMBER_OF_ORDERS = 120

REQUIRED_COLUMNS = [
    "case_id",
    "event_id",
    "activity",
    "product_family",
    "machine_id",
    "operator_id",
    "start_time",
    "end_time",
    "duration_minutes",
    "event_status",
    "is_rework",
]

# Test Database Configuration (Checkpoint 1 Isolation)
TEST_ENV_FILE = PROJECT_ROOT / ".env.test"
TEST_DATABASE_NAME = "seaivsm_test"
