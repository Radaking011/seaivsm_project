"""SE-AI-VSM Process Specification Ingestion Package.

Exposes intermediate extraction models, format detection, canonical bridging,
and structured diagnostic contracts.
"""

from src.specification.ingestion.bpmn_parser import (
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
)
from src.specification.ingestion.bridge import CanonicalProcessGraphBridge
from src.specification.ingestion.csv_adapter import CsvProcessAdapter
from src.specification.ingestion.detector import (
    FormatDetectionResult,
    FormatDetector,
    IMPLEMENTED_PARSER_FORMATS,
    PHASE_1_FORMATS,
)
from src.specification.ingestion.exceptions import (
    ExtractionError,
    FormatDetectionError,
    IngestionError,
    MappingError,
)
from src.specification.ingestion.models import (
    AttributePresence,
    BridgeResult,
    ExtractionBundle,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    RawExtractedAttribute,
    RawExtractedEdge,
    RawExtractedNode,
)
from src.specification.ingestion.tabular_schema import CanonicalColumn
from src.specification.ingestion.xlsx_adapter import XlsxProcessAdapter

__all__ = [
    # Models & Enums
    "AttributePresence",
    "IngestionSeverity",
    "IngestionIssueCode",
    "IngestionIssue",
    "RawExtractedAttribute",
    "RawExtractedNode",
    "RawExtractedEdge",
    "ExtractionBundle",
    "BridgeResult",
    # Detector
    "FormatDetectionResult",
    "FormatDetector",
    "PHASE_1_FORMATS",
    "IMPLEMENTED_PARSER_FORMATS",
    # Bridge
    "CanonicalProcessGraphBridge",
    # BPMN Parser Foundation (WP-D Phase 1)
    "BPMN_20_MODEL_NAMESPACE",
    "MAX_BPMN_PAYLOAD_BYTES",
    "MAX_BPMN_NESTING_DEPTH",
    "MAX_BPMN_ELEMENT_COUNT",
    "MAX_BPMN_ATTRIBUTES_PER_ELEMENT",
    "MAX_BPMN_ATTRIBUTE_LENGTH",
    "MAX_BPMN_TEXT_CHARS",
    "BpmnFailureCategory",
    "BpmnParserError",
    "BpmnSecurityError",
    "BpmnResourceLimitError",
    "BpmnProcessSelectionError",
    "BpmnDiscoveredProcess",
    "BpmnDocumentParseResult",
    "BpmnXmlParser",
    # Tabular Adapters
    "CsvProcessAdapter",
    "XlsxProcessAdapter",
    "CanonicalColumn",
    # Exceptions
    "IngestionError",
    "FormatDetectionError",
    "ExtractionError",
    "MappingError",
]
