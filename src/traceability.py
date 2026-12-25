"""Explain where a value on the current-state map comes from.

Uses the same engine functions as the map, so the traced value always matches it.
"""

from typing import Any

import pandas as pd

from src.vsm_generator import CurrentStateVSMGenerator
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary

TIMELINE = {
    "lead_time": ("Lead time", "lead_time_minutes", "mean_lead_time_minutes",
                  "Last end time minus first start time of each order, averaged over completed orders."),
    "processing": ("Active processing", "active_processing_minutes", "mean_active_processing_minutes",
                   "Time covered by at least one step (overlaps counted once), averaged over completed orders."),
    "waiting": ("Waiting", "estimated_non_processing_minutes", "mean_estimated_non_processing_minutes",
                "Lead time minus active processing for each order, averaged over completed orders."),
    "efficiency": ("Cycle efficiency", "process_cycle_efficiency_pct", "mean_order_pce_pct",
                   "Value-added time divided by lead time, averaged over orders where every step is classified."),
}


def _filtered(events: pd.DataFrame, family: str, order: str) -> pd.DataFrame:
    frame = events
    if family != "ALL" and "product_family" in frame.columns:
        frame = frame[frame["product_family"] == family]
    if order != "ALL":
        frame = frame[frame["case_id"] == order]
    return frame


def _rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    columns = ["source_row_index", "case_id", "activity", "start_time", "end_time", "duration_minutes",
               "value_classification", "rule_id"]
    return frame[[c for c in columns if c in frame.columns]].to_dict("records")


def trace(events: pd.DataFrame, kind: str, family: str = "ALL", order: str = "ALL",
          activity: str = "", target: str = "") -> dict[str, Any]:
    """Return the value, how it was calculated, its basis and the source rows."""
    frame = _filtered(events, family, order)

    if kind == "activity":
        subset = frame[frame["activity"] == activity]
        durations = pd.to_numeric(subset["duration_minutes"], errors="coerce").dropna()
        return {
            "title": f"{activity}: processing time",
            "basis": "Measured" if len(durations) else "Unknown",
            "value": float(durations.median()) if len(durations) else None,
            "unit": "minutes",
            "method": f"Median of {len(durations)} duration(s) for this step "
                      f"(average {durations.mean():.2f} min)." if len(durations) else "No durations recorded.",
            "classification": sorted({
                f"{r['value_classification']}: {r['rationale']}" for _, r in subset.iterrows() if "rationale" in subset
            }),
            "rows": _rows(subset),
        }

    if kind == "wait":
        generator = CurrentStateVSMGenerator()
        gaps = []
        for case_id, group in frame.groupby("case_id"):
            edge = generator.calculate_inter_process_waiting(group, [activity, target])
            if edge and edge[0].median_waiting_time_minutes is not None:
                gaps.append({"case_id": case_id, "gap_minutes": edge[0].median_waiting_time_minutes})
        values = pd.Series([g["gap_minutes"] for g in gaps], dtype=float)
        return {
            "title": f"Waiting: {activity} → {target}",
            "basis": "Calculated" if gaps else "Unknown",
            "value": float(values.median()) if gaps else None,
            "unit": "minutes",
            "method": f"Start of '{target}' minus end of '{activity}' in each order, then the median of "
                      f"{len(gaps)} order(s). Overlapping steps count as zero.",
            "per_order": gaps,
            "rows": _rows(frame[frame["activity"].isin([activity, target])].sort_values(["case_id", "start_time"])),
        }

    if kind in TIMELINE:
        title, column, summary_key, method = TIMELINE[kind]
        orders = calculate_order_vsm_kpis(frame)
        value = calculate_plant_vsm_summary(orders).get(summary_key)
        known = value is not None and pd.notna(value)
        return {
            "title": title,
            "basis": "Calculated" if known else "Unknown",
            "value": float(value) if known else None,
            "unit": "%" if kind == "efficiency" else "minutes",
            "method": method,
            "per_order": orders[["case_id", "is_order_completed", column]].to_dict("records"),
            "rows": _rows(frame.sort_values(["case_id", "start_time"])),
        }

    raise ValueError("Unknown value to trace.")
