"""Deterministic time unit normalization and conversion for manufacturing specifications.

Enforces zero-fabrication rules:
- No calendar timestamps are manufactured.
- Pure nominal scalar durations are converted deterministically to canonical seconds.
- Rejects non-finite values (NaN, +Inf, -Inf) and negative durations.
"""

import math
from typing import Union
from src.specification.enums import TimeScaleUnit
from src.specification.exceptions import TimingValidationError, UnitConversionError

# Multipliers to convert from declared unit to canonical SECONDS
_TO_SECONDS_FACTORS = {
    TimeScaleUnit.SECONDS: 1.0,
    TimeScaleUnit.MINUTES: 60.0,
    TimeScaleUnit.HOURS: 3600.0,
    TimeScaleUnit.DAYS: 86400.0,
}


def normalize_to_seconds(value: Union[int, float], unit: TimeScaleUnit) -> float:
    """Normalize a nominal time value into canonical seconds.
    
    Args:
        value: Numeric duration. Must be non-negative and finite.
        unit: The TimeScaleUnit of the declared value.
        
    Returns:
        Duration converted to seconds as a float.
        
    Raises:
        TimingValidationError: If value is non-numeric, NaN, infinite, or negative.
        UnitConversionError: If unit is unsupported.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TimingValidationError(f"Timing value must be a numeric float or int, got {type(value).__name__}: {value}")
    
    if not math.isfinite(value):
        raise TimingValidationError(f"Timing value must be finite (got {value})")
        
    if value < 0.0:
        raise TimingValidationError(f"Timing value must be non-negative (got {value})")
        
    if not isinstance(unit, TimeScaleUnit):
        try:
            unit = TimeScaleUnit(unit)
        except ValueError:
            raise UnitConversionError(f"Unsupported time scale unit: {unit}")
            
    factor = _TO_SECONDS_FACTORS.get(unit)
    if factor is None:
        raise UnitConversionError(f"Conversion factor missing for unit: {unit}")
        
    return float(value) * factor


def convert_time_units(
    value: Union[int, float],
    from_unit: TimeScaleUnit,
    to_unit: TimeScaleUnit
) -> float:
    """Convert a nominal duration from one TimeScaleUnit to another.
    
    Args:
        value: Numeric duration in `from_unit`.
        from_unit: Source time unit.
        to_unit: Destination time unit.
        
    Returns:
        Converted duration in `to_unit` as a float.
    """
    if from_unit == to_unit:
        # Fast path with validation
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
            normalize_to_seconds(value, from_unit)  # Trigger validation error
        return float(value)
        
    seconds = normalize_to_seconds(value, from_unit)
    
    if not isinstance(to_unit, TimeScaleUnit):
        try:
            to_unit = TimeScaleUnit(to_unit)
        except ValueError:
            raise UnitConversionError(f"Unsupported destination time scale unit: {to_unit}")
            
    to_factor = _TO_SECONDS_FACTORS.get(to_unit)
    if to_factor is None:
        raise UnitConversionError(f"Conversion factor missing for destination unit: {to_unit}")
        
    return seconds / to_factor
