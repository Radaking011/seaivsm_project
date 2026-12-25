"""Dashboard logic and UI components for SE-AI-VSM.

Provides modular Streamlit rendering components, data preparation adapters,
chart generators, and in-memory export builders for manufacturing analytics.
"""

from __future__ import annotations

import io
import math
import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font

from src.config import PROJECT_ROOT, RuntimeConfigError, get_auth_mode, get_auth_pipe_name
from src.auth import (
    AuthError,
    StorageSecurityError,
    AuthService,
    AuthServiceUnavailableError,
    AuthenticatedSession,
    AuthenticationError,
    AuthorizationError,
    BootstrapError,
    InitialSetupError,
    LastAdminError,
    PasswordPolicyError,
    RateLimitError,
    UserAlreadyExistsError,
    UserNotFoundError,
    UserRole,
    UsernamePolicyError,
)
from src.auth_ipc import NamedPipeAuthClient
from src.tabular_reader import read_table
from src.ingestion import (
    DEFAULT_COLUMN_ALIASES,
    DataIngestionEngine,
    IngestionResult,
    ManufacturingProcessResults,
    ValidationReport,
    process_manufacturing_file,
)
from src.statistical_analysis import calculate_activity_statistics
from src.value_classification import DEFAULT_RULE_VERSION, ValueClassificationEngine
from src.vsm_generator import (
    CurrentStateVSM,
    CurrentStateVSMGenerator,
    generate_vsm_html_diagram,
)
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary
from src.future_state_simulator import (
    DemandTaktParameters,
    FutureStateSimulator,
    FutureStateVSM,
    ProcessImprovementAssumption,
    SimulationScenarioInput,
    TransitionImprovementAssumption,
    compare_scenarios,
    generate_future_state_vsm_html_diagram,
)
from src.research_evaluation import (
    DataProvenanceType,
    ResearchEvaluationBundle,
    export_research_evaluation_excel,
    run_complete_research_benchmark,
)
from src.specification.ui import render_process_diagram_workspace


# =============================================================================
# 1. Type-Safe Display Formatting & In-Memory Export Helpers
# =============================================================================

def _is_valid_finite_number(value: Any) -> bool:
    """Return True strictly for finite real numbers (excluding bool, None, NaN, Inf)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float, np.number)):
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def format_numeric_value(
    value: Any,
    decimals: int = 1,
    suffix: str = "",
    prefix: str = "",
    none_label: str = "N/A",
    non_finite_label: Optional[str] = None,
) -> str:
    """Safely format a numeric value without collapsing None/NaN/unexpected types to zero.

    Semantic preservation:
    - Finite zero (0 / 0.0) renders as '0.0' (with optional prefix/suffix).
    - None renders as `none_label` (e.g., 'N/A', 'Unknown', 'Unavailable', 'Incomplete').
    - NaN/Inf renders as `non_finite_label` (or `none_label` when omitted).
    - Booleans and unexpected non-numeric types render as `none_label` without raising TypeError.
    """
    if value is None or isinstance(value, bool):
        return none_label
    if isinstance(value, (int, float, np.number)):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return none_label
        if not math.isfinite(num):
            return non_finite_label if non_finite_label is not None else none_label
        if num == 0.0:
            num = 0.0  # Normalize -0.0 display without affecting semantics
        return f"{prefix}{num:.{decimals}f}{suffix}"
    return none_label


def format_pct_value(value: Any, decimals: int = 1, none_label: str = "Unavailable") -> str:
    """Format a percentage safely while preserving unavailable/incomplete status."""
    return format_numeric_value(value, decimals=decimals, suffix="%", none_label=none_label)


def prepare_export_csv(df: pd.DataFrame) -> bytes:
    """Encode DataFrame into UTF-8 CSV bytes."""
    if df is None or df.empty:
        return b""
    return df.to_csv(index=False).encode("utf-8")


def prepare_export_excel(sheets: Dict[str, pd.DataFrame]) -> bytes:
    """Generate a multi-sheet Excel workbook in-memory and return raw bytes."""
    # Rows are streamed (write-only workbook): large logs export several times
    # faster than through DataFrame.to_excel, which keeps every cell in memory.
    workbook = Workbook(write_only=True)
    bold = Font(bold=True)

    def write(name: str, frame: pd.DataFrame) -> None:
        sheet = workbook.create_sheet(name)
        header = [WriteOnlyCell(sheet, value=str(column)) for column in frame.columns]
        for cell in header:
            cell.font = bold
        sheet.append(header)
        columns = []
        for position in range(frame.shape[1]):
            series = frame.iloc[:, position]
            values = series.astype(object).where(series.notna(), None).tolist()
            columns.append(values if series.dtype.kind in "ibM" else [_excel_value(v) for v in values])
        for row in zip(*columns):
            sheet.append(row)

    for sheet_name, df in sheets.items():
        clean_name = str(sheet_name)[:31]  # Excel 31-char sheet name limit
        if df is not None and not df.empty:
            export_df = df.copy()
            for col in export_df.columns:
                # Strip timezones for Excel compatibility
                if isinstance(export_df[col].dtype, pd.DatetimeTZDtype):
                    export_df[col] = export_df[col].dt.tz_localize(None)
                elif export_df[col].dtype == "object":
                    s = export_df[col].dropna()
                    if not s.empty:
                        first = s.iloc[0]
                        if isinstance(first, (pd.Timestamp, np.datetime64)) and getattr(first, "tzinfo", None) is not None:
                            export_df[col] = pd.to_datetime(export_df[col], errors="coerce").dt.tz_localize(None)
                        elif isinstance(first, (list, tuple, set, dict)):
                            export_df[col] = export_df[col].apply(lambda x: ", ".join(map(str, x)) if isinstance(x, (list, tuple, set)) else str(x) if isinstance(x, dict) else x)
            write(clean_name, export_df)
        else:
            write(clean_name, pd.DataFrame({"Note": ["No records available."]}))

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _excel_value(value: Any) -> Any:
    """A value openpyxl can write; anything unusual is written as text."""
    if isinstance(value, float) and math.isinf(value):
        return "inf" if value > 0 else "-inf"  # as DataFrame.to_excel writes it
    if value is None or isinstance(value, (str, int, float, bool, date, timedelta)):
        return value
    if isinstance(value, np.generic):
        return value.item()
    return str(value)


# =============================================================================
# 2. Chart and Metric Data Preparation
# =============================================================================

def build_classification_chart_data(classified_events: pd.DataFrame) -> pd.DataFrame:
    """Prepare distribution of Lean value classifications."""
    if classified_events is None or classified_events.empty or "value_classification" not in classified_events.columns:
        return pd.DataFrame(columns=["Classification", "Count", "Percentage"])

    counts = classified_events["value_classification"].value_counts()
    total = len(classified_events)

    data = []
    for cls_name in ["VA", "NNVA", "NVA", "UNKNOWN"]:
        cnt = int(counts.get(cls_name, 0))
        pct = (cnt / total * 100.0) if total > 0 else 0.0
        data.append({"Classification": cls_name, "Count": cnt, "Percentage": round(pct, 1)})

    return pd.DataFrame(data)


def build_activity_time_chart_data(classified_events: pd.DataFrame) -> pd.DataFrame:
    """Prepare mean and total cycle times per activity."""
    if classified_events is None or classified_events.empty:
        return pd.DataFrame(columns=["Activity", "Mean_Duration_Min", "Total_Duration_Min", "Event_Count"])

    summary = (
        classified_events.groupby("activity", as_index=False)
        .agg(
            Mean_Duration_Min=("duration_minutes", "mean"),
            Total_Duration_Min=("duration_minutes", "sum"),
            Event_Count=("activity", "count"),
        )
        .sort_values(by="Total_Duration_Min", ascending=False)
    )
    summary["Mean_Duration_Min"] = summary["Mean_Duration_Min"].round(2)
    summary["Total_Duration_Min"] = summary["Total_Duration_Min"].round(2)
    summary.rename(columns={"activity": "Activity"}, inplace=True)
    return summary


def build_lead_vs_va_chart_data(order_kpis: pd.DataFrame) -> pd.DataFrame:
    """Prepare lead time vs active processing and value-added time across orders."""
    if order_kpis is None or order_kpis.empty:
        return pd.DataFrame(columns=["Order", "Lead_Time_Min", "Processing_Time_Min", "VA_Time_Min", "PCE_Pct"])

    cols_to_check = ["case_id", "lead_time_minutes", "active_processing_minutes", "va_time_minutes"]
    available_cols = [c for c in cols_to_check if c in order_kpis.columns]

    sub = order_kpis[available_cols].copy()
    sub.rename(
        columns={
            "case_id": "Order",
            "lead_time_minutes": "Lead_Time_Min",
            "active_processing_minutes": "Processing_Time_Min",
            "va_time_minutes": "VA_Time_Min",
        },
        inplace=True,
    )
    if "process_cycle_efficiency_pct" in order_kpis.columns:
        sub["PCE_Pct"] = order_kpis["process_cycle_efficiency_pct"].round(2)
    else:
        sub["PCE_Pct"] = np.nan
    return sub


# =============================================================================
# 3. In-Memory Analysis Coordinator
# =============================================================================

def run_in_memory_analysis(
    file_bytes_or_path: Union[bytes, io.BytesIO, Path, str],
    filename: str,
    custom_mapping: Optional[Dict[str, str]] = None,
    sheet_name: Optional[Union[str, int]] = 0,
    plant_timezone: str = "Asia/Kolkata",
    rule_version: str = DEFAULT_RULE_VERSION,
) -> ManufacturingProcessResults:
    """Execute complete ingestion, validation, Lean classification, and VSM KPI pipeline.

    Operates strictly in memory without connecting to or mutating any database.
    """
    engine = DataIngestionEngine(
        custom_mapping=custom_mapping,
        plant_timezone=plant_timezone,
    )

    try:
        if isinstance(file_bytes_or_path, bytes):
            if len(file_bytes_or_path) == 0:
                raw_df = pd.DataFrame()
            else:
                buffer = io.BytesIO(file_bytes_or_path)
                raw_df, _ = read_table(file_bytes_or_path, filename, sheet=sheet_name)
            ingestion_res = engine.validate_and_clean(raw_df, custom_mapping=custom_mapping)
        else:
            ingestion_res = engine.ingest_file(file_bytes_or_path, custom_mapping=custom_mapping, sheet_name=sheet_name)
    except pd.errors.EmptyDataError:
        raw_df = pd.DataFrame()
        ingestion_res = engine.validate_and_clean(raw_df, custom_mapping=custom_mapping)
    except Exception as exc:
        report = ValidationReport(total_records=0)
        report.add_rejection(
            row_index=-1,
            field_name=None,
            issue_type="FILE_READ_ERROR",
            message=f"Failed to parse input file: {exc}",
        )
        return ManufacturingProcessResults(
            ingestion=IngestionResult(
                valid_events=pd.DataFrame(),
                rejected_events=pd.DataFrame(),
                report=report,
                column_mapping={},
            ),
            classified_events=pd.DataFrame(),
            order_kpis=pd.DataFrame(),
            plant_summary={},
            activity_statistics=pd.DataFrame(),
        )

    if not ingestion_res.is_success:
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


# =============================================================================
# 4. Streamlit UI Sections
# =============================================================================

def render_header() -> None:
    """Render top banner and branding."""
    st.set_page_config(
        page_title="SE-AI-VSM | Manufacturing Value Stream Intelligence",
        page_icon="🏭",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.title("🏭 SE-AI-VSM — Value Stream Mapping Intelligence")
    st.caption("AI-Assisted Value Stream Mapping & Lean Process Mining for Precision Manufacturing")


def render_overview_tab() -> None:
    """Render application overview and workflow guide."""
    if _require_authenticated_session() is None:
        return
    st.subheader("Overview & Architecture")
    st.markdown("""
    **SE-AI-VSM** is an engineering-grade manufacturing process intelligence platform. It transforms raw shop-floor
    telemetry, ERP routings, and MES execution logs into standardized Value Stream Maps (VSM) and Lean waste classifications.

    ### End-to-End Analysis Workflow
    1. **Upload**: Ingest shop-floor logs in CSV or Excel formats with automatic or custom column mapping.
    2. **Validate**: Perform automated temporal anomaly detection, interval derivation, and duplicate elimination.
    3. **Classify**: Categorize every manufacturing step deterministically into **Value-Added (VA)**, 
       **Necessary Non-Value-Added (NNVA)**, **Non-Value-Added (NVA)**, or **UNKNOWN** based on verified Lean rules.
    4. **VSM KPIs**: Calculate order lead times, active processing times, non-processing gaps, and Process Cycle Efficiency (PCE).
    5. **Statistical Insights**: Flag cycle time variations, distributions, and IQR statistical outliers.
    6. **Export**: Download audit logs, KPI summaries, and enriched event logs in CSV and Excel formats.
    """)

    col1, col2, col3 = st.columns(3)
    with col1:
        st.info("🔒 **Data Privacy & Safety**\n\nAll uploaded data is analyzed in-memory. Zero database mutations occur without authorization.")
    with col2:
        st.success("⚡ **High Precision**\n\nMicrosecond-accurate interval union prevents double counting on parallel CNC spindles.")
    with col3:
        st.warning("⚖️ **Evidence Governance**\n\nUnverified transformations default strictly to UNKNOWN rather than guessing value add.")


def render_upload_and_mapping_section() -> Optional[ManufacturingProcessResults]:
    """Render file upload, column mapping controls, and trigger analysis."""
    if _require_authenticated_session() is None:
        return None
    st.subheader("📂 1. Data Ingestion & Field Mapping")

    uploaded_file = st.file_uploader(
        "Upload Manufacturing Process Log (CSV or Excel)",
        type=["csv", "xlsx", "xls", "tsv", "txt"],
        help="Upload shop-floor event logs containing order ID, operations, timestamps, and optional resources.",
        key="upload_manufacturing_file",
    )

    if uploaded_file is None:
        st.info("👆 Please upload a manufacturing dataset (.csv or .xlsx) to begin analysis.")
        # Provide sample data button
        sample_path = PROJECT_ROOT / "data" / "raw" / "sample_cnc_production.csv"
        if sample_path.is_file():
            if st.button("Load Built-in Sample Dataset (Precision CNC Production)", key="btn_load_sample_cnc"):
                with open(sample_path, "rb") as f:
                    sample_bytes = f.read()
                with st.spinner("Processing sample manufacturing dataset..."):
                    results = run_in_memory_analysis(sample_bytes, sample_path.name)
                    st.session_state["analysis_results"] = results
                    st.session_state["uploaded_filename"] = sample_path.name
                    st.session_state["target_tab"] = "🗺️ Current-State VSM"
                    st.session_state["load_notification"] = (
                        f"✅ Built-in sample dataset '{sample_path.name}' loaded successfully! "
                        f"Evaluated {results.ingestion.report.total_records} operations across "
                        f"{len(results.order_kpis)} production order(s). Displaying Current-State VSM."
                    )
                    st.rerun()
        return st.session_state.get("analysis_results")

    # Read uploaded file into preview DataFrame
    file_bytes = uploaded_file.getvalue()
    filename = uploaded_file.name

    try:
        suffix = Path(filename).suffix.lower()
        if suffix in (".xlsx", ".xls"):
            preview_df = pd.read_excel(io.BytesIO(file_bytes), nrows=10)
        else:
            try:
                preview_df = pd.read_csv(io.BytesIO(file_bytes), nrows=10, encoding="utf-8")
            except UnicodeDecodeError:
                preview_df = pd.read_csv(io.BytesIO(file_bytes), nrows=10, encoding="latin1")
    except Exception as exc:
        st.error(f"Error reading file '{filename}': {exc}")
        return None

    st.markdown(f"**Uploaded File:** `{filename}` | **Columns Detected:** `{len(preview_df.columns)}`")
    st.dataframe(preview_df.head(5), width="stretch")

    # Column Mapping Configuration
    st.markdown("#### Configurable Column Mapping")
    st.caption("Verify or adjust auto-detected column mappings prior to analysis.")

    source_cols = ["<None>"] + list(preview_df.columns)
    engine = DataIngestionEngine()
    detected_mapping = engine.resolve_column_mapping(list(preview_df.columns))

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        default_case = detected_mapping.get("case_id", "<None>")
        idx_case = source_cols.index(default_case) if default_case in source_cols else 0
        case_col = st.selectbox("Order ID (case_id)*", source_cols, index=idx_case, key="mapping_select_case_id")

        default_act = detected_mapping.get("activity", "<None>")
        idx_act = source_cols.index(default_act) if default_act in source_cols else 0
        act_col = st.selectbox("Activity / Operation*", source_cols, index=idx_act, key="mapping_select_activity")

    with c2:
        default_start = detected_mapping.get("start_time", "<None>")
        idx_start = source_cols.index(default_start) if default_start in source_cols else 0
        start_col = st.selectbox("Start Timestamp", source_cols, index=idx_start, key="mapping_select_start_time")

        default_end = detected_mapping.get("end_time", "<None>")
        idx_end = source_cols.index(default_end) if default_end in source_cols else 0
        end_col = st.selectbox("End Timestamp", source_cols, index=idx_end, key="mapping_select_end_time")

    with c3:
        default_dur = detected_mapping.get("duration_minutes", "<None>")
        idx_dur = source_cols.index(default_dur) if default_dur in source_cols else 0
        dur_col = st.selectbox("Duration (minutes)", source_cols, index=idx_dur, key="mapping_select_duration")

        default_prod = detected_mapping.get("product_family", "<None>")
        idx_prod = source_cols.index(default_prod) if default_prod in source_cols else 0
        prod_col = st.selectbox("Product Family", source_cols, index=idx_prod, key="mapping_select_product_family")

    with c4:
        default_mach = detected_mapping.get("machine_id", "<None>")
        idx_mach = source_cols.index(default_mach) if default_mach in source_cols else 0
        mach_col = st.selectbox("Machine / Workstation", source_cols, index=idx_mach, key="mapping_select_machine_id")

        default_op = detected_mapping.get("operator_id", "<None>")
        idx_op = source_cols.index(default_op) if default_op in source_cols else 0
        op_col = st.selectbox("Operator ID", source_cols, index=idx_op, key="mapping_select_operator_id")

    custom_mapping: Dict[str, str] = {}
    if case_col != "<None>":
        custom_mapping["case_id"] = case_col
    if act_col != "<None>":
        custom_mapping["activity"] = act_col
    if start_col != "<None>":
        custom_mapping["start_time"] = start_col
    if end_col != "<None>":
        custom_mapping["end_time"] = end_col
    if dur_col != "<None>":
        custom_mapping["duration_minutes"] = dur_col
    if prod_col != "<None>":
        custom_mapping["product_family"] = prod_col
    if mach_col != "<None>":
        custom_mapping["machine_id"] = mach_col
    if op_col != "<None>":
        custom_mapping["operator_id"] = op_col

    if st.button("🚀 Analyze Manufacturing Dataset", type="primary", key="btn_analyze_manufacturing", width="stretch"):
        with st.spinner("Executing Ingestion, Validation, Lean Classification, and VSM Engine..."):
            results = run_in_memory_analysis(
                file_bytes_or_path=file_bytes,
                filename=filename,
                custom_mapping=custom_mapping,
            )
            st.session_state["analysis_results"] = results
            st.session_state["uploaded_filename"] = filename
            st.rerun()

    return st.session_state.get("analysis_results")


def render_validation_tab(results: ManufacturingProcessResults) -> None:
    """Display 3-tier validation metrics and row-level issues."""
    if _require_authenticated_session() is None:
        return
    st.subheader("🛡️ 2. Data Quality & Validation Report")

    report = results.ingestion.report
    col1, col2, col3, col4 = st.columns(4)

    col1.metric("Total Records Evaluated", report.total_records)
    acc_pct_val = (report.accepted_count / report.total_records * 100.0) if report.total_records else 0.0
    col2.metric("Accepted Records", report.accepted_count, delta=format_pct_value(acc_pct_val, 1, none_label="N/A"))
    col3.metric("Warnings Recorded", report.warning_count)
    col4.metric("Rejected Records", report.rejected_count, delta_color="inverse")

    if not results.ingestion.is_success:
        st.error("❌ Data validation failed. No valid records could be processed. Please check column mappings and required fields.")

    # Details on warnings and rejections
    tab1, tab2, tab3 = st.tabs(["Accepted Data Preview", "Rejections Log", "Warnings Log"])

    with tab1:
        if not results.ingestion.valid_events.empty:
            st.dataframe(results.ingestion.valid_events.head(50), width="stretch")
        else:
            st.warning("No accepted records available.")

    with tab2:
        rejections = [r for r in report.records if r.severity == ValidationSeverity.REJECTED]
        if rejections:
            rej_data = [
                {"Row": r.row_index, "Field": r.field or "N/A", "Issue": r.issue_type, "Message": r.message}
                for r in rejections
            ]
            st.dataframe(pd.DataFrame(rej_data), width="stretch")
        else:
            st.success("✅ Zero records rejected. Data hygiene is intact.")

    with tab3:
        warnings = [r for r in report.records if r.severity == ValidationSeverity.WARNING]
        if warnings:
            warn_data = [
                {"Row": r.row_index, "Field": r.field or "N/A", "Issue": r.issue_type, "Message": r.message}
                for r in warnings
            ]
            st.dataframe(pd.DataFrame(warn_data), width="stretch")
        else:
            st.success("✅ Zero data quality warnings encountered.")


def render_vsm_tab(results: ManufacturingProcessResults) -> None:
    """Render automated Current-State Value Stream Map with process nodes, timeline, and bottlenecks."""
    if _require_authenticated_session() is None:
        return
    st.subheader("🗺️ 3. Automated Current-State Value Stream Map")
    st.markdown("""
    Automatically generated visual representation of material flow, discrete process cycle times,
    inter-operation elapsed gaps, and flow pacing / constraint detection.
    """)

    if results.classified_events is None or results.classified_events.empty:
        st.info("No event records available to generate Current-State VSM.")
        return

    # Filters
    col_f1, col_f2 = st.columns(2)
    with col_f1:
        families = ["ALL"]
        if "product_family" in results.classified_events.columns:
            f_list = sorted([str(f) for f in results.classified_events["product_family"].dropna().unique() if str(f).strip()])
            families.extend(f_list)
        selected_family = st.selectbox("Product Family Filter", options=families, index=0, key="filter_product_family_vsm")

    with col_f2:
        cases = ["ALL"]
        if "case_id" in results.classified_events.columns:
            c_list = sorted([str(c) for c in results.classified_events["case_id"].dropna().unique() if str(c).strip()])
            cases.extend(c_list)
        selected_order = st.selectbox("Production Order Filter", options=cases, index=0, key="filter_production_order_vsm")

    fam_filter = selected_family if selected_family != "ALL" else None
    ord_filter = selected_order if selected_order != "ALL" else None

    # Generate VSM
    generator = CurrentStateVSMGenerator()
    vsm = generator.generate_current_state_vsm(
        results.classified_events,
        product_family_filter=fam_filter,
        order_filter=ord_filter,
    )

    if not vsm.nodes:
        st.warning("⚠️ No process operations found matching the selected filter criteria.")
        return

    # Check for multi-family routing divergence
    if vsm.metadata.get("has_divergent_routes") and (not fam_filter or fam_filter == "ALL"):
        st.warning("⚠️ Multi-Family Routing Alert: Distinct product families follow divergent process sequences. Select a specific Product Family filter above to inspect accurate family-level Value Stream Maps.")

    # Executive Summary Cards
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Lead Time", format_numeric_value(vsm.timeline.total_lead_time_minutes, 1, suffix=" min", none_label="Unavailable"))
    c2.metric("Active Processing", format_numeric_value(vsm.timeline.total_active_processing_minutes, 1, suffix=" min", none_label="Unavailable"))
    c3.metric("Elapsed Gap / Est. Buffer", format_numeric_value(vsm.timeline.total_waiting_time_minutes, 1, suffix=" min", none_label="Unavailable"))
    pce_txt = format_pct_value(vsm.timeline.pce_pct, 1, none_label="Unverified")
    c4.metric("Process Cycle Efficiency", pce_txt)

    # Render Visual Diagram
    st.markdown("#### 🔄 Visual Current-State Material Flow & Timeline Ladder")
    html_diagram = generate_vsm_html_diagram(vsm)
    st.html(html_diagram)

    # Bottleneck Findings Section (Process Pace-Makers & Flow Constraints)
    st.markdown("---")
    st.markdown("#### ⏱️ Process Pace-Makers & Flow Constraints")
    if vsm.bottlenecks:
        b_records = []
        for b in vsm.bottlenecks:
            # Explicit status distinction
            if b.category == "CAPACITY_CONSTRAINT":
                flow_status = "CONFIRMED CAPACITY CONSTRAINT"
            elif b.category == "CYCLE_TIME_PACER":
                flow_status = "PACE-MAKER CANDIDATE"
            elif b.category == "SECONDARY_PACE_MAKER":
                flow_status = "SECONDARY PACE-MAKER CANDIDATE"
            elif b.category == "QUEUE_ACCUMULATION":
                flow_status = "ELAPSED GAP ACCUMULATION"
            elif b.category == "HIGH_VARIABILITY_RISK":
                flow_status = "HIGH VARIABILITY RISK"
            elif b.category == "WASTE_DOMINATED":
                flow_status = "WASTE CONCENTRATION"
            elif b.category == "REPEATED_OPERATION":
                flow_status = "REPEATED OPERATION CHURN"
            else:
                flow_status = b.category

            b_records.append({
                "Status": flow_status,
                "Activity": b.activity,
                "Category": b.category,
                "Metric": b.metric_name,
                "Observed": format_numeric_value(b.observed_value, 1, none_label="N/A"),
                "Baseline": format_numeric_value(b.comparison_baseline, 1, none_label="N/A"),
                "Evidence Level": b.evidence_level.value,
                "Evidence Type": b.evidence_type,
                "Sample (Obs/Min)": f"{b.sample_size_observed}/{b.min_sample_required}",
                "Reason": b.reason,
                "Limitation": b.interpretation_limitation,
                "Lean Investigation": b.recommended_investigation,
            })
        st.dataframe(pd.DataFrame(b_records), width="stretch", hide_index=True)
    else:
        st.success("✅ No pace-makers or severe statistical bottlenecks flagged for the current view.")

    # Process Node Drill-down
    st.markdown("---")
    st.markdown("#### 🔍 Process Node Detailed Drill-Down")
    node_names = [f"Step {n.step_index}: {n.activity}" for n in vsm.nodes]
    selected_node_idx = st.selectbox(
        "Select Process Node to Inspect",
        options=range(len(node_names)),
        format_func=lambda i: node_names[i],
        key="select_drilldown_node_vsm",
    )

    if 0 <= selected_node_idx < len(vsm.nodes):
        node = vsm.nodes[selected_node_idx]
        d1, d2, d3 = st.columns(3)
        with d1:
            st.markdown(f"**Activity:** `{node.activity}`")
            st.markdown(f"**Sequence Step:** {node.step_index}")
            st.markdown(f"**Dominant Class:** `{node.dominant_classification}`")
            st.markdown(f"**Orders Processed:** {node.order_count}")
            st.markdown(f"**Total Events:** {node.observation_count}")
            st.markdown(f"**Repeated Operation:** {'Yes (Loop/Churn)' if node.is_repeated else 'No'}")
        with d2:
            st.markdown(f"**Mean Cycle Time:** {format_numeric_value(node.mean_processing_time, 2, suffix=' min', none_label='N/A')}")
            st.markdown(f"**Median Cycle Time:** {format_numeric_value(node.median_processing_time, 2, suffix=' min', none_label='N/A')}")
            std_s = format_numeric_value(node.std_processing_time, 2, suffix=" min", none_label="N/A")
            st.markdown(f"**Std Dev:** {std_s}")
            setup_s = format_numeric_value(node.setup_time_minutes, 2, suffix=" min", none_label="None identified")
            st.markdown(f"**Setup Time:** {setup_s}")
            st.markdown("**Uptime / Availability:** *Unmeasured (No Machine Telemetry)*")
        with d3:
            st.markdown(f"**Value Added (VA):** {format_numeric_value(node.va_time_minutes, 1, suffix=' min', none_label='N/A')}")
            st.markdown(f"**Necessary Non-VA (NNVA):** {format_numeric_value(node.nnva_time_minutes, 1, suffix=' min', none_label='N/A')}")
            st.markdown(f"**Non-Value Added (NVA):** {format_numeric_value(node.nva_time_minutes, 1, suffix=' min', none_label='N/A')}")
            st.markdown(f"**Unverified (UNKNOWN):** {format_numeric_value(node.unknown_time_minutes, 1, suffix=' min', none_label='N/A')}")
            mach_s = ", ".join(node.assigned_machines) if node.assigned_machines else "Unassigned"
            st.markdown(f"**Assigned Machines:** {mach_s}")
            op_s = ", ".join(node.assigned_operators) if node.assigned_operators else "Unassigned"
            st.markdown(f"**Assigned Operators:** {op_s}")

        if node.measurement_basis:
            st.caption("**Research Provenance:** " + " | ".join(f"**{k}**: {v}" for k, v in node.measurement_basis.items()))

    # Inter-process queues and elapsed gaps table
    with st.expander("📦 Inter-Process Buffers & Calculated Elapsed Gaps"):
        if vsm.transitions:
            t_records = [
                {
                    "From Step": f"{t.from_step_index}. {t.from_activity}",
                    "To Step": f"{t.to_step_index}. {t.to_activity}",
                    "Mean Elapsed Gap (min)": format_numeric_value(t.mean_waiting_time_minutes, 1, none_label="N/A"),
                    "Median Elapsed Gap (min)": format_numeric_value(t.median_waiting_time_minutes, 1, none_label="N/A"),
                    "Gap Status": t.inventory_status,
                    "Orders Observed": t.order_count,
                }
                for t in vsm.transitions
            ]
            st.dataframe(pd.DataFrame(t_records), width="stretch", hide_index=True)
        else:
            st.info("Single process node; no inter-process transitions.")


def render_future_state_tab(results: ManufacturingProcessResults) -> None:
    """Render Future-State Value Stream Mapping and Improvement Simulation section."""
    if _require_authenticated_session() is None:
        return
    st.subheader("🔮 4. Future-State VSM & Improvement Simulation")

    st.markdown("""
    **Deterministic Lean Manufacturing Simulation Engine**: Model proposed process cycle-time reductions,
    SMED setup compression, and queue transit buffer reductions. Directly compares simulated future-state
    metrics against the observed current-state baseline.
    """)

    # Badges for clear visual separation
    st.markdown("""
    <div style="display: flex; gap: 10px; margin-bottom: 12px;">
        <span style="background: #e9ecef; color: #495057; border: 1px solid #ced4da; padding: 4px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">CURRENT STATE — OBSERVED</span>
        <span style="background: #cce5ff; color: #004085; border: 1px solid #b8daff; padding: 4px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">FUTURE STATE — SIMULATED</span>
        <span style="background: #d4edda; color: #155724; border: 1px solid #c3e6cb; padding: 4px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">IMPROVEMENT — ESTIMATED</span>
    </div>
    """, unsafe_allow_html=True)

    if results.classified_events is None or results.classified_events.empty:
        st.info("No event records available to run simulation.")
        return

    # Baseline VSM Generation
    generator = CurrentStateVSMGenerator()
    current_vsm = generator.generate_current_state_vsm(results.classified_events)

    if not current_vsm.nodes:
        st.warning("⚠️ No valid process nodes available for future-state simulation.")
        return

    # 1. Current State Baseline Display
    st.markdown("##### 📌 Current-State Baseline Reference")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Lead Time (Observed)", format_numeric_value(current_vsm.timeline.total_lead_time_minutes, 1, suffix=" min", none_label="Unavailable"))
    c2.metric("Active Processing (Observed)", format_numeric_value(current_vsm.timeline.total_active_processing_minutes, 1, suffix=" min", none_label="Unavailable"))
    c3.metric("Elapsed Gap / Buffer (Observed)", format_numeric_value(current_vsm.timeline.total_waiting_time_minutes, 1, suffix=" min", none_label="Unavailable"))
    pce_b = format_pct_value(current_vsm.timeline.pce_pct, 1, none_label="Unverified")
    c4.metric("PCE (Observed)", pce_b)

    st.markdown("---")

    # In-memory scenarios initialization
    sim_engine = FutureStateSimulator()
    if "simulation_scenarios" not in st.session_state:
        base_input = SimulationScenarioInput("Baseline: Observed", description="Observed baseline without improvements.")
        base_future = sim_engine.simulate_future_state(current_vsm, base_input, results.classified_events)
        st.session_state["simulation_scenarios"] = {"Baseline: Observed": base_future}
        st.session_state["active_future_vsm"] = base_future

    # 2. Scenario Setup Controls
    st.markdown("##### ⚙️ Configure Improvement Scenario")
    col_s1, col_s2 = st.columns([2, 1])
    with col_s1:
        scenario_preset = st.selectbox(
            "Scenario Selection / Target",
            options=[
                "Scenario A: Kaizen Pacer Cycle-Time Reduction",
                "Scenario B: SMED & Logistics Buffer Compression",
                "Custom Scenario",
            ],
            index=0,
            key="select_future_scenario_preset",
        )
    with col_s2:
        scenario_title = st.text_input("Scenario Display Name", value=scenario_preset, key="input_future_scenario_title")

    # Process Reductions Controls
    proc_assumptions: Dict[str, ProcessImprovementAssumption] = {}
    with st.expander("🛠️ Process Cycle-Time & Setup-Time Reductions", expanded=True):
        st.caption("Specify hypothetical reduction percentages for discrete operations (0% - 100%).")
        for node in current_vsm.nodes:
            c_a, c_b, c_c = st.columns([2, 1, 1])
            with c_a:
                setup_note = f" | Setup: {format_numeric_value(node.setup_time_minutes, 1, suffix='m')}" if _is_valid_finite_number(node.setup_time_minutes) else ""
                st.markdown(f"**Step {node.step_index}: {node.activity}** (`{node.dominant_classification}`, Base: **{format_numeric_value(node.mean_processing_time, 1, suffix='m', none_label='N/A')}**{setup_note})")
            with c_b:
                ct_val = st.slider(
                    f"Cycle Red %",
                    min_value=0.0,
                    max_value=100.0,
                    value=20.0 if ("Scenario A" in scenario_preset and node.is_bottleneck_candidate) else 0.0,
                    step=5.0,
                    key=f"slider_ct_{node.step_index}_{node.activity}",
                )
            with c_c:
                st_val = st.slider(
                    f"Setup Red %",
                    min_value=0.0,
                    max_value=100.0,
                    value=50.0 if ("Scenario B" in scenario_preset and (node.setup_time_minutes is not None or "setup" in node.activity.lower())) else 0.0,
                    step=5.0,
                    key=f"slider_st_{node.step_index}_{node.activity}",
                )
            if ct_val > 0.0 or st_val > 0.0:
                proc_assumptions[node.activity] = ProcessImprovementAssumption(
                    activity=node.activity,
                    cycle_time_reduction_pct=ct_val,
                    setup_time_reduction_pct=st_val,
                )

    # Elapsed Gap Reductions Controls
    trans_assumptions: List[TransitionImprovementAssumption] = []
    with st.expander("📦 Inter-Process Elapsed Gap / Buffer Reductions", expanded=True):
        st.caption("Specify hypothetical reduction percentages for transit buffers and elapsed gaps.")
        if current_vsm.transitions:
            for idx, trans in enumerate(current_vsm.transitions):
                c_t1, c_t2 = st.columns([2, 2])
                with c_t1:
                    w_disp = format_numeric_value(trans.mean_waiting_time_minutes, 1, suffix="m", none_label="Unmeasured")
                    st.markdown(f"**{trans.from_activity} ➔ {trans.to_activity}** (Base Gap: **{w_disp}**)")
                with c_t2:
                    default_w = 40.0 if "Scenario B" in scenario_preset else 0.0
                    w_val = st.slider(
                        "Gap Red %",
                        min_value=0.0,
                        max_value=100.0,
                        value=default_w,
                        step=5.0,
                        key=f"slider_queue_{idx}_{trans.from_activity}_{trans.to_activity}",
                    )
                if w_val > 0.0:
                    trans_assumptions.append(TransitionImprovementAssumption(
                        from_activity=trans.from_activity,
                        to_activity=trans.to_activity,
                        waiting_time_reduction_pct=w_val,
                    ))
        else:
            st.info("Single process sequence; no inter-process transitions.")

    # Takt Time Controls
    with st.expander("⏱️ Customer Demand & Takt-Time Pacing (Optional)"):
        c_k1, c_k2 = st.columns(2)
        with c_k1:
            avail_min = st.number_input("Available Production Time (min/shift)", min_value=0.0, value=480.0, step=30.0, key="input_takt_available_minutes")
        with c_k2:
            demand_units = st.number_input("Customer Demand (units/shift)", min_value=0.0, value=12.0, step=1.0, key="input_takt_demand_units")

        takt_params: Optional[DemandTaktParameters] = None
        if avail_min > 0 and demand_units > 0:
            takt_params = DemandTaktParameters(available_operating_minutes=avail_min, customer_demand_units=demand_units)
            st.info(f"Target Customer Takt Time: **{format_numeric_value(takt_params.takt_time_minutes, 1, suffix=' minutes/unit', none_label='Unavailable')}**")

    # Simulation Trigger
    if st.button("🔮 Run Future-State Simulation", type="primary", key="btn_run_simulation", width="stretch"):
        scenario_input = SimulationScenarioInput(
            scenario_name=scenario_title,
            description="Simulated future-state projection",
            process_improvements=proc_assumptions,
            transition_improvements=trans_assumptions,
            takt_parameters=takt_params,
        )
        simulated_vsm = sim_engine.simulate_future_state(
            current_vsm=current_vsm,
            assumptions=scenario_input,
            events_df=results.classified_events,
        )
        st.session_state["simulation_scenarios"][scenario_title] = simulated_vsm
        st.session_state["active_future_vsm"] = simulated_vsm
        st.success(f"✅ Future-state simulation completed for '{scenario_title}'!")

    active_vsm: FutureStateVSM = st.session_state.get("active_future_vsm", st.session_state["simulation_scenarios"]["Baseline: Observed"])

    # 3. Simulated KPI Summary
    st.markdown("---")
    st.markdown(f"#### 📊 Simulated Performance Comparison: `{active_vsm.scenario_name}`")
    tl = active_vsm.timeline

    m1, m2, m3, m4 = st.columns(4)
    lt_delta = (
        f"-{format_numeric_value(tl.lead_time_reduction_minutes, 1, suffix=' min')} "
        f"(-{format_pct_value(tl.lead_time_reduction_pct, 1, none_label='N/A')})"
        if _is_valid_finite_number(tl.lead_time_reduction_minutes) and tl.lead_time_reduction_minutes > 0
        else ("0.0 min" if _is_valid_finite_number(tl.lead_time_reduction_minutes) else None)
    )
    m1.metric("Simulated Lead Time", format_numeric_value(tl.simulated_lead_time_minutes, 1, suffix=" min", none_label="Unavailable"), delta=lt_delta, delta_color="inverse")

    act_delta = (
        f"-{format_numeric_value(tl.active_processing_reduction_minutes, 1, suffix=' min')}"
        if _is_valid_finite_number(tl.active_processing_reduction_minutes) and tl.active_processing_reduction_minutes > 0
        else ("0.0 min" if _is_valid_finite_number(tl.active_processing_reduction_minutes) else None)
    )
    m2.metric("Active Processing", format_numeric_value(tl.simulated_active_processing_minutes, 1, suffix=" min", none_label="Unavailable"), delta=act_delta, delta_color="inverse")

    wait_delta = (
        f"-{format_numeric_value(tl.waiting_time_reduction_minutes, 1, suffix=' min')}"
        if _is_valid_finite_number(tl.waiting_time_reduction_minutes) and tl.waiting_time_reduction_minutes > 0
        else ("0.0 min" if _is_valid_finite_number(tl.waiting_time_reduction_minutes) else None)
    )
    m3.metric("Elapsed Gap / Buffer", format_numeric_value(tl.simulated_waiting_time_minutes, 1, suffix=" min", none_label="Unavailable"), delta=wait_delta, delta_color="inverse")

    pce_txt = format_pct_value(tl.simulated_pce_pct, 1, none_label="Unverified")
    pce_delta = (
        f"+{format_pct_value(tl.pce_improvement_percentage_points, 1)}"
        if _is_valid_finite_number(tl.pce_improvement_percentage_points) and tl.pce_improvement_percentage_points > 0
        else None
    )
    m4.metric("Simulated PCE", pce_txt, delta=pce_delta)

    # 4. Future-State HTML Diagram
    st.markdown("#### 🔄 Visual Future-State Material Flow & Timeline Ladder")
    future_html = generate_future_state_vsm_html_diagram(active_vsm)
    st.html(future_html)

    # 5. Bottleneck Analysis Comparison
    st.markdown("---")
    st.markdown("#### 🚨 Remaining Pacing Bottlenecks & Takt Gaps")
    if active_vsm.remaining_bottlenecks:
        b_rows = []
        for b in active_vsm.remaining_bottlenecks:
            b_rows.append({
                "Activity": b.activity,
                "Category": b.category,
                "Simulated Value (m)": format_numeric_value(b.observed_value, 1, none_label="N/A"),
                "Baseline (m)": format_numeric_value(b.comparison_baseline, 1, none_label="N/A"),
                "Evidence Type": b.evidence_type,
                "Limitation": b.interpretation_limitation,
                "Lean Recommendation": b.recommended_investigation,
            })
        st.dataframe(pd.DataFrame(b_rows), width="stretch", hide_index=True)
    else:
        st.success("✅ No pacing bottlenecks or takt-time exceedances flagged in this simulated scenario.")

    # 6. Multi-Scenario Comparison Matrix
    all_scenarios = list(st.session_state["simulation_scenarios"].values())
    if len(all_scenarios) > 1:
        st.markdown("---")
        st.markdown("#### 📋 Multi-Scenario Comparison Matrix")
        comp_res = compare_scenarios(all_scenarios)
        st.dataframe(comp_res.comparison_table, width="stretch", hide_index=True)

    # 7. Assumptions & Limitations Notice
    st.caption("**Simulation Assumptions & Limitations:** " + " | ".join(active_vsm.assumptions_and_limitations))


def render_analytics_tab(results: ManufacturingProcessResults) -> None:
    """Display Lean value classification, VSM KPIs, and statistical metrics."""
    if _require_authenticated_session() is None:
        return
    st.subheader("📊 3. Manufacturing Process Intelligence")

    # Executive VSM KPI Cards
    plant_sum = results.plant_summary
    if plant_sum:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Orders Analyzed", plant_sum.get("total_orders_analyzed", 0))
        c2.metric("Mean Lead Time", format_numeric_value(plant_sum.get("mean_lead_time_minutes"), 1, suffix=" min", none_label="Unavailable"))
        c3.metric("Active Processing", format_numeric_value(plant_sum.get("mean_active_processing_minutes"), 1, suffix=" min", none_label="Unavailable"))

        pce = plant_sum.get("mean_order_pce_pct")
        pce_display = format_pct_value(pce, 1, none_label="N/A (Pending Spec)")
        c4.metric("Process Cycle Efficiency", pce_display)

    st.markdown("---")

    col_left, col_right = st.columns([1, 1])

    with col_left:
        st.markdown("#### Lean Value Stream Breakdown")
        cls_df = build_classification_chart_data(results.classified_events)
        st.dataframe(cls_df, width="stretch", hide_index=True)

        st.caption("""
        - **VA (Value Added)**: Customer-valued transformation fulfilling specifications.
        - **NNVA (Necessary Non-Value Added)**: Regulatory, quality, or setup requirements.
        - **NVA (Non-Value Added)**: Pure waste (e.g. unauthorized rework, defect sorting).
        - **UNKNOWN**: Unverified baseline operations pending engineering review.
        """)

    with col_right:
        st.markdown("#### Plant Timing Aggregates")
        if plant_sum:
            mean_lt = plant_sum.get("mean_lead_time_minutes")
            total_orders_n = plant_sum.get("total_orders_analyzed")
            total_lt_all = (
                float(mean_lt) * float(total_orders_n)
                if _is_valid_finite_number(mean_lt) and _is_valid_finite_number(total_orders_n)
                else None
            )
            va_m = plant_sum.get("total_va_minutes")
            nnva_m = plant_sum.get("total_nnva_minutes")
            nva_m = plant_sum.get("total_nva_minutes")
            unk_m = plant_sum.get("total_unknown_minutes")
            total_proc_all = (
                float(va_m) + float(nnva_m) + float(nva_m) + float(unk_m)
                if all(_is_valid_finite_number(v) for v in (va_m, nnva_m, nva_m, unk_m))
                else None
            )
            timing_data = {
                "Metric": [
                    "Total Lead Time (All Orders)",
                    "Total Processing Time",
                    "Total Value-Added (VA) Time",
                    "Total Necessary Non-VA (NNVA) Time",
                    "Total Non-Value-Added (NVA) Time",
                    "Total Unverified / UNKNOWN Time",
                ],
                "Minutes": [
                    format_numeric_value(total_lt_all, 1, none_label="Unavailable"),
                    format_numeric_value(total_proc_all, 1, none_label="Unavailable"),
                    format_numeric_value(va_m, 1, none_label="Unavailable"),
                    format_numeric_value(nnva_m, 1, none_label="Unavailable"),
                    format_numeric_value(nva_m, 1, none_label="Unavailable"),
                    format_numeric_value(unk_m, 1, none_label="Unavailable"),
                ],
            }
            st.dataframe(pd.DataFrame(timing_data), width="stretch", hide_index=True)

    st.markdown("---")
    st.markdown("#### Activity Descriptive Statistics & Outlier Identification")
    if not results.activity_statistics.empty:
        st.dataframe(results.activity_statistics, width="stretch")
    else:
        st.info("No activity statistics available.")


def render_visualizations_tab(results: ManufacturingProcessResults) -> None:
    """Render interactive charts using Altair and Streamlit native visualizations."""
    if _require_authenticated_session() is None:
        return
    st.subheader("📈 4. Visual Process Analytics")

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("##### Lean Classification Distribution")
        cls_data = build_classification_chart_data(results.classified_events)
        if not cls_data.empty:
            chart_cls = (
                alt.Chart(cls_data)
                .mark_bar(cornerRadius=4)
                .encode(
                    x=alt.X("Classification:N", sort=["VA", "NNVA", "NVA", "UNKNOWN"]),
                    y=alt.Y("Count:Q", title="Event Count"),
                    color=alt.Color(
                        "Classification:N",
                        scale=alt.Scale(
                            domain=["VA", "NNVA", "NVA", "UNKNOWN"],
                            range=["#28a745", "#ffc107", "#dc3545", "#6c757d"],
                        ),
                        legend=None,
                    ),
                    tooltip=["Classification", "Count", "Percentage"],
                )
                .properties(height=320)
            )
            st.altair_chart(chart_cls, width="stretch")

    with col2:
        st.markdown("##### Cycle Time by Activity (Total Minutes)")
        act_data = build_activity_time_chart_data(results.classified_events)
        if not act_data.empty:
            chart_act = (
                alt.Chart(act_data.head(10))
                .mark_bar(cornerRadius=4)
                .encode(
                    x=alt.X("Total_Duration_Min:Q", title="Total Processing (Minutes)"),
                    y=alt.Y("Activity:N", sort="-x", title="Activity"),
                    color=alt.Color("Mean_Duration_Min:Q", scale=alt.Scale(scheme="blues"), title="Mean (m)"),
                    tooltip=["Activity", "Mean_Duration_Min", "Total_Duration_Min", "Event_Count"],
                )
                .properties(height=320)
            )
            st.altair_chart(chart_act, width="stretch")

    st.markdown("---")

    # Lead Time vs Processing Time Across Orders
    st.markdown("##### Order Lead Time vs Active Processing Time")
    kpi_chart_data = build_lead_vs_va_chart_data(results.order_kpis)
    if not kpi_chart_data.empty:
        chart_orders = (
            alt.Chart(kpi_chart_data.head(25))
            .mark_bar(opacity=0.8)
            .encode(
                x=alt.X("Order:N", title="Production Order"),
                y=alt.Y("Lead_Time_Min:Q", title="Minutes"),
                color=alt.value("#17a2b8"),
                tooltip=["Order", "Lead_Time_Min", "Processing_Time_Min", "PCE_Pct"],
            )
            .properties(height=280)
        )
        st.altair_chart(chart_orders, width="stretch")


def render_research_evaluation_tab(results: Optional[ManufacturingProcessResults] = None) -> None:
    """Render Scientific Research Evaluation and Experimental Validation Benchmarks."""
    if _require_authenticated_session() is None:
        return
    st.subheader("🔬 5. Research Evaluation & Experimental Validation")

    st.markdown("""
    **Scientific Verification Framework**: Benchmark the reliability, statistical precision,
    robustness, and sensitivity of the SE-AI-VSM pipeline across independent test vectors and
    ground-truth annotations.
    """)

    # Scientific Provenance Banners
    st.markdown("""
    <div style="display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px;">
        <span style="background: #e3f2fd; color: #0d47a1; border: 1px solid #bbdefb; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">SYNTHETIC BENCHMARK</span>
        <span style="background: #fff3e0; color: #e65100; border: 1px solid #ffe0b2; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">SYNTHETIC REFERENCE LABELS</span>
        <span style="background: #fce4ec; color: #880e4f; border: 1px solid #f8bbd0; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">EXPERT REVIEW PENDING</span>
        <span style="background: #e8f5e9; color: #1b5e20; border: 1px solid #c8e6c9; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">INDEPENDENTLY EXPERT-ANNOTATED</span>
        <span style="background: #efebe9; color: #4e342e; border: 1px solid #d7ccc8; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">REAL INDUSTRIAL DATA</span>
        <span style="background: #ede7f6; color: #4a148c; border: 1px solid #d1c4e9; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold;">UNVERIFIED DATA</span>
    </div>
    """, unsafe_allow_html=True)

    # Run / Cache Research Benchmark
    if "research_bundle" not in st.session_state or st.button("🔄 Re-run Complete Research Evaluation Suite", key="btn_rerun_research"):
        try:
            with st.spinner("Executing Experimental Validation against Research Benchmarks..."):
                bundle = run_complete_research_benchmark()
        except Exception:
            bundle = run_complete_research_benchmark()
        st.session_state["research_bundle"] = bundle

    bundle: ResearchEvaluationBundle = st.session_state["research_bundle"]

    # 1. Executive Research Summary Cards
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Ingestion Accuracy", format_pct_value(bundle.ingestion_metrics.validation_accuracy_pct, 1, none_label="Unavailable"))
    c2.metric("Classification Weighted F1", format_numeric_value(bundle.classification_metrics.weighted_f1, 3, none_label="Unavailable"))
    c3.metric("KPI Mean Abs Error (MAE)", format_numeric_value(bundle.kpi_evaluation.mean_absolute_error, 4, suffix="m", none_label="Unavailable"))
    c4.metric("Exact Mathematical Matches", f"{bundle.kpi_evaluation.exact_match_count}/{bundle.kpi_evaluation.total_metrics_compared}")

    st.markdown("---")

    # Tabs inside research evaluation
    tab_cls, tab_kpi, tab_vsm_eval, tab_sens, tab_ingest = st.tabs([
        "🏷️ Value Classification",
        "📐 KPI Calculation Error",
        "🗺️ VSM & Sequence Discovery",
        "📊 Sensitivity & Robustness",
        "🛡️ Data Ingestion Hygiene",
    ])

    with tab_cls:
        st.markdown("##### Multi-Class Confusion Matrix (Synthetic Reference Labels — Pending Expert Review)")
        st.caption("Rows: Reference Labels | Columns: SE-AI-VSM Classifier Predictions")
        st.dataframe(bundle.classification_metrics.confusion_matrix, width="stretch")

        st.markdown("##### Per-Class Performance Breakdown (4-Class Support Guarantee)")
        cls_rows = []
        for c in bundle.classification_metrics.confusion_matrix.index:
            cls_rows.append({
                "Lean Class": c,
                "Precision": format_numeric_value(bundle.classification_metrics.per_class_precision.get(c), 3, none_label="N/A"),
                "Recall": format_numeric_value(bundle.classification_metrics.per_class_recall.get(c), 3, none_label="N/A"),
                "F1-Score": format_numeric_value(bundle.classification_metrics.per_class_f1.get(c), 3, none_label="N/A"),
                "Support (Actual Count)": bundle.classification_metrics.per_class_support.get(c, 0),
            })
        st.dataframe(pd.DataFrame(cls_rows), width="stretch", hide_index=True)

        col_m1, col_m2, col_m3, col_m4 = st.columns(4)
        overall_acc_pct = (
            bundle.classification_metrics.accuracy * 100.0
            if _is_valid_finite_number(bundle.classification_metrics.accuracy)
            else None
        )
        col_m1.markdown(f"**Overall Accuracy:** `{format_pct_value(overall_acc_pct, 1, none_label='Unavailable')}`")
        col_m2.markdown(f"**Known Class Accuracy:** `{format_pct_value(bundle.classification_metrics.known_accuracy_pct, 1, none_label='Unavailable')}`")
        col_m3.markdown(f"**Coverage Rate:** `{format_pct_value(bundle.classification_metrics.coverage_rate_pct, 1, none_label='Unavailable')}`")
        col_m4.markdown(f"**Unclassified Predictions:** `{bundle.classification_metrics.unclassified_prediction_count}`")

        c_info1, c_info2 = st.columns(2)
        c_info1.info(f"ℹ️ **Reference UNKNOWN Count:** `{bundle.classification_metrics.reference_unknown_count}` | **Missing Reference Labels:** `{bundle.classification_metrics.missing_reference_count}`")
        c_info2.info("ℹ️ **Scientific Integrity**: Reference UNKNOWN, predicted UNKNOWN, missing reference, and unclassified predictions are tracked as four separate concepts.")

    with tab_kpi:
        st.markdown("##### Reference vs Calculated KPI Error Analysis")
        st.caption("Evaluated on 7-step transmission shaft benchmark (`01_sequential_manufacturing.csv`).")
        if bundle.kpi_evaluation.metrics:
            kpi_rows = []
            for m in bundle.kpi_evaluation.metrics.values():
                rel_pct_val = (
                    m.relative_error * 100.0
                    if _is_valid_finite_number(m.relative_error)
                    else None
                )
                rel_str = format_pct_value(rel_pct_val, 2, none_label="N/A (Ref=0)")
                unit_sfx = f" {m.unit}" if m.unit else ""
                kpi_rows.append({
                    "Metric": m.metric_name,
                    "Calculated": format_numeric_value(m.calculated_value, 2, suffix=unit_sfx, none_label="Unavailable"),
                    "Reference (Expected)": format_numeric_value(m.reference_value, 2, suffix=unit_sfx, none_label="Unavailable"),
                    "Absolute Error": format_numeric_value(m.absolute_error, 4, suffix=unit_sfx, none_label="Unavailable"),
                    "Relative Error": rel_str,
                    "Exact Match?": "✅ Exact" if m.is_mathematically_exact else "❌ Error",
                })
            st.dataframe(pd.DataFrame(kpi_rows), width="stretch", hide_index=True)

            k1, k2 = st.columns(2)
            k1.metric("Mean Absolute Error (MAE)", format_numeric_value(bundle.kpi_evaluation.mean_absolute_error, 4, suffix=" min", none_label="Unavailable"))
            k2.metric("Root Mean Squared Error (RMSE)", format_numeric_value(bundle.kpi_evaluation.root_mean_squared_error, 4, suffix=" min", none_label="Unavailable"))

        if bundle.independent_kpi_references:
            st.markdown("##### Standalone Independent Reference KPI Calculations")
            st.caption("Computed independently from first principles without calling production KPI engines.")
            indep_rows = [r.to_dict() for r in bundle.independent_kpi_references.values()]
            st.dataframe(pd.DataFrame(indep_rows), width="stretch", hide_index=True)

    with tab_vsm_eval:
        st.markdown("##### VSM Sequence Discovery & Bottleneck Benchmark Evaluations")
        if bundle.vsm_evaluations:
            vsm_rows = []
            for v in bundle.vsm_evaluations:
                seq_none_label = (
                    "Unavailable (Pending Review)"
                    if getattr(v, "sequence_status", None) == "UNAVAILABLE_PENDING_EXPERT_REVIEW"
                    else "Unavailable"
                )
                vsm_rows.append({
                    "Benchmark Dataset": v.scenario_id,
                    "Sequence Accuracy": format_pct_value(v.sequence_accuracy_pct, 1, none_label=seq_none_label),
                    "Operations (Obs/Exp)": f"{v.process_count_observed}/{v.process_count_expected}",
                    "Routing Divergence Detected?": "✅ Yes" if v.routing_divergence_correctly_flagged else "❌ No",
                    "Bottleneck Matched?": "✅ Yes" if v.primary_bottleneck_matched else "❌ No",
                    "Expected Bottleneck": v.expected_bottleneck,
                    "Observed Bottleneck": v.observed_bottleneck,
                    "Lead Time Delta (m)": format_numeric_value(v.lead_time_absolute_error, 1, none_label="Unavailable"),
                })
            st.dataframe(pd.DataFrame(vsm_rows), width="stretch", hide_index=True)

    with tab_sens:
        st.markdown("##### Empirical Missing-Timestamp Sensitivity Evaluation")
        st.caption("5 distinct real-world empirical conditions evaluated across ingestion, derivation quality, and PCE eligibility.")
        if bundle.missing_timestamp_sensitivity:
            sens_cases_df = pd.DataFrame([m.to_dict() for m in bundle.missing_timestamp_sensitivity])
            st.dataframe(sens_cases_df, width="stretch", hide_index=True)

        st.markdown("##### Parameterized Sensitivity & Robustness Suite")
        st.caption("Evaluates system stability under Gaussian duration noise, missing timestamps, and queue scaling.")
        if bundle.sensitivity_records:
            sens_df = pd.DataFrame([s.to_dict() for s in bundle.sensitivity_records])
            st.dataframe(sens_df, width="stretch", hide_index=True)

    with tab_ingest:
        st.markdown("##### Ingestion Engine Hygiene Benchmark (`05_noisy_inconsistent_records.csv`)")
        im = bundle.ingestion_metrics
        st.dataframe(pd.DataFrame([{
            "Total Evaluated": im.total_records,
            "Correctly Accepted": im.correctly_accepted,
            "Correctly Rejected": im.correctly_rejected,
            "Validation Accuracy": format_pct_value(im.validation_accuracy_pct, 1, none_label="Unavailable"),
            "Error Rate": format_pct_value(im.validation_error_rate_pct, 1, none_label="Unavailable"),
            "Quality Warnings": im.warning_count,
            "Missing Values": im.missing_value_count,
            "Provenance": im.provenance,
        }]), width="stretch", hide_index=True)
        st.info("ℹ️ **Independent Verification**: Ingestion validation benchmark is verified against hand-verified record-level expectations (`SYNTHETIC_INGESTION_TEST_EXPECTATIONS`) independent of the classifier.")

    st.markdown("---")
    st.markdown("##### 📥 Export Reproducible Research Artifacts")
    excel_research = export_research_evaluation_excel(bundle)
    st.download_button(
        label="📗 Download Complete Research Evaluation Report (Excel .xlsx)",
        data=excel_research,
        file_name="SE_AI_VSM_Research_Evaluation_Report.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="download_research_report_excel",
        width="stretch",
    )


def render_export_tab(results: ManufacturingProcessResults) -> None:
    """Provide CSV and Excel download options for all generated artifacts."""
    if _require_authenticated_session() is None:
        return
    st.subheader("💾 5. Export Reports & Analysis")

    st.markdown("Download all validated datasets, Lean audit trails, and VSM metric summaries:")

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("#### Individual CSV Exports")
        # 1. Validated Events
        csv_events = prepare_export_csv(results.classified_events)
        st.download_button(
            label="📥 Download Classified Events (CSV)",
            data=csv_events,
            file_name="classified_events.csv",
            mime="text/csv",
            key="download_classified_events_csv",
            width="stretch",
        )

        # 2. Order VSM KPIs
        csv_kpis = prepare_export_csv(results.order_kpis)
        st.download_button(
            label="📥 Download Order VSM KPIs (CSV)",
            data=csv_kpis,
            file_name="order_vsm_kpis.csv",
            mime="text/csv",
            key="download_order_vsm_kpis_csv",
            width="stretch",
        )

        # 3. Activity Statistics
        csv_stats = prepare_export_csv(results.activity_statistics)
        st.download_button(
            label="📥 Download Activity Statistics (CSV)",
            data=csv_stats,
            file_name="activity_statistics.csv",
            mime="text/csv",
            key="download_activity_statistics_csv",
            width="stretch",
        )

        # 4. VSM Process Nodes
        vsm_gen = CurrentStateVSMGenerator()
        vsm_obj = vsm_gen.generate_current_state_vsm(results.classified_events)
        vsm_nodes_df = pd.DataFrame([n.to_dict() for n in vsm_obj.nodes]) if vsm_obj.nodes else pd.DataFrame()
        vsm_bottlenecks_df = pd.DataFrame([b.to_dict() for b in vsm_obj.bottlenecks]) if vsm_obj.bottlenecks else pd.DataFrame()

        csv_vsm = prepare_export_csv(vsm_nodes_df)
        st.download_button(
            label="📥 Download VSM Process Nodes (CSV)",
            data=csv_vsm,
            file_name="vsm_process_nodes.csv",
            mime="text/csv",
            key="download_vsm_process_nodes_csv",
            width="stretch",
        )

        # 5. Future State Scenario Comparison Export (if simulated)
        sim_scenarios = st.session_state.get("simulation_scenarios", {})
        if sim_scenarios:
            all_scens = list(sim_scenarios.values())
            comp_res = compare_scenarios(all_scens)
            csv_comp = prepare_export_csv(comp_res.comparison_table)
            st.download_button(
                label="📥 Download Future Scenarios Comparison (CSV)",
                data=csv_comp,
                file_name="future_scenarios_comparison.csv",
                mime="text/csv",
                key="download_future_scenarios_csv",
                width="stretch",
            )

    with col2:
        st.markdown("#### Comprehensive Excel Workbook")
        excel_sheets = {
            "Classified Events": results.classified_events,
            "Order VSM KPIs": results.order_kpis,
            "Plant Summary": results.plant_summary_df,
            "Activity Statistics": results.activity_statistics,
            "VSM Process Nodes": vsm_nodes_df,
            "VSM Bottlenecks": vsm_bottlenecks_df,
            "Validation Log": pd.DataFrame([
                {"Row": r.row_index, "Severity": r.severity.value, "Field": r.field, "Issue": r.issue_type, "Message": r.message}
                for r in results.ingestion.report.records
            ]),
        }
        if "simulation_scenarios" in st.session_state and st.session_state["simulation_scenarios"]:
            all_scens = list(st.session_state["simulation_scenarios"].values())
            comp_res = compare_scenarios(all_scens)
            excel_sheets["Future Scenarios Comparison"] = comp_res.comparison_table
            active_scen = st.session_state.get("active_future_vsm")
            if active_scen:
                excel_sheets["Simulated VSM Nodes"] = pd.DataFrame([n.to_dict() for n in active_scen.nodes])

        excel_bytes = prepare_export_excel(excel_sheets)
        st.download_button(
            label="📗 Download Complete VSM Report (Excel .xlsx)",
            data=excel_bytes,
            file_name="SE_AI_VSM_Report.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="download_complete_vsm_report_excel",
            width="stretch",
        )

        st.markdown("#### Text Validation Summary")
        txt_summary = results.summary_text().encode("utf-8")
        st.download_button(
            label="📄 Download Validation Summary (TXT)",
            data=txt_summary,
            file_name="vsm_validation_summary.txt",
            mime="text/plain",
            key="download_vsm_validation_summary_txt",
            width="stretch",
        )


# =============================================================================
# 4. Offline Multi-User Authentication & Session UI
# =============================================================================

_AUTH_TOKEN_KEY = "_auth_session_token"
_AUTH_NOTICE_KEY = "_auth_status_notice"
_AUTH_SESSION_OWNER_KEY = "_auth_session_owner_id"
_SENSITIVE_WORKSPACE_KEYS = (
    "analysis_results",
    "uploaded_filename",
    "upload_manufacturing_file",
    "dataset_name",
    "mapping_select_case_id",
    "mapping_select_activity",
    "mapping_select_start_time",
    "mapping_select_end_time",
    "mapping_select_duration",
    "mapping_select_product_family",
    "mapping_select_machine_id",
    "mapping_select_operator_id",
    "filter_product_family_vsm",
    "filter_production_order_vsm",
    "select_drilldown_node_vsm",
    "simulation_scenarios",
    "active_future_vsm",
    "select_future_scenario_preset",
    "input_future_scenario_title",
    "input_takt_available_minutes",
    "input_takt_demand_units",
    "research_bundle",
    "target_tab",
    "main_dashboard_tabs",
    "load_notification",
    "mgmt_create_username",
    "mgmt_create_role",
    "mgmt_target_username",
    "mgmt_new_role",
    "mgmt_reset_username",
)
_SENSITIVE_WORKSPACE_PREFIXES = (
    "slider_ct_",
    "slider_st_",
    "slider_queue_",
    "spec_",
)
_EPHEMERAL_PASSWORD_KEYS = (
    "setup_bootstrap_secret",
    "setup_admin_password",
    "setup_admin_password_confirm",
    "login_password",
    "mgmt_create_password",
    "mgmt_create_password_confirm",
    "mgmt_reset_password",
    "mgmt_reset_password_confirm",
)
_LOGIN_FORM_INPUT_KEYS = (
    "login_username",
    "setup_admin_username",
)


def _get_auth_service() -> Union[AuthService, NamedPipeAuthClient]:
    """Select the configured store without retrying through another backend."""
    mode = get_auth_mode()
    if mode == "portable":
        return AuthService.portable()
    if mode == "direct":
        return AuthService()
    return NamedPipeAuthClient(pipe_name=get_auth_pipe_name())


def _clear_ephemeral_password_keys(*, exclude_keys: Tuple[str, ...] = ()) -> None:
    """Remove transient password widget values so secrets do not linger in session_state."""
    excluded = set(exclude_keys)
    for key in _EPHEMERAL_PASSWORD_KEYS:
        if key not in excluded:
            st.session_state.pop(key, None)


def _clear_sensitive_user_state(
    *,
    include_passwords: bool = True,
    include_login_inputs: bool = False,
    preserve_password_keys: Tuple[str, ...] = (),
) -> None:
    """Centralized cleanup of user-scoped workspace, upload, mapping, and secret state."""
    for key in _SENSITIVE_WORKSPACE_KEYS:
        st.session_state.pop(key, None)
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(_SENSITIVE_WORKSPACE_PREFIXES):
            st.session_state.pop(key, None)
    st.session_state.pop(_AUTH_SESSION_OWNER_KEY, None)
    if include_passwords:
        _clear_ephemeral_password_keys(exclude_keys=preserve_password_keys)
    if include_login_inputs:
        for key in _LOGIN_FORM_INPUT_KEYS:
            st.session_state.pop(key, None)


def _clear_workspace_session_state() -> None:
    """Backward-compatible wrapper clearing sensitive workspace and ephemeral secret state."""
    _clear_sensitive_user_state(include_passwords=True, include_login_inputs=False)


def _require_authenticated_session(
    auth_service: Optional[Union[AuthService, NamedPipeAuthClient]] = None,
) -> Optional[AuthenticatedSession]:
    """Server-side session validation helper blocking direct or unauthenticated rendering."""
    svc = auth_service if auth_service is not None else _get_auth_service()
    token = st.session_state.get(_AUTH_TOKEN_KEY)
    try:
        return svc.validate_session(token)
    except AuthServiceUnavailableError as err:
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(include_passwords=True, include_login_inputs=False)
        st.error(f"🔒 {err}")
        return None
    except AuthenticationError as err:
        had_token = bool(token)
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(include_passwords=True, include_login_inputs=False)
        if had_token:
            st.session_state[_AUTH_NOTICE_KEY] = str(err)
        st.error("🔒 Authentication required. Please sign in to access SE-AI-VSM.")
        return None


def render_service_unavailable_screen(detail: Optional[str] = None) -> None:
    """Render fail-closed diagnostic screen when the authentication service is unavailable."""
    _, col_center, _ = st.columns([1, 2, 1])
    with col_center:
        st.subheader("🔒 Authentication Service Unavailable")
        st.error(
            detail
            or "The local SE-AI-VSM authentication service is not running or unreachable."
        )
        if os.name != "nt":
            st.info("For a local installation run python portable.py setup once, then "
                    "python portable.py run. Managed accounts require the Windows service.")
            return
        st.info(
            "Access is blocked (fail-closed) to protect multi-user credentials and audit integrity. "
            "Ask a Windows Administrator to install and start the `SE_AI_VSM_Auth` Windows service "
            "using `scripts/install_auth_service.py`."
        )


def render_first_run_setup_screen(
    auth_service: Union[AuthService, NamedPipeAuthClient],
) -> None:
    """Render first-time administrator setup (requiring admin bootstrap secret in service mode)."""
    _, col_center, _ = st.columns([1, 2, 1])
    with col_center:
        st.subheader("🔐 Initial Administrator Setup")
        require_bootstrap_secret = (
            isinstance(auth_service, NamedPipeAuthClient) or auth_service.has_bootstrap_secret()
        )
        if require_bootstrap_secret and not auth_service.has_bootstrap_secret():
            st.error(
                "Initial administrator setup cannot proceed: no one-time bootstrap secret "
                "has been provisioned by a Windows Administrator."
            )
            st.info(
                "Ask a Windows Administrator to run the privileged service installation script "
                "and supply the generated one-time bootstrap secret."
            )
            return

        st.info(
            "No local administrator account exists yet. Create the initial offline "
            "Administrator account to secure this SE-AI-VSM workspace."
        )
        st.caption(
            "Password policy: at least 12 characters with uppercase, lowercase, "
            "digit, and special symbol characters. Passwords are hashed locally with scrypt "
            "and never stored or recoverable in plaintext."
        )

        bootstrap_secret = ""
        if require_bootstrap_secret:
            bootstrap_secret = st.text_input(
                "One-Time Administrator Bootstrap Secret",
                type="password",
                key="setup_bootstrap_secret",
            )
        username = st.text_input(
            "Administrator Username",
            placeholder="e.g. plant.admin",
            key="setup_admin_username",
        )
        password = st.text_input(
            "Administrator Password",
            type="password",
            key="setup_admin_password",
        )
        confirm_password = st.text_input(
            "Confirm Administrator Password",
            type="password",
            key="setup_admin_password_confirm",
        )

        if st.button("Create Administrator Account", key="btn_create_initial_admin", width="stretch"):
            try:
                if require_bootstrap_secret:
                    auth_service.bootstrap_initial_admin(
                        username=username,
                        password=password,
                        confirm_password=confirm_password,
                        bootstrap_secret=bootstrap_secret,
                    )
                else:
                    auth_service.create_initial_admin(
                        username=username,
                        password=password,
                        confirm_password=confirm_password,
                    )
                login_res = auth_service.authenticate(username, password)
                _clear_sensitive_user_state(include_passwords=True, include_login_inputs=True)
                st.session_state[_AUTH_TOKEN_KEY] = login_res.session_token
                st.session_state[_AUTH_SESSION_OWNER_KEY] = login_res.user.user_id
                st.session_state.pop(_AUTH_NOTICE_KEY, None)
                st.success(f"✅ Initial administrator '{login_res.user.username}' created.")
                st.rerun()
            except (
                BootstrapError,
                UsernamePolicyError,
                PasswordPolicyError,
                InitialSetupError,
                RateLimitError,
                AuthServiceUnavailableError,
                AuthError,
            ) as err:
                st.error(f"❌ {err}")
            finally:
                _clear_ephemeral_password_keys()


def render_login_screen(
    auth_service: Union[AuthService, NamedPipeAuthClient],
    notice: Optional[str] = None,
) -> None:
    """Render offline local login screen."""
    _, col_center, _ = st.columns([1, 2, 1])
    with col_center:
        st.subheader("🔒 Local Offline Sign-In")
        if notice:
            st.warning(notice)
        st.caption(
            "Sign in with your individual local SE-AI-VSM account. "
            "Authentication operates strictly offline on this workstation."
        )

        username = st.text_input(
            "Username",
            placeholder="Enter your username",
            key="login_username",
        )
        password = st.text_input(
            "Password",
            type="password",
            key="login_password",
        )

        if st.button("Sign In", key="btn_sign_in", width="stretch"):
            try:
                login_res = auth_service.authenticate(username, password)
                _clear_sensitive_user_state(include_passwords=True, include_login_inputs=True)
                st.session_state[_AUTH_TOKEN_KEY] = login_res.session_token
                st.session_state[_AUTH_SESSION_OWNER_KEY] = login_res.user.user_id
                st.session_state.pop(_AUTH_NOTICE_KEY, None)
                st.rerun()
            except (RateLimitError, AuthenticationError, AuthServiceUnavailableError) as err:
                st.error(f"❌ {err}")
            finally:
                _clear_ephemeral_password_keys()


def _render_authenticated_sidebar(
    auth_service: Union[AuthService, NamedPipeAuthClient],
    current_session: AuthenticatedSession,
) -> None:
    """Render active user identity, role badge, and logout trigger in the sidebar."""
    with st.sidebar:
        st.markdown("### 👤 Signed-In User")
        st.markdown(f"**Username:** `{current_session.username}`")
        st.markdown(f"**Role:** `{current_session.role.display_name}`")
        st.caption(
            f"Offline Session Active • Idle timeout: "
            f"{max(1, current_session.idle_timeout_seconds // 60)} min"
        )
        if st.button("🚪 Sign Out", key="btn_sign_out", width="stretch"):
            token = st.session_state.pop(_AUTH_TOKEN_KEY, None)
            try:
                auth_service.logout(token)
            except AuthServiceUnavailableError:
                pass
            _clear_sensitive_user_state(include_passwords=True, include_login_inputs=True)
            st.session_state[_AUTH_NOTICE_KEY] = "You have been signed out."
            st.rerun()
        st.markdown("---")


def render_account_management_tab(
    auth_service: Optional[Union[AuthService, NamedPipeAuthClient]] = None,
) -> None:
    """Render administrator-only local user account management interface."""
    svc = auth_service if auth_service is not None else _get_auth_service()
    session = _require_authenticated_session(svc)
    if session is None:
        return
    if session.role is not UserRole.ADMIN:
        st.error("⛔ Access Denied: Administrator privileges are required to manage accounts.")
        return

    token = st.session_state.get(_AUTH_TOKEN_KEY, "")
    st.subheader("🔐 Local Account Management (Administrator)")
    st.caption(
        "Create local user accounts, assign roles, enable or disable access, and initiate "
        "password resets. Existing passwords are never stored or viewable."
    )

    try:
        users = svc.list_users(token)
    except AuthError as err:
        st.error(f"❌ Unable to load account list: {err}")
        return

    user_rows = [
        {
            "Username": u.username,
            "Role": u.role.display_name,
            "Status": "Active" if u.is_active else "Disabled",
            "Created At": u.created_at,
            "Created By": u.created_by or "N/A",
            "Last Login": u.last_login_at or "Never",
            "Password Updated": u.password_updated_at,
        }
        for u in users
    ]
    st.markdown("#### Registered Accounts")
    st.dataframe(pd.DataFrame(user_rows), width="stretch", hide_index=True)

    st.markdown("---")
    col_create, col_manage = st.columns(2)

    with col_create:
        st.markdown("#### Create User Account")
        new_username = st.text_input(
            "New Username",
            placeholder="e.g. process.engineer",
            key="mgmt_create_username",
        )
        new_role_label = st.selectbox(
            "Role",
            ["Standard User", "Administrator"],
            key="mgmt_create_role",
        )
        new_password = st.text_input(
            "Initial Password",
            type="password",
            key="mgmt_create_password",
        )
        new_password_confirm = st.text_input(
            "Confirm Initial Password",
            type="password",
            key="mgmt_create_password_confirm",
        )
        if st.button("Create Account", key="btn_mgmt_create_user", width="stretch"):
            chosen_role = UserRole.ADMIN if new_role_label == "Administrator" else UserRole.USER
            try:
                created = svc.create_user(
                    token,
                    username=new_username,
                    password=new_password,
                    confirm_password=new_password_confirm,
                    role=chosen_role,
                )
                st.session_state.pop("mgmt_create_username", None)
                st.success(f"✅ Created account '{created.username}' ({created.role.display_name}).")
                st.rerun()
            except AuthError as err:
                st.error(f"❌ {err}")
            finally:
                _clear_ephemeral_password_keys()

    with col_manage:
        st.markdown("#### Manage Account Role & Status")
        usernames = [u.username for u in users]
        selected_user = st.selectbox(
            "Target Account",
            usernames,
            key="mgmt_target_username",
        )
        target_role_label = st.selectbox(
            "Assigned Role",
            ["Standard User", "Administrator"],
            key="mgmt_new_role",
        )
        if st.button("Update Role", key="btn_mgmt_update_role", width="stretch"):
            chosen_role = UserRole.ADMIN if target_role_label == "Administrator" else UserRole.USER
            try:
                updated = svc.change_user_role(
                    token,
                    target_username=selected_user,
                    new_role=chosen_role,
                )
                st.success(f"✅ Updated '{updated.username}' role to {updated.role.display_name}.")
                st.rerun()
            except (LastAdminError, AuthError) as err:
                st.error(f"❌ {err}")

        btn_c1, btn_c2 = st.columns(2)
        with btn_c1:
            if st.button("Enable Account", key="btn_mgmt_enable_user", width="stretch"):
                try:
                    updated = svc.set_user_active(
                        token,
                        target_username=selected_user,
                        is_active=True,
                    )
                    st.success(f"✅ Enabled account '{updated.username}'.")
                    st.rerun()
                except AuthError as err:
                    st.error(f"❌ {err}")
        with btn_c2:
            if st.button("Disable Account", key="btn_mgmt_disable_user", width="stretch"):
                try:
                    updated = svc.set_user_active(
                        token,
                        target_username=selected_user,
                        is_active=False,
                    )
                    st.success(f"✅ Disabled account '{updated.username}'.")
                    st.rerun()
                except (LastAdminError, AuthError) as err:
                    st.error(f"❌ {err}")

    st.markdown("---")
    st.markdown("#### Reset User Password")
    st.caption(
        "Sets a new strong password for the selected account and immediately invalidates "
        "any active sessions for that user."
    )
    reset_user = st.selectbox("Account to Reset", usernames, key="mgmt_reset_username")
    r_c1, r_c2 = st.columns(2)
    with r_c1:
        reset_pw = st.text_input("New Password", type="password", key="mgmt_reset_password")
    with r_c2:
        reset_pw_confirm = st.text_input(
            "Confirm New Password",
            type="password",
            key="mgmt_reset_password_confirm",
        )
    if st.button("Reset Password", key="btn_mgmt_reset_password", width="stretch"):
        try:
            updated = svc.reset_user_password(
                token,
                target_username=reset_user,
                new_password=reset_pw,
                confirm_password=reset_pw_confirm,
            )
            st.success(f"✅ Password reset for '{updated.username}' and active sessions revoked.")
        except AuthError as err:
            st.error(f"❌ {err}")
        finally:
            _clear_ephemeral_password_keys()

    st.markdown("---")
    st.markdown("#### Recent Authentication Events")
    try:
        events = svc.list_audit_events(token, limit=25)
        if events:
            event_rows = [
                {
                    "Time (UTC)": ev.occurred_at,
                    "Event": ev.event_type,
                    "Actor": ev.actor_username or "-",
                    "Target": ev.target_username or "-",
                    "Outcome": ev.outcome,
                    "Detail": ev.detail,
                }
                for ev in events
            ]
            st.dataframe(pd.DataFrame(event_rows), width="stretch", hide_index=True)
        else:
            st.info("No authentication events recorded yet.")
    except AuthError as err:
        st.error(f"❌ Unable to load audit log: {err}")


def render_dashboard() -> None:
    """Top-level Streamlit dashboard coordinator enforcing offline authentication."""
    render_header()

    try:
        mode = get_auth_mode()
    except RuntimeConfigError:
        _block_portable_access()
        return
    if mode != "portable":
        if st.session_state.pop("_portable_store", None) is not None:
            _clear_auth_state()
        _render_dashboard(_get_auth_service())
        return

    try:
        service = _get_auth_service()
        try:
            path = service.db_path
            info = path.stat()
            identity = (str(path), info.st_dev, info.st_ino)
            if st.session_state.get("_portable_store") != identity:
                _clear_auth_state()
            st.session_state["_portable_store"] = identity
            _render_dashboard(service)
        finally:
            service.close()
    except (StorageSecurityError, sqlite3.Error, OSError):
        _block_portable_access()


def _clear_auth_state() -> None:
    st.session_state.pop(_AUTH_TOKEN_KEY, None)
    st.session_state.pop(_AUTH_NOTICE_KEY, None)
    _clear_sensitive_user_state(include_passwords=True, include_login_inputs=True)


def _block_portable_access() -> None:
    _clear_auth_state()
    st.error("Portable authentication unavailable. Check your account directory and settings.")
    st.info("For first use run python portable.py setup in a terminal. "
            "For existing accounts follow README recovery instructions.")


def _render_dashboard(auth_service: Union[AuthService, NamedPipeAuthClient]) -> None:
    try:
        has_admin = auth_service.has_any_admin()
    except AuthServiceUnavailableError as err:
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(include_passwords=True, include_login_inputs=False)
        render_service_unavailable_screen(str(err))
        return

    if not has_admin:
        if get_auth_mode() == "portable":
            _block_portable_access()
            return
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(
            include_passwords=True,
            include_login_inputs=False,
            preserve_password_keys=(
                "setup_bootstrap_secret",
                "setup_admin_password",
                "setup_admin_password_confirm",
            ),
        )
        render_first_run_setup_screen(auth_service)
        return

    token = st.session_state.get(_AUTH_TOKEN_KEY)
    try:
        current_session = auth_service.validate_session(token)
    except AuthServiceUnavailableError as err:
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(include_passwords=True, include_login_inputs=False)
        render_service_unavailable_screen(str(err))
        return
    except AuthenticationError as err:
        notice = st.session_state.pop(_AUTH_NOTICE_KEY, None)
        if token is not None and not notice:
            notice = str(err)
        st.session_state.pop(_AUTH_TOKEN_KEY, None)
        _clear_sensitive_user_state(
            include_passwords=True,
            include_login_inputs=False,
            preserve_password_keys=("login_password",),
        )
        render_login_screen(auth_service, notice=notice)
        return

    prev_owner_id = st.session_state.get(_AUTH_SESSION_OWNER_KEY)
    if prev_owner_id is not None and prev_owner_id != current_session.user_id:
        _clear_sensitive_user_state(include_passwords=True, include_login_inputs=True)
    st.session_state[_AUTH_SESSION_OWNER_KEY] = current_session.user_id

    _render_authenticated_sidebar(auth_service, current_session)

    dashboard_tabs = [
        "📖 Overview",
        "📂 Data Upload",
        "🛡️ Validation",
        "🗺️ Current-State VSM",
        "🔮 Future-State Simulation",
        "📊 Lean & VSM KPIs",
        "📈 Visualizations",
        "🔬 Research Evaluation",
        "💾 Export",
        "📐 Process Diagrams",
    ]
    if current_session.role is UserRole.ADMIN:
        dashboard_tabs.append("🔐 Account Management")

    # Programmatic tab navigation dispatch (applied before widget instantiation)
    if "target_tab" in st.session_state:
        st.session_state["main_dashboard_tabs"] = st.session_state.pop("target_tab")

    if (
        "main_dashboard_tabs" not in st.session_state
        or st.session_state["main_dashboard_tabs"] not in dashboard_tabs
    ):
        st.session_state["main_dashboard_tabs"] = dashboard_tabs[0]

    # Render load notification banner if queued
    if "load_notification" in st.session_state:
        st.success(st.session_state.pop("load_notification"))

    tabs = st.tabs(dashboard_tabs, key="main_dashboard_tabs", on_change="rerun")
    tab_overview = tabs[0]
    tab_upload = tabs[1]
    tab_validation = tabs[2]
    tab_vsm = tabs[3]
    tab_future = tabs[4]
    tab_analytics = tabs[5]
    tab_viz = tabs[6]
    tab_research = tabs[7]
    tab_export = tabs[8]
    tab_spec = tabs[9]
    tab_accounts = tabs[10] if current_session.role is UserRole.ADMIN else None

    with tab_overview:
        render_overview_tab()

    with tab_upload:
        results = render_upload_and_mapping_section()

    if results is not None:
        with tab_validation:
            render_validation_tab(results)
        with tab_vsm:
            render_vsm_tab(results)
        with tab_future:
            render_future_state_tab(results)
        with tab_analytics:
            render_analytics_tab(results)
        with tab_viz:
            render_visualizations_tab(results)
        with tab_research:
            render_research_evaluation_tab(results)
        with tab_export:
            render_export_tab(results)
    else:
        with tab_research:
            render_research_evaluation_tab(None)
        for tab in [tab_validation, tab_vsm, tab_future, tab_analytics, tab_viz, tab_export]:
            with tab:
                st.info("ℹ️ Please upload and analyze a manufacturing dataset in the 'Data Upload' tab first.")

    with tab_spec:
        render_process_diagram_workspace(current_username=current_session.username)

    if tab_accounts is not None:
        with tab_accounts:
            render_account_management_tab(auth_service)
