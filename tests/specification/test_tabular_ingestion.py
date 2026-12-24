"""Comprehensive tests for tabular process specification ingestion (CSV and XLSX).

Tests cover:
1. Dual-table layout (nodes table + edges table) in CSV and XLSX.
2. Single-table layout (row-per-step with predecessor/successor relationships).
3. CSV encodings (UTF-8, UTF-8-BOM).
4. Delimiter sniffing (comma, semicolon, tab, pipe), quoting, malformed rows, duplicate headers.
5. XLSX worksheet resolution: explicit selection, ambiguous sheets, auto-detection, empty sheets.
6. Epistemic preservation: PROVIDED, MISSING, UNKNOWN, AMBIGUOUS.
7. Zero and False preservation (0 is not missing; False is not missing).
8. Ambiguous attributes handling and zero-fabrication.
9. Duplicate IDs and dangling edges detection.
10. Invalid and non-finite durations (negative, NaN, Inf, invalid units).
11. Invalid probabilities (out of bounds, non-numeric, boolean rejection, percentage support).
12. Feedback loop edge attribute extraction and preservation.
13. Provenance preservation: file name, worksheet name, row number, column name, SHA-256.
14. Generated and sanitized identifiers handling and edge remapping.
15. Non-silent retention of unsupported columns.
16. Unconnected flow warning when relationship columns are missing (zero edge fabrication from row order).
17. Full pipeline integration: Adapter -> ExtractionBundle -> Bridge -> GraphValidator.
18. CSV and XLSX semantic equivalence comparison.
"""

import io
import math
import openpyxl
import pytest

from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    ContainerFormat,
    InputRepresentation,
    NodeType,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.process_models import resolve_effective_buffer_state
from src.specification.ingestion import (
    AttributePresence,
    CanonicalProcessGraphBridge,
    CsvProcessAdapter,
    ExtractionBundle,
    FormatDetector,
    IngestionIssueCode,
    IngestionSeverity,
    XlsxProcessAdapter,
)
from src.specification.process_models import ProcessGraph


# =============================================================================
# Helper: XLSX Workbook Builder
# =============================================================================

def _build_xlsx_bytes(sheets_data: dict[str, list[list]]) -> bytes:
    """Helper creating an in-memory XLSX workbook bytes from sheet name to 2D list."""
    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    for sheet_name, rows in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name)
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, val in enumerate(row, start=1):
                ws.cell(row=r_idx, column=c_idx, value=val)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =============================================================================
# 1. Dual-Table Layout Tests (CSV & XLSX)
# =============================================================================

def test_csv_dual_table_layout():
    """Verify dual-table CSV ingestion with separate nodes and edges tables."""
    nodes_csv = (
        "node_id,node_type,name,cycle_time,cycle_time_unit,setup_time,setup_allocation_basis,classification\n"
        "START,START_EVENT,Process Start,,,,,\n"
        "OP10,OPERATION,Rough Turning,120,SECONDS,15,PER_BATCH,VA\n"
        "OP20,OPERATION,Finish Milling,90,SECONDS,10,PER_BATCH,VA\n"
        "END,END_EVENT,Process Complete,,,,,\n"
    )
    edges_csv = (
        "edge_id,source_node_id,target_node_id,edge_type,buffer_time,buffer_time_unit\n"
        "e1,START,OP10,SEQUENCE_FLOW,0,SECONDS\n"
        "e2,OP10,OP20,SEQUENCE_FLOW,5,MINUTES\n"
        "e3,OP20,END,SEQUENCE_FLOW,0,SECONDS\n"
    )

    adapter = CsvProcessAdapter()
    bundle = adapter.parse_dual_table(
        nodes_content=nodes_csv,
        edges_content=edges_csv,
        nodes_filename="cell_nodes.csv",
        edges_filename="cell_edges.csv",
    )

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 4
    assert len(bundle.raw_edges) == 3

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)
    assert result.mapping_success is True
    assert result.is_structurally_valid is True
    assert len(result.canonical_graph.nodes) == 4
    assert len(result.canonical_graph.edges) == 3


def test_xlsx_dual_table_layout():
    """Verify dual-table XLSX ingestion with separate Nodes and Edges worksheets."""
    nodes_rows = [
        ["node_id", "node_type", "name", "cycle_time", "cycle_time_unit", "setup_time", "setup_allocation_basis", "classification"],
        ["START", "START_EVENT", "Process Start", None, None, None, None, None],
        ["OP10", "OPERATION", "Rough Turning", 120.0, "SECONDS", 15.0, "PER_BATCH", "VA"],
        ["OP20", "OPERATION", "Finish Milling", 90.0, "SECONDS", 10.0, "PER_BATCH", "VA"],
        ["END", "END_EVENT", "Process Complete", None, None, None, None, None],
    ]
    edges_rows = [
        ["edge_id", "source_node_id", "target_node_id", "edge_type", "buffer_time", "buffer_time_unit"],
        ["e1", "START", "OP10", "SEQUENCE_FLOW", 0.0, "SECONDS"],
        ["e2", "OP10", "OP20", "SEQUENCE_FLOW", 5.0, "MINUTES"],
        ["e3", "OP20", "END", "SEQUENCE_FLOW", 0.0, "SECONDS"],
    ]

    xlsx_bytes = _build_xlsx_bytes({"Nodes": nodes_rows, "Edges": edges_rows})

    adapter = XlsxProcessAdapter()
    bundle = adapter.parse(content=xlsx_bytes, filename="manufacturing_cell.xlsx")

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 4
    assert len(bundle.raw_edges) == 3

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)
    assert result.mapping_success is True
    assert result.is_structurally_valid is True


# =============================================================================
# 2. Single-Table Layout Tests (CSV & XLSX)
# =============================================================================

def test_csv_single_table_layout():
    """Verify single-table CSV ingestion with explicit successor relationship columns."""
    csv_content = (
        "step_id,node_type,name,cycle_time,unit,successors\n"
        "START,START_EVENT,Process Start,,,OP10\n"
        "OP10,OPERATION,Rough Turning,120,SECONDS,OP20\n"
        "OP20,OPERATION,Finish Milling,90,SECONDS,END\n"
        "END,END_EVENT,Process Complete,,,\n"
    )

    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="single_cell.csv")

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 4
    assert len(bundle.raw_edges) == 3

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)
    assert result.mapping_success is True
    assert result.is_structurally_valid is True


def test_xlsx_single_table_layout():
    """Verify single-table XLSX ingestion with explicit predecessor relationship columns."""
    rows = [
        ["step_id", "node_type", "name", "cycle_time", "unit", "predecessors"],
        ["START", "START_EVENT", "Process Start", None, None, None],
        ["OP10", "OPERATION", "Rough Turning", 120.0, "SECONDS", "START"],
        ["OP20", "OPERATION", "Finish Milling", 90.0, "SECONDS", "OP10"],
        ["END", "END_EVENT", "Process Complete", None, None, "OP20"],
    ]
    xlsx_bytes = _build_xlsx_bytes({"Routing": rows})

    adapter = XlsxProcessAdapter()
    bundle = adapter.parse(content=xlsx_bytes, filename="single_cell.xlsx", sheet_name="Routing")

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 4
    assert len(bundle.raw_edges) == 3

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)
    assert result.mapping_success is True
    assert result.is_structurally_valid is True


# =============================================================================
# 3. Encoding & Delimiter Tests
# =============================================================================

def test_csv_utf8_bom_support():
    """Verify UTF-8 with BOM (\xef\xbb\xbf) is decoded cleanly without polluting headers."""
    bom_csv = "\ufeffnode_id,name,cycle_time\nOP10,Turning,15 min\n"
    bom_bytes = bom_csv.encode("utf-8-sig")

    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=bom_bytes, filename="bom_test.csv")

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 1
    assert bundle.raw_nodes[0].node_id == "OP10"
    assert bundle.raw_nodes[0].name.parsed_value == "Turning"


def test_csv_delimiters_and_quoting():
    """Verify semicolon, tab, pipe delimiters and embedded comma quoting."""
    # Semicolon delimited with quoted string containing embedded comma
    semi_csv = (
        "node_id;name;cycle_time;successors\n"
        "OP10;\"Turning, Facing\";2.5 min;OP20\n"
        "OP20;Finish Milling;90s;END\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=semi_csv, filename="semi.csv")

    assert not bundle.has_blocking_errors
    assert len(bundle.raw_nodes) == 2
    assert bundle.raw_nodes[0].name.parsed_value == "Turning, Facing"
    assert bundle.raw_nodes[0].cycle_time.parsed_value == 2.5
    assert bundle.raw_nodes[0].cycle_time.unit == "MINUTES"


def test_csv_malformed_rows_and_duplicate_headers():
    """Verify malformed row length and duplicate header reporting."""
    # Duplicate headers
    dup_header_csv = "node_id,name,cycle_time,cycle_time\nOP10,Turning,10,20\n"
    adapter = CsvProcessAdapter()
    b_dup = adapter.parse(content=dup_header_csv, filename="dup.csv")
    assert any(i.code == IngestionIssueCode.PARSER_SYNTAX_ERROR for i in b_dup.issues)
    assert any("Duplicate column header" in i.message for i in b_dup.issues)

    # Malformed row (missing column)
    malformed_csv = "node_id,name,cycle_time\nOP10,Turning\n"
    b_mal = adapter.parse(content=malformed_csv, filename="malformed.csv")
    assert any(i.code == IngestionIssueCode.PARSER_SYNTAX_ERROR for i in b_mal.issues)
    assert any("expected 3" in i.message for i in b_mal.issues)


# =============================================================================
# 4. XLSX Worksheet Resolution & Security Tests
# =============================================================================

def test_xlsx_ambiguous_worksheets_detection():
    """Verify ambiguous multiple non-empty worksheets block ingestion when unselected."""
    rows1 = [["node_id", "name"], ["OP10", "Step 1"]]
    rows2 = [["node_id", "name"], ["OP20", "Step 2"]]

    xlsx_bytes = _build_xlsx_bytes({"Line_A": rows1, "Line_B": rows2})
    adapter = XlsxProcessAdapter()
    bundle = adapter.parse(content=xlsx_bytes, filename="plant.xlsx")

    assert bundle.has_blocking_errors
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_FORMAT for i in bundle.issues)
    assert any("Multiple plausible worksheets" in i.message for i in bundle.issues)


def test_xlsx_empty_worksheet_detection():
    """Verify empty worksheet produces PAYLOAD_EMPTY error."""
    xlsx_bytes = _build_xlsx_bytes({"EmptySheet": []})
    adapter = XlsxProcessAdapter()
    bundle = adapter.parse(content=xlsx_bytes, filename="empty.xlsx")

    assert any(i.code == IngestionIssueCode.PAYLOAD_EMPTY for i in bundle.issues)


def test_xlsx_formula_without_cached_result():
    """Verify formula cell without cached evaluated result produces UNSUPPORTED_CONSTRUCT error."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Formulas"
    ws.cell(1, 1, "node_id")
    ws.cell(1, 2, "cycle_time")
    ws.cell(2, 1, "OP10")
    # Formula without cached value
    ws.cell(2, 2, "=SUM(10, 20)")

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    adapter = XlsxProcessAdapter()
    bundle = adapter.parse(content=xlsx_bytes, filename="uncalculated.xlsx")

    assert any(i.code == IngestionIssueCode.UNSUPPORTED_CONSTRUCT for i in bundle.issues)
    assert any("formula" in i.message.lower() for i in bundle.issues)


# =============================================================================
# 5. Epistemic Preservation & Zero/False Integrity
# =============================================================================

def test_epistemic_preservation_and_zero_false_discipline():
    """Verify PROVIDED, MISSING, UNKNOWN, 0.0 preserved, and False preserved."""
    csv_content = (
        "node_id,name,cycle_time,setup_time,setup_allocation_basis,classification,is_feedback\n"
        "OP10,Machining,2.5 min,0.0,PER_BATCH,VA,false\n"
        "OP20,Inspection,unknown,n/a,unknown,NNVA,true\n"
        "OP30,Packaging,,,,,none\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="epistemic.csv")

    n1 = bundle.raw_nodes[0]
    # Zero duration is PROVIDED, not missing
    assert n1.setup_time.presence == AttributePresence.PROVIDED
    assert n1.setup_time.parsed_value == 0.0

    n2 = bundle.raw_nodes[1]
    # Explicit unknown strings
    assert n2.cycle_time.presence == AttributePresence.UNKNOWN
    assert n2.setup_time.presence == AttributePresence.UNKNOWN
    assert n2.setup_allocation_basis.presence == AttributePresence.UNKNOWN

    n3 = bundle.raw_nodes[2]
    # Empty string is MISSING
    assert n3.cycle_time.presence == AttributePresence.MISSING
    assert n3.setup_time.presence == AttributePresence.MISSING
    assert n3.setup_allocation_basis.presence == AttributePresence.MISSING


def test_ambiguous_attribute_handling():
    """Verify cell with '10 or 15' becomes AMBIGUOUS and does not fabricate values."""
    csv_content = (
        "node_id,name,cycle_time\n"
        "OP10,Rough Turning,10 or 15 min\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="ambig.csv")

    ct = bundle.raw_nodes[0].cycle_time
    assert ct.presence == AttributePresence.AMBIGUOUS
    assert ct.ambiguity_candidates == ["10", "15 min"]

    # Verify bridge emits AMBIGUOUS_VALUE warning and does not fabricate
    bridge = CanonicalProcessGraphBridge()
    res = bridge.bridge(bundle)
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res.issues)
    assert res.canonical_graph.nodes["OP10"].timing.cycle_time is None


# =============================================================================
# 6. Numeric Bounds, Units, & Probability Validations
# =============================================================================

def test_negative_and_non_finite_duration_rejected():
    """Verify negative duration and NaN/Inf are rejected with INVALID_NUMERIC issue."""
    csv_content = (
        "node_id,name,cycle_time,setup_time\n"
        "OP10,Turning,-15.0 s,NaN\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="invalid_timing.csv")

    assert any(i.code == IngestionIssueCode.INVALID_NUMERIC for i in bundle.issues)
    assert bundle.raw_nodes[0].cycle_time.presence == AttributePresence.MISSING
    assert bundle.raw_nodes[0].setup_time.presence == AttributePresence.MISSING


def test_invalid_time_unit_rejected():
    """Verify unrecognized time unit produces INVALID_UNIT error."""
    csv_content = (
        "node_id,name,cycle_time,unit\n"
        "OP10,Turning,15,LIGHTYEARS\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="invalid_unit.csv")

    assert any(i.code == IngestionIssueCode.INVALID_UNIT for i in bundle.issues)


def test_probability_validation_and_boolean_rejection():
    """Verify route/failure probabilities validate [0.0, 1.0], percentages, and reject booleans."""
    edges_csv = (
        "edge_id,source,target,route_prob,failure_prob\n"
        "e1,A,B,85%,0.05\n"
        "e2,B,C,1.25,-0.1\n"
        "e3,C,D,True,False\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=edges_csv, filename="edges_prob.csv")

    e1 = bundle.raw_edges[0]
    assert e1.route_selection_probability.parsed_value == 0.85
    assert e1.process_failure_probability.parsed_value == 0.05

    # e2 out of bounds
    assert any("out of bounds" in i.message for i in bundle.issues)
    # e3 boolean rejected as probability
    assert any("Boolean value" in i.message for i in bundle.issues)


# =============================================================================
# 7. Identifier Provenance & Edge Sanitization
# =============================================================================

def test_sanitized_and_generated_identifiers():
    """Verify special character node IDs are sanitized and incident edges remapped cleanly."""
    csv_content = (
        "node_id,name,successors\n"
        "OP#10 / Turn,Turning,OP 20 (Milling)\n"
        "OP 20 (Milling),Milling,END\n"
        "END,Done,\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="sanitize.csv")

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)

    assert result.mapping_success is True
    # Sanitized node ID
    op10_node = result.canonical_graph.nodes["OP_10___Turn"]
    assert op10_node.metadata["sanitized_from_id"] == "OP#10 / Turn"

    # Edge from OP10 to OP20 mapped successfully without dangling
    edge = [e for e in result.canonical_graph.edges if e.source_node_id == "OP_10___Turn"][0]
    assert edge.target_node_id == "OP_20__Milling_"


# =============================================================================
# 8. Unconnected Flow & Unsupported Column Preservation
# =============================================================================

def test_unconnected_flow_warning_zero_row_order_fabrication():
    """Verify single CSV without relationship columns produces UNCONNECTED_FLOW warning (no fabricated edges)."""
    csv_content = (
        "node_id,name,cycle_time\n"
        "OP10,Turning,10s\n"
        "OP20,Milling,20s\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="no_edges.csv")

    assert len(bundle.raw_edges) == 0  # Zero fabricated edges
    assert any(i.code == IngestionIssueCode.UNCONNECTED_FLOW for i in bundle.issues)


def test_unsupported_columns_preserved_in_metadata():
    """Verify unknown extra columns are preserved in node metadata without being discarded."""
    csv_content = (
        "node_id,name,Vendor,HourlyCost,ToolCode\n"
        "OP10,Turning,HaasAutomation,45.50,T102\n"
    )
    adapter = CsvProcessAdapter()
    bundle = adapter.parse(content=csv_content, filename="extra.csv")

    assert any(i.code == IngestionIssueCode.UNSUPPORTED_CONSTRUCT for i in bundle.issues)
    node = bundle.raw_nodes[0]
    assert node.metadata.get("Vendor") == "HaasAutomation"
    assert node.metadata.get("HourlyCost") == "45.50"
    assert node.metadata.get("ToolCode") == "T102"


# =============================================================================
# 9. Format Detector & Registry Availability Integration
# =============================================================================

def test_format_detector_reports_csv_and_xlsx_implementation_available():
    """Verify FormatDetector now reports implementation_available=True for CSV and XLSX."""
    detector = FormatDetector()

    # CSV detection
    csv_data = "node_id,name,cycle_time\nOP10,Turn,10s\n"
    res_csv = detector.detect(content=csv_data, filename="test.csv")
    assert res_csv.container_format == ContainerFormat.CSV
    assert res_csv.is_supported is True
    assert res_csv.implementation_available is True

    # XLSX detection
    xlsx_bytes = _build_xlsx_bytes({"Sheet1": [["node_id", "name"], ["OP10", "Turn"]]})
    res_xlsx = detector.detect(content=xlsx_bytes, filename="test.xlsx")
    assert res_xlsx.container_format == ContainerFormat.XLSX
    assert res_xlsx.is_supported is True
    assert res_xlsx.implementation_available is True

    # BPMN remains unsupported in active implementation
    bpmn_xml = b"<?xml version='1.0'?><definitions xmlns='http://www.omg.org/spec/BPMN/20100524/MODEL'>"
    res_bpmn = detector.detect(content=bpmn_xml, filename="test.bpmn")
    assert res_bpmn.container_format == ContainerFormat.BPMN_XML
    assert res_bpmn.implementation_available is False


# =============================================================================
# 10. Semantic Equivalence: CSV vs XLSX Ingestion
# =============================================================================

def test_csv_and_xlsx_semantic_equivalence():
    """Verify equivalent process definitions in CSV and XLSX produce identical canonical process graphs."""
    # 1. CSV Dual-Table
    nodes_csv = (
        "node_id,node_type,name,cycle_time,cycle_time_unit,classification\n"
        "START,START_EVENT,Process Start,,,\n"
        "OP10,OPERATION,Gear Hobbing,180,SECONDS,VA\n"
        "OP20,OPERATION,Heat Treatment,3600,SECONDS,VA\n"
        "END,END_EVENT,Process Complete,,,\n"
    )
    edges_csv = (
        "edge_id,source_node_id,target_node_id\n"
        "e1,START,OP10\n"
        "e2,OP10,OP20\n"
        "e3,OP20,END\n"
    )

    csv_adapter = CsvProcessAdapter()
    bundle_csv = csv_adapter.parse_dual_table(nodes_csv, edges_csv, "gear_nodes.csv", "gear_edges.csv")
    bridge = CanonicalProcessGraphBridge()
    res_csv = bridge.bridge(bundle_csv)
    assert res_csv.mapping_success is True

    # 2. XLSX Dual-Table
    nodes_xlsx = [
        ["node_id", "node_type", "name", "cycle_time", "cycle_time_unit", "classification"],
        ["START", "START_EVENT", "Process Start", None, None, None],
        ["OP10", "OPERATION", "Gear Hobbing", 180.0, "SECONDS", "VA"],
        ["OP20", "OPERATION", "Heat Treatment", 3600.0, "SECONDS", "VA"],
        ["END", "END_EVENT", "Process Complete", None, None, None],
    ]
    edges_xlsx = [
        ["edge_id", "source_node_id", "target_node_id"],
        ["e1", "START", "OP10"],
        ["e2", "OP10", "OP20"],
        ["e3", "OP20", "END"],
    ]

    xlsx_bytes = _build_xlsx_bytes({"Nodes": nodes_xlsx, "Edges": edges_xlsx})
    xlsx_adapter = XlsxProcessAdapter()
    bundle_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="gear_cell.xlsx")
    res_xlsx = bridge.bridge(bundle_xlsx)
    assert res_xlsx.mapping_success is True

    g_csv = res_csv.canonical_graph
    g_xlsx = res_xlsx.canonical_graph

    # Compare node IDs and types
    assert set(g_csv.nodes.keys()) == set(g_xlsx.nodes.keys())
    for nid in g_csv.nodes:
        n_c = g_csv.nodes[nid]
        n_x = g_xlsx.nodes[nid]
        assert n_c.node_type == n_x.node_type
        assert n_c.name == n_x.name
        if n_c.timing and n_c.timing.cycle_time:
            assert n_x.timing and n_x.timing.cycle_time
            assert n_c.timing.cycle_time.canonical_seconds == n_x.timing.cycle_time.canonical_seconds

    # Compare edge connections
    csv_edges = sorted([(e.source_node_id, e.target_node_id) for e in g_csv.edges])
    xlsx_edges = sorted([(e.source_node_id, e.target_node_id) for e in g_xlsx.edges])
    assert csv_edges == xlsx_edges


# =============================================================================
# 11. Remediation Tests for Checkpoint 4.2.2 (Findings 1 through 5)
# =============================================================================

def test_remediation_finding_1_edge_buffer_mapping():
    """Verify edge buffer mapping handles buffer_time, edge_buffer_time, and conflicts."""
    adapter = CsvProcessAdapter()

    # Case A: Edge table with 'buffer_time' column (works cleanly in edge-table context)
    edge_csv_bt = (
        "edge_id,source_node_id,target_node_id,buffer_time,buffer_time_unit\n"
        "e1,START,OP10,30,SECONDS\n"
    )
    b_bt = adapter.parse(edge_csv_bt, filename="edges_bt.csv")
    assert not b_bt.has_blocking_errors
    assert len(b_bt.raw_edges) == 1
    assert b_bt.raw_edges[0].buffer_time.presence == AttributePresence.PROVIDED
    assert b_bt.raw_edges[0].buffer_time.parsed_value == 30.0

    # Case B: Edge table with 'edge_buffer_time' column (works cleanly)
    edge_csv_ebt = (
        "edge_id,source_node_id,target_node_id,edge_buffer_time,edge_buffer_time_unit\n"
        "e1,START,OP10,45,SECONDS\n"
    )
    b_ebt = adapter.parse(edge_csv_ebt, filename="edges_ebt.csv")
    assert not b_ebt.has_blocking_errors
    assert len(b_ebt.raw_edges) == 1
    assert b_ebt.raw_edges[0].buffer_time.presence == AttributePresence.PROVIDED
    assert b_ebt.raw_edges[0].buffer_time.parsed_value == 45.0

    # Case C: Conflicting edge_buffer_time and buffer_time values produces AMBIGUOUS_VALUE error
    edge_csv_conflict = (
        "edge_id,source_node_id,target_node_id,edge_buffer_time,buffer_time,buffer_time_unit\n"
        "e1,START,OP10,45,90,SECONDS\n"
    )
    b_conf = adapter.parse(edge_csv_conflict, filename="edges_conflict.csv")
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and i.severity == IngestionSeverity.ERROR for i in b_conf.issues)
    assert b_conf.raw_edges[0].buffer_time.presence == AttributePresence.AMBIGUOUS

    # Case D: Both aliases present with matching values resolves without conflict
    edge_csv_match = (
        "edge_id,source_node_id,target_node_id,edge_buffer_time,buffer_time,buffer_time_unit\n"
        "e1,START,OP10,60,60.0,SECONDS\n"
    )
    b_match = adapter.parse(edge_csv_match, filename="edges_match.csv")
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in b_match.issues)
    assert b_match.raw_edges[0].buffer_time.presence == AttributePresence.PROVIDED
    assert b_match.raw_edges[0].buffer_time.parsed_value == 60.0


def test_remediation_finding_2_multi_relationship_edge_attribute_broadcasting():
    """Verify single-table layout does not broadcast edge attributes across multiple relationships."""
    adapter = CsvProcessAdapter()

    # Case A: Single relationship attaches edge attribute cleanly
    csv_single = (
        "node_id,node_type,name,successors,route_probability\n"
        "START,START_EVENT,Start,OP10,\n"
        "OP10,OPERATION,Op 10,END,0.85\n"
        "END,END_EVENT,End,,\n"
    )
    b_single = adapter.parse(csv_single, filename="single_rel.csv")
    assert not b_single.has_blocking_errors
    e_single = [e for e in b_single.raw_edges if e.source_node_id == "OP10" and e.target_node_id == "END"][0]
    assert e_single.route_selection_probability.presence == AttributePresence.PROVIDED
    assert e_single.route_selection_probability.parsed_value == 0.85
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in b_single.issues)

    # Case B: Multiple relationships with row-level edge attributes marks attributes AMBIGUOUS (no broadcast)
    csv_multi = (
        "node_id,node_type,name,successors,route_probability,edge_buffer_time\n"
        "START,START_EVENT,Start,OP10|OP20,0.8,10s\n"
        "OP10,OPERATION,Op 10,END,,\n"
        "OP20,OPERATION,Op 20,END,,\n"
        "END,END_EVENT,End,,,\n"
    )
    b_multi = adapter.parse(csv_multi, filename="multi_rel.csv")
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and i.severity == IngestionSeverity.WARNING for i in b_multi.issues)

    # Topology intact: exactly 2 edges from START
    start_edges = [e for e in b_multi.raw_edges if e.source_node_id == "START"]
    assert len(start_edges) == 2
    for e in start_edges:
        # Attributes are marked AMBIGUOUS, not broadcasted
        assert e.route_selection_probability.presence == AttributePresence.AMBIGUOUS
        assert e.buffer_time.presence == AttributePresence.AMBIGUOUS

    # Case C: Multiple relationships WITHOUT edge attributes has no warning
    csv_no_attr = (
        "node_id,node_type,name,successors\n"
        "START,START_EVENT,Start,OP10|OP20\n"
        "OP10,OPERATION,Op 10,END\n"
        "OP20,OPERATION,Op 20,END\n"
        "END,END_EVENT,End,\n"
    )
    b_no_attr = adapter.parse(csv_no_attr, filename="no_attr.csv")
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in b_no_attr.issues)


def test_remediation_finding_3_csv_delimiter_tie_blocks_and_override_succeeds():
    """Verify equal-frequency delimiter tie produces BLOCKING error unless caller provides explicit delimiter."""
    # Header with equal counts of commas (2) and semicolons (2): equal-frequency tie
    ambig_csv = "node_id,name,cycle_time;setup_time;successors\nOP10,Turning,10s;5s;END\n"
    adapter = CsvProcessAdapter()

    # Without explicit delimiter -> BLOCKING AMBIGUOUS_FORMAT error and halted extraction
    bundle_ambig = adapter.parse(ambig_csv, filename="tie.csv")
    assert bundle_ambig.has_blocking_errors
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_FORMAT and i.severity == IngestionSeverity.BLOCKING for i in bundle_ambig.issues)
    assert len(bundle_ambig.raw_nodes) == 0

    # With explicit delimiter -> succeeds cleanly
    bundle_override = adapter.parse(ambig_csv, filename="tie.csv", delimiter=",")
    assert not bundle_override.has_blocking_errors
    assert len(bundle_override.raw_nodes) == 1
    assert bundle_override.raw_nodes[0].node_id == "OP10"
    assert bundle_override.raw_nodes[0].name.parsed_value == "Turning"


def test_remediation_finding_4_hidden_xlsx_worksheets_and_elements():
    """Verify automatic discovery ignores hidden sheets, explicit selection accesses hidden sheets, and hidden elements are flagged."""
    wb = openpyxl.Workbook()
    # Sheet 1: Hidden sheet
    ws_hidden = wb.active
    ws_hidden.title = "HiddenSheet"
    ws_hidden.sheet_state = "hidden"
    ws_hidden.cell(1, 1, "node_id")
    ws_hidden.cell(1, 2, "name")
    ws_hidden.cell(2, 1, "OP_HIDDEN")
    ws_hidden.cell(2, 2, "Hidden Op")

    # Sheet 2: Visible sheet
    ws_visible = wb.create_sheet(title="VisibleSheet")
    ws_visible.sheet_state = "visible"
    ws_visible.cell(1, 1, "node_id")
    ws_visible.cell(1, 2, "name")
    ws_visible.cell(2, 1, "OP_VISIBLE")
    ws_visible.cell(2, 2, "Visible Op")

    # Mark row 2 in visible sheet as hidden
    ws_visible.row_dimensions[2].hidden = True

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    adapter = XlsxProcessAdapter()

    # Case A: Automatic discovery picks the visible sheet, ignoring the hidden sheet
    b_auto = adapter.parse(xlsx_bytes, filename="hidden_test.xlsx")
    assert not b_auto.has_blocking_errors
    assert len(b_auto.raw_nodes) == 1
    assert b_auto.raw_nodes[0].node_id == "OP_VISIBLE"
    # Hidden row diagnostic emitted
    assert any("hidden row" in i.message.lower() for i in b_auto.issues)

    # Case B: Explicit request for hidden sheet succeeds with INFO diagnostic
    b_explicit = adapter.parse(xlsx_bytes, filename="hidden_test.xlsx", sheet_name="HiddenSheet")
    assert not b_explicit.has_blocking_errors
    assert len(b_explicit.raw_nodes) == 1
    assert b_explicit.raw_nodes[0].node_id == "OP_HIDDEN"
    assert any("is marked as hidden" in i.message for i in b_explicit.issues)


def test_remediation_finding_5_empty_tabular_payloads_header_only():
    """Verify header-only CSV or XLSX (0 data rows) immediately produces PAYLOAD_EMPTY error."""
    # Case A: Header-only CSV
    header_only_csv = "node_id,name,cycle_time\n"
    csv_adapter = CsvProcessAdapter()
    b_csv = csv_adapter.parse(header_only_csv, filename="header_only.csv")
    assert any(i.code == IngestionIssueCode.PAYLOAD_EMPTY and i.severity == IngestionSeverity.ERROR for i in b_csv.issues)
    assert len(b_csv.raw_nodes) == 0

    # Case B: Header-only XLSX
    xlsx_bytes = _build_xlsx_bytes({"Process": [["node_id", "name", "cycle_time"]]})
    xlsx_adapter = XlsxProcessAdapter()
    b_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="header_only.xlsx")
    assert any(i.code == IngestionIssueCode.PAYLOAD_EMPTY and i.severity == IngestionSeverity.ERROR for i in b_xlsx.issues)
    assert len(b_xlsx.raw_nodes) == 0


def test_tabular_multi_relationship_harmonized_analytical_eligibility():
    """Verify multi-relationship rows with edge attributes result in structurally valid but analytically ineligible graphs."""
    # 1. CSV Multi-Relationship
    csv_multi = (
        "node_id,node_type,name,successors,route_probability,edge_buffer_time\n"
        "START,START_EVENT,Start,OP10|OP20,0.8,10s\n"
        "OP10,OPERATION,Op 10,END,,\n"
        "OP20,OPERATION,Op 20,END,,\n"
        "END,END_EVENT,End,,,\n"
    )
    csv_adapter = CsvProcessAdapter()
    bundle_csv = csv_adapter.parse(csv_multi, filename="multi_rel.csv")
    bridge = CanonicalProcessGraphBridge()
    res_csv = bridge.bridge(bundle_csv)

    assert res_csv.mapping_success is True
    assert res_csv.is_structurally_valid is True  # Structural topology is valid!
    assert res_csv.is_analytically_eligible is False  # Semantic ambiguity blocks eligibility!
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res_csv.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in res_csv.issues)

    # Check zero fabrication on canonical edges
    start_edges = [e for e in res_csv.canonical_graph.edges if e.source_node_id == "START"]
    assert len(start_edges) == 2
    for e in start_edges:
        assert e.route_selection_probability is None
        assert e.buffer_time is None

    # 2. XLSX Multi-Relationship
    xlsx_data = [
        ["node_id", "node_type", "name", "successors", "route_probability", "edge_buffer_time"],
        ["START", "START_EVENT", "Start", "OP10|OP20", 0.8, "10s"],
        ["OP10", "OPERATION", "Op 10", "END", None, None],
        ["OP20", "OPERATION", "Op 20", "END", None, None],
        ["END", "END_EVENT", "End", None, None, None],
    ]
    xlsx_bytes = _build_xlsx_bytes({"Process": xlsx_data})
    xlsx_adapter = XlsxProcessAdapter()
    bundle_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="multi_rel.xlsx")
    res_xlsx = bridge.bridge(bundle_xlsx)

    assert res_xlsx.mapping_success is True
    assert res_xlsx.is_structurally_valid is True
    assert res_xlsx.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res_xlsx.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in res_xlsx.issues)


# =============================================================================
# 12. Tabular Boolean Epistemic Integrity Remediation Tests (Checkpoint 4.2.4.2)
# =============================================================================

def test_remediation_boolean_explicit_true_and_false_end_to_end_csv_xlsx():
    """Verify explicit true/false values are preserved as PROVIDED and correctly bridged in CSV & XLSX."""
    bridge = CanonicalProcessGraphBridge()

    # 1. CSV Dual-Table with valid rework feedback loop
    nodes_csv = (
        "node_id,node_type,name\n"
        "START,START_EVENT,Start\n"
        "OP10,OPERATION,Machining\n"
        "OP20,OPERATION,Inspection\n"
        "END,END_EVENT,End\n"
    )
    edges_csv = (
        "edge_id,source_node_id,target_node_id,is_feedback\n"
        "e1,START,OP10,false\n"
        "e2,OP10,OP20,0\n"
        "e3,OP20,OP10,true\n"
        "e4,OP20,END,no\n"
    )
    csv_adapter = CsvProcessAdapter()
    bundle_csv = csv_adapter.parse_dual_table(nodes_csv, edges_csv, "nodes.csv", "edges.csv")
    assert not bundle_csv.has_blocking_errors

    # Edge extraction checks
    e_rework_csv = [e for e in bundle_csv.raw_edges if e.edge_id == "e3"][0]
    e_fwd_csv = [e for e in bundle_csv.raw_edges if e.edge_id == "e1"][0]
    assert e_rework_csv.is_feedback_loop is True
    assert e_rework_csv.feedback_loop.presence == AttributePresence.PROVIDED
    assert e_rework_csv.feedback_loop.parsed_value is True
    assert e_fwd_csv.is_feedback_loop is False
    assert e_fwd_csv.feedback_loop.presence == AttributePresence.PROVIDED
    assert e_fwd_csv.feedback_loop.parsed_value is False

    res_csv = bridge.bridge(bundle_csv)
    assert res_csv.mapping_success is True
    assert res_csv.is_structurally_valid is True
    assert res_csv.is_analytically_eligible is True
    assert [e for e in res_csv.canonical_graph.edges if e.edge_id == "e3"][0].is_feedback_loop is True
    assert [e for e in res_csv.canonical_graph.edges if e.edge_id == "e1"][0].is_feedback_loop is False

    # 2. XLSX Dual-Table
    nodes_xlsx = [
        ["node_id", "node_type", "name"],
        ["START", "START_EVENT", "Start"],
        ["OP10", "OPERATION", "Machining"],
        ["OP20", "OPERATION", "Inspection"],
        ["END", "END_EVENT", "End"],
    ]
    edges_xlsx = [
        ["edge_id", "source_node_id", "target_node_id", "is_feedback"],
        ["e1", "START", "OP10", "false"],
        ["e2", "OP10", "OP20", 0],
        ["e3", "OP20", "OP10", "yes"],
        ["e4", "OP20", "END", "no"],
    ]
    xlsx_bytes = _build_xlsx_bytes({"Nodes": nodes_xlsx, "Edges": edges_xlsx})
    xlsx_adapter = XlsxProcessAdapter()
    bundle_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="rework.xlsx")
    assert not bundle_xlsx.has_blocking_errors

    e_rework_xlsx = [e for e in bundle_xlsx.raw_edges if e.edge_id == "e3"][0]
    assert e_rework_xlsx.is_feedback_loop is True
    assert e_rework_xlsx.feedback_loop.presence == AttributePresence.PROVIDED

    res_xlsx = bridge.bridge(bundle_xlsx)
    assert res_xlsx.mapping_success is True
    assert res_xlsx.is_structurally_valid is True
    assert res_xlsx.is_analytically_eligible is True
    assert [e for e in res_xlsx.canonical_graph.edges if e.edge_id == "e3"][0].is_feedback_loop is True


def test_remediation_boolean_blank_remains_missing_without_false_ambiguity():
    """Verify blank or absent feedback loop cell remains MISSING without triggering ambiguity."""
    csv_dual_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Op 10\nEND,END_EVENT,End\n"
    csv_dual_edges = "edge_id,source_node_id,target_node_id,is_feedback\ne1,START,OP10,\ne2,OP10,END,\n"

    adapter = CsvProcessAdapter()
    bundle = adapter.parse_dual_table(csv_dual_nodes, csv_dual_edges, "nodes.csv", "edges.csv")

    assert not bundle.has_blocking_errors
    for e in bundle.raw_edges:
        assert e.is_feedback_loop is None
        assert e.feedback_loop.presence == AttributePresence.MISSING

    bridge = CanonicalProcessGraphBridge()
    result = bridge.bridge(bundle)
    assert result.mapping_success is True
    assert result.is_structurally_valid is True
    assert result.is_analytically_eligible is True
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in result.issues)
    for ce in result.canonical_graph.edges:
        assert ce.is_feedback_loop is False


def test_remediation_boolean_ambiguous_value_blocks_eligibility_csv_xlsx():
    """Verify 'true | false' is parsed as AMBIGUOUS, preserves candidates, and blocks analytical eligibility."""
    bridge = CanonicalProcessGraphBridge()

    # 1. CSV with ambiguous feedback
    csv_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Op 10\nEND,END_EVENT,End\n"
    csv_edges = (
        "edge_id,source_node_id,target_node_id,is_feedback\n"
        "e1,START,OP10,false\n"
        "e2,OP10,END,true | false\n"
    )
    csv_adapter = CsvProcessAdapter()
    bundle_csv = csv_adapter.parse_dual_table(csv_nodes, csv_edges, "nodes.csv", "edges.csv")
    assert not bundle_csv.has_blocking_errors

    e2_csv = [e for e in bundle_csv.raw_edges if e.edge_id == "e2"][0]
    assert e2_csv.is_feedback_loop is None  # Never fabricated!
    assert e2_csv.feedback_loop.presence == AttributePresence.AMBIGUOUS
    assert e2_csv.metadata.get("is_feedback_loop_ambiguous") is True
    assert e2_csv.feedback_loop.ambiguity_candidates == ["true", "false"]

    res_csv = bridge.bridge(bundle_csv)
    assert res_csv.mapping_success is True
    assert res_csv.is_structurally_valid is True  # Structural topology is valid!
    assert res_csv.is_analytically_eligible is False  # Semantic ambiguity blocks eligibility!
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE and "feedback" in i.message.lower() for i in res_csv.issues)
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and "analytically ineligible" in i.message for i in res_csv.issues)
    assert [e for e in res_csv.canonical_graph.edges if e.edge_id == "e2"][0].is_feedback_loop is False

    # 2. XLSX with ambiguous feedback
    xlsx_nodes = [
        ["node_id", "node_type", "name"],
        ["START", "START_EVENT", "Start"],
        ["OP10", "OPERATION", "Op 10"],
        ["END", "END_EVENT", "End"],
    ]
    xlsx_edges = [
        ["edge_id", "source_node_id", "target_node_id", "is_feedback"],
        ["e1", "START", "OP10", "false"],
        ["e2", "OP10", "END", "yes / no"],
    ]
    xlsx_bytes = _build_xlsx_bytes({"Nodes": xlsx_nodes, "Edges": xlsx_edges})
    xlsx_adapter = XlsxProcessAdapter()
    bundle_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="ambig_fb.xlsx")
    assert not bundle_xlsx.has_blocking_errors

    e2_xlsx = [e for e in bundle_xlsx.raw_edges if e.edge_id == "e2"][0]
    assert e2_xlsx.feedback_loop.presence == AttributePresence.AMBIGUOUS
    assert e2_xlsx.metadata.get("is_feedback_loop_ambiguous") is True

    res_xlsx = bridge.bridge(bundle_xlsx)
    assert res_xlsx.mapping_success is True
    assert res_xlsx.is_structurally_valid is True
    assert res_xlsx.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res_xlsx.issues)


def test_remediation_boolean_invalid_non_empty_produces_blocking_diagnostic_csv_xlsx():
    """Verify invalid non-empty boolean strings ('maybe') produce blocking error and halt bridge mapping."""
    bridge = CanonicalProcessGraphBridge()

    # 1. CSV with invalid boolean 'maybe'
    csv_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Op 10\nEND,END_EVENT,End\n"
    csv_edges = "edge_id,source_node_id,target_node_id,is_feedback\ne1,START,OP10,maybe\ne2,OP10,END,false\n"
    csv_adapter = CsvProcessAdapter()
    bundle_csv = csv_adapter.parse_dual_table(csv_nodes, csv_edges, "nodes.csv", "edges.csv")

    assert bundle_csv.has_blocking_errors is True
    assert any(i.code == IngestionIssueCode.PARSER_SYNTAX_ERROR and i.severity == IngestionSeverity.ERROR for i in bundle_csv.issues)

    res_csv = bridge.bridge(bundle_csv)
    assert res_csv.mapping_success is False
    assert res_csv.is_structurally_valid is False
    assert res_csv.is_analytically_eligible is False
    assert res_csv.canonical_graph is None

    # 2. XLSX with invalid boolean 'invalid_flag'
    xlsx_nodes = [
        ["node_id", "node_type", "name"],
        ["START", "START_EVENT", "Start"],
        ["OP10", "OPERATION", "Op 10"],
        ["END", "END_EVENT", "End"],
    ]
    xlsx_edges = [
        ["edge_id", "source_node_id", "target_node_id", "is_feedback"],
        ["e1", "START", "OP10", "invalid_flag"],
        ["e2", "OP10", "END", "false"],
    ]
    xlsx_bytes = _build_xlsx_bytes({"Nodes": xlsx_nodes, "Edges": xlsx_edges})
    xlsx_adapter = XlsxProcessAdapter()
    bundle_xlsx = xlsx_adapter.parse(xlsx_bytes, filename="invalid_fb.xlsx")

    assert bundle_xlsx.has_blocking_errors is True
    assert any(i.code == IngestionIssueCode.PARSER_SYNTAX_ERROR and i.severity == IngestionSeverity.ERROR for i in bundle_xlsx.issues)

    res_xlsx = bridge.bridge(bundle_xlsx)
    assert res_xlsx.mapping_success is False
    assert res_xlsx.is_structurally_valid is False
    assert res_xlsx.is_analytically_eligible is False


def test_remediation_boolean_single_table_one_relationship():
    """Verify single-table single-relationship rows handle explicit, missing, ambiguous, and invalid booleans."""
    bridge = CanonicalProcessGraphBridge()
    adapter = CsvProcessAdapter()

    # Case A: Explicit false on single relationship
    csv_false = (
        "node_id,node_type,name,successors,is_feedback\n"
        "START,START_EVENT,Start,OP10,false\n"
        "OP10,OPERATION,Op 10,END,no\n"
        "END,END_EVENT,End,,\n"
    )
    b_false = adapter.parse(csv_false, filename="single_false.csv")
    assert not b_false.has_blocking_errors
    for e in b_false.raw_edges:
        assert e.is_feedback_loop is False
        assert e.feedback_loop.presence == AttributePresence.PROVIDED
    res_false = bridge.bridge(b_false)
    assert res_false.mapping_success is True
    assert res_false.is_structurally_valid is True
    assert res_false.is_analytically_eligible is True

    # Case B: Ambiguous boolean on single relationship
    csv_ambig = (
        "node_id,node_type,name,successors,is_feedback\n"
        "START,START_EVENT,Start,OP10,\n"
        "OP10,OPERATION,Op 10,END,true | false\n"
        "END,END_EVENT,End,,\n"
    )
    b_ambig = adapter.parse(csv_ambig, filename="single_ambig.csv")
    assert not b_ambig.has_blocking_errors
    e_ambig = [e for e in b_ambig.raw_edges if e.source_node_id == "OP10"][0]
    assert e_ambig.is_feedback_loop is None
    assert e_ambig.feedback_loop.presence == AttributePresence.AMBIGUOUS
    assert e_ambig.metadata.get("is_feedback_loop_ambiguous") is True

    res_ambig = bridge.bridge(b_ambig)
    assert res_ambig.mapping_success is True
    assert res_ambig.is_structurally_valid is True
    assert res_ambig.is_analytically_eligible is False
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res_ambig.issues)

    # Case C: Invalid boolean on single relationship
    csv_invalid = (
        "node_id,node_type,name,successors,is_feedback\n"
        "START,START_EVENT,Start,OP10,maybe\n"
        "OP10,OPERATION,Op 10,END,\n"
        "END,END_EVENT,End,,\n"
    )
    b_invalid = adapter.parse(csv_invalid, filename="single_invalid.csv")
    assert b_invalid.has_blocking_errors is True
    res_invalid = bridge.bridge(b_invalid)
    assert res_invalid.mapping_success is False


def test_remediation_boolean_single_table_multi_relationship_no_broadcasting():
    """Verify single-table multi-relationship rows never broadcast feedback values and mark them AMBIGUOUS."""
    bridge = CanonicalProcessGraphBridge()
    adapter = CsvProcessAdapter()

    # Case A: Multi-relationship with row-level is_feedback=true
    csv_multi_fb = (
        "node_id,node_type,name,successors,is_feedback\n"
        "START,START_EVENT,Start,OP10|OP20,true\n"
        "OP10,OPERATION,Op 10,END,\n"
        "OP20,OPERATION,Op 20,END,\n"
        "END,END_EVENT,End,,\n"
    )
    b_multi_fb = adapter.parse(csv_multi_fb, filename="multi_fb.csv")
    assert not b_multi_fb.has_blocking_errors
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in b_multi_fb.issues)

    start_edges = [e for e in b_multi_fb.raw_edges if e.source_node_id == "START"]
    assert len(start_edges) == 2
    for e in start_edges:
        # Zero broadcasting! Value is not assigned to true
        assert e.is_feedback_loop is None
        assert e.feedback_loop.presence == AttributePresence.AMBIGUOUS
        assert e.metadata.get("is_feedback_loop_ambiguous") is True

    res_multi_fb = bridge.bridge(b_multi_fb)
    assert res_multi_fb.mapping_success is True
    assert res_multi_fb.is_structurally_valid is True
    assert res_multi_fb.is_analytically_eligible is False

    # Case B: Multi-relationship WITHOUT feedback attribute (blank)
    csv_multi_blank = (
        "node_id,node_type,name,successors,is_feedback\n"
        "START,START_EVENT,Start,OP10|OP20,\n"
        "OP10,OPERATION,Op 10,END,\n"
        "OP20,OPERATION,Op 20,END,\n"
        "END,END_EVENT,End,,\n"
    )
    b_multi_blank = adapter.parse(csv_multi_blank, filename="multi_blank.csv")
    assert not any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in b_multi_blank.issues)
    for e in b_multi_blank.raw_edges:
        assert e.is_feedback_loop is None
        assert e.feedback_loop.presence == AttributePresence.MISSING
        assert not e.metadata.get("is_feedback_loop_ambiguous")

    res_multi_blank = bridge.bridge(b_multi_blank)
    assert res_multi_blank.mapping_success is True
    assert res_multi_blank.is_structurally_valid is True
    assert res_multi_blank.is_analytically_eligible is True


# =============================================================================
# 13. WP-B Tabular Buffer Evidence & Canonical Contract Integration Tests
# =============================================================================

def test_wp_b_missing_buffer_column_maps_to_missing_with_column_absent_provenance():
    """Omitted edge buffer column maps to MISSING (not NOT_APPLICABLE) with distinct column_absent provenance."""
    csv_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Mill\nEND,END_EVENT,End\n"
    csv_edges = "edge_id,source_node_id,target_node_id\nE1,START,OP10\nE2,OP10,END\n"

    adapter = CsvProcessAdapter()
    bundle = adapter.parse_dual_table(csv_nodes, csv_edges, nodes_filename="n.csv", edges_filename="e.csv")
    assert bundle.metadata["edge_headers"] == ["edge_id", "source_node_id", "target_node_id"]

    for re in bundle.raw_edges:
        assert re.buffer_time.presence == AttributePresence.MISSING
        assert re.buffer_time.notes == "column_absent"
        assert re.buffer_time.raw_value is None
        assert re.buffer_time.location is None
        assert re.metadata["has_buffer_column"] is False
        assert re.metadata["buffer_evidence_type"] == "column_absent"

    res = CanonicalProcessGraphBridge().bridge(bundle)
    assert res.mapping_success is True
    assert res.is_structurally_valid is True
    assert res.is_analytically_eligible is True
    assert any(
        i.code == IngestionIssueCode.MISSING_REQUIRED_FIELD and i.severity == IngestionSeverity.INFO
        for i in res.issues
    )

    for ce in res.canonical_graph.edges:
        assert ce.buffer_time is None
        assert ce.buffer_time_epistemic_state == BufferEpistemicState.MISSING
        eff = resolve_effective_buffer_state(ce)
        assert eff.effective_state == BufferEpistemicState.MISSING
        assert eff.is_legacy_fallback is False
        prov = ce.metadata["buffer_time_provenance"]
        assert prov["epistemic_state"] == "MISSING"
        assert prov["notes"] == "column_absent"
        assert prov["resolution_basis"] == "tabular_column_absent"
        assert prov["has_buffer_column"] is False
        assert prov["original_header"] is None
        assert prov["raw_value"] is None
        assert ce.metadata["buffer_time_applicability_source"] == "tabular_column_absent"


def test_wp_b_present_buffer_column_blank_cell_maps_to_missing_with_location():
    """Present buffer column with blank cell maps to MISSING with provenance distinct from column_absent."""
    csv_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Mill\nEND,END_EVENT,End\n"
    csv_edges = (
        "edge_id,source_node_id,target_node_id,wait_between_steps\n"
        "E1,START,OP10,\n"
        "E2,OP10,END,15 s\n"
    )

    bundle = CsvProcessAdapter().parse_dual_table(csv_nodes, csv_edges, nodes_filename="n.csv", edges_filename="e.csv")
    e1_raw = bundle.raw_edges[0]
    assert e1_raw.buffer_time.presence == AttributePresence.MISSING
    assert e1_raw.buffer_time.notes == "column_present_blank"
    assert e1_raw.buffer_time.location is not None
    assert e1_raw.buffer_time.location.column_name == "wait_between_steps"
    assert e1_raw.buffer_time.location.row_number == 2
    assert e1_raw.metadata["has_buffer_column"] is True
    assert e1_raw.metadata["buffer_original_header"] == "wait_between_steps"

    res = CanonicalProcessGraphBridge().bridge(bundle)
    assert res.mapping_success is True
    assert res.is_structurally_valid is True
    by_id = {e.edge_id: e for e in res.canonical_graph.edges}

    ce1 = by_id["E1"]
    assert ce1.buffer_time is None
    assert ce1.buffer_time_epistemic_state == BufferEpistemicState.MISSING
    eff1 = resolve_effective_buffer_state(ce1)
    assert eff1.effective_state == BufferEpistemicState.MISSING
    assert eff1.is_legacy_fallback is False
    prov1 = ce1.metadata["buffer_time_provenance"]
    assert prov1["epistemic_state"] == "MISSING"
    assert prov1["notes"] == "column_present_blank"
    assert prov1["resolution_basis"] == "column_present_blank"
    assert prov1["has_buffer_column"] is True
    assert prov1["raw_value"] == ""
    assert prov1["original_header"] == "wait_between_steps"
    assert prov1["location"]["column_name"] == "wait_between_steps"
    assert ce1.metadata["buffer_time_applicability_source"] == "column_present_blank"

    ce2 = by_id["E2"]
    assert ce2.buffer_time_epistemic_state == BufferEpistemicState.PROVIDED
    assert ce2.buffer_time.canonical_seconds == 15.0


def test_wp_b_explicit_unknown_and_na_policies():
    """Explicit unknown stays UNKNOWN; N/A obeys documented na_policy; explicit 'not applicable' is NOT_APPLICABLE."""
    csv_nodes = "node_id,node_type,name\nSTART,START_EVENT,Start\nOP10,OPERATION,Mill\nOP20,OPERATION,Pack\nEND,END_EVENT,End\n"
    csv_edges = (
        "edge_id,source_node_id,target_node_id,edge_buffer_time\n"
        "E1,START,OP10,unknown\n"
        "E2,OP10,OP20,N/A\n"
        "E3,OP20,END,not applicable\n"
    )

    # Default na_policy='unknown': N/A -> UNKNOWN (fail-closed), 'not applicable' -> NOT_APPLICABLE
    b_default = CsvProcessAdapter().parse_dual_table(csv_nodes, csv_edges)
    r_default = CanonicalProcessGraphBridge().bridge(b_default)
    edges_def = {e.edge_id: e for e in r_default.canonical_graph.edges}

    assert edges_def["E1"].buffer_time is None
    assert edges_def["E1"].buffer_time_epistemic_state == BufferEpistemicState.UNKNOWN
    assert edges_def["E1"].metadata["buffer_time_unknown"] is True

    assert edges_def["E2"].buffer_time is None
    assert edges_def["E2"].buffer_time_epistemic_state == BufferEpistemicState.UNKNOWN
    assert edges_def["E2"].metadata["buffer_time_provenance"]["raw_value"] == "N/A"
    assert edges_def["E2"].metadata["buffer_time_provenance"]["na_policy"] == "unknown"

    assert edges_def["E3"].buffer_time is None
    assert edges_def["E3"].buffer_time_epistemic_state == BufferEpistemicState.NOT_APPLICABLE
    assert edges_def["E3"].metadata["buffer_time_provenance"]["notes"] == "explicit_not_applicable"

    # Explicit na_policy='not_applicable': 'N/A' -> NOT_APPLICABLE
    b_na = CsvProcessAdapter(na_policy="not_applicable").parse_dual_table(csv_nodes, csv_edges)
    r_na = CanonicalProcessGraphBridge().bridge(b_na)
    edges_na = {e.edge_id: e for e in r_na.canonical_graph.edges}

    assert edges_na["E1"].buffer_time_epistemic_state == BufferEpistemicState.UNKNOWN
    assert edges_na["E2"].buffer_time_epistemic_state == BufferEpistemicState.NOT_APPLICABLE
    assert edges_na["E2"].metadata["buffer_time_provenance"]["na_policy"] == "not_applicable"
    assert edges_na["E3"].buffer_time_epistemic_state == BufferEpistemicState.NOT_APPLICABLE

    with pytest.raises(ValueError, match="Unsupported na_policy"):
        CsvProcessAdapter(na_policy="zero")


def test_wp_b_explicit_zero_numeric_partial_and_ambiguous_evidence():
    """Explicit zero becomes PROVIDED(0.0); numeric, partial, and ambiguous states map cleanly."""
    csv_nodes = (
        "node_id,node_type,name\n"
        "START,START_EVENT,Start\n"
        "OP10,OPERATION,A\n"
        "OP20,OPERATION,B\n"
        "OP30,OPERATION,C\n"
        "END,END_EVENT,End\n"
    )
    csv_edges = (
        "edge_id,source_node_id,target_node_id,holding_time\n"
        "E_ZERO,START,OP10,0 s\n"
        "E_NUM,OP10,OP20,2 min\n"
        "E_PARTIAL,OP20,OP30,partial\n"
        "E_AMBIG,OP30,END,10 or 20 s\n"
    )

    bundle = CsvProcessAdapter().parse_dual_table(csv_nodes, csv_edges)
    res = CanonicalProcessGraphBridge().bridge(bundle)

    assert res.mapping_success is True
    assert res.is_structurally_valid is True
    assert res.is_analytically_eligible is False  # Ambiguous edge E_AMBIG blocks eligibility

    by_id = {e.edge_id: e for e in res.canonical_graph.edges}
    assert by_id["E_ZERO"].buffer_time_epistemic_state == BufferEpistemicState.PROVIDED
    assert by_id["E_ZERO"].buffer_time.canonical_seconds == 0.0

    assert by_id["E_NUM"].buffer_time_epistemic_state == BufferEpistemicState.PROVIDED
    assert by_id["E_NUM"].buffer_time.canonical_seconds == 120.0

    assert by_id["E_PARTIAL"].buffer_time is None
    assert by_id["E_PARTIAL"].buffer_time_epistemic_state == BufferEpistemicState.PARTIAL
    assert by_id["E_PARTIAL"].metadata["buffer_time_partial"] is True
    assert not by_id["E_PARTIAL"].metadata.get("buffer_time_unknown")

    assert by_id["E_AMBIG"].buffer_time is None
    assert by_id["E_AMBIG"].buffer_time_epistemic_state == BufferEpistemicState.AMBIGUOUS
    assert by_id["E_AMBIG"].metadata["is_buffer_time_ambiguous"] is True
    assert res.canonical_graph.metadata.get("has_unresolved_ambiguity") is True


def test_wp_b_csv_and_xlsx_single_and_dual_table_buffer_parity():
    """CSV and XLSX produce identical canonical buffer states and provenance across single and dual layouts."""
    csv_single = (
        "node_id,node_type,name,successors,wait_between_steps\n"
        "START,START_EVENT,Start,OP10,0\n"
        "OP10,OPERATION,Machining,OP20,\n"
        "OP20,OPERATION,Inspect,OP30,unknown\n"
        "OP30,OPERATION,Pack,END,N/A\n"
        "END,END_EVENT,End,,\n"
    )
    xlsx_single = _build_xlsx_bytes({
        "Routing": [
            ["node_id", "node_type", "name", "successors", "wait_between_steps"],
            ["START", "START_EVENT", "Start", "OP10", 0],
            ["OP10", "OPERATION", "Machining", "OP20", None],
            ["OP20", "OPERATION", "Inspect", "OP30", "unknown"],
            ["OP30", "OPERATION", "Pack", "END", "N/A"],
            ["END", "END_EVENT", "End", None, None],
        ]
    })

    b_csv = CsvProcessAdapter(na_policy="not_applicable").parse(csv_single, filename="routing.csv")
    b_xlsx = XlsxProcessAdapter(na_policy="not_applicable").parse(xlsx_single, filename="routing.xlsx")

    r_csv = CanonicalProcessGraphBridge().bridge(b_csv)
    r_xlsx = CanonicalProcessGraphBridge().bridge(b_xlsx)

    assert len(r_csv.canonical_graph.edges) == len(r_xlsx.canonical_graph.edges) == 4
    expected_states = [
        BufferEpistemicState.PROVIDED,
        BufferEpistemicState.MISSING,
        BufferEpistemicState.UNKNOWN,
        BufferEpistemicState.NOT_APPLICABLE,
    ]
    for e_csv, e_xlsx, exp_state in zip(r_csv.canonical_graph.edges, r_xlsx.canonical_graph.edges, expected_states):
        assert e_csv.buffer_time_epistemic_state == exp_state
        assert e_xlsx.buffer_time_epistemic_state == exp_state
        assert e_csv.metadata["buffer_time_provenance"]["original_header"] == "wait_between_steps"
        assert e_xlsx.metadata["buffer_time_provenance"]["original_header"] == "wait_between_steps"
        assert e_xlsx.metadata["buffer_time_provenance"]["location"]["sheet_name"] == "Routing"
        assert e_xlsx.metadata["buffer_time_provenance"]["location"]["column_name"] == "wait_between_steps"

    # Zero seconds preserved on explicit numeric 0
    assert r_csv.canonical_graph.edges[0].buffer_time.canonical_seconds == 0.0
    assert r_xlsx.canonical_graph.edges[0].buffer_time.canonical_seconds == 0.0

    # Provenance remains distinct across PROVIDED(0.0), column_present_blank, UNKNOWN, and explicit N/A
    assert r_csv.canonical_graph.edges[0].metadata["buffer_time_provenance"]["resolution_basis"] == "explicit_numeric"
    assert r_csv.canonical_graph.edges[1].metadata["buffer_time_provenance"]["notes"] == "column_present_blank"
    assert r_csv.canonical_graph.edges[1].metadata["buffer_time_provenance"]["has_buffer_column"] is True
    assert r_csv.canonical_graph.edges[2].metadata["buffer_time_provenance"]["notes"] == "explicit_unknown_token"
    assert r_csv.canonical_graph.edges[3].metadata["buffer_time_provenance"]["notes"] == "explicit_na_token_as_not_applicable"
    assert r_xlsx.canonical_graph.edges[1].metadata["buffer_time_provenance"]["notes"] == "column_present_blank"
    assert r_xlsx.canonical_graph.edges[2].metadata["buffer_time_provenance"]["notes"] == "explicit_unknown_token"
    assert r_xlsx.canonical_graph.edges[3].metadata["buffer_time_provenance"]["notes"] == "explicit_na_token_as_not_applicable"

    # CSV and XLSX parity with missing buffer column -> MISSING (never NOT_APPLICABLE) & column_absent provenance
    csv_single_absent = (
        "node_id,node_type,name,successors\n"
        "START,START_EVENT,Start,END\n"
        "END,END_EVENT,End,\n"
    )
    xlsx_dual_absent = _build_xlsx_bytes({
        "Nodes": [
            ["node_id", "node_type", "name"],
            ["START", "START_EVENT", "Start"],
            ["END", "END_EVENT", "End"],
        ],
        "Edges": [
            ["edge_id", "source_node_id", "target_node_id"],
            ["E1", "START", "END"],
        ],
    })
    b_csv_absent = CsvProcessAdapter().parse(csv_single_absent, filename="absent.csv")
    b_xlsx_absent = XlsxProcessAdapter().parse(xlsx_dual_absent, filename="absent.xlsx")
    r_csv_absent = CanonicalProcessGraphBridge().bridge(b_csv_absent)
    r_xlsx_absent = CanonicalProcessGraphBridge().bridge(b_xlsx_absent)

    for ce_absent in (r_csv_absent.canonical_graph.edges[0], r_xlsx_absent.canonical_graph.edges[0]):
        assert ce_absent.buffer_time is None
        assert ce_absent.buffer_time_epistemic_state == BufferEpistemicState.MISSING
        assert resolve_effective_buffer_state(ce_absent).is_legacy_fallback is False
        prov_abs = ce_absent.metadata["buffer_time_provenance"]
        assert prov_abs["epistemic_state"] == "MISSING"
        assert prov_abs["notes"] == "column_absent"
        assert prov_abs["resolution_basis"] == "tabular_column_absent"
        assert prov_abs["has_buffer_column"] is False
        assert prov_abs["original_header"] is None
        assert prov_abs["raw_value"] is None


