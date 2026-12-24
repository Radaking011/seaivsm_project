"""Tests for ProcessNode, ProcessEdge, and ProcessGraph data contracts."""

from datetime import datetime, timezone
import json
import pytest
from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    ContainerFormat,
    InformationType,
    InputRepresentation,
    NodeType,
    ReviewStatus,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.exceptions import (
    IdentifierError,
    TimingValidationError,
)
from src.specification.process_models import (
    BufferResolutionResult,
    NominalDuration,
    NominalTiming,
    ProcessEdge,
    ProcessGraph,
    ProcessNode,
    ResourceAssignment,
    resolve_effective_buffer_state,
)
from src.specification.provenance import (
    FieldProvenance,
    GraphProvenance,
    SourceLocation,
)

VALID_SHA256 = "a" * 64


def create_sample_provenance() -> GraphProvenance:
    return GraphProvenance(
        source_file_name="flow.bpmn",
        file_sha256=VALID_SHA256,
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        ingested_at_utc=datetime.now(timezone.utc),
        extractor_engine_version="1.0.0",
    )


def test_nominal_duration_computation():
    """Verify canonical seconds calculation and retention of original declared values."""
    dur = NominalDuration(declared_value=15.0, declared_unit=TimeScaleUnit.MINUTES)
    assert dur.declared_value == 15.0
    assert dur.declared_unit == TimeScaleUnit.MINUTES
    assert dur.canonical_seconds == 900.0


def test_nominal_duration_negative_and_nan_rejected():
    """Verify negative and non-finite declared values are rejected."""
    with pytest.raises(TimingValidationError, match="must be non-negative"):
        NominalDuration(declared_value=-5.0, declared_unit=TimeScaleUnit.MINUTES)

    with pytest.raises(TimingValidationError, match="must be finite"):
        NominalDuration(declared_value=float("nan"), declared_unit=TimeScaleUnit.SECONDS)


def test_setup_allocation_basis_default_and_explicit_values():
    """Verify setup_allocation_basis defaults to UNKNOWN and preserves explicit values."""
    # Default is UNKNOWN when unstated
    timing_default = NominalTiming(
        setup_time=NominalDuration(declared_value=45.0, declared_unit=TimeScaleUnit.MINUTES)
    )
    assert timing_default.setup_allocation_basis == SetupAllocationBasis.UNKNOWN

    # No inference: large setup does not infer PER_BATCH; small setup does not infer PER_UNIT
    timing_large = NominalTiming(setup_time=NominalDuration(declared_value=240.0, declared_unit=TimeScaleUnit.MINUTES))
    assert timing_large.setup_allocation_basis == SetupAllocationBasis.UNKNOWN

    timing_small = NominalTiming(setup_time=NominalDuration(declared_value=0.1, declared_unit=TimeScaleUnit.MINUTES))
    assert timing_small.setup_allocation_basis == SetupAllocationBasis.UNKNOWN

    # Explicit PER_BATCH
    timing_batch = NominalTiming(
        setup_time=NominalDuration(declared_value=30.0, declared_unit=TimeScaleUnit.MINUTES),
        setup_allocation_basis=SetupAllocationBasis.PER_BATCH,
    )
    assert timing_batch.setup_allocation_basis == SetupAllocationBasis.PER_BATCH

    # Explicit PER_UNIT
    timing_unit = NominalTiming(
        setup_time=NominalDuration(declared_value=0.5, declared_unit=TimeScaleUnit.MINUTES),
        setup_allocation_basis=SetupAllocationBasis.PER_UNIT,
    )
    assert timing_unit.setup_allocation_basis == SetupAllocationBasis.PER_UNIT

    # JSON round trip preserves basis
    for basis in (SetupAllocationBasis.UNKNOWN, SetupAllocationBasis.PER_BATCH, SetupAllocationBasis.PER_UNIT):
        t = NominalTiming(setup_time=NominalDuration(declared_value=10.0), setup_allocation_basis=basis)
        dumped = json.loads(t.model_dump_json())
        assert dumped["setup_allocation_basis"] == basis.value
        restored = NominalTiming.model_validate(dumped)
        assert restored.setup_allocation_basis == basis


def test_process_node_valid():
    """Verify valid ProcessNode construction."""
    node = ProcessNode(
        node_id="op_10",
        node_type=NodeType.OPERATION,
        name="CNC Milling",
        timing=NominalTiming(
            cycle_time=NominalDuration(declared_value=12.0, declared_unit=TimeScaleUnit.MINUTES)
        ),
        classification=FieldProvenance(
            normalized_value=ClassificationCategory.VA,
            extraction_confidence=0.95,
        ),
        resources=ResourceAssignment(
            machine_id=FieldProvenance(normalized_value="CNC_01"),
            operator_count=FieldProvenance(normalized_value=1),
        ),
    )
    assert node.node_id == "op_10"
    assert node.node_type == NodeType.OPERATION
    assert node.name == "CNC Milling"
    assert node.timing.cycle_time.canonical_seconds == 720.0
    assert node.classification.normalized_value == ClassificationCategory.VA


def test_process_node_blank_id_rejected():
    """Verify blank or whitespace-only node_id and name are rejected."""
    with pytest.raises(IdentifierError, match="must be a non-empty string"):
        ProcessNode(node_id="", node_type=NodeType.OPERATION, name="Milling")

    with pytest.raises(IdentifierError, match="must be a non-empty string"):
        ProcessNode(node_id="   ", node_type=NodeType.OPERATION, name="Milling")

    with pytest.raises(IdentifierError, match="must be a non-empty string"):
        ProcessNode(node_id="op_10", node_type=NodeType.OPERATION, name="   ")


def test_process_edge_route_vs_failure_probability_separation():
    """Verify strict separation between route selection and defect failure probabilities."""
    edge = ProcessEdge(
        edge_id="e_01",
        source_node_id="xor_split",
        target_node_id="op_rework",
        condition_label="Inspection Defect",
        route_selection_probability=FieldProvenance(normalized_value=0.15),
        process_failure_probability=FieldProvenance(normalized_value=0.03),
        is_feedback_loop=True,
    )
    assert edge.route_selection_probability.normalized_value == 0.15
    assert edge.process_failure_probability.normalized_value == 0.03
    assert edge.is_feedback_loop is True


def test_process_edge_invalid_probabilities():
    """Verify out-of-bounds probabilities are rejected."""
    with pytest.raises(TimingValidationError, match="must lie strictly within"):
        ProcessEdge(
            edge_id="e_01",
            source_node_id="n1",
            target_node_id="n2",
            route_selection_probability=FieldProvenance(normalized_value=1.5),
        )

    with pytest.raises(TimingValidationError, match="must lie strictly within"):
        ProcessEdge(
            edge_id="e_01",
            source_node_id="n1",
            target_node_id="n2",
            process_failure_probability=FieldProvenance(normalized_value=-0.05),
        )


def test_process_edge_blank_endpoints_rejected():
    """Verify blank source and target node IDs are rejected."""
    with pytest.raises(IdentifierError, match="must be a non-empty string"):
        ProcessEdge(edge_id="e_01", source_node_id="   ", target_node_id="n2")

    with pytest.raises(IdentifierError, match="must be a non-empty string"):
        ProcessEdge(edge_id="e_01", source_node_id="n1", target_node_id="")


def test_process_graph_construction_and_collection():
    """Verify building a graph and adding nodes and edges."""
    graph = ProcessGraph(
        graph_id="g_100",
        name="Milling Line Specification",
        provenance=create_sample_provenance(),
        product_family="Gearbox Housing",
    )
    
    n_start = ProcessNode(node_id="start_0", node_type=NodeType.START_EVENT, name="Raw Stock Input")
    n_mill = ProcessNode(
        node_id="mill_10",
        node_type=NodeType.OPERATION,
        name="Face Milling",
        timing=NominalTiming(
            cycle_time=NominalDuration(declared_value=8.0, declared_unit=TimeScaleUnit.MINUTES)
        ),
    )
    n_end = ProcessNode(node_id="end_0", node_type=NodeType.END_EVENT, name="Output Staging")
    
    graph.add_node(n_start)
    graph.add_node(n_mill)
    graph.add_node(n_end)
    
    e1 = ProcessEdge(edge_id="e1", source_node_id="start_0", target_node_id="mill_10")
    e2 = ProcessEdge(edge_id="e2", source_node_id="mill_10", target_node_id="end_0")
    graph.add_edge(e1)
    graph.add_edge(e2)
    
    assert len(graph.nodes) == 3
    assert len(graph.edges) == 2
    assert graph.nodes["mill_10"].timing.cycle_time.canonical_seconds == 480.0


def test_process_graph_serialization_round_trip():
    """Verify lossless serialization and deserialization via to_json and from_json."""
    graph = ProcessGraph(
        graph_id="g_roundtrip",
        name="Roundtrip Test Graph",
        provenance=create_sample_provenance(),
    )
    node = ProcessNode(
        node_id="op_1",
        node_type=NodeType.OPERATION,
        name="Stamping",
        timing=NominalTiming(
            cycle_time=NominalDuration(declared_value=25.0, declared_unit=TimeScaleUnit.SECONDS),
            setup_time=None,  # Explicit None preservation
        ),
        classification=FieldProvenance(
            normalized_value=ClassificationCategory.VA,
            extraction_confidence=None,  # Explicit None preservation
            source_location=SourceLocation(line_number=12, character_span=(50, 75)),
        ),
    )
    graph.add_node(node)
    
    edge = ProcessEdge(
        edge_id="edge_1",
        source_node_id="op_1",
        target_node_id="op_2",
        route_selection_probability=FieldProvenance(normalized_value=0.8),
        buffer_time=NominalDuration(declared_value=10.0, declared_unit=TimeScaleUnit.MINUTES),
    )
    graph.add_edge(edge)
    
    # JSON round trip
    json_str = graph.to_json()
    reconstructed = ProcessGraph.from_json(json_str)
    
    assert reconstructed.graph_id == graph.graph_id
    assert reconstructed.name == graph.name
    assert reconstructed.provenance.container_format == graph.provenance.container_format
    assert reconstructed.provenance.input_representation == graph.provenance.input_representation
    assert reconstructed.provenance.information_type == graph.provenance.information_type
    assert reconstructed.provenance.processing_route == graph.provenance.processing_route
    assert len(reconstructed.nodes) == 1
    assert len(reconstructed.edges) == 1
    
    r_node = reconstructed.nodes["op_1"]
    assert r_node.node_id == "op_1"
    assert r_node.timing.cycle_time.declared_value == 25.0
    assert r_node.timing.cycle_time.declared_unit == TimeScaleUnit.SECONDS
    assert r_node.timing.cycle_time.canonical_seconds == 25.0
    assert r_node.timing.setup_time is None
    assert r_node.classification.extraction_confidence is None
    assert r_node.classification.source_location.character_span == (50, 75)
    
    r_edge = reconstructed.edges[0]
    assert r_edge.edge_id == "edge_1"
    assert r_edge.route_selection_probability.normalized_value == 0.8
    assert r_edge.buffer_time.canonical_seconds == 600.0


def test_process_graph_dict_round_trip():
    """Verify dictionary serialization and deserialization via to_dict and from_dict."""
    graph = ProcessGraph(
        graph_id="g_dict",
        name="Dict Test Graph",
        provenance=create_sample_provenance(),
    )
    d = graph.to_dict()
    assert isinstance(d, dict)
    assert d["graph_id"] == "g_dict"
    
    reconstructed = ProcessGraph.from_dict(d)
    assert reconstructed.graph_id == "g_dict"
    assert reconstructed.name == graph.name


def test_process_edge_explicit_all_six_buffer_states():
    """Verify WP-A six canonical buffer epistemic states including explicit zero duration."""
    edge_zero = ProcessEdge(
        edge_id="e_zero",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=NominalDuration(declared_value=0.0, declared_unit=TimeScaleUnit.SECONDS),
        buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
    )
    res_zero = resolve_effective_buffer_state(edge_zero)
    assert isinstance(res_zero, BufferResolutionResult)
    assert res_zero.effective_state == BufferEpistemicState.PROVIDED
    assert res_zero.resolution_basis == "explicit_state"
    assert res_zero.is_legacy_fallback is False
    assert res_zero.is_invariant_valid is True
    assert edge_zero.buffer_time.canonical_seconds == 0.0

    edge_pos = ProcessEdge(
        edge_id="e_pos",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=NominalDuration(declared_value=45.0, declared_unit=TimeScaleUnit.SECONDS),
        buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
    )
    assert resolve_effective_buffer_state(edge_pos).effective_state == BufferEpistemicState.PROVIDED

    for non_dur_state in (
        BufferEpistemicState.NOT_APPLICABLE,
        BufferEpistemicState.MISSING,
        BufferEpistemicState.UNKNOWN,
        BufferEpistemicState.PARTIAL,
        BufferEpistemicState.AMBIGUOUS,
    ):
        edge = ProcessEdge(
            edge_id=f"e_{non_dur_state.value.lower()}",
            source_node_id="n1",
            target_node_id="n2",
            buffer_time=None,
            buffer_time_epistemic_state=non_dur_state,
        )
        res = resolve_effective_buffer_state(edge)
        assert res.effective_state == non_dur_state
        assert res.resolution_basis == "explicit_state"
        assert res.is_legacy_fallback is False
        assert res.is_invariant_valid is True


def test_process_edge_legacy_none_compatibility_and_provenance():
    """Verify legacy None fallback remains distinct from explicit source-confirmed NOT_APPLICABLE."""
    legacy_edge = ProcessEdge(
        edge_id="e_legacy",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=None,
    )
    explicit_na_edge = ProcessEdge(
        edge_id="e_explicit_na",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=None,
        buffer_time_epistemic_state=BufferEpistemicState.NOT_APPLICABLE,
        metadata={"buffer_time_applicability_source": "source_confirmed"},
    )

    assert legacy_edge.buffer_time_epistemic_state is None
    assert explicit_na_edge.buffer_time_epistemic_state == BufferEpistemicState.NOT_APPLICABLE

    res_legacy = resolve_effective_buffer_state(legacy_edge)
    res_explicit = resolve_effective_buffer_state(explicit_na_edge)

    assert res_legacy.effective_state == BufferEpistemicState.NOT_APPLICABLE
    assert res_legacy.resolution_basis == "legacy_default_fallback"
    assert res_legacy.is_legacy_fallback is True

    assert res_explicit.effective_state == BufferEpistemicState.NOT_APPLICABLE
    assert res_explicit.resolution_basis == "explicit_state"
    assert res_explicit.is_legacy_fallback is False

    legacy_dur_edge = ProcessEdge(
        edge_id="e_legacy_dur",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=NominalDuration(declared_value=5.0, declared_unit=TimeScaleUnit.MINUTES),
    )
    res_dur = resolve_effective_buffer_state(legacy_dur_edge)
    assert res_dur.effective_state == BufferEpistemicState.PROVIDED
    assert res_dur.resolution_basis == "inferred_from_duration"
    assert res_dur.is_legacy_fallback is False


def test_process_edge_invalid_state_duration_raises_timing_error():
    """Verify invalid canonical combinations raise TimingValidationError (never AMBIGUOUS)."""
    with pytest.raises(TimingValidationError, match="without a valid finite non-negative duration"):
        ProcessEdge(
            edge_id="e_bad_prov",
            source_node_id="n1",
            target_node_id="n2",
            buffer_time=None,
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
        )

    dur = NominalDuration(declared_value=10.0, declared_unit=TimeScaleUnit.SECONDS)
    for forbidden_state in (
        BufferEpistemicState.NOT_APPLICABLE,
        BufferEpistemicState.MISSING,
        BufferEpistemicState.UNKNOWN,
        BufferEpistemicState.PARTIAL,
        BufferEpistemicState.AMBIGUOUS,
    ):
        with pytest.raises(TimingValidationError, match="must not carry a duration"):
            ProcessEdge(
                edge_id=f"e_bad_{forbidden_state.value.lower()}",
                source_node_id="n1",
                target_node_id="n2",
                buffer_time=dur,
                buffer_time_epistemic_state=forbidden_state,
            )

    with pytest.raises(TimingValidationError, match="contradiction with legacy metadata flags"):
        ProcessEdge(
            edge_id="e_contradict_prov",
            source_node_id="n1",
            target_node_id="n2",
            buffer_time=dur,
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
            metadata={"buffer_time_unknown": True},
        )

    with pytest.raises(TimingValidationError, match="contradiction with legacy metadata flags"):
        ProcessEdge(
            edge_id="e_contradict_missing",
            source_node_id="n1",
            target_node_id="n2",
            buffer_time=None,
            buffer_time_epistemic_state=BufferEpistemicState.MISSING,
            metadata={"is_buffer_time_ambiguous": True},
        )


def test_process_edge_legacy_unknown_metadata_exemption_and_precedence():
    """Verify legacy metadata fixture and fail-closed precedence lattice."""
    dur = NominalDuration(declared_value=5.0, declared_unit=TimeScaleUnit.MINUTES)

    # Legacy fixture parity (test_analytics.py:2056-2066)
    legacy_unk = ProcessEdge(
        edge_id="e_legacy_unk",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=dur,
        metadata={"buffer_time_unknown": True},
    )
    object.__setattr__(legacy_unk.buffer_time, "canonical_seconds", None)
    res_unk = resolve_effective_buffer_state(legacy_unk)
    assert res_unk.is_invariant_valid is True
    assert res_unk.effective_state == BufferEpistemicState.UNKNOWN
    assert res_unk.resolution_basis == "legacy_metadata_flag"

    # Precedence: AMBIGUOUS > UNKNOWN > PARTIAL > PROVIDED
    edge_conflict = ProcessEdge(
        edge_id="e_conflict",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=NominalDuration(declared_value=12.0, declared_unit=TimeScaleUnit.SECONDS),
        metadata={"buffer_time_unknown": True, "is_buffer_time_ambiguous": True},
    )
    res_conflict = resolve_effective_buffer_state(edge_conflict)
    assert res_conflict.is_invariant_valid is True
    assert res_conflict.effective_state == BufferEpistemicState.AMBIGUOUS
    assert res_conflict.has_metadata_conflict is True

    edge_partial = ProcessEdge(
        edge_id="e_partial_stale",
        source_node_id="n1",
        target_node_id="n2",
        buffer_time=NominalDuration(declared_value=12.0, declared_unit=TimeScaleUnit.SECONDS),
        metadata={"buffer_time_partial": True},
    )
    res_partial = resolve_effective_buffer_state(edge_partial)
    assert res_partial.effective_state == BufferEpistemicState.PARTIAL


def test_process_graph_json_round_trip_six_buffer_states_and_legacy_none():
    """Verify deterministic JSON round-trip across all six buffer epistemic states and legacy None."""
    graph = ProcessGraph(
        graph_id="g_buffer_roundtrip",
        name="Buffer States Roundtrip",
        provenance=create_sample_provenance(),
    )
    graph.add_node(ProcessNode(node_id="start", node_type=NodeType.START_EVENT, name="Start"))
    graph.add_node(ProcessNode(node_id="end", node_type=NodeType.END_EVENT, name="End"))

    edges = [
        ProcessEdge(
            edge_id="e_legacy_none",
            source_node_id="start",
            target_node_id="end",
            buffer_time=None,
            buffer_time_epistemic_state=None,
        ),
        ProcessEdge(
            edge_id="e_provided_zero",
            source_node_id="start",
            target_node_id="end",
            buffer_time=NominalDuration(declared_value=0.0, declared_unit=TimeScaleUnit.SECONDS),
            buffer_time_epistemic_state=BufferEpistemicState.PROVIDED,
        ),
    ]
    for st in (
        BufferEpistemicState.NOT_APPLICABLE,
        BufferEpistemicState.MISSING,
        BufferEpistemicState.UNKNOWN,
        BufferEpistemicState.PARTIAL,
        BufferEpistemicState.AMBIGUOUS,
    ):
        edges.append(
            ProcessEdge(
                edge_id=f"e_{st.value.lower()}",
                source_node_id="start",
                target_node_id="end",
                buffer_time=None,
                buffer_time_epistemic_state=st,
            )
        )
    for e in edges:
        graph.add_edge(e)

    reconstructed = ProcessGraph.from_json(graph.to_json())
    by_id = {e.edge_id: e for e in reconstructed.edges}

    assert by_id["e_legacy_none"].buffer_time_epistemic_state is None
    assert resolve_effective_buffer_state(by_id["e_legacy_none"]).is_legacy_fallback is True
    assert by_id["e_provided_zero"].buffer_time_epistemic_state == BufferEpistemicState.PROVIDED
    assert by_id["e_provided_zero"].buffer_time.canonical_seconds == 0.0
    for st in (
        BufferEpistemicState.NOT_APPLICABLE,
        BufferEpistemicState.MISSING,
        BufferEpistemicState.UNKNOWN,
        BufferEpistemicState.PARTIAL,
        BufferEpistemicState.AMBIGUOUS,
    ):
        assert by_id[f"e_{st.value.lower()}"].buffer_time_epistemic_state == st
        assert resolve_effective_buffer_state(by_id[f"e_{st.value.lower()}"]).is_legacy_fallback is False
