"""Tests for the specification enumerations and taxonomy."""

import pytest
from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    ContainerFormat,
    InformationType,
    InputRepresentation,
    MetricStatus,
    NodeType,
    ProcessingRoute,
    ReviewStatus,
    SetupAllocationBasis,
    TimeScaleUnit,
)


def test_four_axis_taxonomy_isolation():
    """Verify that the 4 taxonomy axes are completely independent enums."""
    assert ContainerFormat.CSV == "CSV"
    assert InputRepresentation.STRUCTURED_TABULAR == "STRUCTURED_TABULAR"
    assert InformationType.HISTORICAL_EXECUTION_LOG == "HISTORICAL_EXECUTION_LOG"
    assert ProcessingRoute.EMPIRICAL_ANALYTICS == "EMPIRICAL_ANALYTICS"
    
    # Assert disjointness of key concepts
    assert ContainerFormat.CSV.value != InputRepresentation.STRUCTURED_TABULAR.value
    assert ProcessingRoute.SPECIFICATION_ANALYTICS.value != InformationType.PROCESS_SPECIFICATION.value


def test_container_formats():
    """Verify required container formats exist."""
    expected = {
        "CSV", "XLSX", "TXT", "PDF", "BPMN_XML", "DRAWIO_XML",
        "MERMAID_TXT", "VSDX", "SVG", "PNG", "JPG", "TIFF", "UNKNOWN"
    }
    actual = {e.value for e in ContainerFormat}
    assert expected.issubset(actual)


def test_node_types():
    """Verify required node types exist, including inclusive OR."""
    assert NodeType.OPERATION == "OPERATION"
    assert NodeType.DECISION_GATEWAY_XOR == "DECISION_GATEWAY_XOR"
    assert NodeType.INCLUSIVE_GATEWAY_OR == "INCLUSIVE_GATEWAY_OR"
    assert NodeType.PARALLEL_FORK_AND == "PARALLEL_FORK_AND"
    assert NodeType.PARALLEL_JOIN_AND == "PARALLEL_JOIN_AND"
    assert NodeType.START_EVENT == "START_EVENT"
    assert NodeType.END_EVENT == "END_EVENT"


def test_review_status():
    """Verify human-in-the-loop review status enums."""
    assert ReviewStatus.DRAFT_EXTRACTION == "DRAFT_EXTRACTION"
    assert ReviewStatus.HUMAN_CONFIRMED == "HUMAN_CONFIRMED"
    assert ReviewStatus.HUMAN_OVERRIDDEN == "HUMAN_OVERRIDDEN"
    assert ReviewStatus.REJECTED == "REJECTED"


def test_time_scale_units():
    """Verify time units: SECONDS, MINUTES, HOURS, DAYS."""
    assert {e.value for e in TimeScaleUnit} == {"SECONDS", "MINUTES", "HOURS", "DAYS"}


def test_setup_allocation_basis():
    """Verify setup allocation basis includes UNKNOWN, PER_BATCH, and PER_UNIT."""
    assert SetupAllocationBasis.UNKNOWN == "UNKNOWN"
    assert SetupAllocationBasis.PER_BATCH == "PER_BATCH"
    assert SetupAllocationBasis.PER_UNIT == "PER_UNIT"
    assert {e.value for e in SetupAllocationBasis} == {"UNKNOWN", "PER_BATCH", "PER_UNIT"}


def test_invalid_enum_rejection():
    """Verify passing unsupported values raises ValueError."""
    with pytest.raises(ValueError):
        NodeType("NON_EXISTENT_GATEWAY")

    with pytest.raises(ValueError):
        TimeScaleUnit("MILLISECONDS")


def test_buffer_epistemic_state_enum_values():
    """Verify WP-A BufferEpistemicState has the exact six canonical members."""
    expected = {
        "PROVIDED",
        "NOT_APPLICABLE",
        "MISSING",
        "UNKNOWN",
        "PARTIAL",
        "AMBIGUOUS",
    }
    actual = {e.value for e in BufferEpistemicState}
    assert actual == expected
    assert len(BufferEpistemicState) == 6
