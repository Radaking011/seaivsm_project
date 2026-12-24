"""Unit tests for the Manufacturing Data Ingestion and Validation Layer."""

import io
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

# Ensure project root is in sys.path
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from src.ingestion import (
    DEFAULT_COLUMN_ALIASES,
    DataIngestionEngine,
    IngestionResult,
    ValidationReport,
    ValidationSeverity,
    process_manufacturing_file,
)


class TestDataIngestionEngine(unittest.TestCase):
    """Unit test suite for DataIngestionEngine and ValidationReport."""

    def setUp(self) -> None:
        self.engine = DataIngestionEngine(
            plant_timezone="Asia/Kolkata",
            duration_tolerance_minutes=1.0,
            default_product_family="Carbide Drill",
        )

    def test_01_read_csv_file(self) -> None:
        """Test reading CSV content from a file path and buffer."""
        csv_data = "case_id,activity,start_time,end_time\nORD-01,Setup,2026-01-01 08:00,2026-01-01 08:30\n"
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as tf:
            tf.write(csv_data)
            tf_path = Path(tf.name)

        try:
            df = self.engine.read_file(tf_path)
            self.assertEqual(len(df), 1)
            self.assertEqual(list(df.columns), ["case_id", "activity", "start_time", "end_time"])
        finally:
            tf_path.unlink(missing_ok=True)

        # Buffer read
        buffer = io.StringIO(csv_data)
        df_buf = self.engine.read_file(buffer)
        self.assertEqual(len(df_buf), 1)

    def test_02_read_excel_file(self) -> None:
        """Test reading Excel (.xlsx) file into a DataFrame."""
        df_in = pd.DataFrame({
            "order_no": ["ORD-X1", "ORD-X1"],
            "operation": ["Setup", "Machining"],
            "start": ["2026-01-01 08:00:00", "2026-01-01 08:30:00"],
            "finish": ["2026-01-01 08:30:00", "2026-01-01 09:15:00"],
        })
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tf:
            tf_path = Path(tf.name)

        try:
            df_in.to_excel(tf_path, index=False)
            df_read = self.engine.read_file(tf_path)
            self.assertEqual(len(df_read), 2)
            self.assertIn("order_no", df_read.columns)
            self.assertIn("operation", df_read.columns)
        finally:
            tf_path.unlink(missing_ok=True)

    def test_03_column_mapping_auto_detection(self) -> None:
        """Test auto-detection of canonical fields from diverse manufacturing header aliases."""
        headers = ["PO_Number", "Op_Name", "Start_Timestamp", "Finish_Time", "Cycle_Time_Min", "CNC_ID", "Worker_ID", "Batch_Size", "Rework_Flag"]
        mapping = self.engine.resolve_column_mapping(headers)

        self.assertEqual(mapping.get("case_id"), "PO_Number")
        self.assertEqual(mapping.get("activity"), "Op_Name")
        self.assertEqual(mapping.get("start_time"), "Start_Timestamp")
        self.assertEqual(mapping.get("end_time"), "Finish_Time")
        self.assertEqual(mapping.get("duration_minutes"), "Cycle_Time_Min")
        self.assertEqual(mapping.get("machine_id"), "CNC_ID")
        self.assertEqual(mapping.get("operator_id"), "Worker_ID")
        self.assertEqual(mapping.get("quantity"), "Batch_Size")
        self.assertEqual(mapping.get("is_rework"), "Rework_Flag")

    def test_04_custom_column_mapping(self) -> None:
        """Test explicit custom column mapping takes precedence over default aliases."""
        headers = ["custom_lot_code", "task_name", "t_start", "t_end"]
        custom_map = {
            "case_id": "custom_lot_code",
            "start_time": "t_start",
            "end_time": "t_end",
        }
        mapping = self.engine.resolve_column_mapping(headers, user_mapping=custom_map)
        self.assertEqual(mapping.get("case_id"), "custom_lot_code")
        self.assertEqual(mapping.get("start_time"), "t_start")
        self.assertEqual(mapping.get("end_time"), "t_end")
        self.assertEqual(mapping.get("activity"), "task_name")

    def test_05_missing_case_id_rejected(self) -> None:
        """Test row with missing, null, or blank order identifier is rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001", "", None, "ORD-002"],
            "activity": ["Setup", "Machining", "Drilling", "Packing"],
            "start_time": ["2026-01-01 08:00"] * 4,
            "end_time": ["2026-01-01 08:30"] * 4,
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.total_records, 4)
        self.assertEqual(res.report.accepted_count, 2)
        self.assertEqual(res.report.rejected_count, 2)
        self.assertEqual(len(res.valid_events), 2)
        self.assertEqual(len(res.rejected_events), 2)

        rejections = [r for r in res.report.records if r.severity == ValidationSeverity.REJECTED]
        self.assertTrue(any(r.issue_type == "MISSING_ORDER_ID" for r in rejections))

    def test_06_missing_activity_rejected(self) -> None:
        """Test row with missing or blank activity name is rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001", "ORD-001"],
            "activity": ["Setup", "   "],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:30"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:00"],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 1)
        self.assertEqual(res.report.rejected_count, 1)
        self.assertEqual(res.valid_events.iloc[0]["activity"], "Setup")

    def test_07_end_before_start_rejected(self) -> None:
        """Test row where end_time precedes start_time is rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["CNC Machining"],
            "start_time": ["2026-01-01 09:00"],
            "end_time": ["2026-01-01 08:30"],  # 30 min before start!
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 0)
        self.assertEqual(res.report.rejected_count, 1)
        rejection = res.report.records[0]
        self.assertEqual(rejection.issue_type, "END_BEFORE_START")

    def test_08_negative_duration_rejected(self) -> None:
        """Test row with negative duration is rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["CNC Setup"],
            "start_time": ["2026-01-01 08:00"],
            "end_time": ["2026-01-01 08:30"],
            "duration": [-15.0],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.rejected_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "NEGATIVE_DURATION")

    def test_09_derive_end_time_from_duration(self) -> None:
        """Test missing end_time is derived from start_time + duration with warning."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["Inspection"],
            "start_time": ["2026-01-01 08:00:00"],
            "end_time": [None],
            "duration": [45.0],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 1)
        self.assertEqual(res.report.warning_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "DERIVED_END_TIME")

        row = res.valid_events.iloc[0]
        self.assertEqual(row["duration_minutes"], 45.0)
        # 08:00 + 45 min = 08:45
        self.assertEqual(row["end_time"], pd.Timestamp("2026-01-01 08:45:00+05:30"))

    def test_10_derive_start_time_from_duration(self) -> None:
        """Test missing start_time is derived from end_time - duration with warning."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["Deburring"],
            "start_time": [None],
            "end_time": ["2026-01-01 10:00:00"],
            "duration": [30.0],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 1)
        self.assertEqual(res.report.warning_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "DERIVED_START_TIME")

        row = res.valid_events.iloc[0]
        self.assertEqual(row["start_time"], pd.Timestamp("2026-01-01 09:30:00+05:30"))

    def test_11_duration_discrepancy_warning(self) -> None:
        """Test duration discrepancy beyond tolerance records warning and reconciles interval."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["CNC Machining"],
            "start_time": ["2026-01-01 08:00:00"],
            "end_time": ["2026-01-01 08:30:00"],  # Interval is 30.0 min
            "duration": [45.0],  # Discrepancy is 15.0 min (> tolerance of 1.0)
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 1)
        self.assertEqual(res.report.warning_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "DURATION_DISCREPANCY")
        # Ingestion reconciles to the true timestamp interval (30.0)
        self.assertEqual(res.valid_events.iloc[0]["duration_minutes"], 30.0)

    def test_12_insufficient_timing_rejected(self) -> None:
        """Test row with missing timestamps and missing duration is rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001"],
            "activity": ["CNC Machining"],
            "start_time": [None],
            "end_time": [None],
            "duration": [None],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.rejected_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "INSUFFICIENT_TIMING_DATA")

    def test_13_duplicate_records_detected(self) -> None:
        """Test identical duplicate events for same order, activity, and timestamp are rejected."""
        df = pd.DataFrame({
            "case_id": ["ORD-001", "ORD-001"],
            "activity": ["CNC Machining", "CNC Machining"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:00"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 08:30"],
        })
        res = self.engine.validate_and_clean(df)
        self.assertEqual(res.report.accepted_count, 1)
        self.assertEqual(res.report.rejected_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "DUPLICATE_RECORD")

    def test_14_event_id_auto_sequencing(self) -> None:
        """Test that event_id is auto-sequenced (1..N) per order when missing from source."""
        df = pd.DataFrame({
            "case_id": ["ORD-02", "ORD-01", "ORD-01", "ORD-02"],
            "activity": ["Packing", "Setup", "Machining", "Dispatch"],
            "start_time": [
                "2026-01-01 10:00",
                "2026-01-01 08:00",
                "2026-01-01 08:45",
                "2026-01-01 11:00",
            ],
            "end_time": [
                "2026-01-01 10:30",
                "2026-01-01 08:30",
                "2026-01-01 09:30",
                "2026-01-01 11:30",
            ],
        })
        res = self.engine.validate_and_clean(df)
        valid = res.valid_events

        # ORD-01 events must be seq 1 and 2
        ord1_events = valid[valid["case_id"] == "ORD-01"]
        self.assertEqual(list(ord1_events["event_id"]), [1, 2])
        self.assertEqual(list(ord1_events["activity"]), ["Setup", "Machining"])

        # ORD-02 events must be seq 1 and 2
        ord2_events = valid[valid["case_id"] == "ORD-02"]
        self.assertEqual(list(ord2_events["event_id"]), [1, 2])
        self.assertEqual(list(ord2_events["activity"]), ["Packing", "Dispatch"])

    def test_15_optional_fields_normalization(self) -> None:
        """Test normalization of rework flag, quantity, product family, machine, and operator."""
        df = pd.DataFrame({
            "case_id": ["ORD-001", "ORD-002"],
            "activity": ["Rework Machining", "CNC Setup"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 09:00"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:30"],
            "rework": ["YES", "0"],
            "product": ["Special Carbide", None],
            "machine": ["CNC-01", "   "],
            "operator": [None, "OP-05"],
            "quantity": [50, -5],  # -5 should trigger negative quantity warning
        })
        res = self.engine.validate_and_clean(df)
        valid = res.valid_events

        # Row 0
        r0 = valid.iloc[0]
        self.assertTrue(r0["is_rework"])
        self.assertEqual(r0["product_family"], "Special Carbide")
        self.assertEqual(r0["machine_id"], "CNC-01")
        self.assertIsNone(r0["operator_id"])
        self.assertEqual(r0["quantity"], 50.0)

        # Row 1
        r1 = valid.iloc[1]
        self.assertFalse(r1["is_rework"])
        self.assertEqual(r1["product_family"], "Carbide Drill")  # Default fallback
        self.assertIsNone(r1["machine_id"])
        self.assertEqual(r1["operator_id"], "OP-05")
        self.assertTrue(pd.isna(r1["quantity"]))  # Negative quantity clipped to NaN
        self.assertTrue(any(r.issue_type == "NEGATIVE_QUANTITY" for r in res.report.records))

    def test_16_validation_report_metrics_and_summary(self) -> None:
        """Test ValidationReport summary and dictionary serialization."""
        report = ValidationReport(total_records=3, accepted_count=2, warning_count=1, rejected_count=1)
        report.add_warning(0, "duration", "DERIVED_END_TIME", "Derived end time")
        report.add_rejection(1, "end_time", "END_BEFORE_START", "End before start")

        self.assertFalse(report.is_valid)
        report_dict = report.to_dict()
        self.assertEqual(report_dict["total_records"], 3)
        self.assertEqual(report_dict["accepted_count"], 2)
        self.assertEqual(report_dict["rejected_count"], 2)  # 1 initial + 1 added

        summary_txt = report.summary()
        self.assertIn("DATA INGESTION VALIDATION REPORT", summary_txt)
        self.assertIn("REJECTIONS:", summary_txt)
        self.assertIn("WARNINGS:", summary_txt)

    def test_17_integration_with_classification_and_vsm_kpis(self) -> None:
        """Test end-to-end process_manufacturing_file integration."""
        csv_data = """order_id,operation,start_time,end_time,product,machine,is_rework
ORD-101,Material Issue,2026-01-01 08:00:00,2026-01-01 08:20:00,Carbide Drill,STORE,False
ORD-101,CNC Setup,2026-01-01 08:20:00,2026-01-01 08:40:00,Carbide Drill,CNC-01,False
ORD-101,CNC Machining,2026-01-01 08:40:00,2026-01-01 09:20:00,Carbide Drill,CNC-01,False
ORD-101,Quality Inspection,2026-01-01 09:20:00,2026-01-01 09:40:00,Carbide Drill,,False
ORD-101,Packing,2026-01-01 09:40:00,2026-01-01 10:00:00,Carbide Drill,,False
"""
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as tf:
            tf.write(csv_data)
            tf_path = Path(tf.name)

        try:
            results = process_manufacturing_file(tf_path)
            self.assertTrue(results.ingestion.is_success)
            self.assertEqual(len(results.classified_events), 5)
            self.assertIn("value_classification", results.classified_events.columns)
            self.assertIn("rule_id", results.classified_events.columns)

            # Check VSM KPIs
            self.assertEqual(len(results.order_kpis), 1)
            order_row = results.order_kpis.iloc[0]
            # 08:00 to 10:00 = 120 minutes lead time
            self.assertAlmostEqual(order_row["lead_time_minutes"], 120.0)
            self.assertAlmostEqual(order_row["total_processing_minutes"], 120.0)

            # Check plant summary
            self.assertIsInstance(results.plant_summary, dict)
            self.assertIn("mean_lead_time_minutes", results.plant_summary)
            self.assertEqual(len(results.plant_summary_df), 1)

            # Check activity statistics
            self.assertGreaterEqual(len(results.activity_statistics), 4)

            # Check summary text output
            summary_txt = results.summary_text()
            self.assertIn("PLANT VSM KPI SUMMARY", summary_txt)
            self.assertIn("VALUE CLASSIFICATION BREAKDOWN", summary_txt)
        finally:
            tf_path.unlink(missing_ok=True)

    def test_18_empty_or_unmappable_file(self) -> None:
        """Test unmappable file produces rejection with MAPPING_FAILURE."""
        df = pd.DataFrame({"col_a": [1, 2], "col_b": [3, 4]})
        res = self.engine.validate_and_clean(df)
        self.assertFalse(res.is_success)
        self.assertEqual(res.report.rejected_count, 1)
        self.assertEqual(res.report.records[0].issue_type, "MAPPING_FAILURE")


if __name__ == "__main__":
    unittest.main()
