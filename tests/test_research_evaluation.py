"""Comprehensive Unit Tests for Research Evaluation and Experimental Validation Framework.

Covers all 18 Phase 5.1 requirements:
1. Parallel reference arithmetic reconciliation.
2. Ground-truth provenance categorization.
3. Empty annotation templates for domain experts.
4. Synthetic reference labels tagged PENDING_EXPERT_REVIEW.
5. Four-class support reporting (including 0 support).
6. UNKNOWN reference labels treated as valid domain reviews.
7. UNKNOWN predictions treated as unclassified fallbacks.
8. Missing reference labels excluded and counted.
9. Missing predictions handled gracefully.
10. Ingestion reference independence via hand-verified expectations.
11. Missing start-time sensitivity (algebraically EXACT).
12. Missing end-time sensitivity (algebraically EXACT).
13. Both timestamps missing sensitivity (ASSUMED derivation, PCE ineligible).
14. Unrecoverable timing sensitivity (UNAVAILABLE derivation, rejected).
15. Independent KPI calculations without calling production modules.
16. Multiple-order reference calculations.
17. Incomplete-order PCE eligibility safeguards.
18. Research export provenance tagging across Excel and CSV artifacts.
"""

from __future__ import annotations

import io
import json
import math
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from src.research_evaluation import (
    ClassificationEvaluationMetrics,
    DataProvenanceType,
    IndependentKPIReferenceResult,
    IngestionEvaluationMetrics,
    KPIEvaluationMetrics,
    MissingTimestampSensitivityCase,
    SYNTHETIC_INGESTION_TEST_EXPECTATIONS,
    calculate_independent_kpi_reference,
    evaluate_current_state_vsm,
    evaluate_ingestion_accuracy,
    evaluate_kpi_accuracy,
    evaluate_missing_timestamp_sensitivity,
    evaluate_value_classification,
    export_research_evaluation_excel,
    run_complete_research_benchmark,
    run_sensitivity_suite,
)
from src.vsm_generator import CurrentStateVSMGenerator


class TestResearchEvaluationFramework(unittest.TestCase):
    """Test suite covering the 18 specific Phase 5.1 validation requirements."""

    def setUp(self) -> None:
        self.research_dir = Path(__file__).resolve().parent.parent / "data" / "research"

    def test_01_parallel_reference_arithmetic(self) -> None:
        """1. Verify parallel operations arithmetic reconciliation: 1D interval union vs blind sum."""
        par_file = self.research_dir / "03_parallel_overlapping_operations.csv"
        ref_file = self.research_dir / "ground_truth_reference.json"

        df_par = pd.read_csv(par_file)
        with open(ref_file, "r", encoding="utf-8") as f:
            ref_data = json.load(f)["03_parallel_overlapping_operations"]["expected_metrics"]

        # 1. Independent standalone KPI calculation
        indep_results = calculate_independent_kpi_reference(df_par)
        order_res = list(indep_results.values())[0]

        # Wall-clock lead time = 240.0 min (08:00 to 12:00)
        self.assertAlmostEqual(order_res.lead_time_minutes, 240.0, places=2)
        # Active processing = 180.0 min (1D interval union)
        self.assertAlmostEqual(order_res.active_processing_minutes, 180.0, places=2)
        # Blind duration sum = 225.0 min (15 + 60 + 60 + 40 + 30 + 20)
        self.assertAlmostEqual(order_res.blind_sum_processing_minutes, 225.0, places=2)
        # Overlap duration = 45.0 min (225.0 - 180.0)
        self.assertAlmostEqual(order_res.overlap_duration_minutes, 45.0, places=2)
        # Total waiting time = 60.0 min (240.0 - 180.0)
        self.assertAlmostEqual(order_res.waiting_time_minutes, 60.0, places=2)

        # 2. Arithmetic equality: active + waiting == lead time
        self.assertAlmostEqual(order_res.active_processing_minutes + order_res.waiting_time_minutes, order_res.lead_time_minutes, places=2)
        # 3. Ground truth JSON matching
        self.assertEqual(ref_data["lead_time_minutes"], 240.0)
        self.assertEqual(ref_data["active_processing_minutes"], 180.0)
        self.assertEqual(ref_data["blind_sum_processing_minutes"], 225.0)
        self.assertEqual(ref_data["waiting_time_minutes"], 60.0)
        self.assertEqual(ref_data["overlap_duration_minutes"], 45.0)
        self.assertEqual(ref_data["cluster_interval_union_minutes"], 75.0)
        self.assertEqual(ref_data["cluster_blind_sum_minutes"], 120.0)

    def test_02_ground_truth_provenance(self) -> None:
        """2. Verify explicit scientific provenance categorization tags and metadata."""
        self.assertEqual(DataProvenanceType.SYNTHETIC_BENCHMARK.value, "SYNTHETIC BENCHMARK")
        self.assertEqual(DataProvenanceType.SYNTHETIC_REFERENCE_LABELS.value, "SYNTHETIC REFERENCE LABELS")
        self.assertEqual(DataProvenanceType.EXPERT_REVIEW_PENDING.value, "EXPERT REVIEW PENDING")
        self.assertEqual(DataProvenanceType.INDEPENDENTLY_EXPERT_ANNOTATED.value, "INDEPENDENTLY EXPERT-ANNOTATED")
        self.assertEqual(DataProvenanceType.REAL_INDUSTRIAL_DATA.value, "REAL INDUSTRIAL DATA")
        self.assertEqual(DataProvenanceType.UNVERIFIED_DATA.value, "UNVERIFIED DATA")

        # Ground truth JSON check
        ref_file = self.research_dir / "ground_truth_reference.json"
        with open(ref_file, "r", encoding="utf-8") as f:
            gt_data = json.load(f)
        for scen_id, scen_info in gt_data.items():
            self.assertIn("provenance", scen_info)
            self.assertIn("SYNTHETIC", scen_info["provenance"])

    def test_03_empty_annotation_template(self) -> None:
        """3. Verify external expert template is unpopulated, clean, and unpolluted by model predictions."""
        tmpl_file = self.research_dir / "expert_annotation_template.csv"
        self.assertTrue(tmpl_file.is_file())

        with open(tmpl_file, "r", encoding="utf-8") as f:
            lines = [l.strip() for l in f.readlines() if l.strip()]

        # Ensure header and comments are present
        self.assertTrue(any(l.startswith("#") for l in lines))
        header_line = [l for l in lines if not l.startswith("#")][0]
        self.assertIn("activity", header_line)
        self.assertIn("expected_classification", header_line)

        # Read with pandas skipping comment lines
        df_tmpl = pd.read_csv(tmpl_file, comment="#")
        # Template should have 0 populated data rows or purely blank fields
        non_empty_activities = df_tmpl["activity"].dropna() if "activity" in df_tmpl.columns else []
        self.assertEqual(len(non_empty_activities), 0, "Expert template must be blank for human domain reviewers.")

    def test_04_synthetic_reference_labels(self) -> None:
        """4. Verify synthetic reference labels are tagged PENDING_EXPERT_REVIEW and cover 4 classes."""
        syn_file = self.research_dir / "synthetic_reference_labels.csv"
        self.assertTrue(syn_file.is_file())

        df_syn = pd.read_csv(syn_file)
        self.assertGreater(len(df_syn), 0)
        self.assertIn("provenance", df_syn.columns)
        self.assertIn("review_status", df_syn.columns)

        # All rows must be tagged as synthetic reference labels pending review
        for p in df_syn["provenance"]:
            self.assertEqual(p, "SYNTHETIC_REFERENCE_LABELS")
        for r in df_syn["review_status"]:
            self.assertEqual(r, "PENDING_EXPERT_REVIEW")

        # Verify all 4 classes are represented
        classes_present = set(df_syn["expected_classification"].unique())
        self.assertIn("VA", classes_present)
        self.assertIn("NNVA", classes_present)
        self.assertIn("NVA", classes_present)
        self.assertIn("UNKNOWN", classes_present)

    def test_05_four_class_support_reporting(self) -> None:
        """5. Verify per_class_support contains all 4 classes even when support is 0."""
        # Dataset without NVA or UNKNOWN in ground truth
        preds = ["VA", "VA", "NNVA"]
        ground = ["VA", "VA", "NNVA"]

        metrics = evaluate_value_classification(preds, ground)
        for c in ["VA", "NNVA", "NVA", "UNKNOWN"]:
            self.assertIn(c, metrics.per_class_support)
            self.assertIn(c, metrics.per_class_precision)
            self.assertIn(c, metrics.per_class_recall)
            self.assertIn(c, metrics.per_class_f1)

        self.assertEqual(metrics.per_class_support["NVA"], 0)
        self.assertEqual(metrics.per_class_support["UNKNOWN"], 0)
        self.assertEqual(metrics.per_class_precision["NVA"], 0.0)
        self.assertEqual(metrics.per_class_recall["UNKNOWN"], 0.0)

    def test_06_unknown_reference_labels(self) -> None:
        """6. Verify UNKNOWN in reference labels is evaluated as valid True Positive when correctly matched."""
        preds = ["UNKNOWN", "VA"]
        ground = ["UNKNOWN", "VA"]

        metrics = evaluate_value_classification(preds, ground)
        self.assertEqual(metrics.reference_unknown_count, 1)
        self.assertEqual(metrics.confusion_matrix.loc["UNKNOWN", "UNKNOWN"], 1)
        self.assertEqual(metrics.per_class_precision["UNKNOWN"], 1.0)
        self.assertEqual(metrics.per_class_recall["UNKNOWN"], 1.0)
        self.assertEqual(metrics.accuracy, 1.0)

    def test_07_unknown_predictions(self) -> None:
        """7. Verify UNKNOWN prediction against VA ground truth is penalized and unclassified is tracked."""
        preds = ["UNKNOWN"]
        ground = ["VA"]

        metrics = evaluate_value_classification(preds, ground)
        self.assertEqual(metrics.unclassified_prediction_count, 1)
        self.assertEqual(metrics.accuracy, 0.0)
        self.assertEqual(metrics.confusion_matrix.loc["VA", "UNKNOWN"], 1)
        self.assertEqual(metrics.per_class_recall["VA"], 0.0)

    def test_08_missing_reference_labels(self) -> None:
        """8. Verify missing reference labels (NaN/blank) are excluded from confusion matrix & counted."""
        preds = ["VA", "NNVA", "VA"]
        ground = ["VA", None, np.nan]

        metrics = evaluate_value_classification(preds, ground)
        self.assertEqual(metrics.missing_reference_count, 2)
        self.assertEqual(metrics.total_evaluated, 1)
        self.assertEqual(metrics.accuracy, 1.0)
        self.assertEqual(metrics.confusion_matrix.values.sum(), 1)

    def test_09_missing_predictions(self) -> None:
        """9. Verify missing predictions are handled defensively as unclassified without runtime crash."""
        preds = [None, "", np.nan]
        ground = ["VA", "NNVA", "NVA"]

        metrics = evaluate_value_classification(preds, ground)
        self.assertEqual(metrics.missing_prediction_count, 3)
        self.assertEqual(metrics.unclassified_prediction_count, 3)
        self.assertEqual(metrics.accuracy, 0.0)
        self.assertEqual(metrics.coverage_rate_pct, 0.0)

    def test_10_ingestion_reference_independence(self) -> None:
        """10. Verify ingestion evaluation uses hand-verified SYNTHETIC_INGESTION_TEST_EXPECTATIONS."""
        noisy_file = self.research_dir / "05_noisy_inconsistent_records.csv"
        metrics = evaluate_ingestion_accuracy(noisy_file)

        self.assertEqual(metrics.total_records, 7)
        self.assertEqual(metrics.correctly_accepted, 3)
        self.assertEqual(metrics.correctly_rejected, 4)
        self.assertEqual(metrics.validation_accuracy_pct, 100.0)
        self.assertEqual(metrics.validation_error_rate_pct, 0.0)
        self.assertEqual(len(SYNTHETIC_INGESTION_TEST_EXPECTATIONS), 7)

    def test_11_missing_start_time_sensitivity(self) -> None:
        """11. Verify missing start time with known end & duration yields EXACT derivation and PCE eligible."""
        cases = evaluate_missing_timestamp_sensitivity()
        case1 = next(c for c in cases if c.scenario_id == "CASE_1_MISSING_START")

        self.assertTrue(case1.accepted_by_ingestion)
        self.assertEqual(case1.derivation_quality, "EXACT")
        self.assertTrue(case1.lead_time_measurable)
        self.assertTrue(case1.waiting_time_measurable)
        self.assertTrue(case1.pce_eligible)
        self.assertIsNotNone(case1.lead_time_minutes)

    def test_12_missing_end_time_sensitivity(self) -> None:
        """12. Verify missing end time with known start & duration yields EXACT derivation and PCE eligible."""
        cases = evaluate_missing_timestamp_sensitivity()
        case2 = next(c for c in cases if c.scenario_id == "CASE_2_MISSING_END")

        self.assertTrue(case2.accepted_by_ingestion)
        self.assertEqual(case2.derivation_quality, "EXACT")
        self.assertTrue(case2.lead_time_measurable)
        self.assertTrue(case2.waiting_time_measurable)
        self.assertTrue(case2.pce_eligible)
        self.assertIsNotNone(case2.lead_time_minutes)

    def test_13_both_timestamps_missing_sensitivity(self) -> None:
        """13. Verify missing both timestamps with known duration yields ASSUMED derivation and PCE ineligible."""
        cases = evaluate_missing_timestamp_sensitivity()
        case3 = next(c for c in cases if c.scenario_id == "CASE_3_BOTH_TIMESTAMPS_MISSING_KNOWN_DURATION")

        self.assertFalse(case3.accepted_by_ingestion)
        self.assertEqual(case3.derivation_quality, "ASSUMED")
        self.assertFalse(case3.lead_time_measurable)
        self.assertFalse(case3.waiting_time_measurable)
        self.assertFalse(case3.pce_eligible)
        self.assertIsNone(case3.lead_time_minutes)
        self.assertIsNone(case3.pce_pct)

    def test_14_unrecoverable_timing_sensitivity(self) -> None:
        """14. Verify missing both timestamps and no duration yields UNAVAILABLE derivation & rejection."""
        cases = evaluate_missing_timestamp_sensitivity()
        case4 = next(c for c in cases if c.scenario_id == "CASE_4_UNRECOVERABLE_TIMING")

        self.assertFalse(case4.accepted_by_ingestion)
        self.assertEqual(case4.derivation_quality, "UNAVAILABLE")
        self.assertFalse(case4.lead_time_measurable)
        self.assertFalse(case4.pce_eligible)

    def test_15_independent_kpi_calculations(self) -> None:
        """15. Verify standalone independent reference KPI engine on sequential and parallel benchmarks."""
        seq_file = self.research_dir / "01_sequential_manufacturing.csv"
        df_seq = pd.read_csv(seq_file)
        res_seq = calculate_independent_kpi_reference(df_seq)
        seq_kpi = list(res_seq.values())[0]

        self.assertAlmostEqual(seq_kpi.lead_time_minutes, 230.0, places=2)
        self.assertAlmostEqual(seq_kpi.active_processing_minutes, 155.0, places=2)
        self.assertAlmostEqual(seq_kpi.waiting_time_minutes, 75.0, places=2)
        self.assertAlmostEqual(seq_kpi.va_minutes, 75.0, places=2)
        self.assertAlmostEqual(seq_kpi.nnva_minutes, 80.0, places=2)
        self.assertAlmostEqual(seq_kpi.pce_pct, 32.61, places=1)
        self.assertTrue(seq_kpi.pce_eligible)
        self.assertFalse(seq_kpi.has_overlapping_operations)

    def test_16_multiple_order_reference_calculations(self) -> None:
        """16. Verify independent reference calculation handles multiple distinct orders."""
        multi_df = pd.DataFrame([
            {"case_id": "ORD-01", "activity": "Milling", "start_time": "2026-02-10 08:00:00", "end_time": "2026-02-10 09:00:00", "duration_minutes": 60.0, "value_classification": "VA"},
            {"case_id": "ORD-02", "activity": "Deburring", "start_time": "2026-02-10 08:30:00", "end_time": "2026-02-10 09:00:00", "duration_minutes": 30.0, "value_classification": "NNVA"},
        ])
        results = calculate_independent_kpi_reference(multi_df)

        self.assertEqual(len(results), 2)
        self.assertIn("ORD-01", results)
        self.assertIn("ORD-02", results)
        self.assertAlmostEqual(results["ORD-01"].active_processing_minutes, 60.0)
        self.assertAlmostEqual(results["ORD-02"].active_processing_minutes, 30.0)

    def test_17_incomplete_order_pce_eligibility(self) -> None:
        """17. Verify incomplete order boundaries disable PCE calculation."""
        cases = evaluate_missing_timestamp_sensitivity()
        case5 = next(c for c in cases if c.scenario_id == "CASE_5_INCOMPLETE_ORDER_BOUNDARIES")

        self.assertFalse(case5.lead_time_measurable)
        self.assertFalse(case5.pce_eligible)
        self.assertIsNone(case5.lead_time_minutes)
        self.assertIsNone(case5.pce_pct)

    def test_18_research_export_provenance(self) -> None:
        """18. Verify research evaluation Excel export includes all sheets and provenance tags."""
        bundle = run_complete_research_benchmark(self.research_dir)
        excel_bytes = export_research_evaluation_excel(bundle)

        self.assertIsInstance(excel_bytes, bytes)
        self.assertGreater(len(excel_bytes), 0)

        excel_file = pd.ExcelFile(io.BytesIO(excel_bytes))
        expected_sheets = [
            "Benchmark Catalog Coverage",
            "Ingestion Evaluation",
            "Classification Confusion Matrix",
            "Classification Metrics",
            "KPI Error Analysis",
            "VSM Benchmark Evaluations",
            "Sensitivity Analysis",
            "Missing Timestamp Sensitivity",
            "Independent KPI References",
        ]
        for s in expected_sheets:
            self.assertIn(s, excel_file.sheet_names)

        # Check provenance is present in ingestion sheet
        ingest_df = pd.read_excel(excel_file, sheet_name="Ingestion Evaluation")
        self.assertIn("provenance", ingest_df.columns)
        self.assertEqual(ingest_df["provenance"].iloc[0], DataProvenanceType.SYNTHETIC_BENCHMARK.value)

    def test_19_complete_benchmark_catalog_coverage(self) -> None:
        """19. Verify complete 8-dataset catalog coverage (01 to 08) in research bundle."""
        bundle = run_complete_research_benchmark(self.research_dir)

        # 1. Catalog coverage contains 8 records
        self.assertEqual(len(bundle.benchmark_catalog_coverage), 8)
        dataset_ids = [rec["dataset_id"] for rec in bundle.benchmark_catalog_coverage]
        expected_ids = [f"DS-0{i}" for i in range(1, 9)]
        self.assertEqual(dataset_ids, expected_ids)

        for rec in bundle.benchmark_catalog_coverage:
            self.assertEqual(rec["status"], "EVALUATED")
            self.assertEqual(rec["provenance"], DataProvenanceType.SYNTHETIC_BENCHMARK.value)
            self.assertTrue(len(rec["evaluated_metrics"]) > 0)
            self.assertTrue(len(rec["unavailable_metrics_notes"]) > 0)

        # 2. VSM evaluations include 01, 02, 06, 07, 08
        scenario_ids = [v.scenario_id for v in bundle.vsm_evaluations]
        self.assertIn("01_sequential_manufacturing", scenario_ids)
        self.assertIn("02_multifamily_divergent_routes", scenario_ids)
        self.assertIn("06_small_sample_data", scenario_ids)
        self.assertIn("07_repeated_production_orders", scenario_ids)
        self.assertIn("08_known_bottleneck_scenario", scenario_ids)

        # 3. Dataset 06 handles unavailable canonical sequence explicitly
        vsm_06 = next(v for v in bundle.vsm_evaluations if v.scenario_id == "06_small_sample_data")
        self.assertIsNone(vsm_06.sequence_accuracy_pct)
        self.assertEqual(vsm_06.sequence_status, "UNAVAILABLE_PENDING_EXPERT_REVIEW")
        self.assertIn("Canonical sequence unavailable", vsm_06.notes)

        # 4. Dataset 07 detects multi-order and repeat operations
        vsm_07 = next(v for v in bundle.vsm_evaluations if v.scenario_id == "07_repeated_production_orders")
        self.assertEqual(vsm_07.expected_bottleneck, "Rough Turning")

        # 5. Dataset 08 flags Heavy CNC Milling
        vsm_08 = next(v for v in bundle.vsm_evaluations if v.scenario_id == "08_known_bottleneck_scenario")
        self.assertEqual(vsm_08.expected_bottleneck, "Heavy CNC Milling")
        self.assertEqual(vsm_08.observed_bottleneck, "Heavy CNC Milling")
        self.assertTrue(vsm_08.primary_bottleneck_matched)

    def test_20_small_sample_statistical_safeguards_in_benchmark(self) -> None:
        """20. Verify Dataset 06 exercises small-sample statistical safeguards (n=1 < 4)."""
        from src.statistical_analysis import calculate_activity_statistics
        df_06 = pd.read_csv(self.research_dir / "06_small_sample_data.csv")
        stats_06 = calculate_activity_statistics(df_06)

        # All 5 operations have n = 1
        self.assertEqual(len(stats_06), 5)
        for _, row in stats_06.iterrows():
            self.assertEqual(row["event_count"], 1)
            self.assertTrue(math.isnan(row["iqr_duration_minutes"]))
            self.assertTrue(math.isnan(row["outlier_count"]))
            self.assertEqual(row["sample_sufficiency_status"], "Insufficient observations (n < 4)")


if __name__ == "__main__":
    unittest.main()
