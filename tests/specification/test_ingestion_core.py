"""Comprehensive tests for specification ingestion core and canonical bridge.

Tests:
- SourceLocation extended physical location fields and validation.
- RawExtractedAttribute epistemic states (PROVIDED, UNKNOWN, AMBIGUOUS, MISSING).
- ExtractionBundle container and blocking error detection.
- FormatDetector content sniffing, extension precedence, and unsupported formats.
- CanonicalProcessGraphBridge unit normalization, provenance attachment, zero fabrication,
  duplicate/dangling error handling, graph validation integration, and non-mutation.
"""

import io
import math
import zipfile
from datetime import datetime, timezone
import pytest
from pydantic import ValidationError

from src.specification.enums import (
    ClassificationCategory,
    ContainerFormat,
    InputRepresentation,
    MetricStatus,
    NodeType,
    ReviewStatus,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.analytics import SpecificationAnalyticsEngine
from src.specification.exceptions import ProvenanceError
from src.specification.graph_validation import validate_process_graph
from src.specification.ingestion import (
    IMPLEMENTED_PARSER_FORMATS,
    AttributePresence,
    BridgeResult,
    CanonicalProcessGraphBridge,
    ExtractionBundle,
    FormatDetectionResult,
    FormatDetector,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    RawExtractedAttribute,
    RawExtractedEdge,
    RawExtractedNode,
)
from src.specification.process_models import ProcessGraph
from src.specification.provenance import FieldProvenance, SourceLocation

VALID_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


# =============================================================================
# 1. SourceLocation Extended Field Tests
# =============================================================================

def test_source_location_extended_fields():
    """Verify physical location attributes on SourceLocation."""
    loc = SourceLocation(
        source_file_name="machining_routing.xlsx",
        source_format=ContainerFormat.XLSX,
        sheet_name="Operations",
        row_number=14,
        column_name="CycleTime",
        line_number=14,
        element_id="cell_C14",
        source_sha256=VALID_SHA256,
    )
    assert loc.source_file_name == "machining_routing.xlsx"
    assert loc.source_format == ContainerFormat.XLSX
    assert loc.sheet_name == "Operations"
    assert loc.row_number == 14
    assert loc.column_name == "CycleTime"
    assert loc.element_id == "cell_C14"
    assert loc.source_sha256 == VALID_SHA256


def test_source_location_backward_compatibility():
    """Verify original SourceLocation constructor without new fields works unchanged."""
    loc = SourceLocation(page_number=2, line_number=10)
    assert loc.page_number == 2
    assert loc.line_number == 10
    assert loc.source_file_name is None
    assert loc.sheet_name is None
    assert loc.row_number is None


def test_source_location_invalid_sha256():
    """Verify malformed SHA-256 on SourceLocation raises ProvenanceError."""
    with pytest.raises(ProvenanceError, match="valid 64-character hexadecimal SHA-256"):
        SourceLocation(source_sha256="not_a_valid_hash")


def test_source_location_blank_strings_rejected():
    """Verify empty or whitespace strings for file/sheet/column raise ProvenanceError."""
    with pytest.raises(ProvenanceError, match="must be a non-empty string"):
        SourceLocation(source_file_name="   ")
    with pytest.raises(ProvenanceError, match="must be a non-empty string"):
        SourceLocation(sheet_name="")


# =============================================================================
# 2. RawExtractedAttribute & ExtractionBundle Tests
# =============================================================================

def test_raw_extracted_attribute_epistemic_states():
    """Verify PROVIDED, MISSING, UNKNOWN, and AMBIGUOUS attribute constructors."""
    loc = SourceLocation(line_number=5)

    # Provided
    p = RawExtractedAttribute[float].provided(
        value=12.5, raw_text="12.5 min", unit="MINUTES", confidence=0.95, location=loc
    )
    assert p.presence == AttributePresence.PROVIDED
    assert p.parsed_value == 12.5
    assert p.raw_value == "12.5 min"
    assert p.unit == "MINUTES"
    assert p.confidence == 0.95
    assert p.location == loc

    # Missing
    m = RawExtractedAttribute[float].missing()
    assert m.presence == AttributePresence.MISSING
    assert m.parsed_value is None

    # Unknown
    u = RawExtractedAttribute[float].unknown(raw_text="N/A", location=loc)
    assert u.presence == AttributePresence.UNKNOWN
    assert u.parsed_value is None
    assert u.raw_value == "N/A"

    # Ambiguous
    a = RawExtractedAttribute[float].ambiguous(
        candidates=["10.0", "15.0"], raw_text="10 or 15", location=loc
    )
    assert a.presence == AttributePresence.AMBIGUOUS
    assert a.ambiguity_candidates == ["10.0", "15.0"]
    assert a.raw_value == "10 or 15"


def test_extraction_bundle_blocking_errors():
    """Verify ExtractionBundle identifies blocking/error issues correctly."""
    bundle = ExtractionBundle(
        source_file_name="test.bpmn",
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        parser_name="bpmn_parser",
        parser_version="1.0.0",
    )
    assert not bundle.has_blocking_errors
    assert len(bundle.warnings) == 0

    # Add warning
    bundle.issues.append(
        IngestionIssue(
            severity=IngestionSeverity.WARNING,
            code=IngestionIssueCode.UNKNOWN_ELEMENT_TYPE,
            message="Unrecognized custom gateway type.",
        )
    )
    assert not bundle.has_blocking_errors
    assert len(bundle.warnings) == 1

    # Add blocking error
    bundle.issues.append(
        IngestionIssue(
            severity=IngestionSeverity.ERROR,
            code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
            message="XML tag unclosed on line 42.",
        )
    )
    assert bundle.has_blocking_errors
    assert len(bundle.errors) == 1


# =============================================================================
# 3. FormatDetector Content Sniffing Tests
# =============================================================================

def test_detect_bpmn_xml_content():
    """Verify BPMN XML is detected by XML schema declaration, even with generic filename."""
    bpmn_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" id="Def_1">\n'
        '  <bpmn:process id="Process_1" isExecutable="true"/>\n'
        '</bpmn:definitions>'
    )
    res = FormatDetector.detect(content=bpmn_content, filename="input.xml")
    assert res.container_format == ContainerFormat.BPMN_XML
    assert res.input_representation == InputRepresentation.VECTOR_DIAGRAM
    assert res.is_supported is True
    assert res.detected_by == "CONTENT_XML_BPMN"
    assert res.confidence == 1.0


def test_detect_drawio_xml_content():
    """Verify Draw.io XML is detected by mxfile tag."""
    drawio_content = (
        '<mxfile host="Electron" version="20.8.1">\n'
        '  <diagram id="d1" name="Page-1">\n'
        '    <mxGraphModel><root><mxCell id="0"/></root></mxGraphModel>\n'
        '  </diagram>\n'
        '</mxfile>'
    )
    res = FormatDetector.detect(content=drawio_content)
    assert res.container_format == ContainerFormat.DRAWIO_XML
    assert res.input_representation == InputRepresentation.VECTOR_DIAGRAM
    assert res.is_supported is True
    assert res.detected_by == "CONTENT_XML_DRAWIO"


def test_detect_mermaid_dsl_content():
    """Verify Mermaid flowchart is detected from DSL syntax."""
    mermaid_content = (
        "graph TD\n"
        "  Start((Start)) --> Op1[CNC Lathe]\n"
        "  Op1 --> End((End))\n"
    )
    res = FormatDetector.detect(content=mermaid_content)
    assert res.container_format == ContainerFormat.MERMAID_TXT
    assert res.input_representation == InputRepresentation.VECTOR_DIAGRAM
    assert res.is_supported is True
    assert res.detected_by == "CONTENT_MERMAID_DSL"


def test_detect_csv_content():
    """Verify CSV is detected by delimited tabular structure."""
    csv_content = (
        "node_id,name,cycle_time,unit\n"
        "OP10,Turning,120,SECONDS\n"
        "OP20,Milling,180,SECONDS\n"
    )
    res = FormatDetector.detect(content=csv_content)
    assert res.container_format == ContainerFormat.CSV
    assert res.input_representation == InputRepresentation.STRUCTURED_TABULAR
    assert res.is_supported is True
    assert res.detected_by == "CONTENT_CSV_DELIMITERS"


def test_detect_xlsx_zip_manifest():
    """Verify XLSX is detected by OpenXML ZIP entries."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
    xlsx_bytes = buffer.getvalue()

    res = FormatDetector.detect(content=xlsx_bytes, filename="process_spec.bin")
    assert res.container_format == ContainerFormat.XLSX
    assert res.input_representation == InputRepresentation.STRUCTURED_TABULAR
    assert res.is_supported is True
    assert res.detected_by == "ZIP_MANIFEST_EXCEL"


def test_detect_guided_text_dsl():
    """Verify structured process DSL is detected as GUIDED_TEXT."""
    text_content = (
        "PROCESS: Gear Line\n"
        "NODE: OP10\n"
        "NAME: Cutting\n"
        "CYCLE_TIME: 15 SECONDS\n"
        "NEXT: OP20\n"
    )
    res = FormatDetector.detect(content=text_content)
    assert res.container_format == ContainerFormat.TXT
    assert res.input_representation == InputRepresentation.GUIDED_TEXT
    assert res.is_supported is True
    assert res.detected_by == "CONTENT_GUIDED_TEXT_DSL"


def test_content_inspection_prioritized_over_extension():
    """Verify content inspection overrides extension if content is contradictory or unrecognizable."""
    # A file named process.bpmn that actually contains unformatted garbage text
    garbage_content = "This is just some plain notes with no XML or diagram markers."
    res = FormatDetector.detect(content=garbage_content, filename="process.bpmn")
    # Must NOT report as BPMN_XML since content inspection failed
    assert res.is_supported is False
    assert res.is_ambiguous is True
    assert res.detected_by == "CONTENT_CONTRADICTS_EXTENSION"


def test_detect_unsupported_formats_with_roadmap_details():
    """Verify Phase 2 and Phase 3 formats are identified and marked unsupported in Phase 1."""
    # PDF
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj"
    res_pdf = FormatDetector.detect(content=pdf_bytes)
    assert res_pdf.container_format == ContainerFormat.PDF
    assert res_pdf.is_supported is False
    assert res_pdf.phase_roadmap == "PHASE_3"

    # SVG
    svg_text = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect/></svg>'
    res_svg = FormatDetector.detect(content=svg_text)
    assert res_svg.container_format == ContainerFormat.SVG
    assert res_svg.is_supported is False
    assert res_svg.phase_roadmap == "PHASE_2"


def test_detect_empty_payload():
    """Verify empty content returns unsupported empty result."""
    res = FormatDetector.detect(content="")
    assert res.container_format == ContainerFormat.UNKNOWN
    assert res.is_supported is False
    assert res.detected_by == "CONTENT_EMPTY"


# =============================================================================
# 4. CanonicalProcessGraphBridge Tests
# =============================================================================

def _build_valid_sequential_bundle() -> ExtractionBundle:
    """Helper to build a clean sequential SESE extraction bundle: Start -> Op10 -> Op20 -> End."""
    loc_start = SourceLocation(line_number=1, element_id="start_evt")
    loc_op10 = SourceLocation(line_number=2, element_id="op10_task")
    loc_op20 = SourceLocation(line_number=3, element_id="op20_task")
    loc_end = SourceLocation(line_number=4, element_id="end_evt")

    n_start = RawExtractedNode(
        node_id="START",
        node_type=RawExtractedAttribute.provided(NodeType.START_EVENT, location=loc_start),
        name=RawExtractedAttribute.provided("Process Start", location=loc_start),
        location=loc_start,
    )
    n_op10 = RawExtractedNode(
        node_id="OP10",
        node_type=RawExtractedAttribute.provided(NodeType.OPERATION, location=loc_op10),
        name=RawExtractedAttribute.provided("Rough Turning", location=loc_op10),
        cycle_time=RawExtractedAttribute.provided(
            value=2.5, unit="MINUTES", raw_text="2.5 min", location=loc_op10
        ),
        setup_time=RawExtractedAttribute.provided(
            value=15.0, unit="MINUTES", raw_text="15 min", location=loc_op10
        ),
        setup_allocation_basis=RawExtractedAttribute.provided(
            SetupAllocationBasis.PER_BATCH, location=loc_op10
        ),
        classification=RawExtractedAttribute.provided(
            ClassificationCategory.VA, location=loc_op10
        ),
        location=loc_op10,
    )
    n_op20 = RawExtractedNode(
        node_id="OP20",
        node_type=RawExtractedAttribute.provided(NodeType.OPERATION, location=loc_op20),
        name=RawExtractedAttribute.provided("Finish Milling", location=loc_op20),
        cycle_time=RawExtractedAttribute.provided(
            value=90.0, unit="SECONDS", raw_text="90s", location=loc_op20
        ),
        classification=RawExtractedAttribute.provided(
            ClassificationCategory.VA, location=loc_op20
        ),
        location=loc_op20,
    )
    n_end = RawExtractedNode(
        node_id="END",
        node_type=RawExtractedAttribute.provided(NodeType.END_EVENT, location=loc_end),
        name=RawExtractedAttribute.provided("Process Complete", location=loc_end),
        location=loc_end,
    )

    e1 = RawExtractedEdge(source_node_id="START", target_node_id="OP10")
    e2 = RawExtractedEdge(
        source_node_id="OP10",
        target_node_id="OP20",
        buffer_time=RawExtractedAttribute.provided(
            value=5.0, unit="MINUTES", raw_text="5 min"
        ),
    )
    e3 = RawExtractedEdge(source_node_id="OP20", target_node_id="END")

    return ExtractionBundle(
        source_file_name="turning_cell.bpmn",
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        file_sha256=VALID_SHA256,
        graph_name="Turning Cell",
        product_family="Gear Blank",
        raw_nodes=[n_start, n_op10, n_op20, n_end],
        raw_edges=[e1, e2, e3],
        parser_name="bpmn_parser",
        parser_version="1.0.0",
    )


def test_bridge_valid_canonical_mapping():
    """Verify complete successful mapping from ExtractionBundle to canonical ProcessGraph."""
    bundle = _build_valid_sequential_bundle()
    bridge = CanonicalProcessGraphBridge(engine_version="1.0.0")
    result: BridgeResult = bridge.bridge(bundle)

    assert result.mapping_success is True
    assert result.canonical_graph is not None
    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is True
    assert result.is_human_confirmed is False

    g = result.canonical_graph
    assert g.graph_id == "Turning_Cell"
    assert len(g.nodes) == 4
    assert len(g.edges) == 3

    # Check OP10 timing normalization
    op10 = g.nodes["OP10"]
    assert op10.timing.cycle_time is not None
    assert op10.timing.cycle_time.declared_value == 2.5
    assert op10.timing.cycle_time.declared_unit == TimeScaleUnit.MINUTES
    assert op10.timing.cycle_time.canonical_seconds == 150.0  # 2.5 * 60
    assert op10.timing.setup_time.canonical_seconds == 900.0  # 15 * 60
    assert op10.timing.setup_allocation_basis == SetupAllocationBasis.PER_BATCH
    assert op10.classification.normalized_value == ClassificationCategory.VA

    # Check OP20 timing normalization (90 seconds)
    op20 = g.nodes["OP20"]
    assert op20.timing.cycle_time.canonical_seconds == 90.0

    # Check inter-operation edge buffer time (5 min -> 300s)
    e_op10_op20 = [e for e in g.edges if e.source_node_id == "OP10" and e.target_node_id == "OP20"][0]
    assert e_op10_op20.buffer_time is not None
    assert e_op10_op20.buffer_time.canonical_seconds == 300.0


def test_bridge_missing_attributes_preserved_as_missing():
    """Verify zero-fabrication: omitted attributes remain strictly None / UNKNOWN."""
    bundle = _build_valid_sequential_bundle()
    # Remove OP20 cycle time and classification
    bundle.raw_nodes[2].cycle_time = RawExtractedAttribute.missing()
    bundle.raw_nodes[2].classification = RawExtractedAttribute.missing()

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is True
    g = result.canonical_graph
    op20 = g.nodes["OP20"]

    # Must remain None, NOT 0.0 or synthetic value
    assert op20.timing.cycle_time is None
    assert op20.timing.setup_time is None
    assert op20.timing.queue_time is None
    assert op20.timing.buffer_time is None
    assert op20.timing.setup_allocation_basis == SetupAllocationBasis.UNKNOWN
    assert op20.classification.normalized_value == ClassificationCategory.UNKNOWN
    assert op20.classification.extraction_confidence is None


def test_bridge_invalid_time_unit_rejected():
    """Verify unsupported time units produce an INVALID_UNIT error and block invalid graph creation."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_nodes[1].cycle_time.unit = "LIGHTYEARS"

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert result.canonical_graph is None
    assert any(i.code == IngestionIssueCode.INVALID_UNIT for i in result.errors)


def test_bridge_invalid_numeric_timing_rejected():
    """Verify negative duration produces INVALID_NUMERIC error."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_nodes[1].cycle_time.parsed_value = -15.0

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert any(i.code == IngestionIssueCode.INVALID_NUMERIC for i in result.errors)


def test_bridge_duplicate_node_ids_rejected():
    """Verify duplicate node IDs are detected and block mapping."""
    bundle = _build_valid_sequential_bundle()
    # Force duplicate node ID
    bundle.raw_nodes[2].node_id = "OP10"

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert any(i.code == IngestionIssueCode.DUPLICATE_NODE_ID for i in result.errors)


def test_bridge_dangling_edge_rejected():
    """Verify edges referencing nonexistent nodes produce DANGLING_EDGE error."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_edges[1].target_node_id = "NONEXISTENT_NODE"

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert any(i.code == IngestionIssueCode.DANGLING_EDGE_TARGET for i in result.errors)


def test_bridge_empty_graph_rejected():
    """Verify bundle with 0 nodes produces EMPTY_GRAPH error."""
    bundle = ExtractionBundle(
        source_file_name="empty.bpmn",
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        raw_nodes=[],
    )
    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert any(i.code == IngestionIssueCode.EMPTY_GRAPH for i in result.errors)


def test_bridge_field_provenance_retention():
    """Verify field provenance correctly references source locations."""
    bundle = _build_valid_sequential_bundle()
    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    op10 = result.canonical_graph.nodes["OP10"]
    ct_prov = op10.timing.cycle_time.provenance
    assert ct_prov is not None
    assert ct_prov.raw_text == "2.5 min"
    assert ct_prov.normalized_value == 2.5
    assert ct_prov.unit == "MINUTES"
    assert ct_prov.source_location.line_number == 2
    assert ct_prov.source_location.element_id == "op10_task"
    assert ct_prov.review_status == ReviewStatus.DRAFT_EXTRACTION


def test_bridge_graph_validation_integration():
    """Verify bridge executes validate_process_graph and captures structural issues."""
    bundle = _build_valid_sequential_bundle()
    # Break SESE structure: remove the edge to END, leaving OP20 with no exit path
    bundle.raw_edges = bundle.raw_edges[:2]

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    # Mapping succeeded (valid Pydantic ProcessGraph built)
    assert result.mapping_success is True
    # But graph validation detected SESE issues (e.g. dead end or unreachable terminal)
    assert result.validation_result is not None
    assert result.is_structurally_valid is False
    assert result.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE for i in result.issues)


def test_bridge_no_accidental_mutation_of_bundle():
    """Verify bridging does not alter original ExtractionBundle issues or attributes."""
    bundle = _build_valid_sequential_bundle()
    initial_issue_count = len(bundle.issues)
    initial_nodes_count = len(bundle.raw_nodes)

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert len(bundle.issues) == initial_issue_count
    assert len(bundle.raw_nodes) == initial_nodes_count


def test_bridge_deterministic_results():
    """Verify multiple executions of bridge produce identical serialized outputs."""
    bundle = _build_valid_sequential_bundle()
    bridge = CanonicalProcessGraphBridge()

    r1 = bridge.bridge(bundle)
    r2 = bridge.bridge(bundle)

    assert r1.canonical_graph.model_dump_json() == r2.canonical_graph.model_dump_json()
    assert r1.is_structurally_valid == r2.is_structurally_valid
    assert len(r1.issues) == len(r2.issues)


# =============================================================================
# 7. Checkpoint 4.1.2 Contract Hardening Regression Tests
# =============================================================================

def test_raw_extracted_attribute_confidence_validation():
    """Verify RawExtractedAttribute validates confidence bounds, rejection of NaN/Inf."""
    # Valid confidence values
    p0 = RawExtractedAttribute[float].provided(value=10.0, confidence=0.0)
    assert p0.confidence == 0.0

    p1 = RawExtractedAttribute[float].provided(value=10.0, confidence=1.0)
    assert p1.confidence == 1.0

    p_mid = RawExtractedAttribute[float].provided(value=10.0, confidence=0.75)
    assert p_mid.confidence == 0.75

    p_none = RawExtractedAttribute[float].provided(value=10.0, confidence=None)
    assert p_none.confidence is None

    # Below 0.0
    with pytest.raises(ValidationError, match=r"confidence must be a finite float in \[0\.0, 1\.0\]"):
        RawExtractedAttribute[float].provided(value=10.0, confidence=-0.01)

    # Above 1.0
    with pytest.raises(ValidationError, match=r"confidence must be a finite float in \[0\.0, 1\.0\]"):
        RawExtractedAttribute[float].provided(value=10.0, confidence=1.01)

    # NaN
    with pytest.raises(ValidationError, match=r"confidence must be a finite float"):
        RawExtractedAttribute[float].provided(value=10.0, confidence=float("nan"))

    # +Infinity
    with pytest.raises(ValidationError, match=r"confidence must be a finite float"):
        RawExtractedAttribute[float].provided(value=10.0, confidence=float("inf"))

    # -Infinity
    with pytest.raises(ValidationError, match=r"confidence must be a finite float"):
        RawExtractedAttribute[float].provided(value=10.0, confidence=float("-inf"))

    # Non-numeric
    with pytest.raises(ValidationError):
        RawExtractedAttribute[float].provided(value=10.0, confidence="high")  # type: ignore


def test_raw_extracted_attribute_epistemic_consistency():
    """Verify epistemic consistency rules between presence, parsed_value, and ambiguity_candidates."""
    # PROVIDED must have a non-None parsed_value
    with pytest.raises(ValidationError, match=r"requires a non-None parsed_value"):
        RawExtractedAttribute(presence=AttributePresence.PROVIDED, parsed_value=None)

    # MISSING must have parsed_value=None
    with pytest.raises(ValidationError, match=r"cannot have a parsed_value"):
        RawExtractedAttribute(presence=AttributePresence.MISSING, parsed_value=5.0)

    # UNKNOWN must have parsed_value=None
    with pytest.raises(ValidationError, match=r"cannot have a parsed_value"):
        RawExtractedAttribute(presence=AttributePresence.UNKNOWN, parsed_value=5.0)

    # AMBIGUOUS must have parsed_value=None
    with pytest.raises(ValidationError, match=r"cannot have a resolved parsed_value"):
        RawExtractedAttribute(
            presence=AttributePresence.AMBIGUOUS,
            parsed_value=5.0,
            ambiguity_candidates=["5.0", "10.0"],
        )

    # AMBIGUOUS must have non-empty candidates
    with pytest.raises(ValidationError, match=r"requires non-empty ambiguity_candidates"):
        RawExtractedAttribute(
            presence=AttributePresence.AMBIGUOUS,
            parsed_value=None,
            ambiguity_candidates=[],
        )

    with pytest.raises(ValidationError):
        RawExtractedAttribute(
            presence=AttributePresence.AMBIGUOUS,
            parsed_value=None,
            ambiguity_candidates=None,
        )

    # AMBIGUOUS valid
    a = RawExtractedAttribute(
        presence=AttributePresence.AMBIGUOUS,
        parsed_value=None,
        ambiguity_candidates=["10 min", "15 min"],
    )
    assert a.presence == AttributePresence.AMBIGUOUS
    assert a.parsed_value is None
    assert len(a.ambiguity_candidates) == 2


def test_bridge_confidence_bypass_safely_handled():
    """Verify bridge catches ProvenanceError/confidence issues if mutated post-validation."""
    bundle = _build_valid_sequential_bundle()
    # Simulate post-validation modification or bypass
    bundle.raw_nodes[1].cycle_time.confidence = 2.5

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is False
    assert any(i.code == IngestionIssueCode.INVALID_NUMERIC for i in result.errors)
    assert any("confidence" in i.message.lower() for i in result.errors)


def test_bridge_ambiguity_diagnostics_propagation():
    """Verify bridge emits AMBIGUOUS_VALUE warnings for ambiguous attributes without fabrication."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_nodes[1].cycle_time = RawExtractedAttribute[float].ambiguous(
        candidates=["3.0", "5.0"],
        raw_text="3-5 min",
    )

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    # Mapping succeeds because ambiguous timing is non-fatal (timing remains unpopulated for cycle_time)
    assert result.mapping_success is True
    # Zero fabrication: OP10 cycle_time was not fabricated
    assert result.canonical_graph.nodes["OP10"].timing.cycle_time is None

    # Ambiguity diagnostic was emitted
    ambig_issues = [i for i in result.issues if i.code == IngestionIssueCode.AMBIGUOUS_VALUE]
    assert len(ambig_issues) == 1
    assert ambig_issues[0].entity_id == "OP10"
    assert "cycle_time" in ambig_issues[0].message
    assert "3.0" in ambig_issues[0].message and "5.0" in ambig_issues[0].message
    assert ambig_issues[0].severity == IngestionSeverity.WARNING

    # Verify no duplicate issue if bundle already logged it
    bundle.issues.append(ambig_issues[0])
    result2 = bridge.bridge(bundle)
    ambig_issues2 = [i for i in result2.issues if i.code == IngestionIssueCode.AMBIGUOUS_VALUE]
    assert len(ambig_issues2) == 1


def test_bridge_generated_identifier_provenance_metadata():
    """Verify explicit metadata tags for supplied vs generated vs sanitized identifiers."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_edges[0].edge_id = "e_START_to_OP10"

    # 1. Supplied IDs
    bridge = CanonicalProcessGraphBridge()
    res1 = bridge.bridge(bundle)
    assert res1.mapping_success is True

    op10 = res1.canonical_graph.nodes["OP10"]
    assert op10.metadata["is_generated_id"] is False
    assert op10.metadata["source_id"] == "OP10"
    assert op10.metadata["id_generation_basis"] == "supplied"

    e1 = [e for e in res1.canonical_graph.edges if e.edge_id == "e_START_to_OP10"][0]
    assert e1.metadata["is_generated_id"] is False
    assert e1.metadata["source_id"] == "e_START_to_OP10"
    assert e1.metadata["id_generation_basis"] == "supplied"

    # 2. Generated Node and Edge IDs
    bundle_single = ExtractionBundle(
        source_file_name="single.bpmn",
        container_format=ContainerFormat.BPMN_XML,
        input_representation=InputRepresentation.VECTOR_DIAGRAM,
        raw_nodes=[
            RawExtractedNode(
                node_id=None,
                name=RawExtractedAttribute[str].provided(value="Start"),
                node_type=RawExtractedAttribute[NodeType].provided(value=NodeType.START_EVENT),
            ),
            RawExtractedNode(
                node_id="MANUAL_END",
                name=RawExtractedAttribute[str].provided(value="End"),
                node_type=RawExtractedAttribute[NodeType].provided(value=NodeType.END_EVENT),
            ),
        ],
        raw_edges=[
            RawExtractedEdge(
                edge_id=None,
                source_node_id="N_001",
                target_node_id="MANUAL_END",
            )
        ],
    )

    res_gen = bridge.bridge(bundle_single)
    assert res_gen.mapping_success is True

    synth_node = res_gen.canonical_graph.nodes["N_001"]
    assert synth_node.metadata["is_generated_id"] is True
    assert synth_node.metadata["source_id"] is None
    assert synth_node.metadata["id_generation_basis"] == "synthesized_from_index_001"

    synth_edge = [e for e in res_gen.canonical_graph.edges if e.source_node_id == "N_001"][0]
    assert synth_edge.edge_id == "E_N_001_MANUAL_END_001"
    assert synth_edge.metadata["is_generated_id"] is True
    assert synth_edge.metadata["source_id"] is None
    assert synth_edge.metadata["id_generation_basis"] == "synthesized_from_endpoints_N_001_MANUAL_END_001"

    # 3. Sanitized ID
    bundle_san = _build_valid_sequential_bundle()
    bundle_san.raw_nodes[1].node_id = "OP 10 / Machining #1"
    bundle_san.raw_edges[0].target_node_id = "OP 10 / Machining #1"
    bundle_san.raw_edges[1].source_node_id = "OP 10 / Machining #1"

    res_san = bridge.bridge(bundle_san)
    assert res_san.mapping_success is True
    san_node = res_san.canonical_graph.nodes["OP_10___Machining__1"]
    assert san_node.metadata["is_generated_id"] is False
    assert san_node.metadata["sanitized_from_id"] == "OP 10 / Machining #1"


def test_format_detector_capability_distinction():
    """Verify is_recognized, is_supported, and implementation_available separation."""
    detector = FormatDetector()

    # 1. Recognized and Supported in Phase 1, but parser not yet available
    bpmn_xml = b"<?xml version='1.0'?><definitions xmlns='http://www.omg.org/spec/BPMN/20100524/MODEL'>"
    res_bpmn = detector.detect(content=bpmn_xml, filename="workflow.bpmn")
    assert res_bpmn.container_format == ContainerFormat.BPMN_XML
    assert res_bpmn.is_recognized is True
    assert res_bpmn.is_supported is True
    assert res_bpmn.implementation_available is False  # empty IMPLEMENTED_PARSER_FORMATS at 4.1.2

    # 2. When active_parsers includes BPMN, implementation_available is True
    res_active = detector.detect(
        content=bpmn_xml,
        filename="workflow.bpmn",
        active_parsers={ContainerFormat.BPMN_XML},
    )
    assert res_active.is_recognized is True
    assert res_active.is_supported is True
    assert res_active.implementation_available is True

    # 3. Unrecognized / Unknown format
    res_unk = detector.detect(content=b"\x00\x01\x02\x03\x04\x05", filename="unknown.xyz")
    assert res_unk.container_format == ContainerFormat.UNKNOWN
    assert res_unk.is_recognized is False
    assert res_unk.is_supported is False
    assert res_unk.implementation_available is False


# =============================================================================
# 11. Analytical Eligibility Harmonization Regression Tests (Checkpoint 4.2.4)
# =============================================================================

def test_eligibility_harmonization_valid_unambiguous_graph():
    """Verify structurally valid unambiguous graph is both valid and analytically eligible."""
    bundle = _build_valid_sequential_bundle()
    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is True
    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is True
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in result.issues)
    assert not any("analytically ineligible" in i.message for i in result.issues)


def test_eligibility_harmonization_ambiguous_route_probability_and_analytics_safety():
    """Verify ambiguous route probability preserves structural validity but blocks eligibility and fails safe in analytics."""
    loc = SourceLocation(line_number=1, element_id="xor_bundle")
    n_start = RawExtractedNode(
        node_id="START",
        node_type=RawExtractedAttribute.provided(NodeType.START_EVENT, location=loc),
        name=RawExtractedAttribute.provided("Start", location=loc),
    )
    n_xor_split = RawExtractedNode(
        node_id="DEC1",
        node_type=RawExtractedAttribute.provided(NodeType.DECISION_GATEWAY_XOR, location=loc),
        name=RawExtractedAttribute.provided("Branch Decision", location=loc),
    )
    n_branch_a = RawExtractedNode(
        node_id="OP_A",
        node_type=RawExtractedAttribute.provided(NodeType.OPERATION, location=loc),
        name=RawExtractedAttribute.provided("Branch A Op", location=loc),
        cycle_time=RawExtractedAttribute.provided(value=100.0, unit="SECONDS", location=loc),
        classification=RawExtractedAttribute.provided(ClassificationCategory.VA, location=loc),
    )
    n_branch_b = RawExtractedNode(
        node_id="OP_B",
        node_type=RawExtractedAttribute.provided(NodeType.OPERATION, location=loc),
        name=RawExtractedAttribute.provided("Branch B Op", location=loc),
        cycle_time=RawExtractedAttribute.provided(value=200.0, unit="SECONDS", location=loc),
        classification=RawExtractedAttribute.provided(ClassificationCategory.VA, location=loc),
    )
    n_xor_join = RawExtractedNode(
        node_id="DEC2",
        node_type=RawExtractedAttribute.provided(NodeType.DECISION_GATEWAY_XOR, location=loc),
        name=RawExtractedAttribute.provided("Merge Decision", location=loc),
    )
    n_end = RawExtractedNode(
        node_id="END",
        node_type=RawExtractedAttribute.provided(NodeType.END_EVENT, location=loc),
        name=RawExtractedAttribute.provided("End", location=loc),
    )

    # Edges: START -> DEC1, DEC1 -> OP_A (ambiguous prob), DEC1 -> OP_B (0.4 prob), OP_A -> DEC2, OP_B -> DEC2, DEC2 -> END
    edges = [
        RawExtractedEdge(source_node_id="START", target_node_id="DEC1"),
        RawExtractedEdge(
            edge_id="e_dec1_a",
            source_node_id="DEC1",
            target_node_id="OP_A",
            route_selection_probability=RawExtractedAttribute.ambiguous(
                candidates=["0.6", "0.4"], raw_text="0.6|0.4", location=loc
            ),
        ),
        RawExtractedEdge(
            edge_id="e_dec1_b",
            source_node_id="DEC1",
            target_node_id="OP_B",
            route_selection_probability=RawExtractedAttribute.ambiguous(
                candidates=["0.4", "0.6"], raw_text="0.4|0.6", location=loc
            ),
        ),
        RawExtractedEdge(source_node_id="OP_A", target_node_id="DEC2"),
        RawExtractedEdge(source_node_id="OP_B", target_node_id="DEC2"),
        RawExtractedEdge(source_node_id="DEC2", target_node_id="END"),
    ]

    bundle = ExtractionBundle(
        source_file_name="xor_test.csv",
        container_format=ContainerFormat.CSV,
        input_representation=InputRepresentation.STRUCTURED_TABULAR,
        raw_nodes=[n_start, n_xor_split, n_branch_a, n_branch_b, n_xor_join, n_end],
        raw_edges=edges,
    )

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    # Harmonized contract assertions:
    assert result.mapping_success is True
    assert result.is_structurally_valid is True  # Topology passes graph validation!
    assert result.is_analytically_eligible is False  # Semantic ambiguity blocks eligibility!
    assert any(
        i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "route_selection_probability" in i.message
        for i in result.issues
    )
    assert any(
        i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message
        for i in result.issues
    )

    # Metric-level analytical safety assertions:
    analytics_engine = SpecificationAnalyticsEngine()
    analytics = analytics_engine.compute_analytics(result.canonical_graph)
    assert analytics.is_valid is True
    # Independent valid metrics remain available
    assert analytics.all_branch_declared_work.status == MetricStatus.COMPLETE
    assert analytics.all_branch_declared_work.value_seconds == 300.0  # 100 + 200
    # Dependent probabilistic metrics fail safe to UNAVAILABLE
    assert analytics.expected_lead_time.status == MetricStatus.UNAVAILABLE


def test_eligibility_harmonization_ambiguous_edge_buffer():
    """Verify ambiguous edge buffer time sets is_analytically_eligible=False while preserving is_structurally_valid=True."""
    bundle = _build_valid_sequential_bundle()
    loc = SourceLocation(line_number=2, element_id="buffer_cell")
    bundle.raw_edges[1].buffer_time = RawExtractedAttribute.ambiguous(
        candidates=["15.0", "30.0"], raw_text="15s/30s", location=loc
    )

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "buffer_time" in i.message for i in result.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in result.issues)


def test_eligibility_harmonization_ambiguous_process_failure_probability():
    """Verify ambiguous process failure probability sets is_analytically_eligible=False."""
    bundle = _build_valid_sequential_bundle()
    loc = SourceLocation(line_number=2, element_id="scrap_cell")
    bundle.raw_edges[1].process_failure_probability = RawExtractedAttribute.ambiguous(
        candidates=["0.02", "0.05"], raw_text="2% to 5%", location=loc
    )

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "process_failure_probability" in i.message for i in result.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in result.issues)


def test_eligibility_harmonization_ambiguous_feedback_loop_declaration():
    """Verify ambiguous feedback loop declaration sets is_analytically_eligible=False."""
    bundle = _build_valid_sequential_bundle()
    bundle.raw_edges[1].metadata["is_feedback_loop_ambiguous"] = True

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "Feedback loop" in i.message for i in result.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in result.issues)


def test_eligibility_harmonization_ambiguous_node_attribute():
    """Verify ambiguous node attribute (e.g. cycle time) sets is_analytically_eligible=False."""
    bundle = _build_valid_sequential_bundle()
    loc = SourceLocation(line_number=2, element_id="op10_cell")
    bundle.raw_nodes[1].cycle_time = RawExtractedAttribute.ambiguous(
        candidates=["150.0", "180.0"], raw_text="150 or 180 sec", location=loc
    )

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "cycle_time" in i.message for i in result.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in result.issues)


def test_eligibility_harmonization_structurally_invalid_without_ambiguity():
    """Verify structurally invalid graph without ambiguities has is_structurally_valid=False and is_analytically_eligible=False."""
    bundle = _build_valid_sequential_bundle()
    # Break graph topology: truncate edges so terminal is unreachable
    bundle.raw_edges = bundle.raw_edges[:2]

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.is_structurally_valid is False
    assert result.is_analytically_eligible is False
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in result.issues)


def test_eligibility_harmonization_informational_diagnostics_do_not_block():
    """Verify informational diagnostics (synthesized IDs, unsupported extra metadata, sanitized IDs) do NOT block eligibility."""
    bundle = _build_valid_sequential_bundle()
    # 1. Edge IDs missing -> synthesized with INFO:MISSING_REQUIRED_FIELD
    for e in bundle.raw_edges:
        e.edge_id = None

    # 2. Extra unmapped metadata -> INFO:UNSUPPORTED_CONSTRUCT / preserved
    bundle.raw_nodes[1].metadata["custom_shopfloor_code"] = "CNC_BAY_4"

    # 3. Node ID with special chars -> sanitized with WARNING:IDENTIFIER_INVALID
    bundle.raw_nodes[1].node_id = "OP 10 @ Machining!"
    bundle.raw_edges[0].target_node_id = "OP 10 @ Machining!"
    bundle.raw_edges[1].source_node_id = "OP 10 @ Machining!"

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    # Diagnostics are present
    assert any(i.code == IngestionIssueCode.MISSING_REQUIRED_FIELD for i in result.issues)
    assert any(i.code == IngestionIssueCode.IDENTIFIER_INVALID for i in result.issues)

    # But analytical eligibility is NOT blocked!
    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is True
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in result.issues)
    assert not any("analytically ineligible" in i.message for i in result.issues)
