"""Intermediate extraction models and ingestion result contracts.

Decouples format-specific extraction from canonical ProcessGraph validation:
- RawExtractedNode / RawExtractedEdge: intermediate representations preserving raw text and provenance.
- RawExtractedAttribute[T]: distinguishes PROVIDED, UNKNOWN, AMBIGUOUS, and MISSING attributes.
- ExtractionBundle: the unvalidated intermediate package produced by format-specific parsers.
- BridgeResult: structured outcome capturing mapping, validation, and analytics eligibility.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Generic, List, Optional, TypeVar
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.specification.enums import (
    ClassificationCategory,
    ContainerFormat,
    InputRepresentation,
    NodeType,
    SetupAllocationBasis,
)
from src.specification.graph_validation import ValidationResult
from src.specification.process_models import ProcessGraph
from src.specification.provenance import SourceLocation

T = TypeVar("T")


class AttributePresence(str, Enum):
    """Epistemic status of an extracted attribute."""
    PROVIDED = "PROVIDED"        # Explicitly declared in the source
    UNKNOWN = "UNKNOWN"          # Stated or marked as unknown / unstated in source
    AMBIGUOUS = "AMBIGUOUS"      # Multiple or conflicting values found
    MISSING = "MISSING"          # Field was completely omitted from source record


class IngestionSeverity(str, Enum):
    """Severity classification for ingestion and bridge issues."""
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    BLOCKING = "BLOCKING"


class IngestionIssueCode(str, Enum):
    """Categorized diagnostic codes for ingestion and bridge processing."""
    # Detection issues
    UNRECOGNIZED_FORMAT = "UNRECOGNIZED_FORMAT"
    AMBIGUOUS_FORMAT = "AMBIGUOUS_FORMAT"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    SECURITY_VIOLATION = "SECURITY_VIOLATION"
    PAYLOAD_EMPTY = "PAYLOAD_EMPTY"

    # Extraction issues
    PARSER_SYNTAX_ERROR = "PARSER_SYNTAX_ERROR"
    MISSING_REQUIRED_FIELD = "MISSING_REQUIRED_FIELD"
    AMBIGUOUS_VALUE = "AMBIGUOUS_VALUE"
    INVALID_UNIT = "INVALID_UNIT"
    INVALID_NUMERIC = "INVALID_NUMERIC"
    UNKNOWN_ELEMENT_TYPE = "UNKNOWN_ELEMENT_TYPE"
    UNCONNECTED_FLOW = "UNCONNECTED_FLOW"

    # Bridge & Mapping issues
    DUPLICATE_NODE_ID = "DUPLICATE_NODE_ID"
    DUPLICATE_EDGE_ID = "DUPLICATE_EDGE_ID"
    DANGLING_EDGE_SOURCE = "DANGLING_EDGE_SOURCE"
    DANGLING_EDGE_TARGET = "DANGLING_EDGE_TARGET"
    EMPTY_GRAPH = "EMPTY_GRAPH"
    IDENTIFIER_INVALID = "IDENTIFIER_INVALID"
    UNSUPPORTED_CONSTRUCT = "UNSUPPORTED_CONSTRUCT"
    VALIDATION_FAILURE = "VALIDATION_FAILURE"


class IngestionIssue(BaseModel):
    """A structured warning, error, or diagnostic finding."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: IngestionSeverity
    code: IngestionIssueCode
    message: str
    location: Optional[SourceLocation] = None
    entity_id: Optional[str] = None
    raw_snippet: Optional[str] = None


class RawExtractedAttribute(BaseModel, Generic[T]):
    """An individual extracted attribute with presence status, raw text, and provenance."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    presence: AttributePresence = AttributePresence.MISSING
    raw_value: Optional[str] = None
    parsed_value: Optional[T] = None
    unit: Optional[str] = None
    confidence: Optional[float] = None
    location: Optional[SourceLocation] = None
    ambiguity_candidates: List[str] = Field(default_factory=list)
    notes: Optional[str] = None

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, v: Optional[float]) -> Optional[float]:
        if v is not None:
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValueError("confidence must be numeric.")
            if not math.isfinite(v) or v < 0.0 or v > 1.0:
                raise ValueError(f"confidence must be a finite float in [0.0, 1.0], got {v}")
            return float(v)
        return None

    @model_validator(mode="after")
    def validate_epistemic_consistency(self) -> RawExtractedAttribute[T]:
        if self.presence == AttributePresence.PROVIDED:
            if self.parsed_value is None:
                raise ValueError("Attribute presence 'PROVIDED' requires a non-None parsed_value.")
        elif self.presence == AttributePresence.MISSING:
            if self.parsed_value is not None:
                raise ValueError("Attribute presence 'MISSING' cannot have a parsed_value.")
        elif self.presence == AttributePresence.UNKNOWN:
            if self.parsed_value is not None:
                raise ValueError("Attribute presence 'UNKNOWN' cannot have a parsed_value.")
        elif self.presence == AttributePresence.AMBIGUOUS:
            if self.parsed_value is not None:
                raise ValueError("Attribute presence 'AMBIGUOUS' cannot have a resolved parsed_value; store choices in ambiguity_candidates.")
            if not self.ambiguity_candidates:
                raise ValueError("Attribute presence 'AMBIGUOUS' requires non-empty ambiguity_candidates.")
        return self

    @classmethod
    def provided(
        cls,
        value: T,
        raw_text: Optional[str] = None,
        unit: Optional[str] = None,
        confidence: Optional[float] = 1.0,
        location: Optional[SourceLocation] = None,
        notes: Optional[str] = None,
    ) -> RawExtractedAttribute[T]:
        """Convenience constructor for an explicitly provided attribute."""
        return cls(
            presence=AttributePresence.PROVIDED,
            parsed_value=value,
            raw_value=raw_text if raw_text is not None else str(value),
            unit=unit,
            confidence=confidence,
            location=location,
            notes=notes,
        )

    @classmethod
    def missing(
        cls,
        raw_text: Optional[str] = None,
        location: Optional[SourceLocation] = None,
        notes: Optional[str] = None,
    ) -> RawExtractedAttribute[T]:
        """Convenience constructor for a missing / omitted attribute preserving optional evidence."""
        return cls(
            presence=AttributePresence.MISSING,
            raw_value=raw_text,
            location=location,
            notes=notes,
        )

    @classmethod
    def unknown(
        cls,
        raw_text: Optional[str] = None,
        location: Optional[SourceLocation] = None,
        notes: Optional[str] = None,
    ) -> RawExtractedAttribute[T]:
        """Convenience constructor for an explicitly declared unknown attribute."""
        return cls(
            presence=AttributePresence.UNKNOWN,
            raw_value=raw_text,
            location=location,
            notes=notes,
        )

    @classmethod
    def ambiguous(
        cls,
        candidates: List[str],
        raw_text: Optional[str] = None,
        location: Optional[SourceLocation] = None,
        notes: Optional[str] = None,
    ) -> RawExtractedAttribute[T]:
        """Convenience constructor for an ambiguous attribute."""
        return cls(
            presence=AttributePresence.AMBIGUOUS,
            raw_value=raw_text,
            ambiguity_candidates=candidates,
            location=location,
            notes=notes,
        )


class RawExtractedNode(BaseModel):
    """Intermediate representation of an extracted process node."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    node_id: Optional[str] = None
    node_type: RawExtractedAttribute[NodeType] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    name: RawExtractedAttribute[str] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    description: Optional[str] = None
    cycle_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    setup_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    setup_allocation_basis: RawExtractedAttribute[SetupAllocationBasis] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    queue_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    transport_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    buffer_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    classification: RawExtractedAttribute[ClassificationCategory] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    operator_count: RawExtractedAttribute[int] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    machine_id: RawExtractedAttribute[str] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    work_center: RawExtractedAttribute[str] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    department: RawExtractedAttribute[str] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    operator_role: RawExtractedAttribute[str] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    location: Optional[SourceLocation] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class RawExtractedEdge(BaseModel):
    """Intermediate representation of an extracted directed edge."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    edge_id: Optional[str] = None
    source_node_id: Optional[str] = None
    target_node_id: Optional[str] = None
    condition_label: Optional[str] = None
    route_selection_probability: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    process_failure_probability: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    buffer_time: RawExtractedAttribute[float] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    transfer_batch_size: RawExtractedAttribute[int] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    is_feedback_loop: Optional[bool] = None
    feedback_loop: RawExtractedAttribute[bool] = Field(
        default_factory=lambda: RawExtractedAttribute(presence=AttributePresence.MISSING)
    )
    location: Optional[SourceLocation] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def sync_feedback_epistemic_state(self) -> RawExtractedEdge:
        if self.is_feedback_loop is not None and self.feedback_loop.presence == AttributePresence.MISSING:
            self.feedback_loop = RawExtractedAttribute[bool].provided(
                value=self.is_feedback_loop,
                raw_text=str(self.is_feedback_loop).lower(),
                location=self.location,
            )
        elif self.feedback_loop.presence == AttributePresence.PROVIDED and self.is_feedback_loop is None:
            self.is_feedback_loop = self.feedback_loop.parsed_value
        elif self.feedback_loop.presence == AttributePresence.AMBIGUOUS:
            self.is_feedback_loop = None
            self.metadata["is_feedback_loop_ambiguous"] = True
            self.metadata["ambiguous_feedback"] = True
            if self.feedback_loop.ambiguity_candidates:
                self.metadata["feedback_loop_candidates"] = list(self.feedback_loop.ambiguity_candidates)
        return self


class ExtractionBundle(BaseModel):
    """Intermediate container produced by format-specific parsers."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    source_file_name: str
    container_format: ContainerFormat
    input_representation: InputRepresentation
    file_sha256: Optional[str] = None
    raw_nodes: List[RawExtractedNode] = Field(default_factory=list)
    raw_edges: List[RawExtractedEdge] = Field(default_factory=list)
    graph_name: Optional[str] = None
    product_family: Optional[str] = None
    extracted_at_utc: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    parser_name: str = "generic_parser"
    parser_version: str = "1.0.0"
    issues: List[IngestionIssue] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @property
    def has_blocking_errors(self) -> bool:
        """True if the bundle contains any BLOCKING or ERROR severity issues."""
        return any(
            i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING)
            for i in self.issues
        )

    @property
    def warnings(self) -> List[IngestionIssue]:
        """List of warning-level issues."""
        return [i for i in self.issues if i.severity == IngestionSeverity.WARNING]

    @property
    def errors(self) -> List[IngestionIssue]:
        """List of error-level issues."""
        return [
            i for i in self.issues
            if i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING)
        ]


class BridgeResult(BaseModel):
    """Comprehensive result of canonical mapping, validation, and analytics gate."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    extraction_bundle: ExtractionBundle
    canonical_graph: Optional[ProcessGraph] = None
    mapping_success: bool = False
    validation_result: Optional[ValidationResult] = None
    is_structurally_valid: bool = False
    is_analytically_eligible: bool = False
    is_human_confirmed: bool = False
    issues: List[IngestionIssue] = Field(default_factory=list)

    @property
    def warnings(self) -> List[IngestionIssue]:
        return [i for i in self.issues if i.severity == IngestionSeverity.WARNING]

    @property
    def errors(self) -> List[IngestionIssue]:
        return [
            i for i in self.issues
            if i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING)
        ]
