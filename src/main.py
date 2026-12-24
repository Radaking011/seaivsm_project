"""Application Entry Point for SE-AI-VSM.

Coordinates manufacturing event log generation or ingestion, validation,
Lean value stream classification, KPI analysis, and summary report generation.
"""

import argparse
import sys
from pathlib import Path
from typing import Optional

from src.config import NUMBER_OF_ORDERS, OUTPUT_DIR, RAW_DATA_DIR, RANDOM_SEED
from src.ingestion import process_manufacturing_file
from src.metrics import calculate_activity_summary, calculate_order_metrics
from src.synthetic_data import generate_synthetic_events
from src.validation import validate_event_log


def run_pipeline(input_file: Optional[Path] = None) -> None:
    """Execute the SE-AI-VSM pipeline from an input file or synthetic generator."""
    RAW_DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if input_file is not None:
        print(f"[PIPELINE] Ingesting manufacturing process data from: {input_file.resolve()}")
        results = process_manufacturing_file(input_file)

        # Print validation summary
        print(results.summary_text())

        if not results.ingestion.is_success:
            print("[PIPELINE ERROR] Ingestion aborted due to validation failures.", file=sys.stderr)
            sys.exit(1)

        # Persist reports
        events_out = OUTPUT_DIR / "classified_events.csv"
        order_kpis_out = OUTPUT_DIR / "order_vsm_kpis.csv"
        plant_summary_out = OUTPUT_DIR / "plant_vsm_summary.csv"
        activity_stats_out = OUTPUT_DIR / "activity_statistics.csv"

        results.classified_events.to_csv(events_out, index=False)
        results.order_kpis.to_csv(order_kpis_out, index=False)
        results.plant_summary_df.to_csv(plant_summary_out, index=False)
        results.activity_statistics.to_csv(activity_stats_out, index=False)

        print("\n[PIPELINE SUCCESS] Artifacts generated in:", OUTPUT_DIR.resolve())
        print(f"  - Classified Events:     {events_out.name}")
        print(f"  - Order VSM KPIs:        {order_kpis_out.name}")
        print(f"  - Plant Summary:         {plant_summary_out.name}")
        print(f"  - Activity Statistics:   {activity_stats_out.name}")

    else:
        # Default baseline synthetic generation
        print(f"[PIPELINE] Generating synthetic baseline: {NUMBER_OF_ORDERS} orders (seed={RANDOM_SEED})...")
        events = generate_synthetic_events(
            number_of_orders=NUMBER_OF_ORDERS,
            seed=RANDOM_SEED,
        )

        errors = validate_event_log(events)
        if errors:
            print("[PIPELINE ERROR] DATA VALIDATION FAILED", file=sys.stderr)
            for error in errors:
                print(f"  - {error}", file=sys.stderr)
            sys.exit(1)

        raw_path = RAW_DATA_DIR / "synthetic_cnc_events.csv"
        events.to_csv(raw_path, index=False)

        order_metrics = calculate_order_metrics(events)
        activity_summary = calculate_activity_summary(events)

        order_metrics.to_csv(OUTPUT_DIR / "order_metrics.csv", index=False)
        activity_summary.to_csv(OUTPUT_DIR / "activity_summary.csv", index=False)

        print("[PIPELINE SUCCESS] SE-AI-VSM starter pipeline completed successfully.")
        print(f"  Orders: {events['case_id'].nunique()}")
        print(f"  Events: {len(events)}")
        print(f"  Raw event log: {raw_path}")
        print(f"  Reports: {OUTPUT_DIR}")
        print("\nActivity summary:")
        print(activity_summary.round(2).to_string(index=False))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SE-AI-VSM Manufacturing Value Stream Mapping Pipeline."
    )
    parser.add_argument(
        "-f", "--file",
        dest="input_file",
        type=Path,
        default=None,
        help="Path to CSV or Excel manufacturing process file to ingest and analyze.",
    )
    args = parser.parse_args()
    run_pipeline(input_file=args.input_file)


if __name__ == "__main__":
    main()
