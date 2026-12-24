"""Unit and integration test suite for Current-State Value Stream Map (VSM) Generator.

Covers all Phase 3 & Phase 3.1 requirements:
1. Single-process map generation
2. Sequential multi-process generation
3. Multiple production orders
4. Multiple product families
5. Repeated operations
6. Missing timestamps handling
7. Incomplete event sequences
8. Overlapping event intervals
9. VA/NNVA/NVA/UNKNOWN representation
10. Lead-time consistency with KPI engine
11. PCE eligibility
12. Bottleneck candidate identification (Cycle time pacer)
13. High-variability activity detection (CV% > 35%)
14. Missing capacity data handling (unmeasured uptime & confirmed constraints)
15. Empty dataset handling
16. Long activity names and visualization data
17. Consistency with existing KPI engine outputs
18. Dashboard VSM export integration
19. One observation per activity (no false statistical outliers)
20. Insufficient sample size for outlier detection (N < min_observations)
21. Valid multi-observation statistical outlier (N >= min_observations)
22. Zero variance handling (std == 0.0)
23. Multiple product families with different process routes (routing divergence)
24. Overlapping operations interval union
25. Genuine waiting gaps between processes
26. Missing start/end timestamps graceful handling
27. UNKNOWN classification transparency
28. PCE eligibility guarded consistency
29. Confirmed capacity constraint only with sufficient evidence
30. Sample CNC production verified end-to-end
"""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

# Ensure project root is on sys.path
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from src.dashboard import prepare_export_excel, run_in_memory_analysis
from src.ingestion import process_manufacturing_file
from src.vsm_generator import (
    BottleneckEvidenceLevel,
    BottleneckFinding,
    CurrentStateVSM,
    CurrentStateVSMGenerator,
    VSMProcessNode,
    VSMTimeline,
    VSMTransitionEdge,
    generate_vsm_html_diagram,
)
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary


class TestCurrentStateVSMGenerator(unittest.TestCase):
    """Test suite covering Core Current-State VSM generation and Research Validity."""

    def setUp(self) -> None:
        self.generator = CurrentStateVSMGenerator()

    # -------------------------------------------------------------------------
    # Scenario 1: Single-Process Map Generation
    # -------------------------------------------------------------------------
    def test_01_single_process_map_generation(self) -> None:
        """Verify map generation for a single discrete manufacturing process."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["Stamping"],
            "start_time": ["2026-01-01 08:00:00"],
            "end_time": ["2026-01-01 08:45:00"],
            "duration_minutes": [45.0],
            "value_classification": ["VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 1)
        node = vsm.nodes[0]
        self.assertEqual(node.activity, "Stamping")
        self.assertEqual(node.step_index, 1)
        self.assertAlmostEqual(node.mean_processing_time, 45.0)
        self.assertAlmostEqual(node.median_processing_time, 45.0)
        self.assertEqual(node.dominant_classification, "VA")
        self.assertEqual(len(vsm.transitions), 0)
        self.assertEqual(vsm.timeline.total_active_processing_minutes, 45.0)
        self.assertEqual(vsm.timeline.total_lead_time_minutes, 45.0)

    # -------------------------------------------------------------------------
    # Scenario 2: Sequential Multi-Process Generation
    # -------------------------------------------------------------------------
    def test_02_sequential_multiprocess_generation(self) -> None:
        """Verify sequential multi-process map with intermediate queue buffers."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"] * 3,
            "activity": ["Laser Cutting", "Press Bending", "Powder Coating"],
            "start_time": [
                "2026-01-01 08:00:00",
                "2026-01-01 08:40:00",  # 10m queue after cutting
                "2026-01-01 09:30:00",  # 20m queue after bending
            ],
            "end_time": [
                "2026-01-01 08:30:00",
                "2026-01-01 09:10:00",
                "2026-01-01 10:15:00",
            ],
            "duration_minutes": [30.0, 30.0, 45.0],
            "value_classification": ["VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 3)
        self.assertEqual([n.activity for n in vsm.nodes], ["Laser Cutting", "Press Bending", "Powder Coating"])
        self.assertEqual(len(vsm.transitions), 2)

        # First transition: Laser Cutting -> Press Bending
        t1 = vsm.transitions[0]
        self.assertEqual(t1.from_activity, "Laser Cutting")
        self.assertEqual(t1.to_activity, "Press Bending")
        self.assertAlmostEqual(t1.mean_waiting_time_minutes, 10.0)
        self.assertAlmostEqual(t1.mean_transition_gap_minutes, 10.0)
        self.assertEqual(t1.inventory_status, "CALCULATED_GAP")

        # Second transition: Press Bending -> Powder Coating
        t2 = vsm.transitions[1]
        self.assertEqual(t2.from_activity, "Press Bending")
        self.assertEqual(t2.to_activity, "Powder Coating")
        self.assertAlmostEqual(t2.mean_waiting_time_minutes, 20.0)

    # -------------------------------------------------------------------------
    # Scenario 3: Multiple Production Orders
    # -------------------------------------------------------------------------
    def test_03_multiple_production_orders(self) -> None:
        """Verify metric aggregation across multiple production orders."""
        df = pd.DataFrame({
            "case_id": ["ORD-1", "ORD-1", "ORD-2", "ORD-2", "ORD-3", "ORD-3"],
            "activity": ["Drilling", "Tapping", "Drilling", "Tapping", "Drilling", "Tapping"],
            "start_time": [
                "2026-01-01 08:00:00", "2026-01-01 08:25:00",
                "2026-01-01 09:00:00", "2026-01-01 09:30:00",
                "2026-01-01 10:00:00", "2026-01-01 10:35:00",
            ],
            "end_time": [
                "2026-01-01 08:20:00", "2026-01-01 08:40:00",
                "2026-01-01 09:20:00", "2026-01-01 09:50:00",
                "2026-01-01 10:25:00", "2026-01-01 11:00:00",
            ],
            "duration_minutes": [20.0, 15.0, 20.0, 20.0, 25.0, 25.0],
            "value_classification": ["VA", "VA", "VA", "VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 2)
        drilling_node = vsm.nodes[0]
        self.assertEqual(drilling_node.activity, "Drilling")
        self.assertEqual(drilling_node.order_count, 3)
        self.assertEqual(drilling_node.observation_count, 3)
        self.assertAlmostEqual(drilling_node.mean_processing_time, 21.67, places=2)
        self.assertAlmostEqual(drilling_node.median_processing_time, 20.0)

        tapping_node = vsm.nodes[1]
        self.assertEqual(tapping_node.activity, "Tapping")
        self.assertEqual(tapping_node.order_count, 3)
        self.assertAlmostEqual(tapping_node.mean_processing_time, 20.0)
        self.assertAlmostEqual(tapping_node.median_processing_time, 20.0)

    # -------------------------------------------------------------------------
    # Scenario 4: Multiple Product Families
    # -------------------------------------------------------------------------
    def test_04_multiple_product_families(self) -> None:
        """Verify filtering by product family segregates value stream maps."""
        df = pd.DataFrame({
            "case_id": ["O-A1", "O-A1", "O-B1", "O-B1"],
            "product_family": ["Gearboxes", "Gearboxes", "Shafts", "Shafts"],
            "activity": ["Gear Hobbing", "Case Hardening", "Shaft Turning", "Grinding"],
            "start_time": [
                "2026-01-01 08:00:00", "2026-01-01 09:00:00",
                "2026-01-01 08:00:00", "2026-01-01 08:45:00",
            ],
            "end_time": [
                "2026-01-01 08:50:00", "2026-01-01 10:00:00",
                "2026-01-01 08:40:00", "2026-01-01 09:15:00",
            ],
            "duration_minutes": [50.0, 60.0, 40.0, 30.0],
            "value_classification": ["VA", "VA", "VA", "VA"],
        })

        # Filter Gearboxes
        vsm_gear = self.generator.generate_current_state_vsm(df, product_family_filter="Gearboxes")
        self.assertEqual(vsm_gear.product_family, "Gearboxes")
        self.assertEqual([n.activity for n in vsm_gear.nodes], ["Gear Hobbing", "Case Hardening"])

        # Filter Shafts
        vsm_shaft = self.generator.generate_current_state_vsm(df, product_family_filter="Shafts")
        self.assertEqual(vsm_shaft.product_family, "Shafts")
        self.assertEqual([n.activity for n in vsm_shaft.nodes], ["Shaft Turning", "Grinding"])

    # -------------------------------------------------------------------------
    # Scenario 5: Repeated Operations
    # -------------------------------------------------------------------------
    def test_05_repeated_operations(self) -> None:
        """Verify handling and bottleneck detection of repeated operations within an order."""
        df = pd.DataFrame({
            "case_id": ["ORD-RWK"] * 4,
            "activity": ["Rough Machining", "Quality Inspection", "Finish Grinding", "Quality Inspection"],
            "start_time": [
                "2026-01-01 08:00:00",
                "2026-01-01 08:30:00",
                "2026-01-01 09:00:00",
                "2026-01-01 09:30:00",
            ],
            "end_time": [
                "2026-01-01 08:30:00",
                "2026-01-01 08:45:00",
                "2026-01-01 09:30:00",
                "2026-01-01 09:45:00",
            ],
            "duration_minutes": [30.0, 15.0, 30.0, 15.0],
            "value_classification": ["VA", "NNVA", "VA", "NNVA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        insp_node = next(n for n in vsm.nodes if n.activity == "Quality Inspection")
        self.assertTrue(insp_node.is_repeated)
        self.assertEqual(insp_node.observation_count, 2)
        self.assertEqual(insp_node.order_count, 1)

        churn_findings = [b for b in vsm.bottlenecks if b.category == "REPEATED_OPERATION_CHURN"]
        self.assertGreaterEqual(len(churn_findings), 1)
        self.assertEqual(churn_findings[0].activity, "Quality Inspection")
        self.assertEqual(churn_findings[0].evidence_level, BottleneckEvidenceLevel.STATISTICAL_OUTLIER)

    # -------------------------------------------------------------------------
    # Scenario 6: Missing Timestamps Handling
    # -------------------------------------------------------------------------
    def test_06_missing_timestamps_handling(self) -> None:
        """Verify missing or unparseable timestamps do not crash VSM generator."""
        df = pd.DataFrame({
            "case_id": ["ORD-MISSING", "ORD-MISSING"],
            "activity": ["Blanking", "Deburring"],
            "start_time": [None, "2026-01-01 09:00:00"],
            "end_time": ["2026-01-01 08:30:00", None],
            "duration_minutes": [30.0, 20.0],
            "value_classification": ["VA", "NNVA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 2)
        self.assertEqual(len(vsm.transitions), 1)
        t = vsm.transitions[0]
        self.assertIn(t.inventory_status, ["GAP_UNAVAILABLE", "UNMEASURED_WIP"])
        self.assertTrue(t.is_gap_unavailable)
        self.assertIsNone(t.mean_waiting_time_minutes)

    # -------------------------------------------------------------------------
    # Scenario 7: Incomplete Event Sequences
    # -------------------------------------------------------------------------
    def test_07_incomplete_event_sequences(self) -> None:
        """Verify handling of incomplete orders that terminate mid-stream."""
        df = pd.DataFrame({
            "case_id": ["ORD-COMPLETE", "ORD-COMPLETE", "ORD-INCOMPLETE"],
            "activity": ["Cutting", "Forming", "Cutting"],
            "start_time": [
                "2026-01-01 08:00:00", "2026-01-01 08:40:00",
                "2026-01-01 09:00:00",
            ],
            "end_time": [
                "2026-01-01 08:30:00", "2026-01-01 09:10:00",
                "2026-01-01 09:30:00",
            ],
            "duration_minutes": [30.0, 30.0, 30.0],
            "value_classification": ["VA", "VA", "VA"],
            "event_status": ["completed", "completed", "in_progress"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 2)
        cutting = next(n for n in vsm.nodes if n.activity == "Cutting")
        self.assertEqual(cutting.order_count, 2)
        forming = next(n for n in vsm.nodes if n.activity == "Forming")
        self.assertEqual(forming.order_count, 1)

    # -------------------------------------------------------------------------
    # Scenario 8: Overlapping Event Intervals
    # -------------------------------------------------------------------------
    def test_08_overlapping_event_intervals(self) -> None:
        """Verify interval-union prevents double-counting parallel operations."""
        df = pd.DataFrame({
            "case_id": ["ORD-PARALLEL", "ORD-PARALLEL"],
            "activity": ["Assembly Left", "Assembly Right"],
            "start_time": ["2026-01-01 08:00:00", "2026-01-01 08:15:00"],
            "end_time": ["2026-01-01 08:45:00", "2026-01-01 09:00:00"],
            "duration_minutes": [45.0, 45.0],
            "value_classification": ["VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertAlmostEqual(vsm.timeline.total_lead_time_minutes, 60.0)
        self.assertAlmostEqual(vsm.timeline.total_active_processing_minutes, 60.0)
        sum_ops = sum(n.total_processing_time for n in vsm.nodes)
        self.assertAlmostEqual(sum_ops, 90.0)

    # -------------------------------------------------------------------------
    # Scenario 9: VA / NNVA / NVA / UNKNOWN Representation
    # -------------------------------------------------------------------------
    def test_09_va_nnva_nva_unknown_representation(self) -> None:
        """Verify all 4 Lean classifications are tracked, reported, and aggregated."""
        df = pd.DataFrame({
            "case_id": ["ORD-1"] * 4,
            "activity": ["Precision Milling", "Setup Calibration", "Defect Sorting", "Experimental Pass"],
            "start_time": [
                "2026-01-01 08:00:00", "2026-01-01 08:30:00",
                "2026-01-01 08:45:00", "2026-01-01 09:00:00",
            ],
            "end_time": [
                "2026-01-01 08:30:00", "2026-01-01 08:45:00",
                "2026-01-01 09:00:00", "2026-01-01 09:20:00",
            ],
            "duration_minutes": [30.0, 15.0, 15.0, 20.0],
            "value_classification": ["VA", "NNVA", "NVA", "UNKNOWN"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 4)
        node_map = {n.activity: n for n in vsm.nodes}

        self.assertEqual(node_map["Precision Milling"].dominant_classification, "VA")
        self.assertEqual(node_map["Setup Calibration"].dominant_classification, "NNVA")
        self.assertEqual(node_map["Defect Sorting"].dominant_classification, "NVA")
        self.assertEqual(node_map["Experimental Pass"].dominant_classification, "UNKNOWN")

        self.assertAlmostEqual(vsm.timeline.total_va_minutes, 30.0)
        self.assertAlmostEqual(vsm.timeline.total_nnva_minutes, 15.0)
        self.assertAlmostEqual(vsm.timeline.total_nva_minutes, 15.0)
        self.assertAlmostEqual(vsm.timeline.total_unknown_minutes, 20.0)

    # -------------------------------------------------------------------------
    # Scenario 10: Lead-Time Consistency with KPI Engine
    # -------------------------------------------------------------------------
    def test_10_lead_time_consistency_with_kpi_engine(self) -> None:
        """Verify exact mathematical parity between VSM timeline and plant KPI engine."""
        df = pd.DataFrame({
            "case_id": ["ORD-A", "ORD-A", "ORD-B", "ORD-B"],
            "activity": ["Turn", "Mill", "Turn", "Mill"],
            "start_time": [
                "2026-01-01 08:00:00", "2026-01-01 08:30:00",
                "2026-01-01 09:00:00", "2026-01-01 09:40:00",
            ],
            "end_time": [
                "2026-01-01 08:20:00", "2026-01-01 08:50:00",
                "2026-01-01 09:20:00", "2026-01-01 10:10:00",
            ],
            "duration_minutes": [20.0, 20.0, 20.0, 30.0],
            "value_classification": ["VA", "VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        order_kpis = calculate_order_vsm_kpis(df)
        plant_sum = calculate_plant_vsm_summary(order_kpis)

        self.assertAlmostEqual(vsm.timeline.total_lead_time_minutes, plant_sum["mean_lead_time_minutes"])
        self.assertAlmostEqual(vsm.timeline.total_active_processing_minutes, plant_sum["mean_active_processing_minutes"])
        self.assertAlmostEqual(vsm.timeline.total_waiting_time_minutes, plant_sum["mean_estimated_non_processing_minutes"])
        self.assertAlmostEqual(vsm.timeline.total_va_minutes, plant_sum["total_va_minutes"])

    # -------------------------------------------------------------------------
    # Scenario 11: PCE Eligibility
    # -------------------------------------------------------------------------
    def test_11_pce_eligibility(self) -> None:
        """Verify Process Cycle Efficiency (PCE) eligibility gating rules."""
        # Case A: 100% verified VA/NNVA -> Eligible
        df_clean = pd.DataFrame({
            "case_id": ["ORD-1", "ORD-1"],
            "activity": ["CNC Cut", "CNC Deburr"],
            "start_time": ["2026-01-01 08:00:00", "2026-01-01 08:30:00"],
            "end_time": ["2026-01-01 08:30:00", "2026-01-01 09:00:00"],
            "duration_minutes": [30.0, 30.0],
            "value_classification": ["VA", "NNVA"],
        })
        vsm_clean = self.generator.generate_current_state_vsm(df_clean)
        self.assertTrue(vsm_clean.timeline.pce_eligible)
        self.assertIsNotNone(vsm_clean.timeline.pce_pct)
        self.assertAlmostEqual(vsm_clean.timeline.pce_pct, 50.0)

        # Case B: Contains UNKNOWN classification -> Ineligible per Lean research standard
        df_unknown = df_clean.copy()
        df_unknown.loc[1, "value_classification"] = "UNKNOWN"
        vsm_unk = self.generator.generate_current_state_vsm(df_unknown)
        self.assertFalse(vsm_unk.timeline.pce_eligible)
        self.assertIsNone(vsm_unk.timeline.pce_pct)
        self.assertIn("UNKNOWN", vsm_unk.timeline.pce_eligibility_reason)

    # -------------------------------------------------------------------------
    # Scenario 12: Bottleneck Candidate Identification (Cycle Time Pacer)
    # -------------------------------------------------------------------------
    def test_12_bottleneck_candidate_cycle_time_pacer(self) -> None:
        """Verify activity with maximum cycle time is flagged as primary pace-maker."""
        df = pd.DataFrame({
            "case_id": ["O1", "O1", "O1"],
            "activity": ["Sawing", "Heavy Milling", "Deburring"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:15", "2026-01-01 09:45"],
            "end_time": ["2026-01-01 08:15", "2026-01-01 09:45", "2026-01-01 10:00"],
            "duration_minutes": [15.0, 90.0, 15.0],
            "value_classification": ["VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        milling = next(n for n in vsm.nodes if n.activity == "Heavy Milling")
        self.assertTrue(milling.is_bottleneck_candidate)

        pacer_findings = [b for b in vsm.bottlenecks if b.category == "CYCLE_TIME_PACER"]
        self.assertEqual(len(pacer_findings), 1)
        self.assertEqual(pacer_findings[0].activity, "Heavy Milling")
        self.assertEqual(pacer_findings[0].evidence_level, BottleneckEvidenceLevel.OBSERVED_CANDIDATE)
        self.assertAlmostEqual(pacer_findings[0].observed_value, 90.0)

    # -------------------------------------------------------------------------
    # Scenario 13: High-Variability Activity Detection (CV% > 35%)
    # -------------------------------------------------------------------------
    def test_13_high_variability_activity_detection(self) -> None:
        """Verify high cycle time variation (CV% > 35%) is flagged as statistical risk when N >= min_obs."""
        df = pd.DataFrame({
            "case_id": ["O1", "O2", "O3", "O4"],
            "activity": ["Manual Polishing"] * 4,
            "start_time": ["2026-01-01 08:00", "2026-01-01 09:00", "2026-01-01 11:00", "2026-01-01 12:00"],
            "end_time": ["2026-01-01 08:10", "2026-01-01 10:30", "2026-01-01 11:15", "2026-01-01 13:25"],
            "duration_minutes": [10.0, 90.0, 15.0, 85.0],
            "value_classification": ["VA"] * 4,
        })
        vsm = self.generator.generate_current_state_vsm(df)

        node = vsm.nodes[0]
        self.assertTrue(node.is_bottleneck_candidate)

        var_findings = [b for b in vsm.bottlenecks if b.category == "HIGH_VARIABILITY_RISK"]
        self.assertEqual(len(var_findings), 1)
        self.assertEqual(var_findings[0].activity, "Manual Polishing")
        self.assertEqual(var_findings[0].evidence_level, BottleneckEvidenceLevel.STATISTICAL_OUTLIER)
        self.assertGreater(var_findings[0].observed_value, 35.0)

    # -------------------------------------------------------------------------
    # Scenario 14: Missing Capacity Data Handling (Unmeasured Uptime)
    # -------------------------------------------------------------------------
    def test_14_missing_capacity_data_handling(self) -> None:
        """Verify uptime is unmeasured in standard shop logs and confirmed constraints require explicit limits."""
        df = pd.DataFrame({
            "case_id": ["O1", "O1"],
            "activity": ["Grinding", "Packaging"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:45"],
            "end_time": ["2026-01-01 08:45", "2026-01-01 09:00"],
            "duration_minutes": [45.0, 15.0],
            "value_classification": ["VA", "NNVA"],
        })

        # Test A: Default without capacity limit -> Uptime is None, zero confirmed constraints
        vsm = self.generator.generate_current_state_vsm(df)
        for node in vsm.nodes:
            self.assertIsNone(node.uptime_pct)
        self.assertIn("uptime", vsm.metadata["measurement_definitions"])
        confirmed = [b for b in vsm.bottlenecks if b.evidence_level == BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT]
        self.assertEqual(len(confirmed), 0)

        # Test B: With confirmed takt time / capacity limit
        gen_with_takt = CurrentStateVSMGenerator(takt_time_minutes=30.0)
        vsm_takt = gen_with_takt.generate_current_state_vsm(df)
        confirmed_findings = [
            b for b in vsm_takt.bottlenecks
            if b.evidence_level == BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT
        ]
        self.assertEqual(len(confirmed_findings), 1)
        self.assertEqual(confirmed_findings[0].activity, "Grinding")
        self.assertAlmostEqual(confirmed_findings[0].comparison_baseline, 30.0)

    # -------------------------------------------------------------------------
    # Scenario 15: Empty Dataset Handling
    # -------------------------------------------------------------------------
    def test_15_empty_dataset_handling(self) -> None:
        """Verify empty DataFrame or zero-match filter returns valid empty CurrentStateVSM."""
        vsm_empty = self.generator.generate_current_state_vsm(pd.DataFrame())
        self.assertEqual(len(vsm_empty.nodes), 0)
        self.assertEqual(len(vsm_empty.transitions), 0)
        self.assertEqual(len(vsm_empty.bottlenecks), 0)
        self.assertFalse(vsm_empty.timeline.pce_eligible)
        self.assertEqual(vsm_empty.metadata["total_orders"], 0)

        html = generate_vsm_html_diagram(vsm_empty)
        self.assertIn("No process nodes available", html)

    # -------------------------------------------------------------------------
    # Scenario 16: Long Activity Names and Visualization Data
    # -------------------------------------------------------------------------
    def test_16_long_activity_names_and_visualization_data(self) -> None:
        """Verify robust HTML diagram rendering with long activity names and special characters."""
        long_name = "High-Precision 5-Axis CNC Milling & Turning (Rev 2.1 <Final Spec>)"
        df = pd.DataFrame({
            "case_id": ["ORD-LONG"],
            "activity": [long_name],
            "start_time": ["2026-01-01 08:00:00"],
            "end_time": ["2026-01-01 08:50:00"],
            "duration_minutes": [50.0],
            "value_classification": ["VA"],
            "machine_id": ["CNC-MULTI-01"],
            "operator_id": ["OP-JONES"],
        })
        vsm = self.generator.generate_current_state_vsm(df)
        self.assertEqual(vsm.nodes[0].activity, long_name)

        html = generate_vsm_html_diagram(vsm)
        self.assertIsInstance(html, str)
        self.assertIn("Current-State Value Stream Map", html)
        self.assertIn("CNC-MULTI-01", html)
        self.assertIn("Step 1", html)

    # -------------------------------------------------------------------------
    # Scenario 17: Consistency with Existing KPI Engine Outputs
    # -------------------------------------------------------------------------
    def test_17_consistency_with_existing_kpi_engine_outputs(self) -> None:
        """Verify end-to-end integration with process_manufacturing_file on sample CNC data."""
        sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
        if not sample_path.exists():
            self.skipTest(f"Sample file not found at {sample_path}")

        results = process_manufacturing_file(sample_path)
        self.assertTrue(results.ingestion.is_success)

        vsm = self.generator.generate_current_state_vsm(results.classified_events)

        self.assertGreaterEqual(len(vsm.nodes), 4)
        activities = [n.activity for n in vsm.nodes]
        self.assertIn("CNC Setup", activities)
        self.assertIn("CNC Machining", activities)
        setup_idx = activities.index("CNC Setup")
        machining_idx = activities.index("CNC Machining")
        self.assertLess(setup_idx, machining_idx)

        self.assertEqual(len(vsm.transitions), len(vsm.nodes) - 1)

        self.assertAlmostEqual(
            vsm.timeline.total_lead_time_minutes,
            results.plant_summary["mean_lead_time_minutes"],
            places=1,
        )
        self.assertAlmostEqual(
            vsm.timeline.total_active_processing_minutes,
            results.plant_summary["mean_active_processing_minutes"],
            places=1,
        )

        html = generate_vsm_html_diagram(vsm)
        self.assertIn("ENTRY", html)
        self.assertIn("DISPATCH", html)
        self.assertIn("Lead Time Ladder", html)

    # -------------------------------------------------------------------------
    # Scenario 18: Dashboard VSM Export Integration
    # -------------------------------------------------------------------------
    def test_18_dashboard_vsm_export_integration(self) -> None:
        """Verify VSM nodes and bottlenecks convert to exportable DataFrame and Excel workbook."""
        sample_csv = """order_no,operation,start,finish,machine
ORD-D1,CNC Setup,2026-01-01 08:00:00,2026-01-01 08:30:00,CNC-1
ORD-D1,CNC Machining,2026-01-01 08:30:00,2026-01-01 09:30:00,CNC-1
ORD-D1,Inspection,2026-01-01 09:30:00,2026-01-01 09:45:00,INSP-1
""".encode("utf-8")

        results = run_in_memory_analysis(sample_csv, filename="test.csv")
        self.assertTrue(results.ingestion.is_success)

        vsm = self.generator.generate_current_state_vsm(results.classified_events)
        vsm_nodes_df = pd.DataFrame([n.to_dict() for n in vsm.nodes])
        vsm_bottlenecks_df = pd.DataFrame([b.to_dict() for b in vsm.bottlenecks])

        self.assertEqual(len(vsm_nodes_df), 3)

        excel_sheets = {
            "Classified Events": results.classified_events,
            "Order VSM KPIs": results.order_kpis,
            "VSM Process Nodes": vsm_nodes_df,
            "VSM Bottlenecks": vsm_bottlenecks_df,
        }
        excel_bytes = prepare_export_excel(excel_sheets)
        self.assertGreater(len(excel_bytes), 0)

        wb = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertIn("VSM Process Nodes", wb.sheet_names)
        self.assertIn("VSM Bottlenecks", wb.sheet_names)

    # =========================================================================
    # Phase 3.1: Research Validity & Statistical Rigor Scenarios
    # =========================================================================

    def test_19_one_observation_per_activity_no_outlier_flag(self) -> None:
        """1. One observation per activity: Retains descriptive metrics without spurious inferential outliers."""
        # 7 activities, each observed exactly once (N=1)
        df = pd.DataFrame({
            "case_id": ["ORD-1"] * 7,
            "activity": ["Material Issue", "CNC Setup", "CNC Machining", "Deburring", "Quality Inspection", "Packing", "Dispatch"],
            "start_time": [
                "2026-01-01 08:00", "2026-01-01 08:20", "2026-01-01 08:45",
                "2026-01-01 09:30", "2026-01-01 09:50", "2026-01-01 10:15", "2026-01-01 10:35",
            ],
            "end_time": [
                "2026-01-01 08:20", "2026-01-01 08:45", "2026-01-01 09:30",
                "2026-01-01 09:50", "2026-01-01 10:15", "2026-01-01 10:35", "2026-01-01 11:00",
            ],
            "duration_minutes": [20.0, 25.0, 45.0, 20.0, 25.0, 20.0, 25.0],
            "value_classification": ["UNKNOWN"] * 7,
        })
        vsm = self.generator.generate_current_state_vsm(df)

        # Primary pace-maker is correctly detected as an observed candidate
        pacer_findings = [b for b in vsm.bottlenecks if b.category == "CYCLE_TIME_PACER"]
        self.assertEqual(len(pacer_findings), 1)
        self.assertEqual(pacer_findings[0].activity, "CNC Machining")
        self.assertEqual(pacer_findings[0].evidence_level, BottleneckEvidenceLevel.OBSERVED_CANDIDATE)

        # ZERO inferential statistical outliers should be flagged when N=1
        outlier_findings = [b for b in vsm.bottlenecks if b.evidence_level == BottleneckEvidenceLevel.STATISTICAL_OUTLIER]
        self.assertEqual(len(outlier_findings), 0)

        # Descriptive metrics must be fully preserved on nodes
        for node in vsm.nodes:
            self.assertGreater(node.mean_processing_time, 0)
            self.assertGreater(node.median_processing_time, 0)
            self.assertEqual(node.observation_count, 1)

    def test_20_insufficient_sample_size_for_outlier_detection(self) -> None:
        """2. Insufficient sample size: CV% > 35% with N < min_observations does not flag statistical outlier."""
        # N=2 observations (below default min_observations_for_outliers = 3)
        df = pd.DataFrame({
            "case_id": ["O1", "O2"],
            "activity": ["Manual Polishing", "Manual Polishing"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 09:00"],
            "end_time": ["2026-01-01 08:10", "2026-01-01 10:30"],
            "duration_minutes": [10.0, 90.0],  # CV > 100%
            "value_classification": ["VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        # Gated check: N=2 is insufficient for inferential conclusion
        var_findings = [b for b in vsm.bottlenecks if b.category == "HIGH_VARIABILITY_RISK"]
        self.assertEqual(len(var_findings), 0)

        # Node retains descriptive statistics
        node = vsm.nodes[0]
        self.assertEqual(node.observation_count, 2)
        self.assertAlmostEqual(node.mean_processing_time, 50.0)
        self.assertIsNotNone(node.std_processing_time)

    def test_21_valid_multi_observation_statistical_outlier(self) -> None:
        """3. Valid multi-observation statistical outlier: N >= min_observations correctly flags risk."""
        # N=5 observations (>= min_observations = 3) with high variance (CV ~ 99%)
        df = pd.DataFrame({
            "case_id": ["O1", "O2", "O3", "O4", "O5"],
            "activity": ["Welding"] * 5,
            "start_time": ["2026-01-01 08:00", "2026-01-01 09:00", "2026-01-01 10:00", "2026-01-01 11:00", "2026-01-01 12:00"],
            "end_time": ["2026-01-01 08:10", "2026-01-01 10:25", "2026-01-01 10:15", "2026-01-01 12:30", "2026-01-01 12:12"],
            "duration_minutes": [10.0, 85.0, 15.0, 90.0, 12.0],
            "value_classification": ["VA"] * 5,
        })
        vsm = self.generator.generate_current_state_vsm(df)

        var_findings = [b for b in vsm.bottlenecks if b.category == "HIGH_VARIABILITY_RISK"]
        self.assertEqual(len(var_findings), 1)
        f = var_findings[0]
        self.assertEqual(f.activity, "Welding")
        self.assertEqual(f.evidence_level, BottleneckEvidenceLevel.STATISTICAL_OUTLIER)
        self.assertEqual(f.min_sample_required, 3)
        self.assertEqual(f.sample_size_observed, 5)
        self.assertEqual(f.evidence_type, "INFERENTIAL_STATISTICAL_OUTLIER")

    def test_22_zero_variance_handling(self) -> None:
        """4. Zero variance: Identical cycle times (std == 0.0) handled safely without divide-by-zero."""
        df = pd.DataFrame({
            "case_id": ["O1", "O2", "O3", "O4"],
            "activity": ["Automated Stamping"] * 4,
            "start_time": ["2026-01-01 08:00", "2026-01-01 09:00", "2026-01-01 10:00", "2026-01-01 11:00"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:30", "2026-01-01 10:30", "2026-01-01 11:30"],
            "duration_minutes": [30.0, 30.0, 30.0, 30.0],
            "value_classification": ["VA"] * 4,
        })
        vsm = self.generator.generate_current_state_vsm(df)

        node = vsm.nodes[0]
        self.assertAlmostEqual(node.mean_processing_time, 30.0)
        self.assertAlmostEqual(node.std_processing_time, 0.0)
        var_findings = [b for b in vsm.bottlenecks if b.category == "HIGH_VARIABILITY_RISK"]
        self.assertEqual(len(var_findings), 0)

    def test_23_multiple_product_families_with_different_process_routes(self) -> None:
        """5. Multiple product families: Detects divergent routes and isolates routes per family."""
        df = pd.DataFrame({
            "case_id": ["S1", "S1", "B1", "B1"],
            "product_family": ["Shafts", "Shafts", "Brackets", "Brackets"],
            "activity": ["Turning", "Grinding", "Laser Cut", "Powder Coat"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:40", "2026-01-01 08:00", "2026-01-01 08:30"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:10", "2026-01-01 08:20", "2026-01-01 09:00"],
            "duration_minutes": [30.0, 30.0, 20.0, 30.0],
            "value_classification": ["VA"] * 4,
        })

        routes = self.generator.discover_product_family_routes(df)
        self.assertIn("Shafts", routes)
        self.assertIn("Brackets", routes)
        self.assertEqual(routes["Shafts"], ["Turning", "Grinding"])
        self.assertEqual(routes["Brackets"], ["Laser Cut", "Powder Coat"])

        is_div, r_type = self.generator.check_routing_divergence(routes)
        self.assertTrue(is_div)
        self.assertEqual(r_type, "DIVERGENT_MULTI_FAMILY_ROUTING")

        # Isolated family VSM
        vsm_shaft = self.generator.generate_current_state_vsm(df, product_family_filter="Shafts")
        self.assertEqual([n.activity for n in vsm_shaft.nodes], ["Turning", "Grinding"])
        self.assertFalse(vsm_shaft.metadata["has_divergent_routes"])

    def test_24_overlapping_operations_interval_union(self) -> None:
        """6. Overlapping operations: Active processing calculated via 1D interval union, strictly < sum."""
        df = pd.DataFrame({
            "case_id": ["ORD-P1", "ORD-P1"],
            "activity": ["Subassembly A", "Subassembly B"],
            "start_time": ["2026-01-01 08:00:00", "2026-01-01 08:20:00"],
            "end_time": ["2026-01-01 08:50:00", "2026-01-01 09:10:00"],
            "duration_minutes": [50.0, 50.0],  # Arithmetic sum = 100m
            "value_classification": ["VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        # Elapsed lead time: 08:00 to 09:10 = 70 min
        self.assertAlmostEqual(vsm.timeline.total_lead_time_minutes, 70.0)
        # Interval union active processing: [08:00, 08:50] U [08:20, 09:10] = 70 min
        self.assertAlmostEqual(vsm.timeline.total_active_processing_minutes, 70.0)
        # Arithmetic sum is 100 min
        sum_ops = sum(n.total_processing_time for n in vsm.nodes)
        self.assertAlmostEqual(sum_ops, 100.0)
        self.assertLess(vsm.timeline.total_active_processing_minutes, sum_ops)

    def test_25_genuine_waiting_gaps_between_processes(self) -> None:
        """7. Genuine waiting gaps: Inter-process queues accurately computed and match timeline."""
        df = pd.DataFrame({
            "case_id": ["ORD-GAP", "ORD-GAP", "ORD-GAP"],
            "activity": ["Operation 1", "Operation 2", "Operation 3"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:45", "2026-01-01 09:40"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:20", "2026-01-01 10:10"],
            "duration_minutes": [30.0, 35.0, 30.0],  # Active sum = 95m
            "value_classification": ["VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        # Queue 1: 08:30 to 08:45 = 15m
        # Queue 2: 09:20 to 09:40 = 20m
        self.assertEqual(len(vsm.transitions), 2)
        self.assertAlmostEqual(vsm.transitions[0].mean_waiting_time_minutes, 15.0)
        self.assertAlmostEqual(vsm.transitions[0].mean_transition_gap_minutes, 15.0)
        self.assertEqual(vsm.transitions[0].inventory_status, "CALCULATED_GAP")
        self.assertAlmostEqual(vsm.transitions[1].mean_waiting_time_minutes, 20.0)
        self.assertAlmostEqual(vsm.transitions[1].mean_transition_gap_minutes, 20.0)
        self.assertEqual(vsm.transitions[1].inventory_status, "CALCULATED_GAP")

        # Total lead time: 08:00 to 10:10 = 130m
        # Active processing = 95m, Waiting time = 35m (15 + 20)
        self.assertAlmostEqual(vsm.timeline.total_lead_time_minutes, 130.0)
        self.assertAlmostEqual(vsm.timeline.total_active_processing_minutes, 95.0)
        self.assertAlmostEqual(vsm.timeline.total_waiting_time_minutes, 35.0)

    def test_26_missing_start_end_timestamps_graceful_handling(self) -> None:
        """8. Missing timestamps: Handled gracefully without exceptions, marking buffers UNMEASURED_WIP."""
        df = pd.DataFrame({
            "case_id": ["ORD-N1", "ORD-N1"],
            "activity": ["Op A", "Op B"],
            "start_time": [None, None],
            "end_time": [None, None],
            "duration_minutes": [25.0, 30.0],
            "value_classification": ["VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        self.assertEqual(len(vsm.nodes), 2)
        self.assertIn(vsm.transitions[0].inventory_status, ["GAP_UNAVAILABLE", "UNMEASURED_WIP"])
        self.assertTrue(vsm.transitions[0].is_gap_unavailable)
        self.assertIsNone(vsm.transitions[0].mean_waiting_time_minutes)

    def test_27_unknown_classification_transparency(self) -> None:
        """9. UNKNOWN classification transparency: Unverified raw events retain UNKNOWN with guarded PCE."""
        df = pd.DataFrame({
            "case_id": ["ORD-RAW"] * 3,
            "activity": ["Material Issue", "CNC Machining", "Dispatch"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:30", "2026-01-01 09:30"],
            "end_time": ["2026-01-01 08:20", "2026-01-01 09:15", "2026-01-01 09:55"],
            "duration_minutes": [20.0, 45.0, 25.0],
            "value_classification": ["UNKNOWN", "UNKNOWN", "UNKNOWN"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        for node in vsm.nodes:
            self.assertEqual(node.dominant_classification, "UNKNOWN")
            self.assertEqual(node.unknown_time_minutes, node.total_processing_time)

        self.assertFalse(vsm.timeline.pce_eligible)
        self.assertIsNone(vsm.timeline.pce_pct)
        self.assertIn("UNKNOWN", vsm.timeline.pce_eligibility_reason)

    def test_28_pce_eligibility_guarded_consistency(self) -> None:
        """10. PCE eligibility: 100% verified order computes PCE; unverified order sets PCE to None."""
        # Verified order: VA = 40m, Total Lead Time = 80m -> PCE = 50%
        df_verified = pd.DataFrame({
            "case_id": ["O-V1", "O-V1"],
            "activity": ["Milling", "Inspection"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:40"],
            "end_time": ["2026-01-01 08:40", "2026-01-01 09:20"],
            "duration_minutes": [40.0, 40.0],
            "value_classification": ["VA", "NNVA"],
        })
        vsm_v = self.generator.generate_current_state_vsm(df_verified)
        self.assertTrue(vsm_v.timeline.pce_eligible)
        self.assertAlmostEqual(vsm_v.timeline.pce_pct, 50.0)

        # Unverified order
        df_unv = df_verified.copy()
        df_unv.loc[0, "value_classification"] = "UNKNOWN"
        vsm_u = self.generator.generate_current_state_vsm(df_unv)
        self.assertFalse(vsm_u.timeline.pce_eligible)
        self.assertIsNone(vsm_u.timeline.pce_pct)

    def test_29_confirmed_capacity_constraint_only_with_sufficient_evidence(self) -> None:
        """11. Confirmed capacity constraint: Produced ONLY when takt/capacity target is provided and exceeded."""
        df = pd.DataFrame({
            "case_id": ["O1", "O1"],
            "activity": ["Slow Milling", "Quick Wash"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:50"],
            "end_time": ["2026-01-01 08:50", "2026-01-01 09:00"],
            "duration_minutes": [50.0, 10.0],
            "value_classification": ["VA", "NNVA"],
        })

        # Without takt/capacity target -> 0 confirmed capacity constraints
        gen_no_takt = CurrentStateVSMGenerator()
        vsm_no_takt = gen_no_takt.generate_current_state_vsm(df)
        c_none = [b for b in vsm_no_takt.bottlenecks if b.evidence_level == BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT]
        self.assertEqual(len(c_none), 0)

        # With takt time = 35.0m -> exactly 1 confirmed constraint
        gen_takt = CurrentStateVSMGenerator(takt_time_minutes=35.0)
        vsm_takt = gen_takt.generate_current_state_vsm(df)
        c_takt = [b for b in vsm_takt.bottlenecks if b.evidence_level == BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT]
        self.assertEqual(len(c_takt), 1)
        self.assertEqual(c_takt[0].activity, "Slow Milling")
        self.assertEqual(c_takt[0].evidence_type, "CAPACITY_DEMAND_GAP")
        self.assertAlmostEqual(c_takt[0].observed_value, 50.0)
        self.assertAlmostEqual(c_takt[0].comparison_baseline, 35.0)

    def test_30_sample_cnc_production_verified_end_to_end(self) -> None:
        """12. Sample CNC end-to-end consistency: Verifies improved sample CNC dataset metrics and queues."""
        sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
        results = process_manufacturing_file(sample_path)
        self.assertTrue(results.ingestion.is_success)

        vsm = self.generator.generate_current_state_vsm(results.classified_events)

        # Operations: 7 steps
        self.assertEqual(len(vsm.nodes), 7)
        self.assertEqual(vsm.nodes[0].activity, "Material Issue")
        self.assertEqual(vsm.nodes[1].activity, "CNC Setup")
        self.assertEqual(vsm.nodes[2].activity, "CNC Machining")

        # Active processing = 180 min, Lead time = 250 min, Waiting = 70 min
        self.assertAlmostEqual(vsm.timeline.total_active_processing_minutes, 180.0)
        self.assertAlmostEqual(vsm.timeline.total_lead_time_minutes, 250.0)
        self.assertAlmostEqual(vsm.timeline.total_waiting_time_minutes, 70.0)

        # Verified classifications: CNC Machining is VA, others are NNVA
        machining_node = next(n for n in vsm.nodes if n.activity == "CNC Machining")
        self.assertEqual(machining_node.dominant_classification, "VA")
        self.assertAlmostEqual(machining_node.va_time_minutes, 45.0)

        # PCE: 45 / 250 = 18.0%
        self.assertTrue(vsm.timeline.pce_eligible)
        self.assertAlmostEqual(vsm.timeline.pce_pct, 18.0)

        # Primary pace-maker is CNC Machining (45m), zero false statistical outliers
        pacer = [b for b in vsm.bottlenecks if b.category == "CYCLE_TIME_PACER"]
        self.assertEqual(len(pacer), 1)
        self.assertEqual(pacer[0].activity, "CNC Machining")
        outliers = [b for b in vsm.bottlenecks if b.evidence_level == BottleneckEvidenceLevel.STATISTICAL_OUTLIER]
        self.assertEqual(len(outliers), 0)

    def test_remediation_b_elapsed_gap_terminology(self) -> None:
        """Verify Remediation B: elapsed gap terminology replaces measured queue assertions."""
        df = pd.DataFrame({
            "case_id": ["ORD-1", "ORD-1", "ORD-1"],
            "activity": ["Sawing", "Milling", "Inspection"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:30", "2026-01-01 10:00"],
            "end_time": ["2026-01-01 08:20", "2026-01-01 09:00", "2026-01-01 10:30"],
            "duration_minutes": [20.0, 30.0, 30.0],
            "value_classification": ["VA", "VA", "VA"],
        })
        vsm = self.generator.generate_current_state_vsm(df)

        # Transitions report CALCULATED_GAP
        self.assertEqual(len(vsm.transitions), 2)
        t1, t2 = vsm.transitions[0], vsm.transitions[1]
        self.assertEqual(t1.inventory_status, "CALCULATED_GAP")
        self.assertEqual(t2.inventory_status, "CALCULATED_GAP")

        # Aliases match
        self.assertAlmostEqual(t1.mean_transition_gap_minutes, 10.0)
        self.assertAlmostEqual(t1.mean_waiting_time_minutes, 10.0)
        self.assertAlmostEqual(t2.mean_transition_gap_minutes, 60.0)
        self.assertAlmostEqual(t2.mean_waiting_time_minutes, 60.0)

        # Timeline exposes total_transition_gap_minutes
        self.assertAlmostEqual(vsm.timeline.total_transition_gap_minutes, 70.0)
        self.assertAlmostEqual(vsm.timeline.total_waiting_time_minutes, 70.0)

        # Bottlenecks: transition 2 gap (60m) is > 1.5 * stream_mean (35m) and > 5.0m
        gap_findings = [b for b in vsm.bottlenecks if b.category == "QUEUE_ACCUMULATION"]
        self.assertEqual(len(gap_findings), 1)
        finding = gap_findings[0]
        self.assertEqual(finding.metric_name, "Preceding Elapsed Transition Gap")
        self.assertEqual(finding.evidence_type, "ELAPSED_TRANSITION_GAP")
        self.assertIn("Unattributed elapsed time between", finding.reason)
        self.assertNotIn("Material waiting between", finding.reason)
        self.assertIn("Calculated inter-event elapsed gap", finding.interpretation_limitation)


if __name__ == "__main__":
    unittest.main()
