"""A small manufacturing ontology: which kind of work an operation name describes.

It groups operations for reading and reporting only. Value classes stay with the
rules and the user; an operation it does not recognise is "Unmapped".
"""

from __future__ import annotations

import re

# (category, resource type, words). The first match wins, so the specific ones come first.
CATEGORIES = [
    ("Rework", "Workstation", r"rework|repair|scrap|re-?grind"),
    ("Setup", "Machine", r"set ?up|change ?over|fixtur|tool change"),
    ("Inspection", "Inspection station", r"inspect|quality|check|test|measur|\bcmm\b|\bqc\b|verif|audit"),
    ("Waiting", "None", r"wait|queue|\bidle\b|hold|delay"),
    ("Transport", "Material handling", r"transport|move|transfer|convey|deliver|ship|dispatch|forklift"),
    ("Storage", "Store", r"\bstor|warehous|inventory|kitting"),
    ("Receiving", "Dock", r"receiv|incoming|goods in"),
    ("Cleaning", "Cleaning station", r"clean|wash|degreas"),
    ("Heat treatment", "Furnace", r"heat|harden|temper|anneal|cur(e|ing)\b|quench"),
    ("Coating", "Coating line", r"coat|paint|plat(e|ing)\b|anodi[sz]|galvani"),
    ("Finishing", "Workstation", r"deburr|polish|lapp|hon(e|ing)\b|finish|buff|blast"),
    ("Joining and assembly", "Assembly station", r"assembl|weld|solder|braz|rivet|fasten|bond"),
    ("Forming", "Press", r"forg|press|bend|stamp|punch|extru|roll|cast|mould|mold"),
    ("Machining", "Machine tool", r"\bcnc\b|turn|mill|drill|tap|grind|bor(e|ing)\b|lathe|broach|\bsaw|cut|laser|\bedm\b|ream|thread"),
    ("Packing", "Packing station", r"pack|label|wrap"),
    ("Planning", "Office", r"\border|plan|schedul|document|approv|issue"),
]


def describe(activity: str) -> dict:
    words = re.sub(r"[_\-./]+", " ", str(activity)).lower()
    for category, resource, pattern in CATEGORIES:
        found = re.search(pattern, words)
        if found:
            return {"category": category, "resource_type": resource, "matched": found.group(0)}
    return {"category": "Unmapped", "resource_type": "Unknown", "matched": ""}
