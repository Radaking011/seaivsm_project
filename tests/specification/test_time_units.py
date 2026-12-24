"""Tests for time unit conversions and scalar normalization."""

import math
import pytest
from src.specification.enums import TimeScaleUnit
from src.specification.exceptions import TimingValidationError, UnitConversionError
from src.specification.time_units import convert_time_units, normalize_to_seconds


def test_normalize_to_seconds_valid():
    """Verify conversion to canonical seconds across all units."""
    assert normalize_to_seconds(10, TimeScaleUnit.SECONDS) == 10.0
    assert normalize_to_seconds(5.5, TimeScaleUnit.MINUTES) == 330.0
    assert normalize_to_seconds(2, TimeScaleUnit.HOURS) == 7200.0
    assert normalize_to_seconds(1, TimeScaleUnit.DAYS) == 86400.0
    assert normalize_to_seconds(0, TimeScaleUnit.MINUTES) == 0.0


def test_convert_time_units_round_trip():
    """Verify deterministic conversions across units."""
    # Hours to minutes
    assert convert_time_units(2.5, TimeScaleUnit.HOURS, TimeScaleUnit.MINUTES) == 150.0
    # Minutes to hours
    assert convert_time_units(150.0, TimeScaleUnit.MINUTES, TimeScaleUnit.HOURS) == 2.5
    # Days to hours
    assert convert_time_units(0.5, TimeScaleUnit.DAYS, TimeScaleUnit.HOURS) == 12.0
    # Seconds to days
    assert convert_time_units(86400, TimeScaleUnit.SECONDS, TimeScaleUnit.DAYS) == 1.0
    # Identity conversion
    assert convert_time_units(42.0, TimeScaleUnit.MINUTES, TimeScaleUnit.MINUTES) == 42.0


def test_timing_rejection_negative():
    """Verify that negative timings are strictly rejected."""
    with pytest.raises(TimingValidationError, match="must be non-negative"):
        normalize_to_seconds(-0.001, TimeScaleUnit.SECONDS)

    with pytest.raises(TimingValidationError, match="must be non-negative"):
        convert_time_units(-10.0, TimeScaleUnit.MINUTES, TimeScaleUnit.HOURS)


def test_timing_rejection_nan_and_inf():
    """Verify NaN and infinity are strictly rejected."""
    with pytest.raises(TimingValidationError, match="must be finite"):
        normalize_to_seconds(float("nan"), TimeScaleUnit.MINUTES)

    with pytest.raises(TimingValidationError, match="must be finite"):
        normalize_to_seconds(float("inf"), TimeScaleUnit.SECONDS)

    with pytest.raises(TimingValidationError, match="must be finite"):
        normalize_to_seconds(float("-inf"), TimeScaleUnit.HOURS)


def test_timing_rejection_non_numeric():
    """Verify non-numeric types (strings, booleans) are rejected."""
    with pytest.raises(TimingValidationError, match="must be a numeric"):
        normalize_to_seconds("10", TimeScaleUnit.MINUTES)

    with pytest.raises(TimingValidationError, match="must be a numeric"):
        normalize_to_seconds(True, TimeScaleUnit.SECONDS)  # Booleans are subclasses of int


def test_invalid_unit_rejection():
    """Verify unsupported time units raise UnitConversionError."""
    with pytest.raises(UnitConversionError):
        normalize_to_seconds(10, "LIGHTYEARS")  # type: ignore
