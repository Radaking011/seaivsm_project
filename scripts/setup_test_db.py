"""Test Database Setup Utility for SE-AI-VSM.

Creates and initializes the dedicated test database 'seaivsm_test' and the
separate test application role 'seaivsm_test_app_user'.

Safety Invariants:
- Maintenance operations connect strictly to the maintenance database 'postgres'.
- Never connects to, modifies, or queries the production database 'seaivsm_db'.
- All test role privileges are strictly restricted to 'seaivsm_test'.
"""

import os
import sys
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

TEST_APP_USER = "seaivsm_test_app_user"
TEST_APP_PASSWORD = "SeaivsmTestAppPassword_2026_Secure!"
TEST_DB_NAME = "seaivsm_test"


def setup_test_database() -> None:
    """Create seaivsm_test, role seaivsm_test_app_user, and apply schemas."""
    # 1. Read admin connection settings from .env (admin user/host/port/pw)
    prod_env = dotenv_values(PROJECT_ROOT / ".env")
    admin_user = prod_env.get("DB_ADMIN_USER", prod_env.get("DB_USER", "postgres"))
    admin_password = prod_env.get("DB_ADMIN_PASSWORD", prod_env.get("DB_PASSWORD", ""))
    host = prod_env.get("DB_HOST", "localhost")
    port = int(prod_env.get("DB_PORT", 5432))

    print("[SETUP TEST DB] Connecting to maintenance database 'postgres' as admin...")
    maint_url = URL.create(
        drivername="postgresql+psycopg",
        username=admin_user,
        password=admin_password,
        host=host,
        port=port,
        database="postgres",
    )

    maint_engine = create_engine(maint_url, isolation_level="AUTOCOMMIT")

    with maint_engine.connect() as conn:
        # Strict Maintenance Connection Guard
        cur_db = conn.execute(text("SELECT current_database();")).scalar()
        if cur_db != "postgres":
            raise RuntimeError(
                f"SAFETY VIOLATION: Maintenance connection must be 'postgres', got '{cur_db}'! Aborting."
            )
        print(f"  -> Maintenance connection verified: {cur_db}")

        # 2. Idempotent creation of cluster-level role seaivsm_test_app_user
        print(f"[SETUP TEST DB] Ensuring cluster role '{TEST_APP_USER}' exists with LOGIN...")
        role_exists = conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = :r;"),
            {"r": TEST_APP_USER},
        ).scalar()

        if not role_exists:
            conn.execute(
                text(f"CREATE ROLE {TEST_APP_USER} WITH LOGIN PASSWORD '{TEST_APP_PASSWORD}';")
            )
            print(f"  -> Created role {TEST_APP_USER}")
        else:
            conn.execute(
                text(f"ALTER ROLE {TEST_APP_USER} WITH LOGIN PASSWORD '{TEST_APP_PASSWORD}';")
            )
            print(f"  -> Updated password and verified LOGIN for role {TEST_APP_USER}")

        # Ensure test app role is not superuser and cannot create DBs
        conn.execute(text(f"ALTER ROLE {TEST_APP_USER} WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;"))

        # 3. Drop and recreate seaivsm_test strictly by exact name
        print(f"[SETUP TEST DB] Recreating database '{TEST_DB_NAME}'...")
        conn.execute(text("""
            SELECT pg_terminate_backend(pid) 
            FROM pg_stat_activity 
            WHERE datname = 'seaivsm_test' AND pid != pg_backend_pid();
        """))
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE);"))
        conn.execute(text(f"CREATE DATABASE {TEST_DB_NAME} OWNER {admin_user};"))
        print(f"  -> Database '{TEST_DB_NAME}' created cleanly.")

    maint_engine.dispose()

    # 4. Connect to seaivsm_test as admin to apply schemas
    print(f"[SETUP TEST DB] Connecting to '{TEST_DB_NAME}' as admin to apply schemas...")
    test_admin_url = URL.create(
        drivername="postgresql+psycopg",
        username=admin_user,
        password=admin_password,
        host=host,
        port=port,
        database=TEST_DB_NAME,
    )
    test_admin_engine = create_engine(test_admin_url, isolation_level="AUTOCOMMIT")

    with test_admin_engine.connect() as conn:
        # Strict Test Database Guard
        cur_db = conn.execute(text("SELECT current_database();")).scalar()
        if cur_db != TEST_DB_NAME:
            raise RuntimeError(
                f"SAFETY VIOLATION: Expected database '{TEST_DB_NAME}', got '{cur_db}'! Aborting."
            )
        print(f"  -> Target database verified: {cur_db}")

        # Read and apply sql/schema.sql
        print("[SETUP TEST DB] Applying sql/schema.sql...")
        schema_sql = (PROJECT_ROOT / "sql" / "schema.sql").read_text(encoding="utf-8")
        conn.execute(text(schema_sql))
        print("  -> sql/schema.sql applied successfully.")

        # Read and apply sql/migrations/m6_classification_schema.sql
        print("[SETUP TEST DB] Applying sql/migrations/m6_classification_schema.sql...")
        m6_sql = (PROJECT_ROOT / "sql" / "migrations" / "m6_classification_schema.sql").read_text(encoding="utf-8")
        conn.execute(text(m6_sql))
        print("  -> sql/migrations/m6_classification_schema.sql applied successfully.")

        # 5. Apply verified least-privilege grants to seaivsm_test_app_user inside seaivsm_test
        print(f"[SETUP TEST DB] Granting least privileges to '{TEST_APP_USER}' on '{TEST_DB_NAME}'...")
        conn.execute(text(f"GRANT CONNECT ON DATABASE {TEST_DB_NAME} TO {TEST_APP_USER};"))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {TEST_APP_USER};"))

        # Master reference tables: SELECT, INSERT only (no UPDATE, no DELETE, no TRUNCATE)
        conn.execute(text(f"""
            GRANT SELECT, INSERT ON departments, product_families, machines, operators, activities, activity_value_mappings
            TO {TEST_APP_USER};
            REVOKE UPDATE, DELETE, TRUNCATE ON activities FROM {TEST_APP_USER};
        """))

        # Transactional tables (test scope): SELECT, INSERT, UPDATE on production_events (required for SELECT ... FOR UPDATE)
        conn.execute(text(f"""
            GRANT SELECT, INSERT ON production_orders
            TO {TEST_APP_USER};
            GRANT SELECT, INSERT, UPDATE ON production_events
            TO {TEST_APP_USER};
        """))
        conn.execute(text(f"REVOKE DELETE, TRUNCATE ON production_events FROM {TEST_APP_USER};"))

        # Classification tables: SELECT, INSERT, UPDATE on event_classifications (no DELETE, no TRUNCATE)
        conn.execute(text(f"""
            GRANT SELECT, INSERT, UPDATE ON event_classifications
            TO {TEST_APP_USER};
        """))
        conn.execute(text(f"REVOKE DELETE, TRUNCATE ON event_classifications FROM {TEST_APP_USER};"))

        # Audit ledger: SELECT, INSERT only on classification_history (no UPDATE, no DELETE, no TRUNCATE)
        conn.execute(text(f"""
            GRANT SELECT, INSERT ON classification_history
            TO {TEST_APP_USER};
        """))
        conn.execute(text(f"REVOKE UPDATE, DELETE, TRUNCATE ON classification_history FROM {TEST_APP_USER};"))

        # Analytical view
        conn.execute(text(f"GRANT SELECT ON v_vsm_event_log TO {TEST_APP_USER};"))

        # Sequences
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {TEST_APP_USER};"))
        print(f"  -> Granted verified privileges to '{TEST_APP_USER}'.")

    test_admin_engine.dispose()

    # 6. Generate .env.test
    env_test_path = PROJECT_ROOT / ".env.test"
    print(f"[SETUP TEST DB] Writing test configuration to '{env_test_path}'...")
    env_test_content = f"""# Test Environment Configuration for SE-AI-VSM (Checkpoint 1)
# DO NOT COMMIT TO VERSION CONTROL

TEST_DB_NAME={TEST_DB_NAME}
TEST_DB_USER={TEST_APP_USER}
TEST_DB_PASSWORD={TEST_APP_PASSWORD}
TEST_DB_HOST={host}
TEST_DB_PORT={port}

# Test Admin Credentials (for database setup/teardown in tests)
TEST_DB_ADMIN_USER={admin_user}
TEST_DB_ADMIN_PASSWORD={admin_password}
"""
    env_test_path.write_text(env_test_content, encoding="utf-8")
    print("  -> .env.test written successfully.")

    print("\n[SETUP TEST DB] Verification Complete!")
    print(f"  Database '{TEST_DB_NAME}' initialized.")
    print(f"  Role '{TEST_APP_USER}' configured.")
    print("  Production database 'seaivsm_db' remained 100% untouched.")


if __name__ == "__main__":
    setup_test_database()
