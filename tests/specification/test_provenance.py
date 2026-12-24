"""Tests for provenance, traceability, and SHA-256 hashing."""

from datetime import datetime, timezone
import pytest
from src.specification.enums import (
    ContainerFormat,
    InformationType,
    InputRepresentation,
    ProcessingRoute,
    ReviewStatus,
)
from src.specification.exceptions import ProvenanceError
from src.specification.provenance import (
    FieldProvenance,
    GraphProvenance,
    SourceLocation,
)


VALID_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_valid_source_location():
    """Verify valid construction of spatial coordinates."""
    loc = SourceLocation(
        page_number=1,
        line_number=42,
        character_span=(100, 150),
        bounding_box_norm=(0.1, 0.2, 0.5, 0.8),
        element_id="task_node_101",
    )
    assert loc.page_number == 1
    assert loc.line_number == 42
    assert loc.character_span == (100, 150)
    assert loc.element_id == "task_node_101"


def test_invalid_source_location_spans():
    """Verify inverted spans and out-of-bound bounding boxes are rejected."""
    with pytest.raises(ProvenanceError, match="cannot exceed end"):
        SourceLocation(character_span=(200, 100))

    with pytest.raises(ProvenanceError, match="must be normalized within"):
        SourceLocation(bounding_box_norm=(0.0, 0.0, 1.5, 0.5))


def test_field_provenance_confidence_defaults_to_none():
    """Verify unknown extraction confidence remains None (not defaulted to 1.0)."""
    prov = FieldProvenance[str](normalized_value="Milling")
    assert prov.extraction_confidence is None
    assert prov.review_status == ReviewStatus.DRAFT_EXTRACTION


def test_field_provenance_valid_confidence():
    """Verify valid confidence bounds [0.0, 1.0]."""
    prov1 = FieldProvenance[float](normalized_value=12.5, extraction_confidence=0.85)
    assert prov1.extraction_confidence == 0.85

    prov2 = FieldProvenance[float](normalized_value=12.5, extraction_confidence=0.0)
    assert prov2.extraction_confidence == 0.0

    prov3 = FieldProvenance[float](normalized_value=12.5, extraction_confidence=1.0)
    assert prov3.extraction_confidence == 1.0


def test_field_provenance_invalid_confidence():
    """Verify out-of-range confidence values are rejected."""
    with pytest.raises(ProvenanceError, match="extraction_confidence must be a finite float"):
        FieldProvenance[float](normalized_value=10.0, extraction_confidence=-0.1)

    with pytest.raises(ProvenanceError, match="extraction_confidence must be a finite float"):
        FieldProvenance[float](normalized_value=10.0, extraction_confidence=1.05)

    with pytest.raises(ProvenanceError, match="extraction_confidence must be a finite float"):
        FieldProvenance[float](normalized_value=10.0, extraction_confidence=float("nan"))


def test_field_provenance_timezone_aware_timestamp():
    """Verify timezone-aware UTC is accepted and naive datetime is rejected."""
    utc_time = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
    prov = FieldProvenance[str](
        normalized_value="Inspection",
        reviewed_by="Lead_Quality_Eng",
        reviewed_at_utc=utc_time,
        review_status=ReviewStatus.HUMAN_CONFIRMED,
    )
    assert prov.reviewed_at_utc == utc_time

    # Naive timestamp rejection
    naive_time = datetime(2026, 11, 25, 12, 0, 0)
    with pytest.raises(ProvenanceError, match="must be timezone-aware"):
        FieldProvenance[str](normalized_value="Drilling", reviewed_at_utc=naive_time)


def test_graph_provenance_valid():
    """Verify valid graph provenance construction with four-axis taxonomy defaults."""
    now_utc = datetime.now(timezone.utc)
    gp = GraphProvenance(
        source_file_name="machining_sop_v1.bpmn",
        file_sha256=VALID_SHA256,
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        ingested_at_utc=now_utc,
        extractor_engine_version="1.0.0",
    )
    assert gp.source_file_name == "machining_sop_v1.bpmn"
    assert gp.file_sha256 == VALID_SHA256
    assert gp.container_format == ContainerFormat.BPMN_XML
    assert gp.input_representation == InputRepresentation.VECTOR_DIAGRAM
    assert gp.information_type == InformationType.PROCESS_SPECIFICATION
    assert gp.processing_route == ProcessingRoute.SPECIFICATION_ANALYTICS


def test_graph_provenance_four_axis_explicit_and_serialization():
    """Verify explicit specification and serialization round trip of all 4 taxonomy axes."""
    now_utc = datetime.now(timezone.utc)
    gp = GraphProvenance(
        source_file_name="custom_routing.xlsx",
        file_sha256=VALID_SHA256,
        container_format=ContainerFormat.XLSX,
        input_representation=InputRepresentation.STRUCTURED_TABULAR,
        information_type=InformationType.ROUTING_MAP,
        processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
        ingested_at_utc=now_utc,
        extractor_engine_version="1.2.0",
    )
    assert gp.container_format == ContainerFormat.XLSX
    assert gp.input_representation == InputRepresentation.STRUCTURED_TABULAR
    assert gp.information_type == InformationType.ROUTING_MAP
    assert gp.processing_route == ProcessingRoute.SPECIFICATION_ANALYTICS

    # Dict round trip
    d = gp.model_dump(mode="json")
    assert d["container_format"] == "XLSX"
    assert d["input_representation"] == "STRUCTURED_TABULAR"
    assert d["information_type"] == "ROUTING_MAP"
    assert d["processing_route"] == "SPECIFICATION_ANALYTICS"

    reconstructed = GraphProvenance.model_validate(d)
    assert reconstructed == gp

    # JSON round trip
    json_str = gp.model_dump_json()
    from_json_gp = GraphProvenance.model_validate_json(json_str)
    assert from_json_gp == gp


def test_graph_provenance_sha256_validation():
    """Verify SHA-256 strictly requires 64 hex characters."""
    now_utc = datetime.now(timezone.utc)
    
    # Case insensitive uppercase normalized to lowercase
    gp = GraphProvenance(
        source_file_name="test.txt",
        file_sha256=VALID_SHA256.upper(),
        container_format=ContainerFormat.TXT,
        input_representation=InputRepresentation.GUIDED_TEXT,
        ingested_at_utc=now_utc,
        extractor_engine_version="1.0.0",
    )
    assert gp.file_sha256 == VALID_SHA256

    # Short hash
    with pytest.raises(ProvenanceError, match="valid 64-character hexadecimal SHA-256"):
        GraphProvenance(
            source_file_name="test.txt",
            file_sha256="abc123",
            container_format=ContainerFormat.TXT,
            input_representation=InputRepresentation.GUIDED_TEXT,
            ingested_at_utc=now_utc,
            extractor_engine_version="1.0.0",
        )

    # Invalid non-hex characters
    with pytest.raises(ProvenanceError, match="valid 64-character hexadecimal SHA-256"):
        GraphProvenance(
            source_file_name="test.txt",
            file_sha256="z" * 64,
            container_format=ContainerFormat.TXT,
            input_representation=InputRepresentation.GUIDED_TEXT,
            ingested_at_utc=now_utc,
            extractor_engine_version="1.0.0",
        )


def test_graph_provenance_blank_strings_rejected():
    """Verify blank filenames and versions are rejected."""
    now_utc = datetime.now(timezone.utc)
    with pytest.raises(ProvenanceError, match="must be a non-empty string"):
        GraphProvenance(
            source_file_name="   ",
            file_sha256=VALID_SHA256,
            container_format=ContainerFormat.TXT,
            input_representation=InputRepresentation.GUIDED_TEXT,
            ingested_at_utc=now_utc,
            extractor_engine_version="1.0.0",
        )
