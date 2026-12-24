"""Canonical enumerations for the SE-AI-VSM process-specification pipeline.

Phase 0.5 authoritative taxonomy decoupling:
- ContainerFormat: physical container / MIME encapsulation.
- InputRepresentation: structural arrangement / encoding of the input stream.
- InformationType: domain semantic payload within the data.
- ProcessingRoute: computational destination pipeline.
"""

from enum import Enum


class ContainerFormat(str, Enum):
    """Physical serialization container or file format."""
    CSV = "CSV"
    XLSX = "XLSX"
    TXT = "TXT"
    PDF = "PDF"
    BPMN_XML = "BPMN_XML"
    DRAWIO_XML = "DRAWIO_XML"
    MERMAID_TXT = "MERMAID_TXT"
    VSDX = "VSDX"
    SVG = "SVG"
    PNG = "PNG"
    JPG = "JPG"
    TIFF = "TIFF"
    UNKNOWN = "UNKNOWN"


class InputRepresentation(str, Enum):
    """Structural schema or organization of information."""
    STRUCTURED_TABULAR = "STRUCTURED_TABULAR"
    GUIDED_TEXT = "GUIDED_TEXT"
    FREEFORM_TEXT = "FREEFORM_TEXT"
    VECTOR_DIAGRAM = "VECTOR_DIAGRAM"
    RASTER_IMAGE = "RASTER_IMAGE"
    HYBRID_DOCUMENT = "HYBRID_DOCUMENT"


class InformationType(str, Enum):
    """Semantic manufacturing domain payload."""
    HISTORICAL_EXECUTION_LOG = "HISTORICAL_EXECUTION_LOG"
    PROCESS_SPECIFICATION = "PROCESS_SPECIFICATION"
    ROUTING_MAP = "ROUTING_MAP"
    QUALITY_EVIDENCE = "QUALITY_EVIDENCE"
    RESOURCE_CATALOG = "RESOURCE_CATALOG"
    SUPPORTING_EVIDENCE = "SUPPORTING_EVIDENCE"
    AMBIGUOUS_UNCONFIRMED = "AMBIGUOUS_UNCONFIRMED"


class ProcessingRoute(str, Enum):
    """Destination computational pipeline."""
    EMPIRICAL_ANALYTICS = "EMPIRICAL_ANALYTICS"
    SPECIFICATION_ANALYTICS = "SPECIFICATION_ANALYTICS"
    EVIDENCE_EXTRACTION = "EVIDENCE_EXTRACTION"
    MANUAL_REVIEW_DISPATCH = "MANUAL_REVIEW_DISPATCH"


class NodeType(str, Enum):
    """Canonical manufacturing graph node types."""
    OPERATION = "OPERATION"
    DECISION_GATEWAY_XOR = "DECISION_GATEWAY_XOR"
    INCLUSIVE_GATEWAY_OR = "INCLUSIVE_GATEWAY_OR"
    PARALLEL_FORK_AND = "PARALLEL_FORK_AND"
    PARALLEL_JOIN_AND = "PARALLEL_JOIN_AND"
    START_EVENT = "START_EVENT"
    END_EVENT = "END_EVENT"
    QUALITY_INSPECTION = "QUALITY_INSPECTION"
    BUFFER_STORAGE = "BUFFER_STORAGE"
    TRANSPORT = "TRANSPORT"
    SUBPROCESS = "SUBPROCESS"


class ReviewStatus(str, Enum):
    """Field- and node-level human-in-the-loop verification status."""
    DRAFT_EXTRACTION = "DRAFT_EXTRACTION"
    HUMAN_CONFIRMED = "HUMAN_CONFIRMED"
    HUMAN_OVERRIDDEN = "HUMAN_OVERRIDDEN"
    REJECTED = "REJECTED"


class ClassificationCategory(str, Enum):
    """Lean manufacturing value classification categories."""
    VA = "VA"
    NNVA = "NNVA"
    NVA = "NVA"
    UNKNOWN = "UNKNOWN"


class TimeScaleUnit(str, Enum):
    """Explicit units of measurement for nominal time attributes."""
    SECONDS = "SECONDS"
    MINUTES = "MINUTES"
    HOURS = "HOURS"
    DAYS = "DAYS"


class SetupAllocationBasis(str, Enum):
    """Distinguishes batch-level setups from individual piece-level setups, or UNKNOWN when unstated."""
    UNKNOWN = "UNKNOWN"
    PER_BATCH = "PER_BATCH"
    PER_UNIT = "PER_UNIT"


class MetricStatus(str, Enum):
    """Reporting completeness status for analytical metrics."""
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    UNAVAILABLE = "UNAVAILABLE"


class BufferEpistemicState(str, Enum):
    """Explicit epistemic status for canonical ProcessEdge buffer timing."""
    PROVIDED = "PROVIDED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"
    PARTIAL = "PARTIAL"
    AMBIGUOUS = "AMBIGUOUS"
