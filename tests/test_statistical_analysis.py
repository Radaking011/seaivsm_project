"""Unit tests for the Statistical Analysis Engine."""

import math
import unittest

import numpy as np
import pandas as pd

from src.statistical_analysis import (
    calculate_activity_statistics,
    calculate_series_statistics,
    detect_iqr_outliers,
)


class TestStatisticalAnalysis(unittest.TestCase):
    """Test suite covering activity descriptive statistics and IQR outlier detection."""

    def test_small_known_dataset(self) -> None:
        """Test calculation accuracy on a small, hand-verifiable dataset."""
        df = pd.DataFrame({
            "activity": ["CNC Setup"] * 5,
            "duration_minutes": [10.0, 20.0, 30.0, 40.0, 50.0],
        })

        result = calculate_activity_statistics(df)
        self.assertEqual(len(result), 1)

        row = result.iloc[0]
        self.assertEqual(row["activity"], "CNC Setup")
        self.assertEqual(row["event_count"], 5)
        self.assertAlmostEqual(row["mean_duration_minutes"], 30.0)
        self.assertAlmostEqual(row["median_duration_minutes"], 30.0)
        self.assertAlmostEqual(row["minimum_duration_minutes"], 10.0)
        self.assertAlmostEqual(row["maximum_duration_minutes"], 50.0)
        self.assertAlmostEqual(row["q1_duration_minutes"], 20.0)
        self.assertAlmostEqual(row["q3_duration_minutes"], 40.0)
        self.assertAlmostEqual(row["iqr_duration_minutes"], 20.0)

        # Sample standard deviation (ddof=1) of [10, 20, 30, 40, 50] is sqrt(250) ~ 15.811388
        expected_std = float(np.std([10, 20, 30, 40, 50], ddof=1))
        self.assertAlmostEqual(row["standard_deviation_minutes"], expected_std, places=5)

        # CV = (std / mean) * 100
        expected_cv = (expected_std / 30.0) * 100.0
        self.assertAlmostEqual(row["coefficient_of_variation_pct"], expected_cv, places=5)

        # Lower bound = 20 - 1.5 * 20 = -10, Upper bound = 40 + 1.5 * 20 = 70
        # All values fall within [-10, 70], so zero outliers
        self.assertEqual(row["outlier_count"], 0)
        self.assertAlmostEqual(row["outlier_percentage"], 0.0)

    def test_outlier_detection_iqr(self) -> None:
        """Test that IQR correctly flags values strictly outside [Q1 - 1.5*IQR, Q3 + 1.5*IQR]."""
        # 7 tightly clustered values and 1 extreme high outlier (100.0)
        df = pd.DataFrame({
            "activity": ["CNC Machining"] * 8,
            "duration_minutes": [10.0, 11.0, 10.5, 12.0, 11.5, 10.0, 11.0, 100.0],
        })

        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 8)
        self.assertEqual(row["outlier_count"], 1)
        self.assertAlmostEqual(row["outlier_percentage"], (1 / 8) * 100.0)

        # Test direct detect_iqr_outliers helper function
        s = pd.Series([10.0, 11.0, 10.5, 12.0, 11.5, 10.0, 11.0, 100.0])
        lower_b, upper_b, mask = detect_iqr_outliers(s)
        self.assertTrue(mask.iloc[-1])  # 100.0 is an outlier
        self.assertFalse(mask.iloc[0])  # 10.0 is not
        self.assertEqual(mask.sum(), 1)

    def test_single_observation_activity(self) -> None:
        """Test safe handling when an activity has only 1 observation (ddof=1 undefined, n < 4 safeguard)."""
        df = pd.DataFrame({
            "activity": ["Inspection"],
            "duration_minutes": [42.0],
        })

        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 1)
        self.assertAlmostEqual(row["mean_duration_minutes"], 42.0)
        self.assertAlmostEqual(row["median_duration_minutes"], 42.0)
        self.assertAlmostEqual(row["minimum_duration_minutes"], 42.0)
        self.assertAlmostEqual(row["maximum_duration_minutes"], 42.0)

        # Standard deviation and CV must be NaN for a single sample (ddof=1)
        self.assertTrue(math.isnan(row["standard_deviation_minutes"]))
        self.assertTrue(math.isnan(row["coefficient_of_variation_pct"]))

        # For n=1 (< 4), quartiles, IQR, and outliers must be NaN under project safeguard
        self.assertTrue(math.isnan(row["q1_duration_minutes"]))
        self.assertTrue(math.isnan(row["q3_duration_minutes"]))
        self.assertTrue(math.isnan(row["iqr_duration_minutes"]))
        self.assertTrue(math.isnan(row["outlier_count"]))
        self.assertTrue(math.isnan(row["outlier_percentage"]))
        self.assertEqual(row["sample_sufficiency_status"], "Insufficient observations (n < 4)")

    def test_invalid_and_missing_durations(self) -> None:
        """Test that missing, non-numeric, and negative durations are filtered, not treated as 0."""
        df = pd.DataFrame({
            "activity": ["Deburring"] * 6,
            "duration_minutes": [15.0, None, "bad_input", -10.0, np.nan, 25.0],
        })

        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        # Only 15.0 and 25.0 are valid observations (n = 2)
        self.assertEqual(row["event_count"], 2)
        # If invalid values were treated as 0, mean would be (15+0+0+0+0+25)/6 = 6.67
        # Correctly ignoring invalid values yields mean = 20.0
        self.assertAlmostEqual(row["mean_duration_minutes"], 20.0)
        self.assertAlmostEqual(row["median_duration_minutes"], 20.0)
        self.assertAlmostEqual(row["minimum_duration_minutes"], 15.0)
        self.assertAlmostEqual(row["maximum_duration_minutes"], 25.0)

        expected_std = float(np.std([15.0, 25.0], ddof=1))
        self.assertAlmostEqual(row["standard_deviation_minutes"], expected_std, places=5)
        # n = 2 < 4, so outliers are NaN and status is Insufficient
        self.assertTrue(math.isnan(row["outlier_count"]))
        self.assertTrue(math.isnan(row["iqr_duration_minutes"]))
        self.assertEqual(row["sample_sufficiency_status"], "Insufficient observations (n < 4)")

    def test_zero_mean_safe_handling(self) -> None:
        """Test that a zero mean does not cause a division by zero error in CV calculation."""
        df = pd.DataFrame({
            "activity": ["ZeroTest"] * 3,
            "duration_minutes": [0.0, 0.0, 0.0],
        })

        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 3)
        self.assertAlmostEqual(row["mean_duration_minutes"], 0.0)
        self.assertAlmostEqual(row["standard_deviation_minutes"], 0.0)
        # CV must be NaN rather than crashing with ZeroDivisionError
        self.assertTrue(math.isnan(row["coefficient_of_variation_pct"]))

    def test_empty_dataframe(self) -> None:
        """Test that an empty DataFrame returns an empty result DataFrame with proper columns."""
        df = pd.DataFrame(columns=["activity", "duration_minutes"])
        result = calculate_activity_statistics(df)
        self.assertTrue(result.empty)
        self.assertIn("activity", result.columns)
        self.assertIn("mean_duration_minutes", result.columns)
        self.assertIn("outlier_count", result.columns)

    def test_missing_required_columns(self) -> None:
        """Test that missing required columns raise a descriptive ValueError."""
        with self.assertRaises(ValueError):
            calculate_activity_statistics(pd.DataFrame({"wrong_col": [1, 2, 3]}))

    def test_activity_with_all_invalid_values(self) -> None:
        """Test an activity where all values are invalid or NaN."""
        df = pd.DataFrame({
            "activity": ["InvalidActivity"] * 3,
            "duration_minutes": [None, "error", -99.0],
        })

        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 0)
        self.assertTrue(math.isnan(row["mean_duration_minutes"]))
        self.assertTrue(math.isnan(row["standard_deviation_minutes"]))
        self.assertTrue(math.isnan(row["outlier_count"]))
        self.assertTrue(math.isnan(row["outlier_percentage"]))
        self.assertEqual(row["sample_sufficiency_status"], "Insufficient observations (n < 4)")

    def test_sample_size_safeguards_n1_n2_n3(self) -> None:
        """Test n=1, n=2, n=3 cases under sample size safeguard (MIN_OBSERVATIONS_FOR_IQR = 4).

        Verifies that:
        - Mean, median, min, max are computed for all n >= 1.
        - Sample std (ddof=1) and CV are NaN for n=1, but validly computed for n=2 and n=3.
        - Quartiles (Q1, Q3), IQR, outlier count, outlier percentage are NaN for n < 4.
        - sample_sufficiency_status is 'Insufficient observations (n < 4)'.
        """
        for n, vals in [(1, [25.0]), (2, [20.0, 30.0]), (3, [10.0, 20.0, 30.0])]:
            with self.subTest(sample_size=n):
                df = pd.DataFrame({
                    "activity": [f"Act_N{n}"] * n,
                    "duration_minutes": vals,
                })
                result = calculate_activity_statistics(df)
                row = result.iloc[0]

                self.assertEqual(row["event_count"], n)
                self.assertAlmostEqual(row["mean_duration_minutes"], float(np.mean(vals)))
                self.assertAlmostEqual(row["median_duration_minutes"], float(np.median(vals)))
                self.assertAlmostEqual(row["minimum_duration_minutes"], min(vals))
                self.assertAlmostEqual(row["maximum_duration_minutes"], max(vals))

                if n == 1:
                    self.assertTrue(math.isnan(row["standard_deviation_minutes"]))
                    self.assertTrue(math.isnan(row["coefficient_of_variation_pct"]))
                else:
                    self.assertFalse(math.isnan(row["standard_deviation_minutes"]))
                    self.assertFalse(math.isnan(row["coefficient_of_variation_pct"]))

                self.assertTrue(math.isnan(row["q1_duration_minutes"]))
                self.assertTrue(math.isnan(row["q3_duration_minutes"]))
                self.assertTrue(math.isnan(row["iqr_duration_minutes"]))
                self.assertTrue(math.isnan(row["outlier_count"]))
                self.assertTrue(math.isnan(row["outlier_percentage"]))
                self.assertEqual(row["sample_sufficiency_status"], "Insufficient observations (n < 4)")

    def test_sample_size_safeguards_n4(self) -> None:
        """Test n=4 meets the safeguard threshold and produces valid quartiles, IQR, and status."""
        df = pd.DataFrame({
            "activity": ["Act_N4"] * 4,
            "duration_minutes": [10.0, 20.0, 30.0, 40.0],
        })
        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 4)
        self.assertAlmostEqual(row["mean_duration_minutes"], 25.0)
        self.assertAlmostEqual(row["median_duration_minutes"], 25.0)
        self.assertFalse(math.isnan(row["q1_duration_minutes"]))
        self.assertFalse(math.isnan(row["q3_duration_minutes"]))
        self.assertFalse(math.isnan(row["iqr_duration_minutes"]))
        self.assertFalse(math.isnan(row["outlier_count"]))
        self.assertEqual(row["outlier_count"], 0)
        self.assertAlmostEqual(row["outlier_percentage"], 0.0)
        self.assertEqual(row["sample_sufficiency_status"], "Sufficient observations (n >= 4)")

    def test_sufficient_observations_genuine_outlier(self) -> None:
        """Test n >= 5 with a genuine extreme outlier correctly identifies it using 1.5*IQR."""
        # 10 observations centered around 20, plus one extreme outlier at 200.0
        durations = [19.0, 20.0, 21.0, 20.5, 19.5, 20.0, 20.2, 19.8, 20.1, 200.0]
        df = pd.DataFrame({
            "activity": ["Milling"] * len(durations),
            "duration_minutes": durations,
        })
        result = calculate_activity_statistics(df)
        row = result.iloc[0]

        self.assertEqual(row["event_count"], 10)
        self.assertEqual(row["sample_sufficiency_status"], "Sufficient observations (n >= 4)")
        self.assertFalse(math.isnan(row["iqr_duration_minutes"]))
        self.assertGreater(row["iqr_duration_minutes"], 0.0)
        self.assertEqual(row["outlier_count"], 1)
        self.assertAlmostEqual(row["outlier_percentage"], 10.0)


if __name__ == "__main__":
    unittest.main()
