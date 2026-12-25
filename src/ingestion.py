"""Manufacturing Data Ingestion and Validation Layer for SE-AI-VSM.

Provides production-grade ingestion for manufacturing process data from CSV and Excel
files with flexible column mapping, robust validation, timestamp localization,
anomaly detection, and automated integration with Lean value classification and VSM KPI engines.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from src.column_intelligence import _DAY_MONTH, date_order
from src.config import REQUIRED_COLUMNS, PROJECT_ROOT
from src.statistical_analysis import calculate_activity_statistics
from src.value_classification import ValueClassificationEngine, DEFAULT_RULE_VERSION
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary

logger = logging.getLogger(__name__)

SINGLE_ORDER = "__single_order__"

_YEAR_FIRST = re.compile(r"^\d{4}([-/])\d\d\1\d\d(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?)?$")

# Standard configurable mapping aliases for manufacturing files
DEFAULT_COLUMN_ALIASES: dict[str, list[str]] = {
    "case_id": [
        "case_id", "order_id", "order_no", "order_number", "production_order",
        "po_number", "po_no", "work_order", "wo_id", "wo_number", "batch_id",
        "batch_no", "job_id", "job_number", "order",
    ],
    "activity": [
        "activity", "activity_name", "operation", "operation_name", "process",
        "process_name", "step", "step_name", "task", "task_name", "op_name",
    ],
    "start_time": [
        "start_time", "start", "started_at", "start_timestamp", "start_datetime",
        "start_date", "begin_time", "begin_timestamp", "start_ts",
    ],
    "end_time": [
        "end_time", "end", "ended_at", "end_timestamp", "end_datetime",
        "finish", "finish_time", "finished_at", "completion_time", "complete_time",
        "end_date", "stop", "stop_time", "end_ts", "complete_timestamp",
    ],
    "duration_minutes": [
        "duration_sec", "duration_secs", "duration_seconds", "duration_hours", "duration_hrs",
        "duration_minutes", "duration", "duration_min", "duration_mins",
        "cycle_time", "cycle_time_minutes", "cycle_time_min", "processing_time",
        "processing_time_min", "run_time", "elapsed_minutes", "elapsed_time",
    ],
    "product_family": [
        "product_family", "product_family_id", "product", "product_name",
        "part_family", "item_family", "family", "part_type", "product_type",
        "material_group",
    ],
    "machine_id": [
        "machine_id", "machine", "workstation", "work_center", "station",
        "resource", "resource_id", "equipment", "equipment_id", "cnc_id",
        "asset_id",
    ],
    "operator_id": [
        "operator_id", "operator", "operator_name", "worker", "worker_id",
        "employee_id", "emp_id", "technician", "technician_id", "user_id",
    ],
    "quantity": [
        "quantity", "qty", "batch_size", "order_qty", "lot_size", "units",
        "parts_produced", "production_quantity",
    ],
    "event_status": [
        "event_status", "status", "state", "operation_status",
    ],
    "is_rework": [
        "is_rework", "rework", "rework_flag", "is_scrap", "scrap", "is_repeat",
    ],
    "event_id": [
        "event_id", "sequence", "seq", "sequence_no", "step_no", "operation_no",
        "op_seq", "event_seq",
    ],
}


class ValidationSeverity(str, Enum):
    """Validation issue classification."""
    INFO = "INFO"
    WARNING = "WARNING"
    REJECTED = "REJECTED"


@dataclass
class ValidationRecord:
    """Detailed record of a single validation observation."""
    row_index: int
    severity: ValidationSeverity
    field: Optional[str]
    issue_type: str
    message: str
    raw_data: Optional[Dict[str, Any]] = None


@dataclass
class ValidationReport:
    """Summary and details of validation results."""
    total_records: int = 0
    accepted_count: int = 0
    warning_count: int = 0
    rejected_count: int = 0
    records: List[ValidationRecord] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        """True if at least one record was accepted and zero rejections occurred."""
        return self.accepted_count > 0 and self.rejected_count == 0

    def add_warning(
        self,
        row_index: int,
        field_name: Optional[str],
        issue_type: str,
        message: str,
        raw_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.warning_count += 1
        self.records.append(
            ValidationRecord(
                row_index=row_index,
                severity=ValidationSeverity.WARNING,
                field=field_name,
                issue_type=issue_type,
                message=message,
                raw_data=raw_data,
            )
        )

    def add_rejection(
        self,
        row_index: int,
        field_name: Optional[str],
        issue_type: str,
        message: str,
        raw_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.rejected_count += 1
        self.records.append(
            ValidationRecord(
                row_index=row_index,
                severity=ValidationSeverity.REJECTED,
                field=field_name,
                issue_type=issue_type,
                message=message,
                raw_data=raw_data,
            )
        )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize report summary and record details."""
        return {
            "total_records": self.total_records,
            "accepted_count": self.accepted_count,
            "warning_count": self.warning_count,
            "rejected_count": self.rejected_count,
            "records": [
                {
                    "row_index": r.row_index,
                    "severity": r.severity.value,
                    "field": r.field,
                    "issue_type": r.issue_type,
                    "message": r.message,
                }
                for r in self.records
            ],
        }

    def summary(self) -> str:
        """Human-readable text summary of validation results."""
        lines = [
            "=" * 60,
            "DATA INGESTION VALIDATION REPORT",
            "=" * 60,
            f"Total Records Evaluated: {self.total_records}",
            f"Accepted Records:        {self.accepted_count} ({(self.accepted_count / self.total_records * 100.0 if self.total_records else 0.0):.1f}%)",
            f"Warning Records:         {self.warning_count}",
            f"Rejected Records:        {self.rejected_count} ({(self.rejected_count / self.total_records * 100.0 if self.total_records else 0.0):.1f}%)",
            "-" * 60,
        ]

        if self.rejected_count > 0:
            lines.append("REJECTIONS:")
            for r in self.records:
                if r.severity == ValidationSeverity.REJECTED:
                    field_str = f" [{r.field}]" if r.field else ""
                    lines.append(f"  - Row {r.row_index}{field_str} ({r.issue_type}): {r.message}")

        if self.warning_count > 0:
            lines.append("WARNINGS:")
            # Display up to 10 warnings to avoid overwhelming logs
            w_records = [r for r in self.records if r.severity == ValidationSeverity.WARNING]
            for r in w_records[:10]:
                field_str = f" [{r.field}]" if r.field else ""
                lines.append(f"  - Row {r.row_index}{field_str} ({r.issue_type}): {r.message}")
            if len(w_records) > 10:
                lines.append(f"  ... and {len(w_records) - 10} more warning(s).")

        lines.append("=" * 60)
        return "\n".join(lines)


@dataclass
class IngestionResult:
    """Output bundle of the ingestion and validation process."""
    valid_events: pd.DataFrame
    rejected_events: pd.DataFrame
    report: ValidationReport
    column_mapping: Dict[str, str]

    @property
    def is_success(self) -> bool:
        """True if at least one valid event was produced."""
        return len(self.valid_events) > 0


class DataIngestionEngine:
    """Engine for reading, mapping, cleaning, and validating manufacturing event data."""

    def __init__(
        self,
        custom_mapping: Optional[Dict[str, str]] = None,
        plant_timezone: str = "Asia/Kolkata",
        duration_tolerance_minutes: float = 1.0,
        default_product_family: str = "Carbide Drill",
    ) -> None:
        self.custom_mapping = custom_mapping or {}
        self.plant_timezone = plant_timezone
        self.duration_tolerance_minutes = duration_tolerance_minutes
        self.default_product_family = default_product_family

    def read_file(
        self,
        file_path_or_buffer: Union[str, Path, io.BytesIO, io.StringIO],
        sheet_name: Optional[Union[str, int]] = 0,
        encoding: str = "utf-8",
    ) -> pd.DataFrame:
        """Read data from CSV, TSV, or Excel file into a pandas DataFrame."""
        if isinstance(file_path_or_buffer, (str, Path)):
            path = Path(file_path_or_buffer)
            if not path.is_file():
                raise FileNotFoundError(f"Source file not found at: {path.resolve()}")
            suffix = path.suffix.lower()
            if suffix in (".xlsx", ".xls", ".xlsm"):
                return pd.read_excel(path, sheet_name=sheet_name)
            elif suffix in (".csv", ".tsv", ".txt"):
                try:
                    return pd.read_csv(path, encoding=encoding)
                except UnicodeDecodeError:
                    return pd.read_csv(path, encoding="latin1")
            else:
                raise ValueError(
                    f"Unsupported file format '{suffix}'. Supported formats: .csv, .tsv, .txt, .xlsx, .xls"
                )
        else:
            # File-like object
            try:
                # Try Excel first if BytesIO
                return pd.read_excel(file_path_or_buffer, sheet_name=sheet_name)
            except Exception:
                if hasattr(file_path_or_buffer, "seek"):
                    file_path_or_buffer.seek(0)
                return pd.read_csv(file_path_or_buffer, encoding=encoding)

    def resolve_column_mapping(
        self,
        available_columns: List[str],
        user_mapping: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Resolve source column names to canonical schema fields.

        Returns a dictionary mapping: canonical_field -> source_column.
        """
        combined_mapping = dict(self.custom_mapping)
        if user_mapping:
            combined_mapping.update(user_mapping)

        # Invert user mapping if provided as source_col -> canonical_col
        canonical_to_source: Dict[str, str] = {}
        source_cols_lower = {str(col).strip().lower(): col for col in available_columns}

        # First, apply explicit mappings
        for key, val in combined_mapping.items():
            if val in available_columns:
                canonical_to_source[key] = val
            elif key in available_columns:
                canonical_to_source[val] = key
            elif str(val).strip().lower() in source_cols_lower:
                canonical_to_source[key] = source_cols_lower[str(val).strip().lower()]

        # Second, auto-detect unmapped canonical fields from aliases
        underscored = {"_".join(name.replace("-", " ").split()): col for name, col in source_cols_lower.items()}
        for canonical_name, aliases in DEFAULT_COLUMN_ALIASES.items():
            if canonical_name in canonical_to_source:
                continue
            for alias in aliases:
                norm_alias = alias.strip().lower()
                if norm_alias in source_cols_lower:
                    canonical_to_source[canonical_name] = source_cols_lower[norm_alias]
                    break
                # "Case ID" and "Complete Timestamp" mean case_id and complete_timestamp.
                if norm_alias in underscored:
                    canonical_to_source[canonical_name] = underscored[norm_alias]
                    break

        return canonical_to_source

    day_first: Optional[bool] = None

    def parse_timestamp(
        self,
        val: Any,
        tz: ZoneInfo,
    ) -> Optional[pd.Timestamp]:
        """Parse arbitrary timestamp and localize to timezone-aware Timestamp."""
        if pd.isna(val) or val is None or str(val).strip() == "":
            return None
        try:
            # Year-first text without an offset is unambiguous, so it can skip
            # pandas' format guessing (most of the cost on large logs).
            if type(val) is str and _YEAR_FIRST.match(val):
                ts = pd.Timestamp(datetime.fromisoformat(val.replace("/", "-")))
            elif self.day_first is not None and type(val) is str and _DAY_MONTH.match(val):
                ts = pd.to_datetime(val, dayfirst=self.day_first)
            else:
                ts = pd.to_datetime(val)
            if ts.tzinfo is None:
                ts = ts.tz_localize(tz)
            else:
                ts = ts.tz_convert(tz)
            return ts
        except Exception:
            return None

    def validate_and_clean(
        self,
        df: pd.DataFrame,
        custom_mapping: Optional[Dict[str, str]] = None,
    ) -> IngestionResult:
        """Validate and transform raw input DataFrame into canonical event log."""
        report = ValidationReport(total_records=len(df))
        mapping = self.resolve_column_mapping(list(df.columns), custom_mapping)

        tz = ZoneInfo(self.plant_timezone)

        # "All rows are one order": for a log of a single run with no order column.
        if mapping.get("case_id") == SINGLE_ORDER or (custom_mapping or {}).get("case_id") == SINGLE_ORDER:
            df = df.assign(**{SINGLE_ORDER: "ONE-ORDER"})
            mapping["case_id"] = SINGLE_ORDER

        # Ensure minimal required identifiers can be mapped
        case_col = mapping.get("case_id")
        activity_col = mapping.get("activity")

        if not case_col or not activity_col:
            msg = (
                f"Missing required column mapping. Required: 'case_id' and 'activity'. "
                f"Mapped columns: {mapping}. Available columns in input: {list(df.columns)}"
            )
            report.add_rejection(
                row_index=-1,
                field_name=None,
                issue_type="MAPPING_FAILURE",
                message=msg,
            )
            return IngestionResult(
                valid_events=pd.DataFrame(),
                rejected_events=df.copy(),
                report=report,
                column_mapping=mapping,
            )

        valid_rows: List[Dict[str, Any]] = []
        rejected_indices: List[int] = []
        seen_keys: set[Tuple[str, ...]] = set()

        # Extract optional column sources
        start_col = mapping.get("start_time")
        end_col = mapping.get("end_time")
        dur_col = mapping.get("duration_minutes")
        prod_col = mapping.get("product_family")
        mach_col = mapping.get("machine_id")
        op_col = mapping.get("operator_id")
        qty_col = mapping.get("quantity")
        status_col = mapping.get("event_status")
        rework_col = mapping.get("is_rework")
        seq_col = mapping.get("event_id")

        # Plain dicts: building a Series per row dominated the time on large logs.
        # Read every numeric date in a column the same way round, never row by row.
        orders = [date_order(df[c].head(5000)) for c in (start_col, end_col) if c]
        known = [first for first, ambiguous in orders if first is not None and not ambiguous]
        guessed = [first for first, ambiguous in orders if ambiguous]
        self.day_first = known[0] if known else (guessed[0] if guessed else None)
        if guessed and not known:
            report.add_warning(row_index=-1, field_name=start_col or end_col, issue_type="AMBIGUOUS_DATE_ORDER",
                               message=f"Dates could be read two ways; read as {'day' if guessed[0] else 'month'} first.")
        # A duration column named in seconds or hours is converted to minutes.
        unit_name = str(dur_col or "").lower()
        duration_scale = 1 / 60 if "sec" in unit_name else 60 if re.search(r"hour|hrs?(?![a-z])", unit_name) else 1
        if duration_scale != 1:
            report.add_warning(row_index=-1, field_name=dur_col, issue_type="DURATION_UNIT",
                               message=f"'{dur_col}' was converted to minutes from the unit in its name.")

        for idx, row in zip(df.index, df.to_dict("records")):
            row_dict = row
            raw_case = row.get(case_col)
            raw_act = row.get(activity_col)

            # 1. Validate Order ID (case_id)
            if pd.isna(raw_case) or str(raw_case).strip() == "":
                report.add_rejection(
                    row_index=idx,
                    field_name=case_col,
                    issue_type="MISSING_ORDER_ID",
                    message="Production order ID (case_id) is missing or blank.",
                    raw_data=row_dict,
                )
                rejected_indices.append(idx)
                continue
            case_id = str(raw_case).strip()

            # 2. Validate Activity Name
            if pd.isna(raw_act) or str(raw_act).strip() == "":
                report.add_rejection(
                    row_index=idx,
                    field_name=activity_col,
                    issue_type="MISSING_ACTIVITY",
                    message="Activity/Operation name is missing or blank.",
                    raw_data=row_dict,
                )
                rejected_indices.append(idx)
                continue
            activity = str(raw_act).strip()

            # 3. Parse and Reconcile Timestamps and Duration
            raw_start = row.get(start_col) if start_col else None
            raw_end = row.get(end_col) if end_col else None
            raw_dur = row.get(dur_col) if dur_col else None

            start_ts = self.parse_timestamp(raw_start, tz)
            end_ts = self.parse_timestamp(raw_end, tz)

            duration_min: Optional[float] = None
            if raw_dur is not None and not pd.isna(raw_dur):
                try:
                    duration_min = float(raw_dur) * duration_scale
                except (ValueError, TypeError):
                    duration_min = None

            # Reconcile missing elements
            if start_ts is not None and end_ts is not None:
                if end_ts < start_ts:
                    report.add_rejection(
                        row_index=idx,
                        field_name=end_col or "end_time",
                        issue_type="END_BEFORE_START",
                        message=f"Event end_time ({end_ts}) precedes start_time ({start_ts}).",
                        raw_data=row_dict,
                    )
                    rejected_indices.append(idx)
                    continue

                calculated_duration = (end_ts - start_ts).total_seconds() / 60.0

                if duration_min is None:
                    duration_min = calculated_duration
                else:
                    if duration_min < 0:
                        report.add_rejection(
                            row_index=idx,
                            field_name=dur_col or "duration_minutes",
                            issue_type="NEGATIVE_DURATION",
                            message=f"Provided duration ({duration_min}) is negative.",
                            raw_data=row_dict,
                        )
                        rejected_indices.append(idx)
                        continue

                    diff = abs(duration_min - calculated_duration)
                    if diff > self.duration_tolerance_minutes:
                        report.add_warning(
                            row_index=idx,
                            field_name=dur_col or "duration_minutes",
                            issue_type="DURATION_DISCREPANCY",
                            message=(
                                f"Provided duration ({duration_min:.2f}m) differs from "
                                f"timestamp interval ({calculated_duration:.2f}m) by {diff:.2f}m."
                            ),
                            raw_data=row_dict,
                        )
                        # Prefer calculated interval duration for VSM consistency
                        duration_min = calculated_duration

            elif start_ts is not None and duration_min is not None:
                if duration_min < 0:
                    report.add_rejection(
                        row_index=idx,
                        field_name=dur_col or "duration_minutes",
                        issue_type="NEGATIVE_DURATION",
                        message=f"Provided duration ({duration_min}) is negative.",
                        raw_data=row_dict,
                    )
                    rejected_indices.append(idx)
                    continue
                end_ts = start_ts + pd.to_timedelta(duration_min, unit="m")
                report.add_warning(
                    row_index=idx,
                    field_name=end_col or "end_time",
                    issue_type="DERIVED_END_TIME",
                    message=f"Missing end_time derived from start_time + duration ({duration_min:.2f}m).",
                )

            elif end_ts is not None and duration_min is not None:
                if duration_min < 0:
                    report.add_rejection(
                        row_index=idx,
                        field_name=dur_col or "duration_minutes",
                        issue_type="NEGATIVE_DURATION",
                        message=f"Provided duration ({duration_min}) is negative.",
                        raw_data=row_dict,
                    )
                    rejected_indices.append(idx)
                    continue
                start_ts = end_ts - pd.to_timedelta(duration_min, unit="m")
                report.add_warning(
                    row_index=idx,
                    field_name=start_col or "start_time",
                    issue_type="DERIVED_START_TIME",
                    message=f"Missing start_time derived from end_time - duration ({duration_min:.2f}m).",
                )
            else:
                report.add_rejection(
                    row_index=idx,
                    field_name=start_col or "start_time",
                    issue_type="INSUFFICIENT_TIMING_DATA",
                    message="Insufficient timing data: both timestamps and duration cannot be resolved.",
                    raw_data=row_dict,
                )
                rejected_indices.append(idx)
                continue

            # 4. Duplicate Event Detection: only a row identical in every source column.
            # The same operation can start twice at one moment (two workers, split quantity).
            dup_key = tuple(str(value) for value in row_dict.values())
            if dup_key in seen_keys:
                report.add_rejection(
                    row_index=idx,
                    field_name=None,
                    issue_type="DUPLICATE_RECORD",
                    message=f"Exact copy of an earlier row for order '{case_id}', activity '{activity}' at {start_ts}.",
                    raw_data=row_dict,
                )
                rejected_indices.append(idx)
                continue
            seen_keys.add(dup_key)

            # 5. Optional Attribute Resolution
            product_family = (
                str(row.get(prod_col)).strip()
                if prod_col and not pd.isna(row.get(prod_col)) and str(row.get(prod_col)).strip()
                else self.default_product_family
            )

            raw_mach = row.get(mach_col) if mach_col else None
            machine_id = str(raw_mach).strip() if raw_mach is not None and not pd.isna(raw_mach) and str(raw_mach).strip() else None

            raw_op = row.get(op_col) if op_col else None
            operator_id = str(raw_op).strip() if raw_op is not None and not pd.isna(raw_op) and str(raw_op).strip() else None

            raw_rework = row.get(rework_col) if rework_col else False
            is_rework = False
            if pd.notna(raw_rework):
                if isinstance(raw_rework, bool):
                    is_rework = raw_rework
                else:
                    norm_rw = str(raw_rework).strip().lower()
                    is_rework = norm_rw in ("true", "1", "yes", "y", "t", "rework")

            raw_status = row.get(status_col) if status_col else "completed"
            event_status = "completed"
            if pd.notna(raw_status) and str(raw_status).strip():
                norm_status = str(raw_status).strip().lower()
                if norm_status in ("completed", "pending", "in_progress", "failed", "cancelled"):
                    event_status = norm_status

            quantity = None
            if qty_col and pd.notna(row.get(qty_col)):
                try:
                    quantity = float(row.get(qty_col))
                    if quantity < 0:
                        report.add_warning(
                            row_index=idx,
                            field_name=qty_col,
                            issue_type="NEGATIVE_QUANTITY",
                            message=f"Quantity is negative ({quantity}); recorded as NaN.",
                        )
                        quantity = None
                except (ValueError, TypeError):
                    quantity = None

            raw_seq = row.get(seq_col) if seq_col else None
            event_id = None
            if raw_seq is not None and not pd.isna(raw_seq):
                try:
                    event_id = int(raw_seq)
                except (ValueError, TypeError):
                    event_id = None

            row_dict = {
                "source_row_index": idx,
                "case_id": case_id,
                "event_id": event_id,
                "activity": activity,
                "product_family": product_family,
                "machine_id": machine_id,
                "operator_id": operator_id,
                "start_time": start_ts,
                "end_time": end_ts,
                "duration_minutes": round(duration_min, 3) if duration_min is not None else 0.0,
                "quantity": quantity,
                "event_status": event_status,
                "is_rework": is_rework,
                "data_origin": "ingested",
            }

            # Preserve evidence, context, and metadata columns if present in source data
            evidence_keys = [
                "customer_spec_verified", "setup_verified", "edge_honing_specified",
                "standard_burr_removal", "standard_quality_gate", "protective_packaging",
                "store_issue_verified", "dispatch_verified", "rework_validated",
                "routing_multipass", "authorized_adjustment", "unplanned_repeat",
                "sorting_containment", "custom_retail_paid", "post_rework_verified",
                "evidence_document_id", "metadata_source", "evidence_notes",
            ]
            for ek in evidence_keys:
                if ek in row:
                    val = row.get(ek)
                    if isinstance(val, str):
                        s_val = val.strip().lower()
                        if s_val in ("true", "1", "yes", "t"):
                            val = True
                        elif s_val in ("false", "0", "no", "f"):
                            val = False
                    row_dict[ek] = val

            valid_rows.append(row_dict)

        # Assemble Valid Events DataFrame
        valid_df = pd.DataFrame(valid_rows)
        rejected_df = df.iloc[rejected_indices].copy() if rejected_indices else pd.DataFrame()

        # Auto-sequence event_id if missing or partially missing
        if not valid_df.empty:
            if valid_df["event_id"].isna().any():
                valid_df = valid_df.sort_values(by=["case_id", "start_time"]).reset_index(drop=True)
                valid_df["event_id"] = valid_df.groupby("case_id").cumcount() + 1
            else:
                valid_df["event_id"] = valid_df["event_id"].astype(int)

        report.accepted_count = len(valid_df)
        return IngestionResult(
            valid_events=valid_df,
            rejected_events=rejected_df,
            report=report,
            column_mapping=mapping,
        )

    def ingest_file(
        self,
        file_path: Union[str, Path],
        custom_mapping: Optional[Dict[str, str]] = None,
        sheet_name: Optional[Union[str, int]] = 0,
    ) -> IngestionResult:
        """High-level convenience method to read, map, validate, and clean a source file."""
        df = self.read_file(file_path, sheet_name=sheet_name)
        return self.validate_and_clean(df, custom_mapping=custom_mapping)


@dataclass
class ManufacturingProcessResults:
    """Unified application results container integrating all analysis pipelines."""
    ingestion: IngestionResult
    classified_events: pd.DataFrame
    order_kpis: pd.DataFrame
    plant_summary: Dict[str, Any]
    activity_statistics: pd.DataFrame

    @property
    def plant_summary_df(self) -> pd.DataFrame:
        """Tabular 1-row DataFrame representation of plant summary metrics."""
        return pd.DataFrame([self.plant_summary]) if self.plant_summary else pd.DataFrame()

    def summary_text(self) -> str:
        """Render comprehensive application summary."""
        lines = [
            self.ingestion.report.summary(),
            "",
            "=" * 60,
            "PLANT VSM KPI SUMMARY",
            "=" * 60,
        ]
        if self.plant_summary:
            for key, val in self.plant_summary.items():
                if isinstance(val, float):
                    lines.append(f"  {key:<35}: {val:.2f}")
                else:
                    lines.append(f"  {key:<35}: {val}")
        else:
            lines.append("  No plant VSM summary available.")

        lines.extend([
            "",
            "=" * 60,
            "VALUE CLASSIFICATION BREAKDOWN",
            "=" * 60,
        ])
        if "value_classification" in self.classified_events.columns:
            vc_counts = self.classified_events["value_classification"].value_counts()
            for vc, count in vc_counts.items():
                pct = count / len(self.classified_events) * 100.0
                lines.append(f"  {vc:<10}: {count:>4} events ({pct:.1f}%)")

        lines.extend([
            "",
            "=" * 60,
            "ACTIVITY DESCRIPTIVE STATISTICS (TOP 5)",
            "=" * 60,
        ])
        if not self.activity_statistics.empty:
            top5 = self.activity_statistics.head(5)
            for _, r in top5.iterrows():
                lines.append(
                    f"  {r['activity']:<25} | Events: {r['event_count']:>3} | "
                    f"Mean: {r['mean_duration_minutes']:>6.2f}m | "
                    f"Median: {r['median_duration_minutes']:>6.2f}m | "
                    f"Outliers: {r['outlier_count']}"
                )

        lines.append("=" * 60)
        return "\n".join(lines)


def process_manufacturing_file(
    file_path: Union[str, Path],
    custom_mapping: Optional[Dict[str, str]] = None,
    rule_version: str = DEFAULT_RULE_VERSION,
    sheet_name: Optional[Union[str, int]] = 0,
    plant_timezone: str = "Asia/Kolkata",
) -> ManufacturingProcessResults:
    """End-to-end execution pipeline from raw file to VSM metrics and classifications.

    Integrates:
    1. Data ingestion & validation (DataIngestionEngine)
    2. Lean value classification (ValueClassificationEngine)
    3. Order-level & plant-level VSM KPIs (src.vsm_kpi_engine)
    4. Activity descriptive statistics & outlier detection (src.statistical_analysis)

    Args:
        file_path: Path to CSV, TSV, or Excel manufacturing data file.
        custom_mapping: Optional field name mapping dict.
        rule_version: Rule version identifier for value classification.
        sheet_name: Excel sheet name or index (default 0).
        plant_timezone: Timezone for timestamp localization (default Asia/Kolkata).

    Returns:
        ManufacturingProcessResults: Unified output container.
    """
    engine = DataIngestionEngine(
        custom_mapping=custom_mapping,
        plant_timezone=plant_timezone,
    )
    ingestion_res = engine.ingest_file(file_path, sheet_name=sheet_name)

    if not ingestion_res.is_success:
        # Ingestion produced zero valid records
        return ManufacturingProcessResults(
            ingestion=ingestion_res,
            classified_events=pd.DataFrame(),
            order_kpis=pd.DataFrame(),
            plant_summary={},
            activity_statistics=pd.DataFrame(),
        )

    # 1. Lean Value Classification
    classifier = ValueClassificationEngine(rule_version=rule_version)
    classified_df = classifier.classify_events(
        ingestion_res.valid_events,
        rule_version=rule_version,
    )

    # 2. VSM KPIs
    order_kpis = calculate_order_vsm_kpis(classified_df)
    plant_summary = calculate_plant_vsm_summary(order_kpis)

    # 3. Statistical Analysis
    activity_stats = calculate_activity_statistics(classified_df)

    return ManufacturingProcessResults(
        ingestion=ingestion_res,
        classified_events=classified_df,
        order_kpis=order_kpis,
        plant_summary=plant_summary,
        activity_statistics=activity_stats,
    )
