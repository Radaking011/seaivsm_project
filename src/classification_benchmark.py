"""Classification benchmark against independently reviewed labels.

Two files, filled by different work, joined only after predictions are made:

* ``events_evidence.csv`` - what shop-floor records say about each item (no labels);
* ``reference_labels.csv`` - the class a reviewer assigned, with their name and date.

The classifier is given the evidence file only. Without reviewed labels there is no
score: the result says NOT_EVALUATED.

The rule engine is the identified baseline; pass another ``predict`` to compare a model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from src.value_classification import DEFAULT_RULE_VERSION, ValueClassificationEngine

BENCHMARK_DIR = Path(__file__).resolve().parent.parent / "data" / "research" / "benchmark"
BASELINE_ID = f"rules-baseline-{DEFAULT_RULE_VERSION}"
# Facts a reviewer of shop-floor records can tick. These are the rule engine's inputs.
EVIDENCE_FLAGS = (
    "customer_spec_verified", "setup_verified", "edge_honing_specified", "standard_burr_removal",
    "standard_quality_gate", "protective_packaging", "store_issue_verified", "dispatch_verified",
    "admin_release_verified", "rework_validated", "routing_multipass", "authorized_adjustment",
    "unplanned_repeat", "sorting_containment", "custom_retail_paid", "post_rework_verified",
    "is_repeated_operation", "is_rework",
)
EVIDENCE_COLUMNS = ("item_id", "activity", "evidence_document", *EVIDENCE_FLAGS)
LABEL_COLUMNS = ("item_id", "expected_classification", "reviewer", "review_date", "review_status")
FORBIDDEN_IN_EVIDENCE = ("expected_classification", "label", "reference", "value_classification")


def predict_with_rules(evidence: pd.DataFrame) -> list[str]:
    """Baseline predictions, from the evidence table alone."""
    engine = ValueClassificationEngine()
    predictions = []
    for row in evidence.to_dict("records"):
        context = {flag: str(row.get(flag, "")).strip().lower() in ("1", "true", "yes", "y") for flag in EVIDENCE_FLAGS}
        # A fixed, valid interval: the rules only require that timing exists.
        event = {"activity": str(row["activity"]).strip(), "is_rework": context.pop("is_rework"),
                 "start_time": "2000-01-01 00:00:00", "end_time": "2000-01-01 00:01:00", "duration_minutes": 1.0}
        predictions.append(engine.evaluate_event(event, context).value_classification)
    return predictions


def reviewed_labels(labels: pd.DataFrame) -> pd.DataFrame:
    """Only labels that name their reviewer and are marked REVIEWED count."""
    if labels.empty:
        return labels
    text = labels.fillna("").astype(str).apply(lambda column: column.str.strip())
    keep = ((text["review_status"].str.upper() == "REVIEWED") & (text["reviewer"] != "")
            & text["expected_classification"].str.upper().isin(["VA", "NNVA", "NVA", "UNKNOWN"]))
    return text[keep].assign(expected_classification=lambda f: f["expected_classification"].str.upper())


def load_pairs(
    directory: Path = BENCHMARK_DIR,
    predict: Optional[Callable[[pd.DataFrame], list[str]]] = None,
) -> tuple[list[str], list[str]]:
    """(predicted, reference) for every item that has both evidence and a reviewed label."""
    evidence_file, label_file = directory / "events_evidence.csv", directory / "reference_labels.csv"
    if not (evidence_file.is_file() and label_file.is_file()):
        return [], []
    evidence = pd.read_csv(evidence_file, dtype=str, comment="#").fillna("")
    leaked = [c for c in evidence.columns if any(word in c.lower() for word in FORBIDDEN_IN_EVIDENCE)]
    if leaked:
        raise ValueError(f"The evidence file must not carry labels. Remove: {', '.join(leaked)}")
    labels = reviewed_labels(pd.read_csv(label_file, dtype=str, comment="#"))
    if evidence.empty or labels.empty:
        return [], []
    if evidence["item_id"].duplicated().any() or labels["item_id"].duplicated().any():
        raise ValueError("item_id must be unique in both benchmark files.")
    # Predict before the labels are joined.
    evidence = evidence.assign(predicted=(predict or predict_with_rules)(evidence))
    joined = evidence[["item_id", "predicted"]].merge(labels[["item_id", "expected_classification"]], on="item_id")
    return joined["predicted"].tolist(), joined["expected_classification"].tolist()
