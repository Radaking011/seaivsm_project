"""Comprehensive unit tests for the Process Specification Analytics Engine.

Validates all Phase 0.4 and Phase 0.5 specification analytics methodology:
1. Canonical Example 1: Sequential Flow (exact match: LT=30m, VAR=33.3333%).
2. Canonical Example 2: XOR Decision Branching (exact match: E[LT]=33m, E[VAR]=59.3939%, interval [29m, 49m]).
3. Canonical Example 3: Parallel Fork-Join (exact match: Crit=15m, Path LT=33m, Total Work=47m, VAR=100%).
4. Missing cycle time produces MetricStatus.INCOMPLETE with itemized missing_node_ids (zero fabrication).
5. Unconfirmed UNKNOWN classifications produce bounded dual-metric Specification VAR (verified <= upper).
6. XOR gateway without edge probabilities produces MetricStatus.UNAVAILABLE for expected values and provides interval bounds.
7. Feedback rework loops evaluate deterministic scenarios (k=0, 1, 2) and geometric series convergence.
8. Recursive nested SESE parallel regions critical path and work content.
9. Setup time allocation basis handling (PER_UNIT vs PER_BATCH / UNKNOWN).
10. Queue dwell time and inter-operation buffers contribute to waiting duration.
11. Deterministic tie-breaking for MAX_NOMINAL_DURATION_OPERATION.
12. Structurally invalid ProcessGraph input handling and metric unavailability.
13. Hash seed determinism and multi-unit conversions (seconds, minutes, hours).
"""

from datetime import datetime, timezone
import json
import pytest

from src.specification import (
    BufferEpistemicState,
    ClassificationCategory,
    ContainerFormat,
    DurationMetric,
    InformationType,
    InputRepresentation,
    MetricStatus,
    NodeType,
    NominalDuration,
    NominalTiming,
    ParallelBlockAnalytics,
    ProcessEdge,
    ProcessGraph,
    ProcessGraphAnalytics,
    ProcessNode,
    ProcessingRoute,
    ReworkLoopAnalytics,
    ReworkScenario,
    RouteAnalytics,
    SetupAllocationBasis,
    SpecificationAnalyticsEngine,
    SpecificationVAR,
    TimeScaleUnit,
    resolve_effective_buffer_state,
)
from src.specification.ingestion import (
    CanonicalProcessGraphBridge,
    CsvProcessAdapter,
    IngestionSeverity,
)
from src.specification.provenance import FieldProvenance, GraphProvenance

SAMPLE_SHA256 = "c" * 64


def make_provenance() -> GraphProvenance:
    return GraphProvenance(
        source_file_name="analytics_test_spec.bpmn",
        file_sha256=SAMPLE_SHA256,
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        information_type=InformationType.PROCESS_SPECIFICATION,
        processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
        ingested_at_utc=datetime.now(timezone.utc),
        extractor_engine_version="1.0.0",
    )


def make_duration(val: float, unit: TimeScaleUnit = TimeScaleUnit.MINUTES) -> NominalDuration:
    return NominalDuration(declared_value=val, declared_unit=unit)


def make_classification(cat: ClassificationCategory) -> FieldProvenance[ClassificationCategory]:
    return FieldProvenance[ClassificationCategory](normalized_value=cat)


# =============================================================================
# Benchmark 1: Canonical Example 1 — Sequential Flow (Phase 0.4 Section 5.2)
# =============================================================================
def test_canonical_example_1_sequential_flow():
    """Validates Phase 0.4 Section 5.2 Example 1:
    [Start] -> [Op 10: Mill (10m, VA)] -> [Op 20: Deburr (3m, NNVA)]
            -> (Buffer 15m) -> [Op 30: Wash (2m, NVA)] -> [End]
    
    Exact expected metrics:
    - Lead Time = 10 + 3 + 15 + 2 = 30 min
    - Operational Work Content = 10 + 3 + 2 = 15 min
    - Waiting Duration = 15 min
    - VA Work = 10 min, NNVA Work = 3 min, NVA Work = 2 min
    - Specification VAR = 10 / 30 = 33.3333%
    - All-branch Total Work Content = 15 min
    - All-branch Work VAR = 10 / 15 = 66.6667%
    - Longest nominal operation = Op 10 (10 min)
    - Expected Lead Time = 30.0 min, Expected VAR = 33.3333%
    """
    graph = ProcessGraph(graph_id="ex1", name="Example 1 Sequential", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_10",
            node_type=NodeType.OPERATION,
            name="Mill",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_20",
            node_type=NodeType.OPERATION,
            name="Deburr",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(3.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_30",
            node_type=NodeType.OPERATION,
            name="Wash",
            classification=make_classification(ClassificationCategory.NVA),
            timing=NominalTiming(cycle_time=make_duration(2.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_10"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_10", target_node_id="op_20"))
    # Edge with 15-minute inter-operation buffer
    graph.add_edge(
        ProcessEdge(
            edge_id="e3",
            source_node_id="op_20",
            target_node_id="op_30",
            buffer_time=make_duration(15.0),
        )
    )
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_30", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    assert report.is_analytically_eligible is True

    # 1. Process-wide declared work content
    assert report.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert report.all_branch_declared_work.display_value == 15.0
    assert report.all_branch_va_work.display_value == 10.0
    assert report.all_branch_nnva_work.display_value == 3.0
    assert report.all_branch_nva_work.display_value == 2.0
    assert report.all_branch_unknown_work.display_value == 0.0
    assert report.all_branch_work_var.verified_var_pct == pytest.approx(66.6667, rel=1e-4)

    # 2. Longest nominal duration operation
    assert report.max_nominal_duration_node_id == "op_10"
    assert report.max_nominal_duration.display_value == 10.0

    # 3. Routes
    assert len(report.routes) == 1
    r = report.routes[0]
    assert r.total_lead_time.display_value == 30.0
    assert r.operation_work_content.display_value == 15.0
    assert r.waiting_duration.display_value == 15.0
    assert r.va_duration.display_value == 10.0
    assert r.nnva_duration.display_value == 3.0
    assert r.nva_duration.display_value == 2.0
    assert r.specification_var.verified_var_pct == pytest.approx(33.3333, rel=1e-4)
    assert r.path_probability == 1.0

    # 4. Probabilistic expected values & bounds
    assert report.expected_lead_time.display_value == 30.0
    assert report.expected_specification_var.verified_var_pct == pytest.approx(33.3333, rel=1e-4)
    assert report.min_lead_time_bound.display_value == 30.0
    assert report.max_lead_time_bound.display_value == 30.0


# =============================================================================
# Benchmark 2: Canonical Example 2 — XOR Decision Branching (Phase 0.4 Section 5.2)
# =============================================================================
def test_canonical_example_2_xor_branching():
    """Validates Phase 0.4 Section 5.2 Example 2:
    [Start] -> [Op 10: 5m, VA] -> XOR Split:
      Route A (p=0.8): -> [Op 20A: 12m, VA] -> (Buf 8m) -> [Op 30: 4m, NNVA] -> [End]
      Route B (p=0.2): -> [Op 20B: 25m, VA] -> (Buf 15m) -> [Op 30: 4m, NNVA] -> [End]
      
    Exact expected metrics:
    - Route A: LT = 5 + 12 + 8 + 4 = 29 min, VA = 17 min, VAR = 17/29 = 58.6207%
    - Route B: LT = 5 + 25 + 15 + 4 = 49 min, VA = 30 min, VAR = 30/49 = 61.2245%
    - Expected Lead Time = 0.8*(29) + 0.2*(49) = 23.2 + 9.8 = 33.0 min
    - Expected VA = 0.8*(17) + 0.2*(30) = 13.6 + 6.0 = 19.6 min
    - Expected VAR = 19.6 / 33.0 = 59.3939%
    - Lead time bounds = [29.0, 49.0] min
    - All-branch declared work content = 5 + 12 + 25 + 4 = 46 min
    - Max nominal operation = Op 20B (25 min)
    """
    graph = ProcessGraph(graph_id="ex2", name="Example 2 XOR", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_10",
            node_type=NodeType.OPERATION,
            name="Prep",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="xor_split", node_type=NodeType.DECISION_GATEWAY_XOR, name="Select Route"))
    graph.add_node(
        ProcessNode(
            node_id="op_20a",
            node_type=NodeType.OPERATION,
            name="Std Coat",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(12.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_20b",
            node_type=NodeType.OPERATION,
            name="Heavy Coat",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(25.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_30",
            node_type=NodeType.OPERATION,
            name="Inspection",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(4.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_10"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_10", target_node_id="xor_split"))

    # Route A branch (p=0.8)
    graph.add_edge(
        ProcessEdge(
            edge_id="e_a1",
            source_node_id="xor_split",
            target_node_id="op_20a",
            route_selection_probability=FieldProvenance[float](normalized_value=0.8),
        )
    )
    graph.add_edge(
        ProcessEdge(
            edge_id="e_a2",
            source_node_id="op_20a",
            target_node_id="op_30",
            buffer_time=make_duration(8.0),
        )
    )

    # Route B branch (p=0.2)
    graph.add_edge(
        ProcessEdge(
            edge_id="e_b1",
            source_node_id="xor_split",
            target_node_id="op_20b",
            route_selection_probability=FieldProvenance[float](normalized_value=0.2),
        )
    )
    graph.add_edge(
        ProcessEdge(
            edge_id="e_b2",
            source_node_id="op_20b",
            target_node_id="op_30",
            buffer_time=make_duration(15.0),
        )
    )

    graph.add_edge(ProcessEdge(edge_id="e_end", source_node_id="op_30", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    assert report.is_analytically_eligible is True

    # Process-wide declared work content = 5 + 12 + 25 + 4 = 46 min
    assert report.all_branch_declared_work.display_value == 46.0

    # Max nominal duration node = op_20b (25m)
    assert report.max_nominal_duration_node_id == "op_20b"
    assert report.max_nominal_duration.display_value == 25.0

    # Routes: two routes
    assert len(report.routes) == 2
    ra = next(r for r in report.routes if "op_20a" in r.node_sequence)
    rb = next(r for r in report.routes if "op_20b" in r.node_sequence)

    # Route A checks
    assert ra.path_probability == 0.8
    assert ra.total_lead_time.display_value == 29.0
    assert ra.operation_work_content.display_value == 21.0
    assert ra.waiting_duration.display_value == 8.0
    assert ra.va_duration.display_value == 17.0
    assert ra.specification_var.verified_var_pct == pytest.approx(58.6207, rel=1e-4)

    # Route B checks
    assert rb.path_probability == 0.2
    assert rb.total_lead_time.display_value == 49.0
    assert rb.operation_work_content.display_value == 34.0
    assert rb.waiting_duration.display_value == 15.0
    assert rb.va_duration.display_value == 30.0
    assert rb.specification_var.verified_var_pct == pytest.approx(61.2245, rel=1e-4)

    # Longest route
    assert report.longest_route_id == rb.route_id
    assert report.longest_route_lead_time.display_value == 49.0

    # Probabilistic expected metrics
    assert report.expected_lead_time.display_value == pytest.approx(33.0, rel=1e-4)
    assert report.expected_specification_var.verified_var_pct == pytest.approx(59.3939, rel=1e-4)

    # Interval bounds
    assert report.min_lead_time_bound.display_value == 29.0
    assert report.max_lead_time_bound.display_value == 49.0


# =============================================================================
# Benchmark 3: Canonical Example 3 — Parallel Fork-Join (Phase 0.4 Section 5.2)
# =============================================================================
def test_canonical_example_3_parallel_fork_join():
    """Validates Phase 0.4 Section 5.2 Example 3:
    [Start] -> [Op 10: 8m, VA] -> Fork ->
      Branch 1: [Sub A: 14m, VA]
      Branch 2: [Sub B1: 6m, VA] -> [Sub B2: 9m, VA]
    -> Join -> [Op 30: 10m, VA] -> [End]
    
    Exact expected metrics:
    - Branch 1 duration = 14 min
    - Branch 2 duration = 6 + 9 = 15 min
    - Parallel block critical duration = max(14, 15) = 15 min
    - Critical branch = Sub B1 (15m)
    - Total work content inside parallel block = 14 + 6 + 9 = 29 min
    - Total Critical Path Route Lead Time = 8 + 15 + 10 = 33 min
    - All-branch declared work content = 8 + 14 + 6 + 9 + 10 = 47 min
    - Specification VAR = 100.00%
    """
    graph = ProcessGraph(graph_id="ex3", name="Example 3 Parallel", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_10",
            node_type=NodeType.OPERATION,
            name="Blank",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(
        ProcessNode(
            node_id="sub_a",
            node_type=NodeType.OPERATION,
            name="Sub A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(14.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="sub_b1",
            node_type=NodeType.OPERATION,
            name="Sub B1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(6.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="sub_b2",
            node_type=NodeType.OPERATION,
            name="Sub B2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(9.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(
        ProcessNode(
            node_id="op_30",
            node_type=NodeType.OPERATION,
            name="Final Assembly",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_10"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_10", target_node_id="fork"))

    # Branch 1: fork -> sub_a -> join
    graph.add_edge(ProcessEdge(edge_id="e_f1", source_node_id="fork", target_node_id="sub_a"))
    graph.add_edge(ProcessEdge(edge_id="e_j1", source_node_id="sub_a", target_node_id="join"))

    # Branch 2: fork -> sub_b1 -> sub_b2 -> join
    graph.add_edge(ProcessEdge(edge_id="e_f2", source_node_id="fork", target_node_id="sub_b1"))
    graph.add_edge(ProcessEdge(edge_id="e_b12", source_node_id="sub_b1", target_node_id="sub_b2"))
    graph.add_edge(ProcessEdge(edge_id="e_j2", source_node_id="sub_b2", target_node_id="join"))

    graph.add_edge(ProcessEdge(edge_id="e_join_op", source_node_id="join", target_node_id="op_30"))
    graph.add_edge(ProcessEdge(edge_id="e_end", source_node_id="op_30", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    assert report.is_analytically_eligible is True

    # 1. All-branch declared work content = 8 + 14 + 6 + 9 + 10 = 47 min
    assert report.all_branch_declared_work.display_value == 47.0
    assert report.all_branch_va_work.display_value == 47.0
    assert report.all_branch_work_var.verified_var_pct == 100.0

    # 2. Parallel block critical duration = max(14, 15) = 15 min
    assert len(report.parallel_blocks) == 1
    pb = report.parallel_blocks[0]
    assert pb.fork_node_id == "fork"
    assert pb.join_node_id == "join"
    assert pb.branch_count == 2
    assert pb.critical_branch_id == "sub_b1"
    assert pb.critical_duration.display_value == 15.0
    assert pb.total_work_content.display_value == 29.0  # 14 + 6 + 9

    # 3. Synchronized Critical Path Route
    assert len(report.routes) == 1
    r = report.routes[0]
    assert r.total_lead_time.display_value == 33.0  # 8 + 15 + 10
    assert r.operation_work_content.display_value == 33.0
    assert r.waiting_duration.display_value == 0.0
    assert r.specification_var.verified_var_pct == 100.0

    # 4. Longest nominal duration operation
    assert report.max_nominal_duration_node_id == "sub_a"
    assert report.max_nominal_duration.display_value == 14.0


# =============================================================================
# Test 4: Missing Cycle Time & Zero Fabrication Policy
# =============================================================================
def test_zero_fabrication_missing_cycle_time():
    """Confirms that missing cycle times produce MetricStatus.INCOMPLETE with itemized
    missing_node_ids, strictly forbidding fabrication of missing data."""
    graph = ProcessGraph(graph_id="missing_ct", name="Missing Cycle Time", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    # Op 2 is missing cycle_time
    graph.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(),  # cycle_time is None
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    # All-branch work must be INCOMPLETE
    assert report.all_branch_declared_work.status == MetricStatus.INCOMPLETE
    assert report.all_branch_declared_work.value_seconds is None
    assert report.all_branch_declared_work.display_value is None
    assert report.all_branch_declared_work.missing_node_ids == ["op_2"]
    assert report.all_branch_work_var.status == MetricStatus.INCOMPLETE

    # Route lead time must be INCOMPLETE
    r = report.routes[0]
    assert r.total_lead_time.status == MetricStatus.INCOMPLETE
    assert r.total_lead_time.value_seconds is None
    assert r.total_lead_time.missing_node_ids == ["op_2"]
    assert r.specification_var.status == MetricStatus.INCOMPLETE


# =============================================================================
# Test 5: Bounded Dual-Metric Specification VAR for UNKNOWN Classifications
# =============================================================================
def test_dual_metric_var_for_unknown_classification():
    """Validates the dual-metric Specification VAR formula:
    Verified VAR = VA / LT
    Upper-Bound VAR = (VA + UNKNOWN) / LT
    """
    graph = ProcessGraph(graph_id="dual_var", name="Dual VAR Spec", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_va",
            node_type=NodeType.OPERATION,
            name="Confirmed VA",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_unk",
            node_type=NodeType.OPERATION,
            name="Unconfirmed Classification",
            classification=make_classification(ClassificationCategory.UNKNOWN),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_nva",
            node_type=NodeType.OPERATION,
            name="Confirmed NVA",
            classification=make_classification(ClassificationCategory.NVA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_va"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_va", target_node_id="op_unk"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_unk", target_node_id="op_nva"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_nva", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert r.total_lead_time.display_value == 30.0
    assert r.va_duration.display_value == 10.0
    assert r.unknown_duration.display_value == 10.0
    assert r.nva_duration.display_value == 10.0

    # Dual-metric bounds:
    # Verified: 10 / 30 = 33.3333%
    # Upper bound: (10 + 10) / 30 = 66.6667%
    assert r.specification_var.verified_var_pct == pytest.approx(33.3333, rel=1e-4)
    assert r.specification_var.upper_bound_var_pct == pytest.approx(66.6667, rel=1e-4)
    assert r.specification_var.has_unknown_classifications is True


# =============================================================================
# Test 6: XOR Decision Gateway with Unstated Probabilities
# =============================================================================
def test_xor_unstated_probabilities_zero_fabrication():
    """Confirms that if XOR outgoing edges lack probabilities, the engine does NOT
    fabricate equal weights; it marks expected metrics as UNAVAILABLE while
    accurately computing scenario interval bounds [min_LT, max_LT]."""
    graph = ProcessGraph(graph_id="xor_no_prob", name="XOR Unstated Prob", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="xor_split", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR"))
    graph.add_node(
        ProcessNode(
            node_id="op_fast",
            node_type=NodeType.OPERATION,
            name="Fast Path",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_slow",
            node_type=NodeType.OPERATION,
            name="Slow Path",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(40.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor_split"))
    # Neither edge specifies route_selection_probability
    graph.add_edge(ProcessEdge(edge_id="e_fast", source_node_id="xor_split", target_node_id="op_fast"))
    graph.add_edge(ProcessEdge(edge_id="e_slow", source_node_id="xor_split", target_node_id="op_slow"))
    graph.add_edge(ProcessEdge(edge_id="e_ef", source_node_id="op_fast", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e_es", source_node_id="op_slow", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert len(report.routes) == 2
    # Expected metrics must be UNAVAILABLE due to zero-fabrication policy
    assert report.expected_lead_time.status == MetricStatus.UNAVAILABLE
    assert report.expected_specification_var.status == MetricStatus.UNAVAILABLE

    # Scenario bounds remain valid and exact: [10m, 40m]
    assert report.min_lead_time_bound.display_value == 10.0
    assert report.max_lead_time_bound.display_value == 40.0


# =============================================================================
# Test 7: Feedback Rework Loops (Deterministic & Geometric Expansion)
# =============================================================================
def test_feedback_rework_loop_analytics():
    """Validates feedback rework loop evaluation:
    - Loop cycle time calculation
    - Deterministic k-iteration scenarios (k=0, 1, 2)
    - Geometric series expected additional duration = (p / (1 - p)) * loop_time
    """
    graph = ProcessGraph(graph_id="rework_loop", name="Feedback Rework Spec", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2 Re-work Target",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_3",
            node_type=NodeType.QUALITY_INSPECTION,
            name="Op 3 Quality Inspection",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(15.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="op_3"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_3", target_node_id="end"))

    # Marked feedback edge with 20% rework probability (p = 0.20)
    graph.add_edge(
        ProcessEdge(
            edge_id="e_feedback",
            source_node_id="op_3",
            target_node_id="op_2",
            is_feedback_loop=True,
            process_failure_probability=FieldProvenance[float](normalized_value=0.20),
        )
    )

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert len(r.rework_loops) == 1
    rl = r.rework_loops[0]
    assert rl.feedback_edge_id == "e_feedback"
    assert rl.source_node_id == "op_3"
    assert rl.target_node_id == "op_2"

    # Loop consists of op_2 (5m) + op_3 (15m) = 20 min
    assert rl.loop_cycle_time.display_value == 20.0

    # Deterministic scenarios k in {0, 1, 2}
    scenarios = rl.deterministic_scenarios
    assert len(scenarios) == 3
    # k=0: nominal lead time = 10 + 5 + 15 = 30 min, additional = 0
    assert scenarios[0].iteration_count == 0
    assert scenarios[0].additional_rework_duration.display_value == 0.0
    assert scenarios[0].total_route_duration.display_value == 30.0
    # k=1: additional = 20m, total = 50m
    assert scenarios[1].iteration_count == 1
    assert scenarios[1].additional_rework_duration.display_value == 20.0
    assert scenarios[1].total_route_duration.display_value == 50.0
    # k=2: additional = 40m, total = 70m
    assert scenarios[2].iteration_count == 2
    assert scenarios[2].additional_rework_duration.display_value == 40.0
    assert scenarios[2].total_route_duration.display_value == 70.0

    # Geometric series expected additional duration: (0.2 / 0.8) * 20m = 0.25 * 20m = 5.0m
    assert rl.expected_additional_duration.display_value == pytest.approx(5.0, rel=1e-4)


# =============================================================================
# Test 8: Nested SESE Parallel Regions
# =============================================================================
def test_nested_sese_parallel_regions():
    """Validates recursive nested SESE parallel block evaluation:
    Outer Fork -> Branch 1: Op Outer (20m)
               -> Branch 2: Inner Fork -> [Inner A: 5m, Inner B: 12m] -> Inner Join
    -> Outer Join.
    
    Inner block critical duration = max(5, 12) = 12m.
    Outer Branch 2 duration = 12m.
    Outer critical duration = max(20, 12) = 20m.
    Total work content = 20 + 5 + 12 = 37m.
    """
    graph = ProcessGraph(graph_id="nested_sese", name="Nested SESE Parallel", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="f_out", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Outer"))
    graph.add_node(
        ProcessNode(
            node_id="op_out",
            node_type=NodeType.OPERATION,
            name="Outer Branch",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(20.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="f_in", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Inner"))
    graph.add_node(
        ProcessNode(
            node_id="in_a",
            node_type=NodeType.OPERATION,
            name="Inner A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="in_b",
            node_type=NodeType.OPERATION,
            name="Inner B",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(12.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="j_in", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Inner"))
    graph.add_node(ProcessNode(node_id="j_out", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Outer"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="f_out"))

    # Outer branch 1: f_out -> op_out -> j_out
    graph.add_edge(ProcessEdge(edge_id="e_o1", source_node_id="f_out", target_node_id="op_out"))
    graph.add_edge(ProcessEdge(edge_id="e_o2", source_node_id="op_out", target_node_id="j_out"))

    # Outer branch 2: f_out -> f_in -> (in_a, in_b) -> j_in -> j_out
    graph.add_edge(ProcessEdge(edge_id="e_oi", source_node_id="f_out", target_node_id="f_in"))
    graph.add_edge(ProcessEdge(edge_id="e_ia", source_node_id="f_in", target_node_id="in_a"))
    graph.add_edge(ProcessEdge(edge_id="e_ib", source_node_id="f_in", target_node_id="in_b"))
    graph.add_edge(ProcessEdge(edge_id="e_ja", source_node_id="in_a", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e_jb", source_node_id="in_b", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e_ij_out", source_node_id="j_in", target_node_id="j_out"))

    graph.add_edge(ProcessEdge(edge_id="e_end", source_node_id="j_out", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    # Two parallel blocks: inner (f_in -> j_in) and outer (f_out -> j_out)
    assert len(report.parallel_blocks) == 2

    inner_pb = next(pb for pb in report.parallel_blocks if pb.fork_node_id == "f_in")
    assert inner_pb.critical_duration.display_value == 12.0
    assert inner_pb.total_work_content.display_value == 17.0

    outer_pb = next(pb for pb in report.parallel_blocks if pb.fork_node_id == "f_out")
    assert outer_pb.critical_duration.display_value == 20.0
    assert outer_pb.total_work_content.display_value == 37.0  # 20 + 17


# =============================================================================
# Test 9: Setup Allocation Basis Handling (PER_UNIT vs PER_BATCH / UNKNOWN)
# =============================================================================
def test_setup_time_per_unit_allocation():
    """Validates that PER_UNIT setup time is added to route setup duration and lead time."""
    graph = ProcessGraph(graph_id="setup_unit", name="Setup Allocation", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_setup",
            node_type=NodeType.OPERATION,
            name="Op With Setup",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                setup_time=make_duration(5.0),
                setup_allocation_basis=SetupAllocationBasis.PER_UNIT,
            ),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_setup"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_setup", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert r.operation_work_content.display_value == 10.0
    assert r.setup_duration.display_value == 5.0
    assert r.total_lead_time.display_value == 15.0  # 10 + 5
    assert r.specification_var.verified_var_pct == pytest.approx(66.6667, rel=1e-4)  # 10 / 15


# =============================================================================
# Test 10: Queue Dwell Time and Buffer Time
# =============================================================================
def test_queue_and_buffer_waiting_time():
    """Validates that operation queue_time and edge buffer_time contribute to waiting duration."""
    graph = ProcessGraph(graph_id="wait_dwell", name="Waiting Time Spec", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_queue",
            node_type=NodeType.OPERATION,
            name="Op In Queue",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                queue_time=make_duration(4.0),
            ),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(
        ProcessEdge(
            edge_id="e1",
            source_node_id="start",
            target_node_id="op_queue",
            buffer_time=make_duration(6.0),
        )
    )
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_queue", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert r.operation_work_content.display_value == 10.0
    assert r.waiting_duration.display_value == 10.0  # 4m queue + 6m buffer
    assert r.total_lead_time.display_value == 20.0  # 10 + 10
    assert r.specification_var.verified_var_pct == 50.0  # 10 / 20


# =============================================================================
# Test 11: Max Nominal Duration Operation Deterministic Tie-Breaking
# =============================================================================
def test_max_nominal_duration_tie_breaking():
    """Validates deterministic tie-breaking: max duration first, then lexicographically earliest node_id."""
    graph = ProcessGraph(graph_id="tie_break", name="Tie Break Test", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_zebra",
            node_type=NodeType.OPERATION,
            name="Zebra",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(15.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_alpha",
            node_type=NodeType.OPERATION,
            name="Alpha",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(15.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_zebra"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_zebra", target_node_id="op_alpha"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_alpha", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    # Both have duration 15.0 min; 'op_alpha' < 'op_zebra' lexicographically
    assert report.max_nominal_duration_node_id == "op_alpha"
    assert report.max_nominal_duration.display_value == 15.0


# =============================================================================
# Test 12: Structurally Invalid ProcessGraph Rejection
# =============================================================================
def test_invalid_process_graph_rejection():
    """Confirms that structurally invalid graphs are refused: is_valid=False, metrics UNAVAILABLE."""
    graph = ProcessGraph(graph_id="invalid_g", name="Invalid Cycle", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    # Unmarked cycle: op_1 -> op_1
    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(ProcessEdge(edge_id="e_cycle", source_node_id="op_1", target_node_id="op_1", is_feedback_loop=False))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is False
    assert report.is_analytically_eligible is False
    assert report.all_branch_declared_work.status == MetricStatus.UNAVAILABLE
    assert report.all_branch_work_var.status == MetricStatus.UNAVAILABLE
    assert len(report.validation_issues) > 0


# =============================================================================
# Test 14: Hash Seed Determinism Across Subprocesses
# =============================================================================
def test_analytics_subprocess_pythonhashseed_determinism():
    """Validates that SpecificationAnalyticsEngine produces bitwise-identical JSON
    under PYTHONHASHSEED in {0, 42, 12345, 999999}."""
    import os
    import subprocess
    import sys

    py_script = """
import json
import sys
sys.path.insert(0, r"C:\\Users\\radak\\Downloads\\SE_AI_VSM_Starter")
from datetime import datetime, timezone
from src.specification import (
    ClassificationCategory, ContainerFormat, InformationType, InputRepresentation,
    NodeType, NominalDuration, NominalTiming, ProcessEdge, ProcessGraph, ProcessNode,
    ProcessingRoute, SpecificationAnalyticsEngine, TimeScaleUnit
)
from src.specification.provenance import FieldProvenance, GraphProvenance

prov = GraphProvenance(
    source_file_name="det.bpmn",
    file_sha256="c" * 64,
    container_format=ContainerFormat.BPMN_XML,
    input_representation=InputRepresentation.VECTOR_DIAGRAM,
    information_type=InformationType.PROCESS_SPECIFICATION,
    processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
    ingested_at_utc=datetime.now(timezone.utc),
    extractor_engine_version="1.0.0",
)

g = ProcessGraph(graph_id="g_det", name="Deterministic Graph", provenance=prov)
g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
g.add_node(ProcessNode(
    node_id="op_1", node_type=NodeType.OPERATION, name="Op 1",
    classification=FieldProvenance(normalized_value=ClassificationCategory.VA),
    timing=NominalTiming(cycle_time=NominalDuration(declared_value=10.0, declared_unit=TimeScaleUnit.MINUTES))
))
g.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
g.add_node(ProcessNode(
    node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B",
    classification=FieldProvenance(normalized_value=ClassificationCategory.VA),
    timing=NominalTiming(cycle_time=NominalDuration(declared_value=15.0, declared_unit=TimeScaleUnit.MINUTES))
))
g.add_node(ProcessNode(
    node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A",
    classification=FieldProvenance(normalized_value=ClassificationCategory.VA),
    timing=NominalTiming(cycle_time=NominalDuration(declared_value=12.0, declared_unit=TimeScaleUnit.MINUTES))
))
g.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
g.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="fork"))
g.add_edge(ProcessEdge(edge_id="e_b", source_node_id="fork", target_node_id="branch_b"))
g.add_edge(ProcessEdge(edge_id="e_a", source_node_id="fork", target_node_id="branch_a"))
g.add_edge(ProcessEdge(edge_id="e_jb", source_node_id="branch_b", target_node_id="join"))
g.add_edge(ProcessEdge(edge_id="e_ja", source_node_id="branch_a", target_node_id="join"))
g.add_edge(ProcessEdge(edge_id="e3", source_node_id="join", target_node_id="end"))

engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
res = engine.compute_analytics(g)
print(res.model_dump_json())
"""
    seeds = ["0", "42", "12345", "999999"]
    outputs = []
    for s in seeds:
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = s
        proc = subprocess.run(
            [sys.executable, "-c", py_script],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        outputs.append(proc.stdout.strip())

    assert len(outputs) == 4
    for i in range(1, 4):
        assert outputs[i] == outputs[0], f"Output mismatch between seed {seeds[0]} and seed {seeds[i]}"

# =============================================================================
# Test 13: Time Unit Conversion (Seconds, Minutes, Hours)
# =============================================================================
def test_time_unit_conversion():
    """Validates that engine correctly converts display values to the requested target unit."""
    graph = ProcessGraph(graph_id="unit_conv", name="Unit Conversion Test", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(120.0, TimeScaleUnit.MINUTES)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="end"))

    # Request report in HOURS
    engine_hours = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.HOURS)
    report_hours = engine_hours.compute_analytics(graph)

    assert report_hours.all_branch_declared_work.unit == TimeScaleUnit.HOURS
    assert report_hours.all_branch_declared_work.display_value == 2.0
    assert report_hours.all_branch_declared_work.value_seconds == 7200.0

    # Request report in SECONDS
    engine_sec = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.SECONDS)
    report_sec = engine_sec.compute_analytics(graph)

    assert report_sec.all_branch_declared_work.unit == TimeScaleUnit.SECONDS
    assert report_sec.all_branch_declared_work.display_value == 7200.0
    assert report_sec.all_branch_declared_work.value_seconds == 7200.0


# =============================================================================
# Checkpoint 3.2 Remediation Regression Tests (Audit Finding Verification)
# =============================================================================

def test_regression_remediated_attributes_contract():
    """Validates remediated attributes: canonical_seconds, buffer_time,
    process_failure_probability, and rejection of non-canonical legacy fields.
    """
    from pydantic import ValidationError

    # 1. NominalDuration.canonical_seconds exists and computes correctly
    dur = NominalDuration(declared_value=10.0, declared_unit=TimeScaleUnit.MINUTES)
    assert dur.canonical_seconds == 600.0
    with pytest.raises(AttributeError):
        _ = getattr(dur, "duration_seconds")

    # 2. ProcessEdge buffer_time and process_failure_probability exist
    edge = ProcessEdge(
        edge_id="e_test",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=make_duration(5.0),
        process_failure_probability=FieldProvenance(normalized_value=0.15),
    )
    assert edge.buffer_time is not None
    assert edge.buffer_time.canonical_seconds == 300.0
    assert edge.process_failure_probability is not None
    assert edge.process_failure_probability.normalized_value == 0.15

    # 3. Non-canonical legacy fields are rejected by extra='forbid'
    with pytest.raises(ValidationError):
        ProcessEdge(
            edge_id="e_inv1",
            source_node_id="n1",
            target_node_id="n2",
            nominal_buffer_time=make_duration(5.0),  # type: ignore
        )

    with pytest.raises(ValidationError):
        ProcessEdge(
            edge_id="e_inv2",
            source_node_id="n1",
            target_node_id="n2",
            failure_rework_probability=FieldProvenance(normalized_value=0.15),  # type: ignore
        )

    # 4. _to_display helper provides 3-argument signature
    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.HOURS)
    assert engine._to_display(7200.0) == 2.0


def test_regression_parallel_critical_branch_value_classification_discipline():
    """Validates Defect D4 remediation:
    When a critical branch contains NNVA, NVA, or UNKNOWN operations,
    those non-VA durations are NOT credited to route va_duration or verified Specification VAR.
    """
    graph = ProcessGraph(graph_id="crit_value_disc", name="Critical Value Discipline", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))

    # Branch A: 10m VA
    graph.add_node(
        ProcessNode(
            node_id="op_a",
            node_type=NodeType.OPERATION,
            name="Branch A (VA)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )

    # Branch B: 8m NNVA + 7m NVA = 15m total (CRITICAL BRANCH because 15m > 10m)
    graph.add_node(
        ProcessNode(
            node_id="op_b1",
            node_type=NodeType.OPERATION,
            name="Branch B1 (NNVA)",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_b2",
            node_type=NodeType.OPERATION,
            name="Branch B2 (NVA)",
            classification=make_classification(ClassificationCategory.NVA),
            timing=NominalTiming(cycle_time=make_duration(7.0)),
        )
    )

    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e_fa", source_node_id="fork", target_node_id="op_a"))
    graph.add_edge(ProcessEdge(edge_id="e_aj", source_node_id="op_a", target_node_id="join"))

    graph.add_edge(ProcessEdge(edge_id="e_fb", source_node_id="fork", target_node_id="op_b1"))
    graph.add_edge(ProcessEdge(edge_id="e_b12", source_node_id="op_b1", target_node_id="op_b2"))
    graph.add_edge(ProcessEdge(edge_id="e_bj", source_node_id="op_b2", target_node_id="join"))

    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="join", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    pb = report.parallel_blocks[0]
    assert pb.critical_branch_id == "op_b1"
    assert pb.critical_duration.display_value == 15.0
    assert pb.critical_work_content.display_value == 15.0
    assert pb.critical_va_duration.display_value == 0.0
    assert pb.critical_nnva_duration.display_value == 8.0
    assert pb.critical_nva_duration.display_value == 7.0
    assert pb.total_work_content.display_value == 25.0  # 10 + 8 + 7

    # Synchronized route evaluation:
    r = report.routes[0]
    assert r.total_lead_time.display_value == 15.0
    assert r.operation_work_content.display_value == 15.0
    # ZERO VA duration on the route because the critical branch contains 0m VA!
    assert r.va_duration.display_value == 0.0
    assert r.nnva_duration.display_value == 8.0
    assert r.nva_duration.display_value == 7.0
    # Specification VAR must be strictly 0.0%, NOT 100%!
    assert r.specification_var.verified_var_pct == 0.0


def test_regression_nested_parallel_mandatory_case_requirement_4b():
    """Validates Defect D5 remediation with exact mandatory test case from Requirement 4.b:
    - Inner parallel block: Fork_inner -> Branch A (8m) / Branch B (7m) -> Join_inner.
      Inner critical duration = 8m. Total inner work = 15m.
    - Outer parallel block: Fork_outer -> Branch 1 (contains inner block) / Branch 2 (10m) -> Join_outer.
    - Branch 1 elapsed duration = 8m (from inner critical path). Branch 2 elapsed duration = 10m.
    - Outer critical duration = max(8m, 10m) = 10m. Outer critical branch = Branch 2.
    - Outer total work content = 15m (inner) + 10m (Branch 2) = 25m.
    """
    graph = ProcessGraph(graph_id="nested_4b", name="Requirement 4b Nested Case", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="f_out", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Outer"))

    # Outer Branch 2: 10m operation
    graph.add_node(
        ProcessNode(
            node_id="op_branch2",
            node_type=NodeType.OPERATION,
            name="Outer Branch 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )

    # Outer Branch 1 contains inner parallel block
    graph.add_node(ProcessNode(node_id="f_in", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Inner"))
    graph.add_node(
        ProcessNode(
            node_id="op_in_a",
            node_type=NodeType.OPERATION,
            name="Inner Branch A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_in_b",
            node_type=NodeType.OPERATION,
            name="Inner Branch B",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(7.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="j_in", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Inner"))

    graph.add_node(ProcessNode(node_id="j_out", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Outer"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e_start", source_node_id="start", target_node_id="f_out"))

    # Outer Branch 2: f_out -> op_branch2 -> j_out
    graph.add_edge(ProcessEdge(edge_id="e_f_b2", source_node_id="f_out", target_node_id="op_branch2"))
    graph.add_edge(ProcessEdge(edge_id="e_b2_j", source_node_id="op_branch2", target_node_id="j_out"))

    # Outer Branch 1: f_out -> f_in -> inner block -> j_in -> j_out
    graph.add_edge(ProcessEdge(edge_id="e_f_fin", source_node_id="f_out", target_node_id="f_in"))
    graph.add_edge(ProcessEdge(edge_id="e_fin_a", source_node_id="f_in", target_node_id="op_in_a"))
    graph.add_edge(ProcessEdge(edge_id="e_fin_b", source_node_id="f_in", target_node_id="op_in_b"))
    graph.add_edge(ProcessEdge(edge_id="e_a_jin", source_node_id="op_in_a", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e_b_jin", source_node_id="op_in_b", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e_jin_jout", source_node_id="j_in", target_node_id="j_out"))

    graph.add_edge(ProcessEdge(edge_id="e_end", source_node_id="j_out", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    assert len(report.parallel_blocks) == 2

    # Map blocks by fork_node_id
    pb_map = {pb.fork_node_id: pb for pb in report.parallel_blocks}
    pb_inner = pb_map["f_in"]
    pb_outer = pb_map["f_out"]

    # 1. Inner parallel block metrics
    assert pb_inner.critical_duration.display_value == 8.0
    assert pb_inner.total_work_content.display_value == 15.0  # 8 + 7

    # 2. Outer parallel block metrics
    # Branch 1 duration is inner critical path = 8m, NOT sum (15m)!
    # Outer critical duration is max(8m, 10m) = 10m, NOT max(15m, 10m) = 15m!
    assert pb_outer.critical_duration.display_value == 10.0
    assert pb_outer.critical_branch_id == "op_branch2"
    # Outer total work content = 15m (inner) + 10m (Branch 2) = 25m, NOT double-counted!
    assert pb_outer.total_work_content.display_value == 25.0

    # 3. Synchronized route lead time is 10.0 min
    r = report.routes[0]
    assert r.total_lead_time.display_value == 10.0
    assert r.operation_work_content.display_value == 10.0


def test_regression_setup_allocation_discipline_unknown_and_per_batch():
    """Validates Defect D8 remediation:
    UNKNOWN and PER_BATCH setup allocations produce MetricStatus.INCOMPLETE on setup_duration
    and route lead time, while PER_UNIT produces MetricStatus.COMPLETE.
    """
    # 1. UNKNOWN allocation basis
    graph_unk = ProcessGraph(graph_id="setup_unk", name="Setup Unknown", provenance=make_provenance())
    graph_unk.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph_unk.add_node(
        ProcessNode(
            node_id="op_unk",
            node_type=NodeType.OPERATION,
            name="Op Unknown Setup",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                setup_time=make_duration(5.0),
                setup_allocation_basis=SetupAllocationBasis.UNKNOWN,
            ),
        )
    )
    graph_unk.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))
    graph_unk.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_unk"))
    graph_unk.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_unk", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report_unk = engine.compute_analytics(graph_unk)

    r_unk = report_unk.routes[0]
    assert r_unk.setup_duration.status == MetricStatus.INCOMPLETE
    assert r_unk.setup_duration.value_seconds is None
    assert "op_unk" in r_unk.setup_duration.missing_node_ids
    assert "cannot be allocated per unit" in r_unk.setup_duration.diagnostic_message
    assert r_unk.total_lead_time.status == MetricStatus.INCOMPLETE

    # 2. PER_BATCH allocation basis without batch size
    graph_batch = ProcessGraph(graph_id="setup_batch", name="Setup Batch", provenance=make_provenance())
    graph_batch.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph_batch.add_node(
        ProcessNode(
            node_id="op_batch",
            node_type=NodeType.OPERATION,
            name="Op Batch Setup",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                setup_time=make_duration(5.0),
                setup_allocation_basis=SetupAllocationBasis.PER_BATCH,
            ),
        )
    )
    graph_batch.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))
    graph_batch.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_batch"))
    graph_batch.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_batch", target_node_id="end"))

    report_batch = engine.compute_analytics(graph_batch)
    r_batch = report_batch.routes[0]
    assert r_batch.setup_duration.status == MetricStatus.INCOMPLETE
    assert r_batch.total_lead_time.status == MetricStatus.INCOMPLETE


def test_regression_rework_loop_complete_traversal_buffers_queue():
    """Validates Defect D7 remediation:
    Feedback rework loop cycle time includes cycle times, queue dwells, allocated setups,
    and edge buffers along the loop cycle.
    """
    graph = ProcessGraph(graph_id="rework_complete", name="Rework Traversal", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                queue_time=make_duration(3.0),
            ),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_3",
            node_type=NodeType.OPERATION,
            name="Op 3",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))

    # Edge between op_2 and op_3 has a 4-minute buffer
    graph.add_edge(
        ProcessEdge(
            edge_id="e_buffer",
            source_node_id="op_2",
            target_node_id="op_3",
            buffer_time=make_duration(4.0),
        )
    )

    # Feedback edge from op_3 back to op_2 with 20% process_failure_probability
    graph.add_edge(
        ProcessEdge(
            edge_id="e_rework",
            source_node_id="op_3",
            target_node_id="op_2",
            is_feedback_loop=True,
            process_failure_probability=FieldProvenance(normalized_value=0.20),
        )
    )

    graph.add_edge(ProcessEdge(edge_id="e_end", source_node_id="op_3", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert len(r.rework_loops) == 1
    rl = r.rework_loops[0]

    # Loop consists of op_2 (10m cycle + 3m queue) + op_3 (8m cycle) + edge buffer (4m) = 25m!
    assert rl.loop_cycle_time.display_value == 25.0
    assert rl.defect_probability == 0.20

    # Geometric series expected additional duration: (0.2 / (1 - 0.2)) * 25m = 0.25 * 25m = 6.25m
    assert rl.expected_additional_duration.display_value == pytest.approx(6.25, rel=1e-4)


def test_regression_rework_loop_missing_timing_zero_fabrication():
    """Validates that feedback rework loop with missing operation timing marks
    MetricStatus.INCOMPLETE without unhandled exceptions.
    """
    graph = ProcessGraph(graph_id="rework_missing", name="Rework Missing Timing", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1 (Missing CT)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=None),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    graph.add_edge(
        ProcessEdge(
            edge_id="e_loop",
            source_node_id="op_1",
            target_node_id="op_1",
            is_feedback_loop=True,
            process_failure_probability=FieldProvenance(normalized_value=0.10),
        )
    )
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    r = report.routes[0]
    assert len(r.rework_loops) == 1
    rl = r.rework_loops[0]
    assert rl.loop_cycle_time.status == MetricStatus.INCOMPLETE
    assert rl.loop_cycle_time.value_seconds is None
    assert "op_1" in rl.loop_cycle_time.missing_node_ids
    assert rl.expected_additional_duration.status == MetricStatus.INCOMPLETE


def test_regression_xor_alternative_paths_indicator_and_diagnostics():
    """Validates Defect D9 remediation:
    When XOR decision gateways exist, ProcessGraphAnalytics sets has_xor_alternative_paths=True
    and all_branch_declared_work provides an explicit diagnostic message explaining alternative paths.
    """
    graph = ProcessGraph(graph_id="xor_diag", name="XOR Diagnostics", provenance=make_provenance())

    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="xor_split", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR Split"))
    graph.add_node(
        ProcessNode(
            node_id="op_path_a",
            node_type=NodeType.OPERATION,
            name="Path A (10m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    graph.add_node(
        ProcessNode(
            node_id="op_path_b",
            node_type=NodeType.OPERATION,
            name="Path B (20m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(20.0)),
        )
    )
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor_split"))
    graph.add_edge(
        ProcessEdge(
            edge_id="e_a",
            source_node_id="xor_split",
            target_node_id="op_path_a",
            route_selection_probability=FieldProvenance(normalized_value=0.5),
        )
    )
    graph.add_edge(
        ProcessEdge(
            edge_id="e_b",
            source_node_id="xor_split",
            target_node_id="op_path_b",
            route_selection_probability=FieldProvenance(normalized_value=0.5),
        )
    )
    graph.add_edge(ProcessEdge(edge_id="e_ea", source_node_id="op_path_a", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e_eb", source_node_id="op_path_b", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(graph)

    assert report.is_valid is True
    assert report.has_xor_alternative_paths is True
    assert report.all_branch_declared_work.display_value == 30.0  # 10 + 20 inventory sum
    assert report.all_branch_declared_work.diagnostic_message is not None
    assert "alternative XOR paths" in report.all_branch_declared_work.diagnostic_message
    assert "declared inventory content" in report.all_branch_declared_work.diagnostic_message


# =============================================================================
# Checkpoint 3.4 Deep Nested Parallelism & Feedback Buffer Regression Tests
# =============================================================================

def test_regression_three_level_nested_parallelism():
    """Validates Checkpoint 3.4 Fix A:
    Arbitrarily deep nested parallelism with 3 levels.
    - Level 1 (innermost): Fork 1 -> Op 1A (2m, VA) / Op 1B (3m, VA) -> Join 1.
      Crit dur = 3m, total work = 5m.
    - Level 2 (middle): Fork 2 -> Branch 2A (Level 1: 3m) / Branch 2B (Op 2B: 4m, VA) -> Join 2.
      Crit dur = max(3m, 4m) = 4m. Crit branch = Op 2B.
      Total work = 5m + 4m = 9m.
    - Level 3 (outer): Fork 3 -> Branch 3A (Level 2: 4m) / Branch 3B (Op 3B: 10m, VA) -> Join 3.
      Crit dur = max(4m, 10m) = 10m. Crit branch = Op 3B.
      Total work = 9m + 10m = 19m.
    - All-branch declared work content = 19m.
    - Zero duplicate node contributions.
    """
    g = ProcessGraph(graph_id="g_nested_3level", name="3-Level Nested SESE", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))

    # Level 3 (Outer)
    g.add_node(ProcessNode(node_id="f3", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 3"))
    g.add_node(
        ProcessNode(
            node_id="op_3b",
            node_type=NodeType.OPERATION,
            name="Op 3B (10m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j3", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 3"))

    # Level 2 (Middle)
    g.add_node(ProcessNode(node_id="f2", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 2"))
    g.add_node(
        ProcessNode(
            node_id="op_2b",
            node_type=NodeType.OPERATION,
            name="Op 2B (4m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(4.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j2", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 2"))

    # Level 1 (Innermost)
    g.add_node(ProcessNode(node_id="f1", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 1"))
    g.add_node(
        ProcessNode(
            node_id="op_1a",
            node_type=NodeType.OPERATION,
            name="Op 1A (2m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(2.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_1b",
            node_type=NodeType.OPERATION,
            name="Op 1B (3m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(3.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j1", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 1"))

    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    # Edges
    g.add_edge(ProcessEdge(edge_id="e_s", source_node_id="start", target_node_id="f3"))

    # Level 3: branch 2 is op_3b (10m); branch 1 goes to f2
    g.add_edge(ProcessEdge(edge_id="e_f3_3b", source_node_id="f3", target_node_id="op_3b"))
    g.add_edge(ProcessEdge(edge_id="e_3b_j3", source_node_id="op_3b", target_node_id="j3"))
    g.add_edge(ProcessEdge(edge_id="e_f3_f2", source_node_id="f3", target_node_id="f2"))

    # Level 2: branch 2 is op_2b (4m); branch 1 goes to f1
    g.add_edge(ProcessEdge(edge_id="e_f2_2b", source_node_id="f2", target_node_id="op_2b"))
    g.add_edge(ProcessEdge(edge_id="e_2b_j2", source_node_id="op_2b", target_node_id="j2"))
    g.add_edge(ProcessEdge(edge_id="e_f2_f1", source_node_id="f2", target_node_id="f1"))

    # Level 1: branch 1 is op_1a (2m); branch 2 is op_1b (3m)
    g.add_edge(ProcessEdge(edge_id="e_f1_1a", source_node_id="f1", target_node_id="op_1a"))
    g.add_edge(ProcessEdge(edge_id="e_f1_1b", source_node_id="f1", target_node_id="op_1b"))
    g.add_edge(ProcessEdge(edge_id="e_1a_j1", source_node_id="op_1a", target_node_id="j1"))
    g.add_edge(ProcessEdge(edge_id="e_1b_j1", source_node_id="op_1b", target_node_id="j1"))

    # Joins connect upstream to downstream joins
    g.add_edge(ProcessEdge(edge_id="e_j1_j2", source_node_id="j1", target_node_id="j2"))
    g.add_edge(ProcessEdge(edge_id="e_j2_j3", source_node_id="j2", target_node_id="j3"))
    g.add_edge(ProcessEdge(edge_id="e_j3_end", source_node_id="j3", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    assert report.is_valid is True
    assert len(report.parallel_blocks) == 3

    pb_map = {pb.fork_node_id: pb for pb in report.parallel_blocks}
    pb1 = pb_map["f1"]
    pb2 = pb_map["f2"]
    pb3 = pb_map["f3"]

    # Level 1 assertions
    assert pb1.critical_duration.display_value == 3.0
    assert pb1.total_work_content.display_value == 5.0  # 2 + 3
    assert pb1.critical_branch_id == "op_1b"

    # Level 2 assertions
    assert pb2.critical_duration.display_value == 4.0  # max(3m, 4m)
    assert pb2.total_work_content.display_value == 9.0  # 5m (L1) + 4m (op_2b)
    assert pb2.critical_branch_id == "op_2b"

    # Level 3 assertions
    assert pb3.critical_duration.display_value == 10.0  # max(4m, 10m)
    assert pb3.total_work_content.display_value == 19.0  # 9m (L2) + 10m (op_3b)
    assert pb3.critical_branch_id == "op_3b"

    # Process-wide: all branch declared work must be exactly 19.0m without duplicate additions
    assert report.all_branch_declared_work.display_value == 19.0

    # Route synchronization: lead time is critical path (10.0m)
    r = report.routes[0]
    assert r.total_lead_time.display_value == 10.0
    assert r.operation_work_content.display_value == 10.0


def test_regression_four_level_nested_parallelism():
    """Validates Checkpoint 3.4 Fix A:
    Arbitrarily deep nested parallelism with 4 levels and competing outer branches.
    - Level 1: Fork 1 -> L1_A (1m, VA) / L1_B (2m, VA) -> Join 1.
      Crit dur = 2m, total work = 3m.
    - Level 2: Fork 2 -> Branch 2A (Level 1: 2m) / Branch 2B (Op L2_B: 5m, VA) -> Join 2.
      Crit dur = max(2m, 5m) = 5m. Crit branch = Op L2_B. Total work = 3m + 5m = 8m.
    - Level 3: Fork 3 -> Branch 3A (Level 2: 5m) / Branch 3B (Op L3_B: 4m, VA) -> Join 3.
      Crit dur = max(5m, 4m) = 5m. Crit branch = Branch 3A (Level 2 wins!).
      Total work = 8m + 4m = 12m.
    - Level 4: Fork 4 -> Branch 4A (Level 3: 5m) / Branch 4B (Op L4_B: 12m, VA) -> Join 4.
      Crit dur = max(5m, 12m) = 12m. Crit branch = Op L4_B.
      Total work = 12m + 12m = 24m.
    """
    g = ProcessGraph(graph_id="g_nested_4level", name="4-Level Nested SESE", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))

    # Level 4 (Outermost)
    g.add_node(ProcessNode(node_id="f4", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 4"))
    g.add_node(
        ProcessNode(
            node_id="op_l4_b",
            node_type=NodeType.OPERATION,
            name="Op L4_B (12m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(12.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j4", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 4"))

    # Level 3
    g.add_node(ProcessNode(node_id="f3", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 3"))
    g.add_node(
        ProcessNode(
            node_id="op_l3_b",
            node_type=NodeType.OPERATION,
            name="Op L3_B (4m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(4.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j3", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 3"))

    # Level 2
    g.add_node(ProcessNode(node_id="f2", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 2"))
    g.add_node(
        ProcessNode(
            node_id="op_l2_b",
            node_type=NodeType.OPERATION,
            name="Op L2_B (5m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j2", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 2"))

    # Level 1 (Innermost)
    g.add_node(ProcessNode(node_id="f1", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 1"))
    g.add_node(
        ProcessNode(
            node_id="op_l1_a",
            node_type=NodeType.OPERATION,
            name="Op L1_A (1m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(1.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_l1_b",
            node_type=NodeType.OPERATION,
            name="Op L1_B (2m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(2.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j1", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 1"))

    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    # Edges
    g.add_edge(ProcessEdge(edge_id="e_start", source_node_id="start", target_node_id="f4"))

    # Level 4: branch 2 is op_l4_b (12m); branch 1 goes to f3
    g.add_edge(ProcessEdge(edge_id="e_f4_4b", source_node_id="f4", target_node_id="op_l4_b"))
    g.add_edge(ProcessEdge(edge_id="e_4b_j4", source_node_id="op_l4_b", target_node_id="j4"))
    g.add_edge(ProcessEdge(edge_id="e_f4_f3", source_node_id="f4", target_node_id="f3"))

    # Level 3: branch 2 is op_l3_b (4m); branch 1 goes to f2
    g.add_edge(ProcessEdge(edge_id="e_f3_3b", source_node_id="f3", target_node_id="op_l3_b"))
    g.add_edge(ProcessEdge(edge_id="e_3b_j3", source_node_id="op_l3_b", target_node_id="j3"))
    g.add_edge(ProcessEdge(edge_id="e_f3_f2", source_node_id="f3", target_node_id="f2"))

    # Level 2: branch 2 is op_l2_b (5m); branch 1 goes to f1
    g.add_edge(ProcessEdge(edge_id="e_f2_2b", source_node_id="f2", target_node_id="op_l2_b"))
    g.add_edge(ProcessEdge(edge_id="e_2b_j2", source_node_id="op_l2_b", target_node_id="j2"))
    g.add_edge(ProcessEdge(edge_id="e_f2_f1", source_node_id="f2", target_node_id="f1"))

    # Level 1: branch 1 is op_l1_a (1m); branch 2 is op_l1_b (2m)
    g.add_edge(ProcessEdge(edge_id="e_f1_1a", source_node_id="f1", target_node_id="op_l1_a"))
    g.add_edge(ProcessEdge(edge_id="e_f1_1b", source_node_id="f1", target_node_id="op_l1_b"))
    g.add_edge(ProcessEdge(edge_id="e_1a_j1", source_node_id="op_l1_a", target_node_id="j1"))
    g.add_edge(ProcessEdge(edge_id="e_1b_j1", source_node_id="op_l1_b", target_node_id="j1"))

    # Connect joins
    g.add_edge(ProcessEdge(edge_id="e_j1_j2", source_node_id="j1", target_node_id="j2"))
    g.add_edge(ProcessEdge(edge_id="e_j2_j3", source_node_id="j2", target_node_id="j3"))
    g.add_edge(ProcessEdge(edge_id="e_j3_j4", source_node_id="j3", target_node_id="j4"))
    g.add_edge(ProcessEdge(edge_id="e_j4_end", source_node_id="j4", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    assert report.is_valid is True
    assert len(report.parallel_blocks) == 4

    pb_map = {pb.fork_node_id: pb for pb in report.parallel_blocks}

    # Level 1
    assert pb_map["f1"].critical_duration.display_value == 2.0
    assert pb_map["f1"].total_work_content.display_value == 3.0  # 1 + 2
    assert pb_map["f1"].critical_branch_id == "op_l1_b"

    # Level 2
    assert pb_map["f2"].critical_duration.display_value == 5.0  # max(2m, 5m)
    assert pb_map["f2"].total_work_content.display_value == 8.0  # 3m + 5m
    assert pb_map["f2"].critical_branch_id == "op_l2_b"

    # Level 3: branch 3A duration is 5m (from L2), branch 3B is 4m
    assert pb_map["f3"].critical_duration.display_value == 5.0  # max(5m, 4m)
    assert pb_map["f3"].critical_branch_id == "f2"  # L2 branch is critical!
    assert pb_map["f3"].total_work_content.display_value == 12.0  # 8m + 4m

    # Level 4: branch 4A duration is 5m (from L3), branch 4B is 12m
    assert pb_map["f4"].critical_duration.display_value == 12.0  # max(5m, 12m)
    assert pb_map["f4"].critical_branch_id == "op_l4_b"
    assert pb_map["f4"].total_work_content.display_value == 24.0  # 12m + 12m

    # Process-wide work: 1 + 2 + 5 + 4 + 12 = 24m exact
    assert report.all_branch_declared_work.display_value == 24.0

    # Route lead time = 12.0m
    r = report.routes[0]
    assert r.total_lead_time.display_value == 12.0


def test_regression_four_level_nested_with_sequential_ops():
    """Validates Checkpoint 3.4 Fix A:
    Branch contains sequential operations before and after a nested parallel block:
    Branch = Op_pre (3m) -> Level 2 Block (crit 4m, work 9m) -> Op_post (2m).
    Branch elapsed duration = 3m + 4m + 2m = 9m.
    Branch work content = 3m + 9m + 2m = 14m.
    """
    g = ProcessGraph(graph_id="g_nested_seq", name="Nested with Sequential Ops", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(ProcessNode(node_id="f_out", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Outer"))

    # Outer branch 2: 15m
    g.add_node(
        ProcessNode(
            node_id="op_out_b",
            node_type=NodeType.OPERATION,
            name="Outer B (15m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(15.0)),
        )
    )

    # Outer branch 1: op_pre (3m) -> inner fork -> ... -> inner join -> op_post (2m)
    g.add_node(
        ProcessNode(
            node_id="op_pre",
            node_type=NodeType.OPERATION,
            name="Op Pre (3m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(3.0)),
        )
    )
    g.add_node(ProcessNode(node_id="f_in", node_type=NodeType.PARALLEL_FORK_AND, name="Fork Inner"))
    g.add_node(
        ProcessNode(
            node_id="op_in_a",
            node_type=NodeType.OPERATION,
            name="Inner A (4m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(4.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_in_b",
            node_type=NodeType.OPERATION,
            name="Inner B (1m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(1.0)),
        )
    )
    g.add_node(ProcessNode(node_id="j_in", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Inner"))
    g.add_node(
        ProcessNode(
            node_id="op_post",
            node_type=NodeType.OPERATION,
            name="Op Post (2m)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(2.0)),
        )
    )

    g.add_node(ProcessNode(node_id="j_out", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Outer"))
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e_s", source_node_id="start", target_node_id="f_out"))

    # Branch 2: f_out -> op_out_b -> j_out
    g.add_edge(ProcessEdge(edge_id="e_f_b2", source_node_id="f_out", target_node_id="op_out_b"))
    g.add_edge(ProcessEdge(edge_id="e_b2_j", source_node_id="op_out_b", target_node_id="j_out"))

    # Branch 1: f_out -> op_pre -> f_in -> (op_in_a / op_in_b) -> j_in -> op_post -> j_out
    g.add_edge(ProcessEdge(edge_id="e_f_pre", source_node_id="f_out", target_node_id="op_pre"))
    g.add_edge(ProcessEdge(edge_id="e_pre_fin", source_node_id="op_pre", target_node_id="f_in"))
    g.add_edge(ProcessEdge(edge_id="e_fin_a", source_node_id="f_in", target_node_id="op_in_a"))
    g.add_edge(ProcessEdge(edge_id="e_fin_b", source_node_id="f_in", target_node_id="op_in_b"))
    g.add_edge(ProcessEdge(edge_id="e_a_jin", source_node_id="op_in_a", target_node_id="j_in"))
    g.add_edge(ProcessEdge(edge_id="e_b_jin", source_node_id="op_in_b", target_node_id="j_in"))
    g.add_edge(ProcessEdge(edge_id="e_jin_post", source_node_id="j_in", target_node_id="op_post"))
    g.add_edge(ProcessEdge(edge_id="e_post_jout", source_node_id="op_post", target_node_id="j_out"))

    g.add_edge(ProcessEdge(edge_id="e_end", source_node_id="j_out", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    assert report.is_valid is True
    pb_in = [pb for pb in report.parallel_blocks if pb.fork_node_id == "f_in"][0]
    pb_out = [pb for pb in report.parallel_blocks if pb.fork_node_id == "f_out"][0]

    # Inner block: crit = 4m, work = 5m (4 + 1)
    assert pb_in.critical_duration.display_value == 4.0
    assert pb_in.total_work_content.display_value == 5.0

    # Outer branch 1 duration = 3m (pre) + 4m (inner crit) + 2m (post) = 9m
    # Outer branch 2 duration = 15m
    assert pb_out.branch_durations["op_pre"].display_value == 9.0
    assert pb_out.branch_durations["op_out_b"].display_value == 15.0
    assert pb_out.critical_duration.display_value == 15.0
    assert pb_out.critical_branch_id == "op_out_b"

    # Outer block total work content = 5m (inner) + 3m (pre) + 2m (post) + 15m (branch 2) = 25m
    assert pb_out.total_work_content.display_value == 25.0
    assert report.all_branch_declared_work.display_value == 25.0


def test_regression_feedback_edge_declared_buffer():
    """Validates Checkpoint 3.4 Fix B (Case 1):
    Feedback edge has a declared buffer. Loop cycle time must include the feedback edge buffer.
    """
    g = ProcessGraph(graph_id="g_fb_buf", name="Feedback Declared Buffer", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))

    # Feedback edge from op_2 to op_1 with 5-minute buffer and 25% failure probability
    g.add_edge(
        ProcessEdge(
            edge_id="e_feedback",
            source_node_id="op_2",
            target_node_id="op_1",
            is_feedback_loop=True,
            buffer_time=make_duration(5.0),
            process_failure_probability=FieldProvenance(normalized_value=0.25),
        )
    )
    g.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    r = report.routes[0]
    assert len(r.rework_loops) == 1
    rl = r.rework_loops[0]

    # Loop cycle time = op_1 (10m) + op_2 (8m) + feedback buffer (5m) = 23.0m!
    assert rl.loop_cycle_time.status == MetricStatus.COMPLETE
    assert rl.loop_cycle_time.display_value == 23.0

    # Geometric series expected additional duration = (0.25 / 0.75) * 23m = 1/3 * 23m = 7.6667m
    assert rl.expected_additional_duration.display_value == pytest.approx(7.6667, rel=1e-4)


def test_regression_feedback_edge_no_buffer():
    """Validates Checkpoint 3.4 Fix B (Case 2):
    Feedback edge has no buffer declared (buffer_time=None).
    Loop cycle time includes operations and evaluates cleanly to Complete.
    """
    g = ProcessGraph(graph_id="g_fb_no_buf", name="Feedback No Buffer", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))

    # Feedback edge with no buffer (buffer_time=None)
    g.add_edge(
        ProcessEdge(
            edge_id="e_feedback",
            source_node_id="op_2",
            target_node_id="op_1",
            is_feedback_loop=True,
            buffer_time=None,
            process_failure_probability=FieldProvenance(normalized_value=0.20),
        )
    )
    g.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    r = report.routes[0]
    rl = r.rework_loops[0]
    # Loop cycle time = op_1 (10m) + op_2 (8m) + 0m = 18.0m!
    assert rl.loop_cycle_time.status == MetricStatus.COMPLETE
    assert rl.loop_cycle_time.display_value == 18.0


def test_regression_feedback_edge_unknown_buffer_timing():
    """Validates Checkpoint 3.4 Fix B (Case 3):
    Feedback edge has buffer_time declared, but its duration is unknown/missing.
    Propagates MetricStatus.INCOMPLETE on loop_cycle_time and items missing_edge_ids.
    """
    g = ProcessGraph(graph_id="g_fb_unk_buf", name="Feedback Unknown Buffer Timing", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))

    # Feedback edge with unknown buffer timing (metadata flag + canonical_seconds None)
    edge_fb = ProcessEdge(
        edge_id="e_feedback_unk",
        source_node_id="op_2",
        target_node_id="op_1",
        is_feedback_loop=True,
        buffer_time=make_duration(5.0),
        metadata={"buffer_time_unknown": True},
        process_failure_probability=FieldProvenance(normalized_value=0.20),
    )
    object.__setattr__(edge_fb.buffer_time, "canonical_seconds", None)
    g.add_edge(edge_fb)
    g.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    r = report.routes[0]
    rl = r.rework_loops[0]
    assert rl.loop_cycle_time.status == MetricStatus.INCOMPLETE
    assert rl.loop_cycle_time.value_seconds is None
    assert "e_feedback_unk" in rl.loop_cycle_time.missing_edge_ids
    assert rl.expected_additional_duration.status == MetricStatus.INCOMPLETE
    assert "e_feedback_unk" in rl.expected_additional_duration.missing_edge_ids


def test_regression_rework_loop_both_forward_and_feedback_buffers():
    """Validates Checkpoint 3.4 Fix B (Case 4):
    Loop contains both forward-edge buffer and feedback-edge buffer.
    Neither is double-counted; both are summed into loop cycle time.
    """
    g = ProcessGraph(graph_id="g_fb_both_buf", name="Both Buffers", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))

    # Forward edge has 3-minute buffer
    g.add_edge(
        ProcessEdge(
            edge_id="e_fwd_buf",
            source_node_id="op_1",
            target_node_id="op_2",
            buffer_time=make_duration(3.0),
        )
    )

    # Feedback edge has 4-minute buffer
    g.add_edge(
        ProcessEdge(
            edge_id="e_fb_buf",
            source_node_id="op_2",
            target_node_id="op_1",
            is_feedback_loop=True,
            buffer_time=make_duration(4.0),
            process_failure_probability=FieldProvenance(normalized_value=0.20),
        )
    )
    g.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    r = report.routes[0]
    rl = r.rework_loops[0]

    # Loop cycle time = op_1 (10m) + op_2 (8m) + fwd buffer (3m) + fb buffer (4m) = 25.0m!
    assert rl.loop_cycle_time.status == MetricStatus.COMPLETE
    assert rl.loop_cycle_time.display_value == 25.0

    # Geometric series = (0.2 / 0.8) * 25m = 0.25 * 25m = 6.25m
    assert rl.expected_additional_duration.display_value == pytest.approx(6.25, rel=1e-4)


def test_regression_rework_loop_per_batch_setup_incomplete():
    """Validates Checkpoint 3.4 Fix B (Case 5):
    A node in the rework loop declares PER_BATCH setup without batch size.
    Propagates MetricStatus.INCOMPLETE with itemized missing_node_ids.
    """
    g = ProcessGraph(graph_id="g_fb_per_batch", name="Rework PER_BATCH Setup", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2 (PER_BATCH)",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(8.0),
                setup_time=make_duration(5.0),
                setup_allocation_basis=SetupAllocationBasis.PER_BATCH,
            ),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="op_2"))
    g.add_edge(
        ProcessEdge(
            edge_id="e_fb",
            source_node_id="op_2",
            target_node_id="op_1",
            is_feedback_loop=True,
            process_failure_probability=FieldProvenance(normalized_value=0.10),
        )
    )
    g.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_2", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    r = report.routes[0]
    rl = r.rework_loops[0]
    assert rl.loop_cycle_time.status == MetricStatus.INCOMPLETE
    assert "op_2" in rl.loop_cycle_time.missing_node_ids
    assert rl.expected_additional_duration.status == MetricStatus.INCOMPLETE


def test_regression_parallel_metric_definitions_separation():
    """Validates Checkpoint 3.4 Section 4:
    Strict preservation of distinct parallel metrics on ParallelBlockAnalytics:
    - critical_duration (critical-path elapsed duration)
    - critical_work_content (operational work on critical branch)
    - critical_va_duration (confirmed VA work on critical branch)
    - total_work_content (aggregate work content across all concurrent branches)
    - total_va_work_content (aggregate confirmed VA work across all concurrent branches)
    - critical_path_var (critical-path temporal efficiency)
    - work_content_var (total declared work-content efficiency)
    """
    g = ProcessGraph(graph_id="g_par_metrics", name="Parallel Metric Separation", provenance=make_provenance())

    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))

    # Branch A: 10m VA
    g.add_node(
        ProcessNode(
            node_id="op_a",
            node_type=NodeType.OPERATION,
            name="Branch A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )

    # Branch B: 8m NNVA + 7m NVA = 15m (Critical branch!)
    g.add_node(
        ProcessNode(
            node_id="op_b1",
            node_type=NodeType.OPERATION,
            name="Branch B1",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(8.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_b2",
            node_type=NodeType.OPERATION,
            name="Branch B2",
            classification=make_classification(ClassificationCategory.NVA),
            timing=NominalTiming(cycle_time=make_duration(7.0)),
        )
    )

    g.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    g.add_edge(ProcessEdge(edge_id="e_fa", source_node_id="fork", target_node_id="op_a"))
    g.add_edge(ProcessEdge(edge_id="e_aj", source_node_id="op_a", target_node_id="join"))
    g.add_edge(ProcessEdge(edge_id="e_fb", source_node_id="fork", target_node_id="op_b1"))
    g.add_edge(ProcessEdge(edge_id="e_b12", source_node_id="op_b1", target_node_id="op_b2"))
    g.add_edge(ProcessEdge(edge_id="e_bj", source_node_id="op_b2", target_node_id="join"))
    g.add_edge(ProcessEdge(edge_id="e2", source_node_id="join", target_node_id="end"))

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    report = engine.compute_analytics(g)

    assert report.is_valid is True
    pb = report.parallel_blocks[0]

    # 1. Critical-path elapsed duration = 15m
    assert pb.critical_duration.display_value == 15.0

    # 2. Critical work content = 15m
    assert pb.critical_work_content.display_value == 15.0

    # 3. Critical VA duration = 0m (Branch B contains 0m VA)
    assert pb.critical_va_duration.display_value == 0.0

    # 4. Total parallel work content across all branches = 10m + 15m = 25m
    assert pb.total_work_content.display_value == 25.0

    # 5. Total parallel VA work content across all branches = 10m + 0m = 10m
    assert pb.total_va_work_content is not None
    assert pb.total_va_work_content.display_value == 10.0

    # 6. Critical-path temporal efficiency VAR = 0 / 15 = 0.0%
    assert pb.critical_path_var is not None
    assert pb.critical_path_var.verified_var_pct == 0.0

    # 7. Total work-content efficiency VAR = 10 / 25 = 40.0%
    assert pb.work_content_var is not None
    assert pb.work_content_var.verified_var_pct == 40.0

    # Route synchronization:
    r = report.routes[0]
    assert r.total_lead_time.display_value == 15.0
    assert r.va_duration.display_value == 0.0
    assert r.specification_var.verified_var_pct == 0.0


# =============================================================================
# WP-C: Buffer Epistemic-State Enforcement, Completeness & Eligibility Tests
# =============================================================================

def _build_two_op_sequential_graph(
    graph_id: str,
    edge_between: ProcessEdge,
    queue_minutes: float = 0.0,
) -> ProcessGraph:
    """Helper building Start -> Op1(10m VA) --(edge_between)--> Op2(5m NNVA) -> End."""
    g = ProcessGraph(graph_id=graph_id, name=graph_id, provenance=make_provenance())
    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(
                cycle_time=make_duration(10.0),
                queue_time=make_duration(queue_minutes) if queue_minutes > 0 else None,
            ),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_2",
            node_type=NodeType.OPERATION,
            name="Op 2",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(5.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(
        ProcessEdge(
            edge_id="e_start",
            source_node_id="start",
            target_node_id="op_1",
            buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        )
    )
    g.add_edge(edge_between)
    g.add_edge(
        ProcessEdge(
            edge_id="e_end",
            source_node_id="op_2",
            target_node_id="end",
            buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        )
    )
    return g


def test_wp_c_provided_numeric_and_explicit_zero_and_not_applicable_buffers():
    """Verify PROVIDED numeric, PROVIDED explicit zero, and explicit NOT_APPLICABLE buffer treatments."""
    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)

    # 1. PROVIDED numeric (12.0 min)
    g_num = _build_two_op_sequential_graph(
        "wp_c_provided_num",
        ProcessEdge(
            edge_id="e_mid",
            source_node_id="op_1",
            target_node_id="op_2",
            buffer_time=make_duration(12.0),
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
        ),
    )
    rep_num = engine.compute_analytics(g_num)
    assert rep_num.is_valid is True
    assert rep_num.is_analytically_eligible is True
    r_num = rep_num.routes[0]
    assert r_num.operation_work_content.status == MetricStatus.COMPLETE
    assert r_num.operation_work_content.display_value == 15.0
    assert r_num.waiting_duration.status == MetricStatus.COMPLETE
    assert r_num.waiting_duration.display_value == 12.0
    assert r_num.total_lead_time.status == MetricStatus.COMPLETE
    assert r_num.total_lead_time.display_value == 27.0
    assert r_num.specification_var.status == MetricStatus.COMPLETE
    assert r_num.specification_var.verified_var_pct == pytest.approx(10.0 / 27.0 * 100.0, rel=1e-4)

    # 2. PROVIDED explicit zero (0.0 min)
    g_zero = _build_two_op_sequential_graph(
        "wp_c_provided_zero",
        ProcessEdge(
            edge_id="e_mid_zero",
            source_node_id="op_1",
            target_node_id="op_2",
            buffer_time=make_duration(0.0),
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
        ),
    )
    rep_zero = engine.compute_analytics(g_zero)
    assert rep_zero.is_valid is True
    assert rep_zero.is_analytically_eligible is True
    r_zero = rep_zero.routes[0]
    assert r_zero.waiting_duration.status == MetricStatus.COMPLETE
    assert r_zero.waiting_duration.display_value == 0.0
    assert r_zero.waiting_duration.missing_edge_ids == []
    assert r_zero.total_lead_time.status == MetricStatus.COMPLETE
    assert r_zero.total_lead_time.display_value == 15.0

    # 3. Explicit NOT_APPLICABLE (inapplicable, not missing, not legacy fallback)
    na_edge = ProcessEdge(
        edge_id="e_mid_na",
        source_node_id="op_1",
        target_node_id="op_2",
        buffer_time=None,
        buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        metadata={
            "buffer_time_provenance": {
                "notes": "explicit_not_applicable",
                "raw_value": "not applicable",
            }
        },
    )
    assert resolve_effective_buffer_state(na_edge).is_legacy_fallback is False
    g_na = _build_two_op_sequential_graph("wp_c_explicit_na", na_edge)
    rep_na = engine.compute_analytics(g_na)
    assert rep_na.is_valid is True
    assert rep_na.is_analytically_eligible is True
    r_na = rep_na.routes[0]
    assert r_na.waiting_duration.status == MetricStatus.COMPLETE
    assert r_na.waiting_duration.display_value == 0.0
    assert r_na.waiting_duration.missing_edge_ids == []
    assert r_na.total_lead_time.status == MetricStatus.COMPLETE
    assert r_na.total_lead_time.display_value == 15.0
    assert rep_na.longest_route_lead_time.status == MetricStatus.COMPLETE
    assert rep_na.longest_route_lead_time.display_value == 15.0


@pytest.mark.parametrize(
    "state,notes_val,extra_meta",
    [
        (
            BufferEpistemicState.MISSING,
            "column_present_blank",
            {"has_buffer_column": True, "original_header": "wait_between_steps", "raw_value": ""},
        ),
        (
            BufferEpistemicState.MISSING,
            "column_absent",
            {"has_buffer_column": False, "original_header": None, "raw_value": None},
        ),
        (
            BufferEpistemicState.UNKNOWN,
            "explicit_unknown_token",
            {"has_buffer_column": True, "original_header": "edge_buffer_time", "raw_value": "unknown"},
        ),
        (
            BufferEpistemicState.PARTIAL,
            "partial_value",
            {"has_buffer_column": True, "original_header": "edge_buffer_time", "raw_value": "partial"},
        ),
    ],
)
def test_wp_c_missing_unknown_partial_buffers_mark_dependent_metrics_incomplete(state, notes_val, extra_meta):
    """Verify MISSING, UNKNOWN, and PARTIAL buffer states make waiting/lead/VAR incomplete while keeping work content complete."""
    edge_meta = {
        "buffer_time_provenance": {
            "epistemic_state": state.value,
            "notes": notes_val,
            **extra_meta,
        }
    }
    if state == BufferEpistemicState.UNKNOWN:
        edge_meta["buffer_time_unknown"] = True
    elif state == BufferEpistemicState.PARTIAL:
        edge_meta["buffer_time_partial"] = True

    edge_mid = ProcessEdge(
        edge_id="e_unresolved",
        source_node_id="op_1",
        target_node_id="op_2",
        buffer_time=None,
        buffer_time_epistemic_state=state,
        metadata=edge_meta,
    )
    # Include 4.0m queue_time on op_1 so a partial waiting subtotal exists but MUST stay INCOMPLETE
    g = _build_two_op_sequential_graph(f"wp_c_{state.value.lower()}", edge_mid, queue_minutes=4.0)

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    rep = engine.compute_analytics(g)

    # Distinct concepts: structurally valid AND eligible, yet buffer-dependent metrics are INCOMPLETE
    assert rep.is_valid is True
    assert rep.is_analytically_eligible is True

    # Independently complete work-content metrics preserved
    assert rep.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep.all_branch_declared_work.display_value == 15.0
    assert rep.all_branch_va_work.status == MetricStatus.COMPLETE
    assert rep.all_branch_va_work.display_value == 10.0
    assert rep.all_branch_work_var.status == MetricStatus.COMPLETE
    assert rep.max_nominal_duration.status == MetricStatus.COMPLETE
    assert rep.max_nominal_duration.display_value == 10.0

    r = rep.routes[0]
    assert r.operation_work_content.status == MetricStatus.COMPLETE
    assert r.operation_work_content.display_value == 15.0
    assert r.setup_duration.status == MetricStatus.COMPLETE
    assert r.va_duration.status == MetricStatus.COMPLETE
    assert r.va_duration.display_value == 10.0
    assert r.nnva_duration.status == MetricStatus.COMPLETE
    assert r.nnva_duration.display_value == 5.0

    # Dependent waiting duration is INCOMPLETE with zero-fabrication value=None and provenance/partial subtotal in diagnostic
    assert r.waiting_duration.status == MetricStatus.INCOMPLETE
    assert r.waiting_duration.value_seconds is None
    assert r.waiting_duration.display_value is None
    assert r.waiting_duration.missing_edge_ids == ["e_unresolved"]
    assert state.value in r.waiting_duration.diagnostic_message
    assert notes_val in r.waiting_duration.diagnostic_message
    assert "partial" in r.waiting_duration.diagnostic_message.lower()
    assert "NOT a complete physical" in r.waiting_duration.diagnostic_message

    # Dependent lead time and VAR are INCOMPLETE
    assert r.total_lead_time.status == MetricStatus.INCOMPLETE
    assert r.total_lead_time.value_seconds is None
    assert r.total_lead_time.display_value is None
    assert r.total_lead_time.missing_edge_ids == ["e_unresolved"]
    assert state.value in r.total_lead_time.diagnostic_message
    assert "partial" in r.total_lead_time.diagnostic_message.lower()
    assert "NOT a complete physical" in r.total_lead_time.diagnostic_message

    assert r.specification_var.status == MetricStatus.INCOMPLETE
    assert r.specification_var.verified_var_pct is None

    # Summary route lead-time metrics are also INCOMPLETE
    assert rep.longest_route_id is None
    assert rep.longest_route_lead_time.status == MetricStatus.INCOMPLETE
    assert "e_unresolved" in rep.longest_route_lead_time.missing_edge_ids
    assert rep.min_lead_time_bound.status == MetricStatus.INCOMPLETE
    assert rep.max_lead_time_bound.status == MetricStatus.INCOMPLETE
    assert rep.expected_lead_time.status == MetricStatus.INCOMPLETE


def test_wp_c_ambiguous_buffer_incomplete_metrics_and_blocked_eligibility():
    """Verify AMBIGUOUS buffer marks dependent metrics incomplete, blocks eligibility, and preserves diagnostics."""
    ambig_edge = ProcessEdge(
        edge_id="e_ambig_buf",
        source_node_id="op_1",
        target_node_id="op_2",
        buffer_time=None,
        buffer_time_epistemic_state=BufferEpistemicState.AMBIGUOUS,
        metadata={
            "is_buffer_time_ambiguous": True,
            "buffer_time_candidates": ["10", "20 s"],
            "buffer_time_provenance": {
                "epistemic_state": "AMBIGUOUS",
                "notes": "ambiguous_candidates",
                "raw_value": "10 or 20 s",
                "ambiguity_candidates": ["10", "20 s"],
            },
        },
    )
    g = _build_two_op_sequential_graph("wp_c_ambig_buf", ambig_edge)

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    rep = engine.compute_analytics(g)

    # Structurally valid, but analytically ineligible!
    assert rep.is_valid is True
    assert rep.is_analytically_eligible is False

    # Independent declared work content remains valid
    assert rep.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep.all_branch_declared_work.display_value == 15.0

    # Graph-level lead-time analytics are blocked (UNAVAILABLE) with actionable diagnostics
    assert rep.longest_route_id is None
    assert rep.longest_route_lead_time.status == MetricStatus.UNAVAILABLE
    assert rep.expected_lead_time.status == MetricStatus.UNAVAILABLE
    assert rep.expected_specification_var.status == MetricStatus.UNAVAILABLE
    assert rep.min_lead_time_bound.status == MetricStatus.UNAVAILABLE
    assert rep.max_lead_time_bound.status == MetricStatus.UNAVAILABLE
    assert "e_ambig_buf" in rep.expected_lead_time.missing_edge_ids
    assert "AMBIGUOUS" in rep.expected_lead_time.diagnostic_message
    assert "10" in rep.expected_lead_time.diagnostic_message
    assert any("e_ambig_buf" in msg and "AMBIGUOUS" in msg for msg in rep.validation_issues)

    # Dependent route waiting and lead-time metrics are INCOMPLETE with ambiguity diagnostics preserved
    assert len(rep.routes) == 1
    r = rep.routes[0]
    assert r.operation_work_content.status == MetricStatus.COMPLETE
    assert r.operation_work_content.display_value == 15.0
    assert r.waiting_duration.status == MetricStatus.INCOMPLETE
    assert r.waiting_duration.missing_edge_ids == ["e_ambig_buf"]
    assert "AMBIGUOUS" in r.waiting_duration.diagnostic_message
    assert r.total_lead_time.status == MetricStatus.INCOMPLETE
    assert r.total_lead_time.missing_edge_ids == ["e_ambig_buf"]


def test_wp_c_multiple_routes_mixed_complete_and_incomplete_buffer_evidence():
    """Verify multi-route XOR graph where only Route B has incomplete buffer evidence."""
    g = ProcessGraph(graph_id="wp_c_xor_mixed", name="XOR Mixed Buffer Completeness", provenance=make_provenance())
    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(ProcessNode(node_id="xor_s", node_type=NodeType.DECISION_GATEWAY_XOR, name="Split"))
    g.add_node(
        ProcessNode(
            node_id="op_a",
            node_type=NodeType.OPERATION,
            name="Op A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(12.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_b",
            node_type=NodeType.OPERATION,
            name="Op B",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(20.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e_s", source_node_id="start", target_node_id="xor_s", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))
    # Route A (p=0.6): complete buffer 8.0m
    g.add_edge(
        ProcessEdge(
            edge_id="e_xa",
            source_node_id="xor_s",
            target_node_id="op_a",
            route_selection_probability=FieldProvenance(normalized_value=0.6),
            buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        )
    )
    g.add_edge(
        ProcessEdge(
            edge_id="e_a_end",
            source_node_id="op_a",
            target_node_id="end",
            buffer_time=make_duration(8.0),
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
        )
    )
    # Route B (p=0.4): MISSING buffer
    g.add_edge(
        ProcessEdge(
            edge_id="e_xb",
            source_node_id="xor_s",
            target_node_id="op_b",
            route_selection_probability=FieldProvenance(normalized_value=0.4),
            buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        )
    )
    g.add_edge(
        ProcessEdge(
            edge_id="e_b_end",
            source_node_id="op_b",
            target_node_id="end",
            buffer_time=None,
            buffer_time_epistemic_state=BufferEpistemicState.MISSING,
            metadata={"buffer_time_provenance": {"notes": "column_present_blank", "has_buffer_column": True}},
        )
    )

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    rep = engine.compute_analytics(g)

    assert rep.is_valid is True
    assert rep.is_analytically_eligible is True
    assert rep.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep.all_branch_declared_work.display_value == 32.0

    ra = next(r for r in rep.routes if "op_a" in r.node_sequence)
    rb = next(r for r in rep.routes if "op_b" in r.node_sequence)

    # Route A is fully complete
    assert ra.operation_work_content.status == MetricStatus.COMPLETE
    assert ra.operation_work_content.display_value == 12.0
    assert ra.waiting_duration.status == MetricStatus.COMPLETE
    assert ra.waiting_duration.display_value == 8.0
    assert ra.total_lead_time.status == MetricStatus.COMPLETE
    assert ra.total_lead_time.display_value == 20.0
    assert ra.specification_var.status == MetricStatus.COMPLETE
    assert ra.specification_var.verified_var_pct == pytest.approx(60.0, rel=1e-4)

    # Route B keeps complete operation work content while waiting/lead/VAR are INCOMPLETE
    assert rb.operation_work_content.status == MetricStatus.COMPLETE
    assert rb.operation_work_content.display_value == 20.0
    assert rb.waiting_duration.status == MetricStatus.INCOMPLETE
    assert rb.waiting_duration.missing_edge_ids == ["e_b_end"]
    assert rb.total_lead_time.status == MetricStatus.INCOMPLETE
    assert rb.total_lead_time.missing_edge_ids == ["e_b_end"]
    assert rb.specification_var.status == MetricStatus.INCOMPLETE

    # Process-level bounds, longest route, and expected lead time must NOT pretend Route A covers Route B
    assert rep.longest_route_id is None
    assert rep.longest_route_lead_time.status == MetricStatus.INCOMPLETE
    assert rep.longest_route_lead_time.missing_edge_ids == ["e_b_end"]
    assert rep.min_lead_time_bound.status == MetricStatus.INCOMPLETE
    assert rep.max_lead_time_bound.status == MetricStatus.INCOMPLETE
    assert "partial" in rep.min_lead_time_bound.diagnostic_message.lower()
    assert rep.expected_lead_time.status == MetricStatus.INCOMPLETE
    assert rep.expected_specification_var.status == MetricStatus.INCOMPLETE


def test_wp_c_parallel_and_rework_missing_buffer_completeness():
    """Verify parallel block and rework loop preserve work metrics while marking dependent elapsed/loop timings INCOMPLETE."""
    g = ProcessGraph(graph_id="wp_c_par_rework", name="Parallel + Rework Buffer Completeness", provenance=make_provenance())
    g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    g.add_node(
        ProcessNode(
            node_id="op_a",
            node_type=NodeType.OPERATION,
            name="Branch A",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g.add_node(
        ProcessNode(
            node_id="op_b",
            node_type=NodeType.OPERATION,
            name="Branch B",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(12.0)),
        )
    )
    g.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    g.add_node(
        ProcessNode(
            node_id="op_post",
            node_type=NodeType.OPERATION,
            name="Post Inspect",
            classification=make_classification(ClassificationCategory.NNVA),
            timing=NominalTiming(cycle_time=make_duration(6.0)),
        )
    )
    g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    g.add_edge(ProcessEdge(edge_id="e_s", source_node_id="start", target_node_id="fork", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))
    g.add_edge(ProcessEdge(edge_id="e_fa", source_node_id="fork", target_node_id="op_a", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))
    g.add_edge(ProcessEdge(edge_id="e_aj", source_node_id="op_a", target_node_id="join", buffer_time=make_duration(2.0), buffer_time_epistemic_state=BufferEpistemicState.PROVIDED))
    g.add_edge(ProcessEdge(edge_id="e_fb", source_node_id="fork", target_node_id="op_b", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))
    # Branch B exit edge has MISSING buffer!
    g.add_edge(ProcessEdge(edge_id="e_bj_miss", source_node_id="op_b", target_node_id="join", buffer_time=None, buffer_time_epistemic_state=BufferEpistemicState.MISSING))
    g.add_edge(ProcessEdge(edge_id="e_jp", source_node_id="join", target_node_id="op_post", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))
    g.add_edge(ProcessEdge(edge_id="e_end", source_node_id="op_post", target_node_id="end", buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE))

    # Rework loop on op_post -> op_post with PARTIAL feedback buffer!
    g.add_edge(
        ProcessEdge(
            edge_id="e_fb_partial",
            source_node_id="op_post",
            target_node_id="op_post",
            is_feedback_loop=True,
            buffer_time=None,
            buffer_time_epistemic_state=BufferEpistemicState.PARTIAL,
            metadata={"buffer_time_partial": True},
            process_failure_probability=FieldProvenance(normalized_value=0.10),
        )
    )

    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)
    rep = engine.compute_analytics(g)

    assert rep.is_valid is True
    assert rep.is_analytically_eligible is True
    # Process-wide declared node work content remains COMPLETE (10 + 12 + 6 = 28m)
    assert rep.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep.all_branch_declared_work.display_value == 28.0

    pb = rep.parallel_blocks[0]
    # Branch A is COMPLETE (10 + 2 = 12m), Branch B is INCOMPLETE (missing e_bj_miss)
    assert pb.branch_durations["op_a"].status == MetricStatus.COMPLETE
    assert pb.branch_durations["op_a"].display_value == 12.0
    assert pb.branch_durations["op_b"].status == MetricStatus.INCOMPLETE
    assert pb.branch_durations["op_b"].missing_edge_ids == ["e_bj_miss"]
    assert pb.critical_duration.status == MetricStatus.INCOMPLETE
    assert pb.critical_duration.missing_edge_ids == ["e_bj_miss"]
    # Concurrent total work across all branch operations remains COMPLETE (10 + 12 = 22m)
    assert pb.total_work_content.status == MetricStatus.COMPLETE
    assert pb.total_work_content.display_value == 22.0

    # Rework loop cycle time is INCOMPLETE due to PARTIAL feedback buffer edge
    rl = rep.routes[0].rework_loops[0]
    assert rl.loop_cycle_time.status == MetricStatus.INCOMPLETE
    assert rl.loop_cycle_time.missing_edge_ids == ["e_fb_partial"]
    assert "PARTIAL" in rl.loop_cycle_time.diagnostic_message
    assert rl.expected_additional_duration.status == MetricStatus.INCOMPLETE


def test_wp_c_eligibility_vs_validity_vs_nonblocking_info():
    """Distinguish valid+ineligible vs invalid graphs, and verify INFO diagnostics never block analytics."""
    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)

    # A. Structurally valid but analytically ineligible (PROVISIONAL_EXCEPTION_EDGE)
    g_inelig = ProcessGraph(graph_id="wp_c_prov_exc", name="Provisional Exception", provenance=make_provenance())
    g_inelig.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g_inelig.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g_inelig.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))
    g_inelig.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g_inelig.add_edge(
        ProcessEdge(
            edge_id="e_exc",
            source_node_id="op_1",
            target_node_id="end",
            metadata={"is_provisional_exception_edge": True},
        )
    )

    rep_inelig = engine.compute_analytics(g_inelig)
    assert rep_inelig.is_valid is True
    assert rep_inelig.is_analytically_eligible is False
    assert rep_inelig.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep_inelig.all_branch_declared_work.display_value == 10.0
    # Ordinary graph-level routing and lead-time metrics blocked!
    assert rep_inelig.routes == []
    assert rep_inelig.longest_route_id is None
    assert rep_inelig.longest_route_lead_time.status == MetricStatus.UNAVAILABLE
    assert rep_inelig.expected_lead_time.status == MetricStatus.UNAVAILABLE
    assert rep_inelig.min_lead_time_bound.status == MetricStatus.UNAVAILABLE
    assert rep_inelig.max_lead_time_bound.status == MetricStatus.UNAVAILABLE
    assert "PROVISIONAL_EXCEPTION_EDGE" in rep_inelig.expected_lead_time.diagnostic_message
    assert len(rep_inelig.validation_issues) >= 1

    # B. Structurally invalid graph (unmarked self-loop): distinct from valid+ineligible
    g_inv = ProcessGraph(graph_id="wp_c_inv", name="Invalid Graph", provenance=make_provenance())
    g_inv.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    g_inv.add_node(
        ProcessNode(
            node_id="op_1",
            node_type=NodeType.OPERATION,
            name="Op 1",
            classification=make_classification(ClassificationCategory.VA),
            timing=NominalTiming(cycle_time=make_duration(10.0)),
        )
    )
    g_inv.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))
    g_inv.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_1"))
    g_inv.add_edge(ProcessEdge(edge_id="e_bad", source_node_id="op_1", target_node_id="op_1", is_feedback_loop=False))
    g_inv.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_1", target_node_id="end"))

    rep_inv = engine.compute_analytics(g_inv)
    assert rep_inv.is_valid is False
    assert rep_inv.is_analytically_eligible is False
    assert rep_inv.all_branch_declared_work.status == MetricStatus.UNAVAILABLE

    # C. INFO diagnostics & informational metadata do NOT block analytical eligibility
    csv_nodes = (
        "node_id,node_type,name,cycle_time,classification,notes_col\n"
        "START,START_EVENT,Start,,,info_start\n"
        "OP10,OPERATION,Mill,10 min,VA,info_op10\n"
        "END,END_EVENT,End,,,info_end\n"
    )
    csv_edges = "source_node_id,target_node_id,edge_buffer_time\nSTART,OP10,N/A\nOP10,END,0\n"
    bundle = CsvProcessAdapter(na_policy="not_applicable").parse_dual_table(csv_nodes, csv_edges)
    bridge_res = CanonicalProcessGraphBridge().bridge(bundle)

    # Synthesized edge IDs emit INFO: MISSING_REQUIRED_FIELD, unsupported column emits INFO, yet eligible=True
    assert any(i.severity == IngestionSeverity.INFO for i in bridge_res.issues)
    assert bridge_res.is_analytically_eligible is True

    rep_info = engine.compute_analytics(bridge_res.canonical_graph)
    assert rep_info.is_valid is True
    assert rep_info.is_analytically_eligible is True
    assert rep_info.routes[0].waiting_duration.status == MetricStatus.COMPLETE
    assert rep_info.routes[0].waiting_duration.display_value == 0.0
    assert rep_info.routes[0].total_lead_time.status == MetricStatus.COMPLETE
    assert rep_info.routes[0].total_lead_time.display_value == 10.0


def test_wp_c_legacy_compatibility_vs_newly_ingested_absent_buffer_column():
    """Verify legacy None compatibility stays explicit and isolated while tabular column_absent never falls back to NOT_APPLICABLE."""
    engine = SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)

    # 1. Legacy manually constructed ProcessEdge(buffer_time=None, buffer_time_epistemic_state=None)
    legacy_edge = ProcessEdge(edge_id="e_legacy", source_node_id="op_1", target_node_id="op_2")
    assert legacy_edge.buffer_time_epistemic_state is None
    assert resolve_effective_buffer_state(legacy_edge).is_legacy_fallback is True
    g_legacy = _build_two_op_sequential_graph("wp_c_legacy", legacy_edge)
    rep_legacy = engine.compute_analytics(g_legacy)
    assert rep_legacy.is_valid is True
    assert rep_legacy.is_analytically_eligible is True
    assert rep_legacy.routes[0].waiting_duration.status == MetricStatus.COMPLETE
    assert rep_legacy.routes[0].waiting_duration.display_value == 0.0
    assert rep_legacy.routes[0].total_lead_time.status == MetricStatus.COMPLETE
    assert rep_legacy.routes[0].total_lead_time.display_value == 15.0

    # 2. Newly ingested tabular record with absent buffer column -> MISSING (NEVER legacy NOT_APPLICABLE)
    csv_nodes = (
        "node_id,node_type,name,cycle_time,classification\n"
        "START,START_EVENT,Start,,\n"
        "OP10,OPERATION,Mill,10 min,VA\n"
        "OP20,OPERATION,Pack,5 min,NNVA\n"
        "END,END_EVENT,End,,\n"
    )
    csv_edges = "edge_id,source_node_id,target_node_id\nE1,START,OP10\nE2,OP10,OP20\nE3,OP20,END\n"
    bundle = CsvProcessAdapter().parse_dual_table(csv_nodes, csv_edges)
    bridge_res = CanonicalProcessGraphBridge().bridge(bundle)

    assert bridge_res.is_structurally_valid is True
    assert bridge_res.is_analytically_eligible is True
    for edge in bridge_res.canonical_graph.edges:
        assert edge.buffer_time_epistemic_state == BufferEpistemicState.MISSING
        assert resolve_effective_buffer_state(edge).is_legacy_fallback is False

    rep_tab = engine.compute_analytics(bridge_res.canonical_graph)
    assert rep_tab.is_valid is True
    assert rep_tab.is_analytically_eligible is True
    # Operation work content stays independently COMPLETE
    assert rep_tab.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert rep_tab.all_branch_declared_work.display_value == 15.0
    assert rep_tab.routes[0].operation_work_content.status == MetricStatus.COMPLETE
    assert rep_tab.routes[0].operation_work_content.display_value == 15.0
    # Waiting and lead time are INCOMPLETE with exact missing edges & column_absent provenance
    assert rep_tab.routes[0].waiting_duration.status == MetricStatus.INCOMPLETE
    assert rep_tab.routes[0].waiting_duration.missing_edge_ids == ["E1", "E2", "E3"]
    assert "column_absent" in rep_tab.routes[0].waiting_duration.diagnostic_message
    assert rep_tab.routes[0].total_lead_time.status == MetricStatus.INCOMPLETE
    assert rep_tab.routes[0].specification_var.status == MetricStatus.INCOMPLETE


