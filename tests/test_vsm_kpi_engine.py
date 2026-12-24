"""Unit tests for the Value Stream Mapping (VSM) KPI Engine."""

import math
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.vsm_kpi_engine import (
    calculate_order_vsm_kpis,
    calculate_plant_vsm_summary,
    check_geometric_overlap,
    merge_event_intervals,
)


class TestVsmKpiEngine(unittest.TestCase):
    """Test suite for VSM KPI calculations, interval union, PCE reliability, and edge cases."""

    def test_01_sequential_events(self) -> None:
        """Test standard sequential events with distinct gaps between operations."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"] * 3,
            "activity": ["Setup", "Machining", "Packing"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:45:00"),
                pd.Timestamp("2026-01-01 09:30:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:30:00"),  # 30 min
                pd.Timestamp("2026-01-01 09:15:00"),  # 30 min
                pd.Timestamp("2026-01-01 10:00:00"),  # 30 min
            ],
            "duration_minutes": [30.0, 30.0, 30.0],
            "value_classification": ["NNVA", "VA", "VA"],
            "event_status": ["completed", "completed", "completed"],
            "is_rework": [False, False, False],
        })

        kpis = calculate_order_vsm_kpis(df)
        self.assertEqual(len(kpis), 1)
        row = kpis.iloc[0]

        # Lead time: 08:00 to 10:00 = 120 minutes
        self.assertAlmostEqual(row["lead_time_minutes"], 120.0)
        self.assertAlmostEqual(row["total_processing_minutes"], 90.0)
        self.assertAlmostEqual(row["active_processing_minutes"], 90.0)
        # Residual non-processing time = 120 - 90 = 30 minutes
        self.assertAlmostEqual(row["estimated_non_processing_minutes"], 30.0)
        self.assertFalse(row["has_overlapping_events"])
        self.assertEqual(row["rework_event_count"], 0)
        self.assertTrue(row["is_order_completed"])

    def test_02_overlapping_events_partial(self) -> None:
        """Test concurrent/parallel events where interval union avoids double-counting."""
        df = pd.DataFrame({
            "case_id": ["ORD-002"] * 2,
            "activity": ["Spindle A", "Spindle B"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:20:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:40:00"),  # 40 min
                pd.Timestamp("2026-01-01 09:00:00"),  # 40 min
            ],
            "duration_minutes": [40.0, 40.0],
            "value_classification": ["VA", "VA"],
            "event_status": ["completed", "completed"],
            "is_rework": [False, False],
        })

        # Test merge_event_intervals directly
        intervals = [
            (pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:40:00")),
            (pd.Timestamp("2026-01-01 08:20:00"), pd.Timestamp("2026-01-01 09:00:00")),
        ]
        merged_minutes = merge_event_intervals(intervals)
        self.assertAlmostEqual(merged_minutes, 60.0)

        # Test order KPIs
        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        # Total wall-clock span is 08:00 to 09:00 = 60 min
        self.assertAlmostEqual(row["lead_time_minutes"], 60.0)
        # Sum of individual durations = 80 min
        self.assertAlmostEqual(row["total_processing_minutes"], 80.0)
        # Interval-union active duration = 60 min
        self.assertAlmostEqual(row["active_processing_minutes"], 60.0)
        # Estimated non-processing time is 60 - 60 = 0 (never negative)
        self.assertAlmostEqual(row["estimated_non_processing_minutes"], 0.0)
        # Geometric check confirms overlap
        self.assertTrue(row["has_overlapping_events"])

    def test_03_identical_simultaneous_events(self) -> None:
        """Test identical simultaneous intervals with exact same start and end timestamps."""
        intervals = [
            (pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:30:00")),
            (pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:30:00")),
        ]
        self.assertTrue(check_geometric_overlap(intervals))
        self.assertAlmostEqual(merge_event_intervals(intervals), 30.0)

        df = pd.DataFrame({
            "case_id": ["ORD-SIMULTANEOUS"] * 2,
            "activity": ["Process A", "Process B"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:00:00")],
            "end_time": [pd.Timestamp("2026-01-01 08:30:00"), pd.Timestamp("2026-01-01 08:30:00")],
            "duration_minutes": [30.0, 30.0],
            "value_classification": ["VA", "VA"],
        })
        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]
        self.assertAlmostEqual(row["lead_time_minutes"], 30.0)
        self.assertAlmostEqual(row["total_processing_minutes"], 60.0)
        self.assertAlmostEqual(row["active_processing_minutes"], 30.0)
        self.assertAlmostEqual(row["estimated_non_processing_minutes"], 0.0)
        self.assertTrue(row["has_overlapping_events"])

    def test_04_nested_intervals(self) -> None:
        """Test nested interval where one event is completely enclosed within another."""
        intervals = [
            (pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 09:00:00")),  # 60 min
            (pd.Timestamp("2026-01-01 08:15:00"), pd.Timestamp("2026-01-01 08:45:00")),  # 30 min nested
        ]
        self.assertTrue(check_geometric_overlap(intervals))
        self.assertAlmostEqual(merge_event_intervals(intervals), 60.0)

        df = pd.DataFrame({
            "case_id": ["ORD-NESTED"] * 2,
            "activity": ["Main Batch", "Sub-task Sampling"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:15:00")],
            "end_time": [pd.Timestamp("2026-01-01 09:00:00"), pd.Timestamp("2026-01-01 08:45:00")],
            "duration_minutes": [60.0, 30.0],
            "value_classification": ["VA", "NNVA"],
        })
        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]
        self.assertAlmostEqual(row["lead_time_minutes"], 60.0)
        self.assertAlmostEqual(row["total_processing_minutes"], 90.0)
        self.assertAlmostEqual(row["active_processing_minutes"], 60.0)
        self.assertAlmostEqual(row["estimated_non_processing_minutes"], 0.0)
        self.assertTrue(row["has_overlapping_events"])

    def test_05_multiple_separate_overlap_clusters(self) -> None:
        """Test multiple distinct clusters of overlapping events separated by a non-working gap."""
        # Cluster 1: [08:00 to 08:45] (45 min active span)
        # Gap: [08:45 to 10:00] (75 min gap)
        # Cluster 2: [10:00 to 10:45] (45 min active span)
        # Total active span = 45 + 45 = 90 min. Lead time = 08:00 to 10:45 = 165 min.
        intervals = [
            (pd.Timestamp("2026-01-01 08:00:00"), pd.Timestamp("2026-01-01 08:30:00")),
            (pd.Timestamp("2026-01-01 08:15:00"), pd.Timestamp("2026-01-01 08:45:00")),
            (pd.Timestamp("2026-01-01 10:00:00"), pd.Timestamp("2026-01-01 10:30:00")),
            (pd.Timestamp("2026-01-01 10:15:00"), pd.Timestamp("2026-01-01 10:45:00")),
        ]
        self.assertAlmostEqual(merge_event_intervals(intervals), 90.0)

        df = pd.DataFrame({
            "case_id": ["ORD-CLUSTERS"] * 4,
            "activity": ["A1", "A2", "B1", "B2"],
            "start_time": [i[0] for i in intervals],
            "end_time": [i[1] for i in intervals],
            "duration_minutes": [30.0, 30.0, 30.0, 30.0],
            "value_classification": ["VA", "VA", "VA", "VA"],
        })
        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]
        self.assertAlmostEqual(row["lead_time_minutes"], 165.0)
        self.assertAlmostEqual(row["total_processing_minutes"], 120.0)
        self.assertAlmostEqual(row["active_processing_minutes"], 90.0)
        self.assertAlmostEqual(row["estimated_non_processing_minutes"], 75.0)
        self.assertTrue(row["has_overlapping_events"])

    def test_06_geometric_overlap_regression_with_duration_rounding(self) -> None:
        """Regression test: sequential events with duration discrepancy within tolerance must not report overlap."""
        # Two strictly adjacent sequential events: [08:00, 08:30] and [08:30, 09:00].
        # Each event has recorded duration 30.04 (discrepancy 0.04 <= tolerance 0.05).
        # Cumulative duration delta is 0.08 > tolerance (0.05).
        # Geometric overlap MUST return False because timestamps [08:00, 08:30] and [08:30, 09:00] do not overlap!
        df = pd.DataFrame({
            "case_id": ["ORD-ROUNDING-REGRESSION"] * 2,
            "activity": ["Op1", "Op2"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:30:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:30:00"),
                pd.Timestamp("2026-01-01 09:00:00"),
            ],
            "duration_minutes": [30.04, 30.04],  # Total = 60.08
            "value_classification": ["VA", "VA"],
        })

        kpis = calculate_order_vsm_kpis(df, duration_tolerance_minutes=0.05)
        row = kpis.iloc[0]

        # Active processing span is 60.0 min
        self.assertAlmostEqual(row["active_processing_minutes"], 60.0)
        self.assertAlmostEqual(row["total_processing_minutes"], 60.08)
        # CRUCIAL: Must NOT produce a false positive overlap flag
        self.assertFalse(row["has_overlapping_events"])

    def test_07_unknown_classification_guards_pce(self) -> None:
        """Test that UNKNOWN classification is tracked and makes PCE strictly unavailable."""
        df = pd.DataFrame({
            "case_id": ["ORD-003"] * 2,
            "activity": ["Custom Setup", "Cutting"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:30:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:30:00"),
                pd.Timestamp("2026-01-01 09:30:00"),
            ],
            "duration_minutes": [30.0, 60.0],
            "value_classification": ["UNKNOWN", "VA"],
            "event_status": ["completed", "completed"],
            "is_rework": [False, False],
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        self.assertAlmostEqual(row["va_duration_minutes"], 60.0)
        self.assertAlmostEqual(row["unknown_duration_minutes"], 30.0)
        # UNKNOWN must NOT be treated as zero or as VA
        self.assertFalse(row["pce_reliable"])
        self.assertTrue(math.isnan(row["process_cycle_efficiency_pct"]))

    def test_08_fully_classified_order(self) -> None:
        """Test calculation of PCE when all events have explicit VA/NVA/NNVA mappings."""
        df = pd.DataFrame({
            "case_id": ["ORD-004"] * 3,
            "activity": ["Milling", "Inspection", "Rework"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 09:00:00"),
                pd.Timestamp("2026-01-01 09:30:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 09:00:00"),  # 60 min VA
                pd.Timestamp("2026-01-01 09:20:00"),  # 20 min NNVA
                pd.Timestamp("2026-01-01 09:40:00"),  # 10 min NVA
            ],
            "duration_minutes": [60.0, 20.0, 10.0],
            "value_classification": ["VA", "NNVA", "NVA"],
            "event_status": ["completed", "completed", "completed"],
            "is_rework": [False, False, True],
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        # Total lead time: 08:00 to 09:40 = 100 minutes
        self.assertAlmostEqual(row["lead_time_minutes"], 100.0)
        self.assertAlmostEqual(row["va_duration_minutes"], 60.0)
        self.assertAlmostEqual(row["nnva_duration_minutes"], 20.0)
        self.assertAlmostEqual(row["nva_duration_minutes"], 10.0)
        self.assertAlmostEqual(row["unknown_duration_minutes"], 0.0)

        # PCE = (VA / Lead Time) * 100 = (60 / 100) * 100 = 60.0%
        self.assertTrue(row["pce_reliable"])
        self.assertAlmostEqual(row["process_cycle_efficiency_pct"], 60.0)
        self.assertEqual(row["rework_event_count"], 1)

    def test_09_incomplete_order_flagging(self) -> None:
        """Test that in-progress/incomplete orders are flagged and do not yield reliable PCE."""
        df = pd.DataFrame({
            "case_id": ["ORD-005"] * 2,
            "activity": ["Cutting", "Machining"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 09:00:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:50:00"),
                pd.NaT,  # In progress, no end time
            ],
            "duration_minutes": [50.0, np.nan],
            "value_classification": ["VA", "VA"],
            "event_status": ["completed", "in_progress"],
            "is_rework": [False, False],
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        self.assertFalse(row["is_order_completed"])
        self.assertEqual(row["order_status"], "in_progress")
        self.assertFalse(row["pce_reliable"])
        self.assertTrue(math.isnan(row["process_cycle_efficiency_pct"]))

    def test_10_incomplete_orders_excluded_from_plant_lead_time_statistics(self) -> None:
        """Test that incomplete orders do not distort completed-order lead time or non-processing averages."""
        order_kpis = pd.DataFrame({
            "case_id": ["ORD-COMPLETED", "ORD-INCOMPLETE"],
            "is_order_completed": [True, False],
            "pce_reliable": [True, False],
            "lead_time_minutes": [100.0, 20.0],  # Incomplete order only has 20 min elapsed so far
            "active_processing_minutes": [80.0, 15.0],
            "estimated_non_processing_minutes": [20.0, 5.0],
            "va_duration_minutes": [80.0, 15.0],
            "nva_duration_minutes": [0.0, 0.0],
            "nnva_duration_minutes": [0.0, 0.0],
            "unknown_duration_minutes": [0.0, 0.0],
            "invalid_duration_minutes": [0.0, 0.0],
            "process_cycle_efficiency_pct": [80.0, np.nan],
            "has_overlapping_events": [False, False],
            "rework_event_count": [0, 0],
            "has_data_quality_issues": [False, False],
        })

        summary = calculate_plant_vsm_summary(order_kpis)

        # Completed lead time must strictly equal 100.0, NOT (100 + 20) / 2 = 60.0
        self.assertEqual(summary["completed_orders_count"], 1)
        self.assertEqual(summary["incomplete_orders_count"], 1)
        self.assertAlmostEqual(summary["mean_lead_time_minutes"], 100.0)
        self.assertAlmostEqual(summary["median_lead_time_minutes"], 100.0)
        self.assertAlmostEqual(summary["mean_active_processing_minutes"], 80.0)
        self.assertAlmostEqual(summary["mean_estimated_non_processing_minutes"], 20.0)
        # Incomplete elapsed time is clearly segregated
        self.assertAlmostEqual(summary["mean_incomplete_partial_elapsed_minutes"], 20.0)

    def test_11_invalid_event_accounting_reconciliation(self) -> None:
        """Test accounting reconciliation rule: total_processing == VA + NVA + NNVA + UNKNOWN.

        Invalid durations are isolated into invalid_duration_minutes without contaminating UNKNOWN.
        """
        df = pd.DataFrame({
            "case_id": ["ORD-RECONCILE"] * 4,
            "activity": ["Valid VA", "Valid NNVA", "Valid UNKNOWN", "Invalid Timing Mismatch"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 09:00:00"),
                pd.Timestamp("2026-01-01 09:30:00"),
                pd.Timestamp("2026-01-01 10:00:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:50:00"),  # 50 min
                pd.Timestamp("2026-01-01 09:20:00"),  # 20 min
                pd.Timestamp("2026-01-01 09:40:00"),  # 10 min
                pd.Timestamp("2026-01-01 10:10:00"),  # calc is 10 min, but recorded duration is 999.0
            ],
            "duration_minutes": [50.0, 20.0, 10.0, 999.0],
            "value_classification": ["VA", "NNVA", "UNKNOWN", "VA"],
            "event_status": ["completed"] * 4,
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        # Valid processing time = 50 + 20 + 10 = 80.0
        self.assertAlmostEqual(row["total_processing_minutes"], 80.0)
        self.assertAlmostEqual(row["va_duration_minutes"], 50.0)
        self.assertAlmostEqual(row["nnva_duration_minutes"], 20.0)
        self.assertAlmostEqual(row["nva_duration_minutes"], 0.0)
        self.assertAlmostEqual(row["unknown_duration_minutes"], 10.0)

        # RECONCILIATION RULE CHECK:
        classification_sum = (
            row["va_duration_minutes"]
            + row["nva_duration_minutes"]
            + row["nnva_duration_minutes"]
            + row["unknown_duration_minutes"]
        )
        self.assertAlmostEqual(row["total_processing_minutes"], classification_sum)

        # Invalid duration is segregated
        self.assertAlmostEqual(row["invalid_duration_minutes"], 999.0)
        self.assertTrue(row["has_data_quality_issues"])
        self.assertEqual(row["invalid_event_count"], 1)
        self.assertFalse(row["pce_reliable"])

    def test_12_all_invalid_order(self) -> None:
        """Test order where every single event has invalid timestamps or durations."""
        df = pd.DataFrame({
            "case_id": ["ORD-ALL-INVALID"] * 2,
            "activity": ["Bad1", "Bad2"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00"), pd.NaT],
            "end_time": [pd.Timestamp("2026-01-01 07:00:00"), pd.Timestamp("2026-01-01 09:00:00")],  # end < start, missing start
            "duration_minutes": [-10.0, 50.0],
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        self.assertTrue(math.isnan(row["lead_time_minutes"]))
        self.assertAlmostEqual(row["total_processing_minutes"], 0.0)
        self.assertAlmostEqual(row["active_processing_minutes"], 0.0)
        self.assertTrue(math.isnan(row["estimated_non_processing_minutes"]))
        self.assertTrue(row["has_data_quality_issues"])
        self.assertEqual(row["invalid_event_count"], 2)
        self.assertFalse(row["pce_reliable"])

    def test_13_defensive_lead_time_consistency_check(self) -> None:
        """Test defensive check when active processing exceeds lead time beyond tolerance."""
        df = pd.DataFrame({
            "case_id": ["ORD-TIMING-INCONSISTENCY"],
            "activity": ["Operation"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00")],
            "end_time": [pd.Timestamp("2026-01-01 09:00:00")],
            "duration_minutes": [60.0],
            "value_classification": ["VA"],
        })
        # 1. Normal boundary condition: active processing equals lead time
        kpis_normal = calculate_order_vsm_kpis(df)
        self.assertFalse(kpis_normal.iloc[0]["has_data_quality_issues"])
        self.assertAlmostEqual(kpis_normal.iloc[0]["estimated_non_processing_minutes"], 0.0)

        # 2. Defensive branch: simulated corruption where active processing exceeds lead time beyond tolerance
        with patch("src.vsm_kpi_engine.merge_event_intervals", return_value=75.0):
            kpis_inconsistent = calculate_order_vsm_kpis(df, duration_tolerance_minutes=0.05)
            row = kpis_inconsistent.iloc[0]
            self.assertTrue(row["has_data_quality_issues"])
            self.assertTrue(math.isnan(row["estimated_non_processing_minutes"]))
            self.assertFalse(row["pce_reliable"])

    def test_14_plant_summary_pce_eligible_transparency(self) -> None:
        """Test that eligible VA and lead-time totals match the exact PCE-eligible order population."""
        order_kpis = pd.DataFrame({
            "case_id": ["ORD-ELIGIBLE", "ORD-INELIGIBLE-UNKNOWN", "ORD-INELIGIBLE-OPEN"],
            "is_order_completed": [True, True, False],
            "pce_reliable": [True, False, False],
            "lead_time_minutes": [100.0, 200.0, 50.0],
            "active_processing_minutes": [50.0, 100.0, 25.0],
            "estimated_non_processing_minutes": [50.0, 100.0, 25.0],
            "va_duration_minutes": [50.0, 80.0, 20.0],
            "nva_duration_minutes": [0.0, 0.0, 0.0],
            "nnva_duration_minutes": [0.0, 0.0, 0.0],
            "unknown_duration_minutes": [0.0, 20.0, 0.0],
            "invalid_duration_minutes": [0.0, 0.0, 0.0],
            "process_cycle_efficiency_pct": [50.0, np.nan, np.nan],
            "has_overlapping_events": [False, False, False],
            "rework_event_count": [0, 0, 0],
            "has_data_quality_issues": [False, False, False],
        })

        summary = calculate_plant_vsm_summary(order_kpis)

        # All-orders totals
        self.assertAlmostEqual(summary["total_va_minutes"], 150.0)  # 50 + 80 + 20
        self.assertAlmostEqual(summary["total_unknown_minutes"], 20.0)

        # PCE-eligible transparent totals (only ORD-ELIGIBLE)
        self.assertEqual(summary["eligible_orders_count"], 1)
        self.assertAlmostEqual(summary["eligible_va_minutes"], 50.0)
        self.assertAlmostEqual(summary["eligible_lead_time_minutes"], 100.0)
        self.assertAlmostEqual(summary["mean_order_pce_pct"], 50.0)
        self.assertAlmostEqual(summary["weighted_aggregate_pce_pct"], 50.0)

    def test_15_zero_lead_time(self) -> None:
        """Test zero lead time safely returns NaN for PCE rather than crashing."""
        df = pd.DataFrame({
            "case_id": ["ORD-007"],
            "activity": ["Instantaneous"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00")],
            "end_time": [pd.Timestamp("2026-01-01 08:00:00")],
            "duration_minutes": [0.0],
            "value_classification": ["VA"],
            "event_status": ["completed"],
            "is_rework": [False],
        })

        kpis = calculate_order_vsm_kpis(df)
        row = kpis.iloc[0]

        self.assertAlmostEqual(row["lead_time_minutes"], 0.0)
        self.assertFalse(row["pce_reliable"])
        self.assertTrue(math.isnan(row["process_cycle_efficiency_pct"]))

    def test_16_takt_time_calculations(self) -> None:
        """Test Takt Time calculation when demand/operating hours are supplied vs missing."""
        order_kpis = pd.DataFrame({
            "case_id": ["ORD-1", "ORD-2"],
            "is_order_completed": [True, True],
            "pce_reliable": [True, True],
            "lead_time_minutes": [100.0, 100.0],
            "active_processing_minutes": [50.0, 50.0],
            "estimated_non_processing_minutes": [50.0, 50.0],
            "va_duration_minutes": [40.0, 60.0],
            "nva_duration_minutes": [10.0, 0.0],
            "nnva_duration_minutes": [0.0, 0.0],
            "unknown_duration_minutes": [0.0, 0.0],
            "invalid_duration_minutes": [0.0, 0.0],
            "process_cycle_efficiency_pct": [40.0, 60.0],
            "has_overlapping_events": [False, False],
            "rework_event_count": [0, 0],
            "has_data_quality_issues": [False, False],
        })

        # 1. Valid inputs: 100 units demanded over 800 available minutes -> Takt = 8.0 min/unit
        summary_valid = calculate_plant_vsm_summary(
            order_kpis,
            customer_demand_units=100,
            available_operating_minutes=800.0,
        )
        self.assertAlmostEqual(summary_valid["takt_time_minutes"], 8.0)
        self.assertAlmostEqual(summary_valid["mean_order_pce_pct"], 50.0)
        self.assertAlmostEqual(summary_valid["weighted_aggregate_pce_pct"], 50.0)

        # 2. Missing inputs: must return NaN without guessing
        summary_no_inputs = calculate_plant_vsm_summary(order_kpis)
        self.assertTrue(math.isnan(summary_no_inputs["takt_time_minutes"]))

        # 3. Zero demand: must return NaN safely
        summary_zero_demand = calculate_plant_vsm_summary(
            order_kpis, customer_demand_units=0, available_operating_minutes=800.0
        )
        self.assertTrue(math.isnan(summary_zero_demand["takt_time_minutes"]))

    def test_17_different_product_families(self) -> None:
        """Test that product families are mapped correctly into the order KPIs."""
        df = pd.DataFrame({
            "case_id": ["ORD-PF1", "ORD-PF2"],
            "product_family": ["Carbide Drill", "End Mill"],
            "activity": ["Milling", "Milling"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:00:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 09:00:00"),
                pd.Timestamp("2026-01-01 09:30:00"),
            ],
            "duration_minutes": [60.0, 90.0],
            "event_status": ["completed", "completed"],
        })

        kpis = calculate_order_vsm_kpis(df)
        self.assertEqual(len(kpis), 2)
        pfs = dict(zip(kpis["case_id"], kpis["product_family"]))
        self.assertEqual(pfs["ORD-PF1"], "Carbide Drill")
        self.assertEqual(pfs["ORD-PF2"], "End Mill")

    def test_18_input_dataframe_immutability(self) -> None:
        """Test that calculate_order_vsm_kpis does not alter the caller's input DataFrame."""
        df = pd.DataFrame({
            "case_id": ["ORD-IMMUTABLE"] * 2,
            "activity": ["A1", "A2"],
            "start_time": [
                pd.Timestamp("2026-01-01 08:00:00"),
                pd.Timestamp("2026-01-01 08:30:00"),
            ],
            "end_time": [
                pd.Timestamp("2026-01-01 08:30:00"),
                pd.Timestamp("2026-01-01 09:00:00"),
            ],
            "duration_minutes": [30.0, 30.0],
            "value_classification": ["VA", "VA"],
        })

        df_copy = df.copy(deep=True)
        _ = calculate_order_vsm_kpis(df)

        pd.testing.assert_frame_equal(df, df_copy)

    def test_19_defensive_lead_time_inconsistency(self) -> None:
        """Directly exercise defensive lead-time inconsistency branch where active processing exceeds lead time."""
        df = pd.DataFrame({
            "case_id": ["ORD-DEFENSIVE-FAIL"],
            "activity": ["Operation"],
            "start_time": [pd.Timestamp("2026-01-01 08:00:00")],
            "end_time": [pd.Timestamp("2026-01-01 09:00:00")],  # 60.0 min lead time
            "duration_minutes": [60.0],
            "value_classification": ["VA"],
        })
        # Simulate active processing duration (70.0 min) exceeding lead time (60.0 min) beyond tolerance (0.05 min)
        with patch("src.vsm_kpi_engine.merge_event_intervals", return_value=70.0):
            kpis = calculate_order_vsm_kpis(df, duration_tolerance_minutes=0.05)
            row = kpis.iloc[0]
            self.assertTrue(row["has_data_quality_issues"])
            self.assertTrue(math.isnan(row["estimated_non_processing_minutes"]))
            self.assertFalse(row["pce_reliable"])


if __name__ == "__main__":
    unittest.main()
