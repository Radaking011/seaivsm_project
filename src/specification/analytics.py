"""Process Specification Analytics Engine.

Implements SE-AI-VSM Phase 0.4 and Phase 0.5 analytics methodology:
- All-branch declared work content (scalar labor/machine inventory sum).
- Route enumeration through forward flow DAG G_fwd.
- SESE parallel region critical-path elapsed duration (max) and work content (sum).
- Recursive nested SESE parallel block resolution via bottom-up topological ordering.
- Critical-branch value classification breakdown (VA, NNVA, NVA, UNKNOWN).
- XOR decision gateway probability-weighted expected lead time and VAR.
- Explicit indicator for XOR alternative declared work content.
- Feedback rework loop complete traversal, deterministic k-pass scenarios, and geometric expansion.
- Bounded dual-metric Specification VAR (verified vs upper bound) for UNKNOWN classifications.
- Zero-fabrication missing data handling: marks MetricStatus.INCOMPLETE or UNAVAILABLE.
- Strictly isolated from the empirical event-log pipeline.
"""

from __future__ import annotations
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Set, Tuple

from src.specification.analytics_models import (
    DurationMetric,
    ParallelBlockAnalytics,
    ProcessGraphAnalytics,
    ReworkLoopAnalytics,
    ReworkScenario,
    RouteAnalytics,
    SpecificationVAR,
)
from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    MetricStatus,
    NodeType,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.graph_validation import (
    ValidationIssueCode,
    ValidationResult,
    validate_process_graph,
)
from src.specification.process_models import (
    BufferResolutionResult,
    ProcessEdge,
    ProcessGraph,
    ProcessNode,
    resolve_effective_buffer_state,
)
from src.specification.time_units import convert_time_units, normalize_to_seconds


_UNRESOLVED_BUFFER_STATES = (
    BufferEpistemicState.MISSING,
    BufferEpistemicState.UNKNOWN,
    BufferEpistemicState.PARTIAL,
    BufferEpistemicState.AMBIGUOUS,
)


class SpecificationAnalyticsEngine:
    """Deterministic analytics engine for canonical ProcessGraph models."""

    def __init__(self, target_unit: TimeScaleUnit = TimeScaleUnit.MINUTES) -> None:
        self.target_unit = target_unit
        self._parallel_block_breakdowns: Dict[str, Dict[str, Any]] = {}

    def _to_display(self, seconds: float) -> float:
        """Convert duration in seconds to display value in target_unit."""
        return convert_time_units(seconds, TimeScaleUnit.SECONDS, self.target_unit)

    @staticmethod
    def _dedupe_preserve_order(items: List[str]) -> List[str]:
        return list(dict.fromkeys(items))

    @staticmethod
    def _resolve_buffer_diagnostic(edge: ProcessEdge, buf_res: BufferResolutionResult) -> str:
        """Build a diagnostic fragment preserving epistemic state and source provenance."""
        meta = edge.metadata or {}
        prov = meta.get("buffer_time_provenance") if isinstance(meta.get("buffer_time_provenance"), dict) else {}
        details: List[str] = []

        if prov:
            if prov.get("notes"):
                details.append(f"source={prov['notes']}")
            elif prov.get("resolution_basis"):
                details.append(f"source={prov['resolution_basis']}")
            if prov.get("has_buffer_column") is False:
                details.append("has_buffer_column=False")
            if prov.get("original_header"):
                details.append(f"header={prov['original_header']!r}")
            if prov.get("raw_value") is not None and prov.get("raw_value") != "":
                details.append(f"raw={prov['raw_value']!r}")
            loc = prov.get("location")
            if isinstance(loc, dict) and loc.get("row_number") is not None:
                details.append(f"row={loc['row_number']}")

        candidates = (
            prov.get("ambiguity_candidates")
            or meta.get("buffer_time_candidates")
        )
        if buf_res.effective_state == BufferEpistemicState.AMBIGUOUS and candidates:
            details.append(f"candidates={list(candidates)!r}")

        if not details:
            details.append(f"basis={buf_res.resolution_basis}")
        return f"{edge.edge_id} [{buf_res.effective_state.value}: {', '.join(details)}]"

    def _collect_eligibility_diagnostics(
        self, graph: ProcessGraph, validation: ValidationResult
    ) -> Tuple[List[str], List[str], str, bool]:
        """Collect structured, actionable diagnostics when analytical eligibility is blocked."""
        diag_messages: List[str] = [i.message for i in validation.issues]
        block_reasons: List[str] = []
        ambig_edge_ids: List[str] = []
        has_topology_blocker = False

        for vi in validation.issues:
            if vi.issue_code in (
                ValidationIssueCode.UNSUPPORTED_GATEWAY_TYPE,
                ValidationIssueCode.PROVISIONAL_EXCEPTION_EDGE,
            ):
                has_topology_blocker = True
                block_reasons.append(f"[{vi.issue_code.value}] {vi.message}")

        ambig_edge_diags: List[str] = []
        for edge in sorted(graph.edges, key=lambda e: (e.edge_id, e.source_node_id, e.target_node_id)):
            buf_res = resolve_effective_buffer_state(edge)
            if buf_res.effective_state == BufferEpistemicState.AMBIGUOUS:
                ambig_edge_ids.append(edge.edge_id)
                ambig_edge_diags.append(self._resolve_buffer_diagnostic(edge, buf_res))

        if ambig_edge_diags:
            ambig_msg = (
                "Analytical eligibility blocked due to unresolved AMBIGUOUS buffer evidence on "
                f"edge(s): {'; '.join(ambig_edge_diags)}."
            )
            block_reasons.append(ambig_msg)
            if ambig_msg not in diag_messages:
                diag_messages.append(ambig_msg)

        g_meta = graph.metadata or {}
        if g_meta.get("has_blocking_unsupported_constructs"):
            has_topology_blocker = True
            msg = "Analytical eligibility blocked: graph contains blocking unsupported construct(s)."
            block_reasons.append(msg)
            if msg not in diag_messages:
                diag_messages.append(msg)

        if g_meta.get("has_unresolved_ambiguity") and not ambig_edge_diags:
            msg = (
                "Analytical eligibility blocked: graph metadata flags unresolved semantic ambiguity "
                "(has_unresolved_ambiguity=True)."
            )
            block_reasons.append(msg)
            if msg not in diag_messages:
                diag_messages.append(msg)

        if not block_reasons:
            block_reasons.append("ProcessGraph passed structural validation but is analytically ineligible.")

        block_summary = (
            "Graph-level analytics blocked (structurally valid, analytically ineligible): "
            + " | ".join(block_reasons)
        )
        return diag_messages, self._dedupe_preserve_order(ambig_edge_ids), block_summary, has_topology_blocker

    def compute_analytics(self, graph: ProcessGraph) -> ProcessGraphAnalytics:
        """Compute full specification analytics report for a canonical ProcessGraph.
        
        Distinguishes:
        - Structural validity (`is_valid`)
        - Analytical eligibility (`is_analytically_eligible`)
        - Metric-specific completeness (`MetricStatus.COMPLETE` / `INCOMPLETE` / `UNAVAILABLE`)
        """
        self._parallel_block_breakdowns.clear()
        validation_res: ValidationResult = validate_process_graph(graph)

        if not validation_res.is_valid:
            # Cannot perform analytical calculations on structurally invalid graphs
            return self._build_invalid_graph_analytics(graph, validation_res)

        has_xor = any(n.node_type == NodeType.DECISION_GATEWAY_XOR for n in graph.nodes.values())

        # ---------------------------------------------------------------------
        # 1. All-Branch Declared Work Content (Independent of Edge Buffers)
        # ---------------------------------------------------------------------
        all_branch_metrics = self._compute_all_branch_work(graph, has_xor=has_xor)

        # ---------------------------------------------------------------------
        # 2. Maximum Nominal Duration Operation (MAX_NOMINAL_DURATION_OPERATION)
        # ---------------------------------------------------------------------
        max_op_id, max_op_metric = self._find_max_nominal_duration_node(graph)

        # ---------------------------------------------------------------------
        # 3. Analytical Eligibility Enforcement (Valid but Ineligible Graphs)
        # ---------------------------------------------------------------------
        if not validation_res.is_analytically_eligible:
            (
                diag_messages,
                ambig_edge_ids,
                block_summary,
                has_topology_blocker,
            ) = self._collect_eligibility_diagnostics(graph, validation_res)

            if has_topology_blocker:
                parallel_blocks: List[ParallelBlockAnalytics] = []
                routes: List[RouteAnalytics] = []
            else:
                parallel_blocks = self._analyze_parallel_blocks(graph, validation_res)
                routes = self._analyze_routes(graph, validation_res, parallel_blocks, has_xor=has_xor)

            blocked_metric = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.UNAVAILABLE,
                missing_edge_ids=ambig_edge_ids,
                diagnostic_message=block_summary,
            )
            blocked_var = SpecificationVAR(
                verified_var_pct=None,
                upper_bound_var_pct=None,
                status=MetricStatus.UNAVAILABLE,
                diagnostic_message=block_summary,
            )

            return ProcessGraphAnalytics(
                graph_id=graph.graph_id,
                is_valid=True,
                is_analytically_eligible=False,
                all_branch_declared_work=all_branch_metrics["declared_work"],
                all_branch_va_work=all_branch_metrics["va_work"],
                all_branch_nnva_work=all_branch_metrics["nnva_work"],
                all_branch_nva_work=all_branch_metrics["nva_work"],
                all_branch_unknown_work=all_branch_metrics["unknown_work"],
                all_branch_work_var=all_branch_metrics["work_var"],
                max_nominal_duration_node_id=max_op_id,
                max_nominal_duration=max_op_metric,
                routes=routes,
                longest_route_id=None,
                longest_route_lead_time=blocked_metric,
                expected_lead_time=blocked_metric,
                expected_specification_var=blocked_var,
                min_lead_time_bound=blocked_metric,
                max_lead_time_bound=blocked_metric,
                parallel_blocks=parallel_blocks,
                has_xor_alternative_paths=has_xor,
                validation_issues=diag_messages,
            )

        # ---------------------------------------------------------------------
        # 4. SESE Parallel Region Block Analytics
        # ---------------------------------------------------------------------
        parallel_blocks = self._analyze_parallel_blocks(graph, validation_res)

        # ---------------------------------------------------------------------
        # 5. Route Enumeration and Path Analytics
        # ---------------------------------------------------------------------
        routes = self._analyze_routes(graph, validation_res, parallel_blocks, has_xor=has_xor)

        # ---------------------------------------------------------------------
        # 6. Longest Route and Summary Statistics
        # ---------------------------------------------------------------------
        longest_route_id = None
        longest_route_lead_time = None
        if routes:
            complete_lead_routes = [
                r
                for r in routes
                if r.total_lead_time.status == MetricStatus.COMPLETE
                and r.total_lead_time.value_seconds is not None
            ]
            if len(complete_lead_routes) == len(routes):
                longest_r = max(complete_lead_routes, key=lambda r: r.total_lead_time.value_seconds)
                longest_route_id = longest_r.route_id
                longest_route_lead_time = longest_r.total_lead_time
            else:
                all_missing_nodes = self._dedupe_preserve_order(
                    [nid for r in routes for nid in r.total_lead_time.missing_node_ids]
                )
                all_missing_edges = self._dedupe_preserve_order(
                    [eid for r in routes for eid in r.total_lead_time.missing_edge_ids]
                )
                incomp_ids = [
                    r.route_id
                    for r in routes
                    if r.total_lead_time.status != MetricStatus.COMPLETE or r.total_lead_time.value_seconds is None
                ]
                partial_note = ""
                if complete_lead_routes:
                    partial_max = max(complete_lead_routes, key=lambda r: r.total_lead_time.value_seconds)
                    partial_note = (
                        f" Longest known complete-route partial lead time ({partial_max.route_id}) is "
                        f"{partial_max.total_lead_time.display_value:.4f} {self.target_unit.value} — "
                        "partial comparison only across complete routes, not a complete physical maximum."
                    )
                longest_route_lead_time = DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=all_missing_nodes,
                    missing_edge_ids=all_missing_edges,
                    diagnostic_message=(
                        f"Longest route lead time is INCOMPLETE because {len(incomp_ids)}/{len(routes)} "
                        f"route(s) have incomplete timing ({incomp_ids}).{partial_note}"
                    ),
                )

        # ---------------------------------------------------------------------
        # 7. XOR Expected Values & Interval Bounds
        # ---------------------------------------------------------------------
        expected_lt, expected_var, min_bound, max_bound = self._compute_probabilistic_summary(routes)

        return ProcessGraphAnalytics(
            graph_id=graph.graph_id,
            is_valid=True,
            is_analytically_eligible=validation_res.is_analytically_eligible,
            all_branch_declared_work=all_branch_metrics["declared_work"],
            all_branch_va_work=all_branch_metrics["va_work"],
            all_branch_nnva_work=all_branch_metrics["nnva_work"],
            all_branch_nva_work=all_branch_metrics["nva_work"],
            all_branch_unknown_work=all_branch_metrics["unknown_work"],
            all_branch_work_var=all_branch_metrics["work_var"],
            max_nominal_duration_node_id=max_op_id,
            max_nominal_duration=max_op_metric,
            routes=routes,
            longest_route_id=longest_route_id,
            longest_route_lead_time=longest_route_lead_time,
            expected_lead_time=expected_lt,
            expected_specification_var=expected_var,
            min_lead_time_bound=min_bound,
            max_lead_time_bound=max_bound,
            parallel_blocks=parallel_blocks,
            has_xor_alternative_paths=has_xor,
            validation_issues=[i.message for i in validation_res.issues],
        )

    # -------------------------------------------------------------------------
    # Internal Calculation Helpers
    # -------------------------------------------------------------------------

    def _build_invalid_graph_analytics(
        self, graph: ProcessGraph, validation: ValidationResult
    ) -> ProcessGraphAnalytics:
        unavailable_metric = DurationMetric(
            value_seconds=None,
            display_value=None,
            unit=self.target_unit,
            status=MetricStatus.UNAVAILABLE,
            diagnostic_message="ProcessGraph failed structural validation.",
        )
        unavailable_var = SpecificationVAR(
            verified_var_pct=None,
            upper_bound_var_pct=None,
            status=MetricStatus.UNAVAILABLE,
            diagnostic_message="ProcessGraph failed structural validation.",
        )
        return ProcessGraphAnalytics(
            graph_id=graph.graph_id,
            is_valid=False,
            is_analytically_eligible=False,
            all_branch_declared_work=unavailable_metric,
            all_branch_va_work=unavailable_metric,
            all_branch_nnva_work=unavailable_metric,
            all_branch_nva_work=unavailable_metric,
            all_branch_unknown_work=unavailable_metric,
            all_branch_work_var=unavailable_var,
            max_nominal_duration=unavailable_metric,
            has_xor_alternative_paths=False,
            validation_issues=[i.message for i in validation.issues],
        )

    def _compute_all_branch_work(
        self, graph: ProcessGraph, has_xor: bool = False
    ) -> Dict[str, Any]:
        """Compute scalar sum of declared cycle times across all operations in the graph."""
        total_sec = 0.0
        va_sec = 0.0
        nnva_sec = 0.0
        nva_sec = 0.0
        unknown_sec = 0.0
        missing_nodes: List[str] = []

        op_nodes = [
            n for n in graph.nodes.values()
            if n.node_type in (NodeType.OPERATION, NodeType.QUALITY_INSPECTION)
        ]

        for node in sorted(op_nodes, key=lambda n: n.node_id):
            if (
                node.timing
                and node.timing.cycle_time
                and node.timing.cycle_time.canonical_seconds is not None
            ):
                sec = node.timing.cycle_time.canonical_seconds
                total_sec += sec
                cat = (
                    node.classification.normalized_value
                    if hasattr(node.classification, "normalized_value")
                    else node.classification
                )
                if cat == ClassificationCategory.VA:
                    va_sec += sec
                elif cat == ClassificationCategory.NNVA:
                    nnva_sec += sec
                elif cat == ClassificationCategory.NVA:
                    nva_sec += sec
                else:
                    unknown_sec += sec
            else:
                missing_nodes.append(node.node_id)

        xor_note = (
            " (Process-wide declared work sums all declared nodes across alternative XOR paths; "
            "represents alternative declared inventory content, not executed or expected work per unit.)"
            if has_xor
            else None
        )

        if missing_nodes:
            # Zero fabrication: if any operation lacks cycle time, mark INCOMPLETE
            diag = (
                f"All-branch work content is INCOMPLETE. Missing cycle times on {len(missing_nodes)} "
                f"node(s): {missing_nodes}"
            )
            if xor_note:
                diag += xor_note
            declared_work = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=missing_nodes,
                diagnostic_message=diag,
            )
            work_var = SpecificationVAR(
                status=MetricStatus.INCOMPLETE,
                diagnostic_message="Work-content VAR incomplete due to missing cycle times.",
            )
        else:
            declared_work = DurationMetric(
                value_seconds=total_sec,
                display_value=self._to_display(total_sec),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
                diagnostic_message=xor_note.strip() if xor_note else None,
            )
            verified_var = (va_sec / total_sec * 100.0) if total_sec > 0 else 0.0
            upper_var = ((va_sec + unknown_sec) / total_sec * 100.0) if total_sec > 0 else 0.0
            work_var = SpecificationVAR(
                verified_var_pct=round(verified_var, 4),
                upper_bound_var_pct=round(upper_var, 4),
                status=MetricStatus.COMPLETE,
                has_unknown_classifications=unknown_sec > 0,
            )

        def make_metric(sec: float) -> DurationMetric:
            if missing_nodes:
                return DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                )
            return DurationMetric(
                value_seconds=sec,
                display_value=self._to_display(sec),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
            )

        return {
            "declared_work": declared_work,
            "va_work": make_metric(va_sec),
            "nnva_work": make_metric(nnva_sec),
            "nva_work": make_metric(nva_sec),
            "unknown_work": make_metric(unknown_sec),
            "work_var": work_var,
        }

    def _find_max_nominal_duration_node(
        self, graph: ProcessGraph
    ) -> Tuple[Optional[str], DurationMetric]:
        """Find the operation with the longest nominal duration (MAX_NOMINAL_DURATION_OPERATION)."""
        op_nodes = [
            n for n in graph.nodes.values()
            if n.node_type in (NodeType.OPERATION, NodeType.QUALITY_INSPECTION)
        ]
        valid_nodes = [
            n for n in op_nodes
            if n.timing
            and n.timing.cycle_time
            and n.timing.cycle_time.canonical_seconds is not None
        ]

        if not valid_nodes:
            return None, DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.UNAVAILABLE,
                diagnostic_message="No operations with valid nominal durations found.",
            )

        # Deterministic tie-breaking: max duration, then lexicographically earliest node_id
        sorted_candidates = sorted(
            valid_nodes,
            key=lambda n: (-n.timing.cycle_time.canonical_seconds, n.node_id),
        )
        max_node = sorted_candidates[0]
        sec = max_node.timing.cycle_time.canonical_seconds
        return max_node.node_id, DurationMetric(
            value_seconds=sec,
            display_value=self._to_display(sec),
            unit=self.target_unit,
            status=MetricStatus.COMPLETE,
        )

    def _analyze_parallel_blocks(
        self, graph: ProcessGraph, validation: ValidationResult
    ) -> List[ParallelBlockAnalytics]:
        """Compute SESE parallel block critical-path duration and total work content.
        
        Evaluates nested parallel blocks bottom-up: innermost blocks are analyzed first,
        and their critical duration and total work content are incorporated into enclosing
        outer blocks without double-counting.
        """
        results: List[ParallelBlockAnalytics] = []

        # Build forward and backward adjacency for forward flow
        adj_fwd: Dict[str, List[str]] = defaultdict(list)
        adj_bwd: Dict[str, List[str]] = defaultdict(list)
        for e in graph.edges:
            if not e.is_feedback_loop:
                adj_fwd[e.source_node_id].append(e.target_node_id)
                adj_bwd[e.target_node_id].append(e.source_node_id)

        # Sort pairs bottom-up: innermost parallel regions have smaller enclosed sets
        pair_enclosed: List[Tuple[int, str, str, Set[str]]] = []
        for pair in validation.fork_join_pairs:
            fn = pair.fork_node_id
            jn = pair.join_node_id
            reach_fwd = self._subgraph_reachability(adj_fwd, source=fn, exclude=set())
            reach_bwd = self._subgraph_reachability(adj_bwd, source=jn, exclude=set())
            enclosed = (reach_fwd & reach_bwd) - {fn, jn}
            pair_enclosed.append((len(enclosed), fn, jn, enclosed))

        # Sort bottom-up by number of enclosed nodes, then deterministically by IDs
        pair_enclosed.sort(key=lambda t: (t[0], t[1], t[2]))

        # Track previously evaluated inner blocks
        evaluated_blocks: Dict[str, Dict[str, Any]] = {}

        for _, fn, jn, enclosed_all in pair_enclosed:
            successors = sorted(adj_fwd[fn])

            branch_durations: Dict[str, DurationMetric] = {}
            branch_durations_sec: Dict[str, float] = {}
            branch_breakdowns: Dict[str, Dict[str, Any]] = {}
            total_work_sec = 0.0
            total_va_sec = 0.0
            has_missing_work = False
            has_missing_crit = False
            missing_nodes: List[str] = []
            missing_wait_edges: List[str] = []
            block_wait_diags: List[str] = []

            for s in successors:
                # Internal nodes of branch s between fn and jn
                if s == jn:
                    branch_nodes: List[str] = []
                else:
                    s_reach = self._subgraph_reachability(adj_fwd, source=s, exclude={fn, jn})
                    j_ancestors = self._subgraph_reachability(adj_bwd, source=jn, exclude=set())
                    branch_nodes = sorted((s_reach & j_ancestors) - {fn, jn})

                # Check if this branch contains any evaluated inner parallel blocks
                all_inner_blocks_in_branch: List[Tuple[str, str, Set[str]]] = []
                for inner_fn, inner_data in evaluated_blocks.items():
                    inner_jn = inner_data["join_node_id"]
                    inner_enc = inner_data["enclosed"]
                    # Inner block is inside branch s if its fork and join are inside branch_nodes
                    if inner_fn in branch_nodes and inner_jn in branch_nodes:
                        all_inner_blocks_in_branch.append((inner_fn, inner_jn, inner_enc))

                # Filter to DIRECT (maximal) child blocks: an inner block is direct if its fork
                # is NOT enclosed inside any other candidate inner block in this branch
                direct_inner_blocks: List[Tuple[str, str, Set[str]]] = []
                for candidate in all_inner_blocks_in_branch:
                    c_fn, c_jn, c_enc = candidate
                    is_indirect = any(
                        c_fn in other_enc
                        for other_fn, other_jn, other_enc in all_inner_blocks_in_branch
                        if other_fn != c_fn
                    )
                    if not is_indirect:
                        direct_inner_blocks.append(candidate)

                # Nodes to skip because they belong strictly inside any inner parallel block
                skip_nodes: Set[str] = set()
                for inner_fn, inner_jn, inner_enc in all_inner_blocks_in_branch:
                    skip_nodes.update(inner_enc)
                    skip_nodes.add(inner_fn)
                    skip_nodes.add(inner_jn)

                b_dur_sec = 0.0
                b_ops_sec = 0.0
                b_va_sec = 0.0
                b_nnva_sec = 0.0
                b_nva_sec = 0.0
                b_unknown_sec = 0.0
                b_setup_sec = 0.0
                b_wait_sec = 0.0
                b_missing_nodes: List[str] = []
                b_missing_edges: List[str] = []
                b_wait_diags: List[str] = []

                # Add contributions from DIRECT inner parallel blocks contained in this branch
                for inner_fn, inner_jn, _ in direct_inner_blocks:
                    inner_info = evaluated_blocks[inner_fn]
                    inner_crit_dur = inner_info["critical_duration_sec"]
                    inner_tot_work = inner_info["total_work_sec"]
                    inner_tot_va = inner_info.get("total_va_sec", inner_info["crit_va_sec"])
                    if inner_tot_work is not None:
                        total_work_sec += inner_tot_work
                        total_va_sec += inner_tot_va
                    else:
                        has_missing_work = True

                    if inner_crit_dur is not None:
                        # Inner block critical duration contributes to elapsed duration
                        b_dur_sec += inner_crit_dur
                        b_ops_sec += inner_info["crit_ops_sec"]
                        b_va_sec += inner_info["crit_va_sec"]
                        b_nnva_sec += inner_info["crit_nnva_sec"]
                        b_nva_sec += inner_info["crit_nva_sec"]
                        b_unknown_sec += inner_info["crit_unknown_sec"]
                        b_setup_sec += inner_info["crit_setup_sec"]
                        b_wait_sec += inner_info["crit_wait_sec"]
                    else:
                        has_missing_crit = True
                        b_missing_nodes.extend(inner_info["missing_nodes"])
                        b_missing_edges.extend(inner_info.get("missing_edges", []))
                        b_wait_diags.extend(inner_info.get("wait_diagnostics", []))
                        missing_wait_edges.extend(inner_info.get("missing_edges", []))
                        block_wait_diags.extend(inner_info.get("wait_diagnostics", []))

                # Compute branch duration for un-skipped nodes
                for nid in branch_nodes:
                    if nid in skip_nodes:
                        continue
                    node = graph.nodes[nid]
                    if node.node_type in (NodeType.OPERATION, NodeType.QUALITY_INSPECTION):
                        if (
                            node.timing
                            and node.timing.cycle_time
                            and node.timing.cycle_time.canonical_seconds is not None
                        ):
                            c_sec = node.timing.cycle_time.canonical_seconds
                            b_dur_sec += c_sec
                            b_ops_sec += c_sec
                            total_work_sec += c_sec
                            cat = (
                                node.classification.normalized_value
                                if hasattr(node.classification, "normalized_value")
                                else node.classification
                            )
                            if cat == ClassificationCategory.VA:
                                b_va_sec += c_sec
                                total_va_sec += c_sec
                            elif cat == ClassificationCategory.NNVA:
                                b_nnva_sec += c_sec
                            elif cat == ClassificationCategory.NVA:
                                b_nva_sec += c_sec
                            else:
                                b_unknown_sec += c_sec
                        else:
                            has_missing_work = True
                            has_missing_crit = True
                            missing_nodes.append(nid)
                            b_missing_nodes.append(nid)

                        if node.timing and node.timing.setup_time:
                            if node.timing.setup_allocation_basis == SetupAllocationBasis.PER_UNIT:
                                setup_s = (
                                    node.timing.setup_time.canonical_seconds
                                    if node.timing.setup_time.canonical_seconds is not None
                                    else 0.0
                                )
                                b_dur_sec += setup_s
                                b_setup_sec += setup_s

                        if node.timing and node.timing.queue_time:
                            q_s = (
                                node.timing.queue_time.canonical_seconds
                                if node.timing.queue_time.canonical_seconds is not None
                                else 0.0
                            )
                            b_dur_sec += q_s
                            b_wait_sec += q_s

                # Buffer times on edges belonging to branch s (excluding edges strictly internal to inner blocks)
                branch_node_set = set(branch_nodes)
                for e in sorted(graph.edges, key=lambda edge: (edge.edge_id, edge.source_node_id, edge.target_node_id)):
                    if e.is_feedback_loop:
                        continue
                    # Check if edge is strictly internal to any inner block
                    is_inner_edge = any(
                        e.source_node_id in (inner_enc | {inner_fn, inner_jn})
                        and e.target_node_id in (inner_enc | {inner_fn, inner_jn})
                        for inner_fn, inner_jn, inner_enc in all_inner_blocks_in_branch
                    )
                    if is_inner_edge:
                        continue

                    is_branch_edge = False
                    if s == jn and e.source_node_id == fn and e.target_node_id == jn:
                        is_branch_edge = True
                    elif e.source_node_id == fn and e.target_node_id == s:
                        is_branch_edge = True
                    elif e.source_node_id in branch_node_set and e.target_node_id in branch_node_set:
                        is_branch_edge = True
                    elif e.source_node_id in branch_node_set and e.target_node_id == jn:
                        is_branch_edge = True

                    if is_branch_edge:
                        buf_res = resolve_effective_buffer_state(e)
                        if buf_res.effective_state == BufferEpistemicState.PROVIDED and e.buffer_time is not None:
                            buf_s = e.buffer_time.canonical_seconds or 0.0
                            b_dur_sec += buf_s
                            b_wait_sec += buf_s
                        elif buf_res.effective_state in _UNRESOLVED_BUFFER_STATES:
                            has_missing_crit = True
                            b_missing_edges.append(e.edge_id)
                            missing_wait_edges.append(e.edge_id)
                            diag_frag = self._resolve_buffer_diagnostic(e, buf_res)
                            b_wait_diags.append(diag_frag)
                            block_wait_diags.append(diag_frag)

                b_missing_nodes = self._dedupe_preserve_order(b_missing_nodes)
                b_missing_edges = self._dedupe_preserve_order(b_missing_edges)
                b_wait_diags = self._dedupe_preserve_order(b_wait_diags)

                branch_durations_sec[s] = b_dur_sec
                branch_breakdowns[s] = {
                    "ops_sec": b_ops_sec,
                    "va_sec": b_va_sec,
                    "nnva_sec": b_nnva_sec,
                    "nva_sec": b_nva_sec,
                    "unknown_sec": b_unknown_sec,
                    "setup_sec": b_setup_sec,
                    "wait_sec": b_wait_sec,
                    "missing_nodes": b_missing_nodes,
                    "missing_edges": b_missing_edges,
                    "wait_diagnostics": b_wait_diags,
                }

                if b_missing_nodes or b_missing_edges:
                    b_diag = (
                        f"Branch '{s}' elapsed duration is INCOMPLETE"
                        + (f"; unresolved buffer evidence on edge(s): {'; '.join(b_wait_diags)}" if b_wait_diags else "")
                        + (f"; missing cycle times on node(s): {b_missing_nodes}" if b_missing_nodes else "")
                        + (
                            f". Known-component partial branch subtotal: {self._to_display(b_dur_sec):.4f} "
                            f"{self.target_unit.value} — partial only, not a complete elapsed duration."
                            if not b_missing_nodes and b_dur_sec > 0
                            else "."
                        )
                    )
                    branch_durations[s] = DurationMetric(
                        value_seconds=None,
                        display_value=None,
                        unit=self.target_unit,
                        status=MetricStatus.INCOMPLETE,
                        missing_node_ids=b_missing_nodes,
                        missing_edge_ids=b_missing_edges,
                        diagnostic_message=b_diag,
                    )
                else:
                    branch_durations[s] = DurationMetric(
                        value_seconds=b_dur_sec,
                        display_value=self._to_display(b_dur_sec),
                        unit=self.target_unit,
                        status=MetricStatus.COMPLETE,
                    )

            missing_nodes = self._dedupe_preserve_order(missing_nodes)
            missing_wait_edges = self._dedupe_preserve_order(missing_wait_edges)
            block_wait_diags = self._dedupe_preserve_order(block_wait_diags)

            # Total concurrent work content depends strictly on node cycle times (independent of edge buffers)
            if has_missing_work:
                tot_work = DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                )
                total_va_m = None
                work_cont_var = None
            else:
                tot_work = DurationMetric(
                    value_seconds=total_work_sec,
                    display_value=self._to_display(total_work_sec),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                total_va_m = DurationMetric(
                    value_seconds=total_va_sec,
                    display_value=self._to_display(total_va_sec),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                work_ver = (total_va_sec / total_work_sec * 100.0) if total_work_sec > 0 else 0.0
                work_cont_var = SpecificationVAR(
                    verified_var_pct=round(work_ver, 4),
                    upper_bound_var_pct=round(work_ver, 4),
                    status=MetricStatus.COMPLETE,
                )

            if has_missing_crit:
                crit_diag = (
                    f"Parallel block ({fn} -> {jn}) critical-path duration is INCOMPLETE"
                    + (f"; unresolved buffer evidence on edge(s): {'; '.join(block_wait_diags)}" if block_wait_diags else "")
                    + (f"; missing cycle times on node(s): {missing_nodes}" if missing_nodes else "")
                    + "."
                )
                crit_dur = DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                    diagnostic_message=crit_diag,
                )
                crit_branch = successors[0]
                evaluated_blocks[fn] = {
                    "join_node_id": jn,
                    "enclosed": enclosed_all,
                    "critical_duration_sec": None,
                    "total_work_sec": None if has_missing_work else total_work_sec,
                    "total_va_sec": 0.0 if has_missing_work else total_va_sec,
                    "ops_sec": 0.0,
                    "va_sec": 0.0,
                    "nnva_sec": 0.0,
                    "nva_sec": 0.0,
                    "unknown_sec": 0.0,
                    "setup_sec": 0.0,
                    "wait_sec": 0.0,
                    "crit_ops_sec": 0.0,
                    "crit_va_sec": 0.0,
                    "crit_nnva_sec": 0.0,
                    "crit_nva_sec": 0.0,
                    "crit_unknown_sec": 0.0,
                    "crit_setup_sec": 0.0,
                    "crit_wait_sec": 0.0,
                    "missing_nodes": missing_nodes,
                    "missing_edges": missing_wait_edges,
                    "wait_diagnostics": block_wait_diags,
                }
                crit_work_m = DurationMetric(
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                    diagnostic_message=crit_diag,
                )
                crit_va_m = DurationMetric(
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                )
                crit_nnva_m = DurationMetric(
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                )
                crit_nva_m = DurationMetric(
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                )
                crit_unk_m = DurationMetric(
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges,
                )
                crit_path_var = None
            else:
                crit_branch = max(successors, key=lambda s: (branch_durations_sec[s], s))
                max_sec = branch_durations_sec[crit_branch]
                crit_dur = DurationMetric(
                    value_seconds=max_sec,
                    display_value=self._to_display(max_sec),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                crit_bd = branch_breakdowns[crit_branch]
                evaluated_blocks[fn] = {
                    "join_node_id": jn,
                    "enclosed": enclosed_all,
                    "critical_duration_sec": max_sec,
                    "total_work_sec": total_work_sec,
                    "total_va_sec": total_va_sec,
                    "ops_sec": crit_bd["ops_sec"],
                    "va_sec": crit_bd["va_sec"],
                    "nnva_sec": crit_bd["nnva_sec"],
                    "nva_sec": crit_bd["nva_sec"],
                    "unknown_sec": crit_bd["unknown_sec"],
                    "setup_sec": crit_bd["setup_sec"],
                    "wait_sec": crit_bd["wait_sec"],
                    "crit_ops_sec": crit_bd["ops_sec"],
                    "crit_va_sec": crit_bd["va_sec"],
                    "crit_nnva_sec": crit_bd["nnva_sec"],
                    "crit_nva_sec": crit_bd["nva_sec"],
                    "crit_unknown_sec": crit_bd["unknown_sec"],
                    "crit_setup_sec": crit_bd["setup_sec"],
                    "crit_wait_sec": crit_bd["wait_sec"],
                    "missing_nodes": [],
                    "missing_edges": [],
                    "wait_diagnostics": [],
                }
                crit_work_m = DurationMetric(
                    value_seconds=crit_bd["ops_sec"],
                    display_value=self._to_display(crit_bd["ops_sec"]),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                crit_va_m = DurationMetric(
                    value_seconds=crit_bd["va_sec"],
                    display_value=self._to_display(crit_bd["va_sec"]),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                crit_nnva_m = DurationMetric(
                    value_seconds=crit_bd["nnva_sec"],
                    display_value=self._to_display(crit_bd["nnva_sec"]),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                crit_nva_m = DurationMetric(
                    value_seconds=crit_bd["nva_sec"],
                    display_value=self._to_display(crit_bd["nva_sec"]),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )
                crit_unk_m = DurationMetric(
                    value_seconds=crit_bd["unknown_sec"],
                    display_value=self._to_display(crit_bd["unknown_sec"]),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )

                # Critical-path temporal efficiency VAR
                crit_ver = (crit_bd["va_sec"] / max_sec * 100.0) if max_sec > 0 else 0.0
                crit_upp = ((crit_bd["va_sec"] + crit_bd["unknown_sec"]) / max_sec * 100.0) if max_sec > 0 else 0.0
                crit_path_var = SpecificationVAR(
                    verified_var_pct=round(crit_ver, 4),
                    upper_bound_var_pct=round(crit_upp, 4),
                    status=MetricStatus.COMPLETE,
                    has_unknown_classifications=crit_bd["unknown_sec"] > 0,
                )

            self._parallel_block_breakdowns[fn] = evaluated_blocks[fn]

            results.append(
                ParallelBlockAnalytics(
                    fork_node_id=fn,
                    join_node_id=jn,
                    branch_count=len(successors),
                    critical_branch_id=crit_branch,
                    critical_duration=crit_dur,
                    total_work_content=tot_work,
                    total_va_work_content=total_va_m,
                    critical_path_var=crit_path_var,
                    work_content_var=work_cont_var,
                    branch_durations=branch_durations,
                    critical_work_content=crit_work_m,
                    critical_va_duration=crit_va_m,
                    critical_nnva_duration=crit_nnva_m,
                    critical_nva_duration=crit_nva_m,
                    critical_unknown_duration=crit_unk_m,
                )
            )

        # Sort results deterministically by fork_node_id
        results.sort(key=lambda pb: (pb.fork_node_id, pb.join_node_id))
        return results

    def _analyze_routes(
        self,
        graph: ProcessGraph,
        validation: ValidationResult,
        parallel_blocks: List[ParallelBlockAnalytics],
        has_xor: bool = False,
    ) -> List[RouteAnalytics]:
        """Enumerate and evaluate all distinct alternative routes through the process graph."""
        routes: List[RouteAnalytics] = []

        # Build forward adjacency for forward DAG G_fwd
        adj_fwd: Dict[str, List[ProcessEdge]] = defaultdict(list)
        for e in graph.edges:
            if not e.is_feedback_loop:
                adj_fwd[e.source_node_id].append(e)

        # Sort outgoing edges deterministically
        for nid in adj_fwd:
            adj_fwd[nid].sort(key=lambda e: (e.target_node_id, e.edge_id))

        start_nodes = sorted([nid for nid, n in graph.nodes.items() if n.node_type == NodeType.START_EVENT])
        end_nodes = set(nid for nid, n in graph.nodes.items() if n.node_type == NodeType.END_EVENT)

        # Index parallel blocks by fork_node_id
        parallel_block_map = {pb.fork_node_id: pb for pb in parallel_blocks}

        # DFS to find all distinct paths from START to END
        raw_paths: List[Tuple[List[str], List[str], Optional[float]]] = []

        def dfs_paths(
            curr_node: str,
            curr_nodes: List[str],
            curr_edges: List[str],
            curr_prob: Optional[float],
        ) -> None:
            if curr_node in end_nodes:
                raw_paths.append((list(curr_nodes), list(curr_edges), curr_prob))
                return

            # Check if curr_node is an SESE fork
            if curr_node in parallel_block_map:
                pb = parallel_block_map[curr_node]
                # Concurrency synchronization: path jumps across composite block to join node
                jn = pb.join_node_id
                # Find outgoing edge from join
                for edge in adj_fwd.get(jn, []):
                    edge_prob = None
                    if edge.route_selection_probability:
                        edge_prob = edge.route_selection_probability.normalized_value

                    next_prob = curr_prob
                    if edge_prob is not None:
                        next_prob = (curr_prob * edge_prob) if curr_prob is not None else edge_prob

                    dfs_paths(
                        edge.target_node_id,
                        curr_nodes + [jn, edge.target_node_id],
                        curr_edges + [f"parallel_block({pb.fork_node_id}->{jn})", edge.edge_id],
                        next_prob,
                    )
                if not adj_fwd.get(jn, []) and jn in end_nodes:
                    raw_paths.append((curr_nodes + [jn], curr_edges + [f"parallel_block({pb.fork_node_id}->{jn})"], curr_prob))
                return

            for edge in adj_fwd.get(curr_node, []):
                edge_prob = None
                if edge.route_selection_probability:
                    edge_prob = edge.route_selection_probability.normalized_value

                next_prob = curr_prob
                if edge_prob is not None:
                    next_prob = (curr_prob * edge_prob) if curr_prob is not None else edge_prob

                dfs_paths(
                    edge.target_node_id,
                    curr_nodes + [edge.target_node_id],
                    curr_edges + [edge.edge_id],
                    next_prob,
                )

        for sn in start_nodes:
            dfs_paths(sn, [sn], [], 1.0 if (has_xor or len(start_nodes) == 1) else None)

        # Sort raw paths deterministically
        raw_paths.sort(key=lambda p: (len(p[0]), p[0]))

        # If there are no XOR splits and exactly 1 path was found, path probability is 1.0
        if not has_xor and len(raw_paths) == 1:
            raw_paths[0] = (raw_paths[0][0], raw_paths[0][1], 1.0)

        # Evaluate each route
        for idx, (path_nodes, path_edges, path_prob) in enumerate(raw_paths, start=1):
            route_id = f"route_{idx:02d}"
            r_analytics = self._evaluate_single_route(
                graph=graph,
                route_id=route_id,
                node_seq=path_nodes,
                edge_seq=path_edges,
                path_prob=path_prob,
                parallel_block_map=parallel_block_map,
            )
            routes.append(r_analytics)

        return routes

    def _evaluate_single_route(
        self,
        graph: ProcessGraph,
        route_id: str,
        node_seq: List[str],
        edge_seq: List[str],
        path_prob: Optional[float],
        parallel_block_map: Dict[str, ParallelBlockAnalytics],
    ) -> RouteAnalytics:
        """Evaluate detailed lead time, work content, and Specification VAR for a single route."""
        total_ops_sec = 0.0
        total_setup_sec = 0.0
        total_wait_sec = 0.0

        va_sec = 0.0
        nnva_sec = 0.0
        nva_sec = 0.0
        unknown_sec = 0.0

        missing_nodes: List[str] = []
        missing_wait_edges: List[str] = []
        wait_edge_diags: List[str] = []
        pb_missing_ops = False
        unallocated_setup_nodes: List[str] = []

        # Edge lookup
        edge_map = {e.edge_id: e for e in graph.edges}

        for nid in node_seq:
            if nid in parallel_block_map:
                pb = parallel_block_map[nid]
                bd = self._parallel_block_breakdowns.get(nid, {})
                if pb.critical_duration.value_seconds is not None:
                    total_ops_sec += bd.get("crit_ops_sec", bd.get("ops_sec", 0.0))
                    va_sec += bd.get("crit_va_sec", bd.get("va_sec", 0.0))
                    nnva_sec += bd.get("crit_nnva_sec", bd.get("nnva_sec", 0.0))
                    nva_sec += bd.get("crit_nva_sec", bd.get("nva_sec", 0.0))
                    unknown_sec += bd.get("crit_unknown_sec", bd.get("unknown_sec", 0.0))
                    total_setup_sec += bd.get("crit_setup_sec", bd.get("setup_sec", 0.0))
                    total_wait_sec += bd.get("crit_wait_sec", bd.get("wait_sec", 0.0))
                else:
                    pb_nodes = list(pb.critical_duration.missing_node_ids or bd.get("missing_nodes", []))
                    pb_edges = list(pb.critical_duration.missing_edge_ids or bd.get("missing_edges", []))
                    if pb_nodes:
                        missing_nodes.extend(pb_nodes)
                        pb_missing_ops = True
                    if pb_edges:
                        missing_wait_edges.extend(pb_edges)
                        wait_edge_diags.extend(bd.get("wait_diagnostics", []))
                continue

            node = graph.nodes.get(nid)
            if not node:
                continue

            if node.node_type in (NodeType.OPERATION, NodeType.QUALITY_INSPECTION):
                if (
                    node.timing
                    and node.timing.cycle_time
                    and node.timing.cycle_time.canonical_seconds is not None
                ):
                    c_sec = node.timing.cycle_time.canonical_seconds
                    total_ops_sec += c_sec
                    cat = (
                        node.classification.normalized_value
                        if hasattr(node.classification, "normalized_value")
                        else node.classification
                    )
                    if cat == ClassificationCategory.VA:
                        va_sec += c_sec
                    elif cat == ClassificationCategory.NNVA:
                        nnva_sec += c_sec
                    elif cat == ClassificationCategory.NVA:
                        nva_sec += c_sec
                    else:
                        unknown_sec += c_sec
                else:
                    missing_nodes.append(nid)

                if node.timing and node.timing.setup_time:
                    if node.timing.setup_allocation_basis == SetupAllocationBasis.PER_UNIT:
                        if node.timing.setup_time.canonical_seconds is not None:
                            total_setup_sec += node.timing.setup_time.canonical_seconds
                        else:
                            unallocated_setup_nodes.append(nid)
                    else:
                        # Setup is declared with UNKNOWN or PER_BATCH basis without batch size
                        unallocated_setup_nodes.append(nid)

                if node.timing and node.timing.queue_time:
                    if node.timing.queue_time.canonical_seconds is not None:
                        total_wait_sec += node.timing.queue_time.canonical_seconds

        # Evaluate edge buffers along route using the canonical six-state BufferEpistemicState contract
        for eid in edge_seq:
            if eid in edge_map:
                e = edge_map[eid]
                buf_res = resolve_effective_buffer_state(e)
                if buf_res.effective_state == BufferEpistemicState.PROVIDED and e.buffer_time is not None:
                    total_wait_sec += e.buffer_time.canonical_seconds or 0.0
                elif buf_res.effective_state == BufferEpistemicState.NOT_APPLICABLE:
                    # Explicitly inapplicable or documented legacy unannotated edge (contributes 0.0, not missing)
                    continue
                elif buf_res.effective_state in _UNRESOLVED_BUFFER_STATES or not buf_res.is_invariant_valid:
                    missing_wait_edges.append(eid)
                    wait_edge_diags.append(self._resolve_buffer_diagnostic(e, buf_res))

        missing_nodes = self._dedupe_preserve_order(missing_nodes)
        missing_wait_edges = self._dedupe_preserve_order(missing_wait_edges)
        wait_edge_diags = self._dedupe_preserve_order(wait_edge_diags)
        unallocated_setup_nodes = self._dedupe_preserve_order(unallocated_setup_nodes)

        has_missing_ops = len(missing_nodes) > 0
        has_incomplete_work_content = has_missing_ops or (pb_missing_ops or (len(missing_wait_edges) > 0 and any(nid in parallel_block_map for nid in node_seq) and any(
            parallel_block_map[nid].critical_work_content is not None
            and parallel_block_map[nid].critical_work_content.status != MetricStatus.COMPLETE
            for nid in node_seq
            if nid in parallel_block_map
        )))
        has_unallocated_setup = len(unallocated_setup_nodes) > 0
        has_incomplete_wait = len(missing_wait_edges) > 0
        total_lead_sec = total_ops_sec + total_setup_sec + total_wait_sec

        def make_work_metric(val: Optional[float], diag: Optional[str] = None) -> DurationMetric:
            if has_incomplete_work_content or val is None:
                return DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=missing_nodes,
                    missing_edge_ids=missing_wait_edges if not has_missing_ops else [],
                    diagnostic_message=diag
                    or (f"Missing cycle times on node(s): {missing_nodes}" if missing_nodes else "Critical branch work incomplete due to unresolved branch edge waiting times."),
                )
            return DurationMetric(
                value_seconds=val,
                display_value=self._to_display(val),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
                diagnostic_message=diag,
            )

        # Setup duration metric handling (independent of edge buffers unless parallel crit branch blocked)
        if has_unallocated_setup:
            setup_diag = (
                f"Setup time declared on node(s) {unallocated_setup_nodes} with UNKNOWN or PER_BATCH basis "
                "cannot be allocated per unit without fabrication."
            )
            setup_duration_m = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=unallocated_setup_nodes,
                diagnostic_message=setup_diag,
            )
        elif has_incomplete_work_content:
            setup_duration_m = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=missing_nodes,
                missing_edge_ids=missing_wait_edges if not has_missing_ops else [],
                diagnostic_message="Setup duration is INCOMPLETE due to incomplete route/parallel block operation resolution.",
            )
        else:
            setup_duration_m = DurationMetric(
                value_seconds=total_setup_sec,
                display_value=self._to_display(total_setup_sec),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
            )

        # Waiting duration metric handling (dependent on queues + edge buffers)
        if has_incomplete_wait:
            partial_wait_disp = self._to_display(total_wait_sec)
            wait_diag = (
                f"Waiting duration on '{route_id}' is INCOMPLETE due to unresolved buffer evidence on "
                f"edge(s): {'; '.join(wait_edge_diags)}. "
                f"Known-component partial waiting subtotal (excluding unresolved buffers; "
                f"NOT a complete physical waiting total): {partial_wait_disp:.4f} {self.target_unit.value} "
                f"({total_wait_sec:.4f} s)."
            )
            waiting_duration_m = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_edge_ids=missing_wait_edges,
                diagnostic_message=wait_diag,
            )
        elif has_missing_ops:
            waiting_duration_m = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=missing_nodes,
                diagnostic_message=f"Waiting duration incomplete alongside missing operation cycle times on: {missing_nodes}.",
            )
        else:
            waiting_duration_m = DurationMetric(
                value_seconds=total_wait_sec,
                display_value=self._to_display(total_wait_sec),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
            )

        # Total lead time metric handling (dependent on ops + setup + waiting)
        is_route_lead_incomplete = has_missing_ops or has_unallocated_setup or has_incomplete_wait or has_incomplete_work_content
        if is_route_lead_incomplete:
            lead_reasons: List[str] = []
            if has_missing_ops:
                lead_reasons.append(f"missing operation cycle time on node(s): {missing_nodes}")
            if has_unallocated_setup:
                lead_reasons.append(f"unallocated setup on node(s): {unallocated_setup_nodes}")
            if has_incomplete_wait:
                lead_reasons.append(f"unresolved buffer waiting evidence on edge(s): {'; '.join(wait_edge_diags)}")
            partial_lead_disp = self._to_display(total_lead_sec)
            lead_diag = (
                f"Route lead time is INCOMPLETE due to {'; '.join(lead_reasons)}. "
                f"Known-component partial lead-time subtotal (excluding missing inputs; "
                f"NOT a complete physical lead time): {partial_lead_disp:.4f} {self.target_unit.value} "
                f"({total_lead_sec:.4f} s)."
            )
            all_lead_missing_nodes = self._dedupe_preserve_order(missing_nodes + unallocated_setup_nodes)
            total_lead_m = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=all_lead_missing_nodes,
                missing_edge_ids=missing_wait_edges,
                diagnostic_message=lead_diag,
            )
        else:
            total_lead_m = DurationMetric(
                value_seconds=total_lead_sec,
                display_value=self._to_display(total_lead_sec),
                unit=self.target_unit,
                status=MetricStatus.COMPLETE,
            )

        # Specification VAR metric handling
        if is_route_lead_incomplete or total_lead_sec <= 0:
            spec_var = SpecificationVAR(
                verified_var_pct=None,
                upper_bound_var_pct=None,
                status=MetricStatus.INCOMPLETE if is_route_lead_incomplete else MetricStatus.UNAVAILABLE,
                diagnostic_message=(
                    "VAR is incomplete because dependent route total_lead_time is INCOMPLETE (missing cycle times, unallocated setups, or unresolved edge buffers)."
                    if is_route_lead_incomplete
                    else "Lead time is zero."
                ),
            )
        else:
            ver_var = (va_sec / total_lead_sec * 100.0)
            upp_var = ((va_sec + unknown_sec) / total_lead_sec * 100.0)
            spec_var = SpecificationVAR(
                verified_var_pct=round(ver_var, 4),
                upper_bound_var_pct=round(upp_var, 4),
                status=MetricStatus.COMPLETE,
                has_unknown_classifications=unknown_sec > 0,
            )

        # Evaluate rework loops associated with this route
        rework_loops = self._evaluate_rework_loops_for_route(graph, node_seq, total_lead_sec, is_route_lead_incomplete)

        return RouteAnalytics(
            route_id=route_id,
            node_sequence=node_seq,
            edge_sequence=edge_seq,
            path_probability=round(path_prob, 4) if path_prob is not None else None,
            operation_work_content=make_work_metric(total_ops_sec),
            setup_duration=setup_duration_m,
            waiting_duration=waiting_duration_m,
            total_lead_time=total_lead_m,
            va_duration=make_work_metric(va_sec),
            nnva_duration=make_work_metric(nnva_sec),
            nva_duration=make_work_metric(nva_sec),
            unknown_duration=make_work_metric(unknown_sec),
            specification_var=spec_var,
            rework_loops=rework_loops,
        )

    def _evaluate_rework_loops_for_route(
        self,
        graph: ProcessGraph,
        route_nodes: List[str],
        nominal_lead_sec: float,
        is_route_lead_incomplete: bool,
    ) -> List[ReworkLoopAnalytics]:
        """Compute complete rework loop traversal, deterministic k-pass, and geometric expected duration."""
        rework_analytics: List[ReworkLoopAnalytics] = []
        route_node_set = set(route_nodes)

        for fb in graph.edges:
            if fb.is_feedback_loop and fb.source_node_id in route_node_set and fb.target_node_id in route_node_set:
                src = fb.source_node_id
                tgt = fb.target_node_id

                # Calculate complete loop work content (operations, setups, queue dwell, edge buffers)
                loop_sec = 0.0
                has_missing = False
                missing_nodes: List[str] = []
                missing_edges: List[str] = []

                # Find forward path of nodes and edges from tgt to src
                loop_nodes, loop_edges = self._find_path_nodes_and_edges(graph, source=tgt, target=src)

                # Sum operations cycle time, allocated setup, and queue dwell
                for nid in loop_nodes:
                    node = graph.nodes[nid]
                    if node.node_type in (NodeType.OPERATION, NodeType.QUALITY_INSPECTION):
                        if (
                            node.timing
                            and node.timing.cycle_time
                            and node.timing.cycle_time.canonical_seconds is not None
                        ):
                            loop_sec += node.timing.cycle_time.canonical_seconds
                        else:
                            has_missing = True
                            missing_nodes.append(nid)

                        if node.timing and node.timing.setup_time:
                            if node.timing.setup_allocation_basis == SetupAllocationBasis.PER_UNIT:
                                if node.timing.setup_time.canonical_seconds is not None:
                                    loop_sec += node.timing.setup_time.canonical_seconds
                                else:
                                    has_missing = True
                                    missing_nodes.append(nid)
                            else:
                                has_missing = True
                                missing_nodes.append(nid)

                        if node.timing and node.timing.queue_time:
                            if node.timing.queue_time.canonical_seconds is not None:
                                loop_sec += node.timing.queue_time.canonical_seconds

                # Sum edge buffers along the forward rework loop path and feedback edge
                edge_map = {e.edge_id: e for e in graph.edges}
                loop_edge_diags: List[str] = []
                for eid in loop_edges:
                    if eid in edge_map:
                        e = edge_map[eid]
                        buf_res = resolve_effective_buffer_state(e)
                        if buf_res.effective_state == BufferEpistemicState.PROVIDED and e.buffer_time is not None:
                            loop_sec += e.buffer_time.canonical_seconds or 0.0
                        elif buf_res.effective_state == BufferEpistemicState.NOT_APPLICABLE:
                            continue
                        elif buf_res.effective_state in _UNRESOLVED_BUFFER_STATES or not buf_res.is_invariant_valid:
                            has_missing = True
                            missing_edges.append(eid)
                            loop_edge_diags.append(self._resolve_buffer_diagnostic(e, buf_res))

                # Include the feedback edge's own buffer when declared / check unresolved states
                fb_buf_res = resolve_effective_buffer_state(fb)
                if fb_buf_res.effective_state == BufferEpistemicState.PROVIDED and fb.buffer_time is not None:
                    loop_sec += fb.buffer_time.canonical_seconds or 0.0
                elif fb_buf_res.effective_state in _UNRESOLVED_BUFFER_STATES or not fb_buf_res.is_invariant_valid:
                    has_missing = True
                    missing_edges.append(fb.edge_id)
                    loop_edge_diags.append(self._resolve_buffer_diagnostic(fb, fb_buf_res))

                missing_nodes = self._dedupe_preserve_order(missing_nodes)
                missing_edges = self._dedupe_preserve_order(missing_edges)
                loop_edge_diags = self._dedupe_preserve_order(loop_edge_diags)

                if has_missing:
                    loop_diag = (
                        "Rework loop cycle time is INCOMPLETE due to missing timing, unallocated setups, "
                        "or unresolved buffer evidence"
                        + (f": {'; '.join(loop_edge_diags)}." if loop_edge_diags else ".")
                    )
                    loop_metric = DurationMetric(
                        value_seconds=None,
                        display_value=None,
                        unit=self.target_unit,
                        status=MetricStatus.INCOMPLETE,
                        missing_node_ids=missing_nodes,
                        missing_edge_ids=missing_edges,
                        diagnostic_message=loop_diag,
                    )
                else:
                    loop_metric = DurationMetric(
                        value_seconds=loop_sec,
                        display_value=self._to_display(loop_sec),
                        unit=self.target_unit,
                        status=MetricStatus.COMPLETE,
                    )

                # Deterministic scenarios k in {0, 1, 2}
                scenarios: List[ReworkScenario] = []
                for k in (0, 1, 2):
                    if has_missing or is_route_lead_incomplete or nominal_lead_sec <= 0:
                        add_metric = DurationMetric(
                            status=MetricStatus.INCOMPLETE,
                            missing_node_ids=missing_nodes,
                            missing_edge_ids=missing_edges,
                        )
                        tot_metric = DurationMetric(
                            status=MetricStatus.INCOMPLETE,
                            missing_node_ids=missing_nodes,
                            missing_edge_ids=missing_edges,
                        )
                    else:
                        add_sec = k * loop_sec
                        tot_sec = nominal_lead_sec + add_sec
                        add_metric = DurationMetric(
                            value_seconds=add_sec,
                            display_value=self._to_display(add_sec),
                            unit=self.target_unit,
                            status=MetricStatus.COMPLETE,
                        )
                        tot_metric = DurationMetric(
                            value_seconds=tot_sec,
                            display_value=self._to_display(tot_sec),
                            unit=self.target_unit,
                            status=MetricStatus.COMPLETE,
                        )
                    scenarios.append(
                        ReworkScenario(
                            iteration_count=k,
                            additional_rework_duration=add_metric,
                            total_route_duration=tot_metric,
                        )
                    )

                # Probabilistic expected rework duration (geometric series)
                prob = None
                exp_metric = None
                if fb.process_failure_probability:
                    prob = fb.process_failure_probability.normalized_value
                    if prob is not None and not (0.0 <= prob < 1.0):
                        exp_metric = DurationMetric(
                            status=MetricStatus.UNAVAILABLE,
                            diagnostic_message="Defect probability must be in [0.0, 1.0) for geometric series convergence.",
                        )
                    elif has_missing or is_route_lead_incomplete or nominal_lead_sec <= 0:
                        exp_metric = DurationMetric(
                            status=MetricStatus.INCOMPLETE,
                            missing_node_ids=missing_nodes,
                            missing_edge_ids=missing_edges,
                            diagnostic_message="Expected rework duration is INCOMPLETE due to missing timing inputs on route or loop.",
                        )
                    else:
                        exp_add_sec = (prob / (1.0 - prob)) * loop_sec
                        exp_metric = DurationMetric(
                            value_seconds=exp_add_sec,
                            display_value=self._to_display(exp_add_sec),
                            unit=self.target_unit,
                            status=MetricStatus.COMPLETE,
                        )

                rework_analytics.append(
                    ReworkLoopAnalytics(
                        feedback_edge_id=fb.edge_id,
                        source_node_id=src,
                        target_node_id=tgt,
                        loop_cycle_time=loop_metric,
                        defect_probability=prob,
                        expected_additional_duration=exp_metric,
                        deterministic_scenarios=scenarios,
                    )
                )

        return rework_analytics

    def _compute_probabilistic_summary(
        self, routes: List[RouteAnalytics]
    ) -> Tuple[
        Optional[DurationMetric],
        Optional[SpecificationVAR],
        Optional[DurationMetric],
        Optional[DurationMetric],
    ]:
        """Compute XOR expected lead time, expected VAR, and scenario interval bounds."""
        if not routes:
            return None, None, None, None

        valid_lead_routes = [
            r
            for r in routes
            if r.total_lead_time.status == MetricStatus.COMPLETE
            and r.total_lead_time.value_seconds is not None
        ]
        incomplete_lead_routes = [
            r
            for r in routes
            if r.total_lead_time.status != MetricStatus.COMPLETE
            or r.total_lead_time.value_seconds is None
        ]

        if incomplete_lead_routes:
            all_missing_nodes = self._dedupe_preserve_order(
                [nid for r in incomplete_lead_routes for nid in r.total_lead_time.missing_node_ids]
            )
            all_missing_edges = self._dedupe_preserve_order(
                [eid for r in incomplete_lead_routes for eid in r.total_lead_time.missing_edge_ids]
            )
            incomp_route_ids = [r.route_id for r in incomplete_lead_routes]
            partial_note = ""
            if valid_lead_routes:
                p_min = min(r.total_lead_time.display_value for r in valid_lead_routes if r.total_lead_time.display_value is not None)
                p_max = max(r.total_lead_time.display_value for r in valid_lead_routes if r.total_lead_time.display_value is not None)
                partial_note = (
                    f" Known complete-route partial subset covers {len(valid_lead_routes)}/{len(routes)} "
                    f"route(s) [{p_min:.4f}, {p_max:.4f}] {self.target_unit.value} — partial only, not complete bounds."
                )

            bound_diag = (
                f"Route scenario bounds are INCOMPLETE because {len(incomplete_lead_routes)}/{len(routes)} "
                f"route(s) have incomplete lead time ({incomp_route_ids}).{partial_note}"
            )
            incomp_bound = DurationMetric(
                value_seconds=None,
                display_value=None,
                unit=self.target_unit,
                status=MetricStatus.INCOMPLETE,
                missing_node_ids=all_missing_nodes,
                missing_edge_ids=all_missing_edges,
                diagnostic_message=bound_diag,
            )

            all_have_probs = all(r.path_probability is not None for r in routes)
            prob_sum_ok = all_have_probs and abs(sum(r.path_probability for r in routes) - 1.0) <= 1e-4
            if prob_sum_ok:
                exp_lt = DurationMetric(
                    value_seconds=None,
                    display_value=None,
                    unit=self.target_unit,
                    status=MetricStatus.INCOMPLETE,
                    missing_node_ids=all_missing_nodes,
                    missing_edge_ids=all_missing_edges,
                    diagnostic_message=(
                        f"Expected lead time is INCOMPLETE due to incomplete lead time on route(s): {incomp_route_ids}."
                    ),
                )
                exp_var = SpecificationVAR(
                    status=MetricStatus.INCOMPLETE if valid_lead_routes else MetricStatus.UNAVAILABLE,
                    diagnostic_message=(
                        f"Expected VAR unavailable/incomplete because route(s) {incomp_route_ids} lack complete lead times."
                    ),
                )
                return exp_lt, exp_var, incomp_bound, incomp_bound

            unavail_lt = DurationMetric(
                status=MetricStatus.UNAVAILABLE,
                missing_node_ids=all_missing_nodes,
                missing_edge_ids=all_missing_edges,
                diagnostic_message="Probabilistic expected lead time unavailable: route probabilities absent or route lead times incomplete.",
            )
            unavail_var = SpecificationVAR(
                status=MetricStatus.UNAVAILABLE,
                diagnostic_message="Expected VAR unavailable: route probabilities absent or route lead times incomplete.",
            )
            return unavail_lt, unavail_var, incomp_bound, incomp_bound

        min_sec = min(r.total_lead_time.value_seconds for r in valid_lead_routes)
        max_sec = max(r.total_lead_time.value_seconds for r in valid_lead_routes)

        min_bound = DurationMetric(
            value_seconds=min_sec,
            display_value=self._to_display(min_sec),
            unit=self.target_unit,
            status=MetricStatus.COMPLETE,
        )
        max_bound = DurationMetric(
            value_seconds=max_sec,
            display_value=self._to_display(max_sec),
            unit=self.target_unit,
            status=MetricStatus.COMPLETE,
        )

        # Check if all routes have declared probabilities summing to 1.0
        all_have_probs = all(r.path_probability is not None for r in routes)
        if all_have_probs and len(routes) == len(valid_lead_routes):
            prob_sum = sum(r.path_probability for r in routes)
            if abs(prob_sum - 1.0) <= 1e-4:
                exp_lt_sec = sum(r.path_probability * r.total_lead_time.value_seconds for r in routes)
                exp_va_sec = sum(r.path_probability * (r.va_duration.value_seconds or 0.0) for r in routes)
                exp_unk_sec = sum(r.path_probability * (r.unknown_duration.value_seconds or 0.0) for r in routes)

                exp_lt = DurationMetric(
                    value_seconds=exp_lt_sec,
                    display_value=self._to_display(exp_lt_sec),
                    unit=self.target_unit,
                    status=MetricStatus.COMPLETE,
                )

                ver_var = (exp_va_sec / exp_lt_sec * 100.0) if exp_lt_sec > 0 else 0.0
                upp_var = ((exp_va_sec + exp_unk_sec) / exp_lt_sec * 100.0) if exp_lt_sec > 0 else 0.0

                exp_var = SpecificationVAR(
                    verified_var_pct=round(ver_var, 4),
                    upper_bound_var_pct=round(upp_var, 4),
                    status=MetricStatus.COMPLETE,
                    has_unknown_classifications=exp_unk_sec > 0,
                )
                return exp_lt, exp_var, min_bound, max_bound

        # Probabilities absent or incomplete: expected metrics are UNAVAILABLE
        exp_lt = DurationMetric(
            status=MetricStatus.UNAVAILABLE,
            diagnostic_message="Probabilistic expected lead time unavailable: route probabilities absent or sum != 1.0.",
        )
        exp_var = SpecificationVAR(
            status=MetricStatus.UNAVAILABLE,
            diagnostic_message="Expected VAR unavailable: route probabilities absent or sum != 1.0.",
        )
        return exp_lt, exp_var, min_bound, max_bound

    def _subgraph_reachability(
        self, adj: Dict[str, List[str]], source: str, exclude: Set[str]
    ) -> Set[str]:
        """Find nodes reachable from source without traversing any node in exclude."""
        if source in exclude:
            return set()
        visited = {source}
        queue = deque([source])
        while queue:
            curr = queue.popleft()
            for nxt in adj.get(curr, []):
                if nxt not in visited and nxt not in exclude:
                    visited.add(nxt)
                    queue.append(nxt)
        return visited

    def _find_path_nodes_and_edges(
        self, graph: ProcessGraph, source: str, target: str
    ) -> Tuple[List[str], List[str]]:
        """Find node and edge sequence on directed path from source to target in forward flow."""
        if source == target:
            return [source], []
        adj: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for e in graph.edges:
            if not e.is_feedback_loop:
                adj[e.source_node_id].append((e.target_node_id, e.edge_id))

        queue = deque([([source], [])])
        visited = {source}
        while queue:
            node_path, edge_path = queue.popleft()
            curr = node_path[-1]
            if curr == target:
                return node_path, edge_path
            for nxt_node, edge_id in adj.get(curr, []):
                if nxt_node not in visited:
                    visited.add(nxt_node)
                    queue.append((node_path + [nxt_node], edge_path + [edge_id]))
        return [source, target], []
