"""Database loader for SE-AI-VSM.

Loads synthetic manufacturing orders and events into PostgreSQL following
the schema defined in sql/schema.sql. Handles master record initialization,
timestamp timezone localization, foreign key resolution, and idempotent
transactional ingestion.
"""

from __future__ import annotations

import os
import random
import sys
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine, Connection
from sqlalchemy.exc import DBAPIError

from src.config import NUMBER_OF_ORDERS, RANDOM_SEED, PROJECT_ROOT, resolve_runtime_env_path
from src.database import get_database_engine
from src.synthetic_data import ACTIVITIES, generate_synthetic_events
from src.validation import validate_event_log
from src.value_classification import DEFAULT_RULE_VERSION, ValueClassificationEngine

# Master reference data definitions
DEPARTMENTS: list[dict[str, str]] = [
    {"department_id": "ADMIN", "department_name": "Administration & Planning", "description": "Order release and production planning"},
    {"department_id": "STORE", "department_name": "Raw Material Stores", "description": "Raw material receipt, storage and issue"},
    {"department_id": "CNC", "department_name": "CNC Machining", "description": "CNC milling, turning and tooling operations"},
    {"department_id": "FINISH", "department_name": "Deburring & Finishing", "description": "Manual and mechanical part finishing"},
    {"department_id": "QUALITY", "department_name": "Quality Assurance", "description": "Dimensional and surface quality inspection"},
    {"department_id": "PACK", "department_name": "Packaging", "description": "Protective packaging and order staging"},
    {"department_id": "LOGISTICS", "department_name": "Logistics & Dispatch", "description": "Shipping, logistics and customer dispatch"},
]

PRODUCT_FAMILIES: list[dict[str, str]] = [
    {"product_family_id": "Carbide Drill", "product_family_name": "Carbide Drill", "description": "High-performance solid carbide drill bits"},
    {"product_family_id": "Threading Tap", "product_family_name": "Threading Tap", "description": "Precision threading taps for industrial machining"},
    {"product_family_id": "End Mill", "product_family_name": "End Mill", "description": "Multi-flute CNC milling end mills"},
]

MACHINES: list[dict[str, Any]] = [
    {"machine_id": "CNC-01", "machine_name": "CNC Milling Center 01", "department_id": "CNC", "is_active": True},
    {"machine_id": "CNC-02", "machine_name": "CNC Milling Center 02", "department_id": "CNC", "is_active": True},
    {"machine_id": "CNC-03", "machine_name": "CNC Turning Center 03", "department_id": "CNC", "is_active": True},
    {"machine_id": "CNC-04", "machine_name": "CNC Turning Center 04", "department_id": "CNC", "is_active": True},
]

OPERATORS: list[dict[str, Any]] = [
    {"operator_id": f"OP-{i:02d}", "operator_name": f"Operator {i:02d}", "department_id": None, "is_active": True}
    for i in range(1, 13)
]

VALID_MACHINE_IDS = {m["machine_id"] for m in MACHINES}


def get_configured_timezone() -> ZoneInfo:
    """Return the configured ZoneInfo from DB_TIMEZONE or default to Asia/Kolkata."""
    env_path = resolve_runtime_env_path(PROJECT_ROOT)
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path, override=True)
    tz_name = os.getenv("DB_TIMEZONE", "Asia/Kolkata")
    return ZoneInfo(tz_name)


def load_master_records(conn: Connection) -> dict[str, int]:
    """Insert master entities idempotently into PostgreSQL.

    Inserts departments, product_families, machines, operators, and activities
    using ON CONFLICT DO NOTHING to avoid duplicate entries.

    Returns:
        dict[str, int]: Activity mapping from (department_id, activity_name) to activity_id.
    """
    # 1. Departments
    conn.execute(
        text("""
            INSERT INTO departments (department_id, department_name, description)
            VALUES (:department_id, :department_name, :description)
            ON CONFLICT (department_id) DO NOTHING;
        """),
        DEPARTMENTS,
    )

    # 2. Product Families
    conn.execute(
        text("""
            INSERT INTO product_families (product_family_id, product_family_name, description)
            VALUES (:product_family_id, :product_family_name, :description)
            ON CONFLICT (product_family_id) DO NOTHING;
        """),
        PRODUCT_FAMILIES,
    )

    # 3. Machines
    conn.execute(
        text("""
            INSERT INTO machines (machine_id, machine_name, department_id, is_active)
            VALUES (:machine_id, :machine_name, :department_id, :is_active)
            ON CONFLICT (machine_id) DO NOTHING;
        """),
        MACHINES,
    )

    # 4. Operators
    conn.execute(
        text("""
            INSERT INTO operators (operator_id, operator_name, department_id, is_active)
            VALUES (:operator_id, :operator_name, :department_id, :is_active)
            ON CONFLICT (operator_id) DO NOTHING;
        """),
        OPERATORS,
    )

    # 5. Activities (from ACTIVITIES tuple)
    activities_payload = [
        {"activity_name": name, "department_id": dept, "description": f"{name} in {dept}"}
        for name, dept in ACTIVITIES
    ]
    conn.execute(
        text("""
            INSERT INTO activities (activity_name, department_id, description)
            VALUES (:activity_name, :department_id, :description)
            ON CONFLICT (department_id, activity_name) DO NOTHING;
        """),
        activities_payload,
    )

    # Build activity lookup mapping: (department_id, activity_name) -> activity_id
    res = conn.execute(
        text("SELECT activity_id, department_id, activity_name FROM activities;")
    )
    activity_map: dict[str, int] = {
        f"{row.department_id}:{row.activity_name}": row.activity_id
        for row in res.fetchall()
    }

    # 6. Seed baseline default UNKNOWN mappings in activity_value_mappings
    # In accordance with Lean research integrity, unverified activities default to UNKNOWN
    avm_payload = [
        {
            "activity_id": act_id,
            "value_classification": "UNKNOWN",
            "rationale": "Default UNKNOWN mapping in production database pending verified customer drawings and engineering work instructions.",
        }
        for act_id in activity_map.values()
    ]
    conn.execute(
        text("""
            INSERT INTO activity_value_mappings (activity_id, product_family_id, value_classification, rationale)
            VALUES (:activity_id, NULL, :value_classification, :rationale)
            ON CONFLICT (activity_id) WHERE product_family_id IS NULL DO NOTHING;
        """),
        avm_payload,
    )

    return activity_map


def load_orders(conn: Connection, df: pd.DataFrame, tz: ZoneInfo) -> int:
    """Insert distinct production orders into production_orders table.

    Args:
        conn: Active SQLAlchemy connection in a transaction.
        df: DataFrame of validated events.
        tz: Configured plant ZoneInfo for timestamp localization.

    Returns:
        int: Number of orders processed for insertion.
    """
    orders_data: list[dict[str, Any]] = []
    for case_id, group in df.groupby("case_id"):
        product_family = group["product_family"].iloc[0]
        # Planned start time is localized minimum start_time of the order
        min_start = pd.to_datetime(group["start_time"].min())
        if min_start.tzinfo is None:
            min_start = min_start.replace(tzinfo=tz)

        orders_data.append({
            "case_id": case_id,
            "product_family_id": product_family,
            "order_status": "completed",
            "planned_start_time": min_start,
        })

    conn.execute(
        text("""
            INSERT INTO production_orders (case_id, product_family_id, order_status, planned_start_time)
            VALUES (:case_id, :product_family_id, :order_status, :planned_start_time)
            ON CONFLICT (case_id) DO NOTHING;
        """),
        orders_data,
    )
    return len(orders_data)


def load_events(
    conn: Connection,
    df: pd.DataFrame,
    activity_map: dict[str, int],
    tz: ZoneInfo,
) -> int:
    """Insert production events into production_events table.

    Resolves activity_id foreign keys, sets machine_id to NULL for non-machine
    activities, localizes start_time and end_time to the operational timezone,
    and prevents duplicate records using ON CONFLICT (case_id, event_id).

    Args:
        conn: Active SQLAlchemy connection in a transaction.
        df: DataFrame of validated events.
        activity_map: Lookup dictionary mapping "dept:activity" to activity_id.
        tz: Configured plant ZoneInfo for timestamp localization.

    Returns:
        int: Number of event records processed for insertion.
    """
    # Create activity name to department mapping from ACTIVITIES reference
    act_to_dept = {name: dept for name, dept in ACTIVITIES}

    events_payload: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        case_id = str(row["case_id"])
        event_id = int(row["event_id"])
        activity_name = str(row["activity"])
        dept = act_to_dept.get(activity_name, "")
        map_key = f"{dept}:{activity_name}"

        activity_id = activity_map.get(map_key)
        if activity_id is None:
            raise KeyError(
                f"Cannot resolve activity_id for activity '{activity_name}' in department '{dept}'."
            )

        # Set machine_id to NULL if it is not an actual machine (e.g. if it is a department name)
        raw_machine_id = str(row["machine_id"]) if pd.notna(row["machine_id"]) else None
        machine_id = raw_machine_id if raw_machine_id in VALID_MACHINE_IDS else None

        # Resolve operator
        operator_id = str(row["operator_id"]) if pd.notna(row["operator_id"]) else None

        # Convert naive timestamps to timezone-aware (Asia/Kolkata)
        start_time = pd.to_datetime(row["start_time"])
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=tz)

        end_time = pd.to_datetime(row["end_time"]) if pd.notna(row["end_time"]) else None
        if end_time is not None and end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=tz)

        duration = float(row["duration_minutes"]) if pd.notna(row["duration_minutes"]) else None
        is_rework = bool(row["is_rework"])
        event_status = str(row.get("event_status", "completed"))
        data_origin = str(row.get("data_origin", "synthetic"))
        source_record_id = f"{case_id}-E{event_id:02d}"

        events_payload.append({
            "source_record_id": source_record_id,
            "case_id": case_id,
            "event_id": event_id,
            "activity_id": activity_id,
            "machine_id": machine_id,
            "operator_id": operator_id,
            "start_time": start_time,
            "end_time": end_time,
            "duration_minutes": duration,
            "event_status": event_status,
            "is_rework": is_rework,
            "data_origin": data_origin,
        })

    conn.execute(
        text("""
            INSERT INTO production_events (
                source_record_id,
                case_id,
                event_id,
                activity_id,
                machine_id,
                operator_id,
                start_time,
                end_time,
                duration_minutes,
                event_status,
                is_rework,
                data_origin
            )
            VALUES (
                :source_record_id,
                :case_id,
                :event_id,
                :activity_id,
                :machine_id,
                :operator_id,
                :start_time,
                :end_time,
                :duration_minutes,
                :event_status,
                :is_rework,
                :data_origin
            )
            ON CONFLICT (case_id, event_id) DO NOTHING;
        """),
        events_payload,
    )
    return len(events_payload)


def ingest_synthetic_data(
    number_of_orders: int = NUMBER_OF_ORDERS,
    seed: int = RANDOM_SEED,
    engine: Optional[Engine] = None,
) -> dict[str, Any]:
    """Generate and ingest synthetic manufacturing data into PostgreSQL.

    Steps:
    1. Generates 120 orders and 960 events using generate_synthetic_events().
    2. Validates records with validate_event_log().
    3. Runs an atomic transaction to insert masters, orders, and events.
    4. Confirms row counts and foreign key resolution.

    Args:
        number_of_orders: Number of orders to generate (default 120).
        seed: Random seed for reproducibility (default 42).
        engine: Optional SQLAlchemy engine. If None, uses get_database_engine().

    Returns:
        dict[str, Any]: Summary metrics of the ingestion run.
    """
    # 1. Generate synthetic data
    print(f"[INGESTION] Generating synthetic data: {number_of_orders} orders (seed={seed})...")
    events_df = generate_synthetic_events(number_of_orders=number_of_orders, seed=seed)

    # 2. Validate records prior to database interaction
    print("[INGESTION] Validating synthetic events...")
    validation_errors = validate_event_log(events_df)
    if validation_errors:
        raise ValueError(f"Data validation failed prior to ingestion: {validation_errors}")
    print(f"  -> Validation passed: {len(events_df)} events verified.")

    # 3. Timezone configuration
    tz = get_configured_timezone()
    print(f"[INGESTION] Operational timezone: {tz.key}")

    # 4. Ingest atomically inside a single database transaction with bounded retry
    created_engine = False
    if engine is None:
        engine = get_database_engine()
        created_engine = True

    MAX_INGESTION_ATTEMPTS = 3
    TRANSIENT_SQLSTATES = {"40P01", "40001"}
    BASE_BACKOFF_SECONDS = 0.1

    try:
        activity_map: dict[str, int] = {}
        orders_count = 0
        events_count = 0

        for attempt in range(1, MAX_INGESTION_ATTEMPTS + 1):
            try:
                with engine.begin() as conn:
                    print(f"[INGESTION] Loading master reference tables (idempotent, attempt {attempt}/{MAX_INGESTION_ATTEMPTS})...")
                    activity_map = load_master_records(conn)
                    print(f"  -> Master tables ready. Resolved {len(activity_map)} activities.")

                    print("[INGESTION] Loading production orders...")
                    orders_count = load_orders(conn, events_df, tz)
                    print(f"  -> Processed {orders_count} production orders.")

                    print("[INGESTION] Loading production events...")
                    events_count = load_events(conn, events_df, activity_map, tz)
                    print(f"  -> Processed {events_count} production events.")
                # Transaction cleanly committed upon exiting engine.begin() context
                break
            except DBAPIError as exc:
                # Transaction is rolled back automatically upon exiting engine.begin() context
                orig = getattr(exc, "orig", None)
                sqlstate = getattr(orig, "sqlstate", None)

                if sqlstate in TRANSIENT_SQLSTATES and attempt < MAX_INGESTION_ATTEMPTS:
                    delay = BASE_BACKOFF_SECONDS * (2 ** attempt) + random.uniform(0.01, 0.05)
                    print(
                        f"[INGESTION WARNING] Transient SQLSTATE {sqlstate} on attempt "
                        f"{attempt}/{MAX_INGESTION_ATTEMPTS}; retrying in {delay:.2f}s...",
                        file=sys.stderr,
                    )
                    time.sleep(delay)
                    continue

                # Non-transient errors (42501, 23503, etc.) or retries exhausted: raise original exc
                print(
                    f"[INGESTION ERROR] Ingestion failed permanently on attempt "
                    f"{attempt}/{MAX_INGESTION_ATTEMPTS} (SQLSTATE: {sqlstate})",
                    file=sys.stderr,
                )
                raise

        # 5. Classify ingested events using ValueClassificationEngine
        print("[CLASSIFICATION] Executing Value Classification Engine...")
        classifier = ValueClassificationEngine(rule_version=DEFAULT_RULE_VERSION)
        class_stats = classifier.classify_and_persist(engine, rule_version=DEFAULT_RULE_VERSION)
        print(f"  -> Processed {class_stats['events_processed']} events "
              f"(initial: {class_stats['initial_classifications']}, "
              f"unchanged: {class_stats['unchanged_events']}, "
              f"transitions: {class_stats['history_transitions_created']}).")

        # 6. Query verification statistics
        with engine.connect() as conn:
            db_orders = conn.execute(text("SELECT count(*) FROM production_orders;")).scalar()
            db_events = conn.execute(text("SELECT count(*) FROM production_events;")).scalar()
            db_view_count = conn.execute(text("SELECT count(*) FROM v_vsm_event_log;")).scalar()
            null_machines = conn.execute(
                text("SELECT count(*) FROM production_events WHERE machine_id IS NULL;")
            ).scalar()
            non_null_machines = conn.execute(
                text("SELECT count(*) FROM production_events WHERE machine_id IS NOT NULL;")
            ).scalar()

            rework_events = conn.execute(
                text("SELECT count(*) FROM v_vsm_event_log WHERE is_rework = TRUE;")
            ).scalar()
            va_count = conn.execute(
                text("SELECT count(*) FROM v_vsm_event_log WHERE value_classification = 'VA';")
            ).scalar()
            nva_count = conn.execute(
                text("SELECT count(*) FROM v_vsm_event_log WHERE value_classification = 'NVA';")
            ).scalar()
            nnva_count = conn.execute(
                text("SELECT count(*) FROM v_vsm_event_log WHERE value_classification = 'NNVA';")
            ).scalar()
            unknown_class = conn.execute(
                text("SELECT count(*) FROM v_vsm_event_log WHERE value_classification = 'UNKNOWN';")
            ).scalar()
            history_count = conn.execute(
                text("SELECT count(*) FROM classification_history;")
            ).scalar()

        results = {
            "generated_orders": events_df["case_id"].nunique(),
            "generated_events": len(events_df),
            "db_orders_total": db_orders,
            "db_events_total": db_events,
            "view_events_total": db_view_count,
            "null_machine_count": null_machines,
            "assigned_machine_count": non_null_machines,
            "rework_count": rework_events,
            "va_count": va_count,
            "nva_count": nva_count,
            "nnva_count": nnva_count,
            "unknown_classification_count": unknown_class,
            "history_transitions_count": history_count,
            "classification_stats": class_stats,
        }
        return results

    finally:
        if created_engine:
            engine.dispose()


if __name__ == "__main__":
    print("=" * 70)
    print("SE-AI-VSM Database Ingestion & Classification Pipeline")
    print("=" * 70)

    try:
        metrics = ingest_synthetic_data()
        print("\n[INGESTION SUMMARY]")
        print(f"  Orders generated & processed:     {metrics['generated_orders']}")
        print(f"  Events generated & processed:     {metrics['generated_events']}")
        print(f"  Total orders in DB:               {metrics['db_orders_total']}")
        print(f"  Total events in DB:               {metrics['db_events_total']}")
        print(f"  Total events in v_vsm_event_log:  {metrics['view_events_total']}")
        print(f"  Events with machine_id = NULL:    {metrics['null_machine_count']}")
        print(f"  Events with machine assigned:     {metrics['assigned_machine_count']}")
        print(f"  Rework events in dataset:         {metrics['rework_count']}")
        print(f"  Classified 'VA':                  {metrics['va_count']}")
        print(f"  Classified 'NVA':                 {metrics['nva_count']}")
        print(f"  Classified 'NNVA':                {metrics['nnva_count']}")
        print(f"  Classified 'UNKNOWN' (baseline):  {metrics['unknown_classification_count']}")
        print(f"  Classification transitions log:   {metrics['history_transitions_count']}")
        print("\nIngestion and classification completed successfully.")
    except Exception as exc:
        print(f"\n[INGESTION FAILED] {exc}", file=sys.stderr)
        sys.exit(1)
