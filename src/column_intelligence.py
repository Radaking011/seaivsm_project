"""Suggest what each column of an unfamiliar file means, from its name and its values.

Suggestions are shown with their reason for the user to confirm. Nothing is analysed
on a guess without that confirmation.
"""

from __future__ import annotations

import re
import warnings

import pandas as pd

SAMPLE = 3000
_DAY_MONTH = re.compile(r"^\s*(\d{1,2})([./-])(\d{1,2})[./-]\d{2,4}(?:\D|$)")
_NAMES = {
    "case_id": r"auftrag|order|case|job|batch|lot|serial|work ?order|\bwo\b|\bpo\b|part ?(no|id|number)|piece|unit ?id|\bid\b",
    "activity": r"arbeitsgang|vorgang|prozess|kaam|activit|operation|process|step|task|stage|station|event|action|\bwork ?cent",
    "start_time": r"beginn|start|begin|from|\bin\b|arriv",
    "end_time": r"\bende\b|end|finish|stop|complet|\bout\b|depart",
    "duration_minutes": r"duration|cycle ?time|time ?taken|elapsed|process(ing)? ?time|\bmins?\b|minutes|\bsecs?\b|seconds|hours?|\bhrs?\b",
    "wait_minutes": r"queue|wait|idle time|warte|liege",
    "machine_id": r"maschine|machine|resource|equipment|work ?center|line\b",
    "operator_id": r"operator|worker|employee|user",
    "product_family": r"product(?!ivity)|family|item|material|part ?desc|model",
    "quantity": r"qty|quantity|pieces|count",
}


def _words(name: str) -> str:
    return re.sub(r"[_\-.()/]+", " ", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name))).lower()


def date_order(values: pd.Series) -> tuple[bool | None, bool]:
    """(day_first, ambiguous) for dates written as numbers; (None, False) for other formats."""
    found = [m for m in (_DAY_MONTH.match(str(v)) for v in values.dropna()) if m]
    if not found:
        return None, False
    if any(int(m.group(1)) > 12 for m in found):
        return True, False
    if any(int(m.group(3)) > 12 for m in found):
        return False, False
    return found[0].group(2) == ".", True  # dotted dates are conventionally day first


def _parsed_dates(values: pd.Series) -> pd.Series:
    day_first, _ = date_order(values)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pd.to_datetime(values.astype(str), errors="coerce", dayfirst=bool(day_first), format="mixed", utc=True)


def profile(frame: pd.DataFrame) -> list[dict]:
    """Kind of each column: datetime, number, text or empty."""
    sample = frame.head(SAMPLE)
    columns = []
    for name in frame.columns:
        values = sample[name].dropna()
        kind, parsed = "empty", None
        if len(values):
            numbers = pd.to_numeric(values, errors="coerce")
            if pd.api.types.is_datetime64_any_dtype(values):
                kind, parsed = "datetime", pd.to_datetime(values, utc=True)
            elif numbers.notna().mean() >= 0.95:
                kind = "number"
            elif values.astype(str).str.contains(r"\d{1,4}[-/.:]\d{1,2}").mean() >= 0.9:
                parsed = _parsed_dates(values)
                kind = "datetime" if parsed.notna().mean() >= 0.9 else "text"
            else:
                kind = "text"
        columns.append({"name": str(name), "kind": kind, "distinct": int(values.astype(str).nunique()),
                        "filled": int(len(values)), "_parsed": parsed, "_values": values})
    return columns


def suggest(frame: pd.DataFrame, known: dict[str, str] | None = None) -> dict[str, dict]:
    """{field: {column, reason}} for the fields not already recognised by name."""
    columns = profile(frame)
    rows = max(len(frame.head(SAMPLE)), 1)
    taken = set((known or {}).values())
    result: dict[str, dict] = {}

    def named(field: str, column: dict) -> bool:
        words = _words(column["name"])
        # "no_of_workers" and "target output" are amounts, not identifiers.
        if field != "quantity" and re.search(r"\b(no of|number of|count|total|target(ed)?|actual)\b", words):
            return False
        return bool(re.search(_NAMES[field], words))

    def calendar(column: dict) -> bool:
        values = column["_values"].astype(str).str.strip().str.lower()
        return len(values) > 0 and values.str.fullmatch(
            r"(mon|tues?|wednes|thurs?|fri|satur|sun)(day)?|week(day|end)|quarter ?\d|january|february|march|april|may|"
            r"june|july|august|september|october|november|december").mean() > 0.9

    def take(field: str, column: dict, reason: str) -> None:
        if field not in (known or {}) and field not in result and column["name"] not in taken:
            result[field] = {"column": column["name"], "reason": reason}
            taken.add(column["name"])

    def free(*kinds: str) -> list[dict]:
        return [c for c in columns if c["kind"] in kinds and c["name"] not in taken]

    for c in free("datetime"):
        for field in ("start_time", "end_time"):
            if named(field, c):
                take(field, c, "dates, and the name says start" if field == "start_time" else "dates, and the name says end")
    dates = free("datetime")
    if len(dates) >= 2 and not {"start_time", "end_time"} & set(result) and not {"start_time", "end_time"} & set(known or {}):
        first, second = dates[0], dates[1]
        pairs = pd.concat([first["_parsed"], second["_parsed"]], axis=1).dropna()
        if len(pairs) and (pairs.iloc[:, 0] <= pairs.iloc[:, 1]).mean() < 0.5:
            first, second = second, first
        take("start_time", first, "the earlier of two date columns")
        take("end_time", second, "the later of two date columns")
    elif dates:
        take("start_time", dates[0], "the only other date column")

    for c in free("number"):
        if named("duration_minutes", c) and (pd.to_numeric(c["_values"], errors="coerce") >= 0).all():
            take("duration_minutes", c, "non-negative numbers, and the name suggests a duration")
    for c in free("number"):
        if named("wait_minutes", c):
            take("wait_minutes", c, "numbers, and the name suggests waiting time")

    # An order repeats across rows but has many values; an operation has few.
    for field in ("activity", "case_id"):
        for c in free("text", "number"):
            if named(field, c) and c["distinct"] > (0 if field == "activity" else 1):
                if field == "activity" and c["kind"] == "number" and c["distinct"] > 500:
                    continue
                take(field, c, "the name matches" if field == "case_id" else "the name matches an operation")
    # Guessing from values alone is only sensible for a file that can be a log at all:
    # it needs a time and either an end time or a duration.
    fields = set(result) | set(known or {})
    timed = "duration_minutes" in fields or {"start_time", "end_time"} <= fields
    # Columns that are plainly something else are not offered as operations.
    candidates = [c for c in sorted(free("text"), key=lambda c: c["distinct"])
                  if timed and 2 <= c["distinct"] <= min(200, rows / 2) and not calendar(c)
                  and not any(named(field, c) for field in ("machine_id", "operator_id", "product_family", "case_id"))]
    if candidates:
        others = ", ".join(c["name"] for c in candidates[1:3])
        take("activity", candidates[0], f"text with {candidates[0]['distinct']} values that repeat"
             + (f"; also possible: {others}" if others else ""))
    for c in sorted(free("text"), key=lambda c: -c["distinct"]):
        if timed and 2 <= c["distinct"] <= rows / 2 and not calendar(c):
            take("case_id", c, f"{c['distinct']} identifiers that repeat across rows")

    for field in ("machine_id", "operator_id", "product_family", "quantity"):
        for c in free("number" if field == "quantity" else "text", "number"):
            if named(field, c):
                take(field, c, "the name matches")
    return result
