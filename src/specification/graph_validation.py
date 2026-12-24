r"""Deterministic structural and control-flow validation engine for canonical ProcessGraph.

Implements SE-AI-VSM Phase 0.5 Graph Validation Architecture:
- Structural integrity: unique non-blank IDs, valid endpoint references, start/terminal semantics.
- Forward DAG & Feedback Loop Separation:
  - An edge is a feedback edge if and only if is_feedback_loop=True.
  - Forward flow G_fwd = (V, E \ E_feedback) must be an acyclic directed graph (DAG).
  - Rejects all unmarked cycles.
  - For every marked feedback edge (S -> T), verifies that target T can reach source S in G_fwd.
- Gateway Validation:
  - XOR Gateways: branches must either all specify route probabilities summing to 1.0 (within 1e-4) or none.
  - Parallel Gateways: strictly pairs AND-Forks with AND-Joins in well-structured Single-Entry Single-Exit
    (SESE) blocks. Supports proper nesting; rejects crossing or overlapping parallel branches.
  - Inclusive OR Gateways: identified and flagged as UNSUPPORTED_GATEWAY_TYPE (Phase 1 analytical deferral).
- Non-destructive: Never modifies, repairs, deletes, or mutates the input graph.
"""

from __future__ import annotations
from collections import defaultdict, deque
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, ConfigDict, Field

from src.specification.enums import BufferEpistemicState, NodeType
from src.specification.process_models import (
    ProcessEdge,
    ProcessGraph,
    ProcessNode,
    resolve_effective_buffer_state,
)


class ValidationSeverity(str, Enum):
    """Severity classification for validation findings."""
    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class ValidationIssueCode(str, Enum):
    """Stable, machine-readable issue codes for graph validation."""
    # Structural integrity
    EMPTY_GRAPH = "EMPTY_GRAPH"
    EMPTY_IDENTIFIER = "EMPTY_IDENTIFIER"
    DUPLICATE_NODE_ID = "DUPLICATE_NODE_ID"
    DUPLICATE_EDGE_ID = "DUPLICATE_EDGE_ID"
    NONEXISTENT_ENDPOINT = "NONEXISTENT_ENDPOINT"
    SELF_LOOP_NOT_FEEDBACK = "SELF_LOOP_NOT_FEEDBACK"

    # Start & Terminal Semantics
    NO_START_EVENT = "NO_START_EVENT"
    NO_END_EVENT = "NO_END_EVENT"
    START_WITH_INCOMING_EDGES = "START_WITH_INCOMING_EDGES"
    START_WITHOUT_OUTGOING_EDGES = "START_WITHOUT_OUTGOING_EDGES"
    END_WITHOUT_INCOMING_EDGES = "END_WITHOUT_INCOMING_EDGES"
    END_WITH_OUTGOING_EDGES = "END_WITH_OUTGOING_EDGES"
    ISOLATED_NODE = "ISOLATED_NODE"

    # Reachability & Co-reachability
    UNREACHABLE_FROM_START = "UNREACHABLE_FROM_START"
    CANNOT_REACH_TERMINAL = "CANNOT_REACH_TERMINAL"

    # Forward DAG & Feedback Loops
    UNMARKED_CYCLE_ERROR = "UNMARKED_CYCLE_ERROR"
    INVALID_FEEDBACK_EDGE = "INVALID_FEEDBACK_EDGE"
    FEEDBACK_CROSSES_PARALLEL_BOUNDARY = "FEEDBACK_CROSSES_PARALLEL_BOUNDARY"

    # XOR Gateways
    XOR_INVALID_OUT_DEGREE = "XOR_INVALID_OUT_DEGREE"
    PARTIAL_PROBABILITY_ERROR = "PARTIAL_PROBABILITY_ERROR"
    PROBABILITY_SUM_ERROR = "PROBABILITY_SUM_ERROR"

    # Parallel Gateways & SESE
    PARALLEL_FORK_INVALID_DEGREE = "PARALLEL_FORK_INVALID_DEGREE"
    PARALLEL_JOIN_INVALID_DEGREE = "PARALLEL_JOIN_INVALID_DEGREE"
    UNPAIRED_PARALLEL_GATEWAY = "UNPAIRED_PARALLEL_GATEWAY"
    UNSTRUCTURED_PARALLEL_ERROR = "UNSTRUCTURED_PARALLEL_ERROR"

    # Inclusive OR Gateway (Phase 1 deferral)
    UNSUPPORTED_GATEWAY_TYPE = "UNSUPPORTED_GATEWAY_TYPE"

    # Provisional non-gateway exceptions & canonical timing invariants (WP-A)
    PROVISIONAL_EXCEPTION_EDGE = "PROVISIONAL_EXCEPTION_EDGE"
    INVALID_TIMING_INVARIANT = "INVALID_TIMING_INVARIANT"


class ValidationIssue(BaseModel):
    """An individual validation finding with machine-readable code and explanatory message."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_code: ValidationIssueCode
    severity: ValidationSeverity
    message: str
    node_ids: List[str] = Field(default_factory=list)
    edge_ids: List[str] = Field(default_factory=list)


class ForkJoinPair(BaseModel):
    """A deterministic pairing of an AND-Fork and AND-Join representing a SESE region."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    fork_node_id: str
    join_node_id: str
    branch_count: int


class ValidationResult(BaseModel):
    """Structured report returned by the graph validation engine."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    is_valid: bool
    is_analytically_eligible: bool
    issues: List[ValidationIssue] = Field(default_factory=list)
    fork_join_pairs: List[ForkJoinPair] = Field(default_factory=list)
    feedback_edge_ids: List[str] = Field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == ValidationSeverity.ERROR)

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == ValidationSeverity.WARNING)

    def issues_by_code(self, code: ValidationIssueCode) -> List[ValidationIssue]:
        return [i for i in self.issues if i.issue_code == code]


def validate_process_graph(graph: ProcessGraph) -> ValidationResult:
    """Validate a canonical ProcessGraph deterministically.
    
    Args:
        graph: The ProcessGraph instance to inspect.
        
    Returns:
        ValidationResult indicating validity, analytical eligibility, findings, and SESE pairings.
    """
    issues: List[ValidationIssue] = []
    fork_join_pairs: List[ForkJoinPair] = []
    feedback_edge_ids: List[str] = []

    # -------------------------------------------------------------------------
    # Phase 1: Structural Integrity & Identifier Uniqueness
    # -------------------------------------------------------------------------
    if not graph.nodes:
        issues.append(
            ValidationIssue(
                issue_code=ValidationIssueCode.EMPTY_GRAPH,
                severity=ValidationSeverity.ERROR,
                message="ProcessGraph contains zero nodes. A valid process must contain at least one start and end event.",
            )
        )
        return ValidationResult(
            is_valid=False,
            is_analytically_eligible=False,
            issues=issues,
        )

    seen_node_ids: Set[str] = set()
    for key, node in graph.nodes.items():
        if not key or not key.strip():
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.EMPTY_IDENTIFIER,
                    severity=ValidationSeverity.ERROR,
                    message="Node dictionary key is empty or blank.",
                    node_ids=[key],
                )
            )
        if not node.node_id or not node.node_id.strip():
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.EMPTY_IDENTIFIER,
                    severity=ValidationSeverity.ERROR,
                    message=f"ProcessNode has empty or blank node_id (under key '{key}').",
                    node_ids=[node.node_id],
                )
            )
        if node.node_id in seen_node_ids or key != node.node_id:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.DUPLICATE_NODE_ID,
                    severity=ValidationSeverity.ERROR,
                    message=f"Duplicate or mismatched node_id detected: '{node.node_id}' (key: '{key}').",
                    node_ids=[node.node_id],
                )
            )
        seen_node_ids.add(node.node_id)

    seen_edge_ids: Set[str] = set()
    valid_edges: List[ProcessEdge] = []
    for edge in graph.edges:
        if not edge.edge_id or not edge.edge_id.strip():
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.EMPTY_IDENTIFIER,
                    severity=ValidationSeverity.ERROR,
                    message="ProcessEdge has empty or blank edge_id.",
                    edge_ids=[edge.edge_id],
                )
            )
        if edge.edge_id in seen_edge_ids:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.DUPLICATE_EDGE_ID,
                    severity=ValidationSeverity.ERROR,
                    message=f"Duplicate edge_id detected: '{edge.edge_id}'.",
                    edge_ids=[edge.edge_id],
                )
            )
        seen_edge_ids.add(edge.edge_id)

        # Endpoint existence
        src_exists = edge.source_node_id in graph.nodes
        tgt_exists = edge.target_node_id in graph.nodes
        if not src_exists or not tgt_exists:
            missing = []
            if not src_exists:
                missing.append(f"source '{edge.source_node_id}'")
            if not tgt_exists:
                missing.append(f"target '{edge.target_node_id}'")
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.NONEXISTENT_ENDPOINT,
                    severity=ValidationSeverity.ERROR,
                    message=f"Edge '{edge.edge_id}' references nonexistent endpoint(s): {', '.join(missing)}.",
                    edge_ids=[edge.edge_id],
                    node_ids=[nid for nid in (edge.source_node_id, edge.target_node_id) if nid not in graph.nodes],
                )
            )
        else:
            valid_edges.append(edge)

    # -------------------------------------------------------------------------
    # Phase 2: Degree Constraints & Event Semantics
    # -------------------------------------------------------------------------
    start_nodes = [nid for nid, n in graph.nodes.items() if n.node_type == NodeType.START_EVENT]
    end_nodes = [nid for nid, n in graph.nodes.items() if n.node_type == NodeType.END_EVENT]

    if not start_nodes:
        issues.append(
            ValidationIssue(
                issue_code=ValidationIssueCode.NO_START_EVENT,
                severity=ValidationSeverity.ERROR,
                message="ProcessGraph must declare at least one START_EVENT node.",
            )
        )
    if not end_nodes:
        issues.append(
            ValidationIssue(
                issue_code=ValidationIssueCode.NO_END_EVENT,
                severity=ValidationSeverity.ERROR,
                message="ProcessGraph must declare at least one END_EVENT node.",
            )
        )

    # Calculate degrees based on valid edges
    in_deg: Dict[str, int] = {nid: 0 for nid in graph.nodes}
    out_deg: Dict[str, int] = {nid: 0 for nid in graph.nodes}
    for e in valid_edges:
        out_deg[e.source_node_id] += 1
        in_deg[e.target_node_id] += 1

    for nid in sorted(graph.nodes.keys()):
        node = graph.nodes[nid]
        # Isolated node check
        if in_deg[nid] == 0 and out_deg[nid] == 0:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.ISOLATED_NODE,
                    severity=ValidationSeverity.ERROR,
                    message=f"Node '{nid}' ({node.name}) is isolated with zero incoming and zero outgoing edges.",
                    node_ids=[nid],
                )
            )
        elif node.node_type == NodeType.START_EVENT:
            if in_deg[nid] > 0:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.START_WITH_INCOMING_EDGES,
                        severity=ValidationSeverity.ERROR,
                        message=f"START_EVENT '{nid}' cannot have incoming edges (in_degree={in_deg[nid]}).",
                        node_ids=[nid],
                    )
                )
            if out_deg[nid] == 0:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.START_WITHOUT_OUTGOING_EDGES,
                        severity=ValidationSeverity.ERROR,
                        message=f"START_EVENT '{nid}' must have at least one outgoing edge.",
                        node_ids=[nid],
                    )
                )
        elif node.node_type == NodeType.END_EVENT:
            if out_deg[nid] > 0:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.END_WITH_OUTGOING_EDGES,
                        severity=ValidationSeverity.ERROR,
                        message=f"END_EVENT '{nid}' cannot have outgoing edges (out_degree={out_deg[nid]}).",
                        node_ids=[nid],
                    )
                )
            if in_deg[nid] == 0:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.END_WITHOUT_INCOMING_EDGES,
                        severity=ValidationSeverity.ERROR,
                        message=f"END_EVENT '{nid}' must have at least one incoming edge.",
                        node_ids=[nid],
                    )
                )

    # -------------------------------------------------------------------------
    # Phase 3: Forward Graph & Feedback-Loop Separation
    # -------------------------------------------------------------------------
    forward_edges: List[ProcessEdge] = []
    feedback_edges: List[ProcessEdge] = []

    for edge in valid_edges:
        if edge.is_feedback_loop:
            feedback_edges.append(edge)
            feedback_edge_ids.append(edge.edge_id)
        else:
            # Self-loop check
            if edge.source_node_id == edge.target_node_id:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.SELF_LOOP_NOT_FEEDBACK,
                        severity=ValidationSeverity.ERROR,
                        message=f"Direct self-loop '{edge.edge_id}' on node '{edge.source_node_id}' must be flagged with is_feedback_loop=True.",
                        edge_ids=[edge.edge_id],
                        node_ids=[edge.source_node_id],
                    )
                )
            forward_edges.append(edge)

    # Build forward adjacency graphs
    adj_fwd: Dict[str, List[str]] = {nid: [] for nid in graph.nodes}
    adj_bwd: Dict[str, List[str]] = {nid: [] for nid in graph.nodes}
    in_deg_fwd: Dict[str, int] = {nid: 0 for nid in graph.nodes}

    for e in forward_edges:
        adj_fwd[e.source_node_id].append(e.target_node_id)
        adj_bwd[e.target_node_id].append(e.source_node_id)
        in_deg_fwd[e.target_node_id] += 1

    # Verify G_fwd is a Directed Acyclic Graph (Kahn's Algorithm with deterministic ordering)
    queue = deque(sorted([nid for nid, deg in in_deg_fwd.items() if deg == 0]))
    topological_order: List[str] = []

    while queue:
        curr = queue.popleft()
        topological_order.append(curr)
        newly_unlocked = []
        for nxt in sorted(adj_fwd[curr]):
            in_deg_fwd[nxt] -= 1
            if in_deg_fwd[nxt] == 0:
                newly_unlocked.append(nxt)
        for nxt in sorted(newly_unlocked):
            queue.append(nxt)

    if len(topological_order) < len(graph.nodes):
        # Unmarked cycle detected!
        cycle_nodes = sorted([nid for nid, deg in in_deg_fwd.items() if deg > 0])
        issues.append(
            ValidationIssue(
                issue_code=ValidationIssueCode.UNMARKED_CYCLE_ERROR,
                severity=ValidationSeverity.ERROR,
                message=f"Unmarked cycle detected in forward flow involving {len(cycle_nodes)} node(s). Iterative loops must be flagged with is_feedback_loop=True.",
                node_ids=cycle_nodes,
            )
        )

    # Verify marked feedback edges: target T must reach source S in G_fwd
    for fb in feedback_edges:
        src = fb.source_node_id
        tgt = fb.target_node_id
        if src == tgt:
            # Self-loop: trivially reaches itself in G_fwd
            continue
        if not _path_exists(adj_fwd, source=tgt, target=src):
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.INVALID_FEEDBACK_EDGE,
                    severity=ValidationSeverity.ERROR,
                    message=f"Marked feedback edge '{fb.edge_id}' from '{src}' to '{tgt}' is invalid: target '{tgt}' cannot reach source '{src}' in forward flow.",
                    edge_ids=[fb.edge_id],
                    node_ids=[src, tgt],
                )
            )

    # -------------------------------------------------------------------------
    # Phase 4: Forward Reachability and Co-Reachability
    # -------------------------------------------------------------------------
    if start_nodes:
        reachable_from_starts = _multi_source_reachability(adj_fwd, start_nodes)
        for nid in sorted(graph.nodes.keys()):
            if nid not in reachable_from_starts:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.UNREACHABLE_FROM_START,
                        severity=ValidationSeverity.ERROR,
                        message=f"Node '{nid}' ({graph.nodes[nid].name}) cannot be reached from any declared START_EVENT in forward flow.",
                        node_ids=[nid],
                    )
                )

    if end_nodes:
        can_reach_ends = _multi_source_reachability(adj_bwd, end_nodes)
        for nid in sorted(graph.nodes.keys()):
            if nid not in can_reach_ends:
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.CANNOT_REACH_TERMINAL,
                        severity=ValidationSeverity.ERROR,
                        message=f"Node '{nid}' ({graph.nodes[nid].name}) cannot reach any declared END_EVENT in forward flow (dead-end path).",
                        node_ids=[nid],
                    )
                )

    # -------------------------------------------------------------------------
    # Phase 5: Gateways & Control Flow
    # -------------------------------------------------------------------------
    has_unsupported_gateway = False

    for nid in sorted(graph.nodes.keys()):
        node = graph.nodes[nid]
        # Inclusive OR check
        if node.node_type == NodeType.INCLUSIVE_GATEWAY_OR:
            has_unsupported_gateway = True
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.UNSUPPORTED_GATEWAY_TYPE,
                    severity=ValidationSeverity.WARNING,
                    message=f"Inclusive OR gateway '{nid}' detected. Automated analytics are deferred in Phase 1.",
                    node_ids=[nid],
                )
            )

        # XOR Gateway validation
        elif node.node_type == NodeType.DECISION_GATEWAY_XOR:
            fwd_out_edges = sorted([e for e in forward_edges if e.source_node_id == nid], key=lambda e: e.edge_id)
            if len(fwd_out_edges) >= 2:
                # Check branch probabilities
                probs = [e.route_selection_probability.normalized_value for e in fwd_out_edges if e.route_selection_probability is not None]
                if len(probs) > 0:
                    if len(probs) != len(fwd_out_edges):
                        issues.append(
                            ValidationIssue(
                                issue_code=ValidationIssueCode.PARTIAL_PROBABILITY_ERROR,
                                severity=ValidationSeverity.ERROR,
                                message=f"XOR Gateway '{nid}' has partial probabilities specified ({len(probs)}/{len(fwd_out_edges)} branches). Either all branches must specify route probabilities, or none.",
                                node_ids=[nid],
                                edge_ids=[e.edge_id for e in fwd_out_edges],
                            )
                        )
                    else:
                        sum_prob = sum(probs)
                        if abs(sum_prob - 1.0) > 1e-4:
                            issues.append(
                                ValidationIssue(
                                    issue_code=ValidationIssueCode.PROBABILITY_SUM_ERROR,
                                    severity=ValidationSeverity.ERROR,
                                    message=f"XOR Gateway '{nid}' branch probabilities sum to {sum_prob:.4f}, expected 1.0 (within 1e-4 tolerance).",
                                    node_ids=[nid],
                                    edge_ids=[e.edge_id for e in fwd_out_edges],
                                )
                            )

    # Parallel Gateways: SESE Fork/Join Pairing
    sese_issues, pairs, sese_branch_map = _validate_and_pair_parallel_sese(graph, forward_edges, adj_fwd, adj_bwd)
    issues.extend(sese_issues)
    fork_join_pairs.extend(pairs)

    # -------------------------------------------------------------------------
    # Phase 5b: Feedback Boundary Validation relative to Parallel SESE Blocks
    # -------------------------------------------------------------------------
    for fb in feedback_edges:
        src = fb.source_node_id
        tgt = fb.target_node_id
        for (fn, jn), branch_dict in sese_branch_map.items():
            # Check if src is inside any branch of (fn, jn)
            src_branch = None
            for s_id in sorted(branch_dict.keys()):
                if src in branch_dict[s_id]:
                    src_branch = s_id
                    break

            if src_branch is not None:
                # Source is inside branch src_branch of (fn, jn)
                # Check 1: Does target cross into another concurrent branch of (fn, jn)?
                cross_branch = None
                for s_id in sorted(branch_dict.keys()):
                    if s_id != src_branch and tgt in branch_dict[s_id]:
                        cross_branch = s_id
                        break

                if cross_branch is not None:
                    issues.append(
                        ValidationIssue(
                            issue_code=ValidationIssueCode.FEEDBACK_CROSSES_PARALLEL_BOUNDARY,
                            severity=ValidationSeverity.ERROR,
                            message=(
                                f"Feedback edge '{fb.edge_id}' from '{src}' to '{tgt}' crosses parallel boundaries: "
                                f"source '{src}' is in branch '{src_branch}' while target '{tgt}' is in concurrent branch '{cross_branch}' "
                                f"of parallel block ({fn} -> {jn})."
                            ),
                            edge_ids=[fb.edge_id],
                            node_ids=[src, tgt, fn, jn],
                        )
                    )
                # Check 2: Does target escape to a pre-fork ancestor (or fork itself)?
                elif tgt == fn or _path_exists(adj_fwd, source=tgt, target=fn):
                    issues.append(
                        ValidationIssue(
                            issue_code=ValidationIssueCode.FEEDBACK_CROSSES_PARALLEL_BOUNDARY,
                            severity=ValidationSeverity.ERROR,
                            message=(
                                f"Feedback edge '{fb.edge_id}' from '{src}' to '{tgt}' escapes parallel block ({fn} -> {jn}): "
                                f"source '{src}' is inside active parallel branch '{src_branch}' while target '{tgt}' is an ancestor of fork '{fn}'."
                            ),
                            edge_ids=[fb.edge_id],
                            node_ids=[src, tgt, fn, jn],
                        )
                    )

    # -------------------------------------------------------------------------
    # Phase 6: Edge Timing Invariants, Provisional Exceptions & Eligibility
    # -------------------------------------------------------------------------
    has_provisional_exception_edge = False
    has_unresolved_ambiguity = bool((graph.metadata or {}).get("has_unresolved_ambiguity"))
    has_blocking_unsupported = bool((graph.metadata or {}).get("has_blocking_unsupported_constructs"))

    for edge in sorted(graph.edges, key=lambda e: (e.edge_id, e.source_node_id, e.target_node_id)):
        buf_res = resolve_effective_buffer_state(edge)
        if not buf_res.is_invariant_valid:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.INVALID_TIMING_INVARIANT,
                    severity=ValidationSeverity.ERROR,
                    message=buf_res.invariant_error
                    or f"Malformed canonical buffer timing invariant on edge '{edge.edge_id}'.",
                    edge_ids=[edge.edge_id],
                    node_ids=[edge.source_node_id, edge.target_node_id],
                )
            )
        elif buf_res.effective_state == BufferEpistemicState.AMBIGUOUS:
            has_unresolved_ambiguity = True

        if edge.metadata and edge.metadata.get("is_provisional_exception_edge") is True:
            has_provisional_exception_edge = True
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.PROVISIONAL_EXCEPTION_EDGE,
                    severity=ValidationSeverity.WARNING,
                    message=(
                        f"Edge '{edge.edge_id}' ({edge.source_node_id} -> {edge.target_node_id}) is a provisional boundary exception flow. "
                        "Structural topology is inspectable, but static analytical eligibility is blocked."
                    ),
                    edge_ids=[edge.edge_id],
                    node_ids=[edge.source_node_id, edge.target_node_id],
                )
            )

    is_valid = sum(1 for i in issues if i.severity == ValidationSeverity.ERROR) == 0
    is_analytically_eligible = (
        is_valid
        and not has_unsupported_gateway
        and not has_provisional_exception_edge
        and not has_unresolved_ambiguity
        and not has_blocking_unsupported
    )

    fork_join_pairs = sorted(fork_join_pairs, key=lambda p: (p.fork_node_id, p.join_node_id))

    return ValidationResult(
        is_valid=is_valid,
        is_analytically_eligible=is_analytically_eligible,
        issues=issues,
        fork_join_pairs=fork_join_pairs,
        feedback_edge_ids=feedback_edge_ids,
    )


# -----------------------------------------------------------------------------
# Internal Algorithmic Helpers
# -----------------------------------------------------------------------------

def _path_exists(adj: Dict[str, List[str]], source: str, target: str) -> bool:
    """Check if directed path exists from source to target using BFS."""
    if source == target:
        return True
    visited = {source}
    queue = deque([source])
    while queue:
        curr = queue.popleft()
        for nxt in adj.get(curr, []):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _multi_source_reachability(adj: Dict[str, List[str]], sources: List[str]) -> Set[str]:
    """Find all nodes reachable from a set of sources via BFS."""
    visited: Set[str] = set(sources)
    queue = deque(sources)
    while queue:
        curr = queue.popleft()
        for nxt in adj.get(curr, []):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _subgraph_reachability(adj: Dict[str, List[str]], source: str, exclude: Set[str]) -> Set[str]:
    """Find all nodes reachable from source in adj, without traversing through any nodes in exclude."""
    if source in exclude:
        return set()
    visited: Set[str] = {source}
    queue = deque([source])
    while queue:
        curr = queue.popleft()
        for nxt in adj.get(curr, []):
            if nxt not in visited and nxt not in exclude:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _validate_and_pair_parallel_sese(
    graph: ProcessGraph,
    forward_edges: List[ProcessEdge],
    adj_fwd: Dict[str, List[str]],
    adj_bwd: Dict[str, List[str]],
) -> Tuple[List[ValidationIssue], List[ForkJoinPair], Dict[Tuple[str, str], Dict[str, Set[str]]]]:
    """Deterministic SESE (Single-Entry Single-Exit) Parallel Fork-Join Pairing.

    Algorithm:
    1. Check degree constraints: Fork d_in=1, d_out>=2; Join d_in>=2, d_out<=1.
    2. For each Fork F with sorted successors S = [s_1, ..., s_k]:
       Find common post-dominator joins: J_cand = Intersection_{s in S} Reachable(s) inter Joins.
    3. Choose the topologically earliest candidate join J* in G_fwd deterministically.
       If no candidate join exists:
       - Validate whether branches form an independent terminal split (all branches mutually disjoint
         and each terminates at an independent END_EVENT).
       - If branches converge at an ordinary operation, XOR, or shared intermediate node, reject with
         UNPAIRED_PARALLEL_GATEWAY.
    4. Verify SESE isolation for candidate pair (F, J*):
       - No path entering the parallel block (F, J*) may bypass F (Single Entry).
       - No path exiting the parallel block (F, J*) may bypass J* (Single Exit).
       - Branch disjointness & cross-edge verification: no forward edge may jump between concurrent
         parallel branches before J*.
       - Shared intermediate convergence before J* without an explicit join is rejected.
    """
    issues: List[ValidationIssue] = []
    pairs: List[ForkJoinPair] = []
    sese_branch_map: Dict[Tuple[str, str], Dict[str, Set[str]]] = {}

    fork_nodes = sorted([nid for nid, n in graph.nodes.items() if n.node_type == NodeType.PARALLEL_FORK_AND])
    join_nodes = sorted([nid for nid, n in graph.nodes.items() if n.node_type == NodeType.PARALLEL_JOIN_AND])

    # Degree checks (deterministic ordering)
    for fn in fork_nodes:
        in_d = len(adj_bwd[fn])
        out_d = len(adj_fwd[fn])
        if in_d != 1 or out_d < 2:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.PARALLEL_FORK_INVALID_DEGREE,
                    severity=ValidationSeverity.ERROR,
                    message=f"PARALLEL_FORK_AND '{fn}' must have in_degree=1 and out_degree>=2 (got in={in_d}, out={out_d}).",
                    node_ids=[fn],
                )
            )

    for jn in join_nodes:
        in_d = len(adj_bwd[jn])
        out_d = len(adj_fwd[jn])
        if in_d < 2 or out_d > 1:
            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.PARALLEL_JOIN_INVALID_DEGREE,
                    severity=ValidationSeverity.ERROR,
                    message=f"PARALLEL_JOIN_AND '{jn}' must have in_degree>=2 and out_degree<=1 (got in={in_d}, out={out_d}).",
                    node_ids=[jn],
                )
            )

    if not fork_nodes and not join_nodes:
        return issues, pairs, sese_branch_map

    join_set = set(join_nodes)
    paired_forks: Set[str] = set()
    paired_joins: Set[str] = set()

    # Pre-index forward edges by (source, target) for fast cross-edge lookup
    fwd_edge_map: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for e in forward_edges:
        fwd_edge_map[(e.source_node_id, e.target_node_id)].append(e.edge_id)

    for fn in fork_nodes:
        successors = sorted(adj_fwd[fn])
        if len(successors) < 2:
            continue

        # Find forward reachable set from each successor in G_fwd \ {fn}
        reachable_per_branch = [
            _subgraph_reachability(adj_fwd, source=s, exclude={fn}) for s in successors
        ]

        # Intersection of reachability across all branches
        common_descendants = set.intersection(*reachable_per_branch)
        # Deterministically sort candidate joins
        candidate_joins = sorted([j for j in common_descendants if j in join_set])

        if not candidate_joins:
            # Check if all branches are independent terminal branches:
            # 1. No shared intermediate nodes between any branches:
            has_shared_nodes = False
            for i in range(len(successors)):
                for j in range(i + 1, len(successors)):
                    shared = reachable_per_branch[i] & reachable_per_branch[j]
                    if shared:
                        has_shared_nodes = True
                        shared_sorted = sorted(list(shared))
                        issues.append(
                            ValidationIssue(
                                issue_code=ValidationIssueCode.UNPAIRED_PARALLEL_GATEWAY,
                                severity=ValidationSeverity.ERROR,
                                message=(
                                    f"PARALLEL_FORK_AND '{fn}' has no paired PARALLEL_JOIN_AND and branches converge "
                                    f"at non-join node(s) {shared_sorted} without an explicit AND-Join."
                                ),
                                node_ids=[fn] + shared_sorted,
                            )
                        )
                        break
                if has_shared_nodes:
                    break

            if has_shared_nodes:
                continue

            # 2. Each branch must reach at least one END_EVENT:
            for s, branch_set in zip(successors, reachable_per_branch):
                ends = [n for n in branch_set if graph.nodes[n].node_type == NodeType.END_EVENT]
                if not ends:
                    issues.append(
                        ValidationIssue(
                            issue_code=ValidationIssueCode.UNPAIRED_PARALLEL_GATEWAY,
                            severity=ValidationSeverity.ERROR,
                            message=f"PARALLEL_FORK_AND '{fn}' branch starting at '{s}' does not reach any END_EVENT.",
                            node_ids=[fn, s],
                        )
                    )

            # If all branches are disjoint and each reaches independent END_EVENT, it is a valid independent terminal split
            continue

        # Find the topologically earliest candidate join J*
        # Candidate joins are already sorted lexicographically.
        # Find candidates that cannot be reached by any other candidate in candidate_joins
        minimal_candidates = [
            j for j in candidate_joins
            if not any(
                _path_exists(adj_fwd, source=other_j, target=j)
                for other_j in candidate_joins if other_j != j
            )
        ]
        earliest_join = minimal_candidates[0] if minimal_candidates else candidate_joins[0]

        # Define internal nodes of (fn, earliest_join):
        fn_reachable = _subgraph_reachability(adj_fwd, source=fn, exclude=set())
        j_ancestors = _subgraph_reachability(adj_bwd, source=earliest_join, exclude=set())
        internal_nodes = (fn_reachable & j_ancestors) - {fn, earliest_join}

        # Check SESE Single-Entry and Single-Exit boundaries:
        is_sese = True

        for int_node in sorted(internal_nodes):
            # Single Entry: no incoming edge from outside (fn, earliest_join) except fn
            incoming_from_outside = sorted([
                pred for pred in adj_bwd[int_node]
                if pred not in internal_nodes and pred != fn
            ])
            if incoming_from_outside:
                is_sese = False
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR,
                        severity=ValidationSeverity.ERROR,
                        message=(
                            f"Unstructured parallel region detected: node '{int_node}' inside parallel block "
                            f"({fn} -> {earliest_join}) has incoming bypass edge from outside node '{incoming_from_outside[0]}'."
                        ),
                        node_ids=[fn, earliest_join, int_node, incoming_from_outside[0]],
                    )
                )
                break

            # Single Exit: no outgoing edge to outside (fn, earliest_join) except earliest_join
            outgoing_to_outside = sorted([
                succ for succ in adj_fwd[int_node]
                if succ not in internal_nodes and succ != earliest_join
            ])
            if outgoing_to_outside:
                is_sese = False
                issues.append(
                    ValidationIssue(
                        issue_code=ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR,
                        severity=ValidationSeverity.ERROR,
                        message=(
                            f"Unstructured parallel region detected: node '{int_node}' inside parallel block "
                            f"({fn} -> {earliest_join}) has outgoing bypass edge to outside node '{outgoing_to_outside[0]}'."
                        ),
                        node_ids=[fn, earliest_join, int_node, outgoing_to_outside[0]],
                    )
                )
                break

        if not is_sese:
            continue

        # Compute branch membership for each branch of (fn, earliest_join):
        branch_nodes_map: Dict[str, Set[str]] = {}
        for s in successors:
            s_reach = _subgraph_reachability(adj_fwd, source=s, exclude={fn, earliest_join})
            branch_nodes_map[s] = (s_reach & j_ancestors) - {fn, earliest_join}

        # Branch disjointness & cross-edge verification:
        has_cross_error = False
        for i in range(len(successors)):
            s_i = successors[i]
            nodes_i = branch_nodes_map[s_i]

            for j in range(i + 1, len(successors)):
                s_j = successors[j]
                nodes_j = branch_nodes_map[s_j]

                # Check 1: Explicit cross-edge from branch i to branch j or vice versa
                for u in sorted(nodes_i):
                    for v in sorted(nodes_j):
                        if v in adj_fwd[u]:
                            edge_ids = fwd_edge_map.get((u, v), [])
                            issues.append(
                                ValidationIssue(
                                    issue_code=ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR,
                                    severity=ValidationSeverity.ERROR,
                                    message=(
                                        f"Unstructured parallel region detected: edge {edge_ids} crosses between concurrent "
                                        f"parallel branches from node '{u}' (branch '{s_i}') to node '{v}' (branch '{s_j}') "
                                        f"in parallel block ({fn} -> {earliest_join})."
                                    ),
                                    node_ids=[fn, earliest_join, u, v],
                                    edge_ids=edge_ids,
                                )
                            )
                            has_cross_error = True
                            break
                        if u in adj_fwd[v]:
                            edge_ids = fwd_edge_map.get((v, u), [])
                            issues.append(
                                ValidationIssue(
                                    issue_code=ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR,
                                    severity=ValidationSeverity.ERROR,
                                    message=(
                                        f"Unstructured parallel region detected: edge {edge_ids} crosses between concurrent "
                                        f"parallel branches from node '{v}' (branch '{s_j}') to node '{u}' (branch '{s_i}') "
                                        f"in parallel block ({fn} -> {earliest_join})."
                                    ),
                                    node_ids=[fn, earliest_join, v, u],
                                    edge_ids=edge_ids,
                                )
                            )
                            has_cross_error = True
                            break
                    if has_cross_error:
                        break

                if has_cross_error:
                    break

                # Check 2: Shared internal nodes between branch i and branch j before earliest_join
                shared_branch_nodes = nodes_i & nodes_j
                if shared_branch_nodes:
                    has_cross_error = True
                    shared_sorted = sorted(list(shared_branch_nodes))
                    issues.append(
                        ValidationIssue(
                            issue_code=ValidationIssueCode.UNSTRUCTURED_PARALLEL_ERROR,
                            severity=ValidationSeverity.ERROR,
                            message=(
                                f"Unstructured parallel region detected: parallel branches '{s_i}' and '{s_j}' of fork '{fn}' "
                                f"converge at intermediate node(s) {shared_sorted} before reaching join '{earliest_join}'."
                            ),
                            node_ids=[fn, earliest_join] + shared_sorted,
                        )
                    )
                    break

            if has_cross_error:
                break

        if not has_cross_error:
            pairs.append(
                ForkJoinPair(
                    fork_node_id=fn,
                    join_node_id=earliest_join,
                    branch_count=len(successors),
                )
            )
            paired_forks.add(fn)
            paired_joins.add(earliest_join)
            sese_branch_map[(fn, earliest_join)] = branch_nodes_map

    # Check for un-paired joins (deterministic ordering)
    start_event_ids = {nid for nid, n in graph.nodes.items() if n.node_type == NodeType.START_EVENT}
    for jn in sorted(join_nodes):
        if jn not in paired_joins:
            # Check if jn is a valid multi-start convergence join:
            predecessors = sorted(adj_bwd[jn])
            starts_per_pred = [
                _subgraph_reachability(adj_bwd, source=p, exclude=set()) & start_event_ids
                for p in predecessors
            ]
            all_from_starts = all(len(s) > 0 for s in starts_per_pred)
            unique_starts = set().union(*starts_per_pred) if starts_per_pred else set()
            if all_from_starts and len(unique_starts) >= 2:
                # Valid multi-start convergence synchronizer
                continue

            issues.append(
                ValidationIssue(
                    issue_code=ValidationIssueCode.UNPAIRED_PARALLEL_GATEWAY,
                    severity=ValidationSeverity.ERROR,
                    message=f"PARALLEL_JOIN_AND '{jn}' is not paired with any PARALLEL_FORK_AND.",
                    node_ids=[jn],
                )
            )

    return issues, pairs, sese_branch_map
