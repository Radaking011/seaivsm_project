"""Value Stream Mapping (VSM) Key Performance Indicator (KPI) Engine.

Computes research-correct, Lean-compliant order-level and plant-level VSM metrics
including Lead Time, Interval-Union Active Processing Time, Residual Non-Processing
Time, VA/NVA/NNVA breakdowns, guarded Process Cycle Efficiency (PCE), and Takt Time.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

# Default tolerance for duration vs timestamp consistency checks (in minutes)
DEFAULT_DURATION_TOLERANCE_MINUTES: float = 0.05

ORDER_VSM_KPI_COLUMNS = [
    "case_id",
    "product_family",
    "order_status",
    "is_order_completed",
    "order_start_time",
    "order_end_time",
    "lead_time_minutes",
    "total_processing_minutes",
    "active_processing_minutes",
    "estimated_non_processing_minutes",
    "va_duration_minutes",
    "nva_duration_minutes",
    "nnva_duration_minutes",
    "unknown_duration_minutes",
    "invalid_duration_minutes",
    "process_cycle_efficiency_pct",
    "pce_reliable",
    "has_overlapping_events",
    "rework_event_count",
    "has_data_quality_issues",
    "invalid_event_count",
]


def check_geometric_overlap(
    intervals: List[Tuple[pd.Timestamp, pd.Timestamp]],
    tolerance_seconds: float = 0.0,
) -> bool:
    """Determine whether any intervals overlap in time geometrically.

    Sorts intervals chronologically and checks whether any subsequent interval
    starts strictly before the latest previous end time:
        cur_start < max_prev_end - tolerance_seconds

    Contiguous/adjacent intervals (e.g. [08:00, 08:30] and [08:30, 09:00])
    are strictly non-overlapping.

    Args:
        intervals: List of (start_timestamp, end_timestamp) tuples.
        tolerance_seconds: Threshold in seconds to ignore sub-second boundary jitter.
            Default is 0.0.

    Returns:
        bool: True if two or more valid intervals overlap in time, False otherwise.
    """
    valid: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for s, e in intervals:
        if pd.notna(s) and pd.notna(e):
            s_ts = s if type(s) is pd.Timestamp else pd.to_datetime(s)
            e_ts = e if type(e) is pd.Timestamp else pd.to_datetime(e)
            if e_ts >= s_ts:
                valid.append((s_ts, e_ts))

    if len(valid) < 2:
        return False

    # Sort intervals by start time, then end time
    valid.sort(key=lambda x: (x[0], x[1]))

    max_prev_end = valid[0][1]
    for cur_start, cur_end in valid[1:]:
        overlap_seconds = (max_prev_end - cur_start).total_seconds()
        if overlap_seconds > tolerance_seconds:
            return True
        if cur_end > max_prev_end:
            max_prev_end = cur_end

    return False


def merge_event_intervals(
    intervals: List[Tuple[pd.Timestamp, pd.Timestamp]],
) -> float:
    """Calculate the total active duration across potentially overlapping time intervals.

    Implements a 1D interval union algorithm: sorts intervals by start timestamp,
    merges overlapping and adjacent intervals, and calculates the cumulative active
    span. This prevents parallel operations from artificially inflating the elapsed
    work duration.

    Args:
        intervals: List of (start_timestamp, end_timestamp) tuples.

    Returns:
        float: Non-overlapping active duration in minutes.
    """
    valid_intervals: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for start, end in intervals:
        if pd.isna(start) or pd.isna(end):
            continue
        start_ts = start if type(start) is pd.Timestamp else pd.to_datetime(start)
        end_ts = end if type(end) is pd.Timestamp else pd.to_datetime(end)
        if end_ts >= start_ts:
            valid_intervals.append((start_ts, end_ts))

    if not valid_intervals:
        return 0.0

    # Sort intervals by start time, then end time
    valid_intervals.sort(key=lambda x: (x[0], x[1]))

    merged: list[tuple[pd.Timestamp, pd.Timestamp]] = [valid_intervals[0]]
    for cur_start, cur_end in valid_intervals[1:]:
        prev_start, prev_end = merged[-1]
        if cur_start <= prev_end:
            # Overlapping or contiguous interval: extend previous end
            merged[-1] = (prev_start, max(prev_end, cur_end))
        else:
            merged.append((cur_start, cur_end))

    total_active_seconds = sum((end - start).total_seconds() for start, end in merged)
    return float(total_active_seconds / 60.0)


def calculate_order_vsm_kpis(
    df: pd.DataFrame,
    duration_tolerance_minutes: float = DEFAULT_DURATION_TOLERANCE_MINUTES,
) -> pd.DataFrame:
    """Calculate order-level VSM KPIs for each production order (case_id).

    Evaluates order lead time, arithmetic sum of durations, interval-union
    active duration, residual non-processing time, value classification breakdown
    (VA, NVA, NNVA, UNKNOWN), invalid event durations, rework counts, and guarded
    Process Cycle Efficiency (PCE).

    Rules:
    - Does not modify the input DataFrame.
    - Geometric Overlap: Determines overlapping events geometrically from validated
      timestamps, avoiding false positives caused by duration rounding discrepancies.
    - Accounting Reconciliation: Total processing minutes strictly equals the sum of
      valid classifications:
          total_processing_minutes = va_duration + nva_duration + nnva_duration + unknown_duration
      Any duration from invalid events is segregated into `invalid_duration_minutes`.
    - Estimated non-processing time is strictly (lead_time - active_processing_minutes).
      If active processing exceeds lead time beyond tolerance, an inconsistency is flagged
      and non-processing time is set to NaN rather than silently hidden via clamping.
    - Never assumes UNKNOWN classification is zero or VA.
    - PCE is marked unreliable (NaN) if the order is incomplete, has any UNKNOWN
      processing duration, contains data-quality issues, or has non-positive lead time.

    Args:
        df: Input DataFrame containing event log data. Expected columns include:
            'case_id', 'start_time', 'end_time', 'duration_minutes', and optionally
            'activity', 'product_family', 'order_status', 'event_status',
            'value_classification', 'is_rework'.
        duration_tolerance_minutes: Allowed delta in minutes between duration_minutes
            and (end_time - start_time) before flagging a data-quality inconsistency.

    Returns:
        pd.DataFrame: Table with one row per case_id containing standard VSM KPIs.

    Raises:
        ValueError: If essential columns ('case_id', 'start_time', 'end_time', 'duration_minutes')
            are missing from the input DataFrame.
    """
    required_cols = {"case_id", "start_time", "end_time", "duration_minutes"}
    missing = required_cols - set(df.columns)
    if missing:
        raise ValueError(
            f"Input DataFrame is missing required column(s): {', '.join(sorted(missing))}"
        )

    if df.empty:
        return pd.DataFrame(columns=ORDER_VSM_KPI_COLUMNS)

    # Work strictly on an internal copy to guarantee input immutability
    work_df = df.copy()
    work_df["start_time"] = pd.to_datetime(work_df["start_time"], errors="coerce")
    work_df["end_time"] = pd.to_datetime(work_df["end_time"], errors="coerce")
    work_df["duration_minutes"] = pd.to_numeric(work_df["duration_minutes"], errors="coerce")

    has_pf = "product_family" in work_df.columns
    has_order_status = "order_status" in work_df.columns
    has_event_status = "event_status" in work_df.columns
    has_classification = "value_classification" in work_df.columns
    has_rework = "is_rework" in work_df.columns

    results: list[dict[str, Any]] = []

    # One pass into plain dicts: slicing the DataFrame once per order is slow on
    # large logs. Orders keep their first-seen order; blank ids are skipped.
    orders: dict[Any, list[dict[str, Any]]] = {}
    for record, known in zip(work_df.to_dict("records"), work_df["case_id"].notna()):
        if known:
            orders.setdefault(record["case_id"], []).append(record)

    for case_id, rows in orders.items():
        case_id_str = str(case_id)

        # 1. Product Family
        if has_pf and pd.notna(rows[0]["product_family"]):
            product_family = str(rows[0]["product_family"])
        else:
            product_family = "UNKNOWN"

        # 2. Timing and Quality Evaluation
        valid_intervals: list[tuple[pd.Timestamp, pd.Timestamp]] = []
        valid_starts: list[pd.Timestamp] = []
        valid_ends: list[pd.Timestamp] = []
        total_processing_minutes = 0.0
        va_duration = 0.0
        nva_duration = 0.0
        nnva_duration = 0.0
        unknown_duration = 0.0
        invalid_duration = 0.0
        rework_count = 0
        invalid_event_count = 0

        # Order completion tracking
        all_events_completed = True

        for row in rows:
            st = row["start_time"]
            et = row["end_time"]
            dur = row["duration_minutes"]

            # Event status check
            if has_event_status and pd.notna(row["event_status"]):
                ev_status = str(row["event_status"]).strip().lower()
                if ev_status != "completed":
                    all_events_completed = False
            elif pd.isna(et):
                # An event without end_time is open / incomplete
                all_events_completed = False

            # Check validity of start/end/duration
            is_valid_event = True
            if pd.isna(st) or pd.isna(et) or pd.isna(dur):
                is_valid_event = False
            elif et < st or dur < 0:
                is_valid_event = False
            else:
                # Check timestamp duration vs duration_minutes consistency
                calc_dur = (et - st).total_seconds() / 60.0
                if abs(calc_dur - dur) > duration_tolerance_minutes:
                    is_valid_event = False

            if not is_valid_event:
                invalid_event_count += 1
                # Segregate invalid duration into invalid_duration_minutes (reconciliation rule)
                if pd.notna(dur) and dur >= 0:
                    invalid_duration += float(dur)
                continue

            # Event is valid
            valid_starts.append(st)
            valid_ends.append(et)
            valid_intervals.append((st, et))
            dur_float = float(dur)
            total_processing_minutes += dur_float

            # Value stream classification breakdown
            classification = "UNKNOWN"
            if has_classification and pd.notna(row["value_classification"]):
                classification = str(row["value_classification"]).strip().upper()

            if classification == "VA":
                va_duration += dur_float
            elif classification == "NVA":
                nva_duration += dur_float
            elif classification == "NNVA":
                nnva_duration += dur_float
            else:
                unknown_duration += dur_float

            # Rework count
            if has_rework and pd.notna(row["is_rework"]):
                if bool(row["is_rework"]):
                    rework_count += 1

        # 3. Order Completion Status
        if has_order_status and pd.notna(rows[0]["order_status"]):
            raw_order_status = str(rows[0]["order_status"]).strip().lower()
            order_status = raw_order_status
            is_order_completed = (order_status == "completed") and all_events_completed
        else:
            order_status = "completed" if all_events_completed else "in_progress"
            is_order_completed = all_events_completed

        # 4. Lead Time and Interval Union
        if valid_starts and valid_ends:
            order_start = min(valid_starts)
            order_end = max(valid_ends)
            lead_time_minutes = float((order_end - order_start).total_seconds() / 60.0)
        else:
            order_start = pd.NaT
            order_end = pd.NaT
            lead_time_minutes = np.nan

        active_processing_minutes = merge_event_intervals(valid_intervals)

        # 5. Geometric Overlap Detection
        # Geometrically checks whether any validated interval overlaps another in time
        has_overlapping = check_geometric_overlap(valid_intervals, tolerance_seconds=0.0)

        # 6. Defensive Lead-Time Consistency & Non-Processing Time
        # Detect if active processing exceeds lead time beyond numerical tolerance
        has_lead_time_inconsistency = False
        if not np.isnan(lead_time_minutes) and not np.isnan(active_processing_minutes):
            if active_processing_minutes > (lead_time_minutes + duration_tolerance_minutes):
                has_lead_time_inconsistency = True
                estimated_non_processing = np.nan
            else:
                estimated_non_processing = max(0.0, lead_time_minutes - active_processing_minutes)
        else:
            estimated_non_processing = np.nan

        # 7. Data Quality Flag
        has_data_quality_issues = (invalid_event_count > 0) or has_lead_time_inconsistency

        # 8. Guarded Process Cycle Efficiency (PCE)
        # PCE = (VA / Lead Time) * 100%
        # Strictly unavailable if:
        # - order is not completed
        # - unknown processing time > 0
        # - data quality issues exist
        # - lead time <= 0 or is NaN
        pce_reliable = (
            is_order_completed
            and not has_data_quality_issues
            and unknown_duration == 0.0
            and not np.isnan(lead_time_minutes)
            and lead_time_minutes > 0.0
        )

        if pce_reliable:
            pce_pct = float((va_duration / lead_time_minutes) * 100.0)
        else:
            pce_pct = np.nan

        results.append({
            "case_id": case_id_str,
            "product_family": product_family,
            "order_status": order_status,
            "is_order_completed": is_order_completed,
            "order_start_time": order_start,
            "order_end_time": order_end,
            "lead_time_minutes": lead_time_minutes,
            "total_processing_minutes": total_processing_minutes,
            "active_processing_minutes": active_processing_minutes,
            "estimated_non_processing_minutes": estimated_non_processing,
            "va_duration_minutes": va_duration,
            "nva_duration_minutes": nva_duration,
            "nnva_duration_minutes": nnva_duration,
            "unknown_duration_minutes": unknown_duration,
            "invalid_duration_minutes": invalid_duration,
            "process_cycle_efficiency_pct": pce_pct,
            "pce_reliable": pce_reliable,
            "has_overlapping_events": has_overlapping,
            "rework_event_count": rework_count,
            "has_data_quality_issues": has_data_quality_issues,
            "invalid_event_count": invalid_event_count,
        })

    return pd.DataFrame(results, columns=ORDER_VSM_KPI_COLUMNS)


def calculate_plant_vsm_summary(
    order_kpis: pd.DataFrame,
    customer_demand_units: Optional[float] = None,
    available_operating_minutes: Optional[float] = None,
) -> dict[str, Any]:
    """Aggregate order-level KPIs into executive value stream metrics including Takt Time.

    Separates completed orders from incomplete orders to avoid right-censoring bias
    in lead-time and non-processing metrics. Computes transparent PCE metrics using
    the exact eligible population, and calculates Takt Time when scenario inputs are provided.

    Eligibility Rules for PCE:
    - Only orders with `pce_reliable == True` are included in PCE calculations.
    - Exposes `eligible_va_minutes` and `eligible_lead_time_minutes` for auditability.
    - Weighted aggregate PCE is strictly `(eligible_va_minutes / eligible_lead_time_minutes) * 100`.

    Lead-Time Rules:
    - `mean_lead_time_minutes`, `median_lead_time_minutes`, `mean_active_processing_minutes`,
      and `mean_estimated_non_processing_minutes` are computed exclusively on COMPLETED
      orders (`is_order_completed == True`).
    - Incomplete orders report their elapsed time separately as `mean_incomplete_partial_elapsed_minutes`.

    Takt Time Rules:
    - Takt time is calculated strictly as available_operating_minutes / customer_demand_units.
    - If customer demand or available operating time are not supplied or <= 0,
      takt_time_minutes returns NaN without fabricating assumptions.

    Args:
        order_kpis: DataFrame produced by calculate_order_vsm_kpis().
        customer_demand_units: Optional units demanded by customer during the period.
        available_operating_minutes: Optional net planned operating minutes for the period.

    Returns:
        dict[str, Any]: Plant-level summary dictionary.
    """
    total_orders = int(len(order_kpis))
    if total_orders == 0:
        return {
            "total_orders_analyzed": 0,
            "completed_orders_count": 0,
            "incomplete_orders_count": 0,
            "orders_with_reliable_pce_count": 0,
            "eligible_orders_count": 0,
            "orders_with_overlapping_events_count": 0,
            "orders_with_rework_count": 0,
            "orders_with_data_quality_issues_count": 0,
            "mean_lead_time_minutes": np.nan,
            "median_lead_time_minutes": np.nan,
            "mean_active_processing_minutes": np.nan,
            "mean_estimated_non_processing_minutes": np.nan,
            "mean_incomplete_partial_elapsed_minutes": np.nan,
            "total_va_minutes": 0.0,
            "total_nva_minutes": 0.0,
            "total_nnva_minutes": 0.0,
            "total_unknown_minutes": 0.0,
            "total_invalid_minutes": 0.0,
            "eligible_va_minutes": 0.0,
            "eligible_lead_time_minutes": 0.0,
            "mean_order_pce_pct": np.nan,
            "weighted_aggregate_pce_pct": np.nan,
            "customer_demand_units": customer_demand_units,
            "available_operating_minutes": available_operating_minutes,
            "takt_time_minutes": np.nan,
        }

    completed_orders = order_kpis[order_kpis["is_order_completed"] == True]
    incomplete_orders = order_kpis[order_kpis["is_order_completed"] == False]

    completed_count = int(len(completed_orders))
    incomplete_count = int(len(incomplete_orders))

    # Lead time and non-processing statistics strictly on COMPLETED orders
    if completed_count > 0:
        comp_lt = completed_orders["lead_time_minutes"].dropna()
        mean_lead_time = float(comp_lt.mean()) if not comp_lt.empty else np.nan
        median_lead_time = float(comp_lt.median()) if not comp_lt.empty else np.nan
        comp_act = completed_orders["active_processing_minutes"].dropna()
        mean_active_pt = float(comp_act.mean()) if not comp_act.empty else np.nan
        comp_npt = completed_orders["estimated_non_processing_minutes"].dropna()
        mean_npt = float(comp_npt.mean()) if not comp_npt.empty else np.nan
    else:
        mean_lead_time = np.nan
        median_lead_time = np.nan
        mean_active_pt = np.nan
        mean_npt = np.nan

    # Partial elapsed time for incomplete orders (clearly distinguished from lead time)
    if incomplete_count > 0:
        incomp_lt = incomplete_orders["lead_time_minutes"].dropna()
        mean_incomplete_elapsed = float(incomp_lt.mean()) if not incomp_lt.empty else np.nan
    else:
        mean_incomplete_elapsed = np.nan

    reliable_pce_orders = order_kpis[order_kpis["pce_reliable"] == True]
    eligible_orders_count = int(len(reliable_pce_orders))
    overlapping_count = int((order_kpis["has_overlapping_events"] == True).sum())
    rework_orders_count = int((order_kpis["rework_event_count"] > 0).sum())
    dq_issues_count = int((order_kpis["has_data_quality_issues"] == True).sum())

    # All-orders classification totals
    total_va = float(order_kpis["va_duration_minutes"].sum())
    total_nva = float(order_kpis["nva_duration_minutes"].sum())
    total_nnva = float(order_kpis["nnva_duration_minutes"].sum())
    total_unknown = float(order_kpis["unknown_duration_minutes"].sum())
    total_invalid = float(order_kpis["invalid_duration_minutes"].sum()) if "invalid_duration_minutes" in order_kpis.columns else 0.0

    # Transparent PCE Aggregates on Eligible Orders
    if eligible_orders_count > 0:
        eligible_va_minutes = float(reliable_pce_orders["va_duration_minutes"].sum())
        eligible_lead_time_minutes = float(reliable_pce_orders["lead_time_minutes"].sum())
        mean_order_pce = float(reliable_pce_orders["process_cycle_efficiency_pct"].mean())
        if eligible_lead_time_minutes > 0:
            weighted_aggregate_pce = float((eligible_va_minutes / eligible_lead_time_minutes) * 100.0)
        else:
            weighted_aggregate_pce = np.nan
    else:
        eligible_va_minutes = 0.0
        eligible_lead_time_minutes = 0.0
        mean_order_pce = np.nan
        weighted_aggregate_pce = np.nan

    # Takt Time
    if (
        customer_demand_units is not None
        and available_operating_minutes is not None
        and customer_demand_units > 0
        and available_operating_minutes > 0
    ):
        takt_time = float(available_operating_minutes / customer_demand_units)
    else:
        takt_time = np.nan

    return {
        "total_orders_analyzed": total_orders,
        "completed_orders_count": completed_count,
        "incomplete_orders_count": incomplete_count,
        "orders_with_reliable_pce_count": eligible_orders_count,
        "eligible_orders_count": eligible_orders_count,
        "orders_with_overlapping_events_count": overlapping_count,
        "orders_with_rework_count": rework_orders_count,
        "orders_with_data_quality_issues_count": dq_issues_count,
        "mean_lead_time_minutes": mean_lead_time,
        "median_lead_time_minutes": median_lead_time,
        "mean_active_processing_minutes": mean_active_pt,
        "mean_estimated_non_processing_minutes": mean_npt,
        "mean_incomplete_partial_elapsed_minutes": mean_incomplete_elapsed,
        "total_va_minutes": total_va,
        "total_nva_minutes": total_nva,
        "total_nnva_minutes": total_nnva,
        "total_unknown_minutes": total_unknown,
        "total_invalid_minutes": total_invalid,
        "eligible_va_minutes": eligible_va_minutes,
        "eligible_lead_time_minutes": eligible_lead_time_minutes,
        "mean_order_pce_pct": mean_order_pce,
        "weighted_aggregate_pce_pct": weighted_aggregate_pce,
        "customer_demand_units": customer_demand_units,
        "available_operating_minutes": available_operating_minutes,
        "takt_time_minutes": takt_time,
    }


def fetch_vsm_event_log(
    engine: Engine,
    include_order_status: bool = True,
) -> pd.DataFrame:
    """Fetch event log from PostgreSQL for downstream VSM KPI processing.

    Queries the analytical v_vsm_event_log view. Because v_vsm_event_log does
    not contain po.order_status, an optional join to production_orders is performed
    to provide unambiguous order-level status.

    Args:
        engine: Connected SQLAlchemy Engine instance.
        include_order_status: If True, joins production_orders to supply order_status.

    Returns:
        pd.DataFrame: Event log table ready for calculate_order_vsm_kpis().
    """
    if include_order_status:
        sql = """
            SELECT
                v.event_pk,
                v.source_record_id,
                v.case_id,
                v.event_id,
                v.activity,
                v.department,
                v.product_family,
                v.machine_id,
                v.operator_id,
                v.start_time,
                v.end_time,
                v.duration_minutes,
                v.event_status,
                v.is_rework,
                v.value_classification,
                v.data_origin,
                v.created_at,
                po.order_status
            FROM v_vsm_event_log v
            JOIN production_orders po ON v.case_id = po.case_id
            ORDER BY v.case_id, v.event_id;
        """
    else:
        sql = "SELECT * FROM v_vsm_event_log ORDER BY case_id, event_id;"

    with engine.connect() as conn:
        return pd.read_sql_query(sql, conn)


if __name__ == "__main__":
    from src.synthetic_data import generate_synthetic_events

    print("=" * 80)
    print("SE-AI-VSM VSM KPI Engine Demonstration")
    print("=" * 80)

    # 1. Generate synthetic prototype dataset
    raw_events = generate_synthetic_events(number_of_orders=120, seed=42)
    print(f"\n[INPUT] Generated {len(raw_events)} events across {raw_events['case_id'].nunique()} orders.")

    # 2. Compute Order-Level VSM KPIs
    order_kpis = calculate_order_vsm_kpis(raw_events)
    print("\n[ORDER-LEVEL VSM KPIs SAMPLE (First 5 orders)]:")
    cols_to_display = [
        "case_id",
        "product_family",
        "order_status",
        "lead_time_minutes",
        "total_processing_minutes",
        "active_processing_minutes",
        "estimated_non_processing_minutes",
        "unknown_duration_minutes",
        "invalid_duration_minutes",
        "pce_reliable",
        "has_overlapping_events",
        "rework_event_count",
    ]
    pd.set_option("display.max_columns", None)
    pd.set_option("display.width", 1000)
    print(order_kpis[cols_to_display].head().round(2).to_string(index=False))

    # 3. Compute Plant-Level Summary
    # Illustrative scenario inputs for Takt Time demonstration
    plant_summary = calculate_plant_vsm_summary(
        order_kpis,
        customer_demand_units=120,
        available_operating_minutes=2400.0,
    )
    print("\n[PLANT-LEVEL VSM EXECUTIVE SUMMARY]:")
    for key, val in plant_summary.items():
        if isinstance(val, float):
            print(f"  {key:<42}: {val:.2f}")
        else:
            print(f"  {key:<42}: {val}")

    print("\n[ILLUSTRATIVE SCENARIO PARAMETERS (Takt Time Inputs)]:")
    print("  Note: Customer demand (120 units) and available time (2400.00 min / 40 hrs)")
    print("  are illustrative scenario parameters, not measured factory records.")

    print("\n[RESEARCH NOTE ON VALUE CLASSIFICATIONS & SYNTHETIC DATA]:")
    print("  - The raw Python synthetic generator ('generate_synthetic_events()') creates event records")
    print("    with 'is_rework=True/False' but DOES NOT assign Lean classifications (all are unclassified/UNKNOWN).")
    print("  - Value classifications (VA/NVA/NNVA) are maintained in the database layer. Specifically, the")
    print("    PostgreSQL view 'v_vsm_event_log' dynamically maps 'is_rework=True' as 'NVA' and checks")
    print("    'activity_value_mappings' for plant defaults or product-specific overrides.")
    print("  - Because this demonstration consumes the raw unclassified generator output, 100% of processing")
    print("    duration is accurately categorized under 'unknown_duration_minutes', and PCE is strictly marked")
    print("    unreliable ('pce_reliable=False', PCE=NaN) in compliance with Lean audit standards.")
