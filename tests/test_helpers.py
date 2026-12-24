"""Test helper utilities for isolated execution against seaivsm_test.

Ensures strict physical isolation:
- Tests ONLY connect to 'seaivsm_test'.
- Fails immediately if attempting to connect to any other database.
- Provides test-specific engine loaders for both app user and admin roles.
"""

from typing import Any, Dict, List, Optional
from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL

from src.config import PROJECT_ROOT, TEST_DATABASE_NAME, TEST_ENV_FILE


def assert_strict_test_database(conn_or_engine: Any) -> None:
    """Ensure connection target is strictly the test database 'seaivsm_test'.
    
    Raises:
        RuntimeError: If connected to any database other than 'seaivsm_test'.
    """
    if hasattr(conn_or_engine, "connect"):
        with conn_or_engine.connect() as conn:
            actual_db = conn.execute(text("SELECT current_database();")).scalar()
    else:
        actual_db = conn_or_engine.execute(text("SELECT current_database();")).scalar()

    if actual_db != TEST_DATABASE_NAME:
        raise RuntimeError(
            f"CRITICAL ISOLATION FAULT: Connection target is '{actual_db}', NOT '{TEST_DATABASE_NAME}'! "
            f"Integration tests are strictly forbidden from executing against any database other than '{TEST_DATABASE_NAME}'."
        )


def get_test_engine(as_admin: bool = False, **kwargs: Any) -> Engine:
    """Return a SQLAlchemy Engine connected to seaivsm_test.

    Args:
        as_admin: If True, connects with administrative privileges (for trigger testing).
                  If False (default), connects as seaivsm_test_app_user (least-privilege).
        **kwargs: Additional kwargs forwarded to create_engine.

    Returns:
        Engine connected to seaivsm_test.
    """
    if not TEST_ENV_FILE.is_file():
        raise FileNotFoundError(f"Test environment file not found at: {TEST_ENV_FILE}")

    env_test = dotenv_values(TEST_ENV_FILE)
    db_name = env_test.get("TEST_DB_NAME", TEST_DATABASE_NAME)
    host = env_test.get("TEST_DB_HOST", "localhost")
    port = int(env_test.get("TEST_DB_PORT", 5432))

    if as_admin:
        user = env_test.get("TEST_DB_ADMIN_USER", "postgres")
        password = env_test.get("TEST_DB_ADMIN_PASSWORD", "")
    else:
        user = env_test.get("TEST_DB_USER", "seaivsm_test_app_user")
        password = env_test.get("TEST_DB_PASSWORD", "")

    url = URL.create(
        drivername="postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=port,
        database=db_name,
    )
    engine = create_engine(url, **kwargs)
    assert_strict_test_database(engine)
    return engine


def seed_test_master_records(engine: Engine) -> None:
    """Idempotently seed master tables in seaivsm_test."""
    assert_strict_test_database(engine)
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO departments (department_id, department_name, description) VALUES
                ('ADMIN', 'Administration & Planning', 'Order release and planning'),
                ('STORE', 'Raw Material Stores', 'Raw material storage'),
                ('CNC', 'CNC Machining', 'CNC milling and turning'),
                ('FINISH', 'Deburring & Finishing', 'Part deburring'),
                ('QUALITY', 'Quality Assurance', 'Dimensional QA'),
                ('PACK', 'Packaging', 'Protective packaging'),
                ('LOGISTICS', 'Logistics & Dispatch', 'Shipping and logistics')
            ON CONFLICT (department_id) DO NOTHING;

            INSERT INTO product_families (product_family_id, product_family_name, description) VALUES
                ('Carbide Drill', 'Carbide Drill', 'Solid carbide drill bits'),
                ('End Mill', 'End Mill', 'Multi-flute end mills')
            ON CONFLICT (product_family_id) DO NOTHING;

            INSERT INTO machines (machine_id, machine_name, department_id, is_active) VALUES
                ('CNC-01', 'CNC Milling Center 01', 'CNC', TRUE),
                ('CNC-02', 'CNC Milling Center 02', 'CNC', TRUE)
            ON CONFLICT (machine_id) DO NOTHING;

            INSERT INTO operators (operator_id, operator_name, department_id, is_active) VALUES
                ('OP-01', 'Operator 01', 'CNC', TRUE),
                ('OP-02', 'Operator 02', 'QUALITY', TRUE)
            ON CONFLICT (operator_id) DO NOTHING;

            INSERT INTO activities (activity_name, department_id, description) VALUES
                ('Order Released', 'ADMIN', 'Planning order release'),
                ('Material Issue', 'STORE', 'Store raw material issue'),
                ('CNC Setup', 'CNC', 'Machine tool setup'),
                ('CNC Machining', 'CNC', 'Primary CNC cut'),
                ('Deburring', 'FINISH', 'Manual edge deburr'),
                ('Quality Inspection', 'QUALITY', 'Sampling inspection gate'),
                ('Packing', 'PACK', 'Protective packaging'),
                ('Dispatch', 'LOGISTICS', 'Customer shipping dispatch')
            ON CONFLICT (department_id, activity_name) DO NOTHING;

            INSERT INTO activity_value_mappings (activity_id, product_family_id, value_classification, rationale)
            SELECT a.activity_id, NULL, 'UNKNOWN', 'Default UNKNOWN mapping'
            FROM activities a
            ON CONFLICT (activity_id) WHERE product_family_id IS NULL DO NOTHING;
        """))


def create_isolated_test_order(engine: Engine, case_id: str) -> List[int]:
    """Create an isolated test order with 8 events in seaivsm_test and return event_pks."""
    assert_strict_test_database(engine)
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO production_orders (case_id, product_family_id, order_status, planned_start_time)
                VALUES (:c, 'Carbide Drill', 'completed', '2026-01-01 08:00:00+05:30')
                ON CONFLICT (case_id) DO NOTHING;
            """),
            {"c": case_id},
        )

        # Get activities
        acts = conn.execute(text("SELECT activity_id, activity_name FROM activities ORDER BY activity_id;")).fetchall()

        event_pks = []
        for idx, act in enumerate(acts, start=1):
            # Check if event already exists
            existing_pk = conn.execute(
                text("SELECT event_pk FROM production_events WHERE case_id = :c AND event_id = :eid;"),
                {"c": case_id, "eid": idx},
            ).scalar()

            if existing_pk is not None:
                event_pks.append(existing_pk)
            else:
                row = conn.execute(
                    text("""
                        INSERT INTO production_events (
                            source_record_id, case_id, event_id, activity_id,
                            machine_id, operator_id, start_time, end_time, duration_minutes,
                            event_status, is_rework, data_origin
                        ) VALUES (
                            :s, :c, :eid, :aid,
                            'CNC-01', 'OP-01',
                            '2026-01-01 08:00:00+05:30'::timestamptz + (:eid * interval '30 minute'),
                            '2026-01-01 08:30:00+05:30'::timestamptz + (:eid * interval '30 minute'),
                            30.0, 'completed', FALSE, 'test'
                        )
                        RETURNING event_pk;
                    """),
                    {"s": f"{case_id}-EVT-{idx}", "c": case_id, "eid": idx, "aid": act.activity_id},
                ).fetchone()
                event_pks.append(row[0])

    return event_pks
