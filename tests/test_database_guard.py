"""Unit and mock tests for the Runtime Identity Guard and Ingestion Retry.

Tests strictly operate in-memory using mocks. Zero database connections
or persistent database mutations are executed.
"""

import os
import unittest
from unittest.mock import MagicMock, call, patch
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from src.database import (
    attach_runtime_identity_guard,
    get_admin_database_engine,
    get_database_engine,
    verify_runtime_identity,
)
from src.db_loader import ingest_synthetic_data


class TestRuntimeIdentityGuard(unittest.TestCase):
    """Test suite for fail-closed runtime identity guard and transaction safety."""

    def setUp(self) -> None:
        self.mock_dbapi_conn = MagicMock()
        self.mock_cursor = MagicMock()
        self.mock_dbapi_conn.cursor.return_value = self.mock_cursor
        self.connection_record = MagicMock()
        self.connection_proxy = MagicMock()

    def test_01_correct_identity_accepted(self) -> None:
        """Test that matching non-superuser identity is accepted cleanly."""
        self.mock_cursor.fetchone.return_value = (
            "seaivsm_app_user",
            "seaivsm_app_user",
            False,
            "seaivsm_db",
        )

        # Should complete without raising any exception
        verify_runtime_identity(
            self.mock_dbapi_conn,
            expected_role="seaivsm_app_user",
            expected_db="seaivsm_db",
        )

        self.mock_cursor.close.assert_called_once()
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_02_superuser_rejected(self) -> None:
        """Test that superuser identity (rolsuper=True) is rejected immediately."""
        self.mock_cursor.fetchone.return_value = (
            "postgres",
            "postgres",
            True,
            "seaivsm_db",
        )

        with self.assertRaises(PermissionError) as ctx:
            verify_runtime_identity(
                self.mock_dbapi_conn,
                expected_role="postgres",
                expected_db="seaivsm_db",
            )

        self.assertIn("Superuser execution prohibited", str(ctx.exception))
        # Ensure cleanup occurred even upon failure
        self.mock_cursor.close.assert_called_once()
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_03_incorrect_role_rejected(self) -> None:
        """Test that mismatch between session/current role and expected role is rejected."""
        self.mock_cursor.fetchone.return_value = (
            "unauthorized_user",
            "unauthorized_user",
            False,
            "seaivsm_db",
        )

        with self.assertRaises(PermissionError) as ctx:
            verify_runtime_identity(
                self.mock_dbapi_conn,
                expected_role="seaivsm_app_user",
                expected_db="seaivsm_db",
            )

        self.assertIn("Unauthorized session_user", str(ctx.exception))
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_04_incorrect_database_rejected(self) -> None:
        """Test that connection to an unexpected database is rejected."""
        self.mock_cursor.fetchone.return_value = (
            "seaivsm_app_user",
            "seaivsm_app_user",
            False,
            "wrong_database",
        )

        with self.assertRaises(PermissionError) as ctx:
            verify_runtime_identity(
                self.mock_dbapi_conn,
                expected_role="seaivsm_app_user",
                expected_db="seaivsm_db",
            )

        self.assertIn("Connected to unauthorized database", str(ctx.exception))
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_05_guard_transaction_returns_to_idle(self) -> None:
        """Test that the guard query always terminates via rollback, returning socket to IDLE."""
        self.mock_cursor.fetchone.return_value = (
            "seaivsm_app_user",
            "seaivsm_app_user",
            False,
            "seaivsm_db",
        )

        verify_runtime_identity(
            self.mock_dbapi_conn,
            expected_role="seaivsm_app_user",
            expected_db="seaivsm_db",
        )

        # In psycopg 3, executing a SELECT puts the connection in INTRANS.
        # Calling rollback() unconditionally returns transaction_status to IDLE.
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_06_failed_connection_invalidated(self) -> None:
        """Test that checkout failure closes raw socket and invalidates pool connection record."""
        engine = create_engine("sqlite://")
        checkout_listener = attach_runtime_identity_guard(
            engine,
            expected_role="seaivsm_app_user",
            expected_db="seaivsm_db",
        )

        # Simulate superuser failure
        self.mock_cursor.fetchone.return_value = (
            "postgres",
            "postgres",
            True,
            "seaivsm_db",
        )

        with self.assertRaises(PermissionError):
            checkout_listener(
                self.mock_dbapi_conn,
                self.connection_record,
                self.connection_proxy,
            )

        # Verify socket closed and pool record invalidated
        self.mock_dbapi_conn.close.assert_called_once()
        self.connection_record.invalidate.assert_called_once()

    def test_07_multiple_physical_pooled_connections_independently_checked(self) -> None:
        """Test that each physical connection checked out from the pool triggers independent verification."""
        engine = create_engine("sqlite://")
        checkout_listener = attach_runtime_identity_guard(
            engine,
            expected_role="seaivsm_app_user",
            expected_db="seaivsm_db",
        )

        conn1 = MagicMock()
        cur1 = MagicMock()
        cur1.fetchone.return_value = ("seaivsm_app_user", "seaivsm_app_user", False, "seaivsm_db")
        conn1.cursor.return_value = cur1

        conn2 = MagicMock()
        cur2 = MagicMock()
        cur2.fetchone.return_value = ("seaivsm_app_user", "seaivsm_app_user", False, "seaivsm_db")
        conn2.cursor.return_value = cur2

        rec1 = MagicMock()
        rec2 = MagicMock()

        # Checkout two distinct connections
        checkout_listener(conn1, rec1, MagicMock())
        checkout_listener(conn2, rec2, MagicMock())

        # Verify both connections were independently checked
        cur1.execute.assert_called_once()
        cur2.execute.assert_called_once()
        conn1.rollback.assert_called_once()
        conn2.rollback.assert_called_once()

    def test_13_rollback_failure_after_valid_identity_fails_closed(self) -> None:
        """Test that rollback failure after an otherwise valid identity check fails closed."""
        self.mock_cursor.fetchone.return_value = (
            "seaivsm_app_user",
            "seaivsm_app_user",
            False,
            "seaivsm_db",
        )
        self.mock_dbapi_conn.rollback.side_effect = RuntimeError("network drop on rollback")

        with self.assertRaises(PermissionError) as ctx:
            verify_runtime_identity(
                self.mock_dbapi_conn,
                expected_role="seaivsm_app_user",
                expected_db="seaivsm_db",
            )

        self.assertIn("Failed to restore clean transaction state", str(ctx.exception))
        self.assertIn("network drop on rollback", str(ctx.exception))
        self.mock_cursor.close.assert_called_once()
        self.mock_dbapi_conn.rollback.assert_called_once()

    def test_14_rollback_failure_on_checkout_closes_and_invalidates(self) -> None:
        """Test that rollback failure on checkout closes socket and invalidates pool connection."""
        engine = create_engine("sqlite://")
        checkout_listener = attach_runtime_identity_guard(
            engine,
            expected_role="seaivsm_app_user",
            expected_db="seaivsm_db",
        )

        self.mock_cursor.fetchone.return_value = (
            "seaivsm_app_user",
            "seaivsm_app_user",
            False,
            "seaivsm_db",
        )
        self.mock_dbapi_conn.rollback.side_effect = RuntimeError("network disconnect")

        with self.assertRaises(PermissionError):
            checkout_listener(
                self.mock_dbapi_conn,
                self.connection_record,
                self.connection_proxy,
            )

        self.mock_dbapi_conn.close.assert_called_once()
        self.connection_record.invalidate.assert_called_once()

    def test_15_validation_failure_and_rollback_failure_both_retained(self) -> None:
        """Test that validation failure combined with rollback failure preserves both errors."""
        self.mock_cursor.fetchone.return_value = (
            "postgres",
            "postgres",
            True,
            "seaivsm_db",
        )
        self.mock_dbapi_conn.rollback.side_effect = RuntimeError("broken pipe during rollback")

        with self.assertRaises(PermissionError) as ctx:
            verify_runtime_identity(
                self.mock_dbapi_conn,
                expected_role="postgres",
                expected_db="seaivsm_db",
            )

        err_str = str(ctx.exception)
        self.assertIn("Superuser execution prohibited", err_str)
        self.assertIn("additional rollback failure", err_str)
        self.assertIn("broken pipe during rollback", err_str)
        self.assertIsNotNone(ctx.exception.__cause__)

    @patch("src.database.get_database_engine")
    def test_16_admin_database_engine_omits_guard(self, mock_get_engine: MagicMock) -> None:
        """Test that get_admin_database_engine disables the runtime identity guard."""
        mock_get_engine.return_value = MagicMock()
        _ = get_admin_database_engine(echo=True)
        mock_get_engine.assert_called_once_with(enforce_runtime_role=False, echo=True)


class TestIngestionRetry(unittest.TestCase):
    """Test suite for bounded transient retry handling in ingest_synthetic_data()."""

    def setUp(self) -> None:
        self._prev_auth_mode = os.environ.get("SE_AI_VSM_AUTH_MODE")
        os.environ["SE_AI_VSM_AUTH_MODE"] = "direct"
        self.mock_engine = MagicMock()
        self.mock_conn = MagicMock()

    def tearDown(self) -> None:
        if self._prev_auth_mode is None:
            os.environ.pop("SE_AI_VSM_AUTH_MODE", None)
        else:
            os.environ["SE_AI_VSM_AUTH_MODE"] = self._prev_auth_mode

    @patch("src.db_loader.time.sleep")
    @patch("src.db_loader.generate_synthetic_events")
    @patch("src.db_loader.validate_event_log")
    @patch("src.db_loader.ValueClassificationEngine")
    def test_08_sqlstate_40p01_retry(
        self,
        mock_classifier: MagicMock,
        mock_validate: MagicMock,
        mock_generate: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that SQLSTATE 40P01 (deadlock detected) is retried with backoff and succeeds."""
        mock_generate.return_value = pd.DataFrame([{"case_id": "ORD-00001", "event_id": 1}])
        mock_validate.return_value = []

        deadlock_orig = Exception("deadlock detected")
        deadlock_orig.sqlstate = "40P01"
        deadlock_err = DBAPIError("SELECT ...", {}, deadlock_orig)

        # Attempt 1: Deadlock; Attempt 2: Success
        self.mock_engine.begin.side_effect = [deadlock_err, self.mock_conn]

        # Should retry once and complete
        with patch("src.db_loader.load_master_records", return_value={"CNC:Machining": 1}), \
             patch("src.db_loader.load_orders", return_value=1), \
             patch("src.db_loader.load_events", return_value=1):
            _ = ingest_synthetic_data(number_of_orders=1, engine=self.mock_engine)

        self.assertEqual(self.mock_engine.begin.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("src.db_loader.time.sleep")
    @patch("src.db_loader.generate_synthetic_events")
    @patch("src.db_loader.validate_event_log")
    @patch("src.db_loader.ValueClassificationEngine")
    def test_09_sqlstate_40001_retry(
        self,
        mock_classifier: MagicMock,
        mock_validate: MagicMock,
        mock_generate: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that SQLSTATE 40001 (serialization failure) is retried with backoff and succeeds."""
        mock_generate.return_value = pd.DataFrame([{"case_id": "ORD-00001", "event_id": 1}])
        mock_validate.return_value = []

        ser_orig = Exception("could not serialize access")
        ser_orig.sqlstate = "40001"
        ser_err = DBAPIError("SELECT ...", {}, ser_orig)

        # Attempt 1: 40001; Attempt 2: Success
        self.mock_engine.begin.side_effect = [ser_err, self.mock_conn]

        with patch("src.db_loader.load_master_records", return_value={"CNC:Machining": 1}), \
             patch("src.db_loader.load_orders", return_value=1), \
             patch("src.db_loader.load_events", return_value=1):
            _ = ingest_synthetic_data(number_of_orders=1, engine=self.mock_engine)

        self.assertEqual(self.mock_engine.begin.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("src.db_loader.time.sleep")
    @patch("src.db_loader.generate_synthetic_events")
    @patch("src.db_loader.validate_event_log")
    def test_10_sqlstate_42501_not_retried(
        self,
        mock_validate: MagicMock,
        mock_generate: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that non-transient SQLSTATE 42501 (insufficient privilege) is NOT retried."""
        mock_generate.return_value = pd.DataFrame([{"case_id": "ORD-00001", "event_id": 1}])
        mock_validate.return_value = []

        perm_orig = Exception("permission denied for table production_events")
        perm_orig.sqlstate = "42501"
        perm_err = DBAPIError("INSERT ...", {}, perm_orig)

        self.mock_engine.begin.side_effect = perm_err

        with self.assertRaises(DBAPIError):
            ingest_synthetic_data(number_of_orders=1, engine=self.mock_engine)

        # Exactly 1 attempt must be made; zero retries
        self.assertEqual(self.mock_engine.begin.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("src.db_loader.time.sleep")
    @patch("src.db_loader.generate_synthetic_events")
    @patch("src.db_loader.validate_event_log")
    def test_11_exactly_three_attempts_on_retry_exhaustion(
        self,
        mock_validate: MagicMock,
        mock_generate: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that transient retries are capped at exactly 3 total attempts."""
        mock_generate.return_value = pd.DataFrame([{"case_id": "ORD-00001", "event_id": 1}])
        mock_validate.return_value = []

        deadlock_orig = Exception("deadlock detected")
        deadlock_orig.sqlstate = "40P01"
        deadlock_err = DBAPIError("SELECT ...", {}, deadlock_orig)

        # All 3 attempts fail with deadlock
        self.mock_engine.begin.side_effect = [deadlock_err, deadlock_err, deadlock_err]

        with self.assertRaises(DBAPIError):
            ingest_synthetic_data(number_of_orders=1, engine=self.mock_engine)

        self.assertEqual(self.mock_engine.begin.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)  # Slept after attempt 1 and attempt 2

    @patch("src.db_loader.time.sleep")
    @patch("src.db_loader.generate_synthetic_events")
    @patch("src.db_loader.validate_event_log")
    def test_12_original_exception_preserved(
        self,
        mock_validate: MagicMock,
        mock_generate: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that retry exhaustion preserves the original DBAPIError with its sqlstate intact."""
        mock_generate.return_value = pd.DataFrame([{"case_id": "ORD-00001", "event_id": 1}])
        mock_validate.return_value = []

        deadlock_orig = Exception("deadlock detected")
        deadlock_orig.sqlstate = "40P01"
        deadlock_err = DBAPIError("SELECT ...", {}, deadlock_orig)

        self.mock_engine.begin.side_effect = [deadlock_err, deadlock_err, deadlock_err]

        with self.assertRaises(DBAPIError) as ctx:
            ingest_synthetic_data(number_of_orders=1, engine=self.mock_engine)

        raised_err = ctx.exception
        self.assertIs(raised_err, deadlock_err)
        self.assertEqual(raised_err.orig.sqlstate, "40P01")


class PortableConfigurationTests(unittest.TestCase):
    def test_backend_selection(self):
        from src import config as c
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(c.get_auth_mode(), "service")
            os.environ[c.AUTH_DB_ENV_VAR] = "test.db"
            self.assertEqual(c.get_auth_mode(), "direct")
            os.environ[c.AUTH_MODE_ENV_VAR] = "service"
            self.assertEqual(c.get_auth_mode(), "service")
            with self.assertRaises(c.RuntimeConfigError):
                c.validate_portable_config()
            with patch.object(c, "resolve_service_external_env_paths",
                              side_effect=c.RuntimeConfigError("protected")):
                with self.assertRaisesRegex(c.RuntimeConfigError, "protected"):
                    c.resolve_runtime_env_path()
            os.environ[c.AUTH_MODE_ENV_VAR] = "portable"
            with self.assertRaises(c.RuntimeConfigError):
                c.get_auth_mode()
            del os.environ[c.AUTH_DB_ENV_VAR]
            self.assertEqual(c.get_auth_mode(), "portable")
            os.environ[c.AUTH_PIPE_ENV_VAR] = "managed"
            with self.assertRaises(c.RuntimeConfigError):
                c.get_auth_mode()


if __name__ == "__main__":
    unittest.main()
