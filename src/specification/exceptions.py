"""Domain exceptions for the SE-AI-VSM process-specification pipeline."""


class SpecificationError(Exception):
    """Base exception for all specification pipeline errors."""
    pass


class SpecificationValidationError(SpecificationError):
    """Raised when data contract validation fails on fields, types, or models."""
    pass


class IdentifierError(SpecificationValidationError):
    """Raised when node, edge, or graph identifiers are missing or blank."""
    pass


class TimingValidationError(SpecificationValidationError):
    """Raised when timing values are negative, non-finite (NaN/Inf), or improperly formatted."""
    pass


class UnitConversionError(SpecificationError):
    """Raised when a time unit conversion cannot be computed deterministically."""
    pass


class ProvenanceError(SpecificationValidationError):
    """Raised when provenance attributes (e.g. SHA-256 or UTC timestamp) are invalid."""
    pass
