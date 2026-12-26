"""Bottleneck ranking with its uncertainty, and evidence-linked findings in plain language."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.ontology import describe

RESAMPLES, SEED = 200, 42


def _with_waits(events: pd.DataFrame) -> pd.DataFrame:
    data = events.dropna(subset=["case_id", "activity", "duration_minutes"]).copy()
    data = data.sort_values(["case_id", "start_time"], kind="stable")
    gap = data["start_time"] - data.groupby("case_id", sort=False)["end_time"].shift()
    data["wait_minutes"] = (gap.dt.total_seconds() / 60).clip(lower=0).fillna(0.0)
    return data


def ranking(events: pd.DataFrame) -> list[dict]:
    """Operations by the minutes they cost an average order: the work plus the wait before it.

    The interval and "first place" share come from resampling whole orders, so they say
    how much the ranking depends on which orders happen to be in the log.
    """
    data = _with_waits(events)
    data["cost"] = data["duration_minutes"] + data["wait_minutes"]
    table = data.pivot_table(index="case_id", columns="activity", values="cost", aggfunc="sum", fill_value=0.0)
    names = [str(c) for c in table.columns]
    matrix = table.to_numpy(float)
    orders = len(matrix)
    rng = np.random.default_rng(SEED)
    means = np.array([rng.multinomial(orders, np.full(orders, 1 / orders)) @ matrix / orders for _ in range(RESAMPLES)])
    wins = np.bincount(means.argmax(axis=1), minlength=len(names)) / RESAMPLES
    low, high = np.percentile(means, [2.5, 97.5], axis=0)
    cost = matrix.mean(axis=0)
    total = cost.sum()
    grouped = data.groupby("activity", sort=False)
    rows = []
    for at in np.argsort(-cost):
        name = names[at]
        group = grouped.get_group(table.columns[at])
        duration = group["duration_minutes"]
        classes = group["value_classification"].mode() if "value_classification" in group else []
        rows.append({
            "rank": len(rows) + 1, "operation": name, "category": describe(name)["category"],
            "minutes_per_order": float(cost[at]), "low": float(low[at]), "high": float(high[at]),
            "share_pct": float(cost[at] / total * 100) if total else 0.0,
            "first_place_pct": float(wins[at] * 100),
            "median_minutes": float(duration.median()), "median_wait_minutes": float(group["wait_minutes"].median()),
            "mean_wait_minutes": float(group["wait_minutes"].mean()), "mean_minutes": float(duration.mean()),
            "cv_pct": float(duration.std() / duration.mean() * 100) if len(duration) > 1 and duration.mean() else None,
            "repeats_per_order": float(len(group) / group["case_id"].nunique()),
            "events": int(len(group)), "orders": int(group["case_id"].nunique()),
            "value_class": str(classes[0]) if len(classes) else "UNKNOWN",
        })
    return rows


def _span(minutes: float) -> str:
    if minutes < 120:
        return f"{minutes:.1f} minutes"
    return f"{minutes / 60:.1f} hours" if minutes < 2880 else f"{minutes / 1440:.1f} days"


def _confidence(row: dict, orders: int) -> str:
    if orders < 30 or row["events"] < 20:
        return "Low"
    return "High" if row["first_place_pct"] >= 90 or row["events"] >= 100 else "Medium"


def recommendations(rows: list[dict], orders: int) -> list[dict]:
    """What to look at, for the operations that cost the most. Every item carries its evidence."""
    found = []

    def add(row, action, evidence):
        found.append({"operation": row["operation"], "action": action, "evidence": evidence,
                      "confidence": _confidence(row, orders)})

    for row in rows[:5]:
        if row["mean_wait_minutes"] > row["mean_minutes"]:
            add(row, "Find out why orders wait before this step: capacity, batching, priority rules or shift times.",
                f"Orders wait {row['mean_wait_minutes']:.1f} min on average before {row['minutes_per_order']:.1f} "
                f"min per order are spent here; the work itself averages {row['mean_minutes']:.1f} min.")
        elif row["rank"] <= 3:
            add(row, "Study the method and the machine time at this step before anything else.",
                f"It takes {row['share_pct']:.0f}% of the recorded time per order (rank {row['rank']}).")
        if row["cv_pct"] is not None and row["cv_pct"] >= 50 and row["events"] >= 20:
            add(row, "Check for mixed products, machines or interruptions, then set a standard work method.",
                f"Processing time varies widely: CV {row['cv_pct']:.0f}% over {row['events']} events.")
        if row["repeats_per_order"] > 1.2:
            add(row, "Check whether the repeats are planned passes or rework.",
                f"It occurs {row['repeats_per_order']:.1f} times per order that visits it.")
        if row["value_class"] == "NVA":
            add(row, "See whether this step can be removed or combined.", "It is classified as non-value-adding.")
        if row["value_class"] == "UNKNOWN" and row["rank"] <= 3:
            add(row, "Decide whether this step adds value, so that cycle efficiency can be calculated.",
                "No value class is recorded for it.")
    return found


def summary(events: pd.DataFrame, rows: list[dict], rejected: int) -> list[str]:
    data = _with_waits(events)
    orders = data["case_id"].nunique()
    work, wait = data["duration_minutes"].sum(), data["wait_minutes"].sum()
    span = data.groupby("case_id").agg(first=("start_time", "min"), last=("end_time", "max"))
    lead = (span["last"] - span["first"]).dt.total_seconds() / 60
    text = [f"The log covers {orders} orders, {len(data)} recorded steps and {data['activity'].nunique()} operations. "
            f"The median order takes {_span(lead.median())} from its first start to its last end."]
    if work + wait:
        text.append(f"Of the recorded time, {work / (work + wait):.0%} is processing and {wait / (work + wait):.0%} "
                    "is gaps between steps. Gaps include nights and breaks unless the log excludes them.")
    if rows:
        top = rows[0]
        sure = (f"It stayed first in {top['first_place_pct']:.0f}% of {RESAMPLES} resamples of the orders."
                if len(rows) > 1 else "")
        text.append(f"{top['operation']} costs an average order the most: {_span(top['minutes_per_order'])} "
                    f"(95% interval {_span(top['low'])} to {_span(top['high'])}), counting the wait before it. {sure}")
    unknown = sum(r["value_class"] == "UNKNOWN" for r in rows)
    if unknown:
        text.append(f"{unknown} of {len(rows)} operations have no value class, so value-added figures are incomplete.")
    if rejected:
        text.append(f"{rejected} rows were rejected for data-quality reasons and are not in these figures.")
    return text
