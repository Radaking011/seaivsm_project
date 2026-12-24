"""Tests for WP-D Phase 1: Secure BPMN 2.0 XML Parser Foundation.

Covers all security controls, namespace variants, process discovery/selection,
diagnostic differentiation, provenance preservation, and ProcessGraph isolation.
"""

import hashlib
import io
import zipfile

import pytest

from src.specification.enums import ContainerFormat, InputRepresentation
from src.specification.ingestion import (
    BPMN_20_MODEL_NAMESPACE,
    MAX_BPMN_ATTRIBUTE_LENGTH,
    MAX_BPMN_ATTRIBUTES_PER_ELEMENT,
    MAX_BPMN_ELEMENT_COUNT,
    MAX_BPMN_NESTING_DEPTH,
    MAX_BPMN_PAYLOAD_BYTES,
    MAX_BPMN_TEXT_CHARS,
    BpmnDiscoveredProcess,
    BpmnDocumentParseResult,
    BpmnFailureCategory,
    BpmnParserError,
    BpmnProcessSelectionError,
    BpmnResourceLimitError,
    BpmnSecurityError,
    BpmnXmlParser,
    FormatDetector,
    IngestionIssueCode,
    IngestionSeverity,
)
from src.specification.process_models import ProcessGraph


def test_bpmn_valid_default_namespace_and_single_process_auto_selection():
    """1 & 11: Default BPMN 2.0 namespace XML parses and auto-selects single unique process."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}" id="Defs_1" name="Main Definitions">'
        '  <process id="Proc_Main" name="Order Assembly" isExecutable="true" processType="Private">'
        '    <startEvent id="Start_1"/>'
        '    <task id="Task_1" name="Cut"/>'
        '    <endEvent id="End_1"/>'
        '  </process>'
        '</definitions>'
    )
    parser = BpmnXmlParser()
    res = parser.parse(xml, filename="order_assembly.bpmn")

    assert isinstance(res, BpmnDocumentParseResult)
    assert res.xml_valid is True
    assert res.bpmn_root_valid is True
    assert not res.has_blocking_errors
    assert res.is_usable_for_mapping is True

    assert res.source_file_name == "order_assembly.bpmn"
    assert res.container_format == ContainerFormat.BPMN_XML
    assert res.input_representation == InputRepresentation.VECTOR_DIAGRAM
    assert res.root_element_type == "definitions"
    assert res.root_namespace_uri == BPMN_20_MODEL_NAMESPACE
    assert res.definitions_id == "Defs_1"
    assert res.definitions_name == "Main Definitions"
    assert res.namespace_declarations.get("") == BPMN_20_MODEL_NAMESPACE

    assert len(res.processes) == 1
    assert res.selected_process_id == "Proc_Main"
    assert res.selection_basis == "single_process_auto"
    assert res.selected_process is not None
    assert res.selected_process.name == "Order Assembly"
    assert res.selected_process.is_executable == "true"
    assert res.selected_process.process_type == "Private"
    assert res.selected_process.child_element_count == 3


def test_bpmn_valid_standard_and_alternate_namespace_prefixes():
    """2 & 3: Supports bpmn:, bpmn2:, and arbitrary custom namespace prefixes."""
    for prefix in ("bpmn", "bpmn2", "custom_alias"):
        xml = (
            f'<{prefix}:definitions xmlns:{prefix}="{BPMN_20_MODEL_NAMESPACE}" id="D_{prefix}">'
            f'  <{prefix}:process id="P_{prefix}" name="Prefixed Process" isExecutable="false">'
            f'    <{prefix}:startEvent id="S1"/>'
            f'  </{prefix}:process>'
            f'</{prefix}:definitions>'
        )
        res = BpmnXmlParser().parse(xml, filename=f"{prefix}.bpmn")
        assert res.xml_valid is True
        assert res.bpmn_root_valid is True
        assert res.is_usable_for_mapping is True
        assert res.namespace_declarations.get(prefix) == BPMN_20_MODEL_NAMESPACE
        assert res.selected_process_id == f"P_{prefix}"
        assert res.selected_process is not None
        assert res.selected_process.namespace_uri == BPMN_20_MODEL_NAMESPACE
        assert res.selected_process.element_type == "process"


def test_bpmn_invalid_xml_syntax_and_empty_payload():
    """4: Rejects malformed XML and empty payloads cleanly without exposing raw XML text."""
    parser = BpmnXmlParser()

    bad_xml = f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="SECRET_RAW_XML_TOKEN"></definitions>'
    res_bad = parser.parse(bad_xml, filename="broken.bpmn")
    assert res_bad.xml_valid is False
    assert res_bad.bpmn_root_valid is False
    assert res_bad.has_blocking_errors is True
    assert BpmnFailureCategory.INVALID_XML in res_bad.failure_categories
    assert res_bad.issues[0].code == IngestionIssueCode.PARSER_SYNTAX_ERROR
    assert res_bad.issues[0].severity == IngestionSeverity.BLOCKING
    assert "SECRET_RAW_XML_TOKEN" not in res_bad.issues[0].message

    res_empty = parser.parse(b"   \n\t ", filename="empty.bpmn")
    assert res_empty.xml_valid is False
    assert res_empty.has_blocking_errors is True
    assert BpmnFailureCategory.EMPTY_PAYLOAD in res_empty.failure_categories
    assert res_empty.issues[0].code == IngestionIssueCode.PAYLOAD_EMPTY


def test_bpmn_non_bpmn_xml_root_and_zip_package_rejected():
    """5: Rejects non-BPMN XML roots, missing BPMN namespaces, wrong root tag, and ZIP archives."""
    parser = BpmnXmlParser()

    # Wrong root HTML
    res_html = parser.parse("<html><body><p>Hello</p></body></html>", filename="page.xml")
    assert res_html.xml_valid is True
    assert res_html.bpmn_root_valid is False
    assert BpmnFailureCategory.UNSUPPORTED_DOCUMENT_ROOT in res_html.failure_categories
    assert res_html.issues[0].code == IngestionIssueCode.UNSUPPORTED_FORMAT
    assert res_html.issues[0].severity == IngestionSeverity.BLOCKING

    # Wrong namespace on <definitions>
    res_wrong_ns = parser.parse('<definitions xmlns="http://example.com/other"><process id="P1"/></definitions>')
    assert res_wrong_ns.bpmn_root_valid is False
    assert BpmnFailureCategory.UNSUPPORTED_DOCUMENT_ROOT in res_wrong_ns.failure_categories

    # BPMN <process> at root instead of <definitions>
    res_proc_root = parser.parse(f'<bpmn:process xmlns:bpmn="{BPMN_20_MODEL_NAMESPACE}" id="P1"/>')
    assert res_proc_root.bpmn_root_valid is False
    assert BpmnFailureCategory.UNSUPPORTED_DOCUMENT_ROOT in res_proc_root.failure_categories

    # ZIP package rejection
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("diagram.bpmn", f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"/>')
    res_zip = parser.parse(buf.getvalue(), filename="bundle.zip")
    assert res_zip.xml_valid is False
    assert res_zip.has_blocking_errors is True
    assert BpmnFailureCategory.UNSUPPORTED_PACKAGE_FORMAT in res_zip.failure_categories
    assert res_zip.issues[0].code == IngestionIssueCode.UNSUPPORTED_FORMAT


def test_bpmn_dtd_entity_xxe_security_rejection():
    """6: Rejects DTD, Billion Laughs entity expansion, XXE external refs across UTF-8 & UTF-16."""
    parser = BpmnXmlParser()

    billion_laughs = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE lolz ['
        '  <!ENTITY lol "lol">'
        '  <!ENTITY lol2 "&lol;&lol;&lol;">'
        ']>'
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1" name="&lol2;"/></definitions>'
    )
    res_bl = parser.parse(billion_laughs, filename="laughs.bpmn")
    assert res_bl.xml_valid is False
    assert res_bl.has_blocking_errors is True
    assert BpmnFailureCategory.XML_SECURITY_VIOLATION in res_bl.failure_categories
    assert res_bl.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION
    assert res_bl.issues[0].severity == IngestionSeverity.BLOCKING

    xxe_payload = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE foo [ <!ELEMENT foo ANY ><!ENTITY xxe SYSTEM "file:///etc/passwd" >]>'
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1" name="&xxe;"/></definitions>'
    )
    res_xxe = parser.parse(xxe_payload, filename="xxe.bpmn")
    assert BpmnFailureCategory.XML_SECURITY_VIOLATION in res_xxe.failure_categories
    assert res_xxe.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION

    # UTF-16 encoded DTD attack
    utf16_dtd = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE defs [<!ENTITY e "val">]>'
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1"/></definitions>'
    ).encode("utf-16")
    res_u16 = parser.parse(utf16_dtd, filename="xxe_utf16.bpmn")
    assert BpmnFailureCategory.XML_SECURITY_VIOLATION in res_u16.failure_categories
    assert res_u16.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION

    with pytest.raises(BpmnSecurityError):
        parser.parse(xxe_payload, raise_on_error=True)


def test_bpmn_oversized_payload_rejected_pre_parse():
    """7: Rejects XML payloads exceeding 10 MB before XML parsing begins."""
    assert MAX_BPMN_PAYLOAD_BYTES == 10 * 1024 * 1024
    oversized = b"<malformed_unclosed_xml>" + (b" " * (MAX_BPMN_PAYLOAD_BYTES + 1 - len(b"<malformed_unclosed_xml>")))
    assert len(oversized) == MAX_BPMN_PAYLOAD_BYTES + 1

    res = BpmnXmlParser().parse(oversized, filename="huge.bpmn")
    assert res.xml_valid is False
    assert res.has_blocking_errors is True
    assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res.failure_categories
    assert res.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION
    assert res.issues[0].severity == IngestionSeverity.BLOCKING
    assert res.element_count == 0  # Rejected BEFORE parsing any elements


def test_bpmn_excessive_nesting_depth_rejected():
    """8: Enforces maximum XML nesting depth of 50."""
    assert MAX_BPMN_NESTING_DEPTH == 50
    parser = BpmnXmlParser()

    # Build 51 nested elements (1 definitions + 1 process + 49 subProcess = 51)
    opening = f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1">'
    closing = "</process></definitions>"
    deep_open = "".join(f'<subProcess id="SP_{i}">' for i in range(49))
    deep_close = "".join("</subProcess>" for _ in range(49))
    too_deep_xml = opening + deep_open + deep_close + closing

    res_fail = parser.parse(too_deep_xml, filename="deep.bpmn")
    assert res_fail.has_blocking_errors is True
    assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res_fail.failure_categories
    assert res_fail.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION
    assert "nesting depth" in res_fail.issues[0].message.lower()

    # Depth == 50 exactly succeeds
    ok_open = "".join(f'<subProcess id="SP_{i}">' for i in range(48))
    ok_close = "".join("</subProcess>" for _ in range(48))
    res_ok = parser.parse(opening + ok_open + ok_close + closing, filename="depth50.bpmn")
    assert res_ok.xml_valid is True
    assert res_ok.max_depth_observed == 50
    assert res_ok.is_usable_for_mapping is True


def test_bpmn_excessive_element_count_rejected():
    """9: Enforces maximum XML element count of 10,000."""
    assert MAX_BPMN_ELEMENT_COUNT == 10_000
    # 1 definitions + 1 process + 9,999 task = 10,001 elements
    tasks = "".join(f'<task id="T_{i}"/>' for i in range(9999))
    too_many_xml = f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1">{tasks}</process></definitions>'

    parser = BpmnXmlParser()
    res = parser.parse(too_many_xml, filename="many.bpmn")
    assert res.has_blocking_errors is True
    assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res.failure_categories
    assert res.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION
    assert "element count" in res.issues[0].message.lower()

    with pytest.raises(BpmnResourceLimitError):
        parser.parse(too_many_xml, raise_on_error=True)


def test_bpmn_attribute_count_and_length_limits_enforced():
    """10: Enforces attribute count (100) and attribute length (65,536) limits."""
    assert MAX_BPMN_ATTRIBUTES_PER_ELEMENT == 100
    assert MAX_BPMN_ATTRIBUTE_LENGTH == 65_536
    parser = BpmnXmlParser()

    # 101 attributes on <process>
    extra_attrs = " ".join(f'attr_{i}="v"' for i in range(100))
    too_many_attrs_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        f'<process id="P1" {extra_attrs}/>'
        '</definitions>'
    )
    res_count = parser.parse(too_many_attrs_xml, filename="many_attrs.bpmn")
    assert res_count.has_blocking_errors is True
    assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res_count.failure_categories
    assert "attribute count" in res_count.issues[0].message.lower()

    # Oversized attribute value (> 65,536 chars)
    long_val = "a" * (MAX_BPMN_ATTRIBUTE_LENGTH + 1)
    long_attr_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        f'<process id="P1" name="{long_val}"/>'
        '</definitions>'
    )
    res_len = parser.parse(long_attr_xml, filename="long_attr.bpmn")
    assert res_len.has_blocking_errors is True
    assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res_len.failure_categories
    assert "attribute length" in res_len.issues[0].message.lower()


def test_bpmn_multi_process_ambiguity_explicit_selection_and_unknown_id():
    """12, 13 & 14: Never silently picks first multi-process; supports explicit selection; rejects unknown ID."""
    multi_xml = (
        f'<bpmn:definitions xmlns:bpmn="{BPMN_20_MODEL_NAMESPACE}" id="D_Multi">'
        '  <bpmn:process id="Proc_A" name="Alpha" isExecutable="true"><bpmn:startEvent id="SA"/></bpmn:process>'
        '  <bpmn:process id="Proc_B" name="Beta" isExecutable="false"><bpmn:startEvent id="SB"/></bpmn:process>'
        '</bpmn:definitions>'
    )
    parser = BpmnXmlParser()

    # Ambiguous when no target_process_id supplied
    res_ambig = parser.parse(multi_xml, filename="multi.bpmn")
    assert res_ambig.xml_valid is True
    assert res_ambig.bpmn_root_valid is True
    assert len(res_ambig.processes) == 2
    assert res_ambig.selected_process is None
    assert res_ambig.selected_process_id is None
    assert res_ambig.is_usable_for_mapping is False
    assert BpmnFailureCategory.MULTIPLE_PROCESS_AMBIGUITY in res_ambig.failure_categories
    assert any(i.code == IngestionIssueCode.AMBIGUOUS_VALUE for i in res_ambig.issues)

    # Explicit selection of second process works deterministically
    res_sel = parser.parse(multi_xml, filename="multi.bpmn", target_process_id="Proc_B")
    assert res_sel.has_blocking_errors is False
    assert res_sel.is_usable_for_mapping is True
    assert res_sel.selected_process_id == "Proc_B"
    assert res_sel.selection_basis == "explicit_process_id"
    assert res_sel.selected_process is not None
    assert res_sel.selected_process.name == "Beta"
    assert res_sel.selected_process.is_executable == "false"

    # Unknown target_process_id rejected explicitly
    res_unk = parser.parse(multi_xml, filename="multi.bpmn", target_process_id="NonExistent")
    assert res_unk.has_blocking_errors is True
    assert res_unk.selected_process is None
    assert res_unk.is_usable_for_mapping is False
    assert BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND in res_unk.failure_categories
    assert any(i.code == IngestionIssueCode.VALIDATION_FAILURE and i.entity_id == "NonExistent" for i in res_unk.issues)

    with pytest.raises(BpmnProcessSelectionError):
        parser.parse(multi_xml, target_process_id="NonExistent", raise_on_error=True)


def test_bpmn_missing_and_duplicate_process_ids_detected():
    """15 & 16: Detects missing process IDs, duplicate process IDs, and colliding element IDs."""
    parser = BpmnXmlParser()

    # Missing ID & blank ID
    missing_id_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        '  <process name="Missing Id Process"/>'
        '</definitions>'
    )
    res_miss = parser.parse(missing_id_xml, filename="missing_id.bpmn")
    assert res_miss.has_blocking_errors is True
    assert res_miss.selected_process is None
    assert BpmnFailureCategory.MISSING_PROCESS_ID in res_miss.failure_categories
    assert any(i.code == IngestionIssueCode.MISSING_REQUIRED_FIELD for i in res_miss.issues)

    # Duplicate process IDs across two <process> elements
    dup_proc_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        '  <process id="Same_Proc" name="First"/>'
        '  <process id="Same_Proc" name="Second"/>'
        '</definitions>'
    )
    res_dup = parser.parse(dup_proc_xml, filename="dup.bpmn", target_process_id="Same_Proc")
    assert res_dup.has_blocking_errors is True
    assert res_dup.selected_process is None
    assert BpmnFailureCategory.DUPLICATE_PROCESS_ID in res_dup.failure_categories
    assert any(i.code == IngestionIssueCode.DUPLICATE_NODE_ID and i.entity_id == "Same_Proc" for i in res_dup.issues)

    # Non-process element colliding with process ID
    collision_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        '  <collaboration id="Shared_ID"/>'
        '  <process id="Shared_ID" name="Colliding Process"/>'
        '</definitions>'
    )
    res_col = parser.parse(collision_xml, filename="collision.bpmn")
    assert res_col.has_blocking_errors is True
    assert res_col.selected_process is None
    assert BpmnFailureCategory.DUPLICATE_PROCESS_ID in res_col.failure_categories
    assert any(i.code == IngestionIssueCode.DUPLICATE_NODE_ID and i.entity_id == "Shared_ID" for i in res_col.issues)


def test_bpmn_deterministic_sha256_provenance_and_empty_definitions():
    """17, 18 & 19: Deterministic SHA-256, source provenance without fake lines/spans, and empty definitions."""
    xml_str = (
        f'<acme:definitions xmlns:acme="{BPMN_20_MODEL_NAMESPACE}" xmlns:custom="http://example.com/ext" '
        'id="Defs_Prov" name="Plant Model">'
        '  <acme:process id="P_Prov" name="Stamping" isExecutable="true" custom:line="A1">'
        '    <acme:task id="T1"/>'
        '  </acme:process>'
        '</acme:definitions>'
    )
    xml_bytes = xml_str.encode("utf-8")
    expected_sha = hashlib.sha256(xml_bytes).hexdigest()

    parser = BpmnXmlParser()
    res_str = parser.parse(xml_str, filename="plant.bpmn")
    res_bytes = parser.parse(xml_bytes, filename="plant.bpmn")
    res_no_name = parser.parse(xml_bytes)

    assert res_str.file_sha256 == expected_sha
    assert res_bytes.file_sha256 == expected_sha
    assert res_no_name.source_file_name is None

    proc = res_str.selected_process
    assert isinstance(proc, BpmnDiscoveredProcess)
    assert proc.process_id == "P_Prov"
    assert proc.name == "Stamping"
    assert proc.element_type == "process"
    assert proc.namespace_uri == BPMN_20_MODEL_NAMESPACE
    assert proc.attributes.get("{http://example.com/ext}line") == "A1"
    assert proc.location is not None
    assert proc.location.source_file_name == "plant.bpmn"
    assert proc.location.source_format == ContainerFormat.BPMN_XML
    assert proc.location.element_id == "P_Prov"
    assert proc.location.source_sha256 == expected_sha
    # Never fabricate XML line/column/span when parser does not capture them
    assert proc.location.line_number is None
    assert proc.location.character_span is None

    # 19. Empty but syntactically valid BPMN definitions (0 <process> elements)
    empty_defs_xml = f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}" id="D_Empty"/>'
    res_empty_defs = parser.parse(empty_defs_xml, filename="empty_defs.bpmn")
    assert res_empty_defs.xml_valid is True
    assert res_empty_defs.bpmn_root_valid is True
    assert not res_empty_defs.has_blocking_errors
    assert res_empty_defs.processes == []
    assert res_empty_defs.selected_process is None
    assert res_empty_defs.is_usable_for_mapping is False
    assert any(i.code == IngestionIssueCode.EMPTY_GRAPH and i.severity == IngestionSeverity.INFO for i in res_empty_defs.issues)


def test_bpmn_parser_never_constructs_canonical_process_graph_and_detector_isolated():
    """20: Parser-only execution keeps raw BPMN discovery strictly decoupled from ProcessGraph & FormatDetector."""
    xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        '  <process id="P1" name="Machining">'
        '    <startEvent id="S1"/>'
        '    <task id="T1" name="Mill"/>'
        '    <sequenceFlow id="F1" sourceRef="S1" targetRef="T1"/>'
        '    <endEvent id="E1"/>'
        '  </process>'
        '</definitions>'
    )
    res = BpmnXmlParser().parse(xml, filename="machining.bpmn")
    assert not isinstance(res, ProcessGraph)
    assert res.selected_process is not None
    assert not hasattr(res, "canonical_graph")
    assert not hasattr(res, "raw_nodes")
    assert not hasattr(res, "raw_edges")

    # Verify full adapter registration remains strictly disabled in WP-D Phase 1
    det = FormatDetector.detect(xml, filename="machining.bpmn")
    assert det.container_format == ContainerFormat.BPMN_XML
    assert det.implementation_available is False


def test_bpmn_text_quota_accounts_element_sibling_and_nested_tail_text():
    """CP4.3.4.2: Counts element text, inter-sibling text, nested element text, and trailing tail text."""
    assert MAX_BPMN_TEXT_CHARS == 10 * 1024 * 1024

    # Character data breakdown:
    # - <task id="T1">12345</task>              -> 5 chars (element text)
    # - <task id="T2"/>67890<task id="T3"/>     -> 5 chars (text between sibling elements)
    # - <subProcess id="SP1"><task id="T4">AB</task>CDEFG</subProcess> -> 2 (deeply nested) + 5 (trailing nested tail) = 7 chars
    # Total inside-element/sibling/tail char count = 5 + 5 + 2 + 5 = 17 chars.
    within_limit_xml = (
        f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}">'
        '<process id="P_Text" name="Text Quota Test">'
        '<task id="T1">12345</task>'
        '<task id="T2"/>67890<task id="T3"/>'
        '<subProcess id="SP1"><task id="T4">AB</task>CDEFG</subProcess>'
        '</process>'
        '</definitions>'
    )

    # Exact limit == 17 passes
    parser_exact = BpmnXmlParser(max_text_chars=17)
    res_ok = parser_exact.parse(within_limit_xml, filename="text_ok.bpmn")
    assert res_ok.xml_valid is True
    assert res_ok.bpmn_root_valid is True
    assert not res_ok.has_blocking_errors
    assert res_ok.is_usable_for_mapping is True
    assert res_ok.selected_process_id == "P_Text"

    # Exceeding limit by 1 character in element text, sibling gap, and nested trailing tail
    for extra_label, xml_payload in [
        (
            "element_text",
            f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1"><task id="T1">123456</task>'
            '<task id="T2"/>67890<task id="T3"/>'
            '<subProcess id="SP1"><task id="T4">AB</task>CDEFG</subProcess></process></definitions>',
        ),
        (
            "between_siblings",
            f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1"><task id="T1">12345</task>'
            '<task id="T2"/>67890X<task id="T3"/>'
            '<subProcess id="SP1"><task id="T4">AB</task>CDEFG</subProcess></process></definitions>',
        ),
        (
            "nested_trailing_tail",
            f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1"><task id="T1">12345</task>'
            '<task id="T2"/>67890<task id="T3"/>'
            '<subProcess id="SP1"><task id="T4">AB</task>CDEFGX</subProcess></process></definitions>',
        ),
        (
            "tail_after_process",
            f'<definitions xmlns="{BPMN_20_MODEL_NAMESPACE}"><process id="P1"><task id="T1">12345</task>'
            '<task id="T2"/>67890<task id="T3"/>'
            '<subProcess id="SP1"><task id="T4">AB</task>CDEFG</subProcess></process>X</definitions>',
        ),
    ]:
        res_fail = parser_exact.parse(xml_payload, filename=f"{extra_label}.bpmn")
        assert res_fail.has_blocking_errors is True, f"Expected quota failure for {extra_label}"
        assert res_fail.xml_valid is False
        assert res_fail.is_usable_for_mapping is False
        assert BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED in res_fail.failure_categories
        assert res_fail.issues[0].code == IngestionIssueCode.SECURITY_VIOLATION
        assert res_fail.issues[0].severity == IngestionSeverity.BLOCKING
        assert "character data" in res_fail.issues[0].message.lower()

        with pytest.raises(BpmnResourceLimitError) as exc_info:
            parser_exact.parse(xml_payload, filename=f"{extra_label}.bpmn", raise_on_error=True)
        assert exc_info.value.category == BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED

