"""Domain exceptions for specification ingestion and canonical bridge."""

from src.specification.exceptions import SpecificationError


class IngestionError(SpecificationError):
    """Base exception for all specification ingestion and parsing errors."""
    pass


class FormatDetectionError(IngestionError):
    """Raised when an input format cannot be detected, is unsupported, or is ambiguous."""
    pass


class ExtractionError(IngestionError):
    """Raised when an intermediate extraction bundle contains blocking errors."""
    pass


class MappingError(IngestionError):
    """Raised when an extraction bundle cannot be mapped to a canonical ProcessGraph."""
    pass
