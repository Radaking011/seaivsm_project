"""Secure BPMN 2.0 XML Parser Foundation (WP-D Phase 1).

Implements fail-closed XML security enforcement, BPMN 2.0 namespace-agnostic
definitions validation, top-level process discovery/selection, and structured
provenance preservation cleanly decoupled from canonical ProcessGraph construction.

Note on memory model: Accepts an in-memory XML payload up to MAX_BPMN_PAYLOAD_BYTES
(10 MiB) and clears completed inner child subtrees during iterparse traversal while
retaining document/process metadata in memory; this module does not claim unbounded
zero-memory streaming.
"""

from __future__ import annotations

import hashlib
import io
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union
from pydantic import BaseModel, ConfigDict, Field

from src.specification.enums import ContainerFormat, InputRepresentation
from src.specification.ingestion.exceptions import ExtractionError
from src.specification.ingestion.models import (
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
)
from src.specification.provenance import SourceLocation

try:
    import defusedxml.ElementTree as DET
    from defusedxml.common import (
        DTDForbidden,
        DefusedXmlException,
        EntitiesForbidden,
        ExternalReferenceForbidden,
    )
    _DEFUSEDXML_AVAILABLE = True
except ImportError:  # pragma: no cover - fail-closed guard if missing at runtime
    DET = None  # type: ignore[assignment]
    DTDForbidden = Exception  # type: ignore[misc, assignment]
    DefusedXmlException = Exception  # type: ignore[misc, assignment]
    EntitiesForbidden = Exception  # type: ignore[misc, assignment]
    ExternalReferenceForbidden = Exception  # type: ignore[misc, assignment]
    _DEFUSEDXML_AVAILABLE = False


# =============================================================================
# Constants & Enforced Security Quotas
# =============================================================================

BPMN_20_MODEL_NAMESPACE = "http://www.omg.org/spec/BPMN/20100524/MODEL"

MAX_BPMN_PAYLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MB (10,485,760 bytes)
MAX_BPMN_NESTING_DEPTH: int = 50
MAX_BPMN_ELEMENT_COUNT: int = 10_000
MAX_BPMN_ATTRIBUTES_PER_ELEMENT: int = 100
MAX_BPMN_ATTRIBUTE_LENGTH: int = 65_536
MAX_BPMN_TEXT_CHARS: int = 10 * 1024 * 1024

_ZIP_MAGIC_PREFIXES: Tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
)


# =============================================================================
# Domain Exceptions & Failure Categories
# =============================================================================

class BpmnFailureCategory(str, Enum):
    """Distinct diagnostic categories for BPMN XML parsing and process selection."""
    EMPTY_PAYLOAD = "EMPTY_PAYLOAD"
    INVALID_XML = "INVALID_XML"
    UNSUPPORTED_PACKAGE_FORMAT = "UNSUPPORTED_PACKAGE_FORMAT"
    UNSUPPORTED_DOCUMENT_ROOT = "UNSUPPORTED_DOCUMENT_ROOT"
    XML_SECURITY_VIOLATION = "XML_SECURITY_VIOLATION"
    RESOURCE_LIMIT_EXCEEDED = "RESOURCE_LIMIT_EXCEEDED"
    MISSING_PROCESS_ID = "MISSING_PROCESS_ID"
    DUPLICATE_PROCESS_ID = "DUPLICATE_PROCESS_ID"
    MULTIPLE_PROCESS_AMBIGUITY = "MULTIPLE_PROCESS_AMBIGUITY"
    REQUESTED_PROCESS_NOT_FOUND = "REQUESTED_PROCESS_NOT_FOUND"


class BpmnParserError(ExtractionError):
    """Base structured exception for BPMN XML foundation parsing failures."""

    def __init__(self, category: BpmnFailureCategory, message: str) -> None:
        self.category = category
        super().__init__(message)


class BpmnSecurityError(BpmnParserError):
    """Raised when DTD, entity expansion, external reference, or missing defusedxml blocks parsing."""
    pass


class BpmnResourceLimitError(BpmnParserError):
    """Raised when payload size, XML nesting depth, element count, or attribute limits are exceeded."""
    pass


class BpmnProcessSelectionError(BpmnParserError):
    """Raised when process discovery/selection fails due to missing, duplicate, ambiguous, or unknown ID."""
    pass


# =============================================================================
# Intermediate BPMN Discovery & Provenance Models (Decoupled from ProcessGraph)
# =============================================================================

class BpmnDiscoveredProcess(BaseModel):
    """Raw discovered top-level BPMN <process> metadata and source provenance."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    process_id: Optional[str] = None
    name: Optional[str] = None
    element_type: str = "process"
    namespace_uri: str = BPMN_20_MODEL_NAMESPACE
    xml_tag: str
    is_executable: Optional[str] = None
    process_type: Optional[str] = None
    attributes: Dict[str, str] = Field(default_factory=dict)
    child_element_count: int = 0
    location: Optional[SourceLocation] = None


class BpmnDocumentParseResult(BaseModel):
    """Structured result of secure BPMN 2.0 XML parsing and top-level process selection."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_file_name: Optional[str] = None
    container_format: ContainerFormat = ContainerFormat.BPMN_XML
    input_representation: InputRepresentation = InputRepresentation.VECTOR_DIAGRAM
    file_sha256: str
    payload_bytes: int
    xml_valid: bool = False
    bpmn_root_valid: bool = False
    root_element_type: Optional[str] = None
    root_namespace_uri: Optional[str] = None
    definitions_id: Optional[str] = None
    definitions_name: Optional[str] = None
    definitions_attributes: Dict[str, str] = Field(default_factory=dict)
    namespace_declarations: Dict[str, str] = Field(default_factory=dict)
    processes: List[BpmnDiscoveredProcess] = Field(default_factory=list)
    selected_process_id: Optional[str] = None
    selected_process: Optional[BpmnDiscoveredProcess] = None
    selection_basis: Optional[str] = None
    element_count: int = 0
    max_depth_observed: int = 0
    issues: List[IngestionIssue] = Field(default_factory=list)
    failure_categories: List[BpmnFailureCategory] = Field(default_factory=list)
    parser_name: str = "bpmn_xml_parser_foundation"
    parser_version: str = "1.0.0"

    @property
    def has_blocking_errors(self) -> bool:
        """True if parsing emitted any BLOCKING or ERROR severity diagnostic."""
        return any(
            issue.severity in (IngestionSeverity.BLOCKING, IngestionSeverity.ERROR)
            for issue in self.issues
        )

    @property
    def is_usable_for_mapping(self) -> bool:
        """True when document structure is valid and one unique process was selected without errors."""
        return (
            self.xml_valid
            and self.bpmn_root_valid
            and not self.has_blocking_errors
            and self.selected_process is not None
        )


# =============================================================================
# Secure BPMN 2.0 XML Parser Foundation
# =============================================================================

_TreeBuilderBase = DET._TreeBuilder if _DEFUSEDXML_AVAILABLE else object


class _QuotaCountingTreeBuilder(_TreeBuilderBase):  # type: ignore[misc, valid-type]
    """TreeBuilder enforcing cumulative XML character-data quotas during parsing.

    Counts every character chunk delivered via Expat CharacterDataHandler
    (element text, inter-sibling text, trailing text after nested elements,
    and CDATA) before iterparse 'end' events or elem.clear() execute.
    """

    def __init__(self, max_text_chars: int) -> None:
        if _DEFUSEDXML_AVAILABLE:
            super().__init__()
        self.max_text_chars = max_text_chars
        self.total_text_chars = 0

    def data(self, text: str) -> Any:
        self.total_text_chars += len(text)
        if self.total_text_chars > self.max_text_chars:
            raise BpmnResourceLimitError(
                BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                f"Cumulative XML character data exceeded maximum limit ({self.max_text_chars} chars).",
            )
        return super().data(text)


class BpmnXmlParser:
    """Secure, fail-closed BPMN 2.0 XML parser foundation using defusedxml."""

    def __init__(
        self,
        parser_version: str = "1.0.0",
        max_payload_bytes: int = MAX_BPMN_PAYLOAD_BYTES,
        max_nesting_depth: int = MAX_BPMN_NESTING_DEPTH,
        max_element_count: int = MAX_BPMN_ELEMENT_COUNT,
        max_attributes_per_element: int = MAX_BPMN_ATTRIBUTES_PER_ELEMENT,
        max_attribute_length: int = MAX_BPMN_ATTRIBUTE_LENGTH,
        max_text_chars: int = MAX_BPMN_TEXT_CHARS,
    ) -> None:
        limits = {
            "max_payload_bytes": max_payload_bytes,
            "max_nesting_depth": max_nesting_depth,
            "max_element_count": max_element_count,
            "max_attributes_per_element": max_attributes_per_element,
            "max_attribute_length": max_attribute_length,
            "max_text_chars": max_text_chars,
        }
        for name, val in limits.items():
            if not isinstance(val, int) or val <= 0:
                raise ValueError(f"{name} must be a positive integer, got {val!r}")

        self.parser_name = "bpmn_xml_parser_foundation"
        self.parser_version = parser_version
        self.max_payload_bytes = max_payload_bytes
        self.max_nesting_depth = max_nesting_depth
        self.max_element_count = max_element_count
        self.max_attributes_per_element = max_attributes_per_element
        self.max_attribute_length = max_attribute_length
        self.max_text_chars = max_text_chars

    @staticmethod
    def _split_qname(tag: str) -> Tuple[Optional[str], str]:
        """Split Clark-notation XML tag '{uri}local' into (namespace_uri, local_name)."""
        if tag.startswith("{"):
            end_idx = tag.find("}")
            if end_idx != -1:
                return tag[1:end_idx], tag[end_idx + 1 :]
        return None, tag

    @staticmethod
    def _clean_filename(filename: Optional[str]) -> Optional[str]:
        if isinstance(filename, str) and filename.strip():
            return filename.strip()
        return None

    def _base_location(
        self,
        safe_filename: Optional[str],
        sha256_hex: str,
        element_id: Optional[str] = None,
    ) -> SourceLocation:
        safe_eid = element_id.strip() if isinstance(element_id, str) and element_id.strip() else None
        return SourceLocation(
            source_file_name=safe_filename,
            source_format=ContainerFormat.BPMN_XML,
            element_id=safe_eid,
            source_sha256=sha256_hex,
        )

    def _fail_result(
        self,
        *,
        safe_filename: Optional[str],
        sha256_hex: str,
        payload_bytes: int,
        category: BpmnFailureCategory,
        issue_code: IngestionIssueCode,
        severity: IngestionSeverity,
        message: str,
        raise_on_error: bool,
        exc_cls: type[BpmnParserError] = BpmnParserError,
        xml_valid: bool = False,
        bpmn_root_valid: bool = False,
        root_element_type: Optional[str] = None,
        root_namespace_uri: Optional[str] = None,
        namespace_declarations: Optional[Dict[str, str]] = None,
        element_count: int = 0,
        max_depth_observed: int = 0,
        entity_id: Optional[str] = None,
    ) -> BpmnDocumentParseResult:
        if raise_on_error:
            raise exc_cls(category=category, message=message)

        issue = IngestionIssue(
            severity=severity,
            code=issue_code,
            message=f"[{category.value}] {message}",
            location=self._base_location(safe_filename, sha256_hex, element_id=entity_id),
            entity_id=entity_id,
        )
        return BpmnDocumentParseResult(
            source_file_name=safe_filename,
            file_sha256=sha256_hex,
            payload_bytes=payload_bytes,
            xml_valid=xml_valid,
            bpmn_root_valid=bpmn_root_valid,
            root_element_type=root_element_type,
            root_namespace_uri=root_namespace_uri,
            namespace_declarations=namespace_declarations or {},
            element_count=element_count,
            max_depth_observed=max_depth_observed,
            issues=[issue],
            failure_categories=[category],
            parser_name=self.parser_name,
            parser_version=self.parser_version,
        )

    def parse(
        self,
        content: Union[bytes, str],
        filename: Optional[str] = None,
        target_process_id: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> BpmnDocumentParseResult:
        """Securely parse BPMN 2.0 XML content and discover/select top-level BPMN processes.

        Does NOT perform BPMN-to-ProcessGraph mapping or canonical graph construction.
        """
        safe_filename = self._clean_filename(filename)

        # 1. Fail closed if mandatory security dependency defusedxml is missing
        if not _DEFUSEDXML_AVAILABLE or DET is None:
            empty_sha = hashlib.sha256(b"").hexdigest()
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=empty_sha,
                payload_bytes=0,
                category=BpmnFailureCategory.XML_SECURITY_VIOLATION,
                issue_code=IngestionIssueCode.SECURITY_VIOLATION,
                severity=IngestionSeverity.BLOCKING,
                message=(
                    "Mandatory security dependency 'defusedxml' is missing; "
                    "BPMN XML parsing halted fail-closed without fallback."
                ),
                raise_on_error=raise_on_error,
                exc_cls=BpmnSecurityError,
            )

        # 2. Convert input payload to bytes deterministically and compute SHA-256
        if isinstance(content, str):
            try:
                raw_bytes = content.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc:
                fallback_sha = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
                return self._fail_result(
                    safe_filename=safe_filename,
                    sha256_hex=fallback_sha,
                    payload_bytes=0,
                    category=BpmnFailureCategory.INVALID_XML,
                    issue_code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                    severity=IngestionSeverity.BLOCKING,
                    message=f"BPMN input text contains invalid Unicode code points ({type(exc).__name__}).",
                    raise_on_error=raise_on_error,
                )
        elif isinstance(content, (bytes, bytearray)):
            raw_bytes = bytes(content)
        else:
            raise TypeError(f"BPMN XML content must be bytes or str, got {type(content).__name__}")

        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        payload_len = len(raw_bytes)

        # 3. Enforce pre-parse byte-size limit (10 MB) BEFORE any XML parsing
        if payload_len > self.max_payload_bytes:
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                issue_code=IngestionIssueCode.SECURITY_VIOLATION,
                severity=IngestionSeverity.BLOCKING,
                message=(
                    f"BPMN payload size ({payload_len} bytes) exceeds maximum allowed limit of "
                    f"{self.max_payload_bytes} bytes."
                ),
                raise_on_error=raise_on_error,
                exc_cls=BpmnResourceLimitError,
            )

        # 4. Reject empty / whitespace-only input
        if len(raw_bytes.strip()) == 0:
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.EMPTY_PAYLOAD,
                issue_code=IngestionIssueCode.PAYLOAD_EMPTY,
                severity=IngestionSeverity.BLOCKING,
                message="BPMN XML payload is empty.",
                raise_on_error=raise_on_error,
            )

        # 5. Explicitly reject ZIP-based BPMN packages in Phase 1
        if raw_bytes.startswith(_ZIP_MAGIC_PREFIXES):
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.UNSUPPORTED_PACKAGE_FORMAT,
                issue_code=IngestionIssueCode.UNSUPPORTED_FORMAT,
                severity=IngestionSeverity.BLOCKING,
                message="ZIP-based BPMN archive packages are rejected in WP-D Phase 1; plain BPMN 2.0 XML is required.",
                raise_on_error=raise_on_error,
            )

        # 6. Secure XML parsing via defusedxml.ElementTree.iterparse
        ns_declarations: Dict[str, str] = {}
        root_ns: Optional[str] = None
        root_local: Optional[str] = None
        definitions_id: Optional[str] = None
        definitions_name: Optional[str] = None
        definitions_attrs: Dict[str, str] = {}

        discovered_processes: List[BpmnDiscoveredProcess] = []
        active_process_idx: Optional[int] = None
        process_child_counts: List[int] = []
        element_id_occurrences: Dict[str, List[Tuple[str, int]]] = {}

        current_depth = 0
        max_depth_observed = 0
        element_count = 0

        text_target = _QuotaCountingTreeBuilder(self.max_text_chars)
        defused_parser = DET.DefusedXMLParser(
            target=text_target,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )

        stream = io.BytesIO(raw_bytes)
        try:
            with stream:
                context = DET.iterparse(
                    stream,
                    events=("start", "end", "start-ns"),
                    parser=defused_parser,
                    forbid_dtd=True,
                    forbid_entities=True,
                    forbid_external=True,
                )
                for event, item in context:
                    if event == "start-ns":
                        prefix, uri = item
                        ns_declarations[str(prefix)] = str(uri)
                        continue

                    if event == "start":
                        element_count += 1
                        current_depth += 1
                        if current_depth > max_depth_observed:
                            max_depth_observed = current_depth

                        if element_count > self.max_element_count:
                            raise BpmnResourceLimitError(
                                BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                                f"XML element count exceeded maximum limit ({self.max_element_count}).",
                            )
                        if current_depth > self.max_nesting_depth:
                            raise BpmnResourceLimitError(
                                BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                                f"XML nesting depth exceeded maximum limit ({self.max_nesting_depth}).",
                            )

                        elem = item
                        attrib = dict(elem.attrib)
                        if len(attrib) > self.max_attributes_per_element:
                            raise BpmnResourceLimitError(
                                BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                                f"XML attribute count ({len(attrib)}) exceeded maximum limit ({self.max_attributes_per_element}).",
                            )
                        for attr_k, attr_v in attrib.items():
                            k_len = len(str(attr_k))
                            v_len = len(str(attr_v))
                            if (
                                k_len > self.max_attribute_length
                                or v_len > self.max_attribute_length
                                or (k_len + v_len) > self.max_attribute_length
                            ):
                                raise BpmnResourceLimitError(
                                    BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                                    f"XML attribute length exceeded maximum limit ({self.max_attribute_length} chars).",
                                )

                        ns_uri, local_name = self._split_qname(elem.tag)

                        # Validate document root on first element
                        if current_depth == 1:
                            root_ns = ns_uri
                            root_local = local_name
                            if local_name != "definitions" or ns_uri != BPMN_20_MODEL_NAMESPACE:
                                return self._fail_result(
                                    safe_filename=safe_filename,
                                    sha256_hex=sha256_hex,
                                    payload_bytes=payload_len,
                                    category=BpmnFailureCategory.UNSUPPORTED_DOCUMENT_ROOT,
                                    issue_code=IngestionIssueCode.UNSUPPORTED_FORMAT,
                                    severity=IngestionSeverity.BLOCKING,
                                    message=(
                                        f"Unsupported XML document root '{local_name}' "
                                        f"(namespace={ns_uri!r}); expected BPMN 2.0 'definitions' "
                                        f"with namespace '{BPMN_20_MODEL_NAMESPACE}'."
                                    ),
                                    raise_on_error=raise_on_error,
                                    xml_valid=True,
                                    bpmn_root_valid=False,
                                    root_element_type=local_name,
                                    root_namespace_uri=ns_uri,
                                    namespace_declarations=ns_declarations,
                                    element_count=element_count,
                                    max_depth_observed=max_depth_observed,
                                )
                            definitions_attrs = {str(k): str(v) for k, v in attrib.items()}
                            definitions_id = attrib.get("id")
                            definitions_name = attrib.get("name")

                        # Track any explicit 'id' attributes for process-identification conflict detection
                        raw_elem_id = attrib.get("id")
                        if isinstance(raw_elem_id, str) and raw_elem_id.strip():
                            clean_id = raw_elem_id.strip()
                            element_id_occurrences.setdefault(clean_id, []).append((local_name, current_depth))

                        # Track child count inside active top-level <process>
                        if active_process_idx is not None and current_depth > 2:
                            process_child_counts[active_process_idx] += 1

                        # Top-level BPMN <process> discovery (direct child of <definitions>)
                        if (
                            current_depth == 2
                            and ns_uri == BPMN_20_MODEL_NAMESPACE
                            and local_name == "process"
                        ):
                            raw_pid = attrib.get("id")
                            clean_pid = raw_pid.strip() if isinstance(raw_pid, str) and raw_pid.strip() else None
                            proc_name = attrib.get("name")
                            clean_name = proc_name.strip() if isinstance(proc_name, str) and proc_name.strip() else None
                            proc_attrs = {str(k): str(v) for k, v in attrib.items()}

                            discovered_processes.append(
                                BpmnDiscoveredProcess(
                                    process_id=clean_pid,
                                    name=clean_name,
                                    element_type=local_name,
                                    namespace_uri=ns_uri,
                                    xml_tag=elem.tag,
                                    is_executable=attrib.get("isExecutable"),
                                    process_type=attrib.get("processType"),
                                    attributes=proc_attrs,
                                    child_element_count=0,
                                    location=self._base_location(
                                        safe_filename,
                                        sha256_hex,
                                        element_id=clean_pid,
                                    ),
                                )
                            )
                            process_child_counts.append(0)
                            active_process_idx = len(discovered_processes) - 1

                    elif event == "end":
                        elem = item

                        if current_depth == 2 and active_process_idx is not None:
                            ns_uri, local_name = self._split_qname(elem.tag)
                            if ns_uri == BPMN_20_MODEL_NAMESPACE and local_name == "process":
                                prev = discovered_processes[active_process_idx]
                                discovered_processes[active_process_idx] = prev.model_copy(
                                    update={"child_element_count": process_child_counts[active_process_idx]}
                                )
                                active_process_idx = None

                        if current_depth >= 2:
                            elem.clear()
                        current_depth -= 1

        except BpmnResourceLimitError as limit_exc:
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.RESOURCE_LIMIT_EXCEEDED,
                issue_code=IngestionIssueCode.SECURITY_VIOLATION,
                severity=IngestionSeverity.BLOCKING,
                message=str(limit_exc),
                raise_on_error=raise_on_error,
                exc_cls=BpmnResourceLimitError,
                root_element_type=root_local,
                root_namespace_uri=root_ns,
                namespace_declarations=ns_declarations,
                element_count=element_count,
                max_depth_observed=max_depth_observed,
            )
        except (DTDForbidden, EntitiesForbidden, ExternalReferenceForbidden, DefusedXmlException) as sec_exc:
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.XML_SECURITY_VIOLATION,
                issue_code=IngestionIssueCode.SECURITY_VIOLATION,
                severity=IngestionSeverity.BLOCKING,
                message=f"Rejected insecure XML construct ({type(sec_exc).__name__}).",
                raise_on_error=raise_on_error,
                exc_cls=BpmnSecurityError,
                namespace_declarations=ns_declarations,
                element_count=element_count,
                max_depth_observed=max_depth_observed,
            )
        except Exception as exc:
            # Includes xml.etree.ElementTree.ParseError for malformed XML and decoder failures
            return self._fail_result(
                safe_filename=safe_filename,
                sha256_hex=sha256_hex,
                payload_bytes=payload_len,
                category=BpmnFailureCategory.INVALID_XML,
                issue_code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                severity=IngestionSeverity.BLOCKING,
                message=f"Malformed BPMN XML syntax ({type(exc).__name__}).",
                raise_on_error=raise_on_error,
                exc_cls=BpmnParserError,
                namespace_declarations=ns_declarations,
                element_count=element_count,
                max_depth_observed=max_depth_observed,
            )

        # 7. Process Identification Diagnostics & Deterministic Selection
        issues: List[IngestionIssue] = []
        failure_categories: List[BpmnFailureCategory] = []

        # 7a. Detect missing process IDs
        for idx, proc in enumerate(discovered_processes):
            if proc.process_id is None:
                if BpmnFailureCategory.MISSING_PROCESS_ID not in failure_categories:
                    failure_categories.append(BpmnFailureCategory.MISSING_PROCESS_ID)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=(
                            f"[{BpmnFailureCategory.MISSING_PROCESS_ID.value}] Top-level BPMN <process> "
                            f"element at index {idx} is missing a valid non-empty 'id' attribute."
                        ),
                        location=self._base_location(safe_filename, sha256_hex),
                    )
                )

        # 7b. Detect duplicate process IDs & non-process ID collisions affecting process identification
        process_id_counts: Dict[str, int] = {}
        for proc in discovered_processes:
            if proc.process_id is not None:
                process_id_counts[proc.process_id] = process_id_counts.get(proc.process_id, 0) + 1

        duplicate_process_ids: set[str] = set()
        for pid, count in process_id_counts.items():
            if count > 1:
                duplicate_process_ids.add(pid)
                if BpmnFailureCategory.DUPLICATE_PROCESS_ID not in failure_categories:
                    failure_categories.append(BpmnFailureCategory.DUPLICATE_PROCESS_ID)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DUPLICATE_NODE_ID,
                        message=(
                            f"[{BpmnFailureCategory.DUPLICATE_PROCESS_ID.value}] Duplicate BPMN process "
                            f"identifier '{pid}' declared {count} times."
                        ),
                        location=self._base_location(safe_filename, sha256_hex, element_id=pid),
                        entity_id=pid,
                    )
                )
            elif len(element_id_occurrences.get(pid, [])) > 1:
                duplicate_process_ids.add(pid)
                if BpmnFailureCategory.DUPLICATE_PROCESS_ID not in failure_categories:
                    failure_categories.append(BpmnFailureCategory.DUPLICATE_PROCESS_ID)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DUPLICATE_NODE_ID,
                        message=(
                            f"[{BpmnFailureCategory.DUPLICATE_PROCESS_ID.value}] Identifier '{pid}' is "
                            "shared between a BPMN <process> and another element, causing ID collision."
                        ),
                        location=self._base_location(safe_filename, sha256_hex, element_id=pid),
                        entity_id=pid,
                    )
                )

        # 7c. Deterministic single-process selection vs explicit selection vs ambiguity
        selected_process: Optional[BpmnDiscoveredProcess] = None
        selected_process_id: Optional[str] = None
        selection_basis: Optional[str] = None
        clean_target_id = (
            target_process_id.strip()
            if isinstance(target_process_id, str) and target_process_id.strip()
            else None
        )

        if target_process_id is not None and clean_target_id is None:
            if BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND not in failure_categories:
                failure_categories.append(BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND)
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.VALIDATION_FAILURE,
                    message=(
                        f"[{BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND.value}] Requested BPMN "
                        "process identifier is blank or empty."
                    ),
                    location=self._base_location(safe_filename, sha256_hex),
                )
            )
        elif not discovered_processes:
            if clean_target_id is not None:
                if BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND not in failure_categories:
                    failure_categories.append(BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.VALIDATION_FAILURE,
                        message=(
                            f"[{BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND.value}] Requested BPMN "
                            f"process '{clean_target_id}' was not found; document contains no processes."
                        ),
                        location=self._base_location(safe_filename, sha256_hex, element_id=clean_target_id),
                        entity_id=clean_target_id,
                    )
                )
            else:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.INFO,
                        code=IngestionIssueCode.EMPTY_GRAPH,
                        message="BPMN <definitions> document is valid XML but declares 0 top-level <process> elements.",
                        location=self._base_location(safe_filename, sha256_hex, element_id=definitions_id),
                    )
                )
        elif clean_target_id is not None:
            matching = [p for p in discovered_processes if p.process_id == clean_target_id]
            if not matching:
                available_ids = [p.process_id for p in discovered_processes if p.process_id is not None]
                if BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND not in failure_categories:
                    failure_categories.append(BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.VALIDATION_FAILURE,
                        message=(
                            f"[{BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND.value}] Requested BPMN "
                            f"process '{clean_target_id}' was not found. Available process IDs: {available_ids}."
                        ),
                        location=self._base_location(safe_filename, sha256_hex, element_id=clean_target_id),
                        entity_id=clean_target_id,
                    )
                )
            elif clean_target_id not in duplicate_process_ids:
                selected_process = matching[0]
                selected_process_id = clean_target_id
                selection_basis = "explicit_process_id"
        elif len(discovered_processes) == 1:
            only_proc = discovered_processes[0]
            if only_proc.process_id is not None and only_proc.process_id not in duplicate_process_ids:
                selected_process = only_proc
                selected_process_id = only_proc.process_id
                selection_basis = "single_process_auto"
        else:
            # Multiple processes with no target_process_id -> fail-closed explicit ambiguity
            if BpmnFailureCategory.MULTIPLE_PROCESS_AMBIGUITY not in failure_categories:
                failure_categories.append(BpmnFailureCategory.MULTIPLE_PROCESS_AMBIGUITY)
            available_labels = [p.process_id or "<missing-id>" for p in discovered_processes]
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"[{BpmnFailureCategory.MULTIPLE_PROCESS_AMBIGUITY.value}] BPMN document contains "
                        f"{len(discovered_processes)} top-level processes ({available_labels}); "
                        "explicit target_process_id is required instead of silently selecting the first."
                    ),
                    location=self._base_location(safe_filename, sha256_hex, element_id=definitions_id),
                )
            )

        if raise_on_error and any(
            i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING) for i in issues
        ):
            first_cat = failure_categories[0] if failure_categories else BpmnFailureCategory.INVALID_XML
            first_msg = issues[0].message
            if first_cat in (
                BpmnFailureCategory.MISSING_PROCESS_ID,
                BpmnFailureCategory.DUPLICATE_PROCESS_ID,
                BpmnFailureCategory.MULTIPLE_PROCESS_AMBIGUITY,
                BpmnFailureCategory.REQUESTED_PROCESS_NOT_FOUND,
            ):
                raise BpmnProcessSelectionError(first_cat, first_msg)
            raise BpmnParserError(first_cat, first_msg)

        return BpmnDocumentParseResult(
            source_file_name=safe_filename,
            file_sha256=sha256_hex,
            payload_bytes=payload_len,
            xml_valid=True,
            bpmn_root_valid=True,
            root_element_type=root_local,
            root_namespace_uri=root_ns,
            definitions_id=definitions_id,
            definitions_name=definitions_name,
            definitions_attributes=definitions_attrs,
            namespace_declarations=ns_declarations,
            processes=discovered_processes,
            selected_process_id=selected_process_id,
            selected_process=selected_process,
            selection_basis=selection_basis,
            element_count=element_count,
            max_depth_observed=max_depth_observed,
            issues=issues,
            failure_categories=failure_categories,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
        )
