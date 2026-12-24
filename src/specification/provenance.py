"""Provenance and traceability models for extracted process specifications.

Guarantees full forensic traceability back to source payload bytes:
- SHA-256 file hashing with strict 64-character hexadecimal validation.
- Character-span, line-number, and normalized bounding box coordinates.
- Raw text representation alongside parsed/normalized values.
- Advisory automated confidence distinct from authoritative human review status.
- Strict timezone-aware UTC datetime timestamps (naive datetimes rejected).
"""

import math
import re
from datetime import datetime
from typing import Generic, Optional, Tuple, TypeVar
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.specification.enums import (
    ContainerFormat,
    InformationType,
    InputRepresentation,
    ProcessingRoute,
    ReviewStatus,
)
from src.specification.exceptions import ProvenanceError

T = TypeVar("T")

_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class SourceLocation(BaseModel):
    """Pinpoints an extracted element within a source container."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_file_name: Optional[str] = None
    source_format: Optional[ContainerFormat] = None
    sheet_name: Optional[str] = None
    row_number: Optional[int] = Field(default=None, ge=1)
    column_name: Optional[str] = None
    page_number: Optional[int] = Field(default=None, ge=1)
    line_number: Optional[int] = Field(default=None, ge=1)
    character_span: Optional[Tuple[int, int]] = None
    bounding_box_norm: Optional[Tuple[float, float, float, float]] = None
    element_id: Optional[str] = None
    source_sha256: Optional[str] = None

    @field_validator("source_file_name", "sheet_name", "column_name", "element_id")
    @classmethod
    def validate_non_blank_optional_strings(cls, v: Optional[str], info) -> Optional[str]:
        if v is not None:
            if not isinstance(v, str) or not v.strip():
                raise ProvenanceError(f"Field '{info.field_name}' must be a non-empty string if provided.")
            return v.strip()
        return v

    @field_validator("source_sha256")
    @classmethod
    def validate_source_sha256(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            if not isinstance(v, str):
                raise ProvenanceError(f"source_sha256 must be a string, got {type(v).__name__}")
            v = v.strip().lower()
            if not _SHA256_HEX_PATTERN.match(v):
                raise ProvenanceError(
                    f"source_sha256 must be a valid 64-character hexadecimal SHA-256 digest, got '{v}'"
                )
            return v
        return v

    @field_validator("character_span")
    @classmethod
    def validate_character_span(cls, v: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
        if v is not None:
            if len(v) != 2:
                raise ProvenanceError("character_span must contain exactly two integers (start, end).")
            start, end = v
            if start < 0 or end < 0:
                raise ProvenanceError(f"character_span indices must be non-negative, got {v}")
            if start > end:
                raise ProvenanceError(f"character_span start ({start}) cannot exceed end ({end}).")
        return v

    @field_validator("bounding_box_norm")
    @classmethod
    def validate_bounding_box(
        cls, v: Optional[Tuple[float, float, float, float]]
    ) -> Optional[Tuple[float, float, float, float]]:
        if v is not None:
            if len(v) != 4:
                raise ProvenanceError("bounding_box_norm must contain 4 coordinates [ymin, xmin, ymax, xmax].")
            for coord in v:
                if not math.isfinite(coord) or coord < 0.0 or coord > 1.0:
                    raise ProvenanceError(f"Coordinates in bounding_box_norm must be normalized within [0.0, 1.0], got {v}")
            ymin, xmin, ymax, xmax = v
            if ymin > ymax or xmin > xmax:
                raise ProvenanceError(f"Invalid bounding box orientation: [ymin={ymin}, ymax={ymax}, xmin={xmin}, xmax={xmax}]")
        return v


class FieldProvenance(BaseModel, Generic[T]):
    """Traceability metadata wrapping an individual extracted attribute."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    raw_text: Optional[str] = None
    normalized_value: T
    unit: Optional[str] = None
    source_location: Optional[SourceLocation] = None
    extraction_confidence: Optional[float] = None
    review_status: ReviewStatus = ReviewStatus.DRAFT_EXTRACTION
    reviewed_by: Optional[str] = None
    reviewed_at_utc: Optional[datetime] = None

    @field_validator("extraction_confidence")
    @classmethod
    def validate_confidence(cls, v: Optional[float]) -> Optional[float]:
        if v is not None:
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ProvenanceError("extraction_confidence must be numeric.")
            if not math.isfinite(v) or v < 0.0 or v > 1.0:
                raise ProvenanceError(f"extraction_confidence must be a finite float in [0.0, 1.0], got {v}")
            v = float(v)
        return v

    @field_validator("reviewed_at_utc")
    @classmethod
    def validate_reviewed_at_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is not None:
            if v.tzinfo is None or v.utcoffset() is None:
                raise ProvenanceError(f"Timestamp {v} must be timezone-aware (e.g. timezone.utc). Naive datetimes are prohibited.")
        return v


class GraphProvenance(BaseModel):
    """File-level forensic metadata for an ingested process graph preserving all 4 taxonomy axes."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_file_name: str
    file_sha256: str
    container_format: ContainerFormat
    input_representation: InputRepresentation
    information_type: InformationType = InformationType.PROCESS_SPECIFICATION
    processing_route: ProcessingRoute = ProcessingRoute.SPECIFICATION_ANALYTICS
    ingested_at_utc: datetime
    extractor_engine_version: str

    @field_validator("source_file_name", "extractor_engine_version")
    @classmethod
    def validate_non_blank_strings(cls, v: str, info) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ProvenanceError(f"Field '{info.field_name}' must be a non-empty string.")
        return v.strip()

    @field_validator("file_sha256")
    @classmethod
    def validate_sha256(cls, v: str) -> str:
        if not isinstance(v, str):
            raise ProvenanceError(f"file_sha256 must be a string, got {type(v).__name__}")
        v = v.strip().lower()
        if not _SHA256_HEX_PATTERN.match(v):
            raise ProvenanceError(
                f"file_sha256 must be a valid 64-character hexadecimal SHA-256 digest, got '{v}'"
            )
        return v

    @field_validator("ingested_at_utc")
    @classmethod
    def validate_ingested_at_utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ProvenanceError(f"ingested_at_utc ({v}) must be a timezone-aware UTC datetime.")
        return v
