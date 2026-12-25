"""Append-only history of value classes stated by users (one JSON line per change).

A user's statement is kept apart from the rule result and is not treated as verified
ground truth.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

_lock = threading.Lock()


def history(path: Path, source: str) -> list[dict]:
    """Every recorded change for one dataset or document, oldest first."""
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("source") == source:
            entries.append(entry)
    return entries


def record(path: Path, source: str, user: str, classes: dict[str, str], baseline: dict[str, str]) -> None:
    """Append one line for each item whose stated class differs from the last one recorded.

    ``classes`` maps item to the class now stated ("UNKNOWN" to withdraw one).
    ``baseline`` is what the rules said, used as the "from" of a first change.
    """
    with _lock:
        last = {entry["item"]: entry["to"] for entry in history(path, source)}
        lines = []
        for item, new in classes.items():
            old = last.get(item, baseline.get(item, "UNKNOWN"))
            if new == old or (item not in last and new == "UNKNOWN"):
                continue
            lines.append(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "user": user, "source": source,
                                     "item": item, "from": old, "to": new, "rule_result": baseline.get(item, "UNKNOWN")}))
        if lines:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
