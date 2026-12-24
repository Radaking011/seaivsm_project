"""SE-AI-VSM Process Specification Pipeline Package.

Exposes canonical models, enums, exceptions, time utilities, graph validation,
and the specification analytics engine.
"""

from src.specification.analytics import SpecificationAnalyticsEngine
from src.specification.analytics_models import (
    DurationMetric,
    ParallelBlockAnalytics,
    ProcessGraphAnalytics,
    ReworkLoopAnalytics,
    ReworkScenario,
    RouteAnalytics,
    SpecificationVAR,
)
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
from src.specification.exceptions import (
    IdentifierError,
    ProvenanceError,
    SpecificationError,
    SpecificationValidationError,
    TimingValidationError,
    UnitConversionError,
)
from src.specification.graph_validation import (
    ForkJoinPair,
    ValidationIssue,
    ValidationIssueCode,
    ValidationResult,
    ValidationSeverity,
    validate_process_graph,
)
from src.specification.ingestion import (
    AttributePresence,
    BridgeResult,
    CanonicalProcessGraphBridge,
    ExtractionBundle,
    ExtractionError,
    FormatDetectionError,
    FormatDetectionResult,
    FormatDetector,
    IngestionError,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    MappingError,
    RawExtractedAttribute,
    RawExtractedEdge,
    RawExtractedNode,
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
from src.specification.time_units import (
    convert_time_units,
    normalize_to_seconds,
)

__all__ = [
    # Enums
    "ContainerFormat",
    "InputRepresentation",
    "InformationType",
    "ProcessingRoute",
    "NodeType",
    "ReviewStatus",
    "ClassificationCategory",
    "TimeScaleUnit",
    "SetupAllocationBasis",
    "MetricStatus",
    "BufferEpistemicState",
    # Exceptions
    "SpecificationError",
    "SpecificationValidationError",
    "IdentifierError",
    "TimingValidationError",
    "UnitConversionError",
    "ProvenanceError",
    # Provenance
    "SourceLocation",
    "FieldProvenance",
    "GraphProvenance",
    # Time utilities
    "normalize_to_seconds",
    "convert_time_units",
    # Process models
    "NominalDuration",
    "NominalTiming",
    "ResourceAssignment",
    "ProcessNode",
    "ProcessEdge",
    "BufferResolutionResult",
    "resolve_effective_buffer_state",
    "ProcessGraph",
    # Graph validation
    "ValidationSeverity",
    "ValidationIssueCode",
    "ValidationIssue",
    "ForkJoinPair",
    "ValidationResult",
    "validate_process_graph",
    # Specification Analytics
    "DurationMetric",
    "SpecificationVAR",
    "ReworkScenario",
    "ReworkLoopAnalytics",
    "RouteAnalytics",
    "ParallelBlockAnalytics",
    "ProcessGraphAnalytics",
    "SpecificationAnalyticsEngine",
    # Ingestion Core & Bridge
    "AttributePresence",
    "IngestionSeverity",
    "IngestionIssueCode",
    "IngestionIssue",
    "RawExtractedAttribute",
    "RawExtractedNode",
    "RawExtractedEdge",
    "ExtractionBundle",
    "BridgeResult",
    "FormatDetectionResult",
    "FormatDetector",
    "CanonicalProcessGraphBridge",
    "IngestionError",
    "FormatDetectionError",
    "ExtractionError",
    "MappingError",
]
