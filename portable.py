"""Local, single-owner dashboard launcher."""
import argparse
import getpass
import os
import sqlite3
import subprocess
import sys
import warnings
from contextlib import closing

from src.auth import (
    AuthError, AuthService, PasswordPolicyError, UsernamePolicyError,
    normalize_and_validate_username, validate_password_strength,
)
from src.config import (
    AUTH_MODE_ENV_VAR, PROJECT_ROOT, RuntimeConfigError, validate_portable_config,
)


def setup():
    username = normalize_and_validate_username(input("Administrator username: "))
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Password (12+ characters): ")
        confirm = getpass.getpass("Confirm password: ")
    validate_password_strength(password, username=username, confirm_password=confirm)
    with closing(AuthService.portable(create=True)) as service:
        service.create_initial_admin(username, password, confirm)
    print("Administrator created. Start with python portable.py run.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup", "run"))
    args = parser.parse_args(argv)
    try:
        validate_portable_config()
        if args.command == "setup":
            setup()
            return 0
        with closing(AuthService.portable()) as service:
            if not service.has_any_admin():
                raise AuthError("Incomplete setup")
        return subprocess.call(
            [sys.executable, "-m", "streamlit", "run", str(PROJECT_ROOT / "app.py"),
             "--server.address=127.0.0.1"],
            env={**os.environ, AUTH_MODE_ENV_VAR: "portable"}, cwd=PROJECT_ROOT,
        )
    except (PasswordPolicyError, UsernamePolicyError, RuntimeConfigError) as exc:
        print(exc, file=sys.stderr)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("Cancelled. Use an interactive terminal for setup.", file=sys.stderr)
    except FileExistsError:
        print("Portable directory already exists. Try python portable.py run or see README recovery.", file=sys.stderr)
    except (AuthError, OSError, sqlite3.Error):
        print("Portable storage unavailable. For first use run python portable.py setup. "
              "For existing accounts see README recovery.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
