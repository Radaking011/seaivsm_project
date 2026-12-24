"""Comprehensive unit tests for the Graph Validation Engine.

Covers all 20 required canonical graph topologies and control-flow cases:
1. Simple linear process.
2. Multiple start nodes.
3. Multiple terminal nodes.
4. Disconnected (isolated) node.
5. Node unable to reach a terminal (dead end).
6. Nonexistent edge endpoint.
7. Duplicate node IDs.
8. Duplicate edge IDs.
9. Valid marked feedback loop.
10. Unmarked cycle.
11. Marked feedback edge whose target cannot reach source in forward flow.
12. Valid XOR gateway with complete probabilities summing to 1.0.
13. XOR gateway with partial probabilities.
14. XOR gateway whose probabilities do not sum to 1.0.
15. Valid parallel fork/join.
16. Properly nested parallel fork/join regions.
17. Crossing or ambiguously paired parallel regions.
18. Inclusive OR gateway (analytical deferral).
19. Empty graph.
20. Complex graph with valid forward flow and feedback edges.
+ Deterministic execution consistency.
"""

from datetime import datetime, timezone
import json
import os
import subprocess
import sys
import pytest
from src.specification.enums import (
    ClassificationCategory,
    ContainerFormat,
    InformationType,
    InputRepresentation,
    NodeType,
    ProcessingRoute,
    TimeScaleUnit,
)
from src.specification.graph_validation import (
    ValidationIssueCode,
    ValidationResult,
    ValidationSeverity,
    validate_process_graph,
)
from src.specification.process_models import (
    NominalDuration,
    NominalTiming,
    ProcessEdge,
    ProcessGraph,
    ProcessNode,
)
from src.specification.provenance import (
    FieldProvenance,
    GraphProvenance,
)

SAMPLE_SHA256 = "b" * 64


def make_provenance() -> GraphProvenance:
    return GraphProvenance(
        source_file_name="validation_test.bpmn",
        file_sha256=SAMPLE_SHA256,
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        information_type=InformationType.PROCESS_SPECIFICATION,
        processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
        ingested_at_utc=datetime.now(timezone.utc),
        extractor_engine_version="1.0.0",
    )


# -----------------------------------------------------------------------------
# Case 1: Simple linear process
# -----------------------------------------------------------------------------
def test_case_01_simple_linear_process():
    graph = ProcessGraph(graph_id="g1", name="Linear Process", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="n_start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="n_op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="n_op2", node_type=NodeType.OPERATION, name="Drilling"))
    graph.add_node(ProcessNode(node_id="n_end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="n_start", target_node_id="n_op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="n_op1", target_node_id="n_op2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="n_op2", target_node_id="n_end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True
    assert res.error_count == 0


# -----------------------------------------------------------------------------
# Case 2: Multiple start nodes
# -----------------------------------------------------------------------------
def test_case_02_multiple_start_nodes():
    graph = ProcessGraph(graph_id="g2", name="Multi-Start Assembly", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start_a", node_type=NodeType.START_EVENT, name="Raw Body"))
    graph.add_node(ProcessNode(node_id="start_b", node_type=NodeType.START_EVENT, name="Raw Bracket"))
    graph.add_node(ProcessNode(node_id="join_assy", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Bodies"))
    graph.add_node(ProcessNode(node_id="op_weld", node_type=NodeType.OPERATION, name="Weld"))
    graph.add_node(ProcessNode(node_id="end_unit", node_type=NodeType.END_EVENT, name="Finished Goods"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start_a", target_node_id="join_assy"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="start_b", target_node_id="join_assy"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="join_assy", target_node_id="op_weld"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_weld", target_node_id="end_unit"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True
    assert res.issues_by_code(ValidationIssueCode.NO_START_EVENT) == []


# -----------------------------------------------------------------------------
# Case 3: Multiple terminal nodes
# -----------------------------------------------------------------------------
def test_case_03_multiple_terminal_nodes():
    graph = ProcessGraph(graph_id="g3", name="Multi-Terminal Inspection", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="insp", node_type=NodeType.QUALITY_INSPECTION, name="Inspect"))
    graph.add_node(ProcessNode(node_id="xor", node_type=NodeType.DECISION_GATEWAY_XOR, name="Quality Gate"))
    graph.add_node(ProcessNode(node_id="end_pass", node_type=NodeType.END_EVENT, name="Warehouse"))
    graph.add_node(ProcessNode(node_id="end_scrap", node_type=NodeType.END_EVENT, name="Scrap Bin"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="insp"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="insp", target_node_id="xor"))
    graph.add_edge(ProcessEdge(
        edge_id="e3", source_node_id="xor", target_node_id="end_pass",
        route_selection_probability=FieldProvenance(normalized_value=0.95),
    ))
    graph.add_edge(ProcessEdge(
        edge_id="e4", source_node_id="xor", target_node_id="end_scrap",
        route_selection_probability=FieldProvenance(normalized_value=0.05),
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True


# -----------------------------------------------------------------------------
# Case 4: Disconnected (isolated) node
# -----------------------------------------------------------------------------
def test_case_04_disconnected_node():
    graph = ProcessGraph(graph_id="g4", name="Isolated Node Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="orphan", node_type=NodeType.OPERATION, name="Forgotten Op"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.ISOLATED_NODE)) == 1
    assert "orphan" in res.issues_by_code(ValidationIssueCode.ISOLATED_NODE)[0].node_ids


# -----------------------------------------------------------------------------
# Case 5: Node unable to reach a terminal (dead end)
# -----------------------------------------------------------------------------
def test_case_05_node_unable_to_reach_terminal():
    graph = ProcessGraph(graph_id="g5", name="Dead End Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="op_dead", node_type=NodeType.OPERATION, name="Dead End Op"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op1", target_node_id="op_dead"))
    # op_dead has incoming edge from op1, but no outgoing edge and is not an END_EVENT

    res = validate_process_graph(graph)
    assert res.is_valid is False
    dead_end_issues = res.issues_by_code(ValidationIssueCode.CANNOT_REACH_TERMINAL)
    assert len(dead_end_issues) >= 1
    assert any("op_dead" in issue.node_ids for issue in dead_end_issues)


# -----------------------------------------------------------------------------
# Case 6: Nonexistent edge endpoint
# -----------------------------------------------------------------------------
def test_case_06_nonexistent_edge_endpoint():
    graph = ProcessGraph(graph_id="g6", name="Missing Endpoint Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="ghost_node"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="ghost_node", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    endpoint_issues = res.issues_by_code(ValidationIssueCode.NONEXISTENT_ENDPOINT)
    assert len(endpoint_issues) == 2


# -----------------------------------------------------------------------------
# Case 7: Duplicate node IDs
# -----------------------------------------------------------------------------
def test_case_07_duplicate_node_ids():
    graph = ProcessGraph(graph_id="g7", name="Duplicate Node Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    # Construct node where internal ID doesn't match key or duplicate ID injected
    graph.nodes["mismatched_key"] = ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Op 1")
    graph.nodes["op1"] = ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Op 1 Duplicate")
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.DUPLICATE_NODE_ID)) >= 1


# -----------------------------------------------------------------------------
# Case 8: Duplicate edge IDs
# -----------------------------------------------------------------------------
def test_case_08_duplicate_edge_ids():
    graph = ProcessGraph(graph_id="g8", name="Duplicate Edge Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="dup_edge", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="dup_edge", source_node_id="op1", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.DUPLICATE_EDGE_ID)) == 1


# -----------------------------------------------------------------------------
# Case 9: Valid marked feedback loop
# -----------------------------------------------------------------------------
def test_case_09_valid_marked_feedback_loop():
    graph = ProcessGraph(graph_id="g9", name="Feedback Process", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="insp", node_type=NodeType.QUALITY_INSPECTION, name="Inspect"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="insp"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="insp", target_node_id="end"))
    # Valid marked feedback edge: insp -> op1. Target op1 reaches insp in forward flow.
    graph.add_edge(ProcessEdge(
        edge_id="e_rework", source_node_id="insp", target_node_id="op1",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.feedback_edge_ids == ["e_rework"]
    assert res.issues_by_code(ValidationIssueCode.UNMARKED_CYCLE_ERROR) == []


# -----------------------------------------------------------------------------
# Case 10: Unmarked cycle
# -----------------------------------------------------------------------------
def test_case_10_unmarked_cycle():
    graph = ProcessGraph(graph_id="g10", name="Unmarked Cycle Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="op2", node_type=NodeType.OPERATION, name="Deburring"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="op2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op2", target_node_id="end"))
    # Backward edge without is_feedback_loop=True creates illegal forward cycle
    graph.add_edge(ProcessEdge(edge_id="e_cycle", source_node_id="op2", target_node_id="op1", is_feedback_loop=False))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.UNMARKED_CYCLE_ERROR)) == 1


# -----------------------------------------------------------------------------
# Case 11: Marked feedback edge whose target cannot reach source
# -----------------------------------------------------------------------------
def test_case_11_marked_feedback_edge_target_cannot_reach_source():
    graph = ProcessGraph(graph_id="g11", name="Spurious Feedback Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Milling"))
    graph.add_node(ProcessNode(node_id="op2", node_type=NodeType.OPERATION, name="Deburring"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="op2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op2", target_node_id="end"))
    # Forward edge falsely marked as feedback: op1 -> op2. Target op2 cannot reach source op1 in forward flow!
    graph.add_edge(ProcessEdge(edge_id="e_bad_fb", source_node_id="op1", target_node_id="op2", is_feedback_loop=True))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.INVALID_FEEDBACK_EDGE)) == 1


# -----------------------------------------------------------------------------
# Case 12: Valid XOR gateway with complete probabilities summing to 1.0
# -----------------------------------------------------------------------------
def test_case_12_valid_xor_gateway_complete_probabilities():
    graph = ProcessGraph(graph_id="g12", name="XOR Process", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="xor", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR Split"))
    graph.add_node(ProcessNode(node_id="op_a", node_type=NodeType.OPERATION, name="Route A"))
    graph.add_node(ProcessNode(node_id="op_b", node_type=NodeType.OPERATION, name="Route B"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor"))
    graph.add_edge(ProcessEdge(
        edge_id="e_a", source_node_id="xor", target_node_id="op_a",
        route_selection_probability=FieldProvenance(normalized_value=0.7),
    ))
    graph.add_edge(ProcessEdge(
        edge_id="e_b", source_node_id="xor", target_node_id="op_b",
        route_selection_probability=FieldProvenance(normalized_value=0.3),
    ))
    graph.add_edge(ProcessEdge(edge_id="e_a_end", source_node_id="op_a", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e_b_end", source_node_id="op_b", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.issues_by_code(ValidationIssueCode.PROBABILITY_SUM_ERROR) == []
    assert res.issues_by_code(ValidationIssueCode.PARTIAL_PROBABILITY_ERROR) == []


# -----------------------------------------------------------------------------
# Case 13: XOR gateway with partial probabilities
# -----------------------------------------------------------------------------
def test_case_13_xor_gateway_partial_probabilities():
    graph = ProcessGraph(graph_id="g13", name="XOR Partial", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="xor", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR Split"))
    graph.add_node(ProcessNode(node_id="op_a", node_type=NodeType.OPERATION, name="Route A"))
    graph.add_node(ProcessNode(node_id="op_b", node_type=NodeType.OPERATION, name="Route B"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor"))
    # One branch has probability, other does not
    graph.add_edge(ProcessEdge(
        edge_id="e_a", source_node_id="xor", target_node_id="op_a",
        route_selection_probability=FieldProvenance(normalized_value=0.6),
    ))
    graph.add_edge(ProcessEdge(edge_id="e_b", source_node_id="xor", target_node_id="op_b"))
    graph.add_edge(ProcessEdge(edge_id="e_a_end", source_node_id="op_a", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e_b_end", source_node_id="op_b", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.PARTIAL_PROBABILITY_ERROR)) == 1


# -----------------------------------------------------------------------------
# Case 14: XOR gateway whose probabilities do not sum to 1.0
# -----------------------------------------------------------------------------
def test_case_14_xor_gateway_probabilities_do_not_sum_to_one():
    graph = ProcessGraph(graph_id="g14", name="XOR Bad Sum", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="xor", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR Split"))
    graph.add_node(ProcessNode(node_id="op_a", node_type=NodeType.OPERATION, name="Route A"))
    graph.add_node(ProcessNode(node_id="op_b", node_type=NodeType.OPERATION, name="Route B"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor"))
    # Sum = 0.6 + 0.6 = 1.2
    graph.add_edge(ProcessEdge(
        edge_id="e_a", source_node_id="xor", target_node_id="op_a",
        route_selection_probability=FieldProvenance(normalized_value=0.6),
    ))
    graph.add_edge(ProcessEdge(
        edge_id="e_b", source_node_id="xor", target_node_id="op_b",
        route_selection_probability=FieldProvenance(normalized_value=0.6),
    ))
    graph.add_edge(ProcessEdge(edge_id="e_a_end", source_node_id="op_a", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e_b_end", source_node_id="op_b", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.PROBABILITY_SUM_ERROR)) == 1


# -----------------------------------------------------------------------------
# Case 15: Valid parallel fork/join
# -----------------------------------------------------------------------------
def test_case_15_valid_parallel_fork_join():
    graph = ProcessGraph(graph_id="g15", name="Parallel Flow", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="branch_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="join", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert len(res.fork_join_pairs) == 1
    assert res.fork_join_pairs[0].fork_node_id == "fork"
    assert res.fork_join_pairs[0].join_node_id == "join"
    assert res.fork_join_pairs[0].branch_count == 2


# -----------------------------------------------------------------------------
# Case 16: Properly nested parallel fork/join regions
# -----------------------------------------------------------------------------
def test_case_16_properly_nested_parallel_fork_join():
    graph = ProcessGraph(graph_id="g16", name="Nested Parallel", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork_outer", node_type=NodeType.PARALLEL_FORK_AND, name="Outer Fork"))
    graph.add_node(ProcessNode(node_id="op_outer_a", node_type=NodeType.OPERATION, name="Outer A"))
    # Inner parallel block inside branch B
    graph.add_node(ProcessNode(node_id="fork_inner", node_type=NodeType.PARALLEL_FORK_AND, name="Inner Fork"))
    graph.add_node(ProcessNode(node_id="op_inner_b1", node_type=NodeType.OPERATION, name="Inner B1"))
    graph.add_node(ProcessNode(node_id="op_inner_b2", node_type=NodeType.OPERATION, name="Inner B2"))
    graph.add_node(ProcessNode(node_id="join_inner", node_type=NodeType.PARALLEL_JOIN_AND, name="Inner Join"))
    # Joins into outer join
    graph.add_node(ProcessNode(node_id="join_outer", node_type=NodeType.PARALLEL_JOIN_AND, name="Outer Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork_outer"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork_outer", target_node_id="op_outer_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork_outer", target_node_id="fork_inner"))
    # Inner branches
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="fork_inner", target_node_id="op_inner_b1"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="fork_inner", target_node_id="op_inner_b2"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="op_inner_b1", target_node_id="join_inner"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="op_inner_b2", target_node_id="join_inner"))
    # Connect to outer join
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="op_outer_a", target_node_id="join_outer"))
    graph.add_edge(ProcessEdge(edge_id="e9", source_node_id="join_inner", target_node_id="join_outer"))
    graph.add_edge(ProcessEdge(edge_id="e10", source_node_id="join_outer", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert len(res.fork_join_pairs) == 2
    pair_map = {p.fork_node_id: p.join_node_id for p in res.fork_join_pairs}
    assert pair_map["fork_inner"] == "join_inner"
    assert pair_map["fork_outer"] == "join_outer"


# -----------------------------------------------------------------------------
# Case 17: Crossing or ambiguously paired parallel regions
# -----------------------------------------------------------------------------
def test_case_17_crossing_or_ambiguously_paired_parallel_regions():
    graph = ProcessGraph(graph_id="g17", name="Crossing Parallel", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="branch_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="join", target_node_id="end"))

    # Illegal exit bypassing join from internal node branch_a directly to end!
    graph.add_edge(ProcessEdge(edge_id="e_bypass", source_node_id="branch_a", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR)) >= 1


# -----------------------------------------------------------------------------
# Case 18: Inclusive OR gateway (analytical deferral)
# -----------------------------------------------------------------------------
def test_case_18_inclusive_or_gateway():
    graph = ProcessGraph(graph_id="g18", name="OR Process", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="or_split", node_type=NodeType.INCLUSIVE_GATEWAY_OR, name="OR Split"))
    graph.add_node(ProcessNode(node_id="op_a", node_type=NodeType.OPERATION, name="Op A"))
    graph.add_node(ProcessNode(node_id="op_b", node_type=NodeType.OPERATION, name="Op B"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="or_split"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="or_split", target_node_id="op_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="or_split", target_node_id="op_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_a", target_node_id="end"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="op_b", target_node_id="end"))

    res = validate_process_graph(graph)
    # Structurally valid (no errors), but WARNING raised and is_analytically_eligible is False!
    assert res.is_valid is True
    assert res.is_analytically_eligible is False
    assert len(res.issues_by_code(ValidationIssueCode.UNSUPPORTED_GATEWAY_TYPE)) == 1
    assert res.issues_by_code(ValidationIssueCode.UNSUPPORTED_GATEWAY_TYPE)[0].severity == ValidationSeverity.WARNING


# -----------------------------------------------------------------------------
# Case 19: Empty or incomplete graph
# -----------------------------------------------------------------------------
def test_case_19_empty_or_incomplete_graph():
    graph = ProcessGraph(graph_id="g19", name="Empty Graph", provenance=make_provenance())
    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert len(res.issues_by_code(ValidationIssueCode.EMPTY_GRAPH)) == 1


# -----------------------------------------------------------------------------
# Case 20: Complex graph with both valid forward flow and valid feedback edges
# -----------------------------------------------------------------------------
def test_case_20_graph_with_valid_forward_flow_and_feedback():
    graph = ProcessGraph(graph_id="g20", name="Full Hybrid Process", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Laser Cut"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="sub_a", node_type=NodeType.OPERATION, name="Drill Tap"))
    graph.add_node(ProcessNode(node_id="sub_b", node_type=NodeType.OPERATION, name="Form Bracket"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="insp", node_type=NodeType.QUALITY_INSPECTION, name="Final NDT Inspection"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="Warehouse Finished Goods"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="sub_a"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="fork", target_node_id="sub_b"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="sub_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="sub_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="join", target_node_id="insp"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="insp", target_node_id="end"))

    # Valid rework feedback loop from inspection back to sub_a
    graph.add_edge(ProcessEdge(
        edge_id="e_rework_a", source_node_id="insp", target_node_id="sub_a",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True
    assert res.feedback_edge_ids == ["e_rework_a"]
    assert len(res.fork_join_pairs) == 1
    assert res.fork_join_pairs[0].fork_node_id == "fork"
    assert res.fork_join_pairs[0].join_node_id == "join"


# -----------------------------------------------------------------------------
# Case 21: Deterministic results verification
# -----------------------------------------------------------------------------
def test_case_21_deterministic_results():
    """Verify that running validate_process_graph repeatedly produces identical results."""
    # Build graph with multiple features: parallel flow, XOR, feedback edge, warnings
    graph = ProcessGraph(graph_id="g21", name="Deterministic Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="b1", node_type=NodeType.OPERATION, name="Branch 1"))
    graph.add_node(ProcessNode(node_id="b2", node_type=NodeType.OPERATION, name="Branch 2"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="or_gate", node_type=NodeType.INCLUSIVE_GATEWAY_OR, name="OR Gate"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="b1"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="b2"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="b1", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="b2", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="join", target_node_id="or_gate"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="or_gate", target_node_id="end"))

    runs = [validate_process_graph(graph) for _ in range(5)]
    baseline = runs[0]

    for run in runs[1:]:
        assert run.is_valid == baseline.is_valid
        assert run.is_analytically_eligible == baseline.is_analytically_eligible
        assert [i.issue_code for i in run.issues] == [i.issue_code for i in baseline.issues]
        assert [i.message for i in run.issues] == [i.message for i in baseline.issues]
        assert run.fork_join_pairs == baseline.fork_join_pairs
        assert run.feedback_edge_ids == baseline.feedback_edge_ids


# -----------------------------------------------------------------------------
# Case 22: Sequential parallel regions
# -----------------------------------------------------------------------------
def test_case_22_sequential_parallel_regions():
    """Verify that multiple sequential parallel regions (Fork1/Join1 -> Fork2/Join2) are valid."""
    graph = ProcessGraph(graph_id="g22", name="Sequential Parallel", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    # Region 1
    graph.add_node(ProcessNode(node_id="fork1", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 1"))
    graph.add_node(ProcessNode(node_id="op1_a", node_type=NodeType.OPERATION, name="Op 1A"))
    graph.add_node(ProcessNode(node_id="op1_b", node_type=NodeType.OPERATION, name="Op 1B"))
    graph.add_node(ProcessNode(node_id="join1", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 1"))
    # Intermediate Op
    graph.add_node(ProcessNode(node_id="op_mid", node_type=NodeType.OPERATION, name="Op Mid"))
    # Region 2
    graph.add_node(ProcessNode(node_id="fork2", node_type=NodeType.PARALLEL_FORK_AND, name="Fork 2"))
    graph.add_node(ProcessNode(node_id="op2_a", node_type=NodeType.OPERATION, name="Op 2A"))
    graph.add_node(ProcessNode(node_id="op2_b", node_type=NodeType.OPERATION, name="Op 2B"))
    graph.add_node(ProcessNode(node_id="join2", node_type=NodeType.PARALLEL_JOIN_AND, name="Join 2"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork1", target_node_id="op1_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork1", target_node_id="op1_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op1_a", target_node_id="join1"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="op1_b", target_node_id="join1"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="join1", target_node_id="op_mid"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="op_mid", target_node_id="fork2"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="fork2", target_node_id="op2_a"))
    graph.add_edge(ProcessEdge(edge_id="e9", source_node_id="fork2", target_node_id="op2_b"))
    graph.add_edge(ProcessEdge(edge_id="e10", source_node_id="op2_a", target_node_id="join2"))
    graph.add_edge(ProcessEdge(edge_id="e11", source_node_id="op2_b", target_node_id="join2"))
    graph.add_edge(ProcessEdge(edge_id="e12", source_node_id="join2", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.error_count == 0
    assert len(res.fork_join_pairs) == 2
    pair_map = {p.fork_node_id: p.join_node_id for p in res.fork_join_pairs}
    assert pair_map["fork1"] == "join1"
    assert pair_map["fork2"] == "join2"


# -----------------------------------------------------------------------------
# Case 23: Inter-branch cross-edge rejection (Correction P1)
# -----------------------------------------------------------------------------
def test_case_23_inter_branch_cross_edge_rejected():
    """Verify that an edge jumping from one concurrent parallel branch into another is rejected."""
    graph = ProcessGraph(graph_id="g23", name="Cross-Edge Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="a1", node_type=NodeType.OPERATION, name="Branch A1"))
    graph.add_node(ProcessNode(node_id="a2", node_type=NodeType.OPERATION, name="Branch A2"))
    graph.add_node(ProcessNode(node_id="b1", node_type=NodeType.OPERATION, name="Branch B1"))
    graph.add_node(ProcessNode(node_id="b2", node_type=NodeType.OPERATION, name="Branch B2"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="a1"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="b1"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="a1", target_node_id="a2"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="b1", target_node_id="b2"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="a2", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="b2", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="join", target_node_id="end"))

    # Illegal forward cross-edge from Branch A1 to Branch B2!
    graph.add_edge(ProcessEdge(edge_id="e_cross", source_node_id="a1", target_node_id="b2"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    cross_issues = res.issues_by_code(ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR)
    assert len(cross_issues) >= 1
    issue = cross_issues[0]
    assert "e_cross" in issue.edge_ids or any("e_cross" in iss.edge_ids for iss in cross_issues)
    assert "a1" in issue.node_ids
    assert "b2" in issue.node_ids


# -----------------------------------------------------------------------------
# Case 24: Ordinary operation used as implicit join rejected (Correction P1)
# -----------------------------------------------------------------------------
def test_case_24_ordinary_operation_implicit_join_rejected():
    """Verify that parallel branches merging at an ordinary operation without an explicit join are rejected."""
    graph = ProcessGraph(graph_id="g24", name="Implicit Join Graph", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    # Ordinary operation used as convergence point instead of PARALLEL_JOIN_AND
    graph.add_node(ProcessNode(node_id="op_merge", node_type=NodeType.OPERATION, name="Ordinary Merge"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="branch_a", target_node_id="op_merge"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_b", target_node_id="op_merge"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="op_merge", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    unpaired_issues = res.issues_by_code(ValidationIssueCode.UNPAIRED_PARALLEL_GATEWAY)
    assert len(unpaired_issues) >= 1
    assert any("op_merge" in iss.message or "op_merge" in iss.node_ids for iss in unpaired_issues)


# -----------------------------------------------------------------------------
# Case 25: Independent terminal branches remain valid (Correction P1)
# -----------------------------------------------------------------------------
def test_case_25_independent_terminal_branches_valid():
    """Verify that a parallel fork without a join is valid when each branch terminates at independent END_EVENTs."""
    graph = ProcessGraph(graph_id="g25", name="Independent Terminals", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="end_a", node_type=NodeType.END_EVENT, name="Terminal A"))
    graph.add_node(ProcessNode(node_id="end_b", node_type=NodeType.END_EVENT, name="Terminal B"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="branch_a", target_node_id="end_a"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_b", target_node_id="end_b"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.error_count == 0
    assert res.issues_by_code(ValidationIssueCode.UNPAIRED_PARALLEL_GATEWAY) == []


# -----------------------------------------------------------------------------
# Case 26: Branches converging at shared ordinary operation rejected
# -----------------------------------------------------------------------------
def test_case_26_branches_converging_at_shared_operation_rejected():
    """Verify that branches converging at an ordinary operation before an explicit join are rejected."""
    graph = ProcessGraph(graph_id="g26", name="Shared Op Convergence", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="op_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="op_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="op_shared", node_type=NodeType.OPERATION, name="Shared Intermediate"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="op_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="op_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="op_a", target_node_id="op_shared"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="op_b", target_node_id="op_shared"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="op_shared", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="join", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    # op_shared violates SESE branch disjointness / join in-degree
    errors = [i.issue_code for i in res.issues if i.severity == ValidationSeverity.ERROR]
    assert (
        ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR in errors
        or ValidationIssueCode.PARALLEL_JOIN_INVALID_DEGREE in errors
    )


# -----------------------------------------------------------------------------
# Case 27: Candidate join selection is deterministic (Correction P2)
# -----------------------------------------------------------------------------
def test_case_27_candidate_join_selection_deterministic():
    """Verify candidate join selection produces identical pairings regardless of node declaration order."""
    def build_graph(reversed_nodes: bool) -> ProcessGraph:
        g = ProcessGraph(graph_id="g27", name="Determinism Test", provenance=make_provenance())
        node_list = [
            ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"),
            ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"),
            ProcessNode(node_id="b_alpha", node_type=NodeType.OPERATION, name="Branch Alpha"),
            ProcessNode(node_id="b_beta", node_type=NodeType.OPERATION, name="Branch Beta"),
            ProcessNode(node_id="join_z", node_type=NodeType.PARALLEL_JOIN_AND, name="Join Z"),
            ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"),
        ]
        if reversed_nodes:
            node_list.reverse()
        for n in node_list:
            g.add_node(n)

        g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
        g.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="b_alpha"))
        g.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="b_beta"))
        g.add_edge(ProcessEdge(edge_id="e4", source_node_id="b_alpha", target_node_id="join_z"))
        g.add_edge(ProcessEdge(edge_id="e5", source_node_id="b_beta", target_node_id="join_z"))
        g.add_edge(ProcessEdge(edge_id="e6", source_node_id="join_z", target_node_id="end"))
        return g

    res_normal = validate_process_graph(build_graph(reversed_nodes=False))
    res_reversed = validate_process_graph(build_graph(reversed_nodes=True))

    assert res_normal.is_valid is True
    assert res_reversed.is_valid is True
    assert res_normal.fork_join_pairs == res_reversed.fork_join_pairs
    assert res_normal.fork_join_pairs[0].fork_node_id == "fork"
    assert res_normal.fork_join_pairs[0].join_node_id == "join_z"


# -----------------------------------------------------------------------------
# Case 28: Validation issue ordering is deterministic (Correction P2)
# -----------------------------------------------------------------------------
def test_case_28_validation_issue_ordering_deterministic():
    """Verify that multiple validation issues are returned in an identical, stable order."""
    def build_buggy_graph() -> ProcessGraph:
        g = ProcessGraph(graph_id="g28", name="Buggy Graph", provenance=make_provenance())
        g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
        g.add_node(ProcessNode(node_id="xor", node_type=NodeType.DECISION_GATEWAY_XOR, name="XOR Gate"))
        g.add_node(ProcessNode(node_id="orphan_a", node_type=NodeType.OPERATION, name="Orphan A"))
        g.add_node(ProcessNode(node_id="orphan_b", node_type=NodeType.OPERATION, name="Orphan B"))
        g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

        g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="xor"))
        # Partial probabilities on XOR
        g.add_edge(ProcessEdge(
            edge_id="e2", source_node_id="xor", target_node_id="end",
            route_selection_probability=FieldProvenance(normalized_value=0.5),
        ))
        g.add_edge(ProcessEdge(edge_id="e3", source_node_id="xor", target_node_id="end"))
        return g

    runs = [validate_process_graph(build_buggy_graph()) for _ in range(10)]
    baseline_codes = [i.issue_code for i in runs[0].issues]
    baseline_messages = [i.message for i in runs[0].issues]

    for run in runs[1:]:
        assert [i.issue_code for i in run.issues] == baseline_codes
        assert [i.message for i in run.issues] == baseline_messages


# -----------------------------------------------------------------------------
# Case 29: Feedback edge escaping parallel branch to pre-fork ancestor rejected (Correction P3)
# -----------------------------------------------------------------------------
def test_case_29_feedback_edge_escaping_parallel_branch_rejected():
    """Verify feedback edge escaping an active parallel branch to a pre-fork ancestor is rejected."""
    graph = ProcessGraph(graph_id="g29", name="Escaping Feedback", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op_pre", node_type=NodeType.OPERATION, name="Pre-Fork Op"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_pre"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_pre", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="branch_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="join", target_node_id="end"))

    # Illegal feedback edge escaping Branch A back to pre-fork ancestor op_pre!
    graph.add_edge(ProcessEdge(
        edge_id="e_fb_escape", source_node_id="branch_a", target_node_id="op_pre",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    boundary_issues = res.issues_by_code(ValidationIssueCode.FEEDBACK_CROSSES_PARALLEL_BOUNDARY)
    assert len(boundary_issues) == 1
    assert "e_fb_escape" in boundary_issues[0].edge_ids
    assert "branch_a" in boundary_issues[0].node_ids
    assert "op_pre" in boundary_issues[0].node_ids


# -----------------------------------------------------------------------------
# Case 30: Feedback edge crossing parallel branches rejected (Correction P3)
# -----------------------------------------------------------------------------
def test_case_30_feedback_edge_crossing_parallel_branches_rejected():
    """Verify feedback edge crossing from one parallel branch into another concurrent branch is rejected."""
    graph = ProcessGraph(graph_id="g30", name="Cross-Branch Feedback", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="branch_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="join", target_node_id="end"))

    # Illegal feedback edge crossing from Branch A into concurrent Branch B!
    graph.add_edge(ProcessEdge(
        edge_id="e_fb_cross", source_node_id="branch_a", target_node_id="branch_b",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is False
    boundary_issues = res.issues_by_code(ValidationIssueCode.FEEDBACK_CROSSES_PARALLEL_BOUNDARY)
    invalid_issues = res.issues_by_code(ValidationIssueCode.INVALID_FEEDBACK_EDGE)
    assert len(boundary_issues) >= 1 or len(invalid_issues) >= 1


# -----------------------------------------------------------------------------
# Case 31: Legitimate feedback loop within single branch is valid (Correction P3)
# -----------------------------------------------------------------------------
def test_case_31_feedback_edge_within_single_branch_valid():
    """Verify that a feedback loop strictly contained within one parallel branch is valid."""
    graph = ProcessGraph(graph_id="g31", name="Internal Branch Loop", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="a1", node_type=NodeType.OPERATION, name="Branch A1"))
    graph.add_node(ProcessNode(node_id="a2", node_type=NodeType.OPERATION, name="Branch A2 Rework Check"))
    graph.add_node(ProcessNode(node_id="b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="a1"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="b"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="a1", target_node_id="a2"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="a2", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="join", target_node_id="end"))

    # Valid internal rework feedback loop within Branch A: a2 -> a1
    graph.add_edge(ProcessEdge(
        edge_id="e_fb_internal", source_node_id="a2", target_node_id="a1",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.error_count == 0
    assert res.feedback_edge_ids == ["e_fb_internal"]
    assert res.issues_by_code(ValidationIssueCode.FEEDBACK_CROSSES_PARALLEL_BOUNDARY) == []


# -----------------------------------------------------------------------------
# Case 32: Legitimate feedback loop outside parallel regions is valid (Correction P3)
# -----------------------------------------------------------------------------
def test_case_32_feedback_edge_outside_parallel_regions_valid():
    """Verify that a feedback loop outside of any parallel region remains valid."""
    graph = ProcessGraph(graph_id="g32", name="Outside Parallel Loop", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op_pre1", node_type=NodeType.OPERATION, name="Prep 1"))
    graph.add_node(ProcessNode(node_id="op_pre2", node_type=NodeType.OPERATION, name="Prep 2"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_pre1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_pre1", target_node_id="op_pre2"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_pre2", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="fork", target_node_id="a"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="fork", target_node_id="b"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="join", target_node_id="end"))

    # Valid loop outside parallel region: op_pre2 -> op_pre1
    graph.add_edge(ProcessEdge(
        edge_id="e_fb_pre", source_node_id="op_pre2", target_node_id="op_pre1",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.error_count == 0
    assert res.feedback_edge_ids == ["e_fb_pre"]


# -----------------------------------------------------------------------------
# Case 33: Valid forward flow plus valid feedback remains valid
# -----------------------------------------------------------------------------
def test_case_33_valid_forward_flow_plus_valid_feedback():
    """Verify that a complex graph with parallel regions, sequential steps, and valid feedback is accepted."""
    graph = ProcessGraph(graph_id="g33", name="Hybrid Valid", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op_prep", node_type=NodeType.OPERATION, name="Prep"))
    graph.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
    graph.add_node(ProcessNode(node_id="branch_a", node_type=NodeType.OPERATION, name="Branch A"))
    graph.add_node(ProcessNode(node_id="branch_b", node_type=NodeType.OPERATION, name="Branch B"))
    graph.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
    graph.add_node(ProcessNode(node_id="insp", node_type=NodeType.QUALITY_INSPECTION, name="Inspect"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op_prep"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op_prep", target_node_id="fork"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="branch_a"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="fork", target_node_id="branch_b"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="branch_a", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="branch_b", target_node_id="join"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="join", target_node_id="insp"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="insp", target_node_id="end"))

    # Valid loop after join back to op_prep (outer loop around entire parallel block)
    graph.add_edge(ProcessEdge(
        edge_id="e_fb_outer", source_node_id="insp", target_node_id="op_prep",
        is_feedback_loop=True,
    ))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True
    assert res.feedback_edge_ids == ["e_fb_outer"]
    assert len(res.fork_join_pairs) == 1


# -----------------------------------------------------------------------------
# Case 34: Nested parallel structures not falsely rejected (Correction P1/P2)
# -----------------------------------------------------------------------------
def test_case_34_nested_parallel_structures_not_falsely_rejected():
    """Verify that deeply nested parallel regions are not falsely flagged by cross-edge checks."""
    graph = ProcessGraph(graph_id="g34", name="Deep Nested", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="f_out", node_type=NodeType.PARALLEL_FORK_AND, name="Outer Fork"))
    graph.add_node(ProcessNode(node_id="out_a", node_type=NodeType.OPERATION, name="Outer A"))
    # Inner region in Branch B
    graph.add_node(ProcessNode(node_id="f_in", node_type=NodeType.PARALLEL_FORK_AND, name="Inner Fork"))
    graph.add_node(ProcessNode(node_id="in_b1", node_type=NodeType.OPERATION, name="Inner B1"))
    graph.add_node(ProcessNode(node_id="in_b2", node_type=NodeType.OPERATION, name="Inner B2"))
    graph.add_node(ProcessNode(node_id="j_in", node_type=NodeType.PARALLEL_JOIN_AND, name="Inner Join"))
    graph.add_node(ProcessNode(node_id="j_out", node_type=NodeType.PARALLEL_JOIN_AND, name="Outer Join"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="f_out"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="f_out", target_node_id="out_a"))
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="f_out", target_node_id="f_in"))
    graph.add_edge(ProcessEdge(edge_id="e4", source_node_id="f_in", target_node_id="in_b1"))
    graph.add_edge(ProcessEdge(edge_id="e5", source_node_id="f_in", target_node_id="in_b2"))
    graph.add_edge(ProcessEdge(edge_id="e6", source_node_id="in_b1", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e7", source_node_id="in_b2", target_node_id="j_in"))
    graph.add_edge(ProcessEdge(edge_id="e8", source_node_id="out_a", target_node_id="j_out"))
    graph.add_edge(ProcessEdge(edge_id="e9", source_node_id="j_in", target_node_id="j_out"))
    graph.add_edge(ProcessEdge(edge_id="e10", source_node_id="j_out", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.error_count == 0
    assert len(res.fork_join_pairs) == 2
    pair_map = {p.fork_node_id: p.join_node_id for p in res.fork_join_pairs}
    assert pair_map["f_in"] == "j_in"
    assert pair_map["f_out"] == "j_out"
    assert res.issues_by_code(ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR) == []


# -----------------------------------------------------------------------------
# Case 35: Multi-PYTHONHASHSEED Subprocess Determinism Test (Correction P2)
# -----------------------------------------------------------------------------
def test_case_35_subprocess_pythonhashseed_determinism():
    """Verify that validate_process_graph yields byte-identical output across multiple PYTHONHASHSEED values."""
    snippet = r'''
import json
import sys
from datetime import datetime, timezone
from src.specification.enums import (
    NodeType, ContainerFormat, InputRepresentation, InformationType, ProcessingRoute
)
from src.specification.graph_validation import validate_process_graph
from src.specification.process_models import ProcessGraph, ProcessNode, ProcessEdge
from src.specification.provenance import GraphProvenance

prov = GraphProvenance(
    source_file_name="hashseed_test.bpmn",
    file_sha256="c" * 64,
    container_format=ContainerFormat.BPMN_XML,
    input_representation=InputRepresentation.VECTOR_DIAGRAM,
    information_type=InformationType.PROCESS_SPECIFICATION,
    processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
    ingested_at_utc=datetime.now(timezone.utc),
    extractor_engine_version="1.0.0",
)

g = ProcessGraph(graph_id="g_hash", name="Hashseed Graph", provenance=prov)
g.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
g.add_node(ProcessNode(node_id="fork", node_type=NodeType.PARALLEL_FORK_AND, name="Fork"))
g.add_node(ProcessNode(node_id="b1", node_type=NodeType.OPERATION, name="Branch 1"))
g.add_node(ProcessNode(node_id="b2", node_type=NodeType.OPERATION, name="Branch 2"))
g.add_node(ProcessNode(node_id="join", node_type=NodeType.PARALLEL_JOIN_AND, name="Join"))
g.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

g.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="fork"))
g.add_edge(ProcessEdge(edge_id="e2", source_node_id="fork", target_node_id="b1"))
g.add_edge(ProcessEdge(edge_id="e3", source_node_id="fork", target_node_id="b2"))
g.add_edge(ProcessEdge(edge_id="e4", source_node_id="b1", target_node_id="join"))
g.add_edge(ProcessEdge(edge_id="e5", source_node_id="b2", target_node_id="join"))
g.add_edge(ProcessEdge(edge_id="e6", source_node_id="join", target_node_id="end"))

res = validate_process_graph(g)
out = {
    "is_valid": res.is_valid,
    "pairs": [(p.fork_node_id, p.join_node_id, p.branch_count) for p in res.fork_join_pairs],
    "issues": [(i.issue_code.value, i.message) for i in res.issues],
}
print(json.dumps(out, sort_keys=True))
'''
    hash_seeds = ["0", "42", "12345", "999999"]
    outputs = []

    for seed in hash_seeds:
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = seed
        result = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        outputs.append(result.stdout.strip())

    # All outputs must be exactly identical
    assert len(outputs) == 4
    for out in outputs[1:]:
        assert out == outputs[0], f"Hashseed variance detected: {out} != {outputs[0]}"


# -----------------------------------------------------------------------------
# WP-A Tests: Post-Construction Invariant Corruption & Exception Eligibility
# -----------------------------------------------------------------------------
def test_wp_a_post_construction_mutation_corruption_caught_by_graph_validation():
    """Mutating ProcessEdge buffer_time invariants post-init must fail graph validation with INVALID_TIMING_INVARIANT."""
    from src.specification.enums import BufferEpistemicState, TimeScaleUnit
    from src.specification.process_models import NominalDuration

    graph = ProcessGraph(graph_id="g_mut_corr", name="Post-Init Corruption", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Op 1"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    edge_corrupted_prov = ProcessEdge(
        edge_id="e1",
        source_node_id="start",
        target_node_id="op1",
        buffer_time=NominalDuration(declared_value=10.0, declared_unit=TimeScaleUnit.SECONDS),
        buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
    )
    edge_corrupted_unk = ProcessEdge(
        edge_id="e2",
        source_node_id="op1",
        target_node_id="end",
        buffer_time=None,
        buffer_time_epistemic_state=BufferEpistemicState.UNKNOWN,
    )
    # Post-construction corruption bypassing __init__
    edge_corrupted_prov.buffer_time = None
    edge_corrupted_unk.buffer_time = NominalDuration(declared_value=5.0, declared_unit=TimeScaleUnit.SECONDS)

    graph.add_edge(edge_corrupted_prov)
    graph.add_edge(edge_corrupted_unk)

    res = validate_process_graph(graph)
    assert res.is_valid is False
    assert res.is_analytically_eligible is False
    inv_issues = res.issues_by_code(ValidationIssueCode.INVALID_TIMING_INVARIANT)
    assert len(inv_issues) == 2
    assert all(i.severity == ValidationSeverity.ERROR for i in inv_issues)


def test_wp_a_provisional_exception_edge_structurally_valid_but_ineligible():
    """Provisional exception edges must preserve is_valid=True while blocking analytical eligibility."""
    graph = ProcessGraph(graph_id="g_exc_edge", name="Boundary Exception Path", provenance=make_provenance())
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Machining"))
    graph.add_node(ProcessNode(node_id="op_err", node_type=NodeType.OPERATION, name="Scrap Handling"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="end"))
    graph.add_edge(
        ProcessEdge(
            edge_id="e_exc",
            source_node_id="op1",
            target_node_id="op_err",
            metadata={"is_provisional_exception_edge": True, "boundary_event_id": "Boundary_1"},
        )
    )
    graph.add_edge(ProcessEdge(edge_id="e3", source_node_id="op_err", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is False
    exc_issues = res.issues_by_code(ValidationIssueCode.PROVISIONAL_EXCEPTION_EDGE)
    assert len(exc_issues) == 1
    assert exc_issues[0].severity == ValidationSeverity.WARNING
    assert res.issues_by_code(ValidationIssueCode.UNSUPPORTED_GATEWAY_TYPE) == []


def test_wp_a_informational_metadata_only_preserves_validity_and_eligibility():
    """Graphs without blocking constructs remain structurally valid and analytically eligible."""
    graph = ProcessGraph(
        graph_id="g_info_only",
        name="Advisory Metadata Graph",
        provenance=make_provenance(),
        metadata={"bpsim_2_0_preserved_subtrees": ["<bpsim2:Scenario id='Other'/>"]},
    )
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="op1", node_type=NodeType.OPERATION, name="Assembly"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))
    graph.add_edge(ProcessEdge(edge_id="e1", source_node_id="start", target_node_id="op1"))
    graph.add_edge(ProcessEdge(edge_id="e2", source_node_id="op1", target_node_id="end"))

    res = validate_process_graph(graph)
    assert res.is_valid is True
    assert res.is_analytically_eligible is True
    assert res.issues == []
