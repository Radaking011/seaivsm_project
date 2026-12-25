"""A process described by a document: operations, but no production log.

Nothing is filled in. A time is either written in the document, typed by a user or
unavailable, and a total is only calculated when every input it needs is there.
"""

from __future__ import annotations

import re
from typing import Any, Optional

import pandas as pd

FROM_DOCUMENT = "FROM_DOCUMENT"
USER_PROVIDED = "USER_PROVIDED"
CALCULATED = "CALCULATED"
UNAVAILABLE = "UNAVAILABLE"
CLASSES = ("VA", "NNVA", "NVA")


def _numbers(steps: list[int]) -> str:
    return ", ".join(str(n) for n in steps)


def _total(value: Optional[float], missing: list[str]) -> dict[str, Any]:
    if missing:
        return {"value": None, "status": UNAVAILABLE, "reason": "; ".join(missing)}
    return {"value": round(value, 2), "status": CALCULATED, "reason": ""}


def steps_from_times(frame, activity: str, cycle: str, wait: str = "") -> tuple[list[dict], list[str]]:
    """One step per operation from a table of times that has no start or end timestamps.

    Times are averaged per operation, in the order the operations are first seen.
    A column named in seconds or hours is converted to minutes.
    """
    def minutes(column: str):
        name = column.lower()
        scale = 1 / 60 if "sec" in name else 60 if re.search(r"hour|hrs?(?![a-z])", name) else 1
        values = pd.to_numeric(frame[column], errors="coerce") * scale
        return values.where(values.abs() != float("inf"))

    names = frame[activity].astype("string").str.strip().replace("", pd.NA)
    cycles = minutes(cycle)
    used = names.notna() & (cycles > 0)
    if not used.any():
        raise ValueError(f"No row has both an operation in '{activity}' and a positive time in '{cycle}'.")
    waits = minutes(wait)[used] if wait else None
    steps = []
    for name, group in cycles[used].groupby(names[used], sort=False):
        known = None if waits is None else waits[group.index]
        known = None if known is None else known[known >= 0]
        steps.append({"name": str(name)[:500], "minutes": round(float(group.mean()), 4),
                      "wait": None if known is None or known.empty else round(float(known.mean()), 4), "rows": len(group)})
    if len(steps) > 200:
        raise ValueError(f"'{activity}' has {len(steps)} different values. Choose the column that names the operation.")
    notes = [f"Each step is the average of its rows: {int(used.sum())} rows, {len(steps)} operations.",
             "The file has no start or end times, so it does not say the order of the steps. They are listed as "
             "first seen: move them with the arrows, then update."]
    unnamed = [c for c in (cycle, wait) if c and not re.search(r"min|sec|hour|hrs?(?![a-z])", c.lower())]
    if unnamed:
        notes.append(f"No unit is named in {', '.join(repr(c) for c in unnamed)}, so the values are read as minutes.")
    if int((~used).sum()):
        notes.append(f"{int((~used).sum())} rows without an operation or a positive cycle time were left out.")
    return steps, notes


def assess(steps: list[dict], basis: str = "document") -> dict[str, Any]:
    """Operations with the status of each value, the totals that can be calculated, and warnings.

    Each step: name, code, cycle and wait (minutes or None), cycle_source
    ("document" or "user"), kind (VA/NNVA/NVA or "") and details.
    ``wait`` is the waiting before the step, so in a document the first step has none.
    With ``basis`` "step_times" the times are averages from a file, and the queue time
    recorded for the first step counts too.
    """
    from_file = basis == "step_times"
    operations = []
    for number, step in enumerate(steps, 1):
        cycle = step.get("cycle")
        wait = step.get("wait") if number > 1 or from_file else None
        kind = step.get("kind") if step.get("kind") in CLASSES else "UNKNOWN"
        details = step.get("details") or {}
        operations.append({
            "number": number,
            "name": step["name"],
            "code": step.get("code") or "",
            "cycle_minutes": cycle,
            "cycle_status": UNAVAILABLE if cycle is None else {
                "document": FROM_DOCUMENT, "file": CALCULATED}.get(step.get("cycle_source"), USER_PROVIDED),
            "wait_minutes": wait,
            "wait_status": "NOT_APPLICABLE" if number == 1 and not from_file else UNAVAILABLE if wait is None else (
                CALCULATED if step.get("wait_source") == "file" else USER_PROVIDED),
            "value_classification": kind,
            "classification_source": "USER_DECLARED" if kind != "UNKNOWN" else "NONE",
            "safety_critical": any(c.get("type") == "SC" for c in details.get("characteristics", [])),
            "details": details,
        })

    no_cycle = [o["number"] for o in operations if o["cycle_minutes"] is None]
    no_wait = [o["number"] for o in operations if o["wait_status"] == UNAVAILABLE]
    no_class = [o["number"] for o in operations if o["value_classification"] == "UNKNOWN"]
    cycle_gap = [f"cycle time missing for step {_numbers(no_cycle)}"] if no_cycle else []
    wait_gap = [f"waiting time missing before step {_numbers(no_wait)}"] if no_wait else []
    class_gap = [f"value class not set for step {_numbers(no_class)}"] if no_class else []
    if not operations:
        cycle_gap = ["no operations"]

    processing = sum(o["cycle_minutes"] or 0 for o in operations)
    waiting = sum(o["wait_minutes"] or 0 for o in operations)
    value_added = sum(o["cycle_minutes"] or 0 for o in operations if o["value_classification"] == "VA")
    lead = processing + waiting
    efficiency_gap = cycle_gap + wait_gap + class_gap
    if not efficiency_gap and lead <= 0:
        efficiency_gap = ["lead time is zero"]
    totals = {
        "processing_minutes": _total(processing, cycle_gap),
        "waiting_minutes": _total(waiting, wait_gap if operations else ["no operations"]),
        "lead_time_minutes": _total(lead, cycle_gap + wait_gap),
        "value_added_minutes": _total(value_added, cycle_gap + class_gap),
        "pce_pct": _total(value_added / lead * 100 if lead > 0 else 0, efficiency_gap),
    }

    warnings = [("Averages of the times in the file. It has no start or end times, so the step order is the one "
                 "arranged on screen and the lead time of a real order cannot be measured.") if from_file else
                "Read from a document, not a production log. No value here is a factory measurement."]
    if any(o["details"] for o in operations):
        absent = [label for field, label in (("department", "Department"), ("responsible", "Responsible role"),
                                             ("equipment", "Equipment"), ("inputs", "Inputs"), ("outputs", "Outputs"))
                  if not any(field in o["details"] for o in operations)]
        if absent:
            warnings.append(f"Not linked from the document: {', '.join(absent)}.")
    if any("cut off" in c.get("description", "") for o in operations for c in o["details"].get("characteristics", [])):
        warnings.append("A characteristic list is cut off in the document, so it is incomplete.")
    if any(c.get("link") == "row position" for o in operations for c in o["details"].get("characteristics", [])):
        warnings.append("Details were matched to operations by row position across pages. Please check them.")
    if no_cycle:
        warnings.append(f"Cycle time unavailable for {len(no_cycle)} of {len(operations)} operations.")
    if no_wait:
        warnings.append(f"Waiting time unavailable for {len(no_wait)} of {len(operations) - (not from_file)} transitions.")
    if no_class:
        warnings.append(f"Value class unknown for {len(no_class)} of {len(operations)} operations.")
    if any(o["cycle_status"] == USER_PROVIDED or o["wait_status"] == USER_PROVIDED for o in operations):
        warnings.append("Some times were typed by a user and have not been verified.")
    if any(o["classification_source"] == "USER_DECLARED" for o in operations):
        warnings.append("Value classes were stated by a user, not derived from evidence.")
    return {"operations": operations, "totals": totals, "warnings": warnings}


def what_if(steps: list[dict], reductions: dict[int, dict[str, float]], basis: str = "document") -> dict[str, Any]:
    """The same process with percentage reductions applied to the times that exist.

    ``reductions`` maps a step number to {"cycle": percent, "wait": percent}.
    A missing time stays missing, so it cannot appear in a future total either.
    """
    future = []
    for number, step in enumerate(steps, 1):
        change = reductions.get(number, {})
        copy = dict(step)
        for field in ("cycle", "wait"):
            if copy.get(field) is not None:
                percent = min(max(float(change.get(field, 0)), 0), 100)
                copy[field] = copy[field] * (1 - percent / 100)
        future.append(copy)
    return assess(future, basis)
