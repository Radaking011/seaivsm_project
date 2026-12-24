"""Unit and integration test suite for the Value Classification Engine."""

import math
import unittest
import uuid
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from src.value_classification import (
    ClassificationResult,
    DEFAULT_RULE_VERSION,
    ValueClassificationEngine,
)
from tests.fixtures.vsm_test_fixtures import (
    get_nnva_post_rework_verification_fixture,
    get_nnva_protective_packing_fixture,
    get_nnva_quality_inspection_fixture,
    get_nnva_setup_fixture,
    get_nva_confirmed_rework_fixture,
    get_nva_unauthorized_defect_sorting_fixture,
    get_nva_unauthorized_repeat_fixture,
    get_unverified_raw_dataset_fixtures,
    get_va_machining_fixture,
)
from tests.test_helpers import (
    assert_strict_test_database,
    create_isolated_test_order,
    get_test_engine,
    seed_test_master_records,
)


class TestValueClassificationEngine(unittest.TestCase):
    """Test suite for deterministic Lean value classification, rules, and governance."""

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
        self.engine = ValueClassificationEngine(rule_version="v1.0.0-rules")
        try:
            # Application role engine for least-privilege test execution
            self.db_engine = get_test_engine(as_admin=False)
            assert_strict_test_database(self.db_engine)
            # Administrative engine for trigger testing and DDL assertions
            self.admin_engine = get_test_engine(as_admin=True)
            assert_strict_test_database(self.admin_engine)
        except Exception:
            self.db_engine = None
            self.admin_engine = None

    def tearDown(self) -> None:
        if self.db_engine:
            self.db_engine.dispose()
        if self.admin_engine:
            self.admin_engine.dispose()

    # -------------------------------------------------------------------------
    # 1. Deterministic Rule Evaluation Tests (Hypothetical Fixtures)
    # -------------------------------------------------------------------------

    def test_01_va_machining_rule_evaluation(self) -> None:
        """Test verified customer-valued transformation completed first-time-right evaluates to VA."""
        event, context = get_va_machining_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "VA")
        self.assertEqual(res.rule_id, "RULE-VA-VERIFIED-TRANSFORM")
        self.assertEqual(res.evidence_category, "VERIFIED_CUSTOMER_SPEC")
        self.assertEqual(res.execution_status, "EVALUATED")
        self.assertEqual(res.review_status, "automated")

    def test_02_nnva_setup_rule_evaluation(self) -> None:
        """Test machine tool setup verified under approved work instruction evaluates to NNVA."""
        event, context = get_nnva_setup_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NNVA")
        self.assertEqual(res.rule_id, "RULE-NNVA-APPROVED-SETUP")
        self.assertEqual(res.evidence_category, "APPROVED_ROUTING")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_03_nnva_quality_inspection_gate(self) -> None:
        """Test planned first-pass quality inspection gate under sampling protocol evaluates to NNVA."""
        event, context = get_nnva_quality_inspection_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NNVA")
        self.assertEqual(res.rule_id, "RULE-NNVA-QUALITY-GATE")
        self.assertEqual(res.evidence_category, "QUALITY_SYSTEM_MANDATE")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_04_nnva_post_rework_verification(self) -> None:
        """Test mandatory re-inspection following rework authorized under quality procedure evaluates to NNVA."""
        event, context = get_nnva_post_rework_verification_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NNVA")
        self.assertEqual(res.rule_id, "RULE-NNVA-REWORK-VERIFY")
        self.assertEqual(res.evidence_category, "QUALITY_SYSTEM_MANDATE")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_05_nnva_protective_packaging(self) -> None:
        """Test protective packaging under approved packaging procedure evaluates to NNVA."""
        event, context = get_nnva_protective_packing_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NNVA")
        self.assertEqual(res.rule_id, "RULE-NNVA-PROTECTIVE-PACK")
        self.assertEqual(res.evidence_category, "APPROVED_ROUTING")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_06_nva_confirmed_corrective_rework(self) -> None:
        """Test confirmed corrective rework executed to salvage non-conforming part evaluates to NVA."""
        event, context = get_nva_confirmed_rework_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NVA")
        self.assertEqual(res.rule_id, "RULE-NVA-CONFIRMED-REWORK")
        self.assertEqual(res.evidence_category, "QUALITY_SYSTEM_MANDATE")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_07_nva_unauthorized_repeated_processing(self) -> None:
        """Test unauthorized repeated cut not authorized in routing evaluates to NVA."""
        event, context = get_nva_unauthorized_repeat_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NVA")
        self.assertEqual(res.rule_id, "RULE-NVA-UNPLANNED-REPEAT")
        self.assertEqual(res.evidence_category, "PROCESS_OWNER_CONFIRMED")
        self.assertEqual(res.execution_status, "EVALUATED")

    def test_08_nva_unauthorized_defect_sorting(self) -> None:
        """Test unapproved chronic 100% defect sorting evaluates to NVA."""
        event, context = get_nva_unauthorized_defect_sorting_fixture()
        res = self.engine.evaluate_event(event, context=context)

        self.assertEqual(res.value_classification, "NVA")
        self.assertEqual(res.rule_id, "RULE-NVA-DEFECT-SORTING")
        self.assertEqual(res.evidence_category, "QUALITY_SYSTEM_MANDATE")
        self.assertEqual(res.execution_status, "EVALUATED")

    # -------------------------------------------------------------------------
    # 2. Evidence Fallback & Production Telemetry Safeguard Tests
    # -------------------------------------------------------------------------

    def test_09_unknown_fallback_for_unverified_production_events(self) -> None:
        """Test that unverified raw synthetic dataset events strictly default to UNKNOWN."""
        raw_fixtures = get_unverified_raw_dataset_fixtures()

        for event in raw_fixtures.values():
            res = self.engine.evaluate_event(event, context=None)
            self.assertEqual(
                res.value_classification,
                "UNKNOWN",
                f"Failed for activity: {event.get('activity')}, is_rework={event.get('is_rework')}",
            )
            self.assertEqual(res.evidence_category, "UNVERIFIED")
            self.assertEqual(res.execution_status, "FALLTHROUGH")
            self.assertIn("RULE-UNKNOWN-", res.rule_id)

    def test_10_missing_and_corrupted_data_skipped(self) -> None:
        """Test that missing timestamps or negative durations are marked SKIPPED with UNKNOWN."""
        corrupt_event = {
            "activity": "CNC Machining",
            "is_rework": False,
            "start_time": None,
            "end_time": pd.Timestamp("2026-01-01 08:30:00"),
            "duration_minutes": 30.0,
        }
        res = self.engine.evaluate_event(corrupt_event)
        self.assertEqual(res.value_classification, "UNKNOWN")
        self.assertEqual(res.rule_id, "RULE-UNKNOWN-DATA-DEFECT")
        self.assertEqual(res.execution_status, "SKIPPED")

        neg_dur_event = {
            "activity": "CNC Machining",
            "is_rework": False,
            "start_time": pd.Timestamp("2026-01-01 08:00:00"),
            "end_time": pd.Timestamp("2026-01-01 08:30:00"),
            "duration_minutes": -15.0,
        }
        res_neg = self.engine.evaluate_event(neg_dur_event)
        self.assertEqual(res_neg.value_classification, "UNKNOWN")
        self.assertEqual(res_neg.rule_id, "RULE-UNKNOWN-DATA-DEFECT")
        self.assertEqual(res_neg.execution_status, "SKIPPED")

    # -------------------------------------------------------------------------
    # 3. Repeated Operations & Routing Disambiguation Tests
    # -------------------------------------------------------------------------

    def test_11_repeated_planned_multipass_evaluates_to_va(self) -> None:
        """Test that planned multi-pass machining authorized in routing evaluates to VA."""
        event = {
            "activity": "CNC Machining",
            "is_rework": False,
            "start_time": pd.Timestamp("2026-01-01 08:00:00"),
            "end_time": pd.Timestamp("2026-01-01 08:30:00"),
            "duration_minutes": 30.0,
        }
        ctx = {
            "is_repeated_operation": True,
            "routing_multipass": True,
            "customer_spec_verified": True,
        }
        res = self.engine.evaluate_event(event, context=ctx)
        self.assertEqual(res.value_classification, "VA")
        self.assertEqual(res.rule_id, "RULE-ROUTING-MULTIPASS")
        self.assertEqual(res.evidence_category, "APPROVED_ROUTING")

    def test_12_repeated_authorized_adjustment_evaluates_to_nnva(self) -> None:
        """Test authorized tool wear offset adjustment during repeated operation evaluates to NNVA."""
        event = {
            "activity": "CNC Machining",
            "is_rework": False,
            "start_time": pd.Timestamp("2026-01-01 08:00:00"),
            "end_time": pd.Timestamp("2026-01-01 08:15:00"),
            "duration_minutes": 15.0,
        }
        ctx = {
            "is_repeated_operation": True,
            "authorized_adjustment": True,
        }
        res = self.engine.evaluate_event(event, context=ctx)
        self.assertEqual(res.value_classification, "NNVA")
        self.assertEqual(res.rule_id, "RULE-NNVA-ENG-ADJUST")
        self.assertEqual(res.evidence_category, "APPROVED_ROUTING")

    def test_13_repeated_ambiguous_intent_evaluates_to_unknown(self) -> None:
        """Test that repeated activity with unverified routing intent defaults to UNKNOWN."""
        event = {
            "activity": "CNC Machining",
            "is_rework": False,
            "start_time": pd.Timestamp("2026-01-01 08:00:00"),
            "end_time": pd.Timestamp("2026-01-01 08:30:00"),
            "duration_minutes": 30.0,
        }
        ctx = {
            "is_repeated_operation": True,
        }
        res = self.engine.evaluate_event(event, context=ctx)
        self.assertEqual(res.value_classification, "UNKNOWN")
        self.assertEqual(res.rule_id, "RULE-UNKNOWN-REPETITION")
        self.assertEqual(res.evidence_category, "UNVERIFIED")

    # -------------------------------------------------------------------------
    # 4. Database Persistence, Isolation, & Audit History Tests (seaivsm_test)
    # -------------------------------------------------------------------------

    def test_14_database_initial_classification_and_history(self) -> None:
        """Test initial classification records current state and INITIAL_CLASSIFICATION in seaivsm_test."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        # Create isolated test order in seaivsm_test
        case_id = f"TEST-ORD-T14-{uuid.uuid4().hex[:6]}"
        event_pks = create_isolated_test_order(self.db_engine, case_id)
        self.assertEqual(len(event_pks), 8)

        # Classify and persist
        batch_id = uuid.uuid4()
        res_summary = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            batch_run_id=batch_id,
            rule_version="v1.0.0-rules",
        )

        self.assertEqual(res_summary["events_processed"], 8)
        self.assertEqual(res_summary["initial_classifications"], 8)
        self.assertEqual(res_summary["history_transitions_created"], 8)

        # Verify active state
        with self.db_engine.connect() as conn:
            ec_rows = conn.execute(
                text("SELECT * FROM event_classifications WHERE event_pk = ANY(:pks);"),
                {"pks": event_pks},
            ).fetchall()
            self.assertEqual(len(ec_rows), 8)

            # Verify history record for this batch run
            ch_rows = conn.execute(
                text("SELECT * FROM classification_history WHERE batch_run_id = :b;"),
                {"b": batch_id},
            ).fetchall()
            self.assertEqual(len(ch_rows), 8)
            for h in ch_rows:
                self.assertEqual(h.change_reason, "INITIAL_CLASSIFICATION")
                self.assertIsNone(h.previous_value_classification)
                self.assertIsNone(h.previous_rule_id)
                self.assertIsNone(h.previous_evidence_category)
                self.assertIsNone(h.previous_execution_status)
                self.assertIsNone(h.previous_review_status)
                self.assertIsNone(h.previous_rationale)
                self.assertIsNotNone(h.new_value_classification)
                self.assertIsNotNone(h.new_rule_id)

    def test_15_unchanged_rerun_deduplication(self) -> None:
        """Test unchanged rerun under same rule version writes ZERO history rows and 0 updates in seaivsm_test."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        case_id = f"TEST-ORD-T15-{uuid.uuid4().hex[:6]}"
        create_isolated_test_order(self.db_engine, case_id)

        # Run 1: Initial
        _ = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.0.0-rules",
        )

        with self.db_engine.connect() as conn:
            hist_count_1 = conn.execute(
                text("SELECT count(*) FROM classification_history WHERE case_id = :c;"),
                {"c": case_id},
            ).scalar()

        # Run 2: Exact same rule version and context -> Deduplication
        res_summary_2 = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.0.0-rules",
        )

        with self.db_engine.connect() as conn:
            hist_count_2 = conn.execute(
                text("SELECT count(*) FROM classification_history WHERE case_id = :c;"),
                {"c": case_id},
            ).scalar()

        self.assertEqual(res_summary_2["unchanged_events"], res_summary_2["events_processed"])
        self.assertEqual(res_summary_2["history_transitions_created"], 0)
        self.assertEqual(hist_count_1, hist_count_2)

    def test_16_rule_version_transition(self) -> None:
        """Test that incrementing rule_version records RULE_VERSION_UPDATE in seaivsm_test."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        case_id = f"TEST-ORD-T16-{uuid.uuid4().hex[:6]}"
        create_isolated_test_order(self.db_engine, case_id)

        # Run 1: v1.0.0-rules
        _ = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.0.0-rules",
        )

        # Run 2: v1.1.0-rules (version increment)
        res_summary_2 = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.1.0-rules",
        )

        self.assertEqual(res_summary_2["version_updates"], res_summary_2["events_processed"])
        self.assertEqual(res_summary_2["history_transitions_created"], res_summary_2["events_processed"])

        with self.db_engine.connect() as conn:
            latest_hist = conn.execute(
                text("SELECT * FROM classification_history WHERE case_id = :c AND rule_version = 'v1.1.0-rules';"),
                {"c": case_id},
            ).fetchall()
            for h in latest_hist:
                self.assertEqual(h.change_reason, "RULE_VERSION_UPDATE")
                self.assertIsNotNone(h.previous_value_classification)
                self.assertIsNotNone(h.previous_rule_id)
                self.assertIsNotNone(h.new_value_classification)

    def test_17_manual_review_override(self) -> None:
        """Test that updating review status records a MANUAL_OVERRIDE history transition in seaivsm_test."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        case_id = f"TEST-ORD-T17-{uuid.uuid4().hex[:6]}"
        event_pks = create_isolated_test_order(self.db_engine, case_id)

        # Classify baseline
        _ = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.0.0-rules",
        )

        # Apply manual override context on first event
        override_ctx = {
            event_pks[0]: {
                "review_status": "verified",
            }
        }
        res_summary = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            context_map=override_ctx,
            rule_version="v1.0.0-rules",
            actor="engineer_review",
        )

        self.assertGreaterEqual(res_summary["history_transitions_created"], 1)

    def test_18_transaction_rollback_preserves_valid_state(self) -> None:
        """Test that a transaction rollback on exception leaves prior active classifications untouched in seaivsm_test."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        case_id = f"TEST-ORD-T18-{uuid.uuid4().hex[:6]}"
        event_pks = create_isolated_test_order(self.db_engine, case_id)

        # Ensure valid initial classification exists
        _ = self.engine.classify_and_persist(
            self.db_engine,
            case_ids=[case_id],
            rule_version="v1.0.0-rules",
        )

        with self.db_engine.connect() as conn:
            prior_ec = conn.execute(
                text("SELECT event_pk, value_classification, rule_id FROM event_classifications WHERE event_pk = ANY(:pks);"),
                {"pks": event_pks},
            ).fetchall()

        # Simulate exception during evaluate_event
        with patch.object(self.engine, "evaluate_event", side_effect=RuntimeError("Simulated mid-batch failure")):
            with self.assertRaises(RuntimeError):
                self.engine.classify_and_persist(
                    self.db_engine,
                    case_ids=[case_id],
                    rule_version="v1.2.0-rules",
                )

        # Confirm prior active classifications are 100% preserved
        with self.db_engine.connect() as conn:
            after_ec = conn.execute(
                text("SELECT event_pk, value_classification, rule_id FROM event_classifications WHERE event_pk = ANY(:pks);"),
                {"pks": event_pks},
            ).fetchall()

        self.assertEqual(prior_ec, after_ec)

    def test_19_append_only_trigger_and_permission_enforcement(self) -> None:
        """Verify role permissions block DML on app user, and triggers block modification on admin in seaivsm_test."""
        if not self.db_engine or not self.admin_engine:
            self.skipTest("Database engines not available")

        # Create an isolated order and classify it so history records exist to test row-level triggers
        case_id = f"TEST-ORD-T19-{uuid.uuid4().hex[:6]}"
        create_isolated_test_order(self.db_engine, case_id)
        self.engine.classify_and_persist(self.db_engine, case_ids=[case_id])

        # ---------------------------------------------------------------------
        # 1. Application Role Level: SQL Grants must deny UPDATE, DELETE, TRUNCATE
        # (Each tested in its own connection so transaction abort does not cascade)
        # ---------------------------------------------------------------------
        with self.db_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_app_upd:
                conn.execute(text("UPDATE classification_history SET new_value_classification = 'VA';"))
            self.assertIn("permission denied", str(ctx_app_upd.exception).lower())

        with self.db_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_app_del:
                conn.execute(text(f"DELETE FROM classification_history WHERE case_id = '{case_id}';"))
            self.assertIn("permission denied", str(ctx_app_del.exception).lower())

        with self.db_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_app_trunc:
                conn.execute(text("TRUNCATE TABLE classification_history;"))
            self.assertIn("permission denied", str(ctx_app_trunc.exception).lower())

        with self.db_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_app_ec_del:
                conn.execute(text("DELETE FROM event_classifications WHERE classification_pk = 1;"))
            self.assertIn("permission denied", str(ctx_app_ec_del.exception).lower())

        # ---------------------------------------------------------------------
        # 2. Administrator Level: Protective Triggers must block even superuser
        # ---------------------------------------------------------------------
        with self.admin_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_trg_upd:
                conn.execute(text(f"UPDATE classification_history SET new_value_classification = 'VA' WHERE case_id = '{case_id}';"))
            self.assertIn("append-only audit ledger", str(ctx_trg_upd.exception))

        with self.admin_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_trg_del:
                conn.execute(text(f"DELETE FROM classification_history WHERE case_id = '{case_id}';"))
            self.assertIn("append-only audit ledger", str(ctx_trg_del.exception))

        with self.admin_engine.connect() as conn:
            with self.assertRaises(Exception) as ctx_trg_trunc:
                conn.execute(text("TRUNCATE TABLE classification_history;"))
            self.assertIn("append-only audit ledger", str(ctx_trg_trunc.exception))

    def test_20_transition_consistency_check_constraint(self) -> None:
        """Test database CHECK constraint chk_history_transition_consistency in seaivsm_test."""
        if not self.admin_engine:
            self.skipTest("Admin database engine not available")

        # 1. INITIAL_CLASSIFICATION with non-null previous value -> Must fail!
        with self.assertRaises(Exception) as ctx_init:
            with self.admin_engine.begin() as conn:
                conn.execute(text("""
                    INSERT INTO classification_history (
                        batch_run_id, rule_version, event_pk, case_id, change_reason,
                        previous_value_classification,
                        new_value_classification, new_rule_id, new_evidence_category,
                        new_execution_status, new_review_status, new_rationale, transition_actor
                    ) VALUES (
                        gen_random_uuid(), 'v1.0.0-rules', 1, 'TEST-ORD-01', 'INITIAL_CLASSIFICATION',
                        'VA',
                        'NNVA', 'RULE-01', 'UNVERIFIED',
                        'EVALUATED', 'automated', 'Test', 'test_actor'
                    );
                """))
        self.assertIn("chk_history_transition_consistency", str(ctx_init.exception))

        # 2. RULE_UPDATE with NULL previous rule_id -> Must fail!
        with self.assertRaises(Exception) as ctx_upd:
            with self.admin_engine.begin() as conn:
                conn.execute(text("""
                    INSERT INTO classification_history (
                        batch_run_id, rule_version, event_pk, case_id, change_reason,
                        previous_value_classification, previous_rule_id,
                        new_value_classification, new_rule_id, new_evidence_category,
                        new_execution_status, new_review_status, new_rationale, transition_actor
                    ) VALUES (
                        gen_random_uuid(), 'v1.0.0-rules', 1, 'TEST-ORD-01', 'RULE_UPDATE',
                        'UNKNOWN', NULL,
                        'NNVA', 'RULE-01', 'UNVERIFIED',
                        'EVALUATED', 'automated', 'Test', 'test_actor'
                    );
                """))
        self.assertIn("chk_history_transition_consistency", str(ctx_upd.exception))

    def test_21_view_compatibility_and_database_guard(self) -> None:
        """Test v_vsm_event_log retains exactly 17 columns + 6 audit columns, and guard rejects non-test DBs."""
        if not self.db_engine:
            self.skipTest("Database engine not available")

        # Part A: View column alignment
        with self.db_engine.connect() as conn:
            cols = [
                r[0]
                for r in conn.execute(
                    text("SELECT column_name FROM information_schema.columns WHERE table_name='v_vsm_event_log' ORDER BY ordinal_position;")
                ).fetchall()
            ]

        expected_17 = [
            "event_pk",
            "source_record_id",
            "case_id",
            "event_id",
            "activity",
            "department",
            "product_family",
            "machine_id",
            "operator_id",
            "start_time",
            "end_time",
            "duration_minutes",
            "event_status",
            "is_rework",
            "value_classification",
            "data_origin",
            "created_at",
        ]
        self.assertEqual(cols[:17], expected_17)
        self.assertEqual(len(cols), 23)
        self.assertEqual(cols[17:], ["rule_id", "evidence_category", "execution_status", "review_status", "batch_run_id", "rule_version"])

        # Part B: Strict database guard rejection of non-test databases
        mock_prod_conn = MagicMock()
        del mock_prod_conn.connect  # Ensure it behaves as a Connection, not Engine
        mock_prod_conn.execute.return_value.scalar.return_value = "seaivsm_db"
        with self.assertRaises(RuntimeError) as ctx_guard:
            assert_strict_test_database(mock_prod_conn)
        self.assertIn("CRITICAL ISOLATION FAULT", str(ctx_guard.exception))
        self.assertIn("seaivsm_db", str(ctx_guard.exception))


if __name__ == "__main__":
    unittest.main()
