"""Discrete-event simulation (SimPy) of orders queueing for limited resources.

Both the current and the changed case are simulated the same way, so their difference
is due to the changes. Nothing here is a factory measurement.
"""

from __future__ import annotations

import numpy as np
import simpy

SEED, REPLICATIONS, MAX_JOBS, WARM_UP = 42, 10, 300, 50


def _run(steps: list[dict], interval: float, jobs: int, seed: int) -> dict:
    env = simpy.Environment()
    rng = np.random.default_rng(seed)
    machines = [simpy.Resource(env, capacity=s["resources"]) for s in steps]
    busy, waited, leads, finished = [0.0] * len(steps), [0.0] * len(steps), [], []

    def order(number: int):
        arrived = env.now
        for at, step in enumerate(steps):
            # A step is not on every order's route, and some are done more than once.
            rate = step.get("visits", 1.0)
            for _ in range(int(rate) + (rng.random() < rate % 1)):
                queued = env.now
                with machines[at].request() as turn:
                    yield turn
                    duration = float(rng.choice(step["durations"])) * step["factor"]
                    if number >= WARM_UP:
                        waited[at] += env.now - queued
                    yield env.timeout(duration)
                    busy[at] += duration
        if number >= WARM_UP:
            leads.append(env.now - arrived)
        finished.append(env.now)

    def release():
        for number in range(jobs + WARM_UP):
            env.process(order(number))
            yield env.timeout(interval)

    env.process(release())
    env.run()
    end = max(finished)
    return {"lead": float(np.mean(leads)), "wait": [w / jobs for w in waited],
            "utilisation": [busy[i] / (end * steps[i]["resources"]) for i in range(len(steps))]}


def simulate(steps: list[dict], available_minutes: float, demand_units: float) -> dict:
    """``steps``: activity, durations (observed minutes), resources, factor (1 = unchanged)
    and visits (how often an average order goes there, 1 if not given)."""
    if not steps or available_minutes <= 0 or demand_units <= 0:
        raise ValueError("Steps, available minutes and demand are all needed.")
    interval = available_minutes / demand_units
    runs = [_run(steps, interval, MAX_JOBS, SEED + i) for i in range(REPLICATIONS)]
    leads = np.array([r["lead"] for r in runs])
    half = 2.262 * leads.std(ddof=1) / np.sqrt(len(leads))  # t for 10 replications
    rows = []
    for at, step in enumerate(steps):
        mean = float(np.mean(step["durations"])) * step["factor"]
        # What the step needs against what it has: above 100% the queue grows without limit.
        visits = step.get("visits", 1.0)
        load = mean * visits / (interval * step["resources"]) * 100
        rows.append({"activity": step["activity"], "resources": step["resources"], "cycle_minutes": mean,
                     "visits_per_order": visits,
                     "capacity_per_shift": float(step["resources"] * available_minutes / (mean * visits))
                     if mean and visits else None,
                     "load_pct": load, "utilisation_pct": float(np.mean([r["utilisation"][at] for r in runs]) * 100),
                     "queue_wait_minutes": float(np.mean([r["wait"][at] for r in runs]))})
    over = [r["activity"] for r in rows if r["load_pct"] > 100]
    busiest = max(rows, key=lambda r: r["load_pct"])
    return {"lead_minutes": float(leads.mean()), "lead_low": float(leads.mean() - half),
            "lead_high": float(leads.mean() + half), "release_interval_minutes": interval, "steps": rows,
            "constraint": busiest["activity"], "overloaded": over}
