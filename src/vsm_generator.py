"""Current-State Value Stream Map (VSM) Generator for SE-AI-VSM.

Converts validated and classified manufacturing process logs into structured
Current-State Value Stream Maps, featuring deterministic process sequence discovery,
process box metrics, material flow representation, VSM timelines, and evidence-based
bottleneck identification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from src.statistical_analysis import calculate_activity_statistics
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary

logger = logging.getLogger(__name__)


class BottleneckEvidenceLevel(str, Enum):
    """Rigorous classification of bottleneck finding confidence."""
    OBSERVED_CANDIDATE = "OBSERVED_BOTTLENECK_CANDIDATE"
    STATISTICAL_OUTLIER = "STATISTICALLY_UNUSUAL_ACTIVITY"
    CONFIRMED_CAPACITY_CONSTRAINT = "CONFIRMED_CAPACITY_CONSTRAINT"


@dataclass
class BottleneckFinding:
    """Evidence-based manufacturing bottleneck observation."""
    activity: str
    category: str  # e.g., "CYCLE_TIME_PACER", "HIGH_VARIABILITY_RISK", "WASTE_DOMINATED", "QUEUE_ACCUMULATION"
    metric_name: str
    observed_value: float
    comparison_baseline: float
    evidence_level: BottleneckEvidenceLevel
    reason: str
    recommended_investigation: str
    min_sample_required: int = 1
    sample_size_observed: int = 1
    interpretation_limitation: str = ""
    evidence_type: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "activity": self.activity,
            "category": self.category,
            "metric_name": self.metric_name,
            "observed_value": round(self.observed_value, 2),
            "comparison_baseline": round(self.comparison_baseline, 2),
            "evidence_level": self.evidence_level.value,
            "reason": self.reason,
            "recommended_investigation": self.recommended_investigation,
            "min_sample_required": self.min_sample_required,
            "sample_size_observed": self.sample_size_observed,
            "interpretation_limitation": self.interpretation_limitation,
            "evidence_type": self.evidence_type,
        }


@dataclass
class VSMProcessNode:
    """Process box in the Value Stream Map representing a discrete manufacturing operation."""
    step_index: int
    activity: str
    mean_processing_time: float
    median_processing_time: float
    std_processing_time: Optional[float]
    total_processing_time: float
    setup_time_minutes: Optional[float]
    uptime_pct: Optional[float]  # None if unavailable
    va_time_minutes: float
    nnva_time_minutes: float
    nva_time_minutes: float
    unknown_time_minutes: float
    dominant_classification: str
    order_count: int
    observation_count: int
    is_repeated: bool
    assigned_machines: List[str] = field(default_factory=list)
    assigned_operators: List[str] = field(default_factory=list)
    is_bottleneck_candidate: bool = False
    bottleneck_reasons: List[str] = field(default_factory=list)
    measurement_basis: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_index": self.step_index,
            "activity": self.activity,
            "mean_processing_time": round(self.mean_processing_time, 2),
            "median_processing_time": round(self.median_processing_time, 2),
            "std_processing_time": round(self.std_processing_time, 2) if self.std_processing_time is not None else None,
            "total_processing_time": round(self.total_processing_time, 2),
            "setup_time_minutes": round(self.setup_time_minutes, 2) if self.setup_time_minutes is not None else None,
            "uptime_pct": round(self.uptime_pct, 1) if self.uptime_pct is not None else None,
            "va_time_minutes": round(self.va_time_minutes, 2),
            "nnva_time_minutes": round(self.nnva_time_minutes, 2),
            "nva_time_minutes": round(self.nva_time_minutes, 2),
            "unknown_time_minutes": round(self.unknown_time_minutes, 2),
            "dominant_classification": self.dominant_classification,
            "order_count": self.order_count,
            "observation_count": self.observation_count,
            "is_repeated": self.is_repeated,
            "assigned_machines": self.assigned_machines,
            "assigned_operators": self.assigned_operators,
            "is_bottleneck_candidate": self.is_bottleneck_candidate,
            "bottleneck_reasons": self.bottleneck_reasons,
            "measurement_basis": self.measurement_basis,
        }


@dataclass
class VSMTransitionEdge:
    """Material flow and calculated inter-process gap between consecutive process steps."""
    from_step_index: int
    from_activity: str
    to_step_index: int
    to_activity: str
    mean_waiting_time_minutes: Optional[float]
    median_waiting_time_minutes: Optional[float]
    inventory_status: str = "CALCULATED_GAP"  # "CALCULATED_GAP" or "GAP_UNAVAILABLE" (formerly "UNMEASURED_WIP")
    order_count: int = 0
    mean_transition_gap_minutes: Optional[float] = None
    median_transition_gap_minutes: Optional[float] = None

    def __post_init__(self) -> None:
        # Backward compatibility: normalize legacy UNMEASURED_WIP
        if self.inventory_status == "UNMEASURED_WIP":
            self.inventory_status = "GAP_UNAVAILABLE"

        if self.mean_transition_gap_minutes is None and self.mean_waiting_time_minutes is not None:
            self.mean_transition_gap_minutes = self.mean_waiting_time_minutes
        elif self.mean_waiting_time_minutes is None and self.mean_transition_gap_minutes is not None:
            self.mean_waiting_time_minutes = self.mean_transition_gap_minutes

        if self.median_transition_gap_minutes is None and self.median_waiting_time_minutes is not None:
            self.median_transition_gap_minutes = self.median_waiting_time_minutes
        elif self.median_waiting_time_minutes is None and self.median_transition_gap_minutes is not None:
            self.median_waiting_time_minutes = self.median_transition_gap_minutes

    @property
    def is_gap_unavailable(self) -> bool:
        """Indicate whether inter-process timing gap cannot be calculated due to missing timestamps."""
        return self.inventory_status in ("GAP_UNAVAILABLE", "UNMEASURED_WIP")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from_step_index": self.from_step_index,
            "from_activity": self.from_activity,
            "to_step_index": self.to_step_index,
            "to_activity": self.to_activity,
            "mean_waiting_time_minutes": round(self.mean_waiting_time_minutes, 2) if self.mean_waiting_time_minutes is not None else None,
            "median_waiting_time_minutes": round(self.median_waiting_time_minutes, 2) if self.median_waiting_time_minutes is not None else None,
            "mean_transition_gap_minutes": round(self.mean_transition_gap_minutes, 2) if self.mean_transition_gap_minutes is not None else None,
            "median_transition_gap_minutes": round(self.median_transition_gap_minutes, 2) if self.median_transition_gap_minutes is not None else None,
            "inventory_status": self.inventory_status,
            "order_count": self.order_count,
        }


@dataclass
class VSMTimeline:
    """Timeline ladder summarizing total lead time, active processing, and Lean value splits."""
    total_lead_time_minutes: float
    total_active_processing_minutes: float
    total_waiting_time_minutes: float
    total_va_minutes: float
    total_nnva_minutes: float
    total_nva_minutes: float
    total_unknown_minutes: float
    pce_pct: Optional[float]
    pce_eligible: bool
    pce_eligibility_reason: str
    ladder_steps: List[Dict[str, Any]] = field(default_factory=list)
    total_transition_gap_minutes: Optional[float] = None

    def __post_init__(self) -> None:
        if self.total_transition_gap_minutes is None:
            self.total_transition_gap_minutes = self.total_waiting_time_minutes

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_lead_time_minutes": round(self.total_lead_time_minutes, 2),
            "total_active_processing_minutes": round(self.total_active_processing_minutes, 2),
            "total_waiting_time_minutes": round(self.total_waiting_time_minutes, 2),
            "total_transition_gap_minutes": round(self.total_transition_gap_minutes, 2) if self.total_transition_gap_minutes is not None else round(self.total_waiting_time_minutes, 2),
            "total_va_minutes": round(self.total_va_minutes, 2),
            "total_nnva_minutes": round(self.total_nnva_minutes, 2),
            "total_nva_minutes": round(self.nva_time_minutes, 2) if hasattr(self, 'nva_time_minutes') else round(self.total_nva_minutes, 2),
            "total_unknown_minutes": round(self.total_unknown_minutes, 2),
            "pce_pct": round(self.pce_pct, 2) if self.pce_pct is not None else None,
            "pce_eligible": self.pce_eligible,
            "pce_eligibility_reason": self.pce_eligibility_reason,
            "ladder_steps": self.ladder_steps,
        }


@dataclass
class CurrentStateVSM:
    """Unified container for an automatically generated Current-State Value Stream Map."""
    product_family: str
    order_filter: Optional[str]
    nodes: List[VSMProcessNode]
    transitions: List[VSMTransitionEdge]
    timeline: VSMTimeline
    bottlenecks: List[BottleneckFinding]
    metadata: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "product_family": self.product_family,
            "order_filter": self.order_filter,
            "nodes": [n.to_dict() for n in self.nodes],
            "transitions": [t.to_dict() for t in self.transitions],
            "timeline": self.timeline.to_dict(),
            "bottlenecks": [b.to_dict() for b in self.bottlenecks],
            "metadata": self.metadata,
        }


class CurrentStateVSMGenerator:
    """Engine that deterministically discovers process sequence, aggregates metrics,

    builds material flow, calculates VSM timelines, and flags candidate bottlenecks.
    """

    def __init__(
        self,
        high_variability_cv_threshold: float = 35.0,
        bottleneck_percentile: float = 75.0,
        min_observations_for_outliers: int = 3,
        takt_time_minutes: Optional[float] = None,
        capacity_limit_minutes: Optional[float] = None,
        rule_version: str = "v1.0.0-rules",
    ) -> None:
        self.high_variability_cv_threshold = high_variability_cv_threshold
        self.bottleneck_percentile = bottleneck_percentile
        self.min_observations_for_outliers = min_observations_for_outliers
        self.takt_time_minutes = takt_time_minutes
        self.capacity_limit_minutes = capacity_limit_minutes
        self.rule_version = rule_version

    def discover_product_family_routes(
        self,
        events_df: pd.DataFrame,
    ) -> Dict[str, List[str]]:
        """Discover canonical process sequences broken down by product family."""
        if events_df.empty or "activity" not in events_df.columns:
            return {}

        df = events_df.copy()
        if "product_family" not in df.columns:
            return {"ALL": self.discover_canonical_sequence(df)}

        routes: Dict[str, List[str]] = {}
        for fam in sorted(df["product_family"].dropna().unique()):
            fam_str = str(fam).strip()
            if fam_str:
                fam_df = df[df["product_family"] == fam]
                routes[fam_str] = self.discover_canonical_sequence(fam_df)

        if not routes:
            routes["ALL"] = self.discover_canonical_sequence(df)
        return routes

    def check_routing_divergence(
        self,
        routes: Dict[str, List[str]],
    ) -> Tuple[bool, str]:
        """Detect whether multiple product families follow distinct manufacturing routes."""
        if len(routes) <= 1:
            return False, "OBSERVED_LINEAR_ROUTING"

        first_route = next(iter(routes.values()))
        for fam, route in routes.items():
            if route != first_route:
                return True, "DIVERGENT_MULTI_FAMILY_ROUTING"

        return False, "OBSERVED_LINEAR_ROUTING"

    def assess_sequence_certainty(
        self,
        events_df: pd.DataFrame,
        canonical_sequence: List[str],
    ) -> str:
        """Classify sequence certainty as OBSERVED_EXACT_SEQUENCE or INFERRED_CONSENSUS_SEQUENCE."""
        if not canonical_sequence or events_df.empty or "case_id" not in events_df.columns:
            return "UNKNOWN_SEQUENCE"

        df = events_df.copy()
        if "start_time" in df.columns:
            df["_parsed_start"] = pd.to_datetime(df["start_time"], errors="coerce")
            df.sort_values(by=["case_id", "_parsed_start"], inplace=True)

        all_exact = True
        for _, grp in df.groupby("case_id"):
            observed_seq = list(dict.fromkeys(grp["activity"]))
            observed_seq = [a for a in observed_seq if a in canonical_sequence]
            expected_sub = [a for a in canonical_sequence if a in grp["activity"].values]
            if observed_seq != expected_sub:
                all_exact = False
                break

        return "OBSERVED_EXACT_SEQUENCE" if all_exact else "INFERRED_CONSENSUS_SEQUENCE"

    def discover_canonical_sequence(
        self,
        events_df: pd.DataFrame,
        product_family_filter: Optional[str] = None,
    ) -> List[str]:
        """Discover the representative linear operation sequence across orders.

        If product_family_filter is provided and valid, isolates routing for that family.
        For single-order views, follows exact chronological start timestamps.
        For multi-order datasets, determines canonical order via average chronological
        position (rank) within each order's lifecycle.
        """
        if events_df.empty or "activity" not in events_df.columns:
            return []

        df = events_df.copy()
        if product_family_filter and product_family_filter != "ALL" and "product_family" in df.columns:
            df = df[df["product_family"] == product_family_filter]
            if df.empty:
                return []

        if "case_id" not in df.columns:
            df["case_id"] = "DEFAULT_CASE"

        sort_cols = ["case_id"]
        if "start_time" in df.columns:
            df["_parsed_start"] = pd.to_datetime(df["start_time"], errors="coerce")
            sort_cols.append("_parsed_start")
        if "event_id" in df.columns:
            sort_cols.append("event_id")

        if len(sort_cols) > 1:
            df.sort_values(by=sort_cols, inplace=True)

        # Compute position rank within each case
        df["_case_pos"] = df.groupby("case_id").cumcount()

        # Mean position rank across all production orders
        activity_ranks = (
            df.groupby("activity")["_case_pos"]
            .mean()
            .sort_values(ascending=True)
        )
        return list(activity_ranks.index)

    def identify_repeated_activities(
        self,
        events_df: pd.DataFrame,
    ) -> Set[str]:
        """Detect activities that occur more than once within any single order."""
        if events_df.empty or "activity" not in events_df.columns:
            return set()

        if "case_id" not in events_df.columns:
            # If no case_id, check if activity appears more than once in the dataset
            counts = events_df["activity"].value_counts()
            return set(counts[counts > 1].index)

        counts = events_df.groupby(["case_id", "activity"]).size()
        repeated = counts[counts > 1].reset_index()["activity"].unique()
        return set(repeated)

    def calculate_inter_process_waiting(
        self,
        events_df: pd.DataFrame,
        sequence: List[str],
    ) -> List[VSMTransitionEdge]:
        """Calculate observable queueing time between consecutive operations across orders."""
        transitions: List[VSMTransitionEdge] = []
        if len(sequence) < 2 or events_df.empty:
            return transitions

        df = events_df.copy()
        if "case_id" not in df.columns:
            df["case_id"] = "DEFAULT_CASE"

        if "start_time" in df.columns and "end_time" in df.columns:
            df["_start"] = pd.to_datetime(df["start_time"], errors="coerce")
            df["_end"] = pd.to_datetime(df["end_time"], errors="coerce")
        else:
            df["_start"] = None
            df["_end"] = None

        for i in range(len(sequence) - 1):
            act_a = sequence[i]
            act_b = sequence[i + 1]

            wait_times: List[float] = []
            order_count = 0

            for _, group in df.groupby("case_id"):
                events_a = group[group["activity"] == act_a]
                events_b = group[group["activity"] == act_b]

                if not events_a.empty and not events_b.empty:
                    order_count += 1
                    # Pair each execution of A with its directly succeeding occurrence of B
                    paired = False
                    for _, row_a in events_a.iterrows():
                        end_a = row_a.get("_end")
                        if pd.notna(end_a):
                            # Find subsequent B that starts at or after end_a
                            subsequent_b = events_b[events_b["_start"] >= end_a]
                            if not subsequent_b.empty:
                                start_b = subsequent_b["_start"].min()
                                diff_sec = (start_b - end_a).total_seconds()
                                wait_times.append(max(0.0, diff_sec / 60.0))
                                paired = True
                                break
                    if not paired:
                        # Check for overlapping B (starts before A finishes)
                        for _, row_a in events_a.iterrows():
                            end_a = row_a.get("_end")
                            start_a = row_a.get("_start")
                            if pd.notna(end_a) and pd.notna(start_a):
                                overlap_b = events_b[(events_b["_start"] < end_a) & (events_b["_end"] > start_a)]
                                if not overlap_b.empty:
                                    wait_times.append(0.0)
                                    paired = True
                                    break
                    if not paired:
                        # Fallback: simple delta between first B start and last A end if chronologically positive
                        min_start_b = events_b["_start"].dropna().min()
                        max_end_a = events_a["_end"].dropna().max()
                        if pd.notna(min_start_b) and pd.notna(max_end_a) and min_start_b >= max_end_a:
                            wait_times.append(max(0.0, (min_start_b - max_end_a).total_seconds() / 60.0))

            if wait_times:
                mean_wait = float(np.mean(wait_times))
                median_wait = float(np.median(wait_times))
                status = "CALCULATED_GAP"
            else:
                mean_wait = None
                median_wait = None
                status = "GAP_UNAVAILABLE"

            transitions.append(
                VSMTransitionEdge(
                    from_step_index=i + 1,
                    from_activity=act_a,
                    to_step_index=i + 2,
                    to_activity=act_b,
                    mean_waiting_time_minutes=mean_wait,
                    median_waiting_time_minutes=median_wait,
                    inventory_status=status,
                    order_count=order_count,
                    mean_transition_gap_minutes=mean_wait,
                    median_transition_gap_minutes=median_wait,
                )
            )

        return transitions

    def detect_bottlenecks(
        self,
        nodes: List[VSMProcessNode],
        transitions: List[VSMTransitionEdge],
        events_df: pd.DataFrame,
    ) -> List[BottleneckFinding]:
        """Evidence-based detection of manufacturing bottlenecks and variability risks.

        Applies transparent statistical rules:
        0. Confirmed Capacity Constraint: Only if takt/capacity limits provided and exceeded.
        1. Cycle Time Pacer: Highest median cycle time operation (Drum / Pace-Maker candidate).
        2. High-Duration Secondary Candidate: Substantially above stream median (strictly > 75th percentile).
        3. High Variability Risk: CV% > threshold ONLY when sample size N >= min_observations_for_outliers.
        4. Waste-Dominated Activity: NVA contribution > 40% of activity processing time.
        5. Excessive Waiting Queue: Upstream buffer exceeds stream mean wait by > 1.5x and > 5.0m.
        6. Repeated Operation Churn: Recurrent rework loops within single orders.
        """
        findings: List[BottleneckFinding] = []
        if not nodes:
            return findings

        median_durations = [n.median_processing_time for n in nodes]
        mean_durations = [n.mean_processing_time for n in nodes]
        stream_mean_median = float(np.mean(median_durations)) if median_durations else 0.0
        stream_median_median = float(np.median(median_durations)) if median_durations else 0.0
        p75_duration = float(np.percentile(median_durations, self.bottleneck_percentile)) if median_durations else 0.0
        max_duration = max(median_durations) if median_durations else 0.0

        # 0. Confirmed Capacity Constraint (Takt Time or Stated Capacity Limit)
        capacity_target = self.capacity_limit_minutes or self.takt_time_minutes
        if capacity_target is not None and capacity_target > 0:
            for node in nodes:
                if node.median_processing_time > capacity_target:
                    node.is_bottleneck_candidate = True
                    node.bottleneck_reasons.append(f"Exceeds takt/capacity target ({capacity_target:.1f}m)")
                    findings.append(
                        BottleneckFinding(
                            activity=node.activity,
                            category="CAPACITY_CONSTRAINT",
                            metric_name="Median Processing Time vs Takt/Capacity Target",
                            observed_value=node.median_processing_time,
                            comparison_baseline=capacity_target,
                            evidence_level=BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT,
                            evidence_type="CAPACITY_DEMAND_GAP",
                            min_sample_required=1,
                            sample_size_observed=node.observation_count,
                            reason=(
                                f"Activity '{node.activity}' exhibits median cycle time ({node.median_processing_time:.2f}m) "
                                f"strictly exceeding the verified operational takt/capacity threshold ({capacity_target:.2f}m)."
                            ),
                            recommended_investigation=(
                                "Capacity deficit confirmed against customer demand. Implement line rebalancing, "
                                "parallel machine routing, or cycle time elimination."
                            ),
                            interpretation_limitation=(
                                f"Confirmed constraint against verified takt/capacity benchmark of {capacity_target:.2f}m."
                            ),
                        )
                    )

        # 1. Primary Cycle Time Pacer (Drum / Pace-Maker candidate)
        for node in nodes:
            if node.median_processing_time == max_duration and max_duration > 0:
                node.is_bottleneck_candidate = True
                node.bottleneck_reasons.append("Highest median cycle time (Pace-Maker)")
                findings.append(
                    BottleneckFinding(
                        activity=node.activity,
                        category="CYCLE_TIME_PACER",
                        metric_name="Median Processing Time",
                        observed_value=node.median_processing_time,
                        comparison_baseline=stream_mean_median,
                        evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                        evidence_type="DESCRIPTIVE_PACE_MAKER",
                        min_sample_required=1,
                        sample_size_observed=node.observation_count,
                        reason=(
                            f"Activity '{node.activity}' exhibits the longest median processing duration "
                            f"({node.median_processing_time:.2f}m) in the value stream, making it the primary "
                            f"pace-maker and takt-time bottleneck candidate."
                        ),
                        recommended_investigation=(
                            "Investigate single-piece flow feasibility, perform SMED setup reduction, "
                            "and evaluate line re-balancing to redistribute workload."
                        ),
                        interpretation_limitation=(
                            "Observed pace-maker based on historical shop logs. Does not constitute a confirmed "
                            "capacity constraint without customer takt or capacity limits."
                        ),
                    )
                )
            elif (
                len(nodes) > 3
                and node.median_processing_time < max_duration
                and node.median_processing_time > p75_duration
                and p75_duration > stream_median_median
                and node.median_processing_time > 0
            ):
                node.is_bottleneck_candidate = True
                node.bottleneck_reasons.append("Secondary pace-maker (> 75th percentile)")
                findings.append(
                    BottleneckFinding(
                        activity=node.activity,
                        category="SECONDARY_PACE_MAKER",
                        metric_name="Median Processing Time",
                        observed_value=node.median_processing_time,
                        comparison_baseline=p75_duration,
                        evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                        evidence_type="SECONDARY_PACE_MAKER",
                        min_sample_required=1,
                        sample_size_observed=node.observation_count,
                        reason=(
                            f"Processing duration ({node.median_processing_time:.2f}m) ranks substantially above "
                            f"the stream 75th percentile threshold ({p75_duration:.2f}m)."
                        ),
                        recommended_investigation="Review tooling parameters and explore parallel routing.",
                        interpretation_limitation="Observed high-cycle-time step relative to other operations.",
                    )
                )

        # 2. High Variability Detection (Gated by min_observations_for_outliers)
        for node in nodes:
            if (
                node.std_processing_time is not None
                and node.mean_processing_time > 0
                and node.std_processing_time > 0
            ):
                cv = (node.std_processing_time / node.mean_processing_time) * 100.0
                if cv >= self.high_variability_cv_threshold:
                    if node.observation_count >= self.min_observations_for_outliers:
                        node.is_bottleneck_candidate = True
                        node.bottleneck_reasons.append(f"High variability (CV {cv:.1f}%)")
                        findings.append(
                            BottleneckFinding(
                                activity=node.activity,
                                category="HIGH_VARIABILITY_RISK",
                                metric_name="Coefficient of Variation (CV%)",
                                observed_value=cv,
                                comparison_baseline=self.high_variability_cv_threshold,
                                evidence_level=BottleneckEvidenceLevel.STATISTICAL_OUTLIER,
                                evidence_type="INFERENTIAL_STATISTICAL_OUTLIER",
                                min_sample_required=self.min_observations_for_outliers,
                                sample_size_observed=node.observation_count,
                                reason=(
                                    f"Activity '{node.activity}' shows substantial cycle-time variability "
                                    f"(CV={cv:.1f}%, std={node.std_processing_time:.2f}m against mean={node.mean_processing_time:.2f}m "
                                    f"across N={node.observation_count} observations). "
                                    f"High variability destabilizes downstream flow and generates unpredictable lead times."
                                ),
                                recommended_investigation=(
                                    "Conduct 5S and standard work audits. Check for operator technique variation, "
                                    "material inconsistency, or intermittent machine maintenance issues."
                                ),
                                interpretation_limitation=(
                                    f"Inferential conclusion supported by sample size N={node.observation_count} "
                                    f"(>= min requirement of {self.min_observations_for_outliers})."
                                ),
                            )
                        )

        # 3. Waste-Dominated Activity (NVA > 40%)
        for node in nodes:
            if node.total_processing_time > 0:
                nva_ratio = (node.nva_time_minutes / node.total_processing_time) * 100.0
                if nva_ratio > 40.0:
                    node.is_bottleneck_candidate = True
                    node.bottleneck_reasons.append(f"Waste-dominated ({nva_ratio:.1f}% NVA)")
                    findings.append(
                        BottleneckFinding(
                            activity=node.activity,
                            category="WASTE_DOMINATED",
                            metric_name="Non-Value-Added (NVA) Percentage",
                            observed_value=nva_ratio,
                            comparison_baseline=0.0,
                            evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                            evidence_type="WASTE_CONCENTRATION",
                            min_sample_required=1,
                            sample_size_observed=node.observation_count,
                            reason=(
                                f"Activity '{node.activity}' consumes {node.nva_time_minutes:.1f} minutes of "
                                f"pure Non-Value-Added waste ({nva_ratio:.1f}% of its total duration)."
                            ),
                            recommended_investigation=(
                                "Root-cause non-conformance defects causing rework or repeat operations. "
                                "Eliminate unnecessary inspection loops through mistake-proofing (Poka-Yoke)."
                            ),
                            interpretation_limitation="Derived from Lean classification rules; reflects non-value work.",
                        )
                    )

        # 4. Excessive Queue Accumulation / Elapsed Transition Gap Before Process
        measured_waits = [t.mean_waiting_time_minutes for t in transitions if t.mean_waiting_time_minutes is not None]
        if measured_waits:
            mean_stream_wait = float(np.mean(measured_waits))
            for trans in transitions:
                if trans.mean_waiting_time_minutes is not None and (
                    (trans.mean_waiting_time_minutes > (1.5 * mean_stream_wait) and trans.mean_waiting_time_minutes > 5.0)
                    or (mean_stream_wait == 0.0 and trans.mean_waiting_time_minutes > 5.0)
                ):
                    target_nodes = [n for n in nodes if n.activity == trans.to_activity]
                    for tn in target_nodes:
                        tn.is_bottleneck_candidate = True
                        tn.bottleneck_reasons.append(f"Preceding elapsed transition gap ({trans.mean_waiting_time_minutes:.1f}m gap)")

                    findings.append(
                        BottleneckFinding(
                            activity=trans.to_activity,
                            category="QUEUE_ACCUMULATION",
                            metric_name="Preceding Elapsed Transition Gap",
                            observed_value=trans.mean_waiting_time_minutes,
                            comparison_baseline=mean_stream_wait,
                            evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                            evidence_type="ELAPSED_TRANSITION_GAP",
                            min_sample_required=1,
                            sample_size_observed=trans.order_count,
                            reason=(
                                f"Unattributed elapsed time between '{trans.from_activity}' and '{trans.to_activity}' "
                                f"averages {trans.mean_waiting_time_minutes:.1f} minutes, exceeding the stream "
                                f"mean gap ({mean_stream_wait:.1f}m). Work is accumulating or transitioning before '{trans.to_activity}'."
                            ),
                            recommended_investigation=(
                                f"Examine batch size between '{trans.from_activity}' and '{trans.to_activity}'. "
                                f"Implement FIFO lanes, pull replenishment, or supermarket sizing."
                            ),
                            interpretation_limitation=(
                                "Calculated inter-event elapsed gap. Without direct queue/buffer inventory sensors, "
                                "this reflects total wall-clock time between operations rather than verified physical queue depth."
                            ),
                        )
                    )

        # 5. Repeated Operation Churn (Looping / Rework risk)
        for node in nodes:
            if node.is_repeated:
                node.is_bottleneck_candidate = True
                node.bottleneck_reasons.append("Repeated operation loop (churn)")
                findings.append(
                    BottleneckFinding(
                        activity=node.activity,
                        category="REPEATED_OPERATION_CHURN",
                        metric_name="Repeated Activity Occurrences",
                        observed_value=float(node.observation_count),
                        comparison_baseline=float(node.order_count),
                        evidence_level=BottleneckEvidenceLevel.STATISTICAL_OUTLIER,
                        evidence_type="REWORK_LOOP_CHURN",
                        min_sample_required=1,
                        sample_size_observed=node.observation_count,
                        reason=(
                            f"Activity '{node.activity}' occurs multiple times within individual production orders "
                            f"({node.observation_count} occurrences across {node.order_count} orders), "
                            f"indicating process rework, iterative adjustments, or loop churn."
                        ),
                        recommended_investigation=(
                            "Investigate why repeated executions occur. Check first-pass yield, defect repair procedures, "
                            "and tooling wear."
                        ),
                        interpretation_limitation="Indicates multiple distinct executions of same activity within single case.",
                    )
                )

        return findings

    def generate_current_state_vsm(
        self,
        classified_events: pd.DataFrame,
        product_family_filter: Optional[str] = None,
        order_filter: Optional[str] = None,
    ) -> CurrentStateVSM:
        """Construct full Current-State Value Stream Map from classified events."""
        df = classified_events.copy()
        if df.empty:
            empty_timeline = VSMTimeline(
                total_lead_time_minutes=0.0,
                total_active_processing_minutes=0.0,
                total_waiting_time_minutes=0.0,
                total_va_minutes=0.0,
                total_nnva_minutes=0.0,
                total_nva_minutes=0.0,
                total_unknown_minutes=0.0,
                pce_pct=None,
                pce_eligible=False,
                pce_eligibility_reason="Dataset contains zero records.",
            )
            return CurrentStateVSM(
                product_family=product_family_filter or "ALL",
                order_filter=order_filter,
                nodes=[],
                transitions=[],
                timeline=empty_timeline,
                bottlenecks=[],
                metadata={"total_orders": 0, "total_events": 0},
            )

        # Discover routing per product family prior to filtering
        family_routes = self.discover_product_family_routes(df)
        is_divergent, multi_routing_type = self.check_routing_divergence(family_routes)

        # Apply filtering
        if product_family_filter and product_family_filter != "ALL" and "product_family" in df.columns:
            df = df[df["product_family"] == product_family_filter]
        if order_filter and order_filter != "ALL" and "case_id" in df.columns:
            df = df[df["case_id"] == order_filter]

        if df.empty:
            empty_timeline = VSMTimeline(
                total_lead_time_minutes=0.0,
                total_active_processing_minutes=0.0,
                total_waiting_time_minutes=0.0,
                total_va_minutes=0.0,
                total_nnva_minutes=0.0,
                total_nva_minutes=0.0,
                total_unknown_minutes=0.0,
                pce_pct=None,
                pce_eligible=False,
                pce_eligibility_reason="Filtered view contains zero matching events.",
            )
            return CurrentStateVSM(
                product_family=product_family_filter or "ALL",
                order_filter=order_filter,
                nodes=[],
                transitions=[],
                timeline=empty_timeline,
                bottlenecks=[],
                metadata={"total_orders": 0, "total_events": 0},
            )

        # Ensure essential columns exist
        if "case_id" not in df.columns:
            df["case_id"] = "DEFAULT_CASE"
        if "duration_minutes" not in df.columns:
            if "start_time" in df.columns and "end_time" in df.columns:
                st_parsed = pd.to_datetime(df["start_time"], errors="coerce")
                et_parsed = pd.to_datetime(df["end_time"], errors="coerce")
                df["duration_minutes"] = (et_parsed - st_parsed).dt.total_seconds() / 60.0
            else:
                df["duration_minutes"] = 0.0
        if "value_classification" not in df.columns:
            df["value_classification"] = "UNKNOWN"

        # 1. Process Sequence Discovery & Certainty
        sequence = self.discover_canonical_sequence(df, product_family_filter=product_family_filter)
        repeated_activities = self.identify_repeated_activities(df)
        seq_certainty = self.assess_sequence_certainty(df, sequence)

        # 2. Process Node Metric Construction
        nodes: List[VSMProcessNode] = []
        for idx, act in enumerate(sequence, start=1):
            act_subset = df[df["activity"] == act]

            durations = pd.to_numeric(act_subset["duration_minutes"], errors="coerce").dropna()
            mean_dur = float(durations.mean()) if not durations.empty else 0.0
            median_dur = float(durations.median()) if not durations.empty else 0.0
            std_dur = float(durations.std(ddof=1)) if len(durations) > 1 else None
            total_dur = float(durations.sum()) if not durations.empty else 0.0

            # Identify setup time if activity represents setup or has setup in name
            setup_time: Optional[float] = None
            if "setup" in act.lower():
                setup_time = mean_dur

            # Classifications split
            cls_col = act_subset.get("value_classification", pd.Series(["UNKNOWN"] * len(act_subset)))
            va_time = float(act_subset[cls_col == "VA"]["duration_minutes"].sum()) if not act_subset.empty else 0.0
            nnva_time = float(act_subset[cls_col == "NNVA"]["duration_minutes"].sum()) if not act_subset.empty else 0.0
            nva_time = float(act_subset[cls_col == "NVA"]["duration_minutes"].sum()) if not act_subset.empty else 0.0
            unk_time = float(act_subset[cls_col == "UNKNOWN"]["duration_minutes"].sum()) if not act_subset.empty else 0.0

            dominant = str(cls_col.mode().iloc[0]) if not cls_col.empty else "UNKNOWN"

            # Machine and Operator assignments
            machines = (
                [str(m) for m in act_subset["machine_id"].dropna().unique() if str(m).strip()]
                if "machine_id" in act_subset.columns else []
            )
            operators = (
                [str(o) for o in act_subset["operator_id"].dropna().unique() if str(o).strip()]
                if "operator_id" in act_subset.columns else []
            )

            orders_processed = int(act_subset["case_id"].nunique()) if "case_id" in act_subset.columns else 1

            has_evidence_doc = bool("evidence_document_id" in act_subset.columns and act_subset["evidence_document_id"].notna().any())
            meta_src = str(act_subset["metadata_source"].iloc[0]) if "metadata_source" in act_subset.columns and not act_subset.empty and pd.notna(act_subset["metadata_source"].iloc[0]) else "unspecified"
            rev_status = str(act_subset["review_status"].iloc[0]) if "review_status" in act_subset.columns and not act_subset.empty and pd.notna(act_subset["review_status"].iloc[0]) else "automated"

            # Distinguish evidence origin and review authority
            if "audit" in meta_src.lower():
                review_state = "VERIFIED_BY_AUTHORIZED_REVIEWER"
                evidence_origin = f"SUPPLIED_IN_INPUT_DATASET (Audit: {meta_src})"
            elif rev_status == "verified":
                review_state = "VERIFIED_BY_AUTHORIZED_REVIEWER"
                evidence_origin = "VERIFIED_REVIEW"
            elif dominant == "UNKNOWN":
                review_state = "PENDING_EXPERT_REVIEW"
                evidence_origin = "UNVERIFIED_OR_AMBIGUOUS_EVIDENCE"
            elif has_evidence_doc or meta_src != "unspecified":
                review_state = "AUTOMATED_RULE_BASED_CLASSIFICATION"
                evidence_origin = "SUPPLIED_IN_INPUT_DATASET"
            else:
                review_state = "AUTOMATED_RULE_BASED_CLASSIFICATION"
                evidence_origin = "INFERRED_FROM_ACTIVITY_NAME"

            measurement_basis = {
                "cycle_time": "MEASURED (start_time to end_time duration, minutes)",
                "uptime": "UNMEASURED (no machine state telemetry available in shop log)",
                "setup_time": "DERIVED (from setup activity duration)" if setup_time is not None else "NOT_APPLICABLE",
                "value_classification": f"GOVERNED (evaluated under {self.rule_version})",
                "evidence_origin": evidence_origin,
                "review_authority": review_state,
            }

            nodes.append(
                VSMProcessNode(
                    step_index=idx,
                    activity=act,
                    mean_processing_time=mean_dur,
                    median_processing_time=median_dur,
                    std_processing_time=std_dur,
                    total_processing_time=total_dur,
                    setup_time_minutes=setup_time,
                    uptime_pct=None,  # Availability unmeasured in standard shop logs
                    va_time_minutes=va_time,
                    nnva_time_minutes=nnva_time,
                    nva_time_minutes=nva_time,
                    unknown_time_minutes=unk_time,
                    dominant_classification=dominant,
                    order_count=orders_processed,
                    observation_count=len(act_subset),
                    is_repeated=(act in repeated_activities),
                    assigned_machines=sorted(machines),
                    assigned_operators=sorted(operators),
                    measurement_basis=measurement_basis,
                )
            )

        # 3. Transitions & Observable Buffers
        transitions = self.calculate_inter_process_waiting(df, sequence)

        # 4. Bottleneck Detection
        bottlenecks = self.detect_bottlenecks(nodes, transitions, df)

        # 5. VSM Timeline Computation (Consistent with VSM KPI Engine)
        try:
            order_kpis = calculate_order_vsm_kpis(df)
            plant_sum = calculate_plant_vsm_summary(order_kpis)
        except Exception as e:
            logger.warning("Could not calculate order KPIs from subset: %s", e)
            order_kpis = pd.DataFrame()
            plant_sum = {}

        total_lead = float(plant_sum["mean_lead_time_minutes"]) if pd.notna(plant_sum.get("mean_lead_time_minutes")) else 0.0
        total_active = float(plant_sum["mean_active_processing_minutes"]) if pd.notna(plant_sum.get("mean_active_processing_minutes")) else 0.0
        total_wait = float(plant_sum["mean_estimated_non_processing_minutes"]) if pd.notna(plant_sum.get("mean_estimated_non_processing_minutes")) else 0.0

        tot_va = float(plant_sum.get("total_va_minutes", 0.0))
        tot_nnva = float(plant_sum.get("total_nnva_minutes", 0.0))
        tot_nva = float(plant_sum.get("total_nva_minutes", 0.0))
        tot_unk = float(plant_sum.get("total_unknown_minutes", 0.0))

        pce_val = plant_sum.get("mean_order_pce_pct")
        is_eligible = pd.notna(pce_val) and pce_val is not None
        pce_reason = (
            "Verified complete orders with 100% verified Lean classifications."
            if is_eligible
            else "Contains UNKNOWN classifications or incomplete orders; PCE is unverified per Lean research protocol."
        )

        # Step ladder segments for visualization
        ladder_steps: List[Dict[str, Any]] = []
        for i, node in enumerate(nodes):
            wait_val = 0.0
            if i > 0 and i - 1 < len(transitions):
                t_wait = transitions[i - 1].mean_waiting_time_minutes
                wait_val = t_wait if t_wait is not None else 0.0

            ladder_steps.append({
                "step_index": node.step_index,
                "activity": node.activity,
                "waiting_time_minutes": round(wait_val, 2),
                "processing_time_minutes": round(node.mean_processing_time, 2),
                "classification": node.dominant_classification,
            })

        timeline = VSMTimeline(
            total_lead_time_minutes=total_lead,
            total_active_processing_minutes=total_active,
            total_waiting_time_minutes=total_wait,
            total_va_minutes=tot_va,
            total_nnva_minutes=tot_nnva,
            total_nva_minutes=tot_nva,
            total_unknown_minutes=tot_unk,
            pce_pct=float(pce_val) if is_eligible else None,
            pce_eligible=is_eligible,
            pce_eligibility_reason=pce_reason,
            ladder_steps=ladder_steps,
        )

        metadata = {
            "total_orders": int(df["case_id"].nunique()) if "case_id" in df.columns else 1,
            "total_events": len(df),
            "operations_count": len(nodes),
            "repeated_operations_count": len([n for n in nodes if n.is_repeated]),
            "bottlenecks_detected": len(bottlenecks),
            "has_divergent_routes": is_divergent if (not product_family_filter or product_family_filter == "ALL") else False,
            "routing_type": multi_routing_type if (not product_family_filter or product_family_filter == "ALL") else "SINGLE_FAMILY_ROUTING",
            "routing_confidence": "UNCERTAIN_COMBINED_STREAM" if (is_divergent and (not product_family_filter or product_family_filter == "ALL")) else ("CONFIRMED" if seq_certainty == "OBSERVED_EXACT_SEQUENCE" else "INFERRED"),
            "sequence_certainty": seq_certainty,
            "family_routes": family_routes,
            "min_observations_for_outliers": self.min_observations_for_outliers,
            "capacity_constraints_evaluated": bool(self.capacity_limit_minutes or self.takt_time_minutes),
            "measurement_definitions": {
                "processing_time": "Measured duration of activity execution from start to finish.",
                "waiting_time": "Elapsed gap between preceding event finish and next event start for same order.",
                "lead_time": "Total wall-clock duration from first order event start to final event finish.",
                "uptime": "Explicitly unmeasured/unavailable in timestamp logs without machine state telemetry.",
            },
            "metric_definitions": {
                "cycle_time": {
                    "definition": "Measured wall-clock elapsed duration of the activity execution from start_time to end_time.",
                    "unit": "minutes",
                    "calculation_method": "Timestamp difference or validated duration column.",
                    "data_availability": "Measured",
                    "type": "MEASURED",
                },
                "lead_time": {
                    "definition": "Total wall-clock duration from the earliest order activity start to the latest activity finish.",
                    "unit": "minutes",
                    "calculation_method": "Order boundary timestamp subtraction (order_end - order_start).",
                    "data_availability": "Derived from order timestamps",
                    "type": "DERIVED",
                },
                "active_processing_time": {
                    "definition": "Cumulative active operation duration across the order lifecycle.",
                    "unit": "minutes",
                    "calculation_method": "1D interval-union algorithm merging parallel/overlapping executions.",
                    "data_availability": "Derived from event intervals",
                    "type": "DERIVED",
                },
                "waiting_time": {
                    "definition": "Non-processing buffer time between consecutive operations.",
                    "unit": "minutes",
                    "calculation_method": "Lead time minus interval-union active processing time, or inter-event gap subtraction.",
                    "data_availability": "Derived from inter-process boundaries",
                    "type": "DERIVED",
                },
                "uptime_availability": {
                    "definition": "Operational machine availability percentage.",
                    "unit": "percentage",
                    "calculation_method": "None (unmeasured without discrete machine state telemetry).",
                    "data_availability": "Unmeasured",
                    "type": "UNMEASURED",
                },
                "process_cycle_efficiency": {
                    "definition": "Ratio of Value-Added (VA) duration to Total Order Lead Time.",
                    "unit": "percentage",
                    "calculation_method": "(Total VA / Total Lead Time) * 100 with strict gating requiring 100% verified non-UNKNOWN classifications.",
                    "data_availability": "Derived (Guarded)",
                    "type": "DERIVED",
                },
            },
        }

        return CurrentStateVSM(
            product_family=product_family_filter or "ALL",
            order_filter=order_filter,
            nodes=nodes,
            transitions=transitions,
            timeline=timeline,
            bottlenecks=bottlenecks,
            metadata=metadata,
        )


def generate_vsm_html_diagram(vsm: CurrentStateVSM) -> str:
    """Generate self-contained, responsive HTML/CSS diagram of Current-State VSM."""
    if not vsm.nodes:
        return "<div style='padding: 20px; color: #666; font-style: italic;'>No process nodes available to render VSM.</div>"

    cls_colors = {
        "VA": ("#d4edda", "#155724", "#28a745"),
        "NNVA": ("#fff3cd", "#856404", "#ffc107"),
        "NVA": ("#f8d7da", "#721c24", "#dc3545"),
        "UNKNOWN": ("#e2e3e5", "#383d41", "#6c757d"),
    }

    cards_html = []
    for i, node in enumerate(vsm.nodes):
        bg, text_color, border_color = cls_colors.get(node.dominant_classification, cls_colors["UNKNOWN"])

        # Bottleneck highlight styling
        card_border = f"3px solid {border_color}"
        badge_html = ""
        if node.is_bottleneck_candidate:
            card_border = "3px dashed #dc3545"
            reasons_txt = ", ".join(node.bottleneck_reasons)
            badge_html = f"<div style='background: #dc3545; color: white; padding: 2px 6px; font-size: 10px; font-weight: bold; border-radius: 4px; margin-bottom: 6px;'>⚠️ BOTTLENECK: {reasons_txt}</div>"

        setup_line = ""
        if node.setup_time_minutes is not None:
            setup_line = f"<div style='display:flex; justify-content:space-between;'><span>Setup Time:</span><b>{node.setup_time_minutes:.1f}m</b></div>"

        std_str = f"±{node.std_processing_time:.1f}m" if node.std_processing_time is not None else "N/A (N=1)"
        mach_str = ", ".join(node.assigned_machines[:2]) if node.assigned_machines else "Unassigned"
        if len(node.assigned_machines) > 2:
            mach_str += f" (+{len(node.assigned_machines)-2})"

        card_html = f"""
        <div style="flex: 0 0 210px; border: {card_border}; border-radius: 8px; background: white; box-shadow: 0 2px 6px rgba(0,0,0,0.06); padding: 12px; margin: 4px; font-family: sans-serif; position: relative;">
            {badge_html}
            <div style="font-size: 11px; color: #888; font-weight: 600; text-transform: uppercase;">Step {node.step_index}</div>
            <div style="font-size: 14px; font-weight: bold; color: #111; margin-bottom: 6px; min-height: 38px; line-height: 1.2;">{node.activity}</div>
            
            <div style="background: {bg}; color: {text_color}; padding: 3px 8px; border-radius: 12px; font-size: 11px; font-weight: bold; display: inline-block; margin-bottom: 8px;">
                {node.dominant_classification}
            </div>

            <div style="font-size: 11px; color: #444; border-top: 1px solid #eee; padding-top: 6px; line-height: 1.5;">
                <div style="display:flex; justify-content:space-between;"><span>Mean CT:</span><b>{node.mean_processing_time:.1f}m</b></div>
                <div style="display:flex; justify-content:space-between;"><span>Median CT:</span><b>{node.median_processing_time:.1f}m</b></div>
                <div style="display:flex; justify-content:space-between;"><span>Variation:</span><b>{std_str}</b></div>
                {setup_line}
                <div style="display:flex; justify-content:space-between;"><span>Resource:</span><b>{mach_str}</b></div>
                <div style="display:flex; justify-content:space-between;"><span>Orders:</span><b>{node.order_count}</b></div>
            </div>
        </div>
        """
        cards_html.append(card_html)

        # Append Transition Arrow & Queue
        if i < len(vsm.transitions):
            trans = vsm.transitions[i]
            if trans.mean_waiting_time_minutes is not None:
                wait_text = f"⏳ Queue<br><b>{trans.mean_waiting_time_minutes:.1f}m</b>"
            else:
                wait_text = "📦 Buffer<br><span style='font-size:9px; color:#888;'>Unmeasured</span>"

            arrow_html = f"""
            <div style="flex: 0 0 90px; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 0 4px; text-align: center;">
                <div style="background: #f8f9fa; border: 1px solid #ddd; border-radius: 6px; padding: 4px 6px; font-size: 10px; color: #333; margin-bottom: 4px; line-height: 1.2;">
                    {wait_text}
                </div>
                <div style="font-size: 20px; color: #666; font-weight: bold;">➔</div>
            </div>
            """
            cards_html.append(arrow_html)

    # Timeline Ladder Construction
    ladder_html = []
    for step in vsm.timeline.ladder_steps:
        wait_val = step["waiting_time_minutes"]
        proc_val = step["processing_time_minutes"]
        bg, text_color, _ = cls_colors.get(step["classification"], cls_colors["UNKNOWN"])

        ladder_step_html = f"""
        <div style="flex: 0 0 300px; display: flex; flex-direction: column; font-family: monospace; font-size: 11px; margin: 4px;">
            <div style="background: #e9ecef; border: 1px solid #ced4da; padding: 4px 8px; text-align: center; color: #495057;">
                Wait: <b>{wait_val:.1f}m</b>
            </div>
            <div style="background: {bg}; color: {text_color}; border: 1px solid #ced4da; padding: 4px 8px; text-align: center; font-weight: bold;">
                {step['classification']} Cycle: {proc_val:.1f}m
            </div>
        </div>
        """
        ladder_html.append(ladder_step_html)

    pce_str = f"{vsm.timeline.pce_pct:.1f}%" if vsm.timeline.pce_pct is not None else "Unverified (Pending Specification)"

    html = f"""
    <div style="border: 1px solid #dee2e6; border-radius: 10px; padding: 16px; background: #fafbfc; overflow-x: auto; margin-bottom: 20px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; border-bottom: 2px solid #e9ecef; padding-bottom: 8px;">
            <div style="font-size: 16px; font-weight: bold; color: #212529;">
                📍 Current-State Value Stream Map | Family: <span style="color:#0066cc;">{vsm.product_family}</span>
            </div>
            <div style="font-size: 12px; color: #6c757d;">
                Operations: <b>{len(vsm.nodes)}</b> | Orders: <b>{vsm.metadata.get('total_orders', 1)}</b> | Candidate Bottlenecks: <b style="color:#dc3545;">{len(vsm.bottlenecks)}</b>
            </div>
        </div>

        <div style="display: flex; align-items: center; padding: 10px 0; overflow-x: auto;">
            <div style="flex: 0 0 70px; text-align: center; font-weight: bold; font-size: 12px; color: #495057; border: 1px solid #ccc; border-radius: 6px; padding: 16px 4px; background: #fff;">
                ENTRY<br>📦
            </div>
            <div style="flex: 0 0 40px; text-align: center; font-size: 18px; color: #888;">➔</div>
            {''.join(cards_html)}
            <div style="flex: 0 0 40px; text-align: center; font-size: 18px; color: #888;">➔</div>
            <div style="flex: 0 0 80px; text-align: center; font-weight: bold; font-size: 12px; color: #155724; border: 1px solid #28a745; border-radius: 6px; padding: 16px 4px; background: #d4edda;">
                DISPATCH<br>🚚
            </div>
        </div>

        <div style="margin-top: 16px; border-top: 2px solid #e9ecef; padding-top: 12px;">
            <div style="font-size: 13px; font-weight: bold; color: #343a40; margin-bottom: 6px;">
                ⏱️ VSM Lead Time Ladder (Elapsed Timeline)
            </div>
            <div style="display: flex; overflow-x: auto; padding-bottom: 6px;">
                {''.join(ladder_html)}
            </div>

            <div style="display: flex; justify-content: space-around; background: #fff; border: 1px solid #dee2e6; border-radius: 8px; padding: 10px; margin-top: 8px; font-size: 12px; color: #212529;">
                <div>Total Lead Time: <b style="color:#0066cc;">{vsm.timeline.total_lead_time_minutes:.1f}m</b></div>
                <div>Active Processing: <b style="color:#28a745;">{vsm.timeline.total_active_processing_minutes:.1f}m</b></div>
                <div>Queue / Non-Processing: <b style="color:#ffc107;">{vsm.timeline.total_waiting_time_minutes:.1f}m</b></div>
                <div>Process Cycle Efficiency (PCE): <b style="color:#17a2b8;">{pce_str}</b></div>
            </div>
        </div>
    </div>
    """
    return html
