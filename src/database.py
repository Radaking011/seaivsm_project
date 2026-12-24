"""Database connection utilities for SE-AI-VSM.

Manages PostgreSQL connection lifecycle using SQLAlchemy 2.x and the
psycopg driver, loading credentials securely from the project-root .env file.
"""

import os
import sys
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError

from src.config import PROJECT_ROOT, RuntimeConfigError, resolve_runtime_env_path

GUARD_QUERY = """
SELECT 
    current_user,
    session_user,
    r.rolsuper,
    current_database()
FROM pg_roles r
WHERE r.rolname = current_user;
"""


def verify_runtime_identity(
    dbapi_connection: Any,
    expected_role: str,
    expected_db: str,
) -> None:
    """Verify that a DBAPI connection matches expected runtime identity criteria.

    Queries pg_roles using the raw DBAPI connection to verify:
    1. A valid row is returned (fails closed on empty result).
    2. The effective executing role is NOT a PostgreSQL superuser.
    3. The session_user (wire login identity) strictly matches expected_role.
    4. The current_user (effective execution role) strictly matches expected_role.
    5. session_user == current_user (strictly preventing SET ROLE masquerading).
    6. current_database() strictly matches expected_db.

    Guarantees clean transaction termination by unconditionally issuing a
    rollback after the query, ensuring the connection returns to clean IDLE state.

    Args:
        dbapi_connection: Raw DBAPI (psycopg) connection object.
        expected_role: Role name expected to be authenticated and active.
        expected_db: Database name expected to be connected.

    Raises:
        PermissionError: If any identity check fails or superuser is detected.
    """
    cursor = dbapi_connection.cursor()
    validation_err: Optional[Exception] = None
    try:
        cursor.execute(GUARD_QUERY)
        row = cursor.fetchone()
        if row is None:
            raise PermissionError(
                "SECURITY VIOLATION: Unable to determine active PostgreSQL role from pg_roles."
            )

        curr_user, sess_user, is_super, curr_db = row

        if is_super is True:
            raise PermissionError(
                f"SECURITY VIOLATION: Superuser execution prohibited. Role '{curr_user}' has rolsuper=True."
            )
        if sess_user != expected_role:
            raise PermissionError(
                f"SECURITY VIOLATION: Unauthorized session_user '{sess_user}'. Expected '{expected_role}'."
            )
        if curr_user != expected_role:
            raise PermissionError(
                f"SECURITY VIOLATION: Unauthorized current_user '{curr_user}'. Expected '{expected_role}'."
            )
        if sess_user != curr_user:
            raise PermissionError(
                f"SECURITY VIOLATION: Role masquerade detected: session='{sess_user}', current='{curr_user}'."
            )
        if curr_db != expected_db:
            raise PermissionError(
                f"SECURITY VIOLATION: Connected to unauthorized database '{curr_db}'. Expected '{expected_db}'."
            )
    except Exception as exc:
        validation_err = exc
        raise
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        # Unconditionally roll back read query to return raw connection to IDLE state.
        # Fail closed if transaction rollback fails.
        try:
            dbapi_connection.rollback()
        except Exception as rollback_err:
            if validation_err is not None:
                raise PermissionError(
                    f"{validation_err}; additional rollback failure: {rollback_err}"
                ) from validation_err
            else:
                raise PermissionError(
                    "SECURITY VIOLATION: Failed to restore clean transaction state "
                    f"after identity query: {rollback_err}"
                ) from rollback_err


def attach_runtime_identity_guard(
    engine: Engine,
    expected_role: str,
    expected_db: str,
) -> Any:
    """Attach connection checkout listener enforcing runtime identity verification.

    Intercepts every connection checkout from SQLAlchemy's connection pool,
    executing verify_runtime_identity() on the raw DBAPI connection.

    If verification fails:
    1. Closes the raw DBAPI connection immediately.
    2. Invalidates the connection record in the pool so it cannot be reused.
    3. Re-raises the PermissionError, halting application checkout.

    Args:
        engine: SQLAlchemy Engine instance.
        expected_role: Expected PostgreSQL role name.
        expected_db: Expected target database name.

    Returns:
        The registered checkout event listener function.
    """
    @event.listens_for(engine, "checkout")
    def on_checkout(
        dbapi_connection: Any,
        connection_record: Any,
        connection_proxy: Any,
    ) -> None:
        try:
            verify_runtime_identity(dbapi_connection, expected_role, expected_db)
        except Exception as err:
            try:
                dbapi_connection.close()
            except Exception:
                pass
            if connection_record is not None:
                try:
                    connection_record.invalidate(exc=err)
                except Exception:
                    pass
            raise

    return on_checkout

REQUIRED_DB_VARS = (
    "DB_HOST",
    "DB_PORT",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
)

KNOWN_PLACEHOLDERS = {
    "PUT_YOUR_REAL_NEW_PASSWORD_HERE",
    "YOUR_PASSWORD_HERE",
    "YOUR_NEW_PASSWORD_HERE",
    "PASSWORD",
    "CHANGE_ME",
    "<PASSWORD>",
}


def get_database_engine(
    enforce_runtime_role: bool = True,
    expected_role: Optional[str] = None,
    expected_db: Optional[str] = None,
    **kwargs: Any,
) -> Engine:
    """Create and return a SQLAlchemy 2.x Engine instance.

    Loads credentials from the project-root .env file with override=True to
    prevent stale inherited environment variables, validates all required
    parameters, safely constructs the connection URL using SQLAlchemy's
    URL.create() (handling special characters in passwords), and initializes
    the engine with connection pooling enabled.

    When enforce_runtime_role is True (default), attaches the fail-closed runtime
    identity guard to the engine's connection pool checkout listener, verifying
    that every checked-out connection matches the expected runtime role and
    database, and is not a superuser.

    Args:
        enforce_runtime_role: If True, attaches the runtime identity guard to
            connection checkout. Defaults to True.
        expected_role: Optional expected role override. Defaults to DB_USER from .env.
        expected_db: Optional expected database override. Defaults to DB_NAME from .env.
        **kwargs: Optional keyword arguments forwarded to create_engine()
            (e.g., echo=True).

    Returns:
        Engine: Configured SQLAlchemy engine instance.

    Raises:
        FileNotFoundError: If the .env file cannot be found at PROJECT_ROOT.
        ValueError: If any required database environment variable is missing
            or if DB_PORT is not a valid integer.
    """
    env_path = resolve_runtime_env_path(PROJECT_ROOT)
    if not env_path.is_file():
        raise FileNotFoundError(
            f"Environment configuration file not found at: {env_path.resolve()}"
        )

    # Use override=True so changes in .env are always picked up immediately
    load_dotenv(dotenv_path=env_path, override=True)

    missing_vars = [var for var in REQUIRED_DB_VARS if not os.getenv(var)]
    if missing_vars:
        raise ValueError(
            f"Missing required database environment variable(s): {', '.join(missing_vars)}. "
            f"Please configure them in: {env_path.resolve()}"
        )

    db_host = os.getenv("DB_HOST")
    db_port_str = os.getenv("DB_PORT")
    db_name = os.getenv("DB_NAME")
    db_user = os.getenv("DB_USER")
    db_password = os.getenv("DB_PASSWORD")

    try:
        db_port = int(db_port_str)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ValueError(
            f"Invalid DB_PORT value '{db_port_str}': port must be a valid integer."
        ) from exc

    connection_url = URL.create(
        drivername="postgresql+psycopg",
        username=db_user,
        password=db_password,
        host=db_host,
        port=db_port,
        database=db_name,
    )

    engine = create_engine(
        connection_url,
        pool_pre_ping=True,
        **kwargs,
    )

    if enforce_runtime_role:
        target_role = expected_role or db_user
        target_db = expected_db or db_name
        if not target_role:
            raise ValueError(
                "Cannot enforce runtime identity: target role is not configured."
            )
        if not target_db:
            raise ValueError(
                "Cannot enforce runtime identity: target database is not configured."
            )
        attach_runtime_identity_guard(
            engine,
            expected_role=target_role,
            expected_db=target_db,
        )

    return engine


def get_admin_database_engine(**kwargs: Any) -> Engine:
    """Create and return an administrative SQLAlchemy Engine without runtime identity guard.

    Used strictly for administrative diagnostics, schema maintenance, and catalog
    inspection. Does not attach the runtime identity checkout listener.

    Args:
        **kwargs: Keyword arguments forwarded to get_database_engine().

    Returns:
        Engine: Configured SQLAlchemy engine instance without checkout guard.
    """
    return get_database_engine(enforce_runtime_role=False, **kwargs)


def test_connection() -> bool:
    """Test the PostgreSQL connection and print database information.

    Connects to the configured PostgreSQL instance, queries the current
    database name, current user, and PostgreSQL version string, prints them
    to stdout, and ensures the engine is always properly disposed of.

    If authentication fails, provides safe diagnostic feedback (password
    length and placeholder check) without exposing the password or credentials.

    Returns:
        bool: True if connection test succeeded, False otherwise.
    """
    engine: Optional[Engine] = None
    env_path: Optional[Path] = None
    try:
        env_path = resolve_runtime_env_path(PROJECT_ROOT)
        engine = get_database_engine()
        with engine.connect() as connection:
            result = connection.execute(
                text("SELECT current_database(), current_user, version();")
            )
            row = result.fetchone()
            if row is not None:
                database, user, version = row
                print("PostgreSQL connection successful!")
                print(f"Database: {database}")
                print(f"Username: {user}")
                print(f"PostgreSQL Version: {version}")
                return True
            else:
                print(
                    "Connection succeeded, but no database details were returned.",
                    file=sys.stderr,
                )
                return False
    except (OperationalError, DBAPIError) as err:
        err_msg = str(err)
        print("Database connection error encountered.", file=sys.stderr)
        if "password authentication failed" in err_msg:
            current_pwd = os.getenv("DB_PASSWORD", "")
            pwd_len = len(current_pwd)
            is_placeholder = current_pwd.strip().upper() in KNOWN_PLACEHOLDERS

            print(
                f"\n[DIAGNOSTIC] Authentication failed for user '{os.getenv('DB_USER')}' "
                f"connecting to {os.getenv('DB_HOST')}:{os.getenv('DB_PORT')}/{os.getenv('DB_NAME')}.",
                file=sys.stderr,
            )
            print(
                f"[DIAGNOSTIC] .env file loaded from: {env_path.resolve() if env_path else 'unresolved'}",
                file=sys.stderr,
            )
            print(
                f"[DIAGNOSTIC] Password status: length={pwd_len} characters, "
                f"placeholder_detected={is_placeholder}",
                file=sys.stderr,
            )
            if is_placeholder:
                print(
                    "[DIAGNOSTIC] ACTION REQUIRED: The DB_PASSWORD in .env is currently set to a "
                    "placeholder string ('PUT_YOUR_REAL_NEW_PASSWORD_HERE'). "
                    "Please edit .env and replace it with the actual password you assigned to user 'postgres'.",
                    file=sys.stderr,
                )
            else:
                print(
                    "[DIAGNOSTIC] ACTION REQUIRED: PostgreSQL rejected the password configured in .env. "
                    "Please verify that the password in .env matches the password set on the PostgreSQL server.",
                    file=sys.stderr,
                )
        else:
            print(f"[DIAGNOSTIC] Detail: {err_msg}", file=sys.stderr)
        return False
    except SQLAlchemyError as err:
        print(f"SQLAlchemy error during connection test: {err}", file=sys.stderr)
        return False
    except Exception as err:
        print(f"Connection test failed: {err}", file=sys.stderr)
        return False
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    success = test_connection()
    if not success:
        sys.exit(1)
