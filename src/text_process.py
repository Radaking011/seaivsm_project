"""Read process steps and stated times from written text, with rules that work offline."""

from __future__ import annotations

import re

_UNIT = r"(seconds?|secs?|minutes?|mins?|hours?|hrs?)"
_TIME = re.compile(rf"(?:\b(?:takes?|for|in|about|approximately|around|of)\s+)?\(?\s*(\d+(?:\.\d+)?)\s*{_UNIT}\b\s*\)?", re.I)
_WAIT = re.compile(rf"\b(?:after\s+)?(?:wait(?:s|ing)?|queu(?:e|es|ed|ing))(?:\s+(?:for|of|time))?\s*(?:is\s+|:\s*)?"
                   rf"(\d+(?:\.\d+)?)\s*{_UNIT}(?:\s+(?:of\s+)?(?:wait(?:ing)?|queue))?", re.I)
_SPLIT = re.compile(r"\n+|(?:->|→|=>)|(?<=[.;])\s+|,?\s+\b(?:and then|then|after that|afterwards|next|followed by|finally)\b\s+", re.I)
_LEAD = re.compile(r"^\s*(?:(?:step\s*)?\d+\s*[.):\-]|[-*•])\s*|^\s*(?:first(?:ly)?|then|next|finally|after that)\b[,:]?\s*", re.I)


def _minutes(value: str, unit: str) -> float:
    first = unit[0].lower()
    return round(float(value) * (60 if first == "h" else 1 / 60 if first == "s" else 1), 4)


def steps_from_text(text: str) -> list[dict]:
    """One step per line, sentence or "then". Times are taken only where the text states them."""
    steps: list[dict] = []
    pending_wait = None
    for part in _SPLIT.split(text or ""):
        part = _LEAD.sub("", part.strip())
        if not part:
            continue
        wait = _WAIT.search(part)
        if wait:
            pending_wait = _minutes(*wait.groups())
            part = part[: wait.start()] + part[wait.end():]
        time = _TIME.search(part)
        if time:
            part = part[: time.start()] + part[time.end():]
        name = re.sub(r"\s+", " ", _LEAD.sub("", part)).strip(" .,;:-–()")
        name = re.sub(r"^(?:the|we|they|operator|workers?)\s+", "", name, flags=re.I)
        name = re.sub(r"\s+(?:and|is|are|takes?|for)$", "", name, flags=re.I)
        if not re.search(r"[A-Za-z]{2}", name):
            continue
        minutes = _minutes(*time.groups()) if time else None
        steps.append({"name": name[0].upper() + name[1:200], "minutes": minutes or None, "wait": pending_wait})
        pending_wait = None
    return steps[:200]
