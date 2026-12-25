from datetime import datetime, timezone

import pandas as pd
import pytest

from src.conformance import steps_in_flow_order, check_conformance, reference_steps, suggest_mapping
from src.ingestion import process_manufacturing_file
from src.specification.enums import ContainerFormat, InputRepresentation, NodeType
from src.specification.process_models import ProcessEdge, ProcessGraph, ProcessNode
from src.specification.provenance import GraphProvenance
from src.traceability import trace
from src.vsm_generator import CurrentStateVSMGenerator


def graph(nodes, links):
    provenance = GraphProvenance(
        source_file_name="test.png", file_sha256="0" * 64, container_format=list(ContainerFormat)[0],
        input_representation=list(InputRepresentation)[0], ingested_at_utc=datetime.now(timezone.utc),
        extractor_engine_version="test",
    )
    g = ProcessGraph(graph_id="g", name="g", provenance=provenance)
    for node_id, node_type in nodes:
        g.add_node(ProcessNode(node_id=node_id, name=node_id, node_type=node_type))
    for i, (a, b) in enumerate(links):
        g.add_edge(ProcessEdge(edge_id=f"e{i}", source_node_id=a, target_node_id=b))
    return g


def log(*activities):
    start = pd.Timestamp("2026-01-01 08:00")
    return pd.DataFrame([
        {"source_row_index": i, "case_id": "O1", "activity": a,
         "start_time": start + pd.Timedelta(hours=i), "end_time": start + pd.Timedelta(hours=i, minutes=30)}
        for i, a in enumerate(activities)
    ])


S, E, OP = NodeType.START_EVENT, NodeType.END_EVENT, NodeType.OPERATION
LINEAR = graph([("s", S), ("Cut", OP), ("Inspect", OP), ("Pack", OP), ("e", E)],
               [("s", "Cut"), ("Cut", "Inspect"), ("Inspect", "Pack"), ("Pack", "e")])
MAPPING = {"Cut": "Cut", "Inspect": "Inspect", "Pack": "Pack"}


def kinds(events, mapping=MAPPING, reference=LINEAR):
    return sorted((f["type"], f["step"]) for f in check_conformance(reference, events, mapping)["findings"])


def test_conforming_order_has_no_findings():
    assert kinds(log("Cut", "Inspect", "Pack")) == []


def test_missing_extra_wrong_order_and_repeat():
    assert kinds(log("Cut", "Pack")) == [("MISSING", "Inspect")]
    assert kinds(log("Cut", "Polish", "Inspect", "Pack")) == [("EXTRA", "Polish")]
    assert kinds(log("Cut", "Pack", "Inspect")) == [("WRONG_ORDER", "Inspect")]
    assert kinds(log("Cut", "Cut", "Inspect", "Pack")) == [("REPEATED", "Cut")]


def test_optional_and_parallel_branches():
    choice = graph([("s", S), ("x", NodeType.DECISION_GATEWAY_XOR), ("A", OP), ("B", OP), ("e", E)],
                   [("s", "x"), ("x", "A"), ("x", "B"), ("A", "e"), ("B", "e")])
    assert not any(s["mandatory"] for s in reference_steps(choice))
    both = graph([("s", S), ("f", NodeType.PARALLEL_FORK_AND), ("A", OP), ("B", OP), ("e", E)],
                 [("s", "f"), ("f", "A"), ("f", "B"), ("A", "e"), ("B", "e")])
    assert all(s["mandatory"] for s in reference_steps(both))


def test_names_are_never_guessed_and_nothing_mapped_is_not_evaluated():
    assert suggest_mapping(LINEAR, ["cut", "Inspection"]) == {"Cut": "cut", "Inspect": "", "Pack": ""}
    assert check_conformance(LINEAR, log("Cut"), {})["evaluated"] is False
    with pytest.raises(ValueError):
        check_conformance(LINEAR, log("Cut"), {"Cut": "Cut", "Pack": "Cut"})


def test_traced_values_match_the_map():
    events = process_manufacturing_file("data/raw/sample_cnc_production.csv").classified_events
    state = CurrentStateVSMGenerator().generate_current_state_vsm(events)
    for node in state.nodes:
        assert trace(events, "activity", activity=node.activity)["value"] == node.median_processing_time
    for edge in state.transitions:
        traced = trace(events, "wait", activity=edge.from_activity, target=edge.to_activity)
        assert traced["value"] == edge.median_waiting_time_minutes and traced["rows"]
    assert trace(events, "lead_time")["value"] == state.timeline.total_lead_time_minutes
    assert trace(events, "processing")["value"] == state.timeline.total_active_processing_minutes
    assert trace(events, "waiting")["value"] == state.timeline.total_waiting_time_minutes
    assert trace(events, "efficiency")["value"] == state.timeline.pce_pct


def test_steps_follow_the_arrows_not_the_node_order():
    reference = graph(
        [("s", NodeType.START_EVENT), ("Pack", NodeType.OPERATION), ("Cut", NodeType.OPERATION)],
        [("s", "Cut"), ("Cut", "Pack")],
    )
    names = [reference.nodes[n].name for n in ("Cut", "Pack")]
    assert steps_in_flow_order(reference) == names
