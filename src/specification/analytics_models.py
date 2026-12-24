"""Pydantic data models for the Process Specification Analytics Engine.

Follows SE-AI-VSM Phase 0.4 and Phase 0.5 specification analytics contracts:
- Strict Pydantic models (frozen, extra='forbid').
- Metric completeness and zero-fabrication tracking via MetricStatus.
- Specification VAR (Value-Added Ratio) distinct from empirical PCE.
- Bounded dual-metric VAR representation for unconfirmed UNKNOWN classifications.
- Route-specific and process-wide analytical structures.
"""

from __future__ import annotations
from typing import Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field

from src.specification.enums import MetricStatus, TimeScaleUnit


class DurationMetric(BaseModel):
    """A strongly typed numerical metric with measurement unit, completeness status, and diagnostics.
    
    Zero-fabrication policy: if inputs were missing, value_seconds is None and status is INCOMPLETE
    or UNAVAILABLE with itemized missing_node_ids or missing_edge_ids.
    """
    model_config = ConfigDict(frozen=True, extra="forbid")

    value_seconds: Optional[float] = None
    display_value: Optional[float] = None
    unit: TimeScaleUnit = TimeScaleUnit.SECONDS
    status: MetricStatus = MetricStatus.COMPLETE
    missing_node_ids: List[str] = Field(default_factory=list)
    missing_edge_ids: List[str] = Field(default_factory=list)
    diagnostic_message: Optional[str] = None


class SpecificationVAR(BaseModel):
    """Specification Value-Added Ratio with dual-metric bounds for unconfirmed classifications.
    
    Verified VAR: Numerator contains strictly confirmed VA operations.
    Upper-Bound VAR: Numerator contains confirmed VA + unconfirmed UNKNOWN operations.
    """
    model_config = ConfigDict(frozen=True, extra="forbid")

    verified_var_pct: Optional[float] = None
    upper_bound_var_pct: Optional[float] = None
    status: MetricStatus = MetricStatus.COMPLETE
    has_unknown_classifications: bool = False
    diagnostic_message: Optional[str] = None


class ReworkScenario(BaseModel):
    """Deterministic k-iteration scenario for a feedback rework loop."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    iteration_count: int
    additional_rework_duration: DurationMetric
    total_route_duration: DurationMetric


class ReworkLoopAnalytics(BaseModel):
    """Analytical evaluation of a validated feedback rework loop."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback_edge_id: str
    source_node_id: str
    target_node_id: str
    loop_cycle_time: DurationMetric
    defect_probability: Optional[float] = None
    expected_additional_duration: Optional[DurationMetric] = None
    deterministic_scenarios: List[ReworkScenario] = Field(default_factory=list)


class RouteAnalytics(BaseModel):
    """Analytical evaluation of an individual end-to-end path through the process graph."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    route_id: str
    node_sequence: List[str]
    edge_sequence: List[str]
    path_probability: Optional[float] = None

    # Timing breakdowns
    operation_work_content: DurationMetric
    setup_duration: DurationMetric
    waiting_duration: DurationMetric
    total_lead_time: DurationMetric

    # Value classification breakdowns
    va_duration: DurationMetric
    nnva_duration: DurationMetric
    nva_duration: DurationMetric
    unknown_duration: DurationMetric

    # Specification VAR
    specification_var: SpecificationVAR

    # Feedback rework loops encountered on route
    rework_loops: List[ReworkLoopAnalytics] = Field(default_factory=list)


class ParallelBlockAnalytics(BaseModel):
    """Critical path and total work content metrics for an SESE parallel region.
    
    Maintains strict separation between:
    - critical_duration: Elapsed critical path duration (max branch elapsed time).
    - critical_work_content: Operational work content on the critical branch.
    - critical_va_duration: Confirmed Value-Added work on the critical branch.
    - total_work_content: Aggregate work content summed across all concurrent branches.
    """
    model_config = ConfigDict(frozen=True, extra="forbid")

    fork_node_id: str
    join_node_id: str
    branch_count: int
    critical_branch_id: str
    critical_duration: DurationMetric
    total_work_content: DurationMetric
    branch_durations: Dict[str, DurationMetric] = Field(default_factory=dict)
    critical_work_content: Optional[DurationMetric] = None
    critical_va_duration: Optional[DurationMetric] = None
    critical_nnva_duration: Optional[DurationMetric] = None
    critical_nva_duration: Optional[DurationMetric] = None
    critical_unknown_duration: Optional[DurationMetric] = None
    total_va_work_content: Optional[DurationMetric] = None
    critical_path_var: Optional[SpecificationVAR] = None
    work_content_var: Optional[SpecificationVAR] = None


class ProcessGraphAnalytics(BaseModel):
    """Complete analytical evaluation report for a canonical ProcessGraph."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    graph_id: str
    is_valid: bool
    is_analytically_eligible: bool

    # Process-wide declared labor/machine work content
    all_branch_declared_work: DurationMetric
    all_branch_va_work: DurationMetric
    all_branch_nnva_work: DurationMetric
    all_branch_nva_work: DurationMetric
    all_branch_unknown_work: DurationMetric
    all_branch_work_var: SpecificationVAR

    # Longest nominal operation (MAX_NOMINAL_DURATION_OPERATION)
    max_nominal_duration_node_id: Optional[str] = None
    max_nominal_duration: DurationMetric

    # Routes
    routes: List[RouteAnalytics] = Field(default_factory=list)
    longest_route_id: Optional[str] = None
    longest_route_lead_time: Optional[DurationMetric] = None

    # Probabilistic and bounded summary
    expected_lead_time: Optional[DurationMetric] = None
    expected_specification_var: Optional[SpecificationVAR] = None
    min_lead_time_bound: Optional[DurationMetric] = None
    max_lead_time_bound: Optional[DurationMetric] = None

    # SESE parallel blocks
    parallel_blocks: List[ParallelBlockAnalytics] = Field(default_factory=list)

    # XOR alternative paths indicator
    has_xor_alternative_paths: bool = False

    # Diagnostics
    validation_issues: List[str] = Field(default_factory=list)
