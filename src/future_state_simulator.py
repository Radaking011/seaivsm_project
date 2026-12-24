"""Future-State Value Stream Mapping (VSM) and Improvement Simulation Engine.

Deterministic, rule-based manufacturing simulation module that models proposed
process improvements (cycle time reduction, setup time reduction, waiting buffer reduction),
evaluates their impact against the Current-State VSM baseline, and produces
verifiable Future-State Value Stream Maps with strict Lean research safeguards.
"""

from __future__ import annotations

import copy
import datetime
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.vsm_generator import (
    BottleneckEvidenceLevel,
    BottleneckFinding,
    CurrentStateVSM,
    CurrentStateVSMGenerator,
    VSMProcessNode,
    VSMTimeline,
    VSMTransitionEdge,
)
from src.vsm_kpi_engine import (
    calculate_order_vsm_kpis,
    calculate_plant_vsm_summary,
    merge_event_intervals,
)

logger = logging.getLogger(__name__)


# =============================================================================
# 1. Improvement Assumption Data Structures
# =============================================================================

@dataclass
class ProcessImprovementAssumption:
    """User-specified improvement parameters for an individual manufacturing operation."""
    activity: str
    cycle_time_reduction_pct: float = 0.0
    setup_time_reduction_pct: float = 0.0
    is_improved: bool = True
    new_classification: Optional[str] = None
    evidence_rationale: str = ""

    def __post_init__(self) -> None:
        if not (0.0 <= self.cycle_time_reduction_pct <= 100.0):
            raise ValueError(
                f"cycle_time_reduction_pct must be between 0.0 and 100.0, "
                f"got {self.cycle_time_reduction_pct} for '{self.activity}'"
            )
        if not (0.0 <= self.setup_time_reduction_pct <= 100.0):
            raise ValueError(
                f"setup_time_reduction_pct must be between 0.0 and 100.0, "
                f"got {self.setup_time_reduction_pct} for '{self.activity}'"
            )
        if self.new_classification is not None:
            allowed = {"VA", "NNVA", "NVA", "UNKNOWN"}
            if self.new_classification not in allowed:
                raise ValueError(
                    f"new_classification '{self.new_classification}' must be one of {allowed}"
                )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "activity": self.activity,
            "cycle_time_reduction_pct": self.cycle_time_reduction_pct,
            "setup_time_reduction_pct": self.setup_time_reduction_pct,
            "is_improved": self.is_improved,
            "new_classification": self.new_classification,
            "evidence_rationale": self.evidence_rationale,
        }


@dataclass
class TransitionImprovementAssumption:
    """User-specified queue/transit buffer reduction between consecutive processes."""
    from_activity: str
    to_activity: str
    waiting_time_reduction_pct: float = 0.0

    def __post_init__(self) -> None:
        if not (0.0 <= self.waiting_time_reduction_pct <= 100.0):
            raise ValueError(
                f"waiting_time_reduction_pct must be between 0.0 and 100.0, "
                f"got {self.waiting_time_reduction_pct} for transition '{self.from_activity} -> {self.to_activity}'"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from_activity": self.from_activity,
            "to_activity": self.to_activity,
            "waiting_time_reduction_pct": self.waiting_time_reduction_pct,
        }


@dataclass
class DemandTaktParameters:
    """Customer demand and shift operating parameters for takt time evaluation."""
    available_operating_minutes: Optional[float] = None
    customer_demand_units: Optional[float] = None

    @property
    def takt_time_minutes(self) -> Optional[float]:
        if (
            self.available_operating_minutes is not None
            and self.customer_demand_units is not None
            and self.customer_demand_units > 0
            and self.available_operating_minutes > 0
        ):
            return float(self.available_operating_minutes / self.customer_demand_units)
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available_operating_minutes": self.available_operating_minutes,
            "customer_demand_units": self.customer_demand_units,
            "takt_time_minutes": round(self.takt_time_minutes, 2) if self.takt_time_minutes is not None else None,
        }


@dataclass
class SimulationScenarioInput:
    """Container for a complete hypothetical improvement scenario."""
    scenario_name: str
    description: str = ""
    process_improvements: Dict[str, ProcessImprovementAssumption] = field(default_factory=dict)
    transition_improvements: List[TransitionImprovementAssumption] = field(default_factory=list)
    takt_parameters: Optional[DemandTaktParameters] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario_name": self.scenario_name,
            "description": self.description,
            "process_improvements": {k: v.to_dict() for k, v in self.process_improvements.items()},
            "transition_improvements": [t.to_dict() for t in self.transition_improvements],
            "takt_parameters": self.takt_parameters.to_dict() if self.takt_parameters else None,
        }


# =============================================================================
# 2. Simulated Future-State Data Structures
# =============================================================================

@dataclass
class SimulatedProcessNode:
    """Future-state process node displaying simulated durations alongside baseline metrics."""
    step_index: int
    activity: str
    baseline_processing_time: float
    simulated_processing_time: float
    cycle_time_reduction_pct: float
    baseline_setup_time: Optional[float]
    simulated_setup_time: Optional[float]
    setup_time_reduction_pct: float
    dominant_classification: str
    classification_changed: bool
    simulated_va_minutes: float
    simulated_nnva_minutes: float
    simulated_nva_minutes: float
    simulated_unknown_minutes: float
    is_bottleneck_candidate: bool = False
    bottleneck_reasons: List[str] = field(default_factory=list)
    takt_time_comparison: Optional[Dict[str, Any]] = None
    measurement_basis: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_index": self.step_index,
            "activity": self.activity,
            "baseline_processing_time": round(self.baseline_processing_time, 2),
            "simulated_processing_time": round(self.simulated_processing_time, 2),
            "cycle_time_reduction_pct": round(self.cycle_time_reduction_pct, 1),
            "baseline_setup_time": round(self.baseline_setup_time, 2) if self.baseline_setup_time is not None else None,
            "simulated_setup_time": round(self.simulated_setup_time, 2) if self.simulated_setup_time is not None else None,
            "setup_time_reduction_pct": round(self.setup_time_reduction_pct, 1),
            "dominant_classification": self.dominant_classification,
            "classification_changed": self.classification_changed,
            "simulated_va_minutes": round(self.simulated_va_minutes, 2),
            "simulated_nnva_minutes": round(self.simulated_nnva_minutes, 2),
            "simulated_nva_minutes": round(self.simulated_nva_minutes, 2),
            "simulated_unknown_minutes": round(self.simulated_unknown_minutes, 2),
            "is_bottleneck_candidate": self.is_bottleneck_candidate,
            "bottleneck_reasons": self.bottleneck_reasons,
            "takt_time_comparison": self.takt_time_comparison,
            "measurement_basis": self.measurement_basis,
        }


@dataclass
class SimulatedTransitionEdge:
    """Future-state queue/transition showing simulated buffer times."""
    from_step_index: int
    from_activity: str
    to_step_index: int
    to_activity: str
    baseline_waiting_time_minutes: Optional[float]
    simulated_waiting_time_minutes: Optional[float]
    waiting_reduction_pct: float
    inventory_status: str
    order_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from_step_index": self.from_step_index,
            "from_activity": self.from_activity,
            "to_step_index": self.to_step_index,
            "to_activity": self.to_activity,
            "baseline_waiting_time_minutes": round(self.baseline_waiting_time_minutes, 2) if self.baseline_waiting_time_minutes is not None else None,
            "simulated_waiting_time_minutes": round(self.simulated_waiting_time_minutes, 2) if self.simulated_waiting_time_minutes is not None else None,
            "waiting_reduction_pct": round(self.waiting_reduction_pct, 1),
            "inventory_status": self.inventory_status,
            "order_count": self.order_count,
        }


@dataclass
class SimulatedTimeline:
    """Timeline ladder and aggregate performance comparison for the future state."""
    baseline_lead_time_minutes: float
    simulated_lead_time_minutes: float
    lead_time_reduction_minutes: float
    lead_time_reduction_pct: float
    baseline_active_processing_minutes: float
    simulated_active_processing_minutes: float
    active_processing_reduction_minutes: float
    active_processing_reduction_pct: float
    baseline_waiting_time_minutes: float
    simulated_waiting_time_minutes: float
    waiting_time_reduction_minutes: float
    waiting_time_reduction_pct: float
    simulated_va_minutes: float
    simulated_nnva_minutes: float
    simulated_nva_minutes: float
    simulated_unknown_minutes: float
    baseline_pce_pct: Optional[float]
    simulated_pce_pct: Optional[float]
    pce_improvement_percentage_points: Optional[float]
    pce_eligible: bool
    pce_eligibility_reason: str
    ladder_steps: List[Dict[str, Any]] = field(default_factory=list)
    simulated_transition_gap_minutes: Optional[float] = None
    baseline_transition_gap_minutes: Optional[float] = None
    transition_gap_reduction_minutes: Optional[float] = None
    transition_gap_reduction_pct: Optional[float] = None

    def __post_init__(self) -> None:
        if self.simulated_transition_gap_minutes is None:
            self.simulated_transition_gap_minutes = self.simulated_waiting_time_minutes
        if self.baseline_transition_gap_minutes is None:
            self.baseline_transition_gap_minutes = self.baseline_waiting_time_minutes
        if self.transition_gap_reduction_minutes is None:
            self.transition_gap_reduction_minutes = self.waiting_time_reduction_minutes
        if self.transition_gap_reduction_pct is None:
            self.transition_gap_reduction_pct = self.waiting_time_reduction_pct

    def to_dict(self) -> Dict[str, Any]:
        return {
            "baseline_lead_time_minutes": round(self.baseline_lead_time_minutes, 2),
            "simulated_lead_time_minutes": round(self.simulated_lead_time_minutes, 2),
            "lead_time_reduction_minutes": round(self.lead_time_reduction_minutes, 2),
            "lead_time_reduction_pct": round(self.lead_time_reduction_pct, 2),
            "baseline_active_processing_minutes": round(self.baseline_active_processing_minutes, 2),
            "simulated_active_processing_minutes": round(self.simulated_active_processing_minutes, 2),
            "active_processing_reduction_minutes": round(self.active_processing_reduction_minutes, 2),
            "active_processing_reduction_pct": round(self.active_processing_reduction_pct, 2),
            "baseline_waiting_time_minutes": round(self.baseline_waiting_time_minutes, 2),
            "simulated_waiting_time_minutes": round(self.simulated_waiting_time_minutes, 2),
            "waiting_time_reduction_minutes": round(self.waiting_time_reduction_minutes, 2),
            "waiting_time_reduction_pct": round(self.waiting_time_reduction_pct, 2),
            "baseline_transition_gap_minutes": round(self.baseline_transition_gap_minutes, 2) if self.baseline_transition_gap_minutes is not None else round(self.baseline_waiting_time_minutes, 2),
            "simulated_transition_gap_minutes": round(self.simulated_transition_gap_minutes, 2) if self.simulated_transition_gap_minutes is not None else round(self.simulated_waiting_time_minutes, 2),
            "transition_gap_reduction_minutes": round(self.transition_gap_reduction_minutes, 2) if self.transition_gap_reduction_minutes is not None else round(self.waiting_time_reduction_minutes, 2),
            "transition_gap_reduction_pct": round(self.transition_gap_reduction_pct, 2) if self.transition_gap_reduction_pct is not None else round(self.waiting_time_reduction_pct, 2),
            "simulated_va_minutes": round(self.simulated_va_minutes, 2),
            "simulated_nnva_minutes": round(self.simulated_nnva_minutes, 2),
            "simulated_nva_minutes": round(self.simulated_nva_minutes, 2),
            "simulated_unknown_minutes": round(self.simulated_unknown_minutes, 2),
            "baseline_pce_pct": round(self.baseline_pce_pct, 2) if self.baseline_pce_pct is not None else None,
            "simulated_pce_pct": round(self.simulated_pce_pct, 2) if self.simulated_pce_pct is not None else None,
            "pce_improvement_percentage_points": round(self.pce_improvement_percentage_points, 2) if self.pce_improvement_percentage_points is not None else None,
            "pce_eligible": self.pce_eligible,
            "pce_eligibility_reason": self.pce_eligibility_reason,
            "ladder_steps": self.ladder_steps,
        }


@dataclass
class FutureStateVSM:
    """Unified container for an in-memory simulated Future-State Value Stream Map."""
    scenario_name: str
    calculation_timestamp: str
    baseline_reference_id: str
    product_family: str
    order_filter: Optional[str]
    nodes: List[SimulatedProcessNode]
    transitions: List[SimulatedTransitionEdge]
    timeline: SimulatedTimeline
    remaining_bottlenecks: List[BottleneckFinding]
    input_assumptions: SimulationScenarioInput
    assumptions_and_limitations: List[str]
    metadata: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario_name": self.scenario_name,
            "calculation_timestamp": self.calculation_timestamp,
            "baseline_reference_id": self.baseline_reference_id,
            "product_family": self.product_family,
            "order_filter": self.order_filter,
            "nodes": [n.to_dict() for n in self.nodes],
            "transitions": [t.to_dict() for t in self.transitions],
            "timeline": self.timeline.to_dict(),
            "remaining_bottlenecks": [b.to_dict() for b in self.remaining_bottlenecks],
            "input_assumptions": self.input_assumptions.to_dict(),
            "assumptions_and_limitations": self.assumptions_and_limitations,
            "metadata": self.metadata,
        }


# =============================================================================
# 3. Future-State Simulation Engine
# =============================================================================

class FutureStateSimulator:
    """Deterministic, rule-based simulator modeling Lean manufacturing improvements.

    Guarantees:
    - Never mutates input DataFrame or CurrentStateVSM baseline.
    - Preserves Lean classification safeguards (never auto-converts NVA/UNKNOWN to VA).
    - Preserves 1D interval union scaling on overlapping operations.
    - Accurately tracks bottleneck candidate shifts.
    - Enforces mathematical parity: Future Lead Time = Active Time + Waiting Time (for sequential routes).
    """

    def __init__(self, rule_version: str = "v1.0.0-rules") -> None:
        self.rule_version = rule_version

    def simulate_future_state(
        self,
        current_vsm: CurrentStateVSM,
        assumptions: SimulationScenarioInput,
        events_df: Optional[pd.DataFrame] = None,
    ) -> FutureStateVSM:
        """Execute a deterministic simulation of future-state process improvements.

        Args:
            current_vsm: Valid baseline CurrentStateVSM.
            assumptions: User-configured process and transition improvement parameters.
            events_df: Optional underlying classified manufacturing events DataFrame.
                When provided, allows exact event-level interval union calculations.

        Returns:
            FutureStateVSM: Structured future-state simulation result.
        """
        # Defensive check: strictly do not modify baseline inputs
        if not isinstance(current_vsm, CurrentStateVSM):
            raise TypeError("current_vsm must be a valid CurrentStateVSM instance")

        now_str = datetime.datetime.now(datetime.timezone.utc).isoformat()
        baseline_ref_id = f"{current_vsm.product_family}_{current_vsm.order_filter or 'ALL'}"

        # 1. Process Nodes Simulation
        sim_nodes: List[SimulatedProcessNode] = []
        process_map = {n.activity: n for n in current_vsm.nodes}

        # Index transition assumptions
        trans_map: Dict[Tuple[str, str], float] = {
            (t.from_activity, t.to_activity): t.waiting_time_reduction_pct
            for t in assumptions.transition_improvements
        }

        takt_min = assumptions.takt_parameters.takt_time_minutes if assumptions.takt_parameters else None

        for node in current_vsm.nodes:
            act = node.activity
            opt = assumptions.process_improvements.get(act)

            ct_red = opt.cycle_time_reduction_pct if (opt and opt.is_improved) else 0.0
            st_red = opt.setup_time_reduction_pct if (opt and opt.is_improved) else 0.0

            # Calculate revised durations
            # Cycle time reduction scales active duration
            revised_proc_time = max(0.0, node.mean_processing_time * (1.0 - ct_red / 100.0))

            # Setup time reduction
            baseline_st = node.setup_time_minutes
            revised_st = None
            if baseline_st is not None:
                revised_st = max(0.0, baseline_st * (1.0 - st_red / 100.0))
                # If the activity is explicitly a setup activity, cycle time and setup time reduction align
                if "setup" in act.lower() and st_red > 0.0 and ct_red == 0.0:
                    revised_proc_time = max(0.0, node.mean_processing_time * (1.0 - st_red / 100.0))
                    ct_red = st_red

            # Classification handling: preserve unless explicit evidence rationale provided
            dom_class = node.dominant_classification
            class_changed = False
            if opt and opt.new_classification and opt.new_classification != dom_class:
                # Do NOT automatically convert NVA into VA without explicit rationale
                if dom_class == "NVA" and opt.new_classification == "VA" and not opt.evidence_rationale.strip():
                    logger.warning("Rejected NVA -> VA conversion for '%s': missing evidence rationale.", act)
                else:
                    dom_class = opt.new_classification
                    class_changed = True

            # Proportionally scale value breakdown by cycle time reduction factor
            scale_factor = (1.0 - ct_red / 100.0)
            if class_changed:
                # Re-assign revised total processing time to the new dominant classification
                sim_va = revised_proc_time if dom_class == "VA" else 0.0
                sim_nnva = revised_proc_time if dom_class == "NNVA" else 0.0
                sim_nva = revised_proc_time if dom_class == "NVA" else 0.0
                sim_unk = revised_proc_time if dom_class == "UNKNOWN" else 0.0
            else:
                sim_va = max(0.0, node.va_time_minutes * scale_factor)
                sim_nnva = max(0.0, node.nnva_time_minutes * scale_factor)
                sim_nva = max(0.0, node.nva_time_minutes * scale_factor)
                sim_unk = max(0.0, node.unknown_time_minutes * scale_factor)

            # Takt time comparison
            takt_comp = None
            if takt_min is not None:
                cycle_vs_takt_diff = revised_proc_time - takt_min
                takt_comp = {
                    "takt_time_minutes": round(takt_min, 2),
                    "cycle_time_minutes": round(revised_proc_time, 2),
                    "difference_minutes": round(cycle_vs_takt_diff, 2),
                    "exceeds_takt": cycle_vs_takt_diff > 0.0,
                    "label": "DEMAND_TAKT_COMPARISON",
                }

            sim_basis = {
                "cycle_time": f"SIMULATED ({ct_red:.1f}% reduction applied to baseline {node.mean_processing_time:.2f}m)",
                "setup_time": f"SIMULATED ({st_red:.1f}% reduction applied to baseline {baseline_st:.2f}m)" if baseline_st is not None else "NOT_APPLICABLE",
                "dominant_classification": f"{dom_class} (Modified: {class_changed})",
                "simulation_type": "DETERMINISTIC_MATHEMATICAL_PROJECTION",
            }

            sim_nodes.append(
                SimulatedProcessNode(
                    step_index=node.step_index,
                    activity=act,
                    baseline_processing_time=node.mean_processing_time,
                    simulated_processing_time=revised_proc_time,
                    cycle_time_reduction_pct=ct_red,
                    baseline_setup_time=baseline_st,
                    simulated_setup_time=revised_st,
                    setup_time_reduction_pct=st_red,
                    dominant_classification=dom_class,
                    classification_changed=class_changed,
                    simulated_va_minutes=sim_va,
                    simulated_nnva_minutes=sim_nnva,
                    simulated_nva_minutes=sim_nva,
                    simulated_unknown_minutes=sim_unk,
                    is_bottleneck_candidate=False,
                    bottleneck_reasons=[],
                    takt_time_comparison=takt_comp,
                    measurement_basis=sim_basis,
                )
            )

        # 2. Transition Edges Simulation
        sim_transitions: List[SimulatedTransitionEdge] = []
        for trans in current_vsm.transitions:
            key = (trans.from_activity, trans.to_activity)
            wait_red = trans_map.get(key, 0.0)

            base_wait = trans.mean_waiting_time_minutes
            sim_wait = None
            if base_wait is not None:
                sim_wait = max(0.0, base_wait * (1.0 - wait_red / 100.0))

            sim_transitions.append(
                SimulatedTransitionEdge(
                    from_step_index=trans.from_step_index,
                    from_activity=trans.from_activity,
                    to_step_index=trans.to_step_index,
                    to_activity=trans.to_activity,
                    baseline_waiting_time_minutes=base_wait,
                    simulated_waiting_time_minutes=sim_wait,
                    waiting_reduction_pct=wait_red,
                    inventory_status=trans.inventory_status,
                    order_count=trans.order_count,
                )
            )

        # 3. Future Bottleneck Detection
        sim_bottlenecks, flagged_nodes = self._evaluate_future_bottlenecks(
            sim_nodes,
            sim_transitions,
            takt_time_minutes=takt_min,
        )

        for n in sim_nodes:
            if n.activity in flagged_nodes:
                n.is_bottleneck_candidate = True
                n.bottleneck_reasons = flagged_nodes[n.activity]

        # 4. Future Timeline Calculation
        timeline = self._calculate_simulated_timeline(
            current_vsm=current_vsm,
            sim_nodes=sim_nodes,
            sim_transitions=sim_transitions,
            events_df=events_df,
            assumptions=assumptions,
        )

        assumptions_limitations = [
            "Simulation employs deterministic mathematical linear scaling; does not account for machine breakdown stochasticity.",
            "Process improvements assume 100% adherence to new standard work and ideal operator execution.",
            "Takt-time comparisons represent theoretical demand-pacing boundaries, not confirmed production run guarantees.",
            "Lean classification safeguards strictly prevent automatic conversion of unverified or NVA activities into VA.",
        ]

        metadata = {
            "simulation_model": "DETERMINISTIC_LEAN_PROJECTION_v1",
            "scenario_name": assumptions.scenario_name,
            "processes_simulated": len(sim_nodes),
            "processes_with_improvements": len([n for n in sim_nodes if n.cycle_time_reduction_pct > 0 or n.setup_time_reduction_pct > 0]),
            "transitions_with_improvements": len([t for t in sim_transitions if t.waiting_reduction_pct > 0]),
            "takt_time_applied": takt_min is not None,
            "has_overlapping_operations": current_vsm.timeline.total_active_processing_minutes < sum(n.mean_processing_time for n in current_vsm.nodes) - 0.05,
        }

        return FutureStateVSM(
            scenario_name=assumptions.scenario_name,
            calculation_timestamp=now_str,
            baseline_reference_id=baseline_ref_id,
            product_family=current_vsm.product_family,
            order_filter=current_vsm.order_filter,
            nodes=sim_nodes,
            transitions=sim_transitions,
            timeline=timeline,
            remaining_bottlenecks=sim_bottlenecks,
            input_assumptions=assumptions,
            assumptions_and_limitations=assumptions_limitations,
            metadata=metadata,
        )

    def _evaluate_future_bottlenecks(
        self,
        nodes: List[SimulatedProcessNode],
        transitions: List[SimulatedTransitionEdge],
        takt_time_minutes: Optional[float] = None,
    ) -> Tuple[List[BottleneckFinding], Dict[str, List[str]]]:
        """Detect remaining pacing bottlenecks and takt gaps in the future state."""
        bottlenecks: List[BottleneckFinding] = []
        flagged_nodes: Dict[str, List[str]] = {}

        if not nodes:
            return bottlenecks, flagged_nodes

        durations = [n.simulated_processing_time for n in nodes]
        max_dur = max(durations) if durations else 0.0
        p75 = float(np.percentile(durations, 75.0)) if len(durations) >= 4 else max_dur

        # 1. Primary Pace-maker (longest cycle time)
        for n in nodes:
            if n.simulated_processing_time == max_dur and max_dur > 0.0:
                reason = (
                    f"Activity '{n.activity}' exhibits the longest simulated cycle time "
                    f"({n.simulated_processing_time:.2f}m) in the future-state value stream, "
                    f"maintaining pace-maker status."
                )
                b = BottleneckFinding(
                    activity=n.activity,
                    category="CYCLE_TIME_PACER",
                    metric_name="simulated_processing_time",
                    observed_value=n.simulated_processing_time,
                    comparison_baseline=float(np.mean(durations)),
                    evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                    reason=reason,
                    recommended_investigation="Evaluate additional line-balancing, Kaizen work-element splitting, or SMED.",
                    min_sample_required=1,
                    sample_size_observed=1,
                    interpretation_limitation="Simulated future-state pace-maker based on projected cycle time reductions.",
                    evidence_type="DESCRIPTIVE_PACE_MAKER",
                )
                bottlenecks.append(b)
                flagged_nodes.setdefault(n.activity, []).append("Primary Pace-Maker Candidate")
                break  # Pick single primary

        # 2. Secondary Pace-maker (strictly > 75th percentile and distinct from max)
        for n in nodes:
            if (
                n.simulated_processing_time > p75
                and n.simulated_processing_time < max_dur
                and n.activity not in flagged_nodes
            ):
                b = BottleneckFinding(
                    activity=n.activity,
                    category="CYCLE_TIME_PACER",
                    metric_name="simulated_processing_time",
                    observed_value=n.simulated_processing_time,
                    comparison_baseline=p75,
                    evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                    reason=f"Activity '{n.activity}' duration ({n.simulated_processing_time:.2f}m) exceeds 75th percentile ({p75:.2f}m).",
                    recommended_investigation="Review work content distribution to avoid secondary constraint emergence.",
                    min_sample_required=1,
                    sample_size_observed=1,
                    interpretation_limitation="Simulated future-state secondary pace-maker.",
                    evidence_type="SECONDARY_PACE_MAKER",
                )
                bottlenecks.append(b)
                flagged_nodes.setdefault(n.activity, []).append("Secondary Pace-Maker")

        # 3. Takt Time Demand Gap
        if takt_time_minutes is not None:
            for n in nodes:
                if n.simulated_processing_time > takt_time_minutes:
                    gap = n.simulated_processing_time - takt_time_minutes
                    b = BottleneckFinding(
                        activity=n.activity,
                        category="CAPACITY_CONSTRAINT",
                        metric_name="cycle_vs_takt_gap",
                        observed_value=n.simulated_processing_time,
                        comparison_baseline=takt_time_minutes,
                        evidence_level=BottleneckEvidenceLevel.OBSERVED_CANDIDATE,
                        reason=f"Simulated cycle time ({n.simulated_processing_time:.2f}m) exceeds customer takt time ({takt_time_minutes:.2f}m) by {gap:.2f}m.",
                        recommended_investigation="Perform targeted line balancing or introduce parallel workstation capacity to meet customer takt.",
                        min_sample_required=1,
                        sample_size_observed=1,
                        interpretation_limitation="Theoretical customer demand pacing comparison; not a confirmed physical machine capacity failure.",
                        evidence_type="DEMAND_TAKT_COMPARISON",
                    )
                    bottlenecks.append(b)
                    flagged_nodes.setdefault(n.activity, []).append("Exceeds Customer Takt Time")

        return bottlenecks, flagged_nodes

    def _calculate_simulated_timeline(
        self,
        current_vsm: CurrentStateVSM,
        sim_nodes: List[SimulatedProcessNode],
        sim_transitions: List[SimulatedTransitionEdge],
        events_df: Optional[pd.DataFrame],
        assumptions: SimulationScenarioInput,
    ) -> SimulatedTimeline:
        """Calculate future-state lead time, active processing, queue buffers, and PCE."""
        base_tl = current_vsm.timeline

        base_lead = float(base_tl.total_lead_time_minutes)
        base_active = float(base_tl.total_active_processing_minutes)
        base_wait = float(base_tl.total_waiting_time_minutes)

        # Sum simulated process times
        sim_sum_proc = sum(n.simulated_processing_time for n in sim_nodes)
        base_sum_proc = sum(n.baseline_processing_time for n in sim_nodes)

        # Defensive fallback if baseline order KPIs lacked timestamps
        if base_active == 0.0 and base_sum_proc > 0.0:
            base_active = base_sum_proc
            base_lead = max(base_lead, base_active + base_wait)

        # Check for overlapping parallel activities in baseline
        # In sequential processes: base_active == base_sum_proc
        # In overlapping processes: 0 < base_active < base_sum_proc
        has_overlaps = (0.0 < base_active < (base_sum_proc - 0.05)) and base_sum_proc > 0.0

        if events_df is not None and not events_df.empty and has_overlaps:
            # High-fidelity event-level interval union scaling
            scaled_events_df = self._scale_event_durations(events_df, assumptions)
            try:
                order_kpis = calculate_order_vsm_kpis(scaled_events_df)
                plant_sum = calculate_plant_vsm_summary(order_kpis)
                sim_active = float(plant_sum["mean_active_processing_minutes"]) if pd.notna(plant_sum.get("mean_active_processing_minutes")) else sim_sum_proc
            except Exception as exc:
                logger.warning("Event-level KPI calculation fallback: %s", exc)
                ratio = (base_active / base_sum_proc) if base_sum_proc > 0 else 1.0
                sim_active = sim_sum_proc * ratio
        elif has_overlaps and base_sum_proc > 0.0:
            # Preserve 1D interval union geometric scaling ratio
            overlap_ratio = base_active / base_sum_proc
            sim_active = sim_sum_proc * overlap_ratio
        else:
            # Strictly sequential: Active Processing is exact sum of process durations
            sim_active = sim_sum_proc

        # Future Waiting Time is sum of simulated inter-process buffer times
        sim_wait = sum(t.simulated_waiting_time_minutes or 0.0 for t in sim_transitions)

        # For sequential processes: Lead Time = Active Processing Time + Waiting Time
        if not has_overlaps:
            sim_lead = max(0.0, sim_active + sim_wait)
        else:
            # Overlapping lead time: baseline lead time compressed by reductions
            active_delta = max(0.0, base_active - sim_active)
            wait_delta = max(0.0, base_wait - sim_wait)
            sim_lead = max(sim_active, base_lead - active_delta - wait_delta)

        # Deltas and Percentage Reductions
        lead_red_min = max(0.0, base_lead - sim_lead)
        lead_red_pct = (lead_red_min / base_lead * 100.0) if base_lead > 0 else 0.0

        active_red_min = max(0.0, base_active - sim_active)
        active_red_pct = (active_red_min / base_active * 100.0) if base_active > 0 else 0.0

        wait_red_min = max(0.0, base_wait - sim_wait)
        wait_red_pct = (wait_red_min / base_wait * 100.0) if base_wait > 0 else 0.0

        # Classification totals
        tot_sim_va = sum(n.simulated_va_minutes for n in sim_nodes)
        tot_sim_nnva = sum(n.simulated_nnva_minutes for n in sim_nodes)
        tot_sim_nva = sum(n.simulated_nva_minutes for n in sim_nodes)
        tot_sim_unk = sum(n.simulated_unknown_minutes for n in sim_nodes)

        # Process Cycle Efficiency (PCE) with strict Lean safeguards
        # If baseline had UNKNOWN or was ineligible, future state remains guarded
        is_pce_eligible = base_tl.pce_eligible and (tot_sim_unk == 0.0)
        sim_pce_val: Optional[float] = None
        pce_diff: Optional[float] = None

        if is_pce_eligible and sim_lead > 0.0:
            sim_pce_val = float((tot_sim_va / sim_lead) * 100.0)
            if base_tl.pce_pct is not None:
                pce_diff = float(sim_pce_val - base_tl.pce_pct)
            pce_reason = f"Simulated PCE: {sim_pce_val:.1f}% (strictly verified against 100% known Lean classifications)."
        else:
            pce_reason = (
                "PCE is guarded and unverified: baseline contains UNKNOWN classifications or incomplete order records."
            )

        # Step ladder steps for future-state visualization
        ladder_steps: List[Dict[str, Any]] = []
        for i, n in enumerate(sim_nodes):
            w_val = 0.0
            if i > 0 and i - 1 < len(sim_transitions):
                w_val = sim_transitions[i - 1].simulated_waiting_time_minutes or 0.0
            ladder_steps.append({
                "step_index": n.step_index,
                "activity": n.activity,
                "waiting_time_minutes": round(w_val, 2),
                "processing_time_minutes": round(n.simulated_processing_time, 2),
                "classification": n.dominant_classification,
            })

        return SimulatedTimeline(
            baseline_lead_time_minutes=base_lead,
            simulated_lead_time_minutes=sim_lead,
            lead_time_reduction_minutes=lead_red_min,
            lead_time_reduction_pct=lead_red_pct,
            baseline_active_processing_minutes=base_active,
            simulated_active_processing_minutes=sim_active,
            active_processing_reduction_minutes=active_red_min,
            active_processing_reduction_pct=active_red_pct,
            baseline_waiting_time_minutes=base_wait,
            simulated_waiting_time_minutes=sim_wait,
            waiting_time_reduction_minutes=wait_red_min,
            waiting_time_reduction_pct=wait_red_pct,
            simulated_va_minutes=tot_sim_va,
            simulated_nnva_minutes=tot_sim_nnva,
            simulated_nva_minutes=tot_sim_nva,
            simulated_unknown_minutes=tot_sim_unk,
            baseline_pce_pct=base_tl.pce_pct,
            simulated_pce_pct=sim_pce_val,
            pce_improvement_percentage_points=pce_diff,
            pce_eligible=is_pce_eligible,
            pce_eligibility_reason=pce_reason,
            ladder_steps=ladder_steps,
        )

    def _scale_event_durations(
        self,
        events_df: pd.DataFrame,
        assumptions: SimulationScenarioInput,
    ) -> pd.DataFrame:
        """Create a deep copy of events with scaled durations and adjusted timestamps."""
        df_copy = events_df.copy(deep=True)
        if "duration_minutes" not in df_copy.columns:
            return df_copy

        for act, opt in assumptions.process_improvements.items():
            if not opt.is_improved or opt.cycle_time_reduction_pct <= 0.0:
                continue
            factor = 1.0 - (opt.cycle_time_reduction_pct / 100.0)
            mask = df_copy["activity"] == act
            df_copy.loc[mask, "duration_minutes"] = df_copy.loc[mask, "duration_minutes"] * factor

            if "start_time" in df_copy.columns and "end_time" in df_copy.columns:
                st = pd.to_datetime(df_copy.loc[mask, "start_time"], errors="coerce")
                dur_td = pd.to_timedelta(df_copy.loc[mask, "duration_minutes"], unit="m")
                df_copy.loc[mask, "end_time"] = st + dur_td

        return df_copy


# =============================================================================
# 4. Multi-Scenario Comparison Manager
# =============================================================================

@dataclass
class ScenarioComparisonResult:
    """Side-by-side comparison matrix across Baseline, Scenario A, and Scenario B."""
    scenarios: Dict[str, FutureStateVSM]
    comparison_table: pd.DataFrame
    metric_deltas: Dict[str, Dict[str, float]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario_names": list(self.scenarios.keys()),
            "comparison_table": self.comparison_table.to_dict(orient="records"),
            "metric_deltas": self.metric_deltas,
        }


def compare_scenarios(
    scenarios: List[FutureStateVSM],
) -> ScenarioComparisonResult:
    """Compare multiple simulated scenarios (e.g., Baseline, Scenario A, Scenario B).

    Args:
        scenarios: List of simulated FutureStateVSM instances.

    Returns:
        ScenarioComparisonResult: Structured multi-scenario comparison matrix.
    """
    if not scenarios:
        raise ValueError("At least one scenario must be provided for comparison.")

    scen_dict = {s.scenario_name: s for s in scenarios}

    # Reference baseline (first scenario or one named 'Baseline')
    base_scen = next((s for s in scenarios if "baseline" in s.scenario_name.lower()), scenarios[0])
    base_tl = base_scen.timeline

    records: List[Dict[str, Any]] = []
    deltas: Dict[str, Dict[str, float]] = {}

    for s in scenarios:
        tl = s.timeline
        primary_bottleneck = s.remaining_bottlenecks[0].activity if s.remaining_bottlenecks else "None"
        pce_str = f"{tl.simulated_pce_pct:.1f}%" if tl.simulated_pce_pct is not None else "Guarded (Unverified)"

        records.append({
            "Scenario": s.scenario_name,
            "Lead Time (min)": round(tl.simulated_lead_time_minutes, 2),
            "Lead Time Reduction (%)": round(tl.lead_time_reduction_pct, 1),
            "Active Processing (min)": round(tl.simulated_active_processing_minutes, 2),
            "Waiting Time (min)": round(tl.simulated_waiting_time_minutes, 2),
            "Waiting Reduction (%)": round(tl.waiting_time_reduction_pct, 1),
            "VA Time (min)": round(tl.simulated_va_minutes, 2),
            "NNVA Time (min)": round(tl.simulated_nnva_minutes, 2),
            "NVA Time (min)": round(tl.simulated_nva_minutes, 2),
            "UNKNOWN Time (min)": round(tl.simulated_unknown_minutes, 2),
            "Process Cycle Efficiency": pce_str,
            "Primary Bottleneck": primary_bottleneck,
        })

        deltas[s.scenario_name] = {
            "lead_time_delta_minutes": round(tl.simulated_lead_time_minutes - base_tl.simulated_lead_time_minutes, 2),
            "active_time_delta_minutes": round(tl.simulated_active_processing_minutes - base_tl.simulated_active_processing_minutes, 2),
            "waiting_time_delta_minutes": round(tl.simulated_waiting_time_minutes - base_tl.simulated_waiting_time_minutes, 2),
        }

    comp_df = pd.DataFrame(records)
    return ScenarioComparisonResult(
        scenarios=scen_dict,
        comparison_table=comp_df,
        metric_deltas=deltas,
    )


# =============================================================================
# 5. Future-State HTML Visualization Generator
# =============================================================================

def generate_future_state_vsm_html_diagram(vsm: FutureStateVSM) -> str:
    """Generate an interactive, responsive HTML card layout for a Future-State VSM.

    Features:
    - Clear distinction between baseline observations and simulated metrics.
    - Process boxes showing baseline vs simulated cycle times with % reduction.
    - Transition arrows showing buffer compression.
    - Lead time ladder comparing waiting queues vs active transformation.
    """
    cls_colors = {
        "VA": ("#d4edda", "#155724", "#28a745"),       # Green
        "NNVA": ("#fff3cd", "#856404", "#ffc107"),     # Yellow
        "NVA": ("#f8d7da", "#721c24", "#dc3545"),      # Red
        "UNKNOWN": ("#e2e3e5", "#383d41", "#6c757d"),  # Gray
    }

    cards_html = []
    for i, node in enumerate(vsm.nodes):
        bg, text_color, border_color = cls_colors.get(node.dominant_classification, cls_colors["UNKNOWN"])

        card_border = f"3px solid {border_color}"
        badge_html = ""
        if node.is_bottleneck_candidate:
            card_border = "3px dashed #dc3545"
            reasons_txt = ", ".join(node.bottleneck_reasons)
            badge_html = f"<div style='background: #dc3545; color: white; padding: 2px 6px; font-size: 10px; font-weight: bold; border-radius: 4px; margin-bottom: 6px;'>⚠️ PACER / BOTTLENECK: {reasons_txt}</div>"

        # Cycle time reduction delta tag
        if node.cycle_time_reduction_pct > 0:
            ct_delta_html = f"<span style='color: #28a745; font-weight: bold;'>(-{node.cycle_time_reduction_pct:.1f}%)</span>"
        else:
            ct_delta_html = "<span style='color: #6c757d;'>(0.0%)</span>"

        setup_line = ""
        if node.simulated_setup_time is not None:
            st_delta = f"<span style='color:#28a745;'>(-{node.setup_time_reduction_pct:.1f}%)</span>" if node.setup_time_reduction_pct > 0 else ""
            setup_line = f"<div style='display:flex; justify-content:space-between;'><span>Setup Time:</span><b>{node.simulated_setup_time:.1f}m {st_delta}</b></div>"

        takt_line = ""
        if node.takt_time_comparison:
            tc = node.takt_time_comparison
            t_col = "#dc3545" if tc["exceeds_takt"] else "#28a745"
            t_icon = "⚠️" if tc["exceeds_takt"] else "✅"
            takt_line = f"<div style='display:flex; justify-content:space-between; color:{t_col}; font-weight:bold;'><span>Takt Gap:</span><span>{t_icon} {tc['difference_minutes']:+.1f}m</span></div>"

        card_html = f"""
        <div style="flex: 0 0 220px; border: {card_border}; border-radius: 8px; background: white; box-shadow: 0 2px 6px rgba(0,0,0,0.06); padding: 12px; margin: 4px; font-family: sans-serif; position: relative;">
            {badge_html}
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom: 4px;">
                <span style="font-size: 11px; color: #888; font-weight: 600; text-transform: uppercase;">Step {node.step_index}</span>
                <span style="font-size: 9px; background: #e3f2fd; color: #0d47a1; padding: 2px 4px; border-radius: 3px; font-weight: bold;">SIMULATED</span>
            </div>
            <div style="font-size: 14px; font-weight: bold; color: #111; margin-bottom: 6px; min-height: 38px; line-height: 1.2;">{node.activity}</div>
            
            <div style="background: {bg}; color: {text_color}; padding: 3px 8px; border-radius: 12px; font-size: 11px; font-weight: bold; display: inline-block; margin-bottom: 8px;">
                {node.dominant_classification}
            </div>

            <div style="font-size: 11px; color: #444; border-top: 1px solid #eee; padding-top: 6px; line-height: 1.5;">
                <div style="display:flex; justify-content:space-between;"><span>Baseline CT:</span><span style="text-decoration:line-through; color:#888;">{node.baseline_processing_time:.1f}m</span></div>
                <div style="display:flex; justify-content:space-between;"><span>Simulated CT:</span><b>{node.simulated_processing_time:.1f}m {ct_delta_html}</b></div>
                {setup_line}
                {takt_line}
            </div>
        </div>
        """
        cards_html.append(card_html)

        # Append Transition Arrow & Elapsed Transition Gap
        if i < len(vsm.transitions):
            trans = vsm.transitions[i]
            if trans.simulated_waiting_time_minutes is not None:
                w_delta = f"<br><span style='color:#28a745; font-weight:bold;'>(-{trans.waiting_reduction_pct:.1f}%)</span>" if trans.waiting_reduction_pct > 0 else ""
                wait_text = f"⏳ Elapsed Transition Gap<br><span style='text-decoration:line-through; color:#999; font-size:9px;'>{trans.baseline_waiting_time_minutes or 0.0:.1f}m</span> <b>{trans.simulated_waiting_time_minutes:.1f}m</b>{w_delta}"
            else:
                wait_text = "📦 Transition Gap<br><span style='font-size:9px; color:#888;'>Unmeasured</span>"

            arrow_html = f"""
            <div style="flex: 0 0 100px; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 0 4px; text-align: center;">
                <div style="background: #f8f9fa; border: 1px solid #ddd; border-radius: 6px; padding: 4px 6px; font-size: 10px; color: #333; margin-bottom: 4px; line-height: 1.2;">
                    {wait_text}
                </div>
                <div style="font-size: 20px; color: #007bff; font-weight: bold;">➔</div>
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
                Simulated Transition Gap: <b>{wait_val:.1f}m</b>
            </div>
            <div style="background: {bg}; color: {text_color}; border: 1px solid #ced4da; padding: 4px 8px; text-align: center; font-weight: bold;">
                {step['classification']} Cycle: {proc_val:.1f}m
            </div>
        </div>
        """
        ladder_html.append(ladder_step_html)

    tl = vsm.timeline
    pce_str = f"{tl.simulated_pce_pct:.1f}%" if tl.simulated_pce_pct is not None else "Guarded / Unverified"
    lt_delta_str = f"-{tl.lead_time_reduction_minutes:.1f}m (-{tl.lead_time_reduction_pct:.1f}%)" if tl.lead_time_reduction_minutes > 0 else "0.0m (0.0%)"
    wt_delta_str = f"-{tl.waiting_time_reduction_minutes:.1f}m (-{tl.waiting_time_reduction_pct:.1f}%)" if tl.waiting_time_reduction_minutes > 0 else "0.0m (0.0%)"

    html = f"""
    <div style="border: 2px solid #007bff; border-radius: 10px; padding: 16px; background: #fdfdfe; overflow-x: auto; margin-bottom: 20px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; border-bottom: 2px solid #e9ecef; padding-bottom: 8px;">
            <div style="font-size: 16px; font-weight: bold; color: #004085;">
                🔮 FUTURE STATE — SIMULATED | Scenario: <span style="color:#007bff;">{vsm.scenario_name}</span>
            </div>
            <div style="font-size: 11px; color: #6c757d;">
                <span style="background:#28a745; color:white; padding:2px 6px; border-radius:4px; font-weight:bold; margin-right:8px;">IMPROVEMENT — ESTIMATED</span>
                Operations: <b>{len(vsm.nodes)}</b> | Remaining Bottlenecks: <b style="color:#dc3545;">{len(vsm.remaining_bottlenecks)}</b>
            </div>
        </div>

        <div style="display: flex; align-items: center; padding: 10px 0; overflow-x: auto;">
            <div style="flex: 0 0 70px; text-align: center; font-weight: bold; font-size: 12px; color: #495057; border: 1px solid #ccc; border-radius: 6px; padding: 16px 4px; background: #fff;">
                ENTRY<br>📦
            </div>
            <div style="flex: 0 0 40px; text-align: center; font-size: 18px; color: #007bff;">➔</div>
            {''.join(cards_html)}
            <div style="flex: 0 0 40px; text-align: center; font-size: 18px; color: #007bff;">➔</div>
            <div style="flex: 0 0 80px; text-align: center; font-weight: bold; font-size: 12px; color: #155724; border: 1px solid #28a745; border-radius: 6px; padding: 16px 4px; background: #d4edda;">
                DISPATCH<br>🚚
            </div>
        </div>

        <div style="margin-top: 16px; border-top: 2px solid #e9ecef; padding-top: 12px;">
            <div style="font-size: 13px; font-weight: bold; color: #343a40; margin-bottom: 6px;">
                ⏱️ Simulated VSM Lead Time Ladder
            </div>
            <div style="display: flex; overflow-x: auto; padding-bottom: 6px;">
                {''.join(ladder_html)}
            </div>

            <div style="display: flex; justify-content: space-around; background: #f0f7ff; border: 1px solid #b8daff; border-radius: 8px; padding: 10px; margin-top: 8px; font-size: 12px; color: #004085;">
                <div>Simulated Lead Time: <b>{tl.simulated_lead_time_minutes:.1f}m</b> <span style="color:#28a745;">[{lt_delta_str}]</span></div>
                <div>Active Processing: <b>{tl.simulated_active_processing_minutes:.1f}m</b></div>
                <div>Simulated Elapsed Transition Gap: <b>{tl.simulated_waiting_time_minutes:.1f}m</b> <span style="color:#28a745;">[{wt_delta_str}]</span></div>
                <div>Simulated PCE: <b>{pce_str}</b></div>
            </div>
        </div>
    </div>
    """
    return html
