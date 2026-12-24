"""Integration tests for Runtime Identity Guard against dedicated test database (seaivsm_test).

STRICT ISOLATION CONSTRAINTS:
- Connects ONLY to 'seaivsm_test'.
- Uses ONLY read-only verification queries.
- Zero DDL, DCL, INSERT, UPDATE, DELETE, or TRUNCATE operations.
- Zero access to 'seaivsm_db'.
- Zero credentials or passwords logged or exposed.
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

# Ensure project root is in sys.path
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import psycopg
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from src.database import attach_runtime_identity_guard, verify_runtime_identity
from tests.test_helpers import assert_strict_test_database, get_test_engine

EXPECTED_TEST_ROLE = "seaivsm_test_app_user"
EXPECTED_TEST_DB = "seaivsm_test"


class TestRuntimeIdentityGuardIntegration(unittest.TestCase):
    """Integration test suite executing against dedicated test database 'seaivsm_test'."""

    def setUp(self) -> None:
        self.engine: Engine = get_test_engine(as_admin=False)
        assert_strict_test_database(self.engine)

    def tearDown(self) -> None:
        if self.engine is not None:
            self.engine.dispose()

    def test_01_runtime_role_connects_and_identity_matches(self) -> None:
        """Verify test runtime role connects successfully and pg_roles identity matches."""
        attach_runtime_identity_guard(
            self.engine,
            expected_role=EXPECTED_TEST_ROLE,
            expected_db=EXPECTED_TEST_DB,
        )

        with self.engine.connect() as conn:
            assert_strict_test_database(conn)
            result = conn.execute(
                text("""
                    SELECT 
                        current_user,
                        session_user,
                        r.rolsuper,
                        current_database()
                    FROM pg_roles r
                    WHERE r.rolname = current_user;
                """)
            ).fetchone()

            self.assertIsNotNone(result)
            curr_user, sess_user, is_super, curr_db = result

            self.assertEqual(curr_user, EXPECTED_TEST_ROLE)
            self.assertEqual(sess_user, EXPECTED_TEST_ROLE)
            self.assertFalse(is_super)
            self.assertEqual(curr_db, EXPECTED_TEST_DB)

    def test_02_checkout_guard_leaves_transaction_state_clean(self) -> None:
        """Verify checkout guard executes its rollback and leaves DBAPI socket in IDLE state."""
        attach_runtime_identity_guard(
            self.engine,
            expected_role=EXPECTED_TEST_ROLE,
            expected_db=EXPECTED_TEST_DB,
        )

        with self.engine.connect() as conn:
            raw_conn = conn.connection.dbapi_connection
            # In psycopg 3, TransactionStatus.IDLE == 0 indicates clean idle state
            status = raw_conn.info.transaction_status
            self.assertEqual(
                status,
                psycopg.pq.TransactionStatus.IDLE,
                f"Expected TransactionStatus.IDLE (0), but got {status}.",
            )

            # Confirm read-only query executes cleanly from this idle state
            val = conn.execute(text("SELECT 1;")).scalar()
            self.assertEqual(val, 1)

    def test_03_second_checkout_undergoes_identity_verification(self) -> None:
        """Verify that multiple consecutive checkouts each independently trigger verification."""
        attach_runtime_identity_guard(
            self.engine,
            expected_role=EXPECTED_TEST_ROLE,
            expected_db=EXPECTED_TEST_DB,
        )

        with patch("src.database.verify_runtime_identity", wraps=verify_runtime_identity) as spy:
            with self.engine.connect() as conn1:
                assert_strict_test_database(conn1)
                self.assertEqual(spy.call_count, 1)

            with self.engine.connect() as conn2:
                assert_strict_test_database(conn2)
                self.assertEqual(spy.call_count, 2)

    def test_04_wrong_role_rejected(self) -> None:
        """Verify that configuring a mismatched expected role fails closed on checkout."""
        attach_runtime_identity_guard(
            self.engine,
            expected_role="unauthorized_role_name",
            expected_db=EXPECTED_TEST_DB,
        )

        with self.assertRaises(PermissionError) as ctx:
            with self.engine.connect() as _:
                pass

        err_msg = str(ctx.exception)
        self.assertIn("SECURITY VIOLATION", err_msg)
        self.assertIn("Unauthorized session_user 'seaivsm_test_app_user'", err_msg)
        self.assertIn("Expected 'unauthorized_role_name'", err_msg)

    def test_05_rejected_connection_not_reused_by_pool(self) -> None:
        """Verify that a connection failing verification is closed and discarded by QueuePool."""
        captured_connections = []

        # Hook pool checkout to capture raw DBAPI connection object
        @event.listens_for(self.engine, "checkout", insert=True)
        def capture_raw_conn(dbapi_conn, rec, proxy):
            captured_connections.append(dbapi_conn)

        attach_runtime_identity_guard(
            self.engine,
            expected_role="unauthorized_role_name",
            expected_db=EXPECTED_TEST_DB,
        )

        with self.assertRaises(PermissionError):
            with self.engine.connect() as _:
                pass

        self.assertEqual(len(captured_connections), 1)
        rejected_conn = captured_connections[0]

        # Verify the rejected socket was physically closed by the guard
        self.assertTrue(
            rejected_conn.closed,
            "Rejected DBAPI connection must be closed immediately upon verification failure.",
        )


if __name__ == "__main__":
    unittest.main()
