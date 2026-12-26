"""Discover process models from the event log (PM4Py) and measure how well they fit it."""

from __future__ import annotations

from collections import Counter
from functools import partial

import numpy as np
import pandas as pd
import pm4py
import pm4py.util.constants

pm4py.util.constants.SHOW_PROGRESS_BAR = False
# Checking precision grows steeply with the number of operations; these limits keep it near a minute.
MAX_ORDERS, MAX_ACTIVITIES, SEED = 500, 15, 42
ALGORITHMS = {
    "Alpha miner": pm4py.discover_petri_net_alpha,
    "Heuristic miner": pm4py.discover_petri_net_heuristics,
    # Infrequent behaviour is filtered, or the model allows almost any order of steps.
    "Inductive miner": partial(pm4py.discover_petri_net_inductive, noise_threshold=0.2),
}


def _log(events: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    data = events.dropna(subset=["case_id", "activity", "start_time"])[["case_id", "activity", "start_time"]]
    data = data.astype({"case_id": str, "activity": str}).sort_values(["case_id", "start_time"], kind="stable")
    notes = []
    cases = data["case_id"].unique()
    if len(cases) > MAX_ORDERS:
        keep = np.random.default_rng(SEED).choice(cases, MAX_ORDERS, replace=False)
        data = data[data["case_id"].isin(keep)]
        notes.append(f"Discovery used a random sample of {MAX_ORDERS} of {len(cases)} orders.")
    return data, notes


def discover(events: pd.DataFrame) -> dict:
    data, notes = _log(events)
    counts = data["activity"].value_counts()
    if len(counts) > MAX_ACTIVITIES:
        keep = data["activity"].isin(counts.index[:MAX_ACTIVITIES])
        notes.append(f"Only the {MAX_ACTIVITIES} most frequent of {len(counts)} operations were mined "
                     f"({keep.mean():.0%} of the events).")
        data = data[keep]
    orders = data["case_id"].nunique()
    if orders < 2 or data["activity"].nunique() < 2:
        raise ValueError("Process discovery needs at least two orders and two operations.")

    traces = data.groupby("case_id", sort=False)["activity"].agg(tuple)
    variants = Counter(traces)
    follows: Counter = Counter()
    position: dict[str, list[int]] = {}
    for trace, count in variants.items():
        for i, activity in enumerate(trace):
            position.setdefault(activity, []).extend([i] * count)
        for pair in zip(trace, trace[1:]):
            follows[pair] += count

    formatted = pm4py.format_dataframe(data.rename(columns={"case_id": "case", "activity": "act", "start_time": "time"}),
                                       case_id="case", activity_key="act", timestamp_key="time")
    models = []
    for name, miner in ALGORITHMS.items():
        try:
            net, initial, final = miner(formatted)
            fitness = pm4py.fitness_token_based_replay(formatted, net, initial, final)
            precision = pm4py.precision_token_based_replay(formatted, net, initial, final)
            fit = float(fitness["log_fitness"])
            f_score = 2 * fit * precision / (fit + precision) if fit + precision else 0.0
            models.append({"algorithm": name, "fitness": round(fit, 3), "precision": round(float(precision), 3),
                           "f_score": round(f_score, 3), "places": len(net.places), "transitions": len(net.transitions),
                           "arcs": len(net.arcs), "fitting_orders_pct": round(float(fitness["percentage_of_fitting_traces"]), 1)})
        except Exception as exc:  # a miner can fail on a shape of log it cannot express
            models.append({"algorithm": name, "error": str(exc)[:200]})
    scored = [m for m in models if "f_score" in m]
    best = max(scored, key=lambda m: m["f_score"])["algorithm"] if scored else None

    nodes = sorted(position, key=lambda a: (np.mean(position[a]), a))
    return {
        "orders": int(orders), "events": int(len(data)), "models": models, "best": best,
        "nodes": [{"name": a, "count": len(position[a])} for a in nodes],
        "edges": [{"from": a, "to": b, "count": n} for (a, b), n in follows.most_common(80)],
        "variants": [{"sequence": " → ".join(t), "orders": n, "share_pct": round(n / orders * 100, 1)}
                     for t, n in variants.most_common(10)],
        "variant_count": len(variants),
        "notes": notes + ["Fitness: how much of the log the model can replay. Precision: how little else it allows. "
                          "A model mined from a log describes what happened, not what should happen."],
    }
