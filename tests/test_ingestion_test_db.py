"""Integration tests for Ingestion Layer persistence into seaivsm_test.

Strict restrictions:
- Connects ONLY to 'seaivsm_test'.
- Enforces strict isolation with assert_strict_test_database.
- Zero connection to 'seaivsm_db'.
- Zero role, permission, or schema modifications.
"""

import sys
import unittest
import uuid
from pathlib import Path

# Ensure project root is in sys.path
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.database import attach_runtime_identity_guard
from src.db_loader import get_configured_timezone, load_events, load_master_records, load_orders
from src.ingestion import DataIngestionEngine
from tests.test_helpers import assert_strict_test_database, get_test_engine, seed_test_master_records


class TestIngestionDatabaseIntegration(unittest.TestCase):
    """Integration test suite executing against dedicated test database 'seaivsm_test'."""

    @classmethod
    def setUpClass(cls) -> None:
        """Seed master reference tables once in seaivsm_test."""
        try:
            admin_engine = get_test_engine(as_admin=True)
            seed_test_master_records(admin_engine)
            admin_engine.dispose()
        except Exception:
            pass

    def setUp(self) -> None:
        self.engine: Engine = get_test_engine(as_admin=False)
        assert_strict_test_database(self.engine)
        attach_runtime_identity_guard(
            self.engine,
            expected_role="seaivsm_test_app_user",
            expected_db="seaivsm_test",
        )

    def tearDown(self) -> None:
        if self.engine is not None:
            self.engine.dispose()

    def test_01_ingest_and_persist_to_test_database(self) -> None:
        """Test reading manufacturing event data, validating, and persisting into seaivsm_test."""
        unique_id = uuid.uuid4().hex[:6]
        case_id = f"TEST-ING-{unique_id}"

        # Raw manufacturing process data with non-standard column names
        raw_df = pd.DataFrame({
            "order_no": [case_id, case_id, case_id],
            "operation": ["CNC Setup", "CNC Machining", "Quality Inspection"],
            "start": [
                "2026-01-01 08:00:00",
                "2026-01-01 08:30:00",
                "2026-01-01 09:15:00",
            ],
            "finish": [
                "2026-01-01 08:30:00",
                "2026-01-01 09:15:00",
                "2026-01-01 09:45:00",
            ],
            "equipment": ["CNC-01", "CNC-01", None],
            "worker": ["OP-01", "OP-01", "OP-02"],
            "part_family": ["Carbide Drill", "Carbide Drill", "Carbide Drill"],
            "is_scrap": [False, False, False],
        })

        ingestion_engine = DataIngestionEngine(plant_timezone="Asia/Kolkata")
        res = ingestion_engine.validate_and_clean(raw_df)

        self.assertTrue(res.is_success)
        self.assertEqual(len(res.valid_events), 3)
        self.assertEqual(res.report.accepted_count, 3)
        self.assertEqual(res.report.rejected_count, 0)

        tz = get_configured_timezone()

        # Persist into seaivsm_test within atomic transaction
        with self.engine.begin() as conn:
            assert_strict_test_database(conn)
            activity_map = load_master_records(conn)
            orders_loaded = load_orders(conn, res.valid_events, tz)
            events_loaded = load_events(conn, res.valid_events, activity_map, tz)

        self.assertEqual(orders_loaded, 1)
        self.assertEqual(events_loaded, 3)

        # Verify records in database
        with self.engine.connect() as conn:
            assert_strict_test_database(conn)

            order_count = conn.execute(
                text("SELECT count(*) FROM production_orders WHERE case_id = :c;"),
                {"c": case_id},
            ).scalar()
            self.assertEqual(order_count, 1)

            events = conn.execute(
                text("""
                    SELECT 
                        event_id,
                        activity_id,
                        machine_id,
                        operator_id,
                        start_time,
                        end_time,
                        duration_minutes
                    FROM production_events
                    WHERE case_id = :c
                    ORDER BY event_id;
                """),
                {"c": case_id},
            ).fetchall()

            self.assertEqual(len(events), 3)
            # Verify sequence 1, 2, 3
            self.assertEqual([e.event_id for e in events], [1, 2, 3])
            # First event: Setup on CNC-01 by OP-01, duration 30 min
            e0 = events[0]
            self.assertEqual(e0.machine_id, "CNC-01")
            self.assertEqual(e0.operator_id, "OP-01")
            self.assertAlmostEqual(float(e0.duration_minutes), 30.0)


if __name__ == "__main__":
    unittest.main()
