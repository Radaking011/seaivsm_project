"""Compare an event log with a reference flowchart (rule-based, offline).

Reports missing, extra, out-of-order and repeated steps with the source rows
behind each finding. Activity names are matched only when identical after
normalisation; anything else must be mapped by the user.
"""

import re
from typing import Any, Optional

import pandas as pd

from src.specification.enums import NodeType
from src.specification.process_models import ProcessGraph

STEP_TYPES = {
    NodeType.OPERATION, NodeType.QUALITY_INSPECTION, NodeType.BUFFER_STORAGE,
    NodeType.TRANSPORT, NodeType.SUBPROCESS,
}


def _normalise(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _forward(graph: ProcessGraph) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {node_id: [] for node_id in graph.nodes}
    for edge in graph.edges:
        if not edge.is_feedback_loop and edge.source_node_id in edges and edge.target_node_id in edges:
            edges[edge.source_node_id].append(edge.target_node_id)
    return edges


def _reachable(edges: dict[str, list[str]], start: str) -> set[str]:
    seen: set[str] = set()
    stack = list(edges.get(start, []))
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(edges.get(node, []))
    return seen


def _can_finish(graph: ProcessGraph, edges: dict[str, list[str]], removed: Optional[str]) -> bool:
    """Whether the flowchart can still be completed without ``removed``."""
    targets = {t for successors in edges.values() for t in successors}
    starts = [i for i, n in graph.nodes.items() if n.node_type == NodeType.START_EVENT] \
        or [i for i in graph.nodes if i not in targets]
    memo: dict[str, bool] = {}

    def can(node_id: str, path: frozenset) -> bool:
        if node_id == removed or node_id in path:
            return False
        if node_id not in memo:
            node_type, successors = graph.nodes[node_id].node_type, edges[node_id]
            if node_type == NodeType.END_EVENT:
                memo[node_id] = True
            elif not successors:
                memo[node_id] = not any(n.node_type == NodeType.END_EVENT for n in graph.nodes.values())
            else:
                # A parallel fork needs every branch; other nodes need any one.
                combine = all if node_type == NodeType.PARALLEL_FORK_AND else any
                memo[node_id] = combine([can(s, path | {node_id}) for s in successors])
        return memo[node_id]

    return any([can(s, frozenset()) for s in starts])


def reference_steps(graph: ProcessGraph) -> list[dict[str, Any]]:
    """Activity nodes of the flowchart, flagged when every route passes through them."""
    edges = _forward(graph)
    complete = _can_finish(graph, edges, None)
    return [
        {"id": node_id, "name": node.name,
         "mandatory": complete and not _can_finish(graph, edges, node_id)}
        for node_id, node in graph.nodes.items()
        if node.node_type in STEP_TYPES
    ]


def suggest_mapping(graph: ProcessGraph, activities: list[str]) -> dict[str, str]:
    by_name = {_normalise(a): a for a in activities}
    return {s["id"]: by_name.get(_normalise(s["name"]), "") for s in reference_steps(graph)}


def check_conformance(graph: ProcessGraph, events: pd.DataFrame, mapping: dict[str, str]) -> dict[str, Any]:
    """Check every order in ``events`` against ``graph`` using ``mapping`` (step id -> activity)."""
    steps = {s["id"]: s for s in reference_steps(graph)}
    chosen = {step: activity for step, activity in mapping.items() if step in steps and activity}
    if len(set(chosen.values())) != len(chosen):
        raise ValueError("Each log activity can be matched to only one flowchart step.")

    result: dict[str, Any] = {"evaluated": False, "reason": "", "findings": [], "orders": [], "unmatched_steps": []}
    if not chosen:
        result["reason"] = "Match at least one flowchart step to a log activity."
        return result

    edges = _forward(graph)
    after = {step: _reachable(edges, step) for step in steps}
    step_of = {activity: step for step, activity in chosen.items()}
    rework: set[str] = set()
    for edge in graph.edges:
        if edge.is_feedback_loop:
            source, target = edge.source_node_id, edge.target_node_id
            rework |= {n for n in graph.nodes
                       if (n == target or n in _reachable(edges, target))
                       and (n == source or source in _reachable(edges, n))}

    result["unmatched_steps"] = [s["name"] for i, s in steps.items() if i not in chosen]
    complete = _can_finish(graph, edges, None)
    result["reason"] = "" if complete else (
        "The flowchart has no complete route from start to end, so missing steps cannot be judged.")

    frame = events.copy()
    frame["_start"] = pd.to_datetime(frame["start_time"], errors="coerce")

    def row(record) -> dict[str, Any]:
        return {
            "row": record.get("source_row_index"), "activity": record["activity"],
            "start_time": record.get("start_time"), "end_time": record.get("end_time"),
        }

    for case_id, group in frame.groupby("case_id", sort=False):
        ordered = group.sort_values("_start", na_position="last")
        records = ordered.to_dict("records")
        found: list[dict[str, Any]] = []

        def add(kind: str, step: str, detail: str, rows: list) -> None:
            found.append({"type": kind, "case_id": str(case_id), "step": step, "detail": detail,
                          "rows": [row(r) for r in rows]})

        seen: dict[str, list[dict]] = {}
        for record in records:
            step = step_of.get(record["activity"])
            if step is None:
                add("EXTRA", record["activity"], "In the log but not matched to any flowchart step.", [record])
            else:
                seen.setdefault(step, []).append(record)

        for step, activity in chosen.items():
            if step not in seen and steps[step]["mandatory"]:
                add("MISSING", steps[step]["name"], f"Every route requires it, but '{activity}' is not in this order.", [])

        firsts = [(step, rows[0]) for step, rows in seen.items() if pd.notna(rows[0]["_start"])]
        firsts.sort(key=lambda item: item[1]["_start"])
        for index, (earlier, first) in enumerate(firsts):
            for later, second in firsts[index + 1:]:
                if first["_start"] < second["_start"] and earlier in after[later] and later not in after[earlier]:
                    add("WRONG_ORDER", steps[later]["name"],
                        f"Ran after '{steps[earlier]['name']}', but the flowchart places it before.", [first, second])

        for step, rows in seen.items():
            if len(rows) > 1 and step not in rework:
                add("REPEATED", steps[step]["name"],
                    f"Ran {len(rows)} times with no rework loop in the flowchart.", rows)

        undated = int(ordered["_start"].isna().sum())
        result["findings"].extend(found)
        result["orders"].append({"case_id": str(case_id), "deviations": len(found), "events_without_start": undated})

    result["evaluated"] = True
    return result


def steps_in_flow_order(graph: ProcessGraph) -> list[str]:
    """Names of the activity nodes, following the arrows (rework loops ignored)."""
    edges = _forward(graph)
    waiting = {node_id: 0 for node_id in graph.nodes}
    for successors in edges.values():
        for target in successors:
            waiting[target] += 1
    order: list[str] = []
    remaining = list(graph.nodes)
    while remaining:
        # Earliest node with nothing before it; a leftover cycle is taken as found.
        node_id = next((n for n in remaining if waiting[n] <= 0), remaining[0])
        remaining.remove(node_id)
        order.append(node_id)
        for target in edges[node_id]:
            waiting[target] -= 1
    return [graph.nodes[n].name for n in order if graph.nodes[n].node_type in STEP_TYPES]
