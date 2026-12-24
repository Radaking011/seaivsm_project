"""Statistical Analysis Engine for SE-AI-VSM.

Provides activity-level descriptive statistics, dispersion metrics,
coefficient of variation, and IQR-based outlier detection for process
mining event logs.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Project reporting safeguard: Minimum sample size required to infer IQR dispersion
# and evaluate Tukey outlier boundaries. This threshold is a defensive project
# reporting policy to prevent spurious quartile derivation on small samples, not
# a universal statistical law.
MIN_OBSERVATIONS_FOR_IQR: int = 4

STATISTICAL_METRIC_COLUMNS = [
    "activity",
    "event_count",
    "mean_duration_minutes",
    "median_duration_minutes",
    "standard_deviation_minutes",
    "minimum_duration_minutes",
    "maximum_duration_minutes",
    "q1_duration_minutes",
    "q3_duration_minutes",
    "iqr_duration_minutes",
    "coefficient_of_variation_pct",
    "outlier_count",
    "outlier_percentage",
    "sample_sufficiency_status",
]


def detect_iqr_outliers(series: pd.Series) -> Tuple[float, float, pd.Series]:
    """Calculate IQR boundaries and identify potential outlier observations.

    Uses Tukey's IQR rule:
        IQR = Q3 - Q1
        Lower Boundary = Q1 - 1.5 * IQR
        Upper Boundary = Q3 + 1.5 * IQR

    An observation is flagged as an outlier if it lies strictly below the
    lower boundary or strictly above the upper boundary.

    Reporting Safeguard Policy:
        When the number of valid observations is below MIN_OBSERVATIONS_FOR_IQR (n < 4),
        dispersion metrics cannot be meaningfully inferred. The engine returns NaN
        for lower and upper boundaries and an all-False mask rather than producing
        misleading zero-outlier claims. Note: This threshold is a project reporting
        safeguard, not a universal statistical law.

    Args:
        series: Cleaned numeric pandas Series of durations.

    Returns:
        Tuple[float, float, pd.Series]:
            - lower_boundary: Lower threshold for outliers (NaN if n < 4)
            - upper_boundary: Upper threshold for outliers (NaN if n < 4)
            - outlier_mask: Boolean Series where True indicates an outlier
    """
    if series.empty:
        return np.nan, np.nan, pd.Series(dtype=bool, index=series.index)

    numeric_series = pd.to_numeric(series, errors="coerce")
    valid_series = numeric_series[numeric_series.notna() & (numeric_series >= 0)]

    if len(valid_series) < MIN_OBSERVATIONS_FOR_IQR:
        return np.nan, np.nan, pd.Series(False, index=series.index)

    q1 = float(valid_series.quantile(0.25))
    q3 = float(valid_series.quantile(0.75))
    iqr = float(q3 - q1)

    lower_boundary = q1 - 1.5 * iqr
    upper_boundary = q3 + 1.5 * iqr

    outlier_mask = (numeric_series < lower_boundary) | (numeric_series > upper_boundary)
    outlier_mask = outlier_mask.fillna(False).astype(bool)
    return lower_boundary, upper_boundary, outlier_mask


def calculate_series_statistics(series: pd.Series) -> dict[str, Any]:
    """Compute descriptive statistics and IQR outlier metrics for a single duration series.

    Safely filters out missing (NaN), non-numeric, and negative values without
    silently coercing them to zero, preventing false statistical skew.

    Reporting Safeguard Policy:
        - When n = 1: mean and median are preserved, sample variance (ddof=1), CV,
          Q1, Q3, IQR, and outliers evaluate to NaN with status 'Insufficient observations (n < 4)'.
        - When n in {2, 3}: sample variance and CV are calculated, while Q1, Q3, IQR,
          and outlier counts evaluate to NaN with status 'Insufficient observations (n < 4)'.
        - When n >= 4: full descriptive and Tukey IQR dispersion metrics are calculated
          with status 'Sufficient observations (n >= 4)'.
        Note: The n >= 4 threshold is a project reporting safeguard, not a universal law.

    Args:
        series: Pandas Series representing activity durations in minutes.

    Returns:
        dict[str, Any]: Dictionary containing descriptive statistics.
    """
    # Coerce non-numeric to NaN without silently treating them as 0
    numeric_series = pd.to_numeric(series, errors="coerce")
    valid_series = numeric_series[numeric_series.notna() & (numeric_series >= 0)]

    count = int(len(valid_series))

    if count == 0:
        return {
            "event_count": 0,
            "mean_duration_minutes": np.nan,
            "median_duration_minutes": np.nan,
            "standard_deviation_minutes": np.nan,
            "minimum_duration_minutes": np.nan,
            "maximum_duration_minutes": np.nan,
            "q1_duration_minutes": np.nan,
            "q3_duration_minutes": np.nan,
            "iqr_duration_minutes": np.nan,
            "coefficient_of_variation_pct": np.nan,
            "outlier_count": np.nan,
            "outlier_percentage": np.nan,
            "sample_sufficiency_status": "Insufficient observations (n < 4)",
        }

    mean_val = float(valid_series.mean())
    median_val = float(valid_series.median())
    min_val = float(valid_series.min())
    max_val = float(valid_series.max())

    if count >= 2:
        std_val = float(valid_series.std(ddof=1))
        # Handle zero or negative means safely to prevent division by zero
        if mean_val != 0 and not np.isnan(std_val):
            cv_val = float((std_val / mean_val) * 100.0)
        else:
            cv_val = np.nan
    else:
        # Single observation: sample variance (ddof=1) is undefined
        std_val = np.nan
        cv_val = np.nan

    # Sample-size gating for quartiles, IQR, and Tukey outlier detection
    if count >= MIN_OBSERVATIONS_FOR_IQR:
        q1_val = float(valid_series.quantile(0.25))
        q3_val = float(valid_series.quantile(0.75))
        iqr_val = float(q3_val - q1_val)
        _, _, outlier_mask = detect_iqr_outliers(valid_series)
        outlier_count: Any = int(outlier_mask.sum())
        outlier_pct: Any = float((outlier_count / count) * 100.0)
        status_str = "Sufficient observations (n >= 4)"
    else:
        q1_val = np.nan
        q3_val = np.nan
        iqr_val = np.nan
        outlier_count = np.nan
        outlier_pct = np.nan
        status_str = "Insufficient observations (n < 4)"

    return {
        "event_count": count,
        "mean_duration_minutes": mean_val,
        "median_duration_minutes": median_val,
        "standard_deviation_minutes": std_val,
        "minimum_duration_minutes": min_val,
        "maximum_duration_minutes": max_val,
        "q1_duration_minutes": q1_val,
        "q3_duration_minutes": q3_val,
        "iqr_duration_minutes": iqr_val,
        "coefficient_of_variation_pct": cv_val,
        "outlier_count": outlier_count,
        "outlier_percentage": outlier_pct,
        "sample_sufficiency_status": status_str,
    }


def calculate_activity_statistics(df: pd.DataFrame) -> pd.DataFrame:
    """Perform activity-level descriptive statistical analysis on an event log.

    Calculates sample size, measures of central tendency (mean, median),
    dispersion (sample standard deviation, min, max, IQR), relative variability
    (coefficient of variation), and IQR outlier counts and percentages.

    Invalid values (missing, non-numeric, negative) are filtered out per activity
    rather than being silently coerced to zero, avoiding distortion of mean or dispersion.

    Args:
        df: DataFrame containing at least 'activity' and 'duration_minutes' columns.

    Returns:
        pd.DataFrame: Table with one row per activity containing the 12 statistical metrics.

    Raises:
        ValueError: If 'activity' or 'duration_minutes' columns are missing.
    """
    required_cols = {"activity", "duration_minutes"}
    missing_cols = required_cols - set(df.columns)
    if missing_cols:
        raise ValueError(
            f"Input DataFrame is missing required column(s): {', '.join(sorted(missing_cols))}"
        )

    if df.empty:
        return pd.DataFrame(columns=STATISTICAL_METRIC_COLUMNS)

    rows: list[dict[str, Any]] = []

    # Group by activity preserving order of appearance
    for activity_name, group in df.groupby("activity", as_index=False, sort=False):
        # Extract activity name from groupby (scalar if string)
        act_str = str(activity_name[0] if isinstance(activity_name, tuple) else activity_name)
        stats = calculate_series_statistics(group["duration_minutes"])
        row = {"activity": act_str, **stats}
        rows.append(row)

    result_df = pd.DataFrame(rows, columns=STATISTICAL_METRIC_COLUMNS)
    return result_df


# Backward-compatible alias
compute_activity_statistics = calculate_activity_statistics


if __name__ == "__main__":
    from src.synthetic_data import generate_synthetic_events

    print("=" * 80)
    print("SE-AI-VSM Activity Statistical Analysis Engine")
    print("=" * 80)

    sample_df = generate_synthetic_events(number_of_orders=120, seed=42)
    stats_df = calculate_activity_statistics(sample_df)

    pd.set_option("display.max_columns", None)
    pd.set_option("display.width", 1000)
    print("\nDescriptive Statistics & Outlier Metrics by Activity:")
    print(stats_df.round(2).to_string(index=False))
