"""Link the descriptive columns of a process-flow document to its operations.

Only two kinds of link are made, and each value records which one and where it was read:

* ``same row``  - the column sits beside the operation name (spreadsheet, Word table);
* ``row position`` - a wide sheet printed over several page ranges (PDF), where a
  column group has exactly one row per operation, in order.

A group whose row count differs from the number of operations is not linked.
Characteristic types (KC, SC) are copied from the document, never inferred.
"""

from __future__ import annotations

import ast
import io
from pathlib import Path

import pandas as pd
import pdfplumber
from docx import Document

HEADERS = {
    "step_number": ("step number", "step no", "step no.", "operation number", "operation no", "op no", "seq", "sequence"),
    "operation": ("operation", "process step", "process", "process name", "operation name", "step name"),
    "code": ("operation code", "op code", "process code"),
    "description": ("description", "process description"),
    "inputs": ("input", "inputs"),
    "outputs": ("output", "outputs"),
    "equipment": ("equipment", "machine", "machinery", "equipment / tools"),
    "tools": ("tools", "tooling"),
    "department": ("department",),
    "responsible": ("responsible", "responsible role"),
    "inspection_method": ("inspection method",),
    "inspection_frequency": ("inspection frequency", "frequency"),
    "control_method": ("control method",),
    "characteristics": ("characteristics", "quality characteristics"),
}
_FIELD_OF = {name: field for field, names in HEADERS.items() for name in names}
_MAX_CHARS = 30_000


def _text(cell) -> str:
    return "" if cell is None or cell != cell else str(cell).strip()


def _fields(header: list) -> list[str | None]:
    return [_FIELD_OF.get(" ".join(_text(c).split()).lower()) for c in header]


def _entries(text: str) -> list[str]:
    """Each complete ``{...}`` entry of a written list, even if the list itself is cut off."""
    found, depth, start, quote = [], 0, 0, ""
    for position, char in enumerate(text):
        if quote:
            if char == quote and text[position - 1] != "\\":
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "{":
            start = position if depth == 0 else start
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0:
                found.append(text[start:position + 1])
    return found


def parse_characteristics(cell: str) -> list[dict]:
    """The KC/SC list written in a cell.

    A list cut off at a page edge keeps its complete entries and adds a note.
    Text that is not such a list is kept as is, with no type.
    """
    text = " ".join(cell.split())
    if not text or text == "[]":
        return []
    items = []
    if text.startswith("["):
        for entry in _entries(text[:_MAX_CHARS]):
            try:
                item = ast.literal_eval(entry)
                items.append({k: item[k] for k in ("id", "type", "description", "nominal", "tolerance", "gdt")
                              if k in item})
            except (ValueError, SyntaxError, TypeError, RecursionError):
                continue
    if not items:
        return [{"id": "", "type": "", "description": text[:_MAX_CHARS]}]
    if not text.endswith("]"):
        items.append({"id": "", "type": "",
                      "description": "The list is cut off in the document. Later entries could not be read."})
    return items


def _record(target: dict, field: str, value: str, basis: str, source: str) -> None:
    if field in ("step_number", "operation") or not value:
        return
    if field == "code":
        target["code"] = value
    elif field == "characteristics":
        items = parse_characteristics(value)
        target.setdefault("characteristics", []).extend({**item, "source": source, "link": basis} for item in items)
    else:
        target[field] = {"value": value[:_MAX_CHARS], "source": source, "link": basis}


def _from_rows(rows: list[list], count: int, where: str) -> list[dict] | None:
    """Columns beside the operation name in one table."""
    for top, header in enumerate(rows[:40]):
        fields = _fields(header)
        if "operation" not in fields or len([f for f in fields if f]) < 2:
            continue
        name = fields.index("operation")
        body = [(number, row) for number, row in enumerate(rows[top + 1:], top + 2)
                if name < len(row) and _text(row[name]) and _fields(row)[name] != "operation"]
        if len(body) != count:
            continue
        result = [{} for _ in body]
        for target, (number, row) in zip(result, body):
            for field, cell in zip(fields, row):
                if field:
                    _record(target, field, _text(cell), "same row", f"{where}, row {number}")
        return result
    return None


def _from_pdf(data: bytes, count: int) -> list[dict]:
    """Join column groups printed over successive page ranges."""
    groups: list[dict] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for number, page in enumerate(pdf.pages[:60], 1):
            tables = page.extract_tables()
            last = groups[-1] if groups else None
            # A one-column group can continue on a page without ruled lines.
            if (not tables and last and len(last["fields"]) == 1 and number - last["last"] == 1
                    and len(last["rows"]) < count):
                lines = [line for line in (page.extract_text() or "").splitlines() if line.strip()]
                if len(lines) == 1:
                    last["last"] = number
                    last["rows"].append((number, lines))
            for table in tables:
                fields = _fields(table[0]) if table else []
                named = [f for f, c in zip(fields, table[0] if table else []) if _text(c)]
                if named and all(named):
                    repeated = next((g for g in groups if g["fields"] == fields), None)
                    group = repeated or {"fields": fields, "rows": [], "last": number}
                    if not repeated:
                        groups.append(group)
                    rows = table[1:]
                else:
                    group = groups[-1] if groups else None
                    # Continuation pages have no header. A full group accepts nothing more.
                    if (group is None or len(group["fields"]) != len(table[0]) or number - group["last"] > 1
                            or len(group["rows"]) >= count or not any(_text(c) for row in table for c in row)):
                        continue
                    rows = table
                group["last"] = number
                group["rows"] += [(number, row) for row in rows if any(_text(c) for c in row)]
    result: list[dict] = [{} for _ in range(count)]
    for group in groups:
        if len(group["rows"]) != count:
            continue  # cannot say which row belongs to which operation
        basis = "same row" if "operation" in group["fields"] else "row position"
        for target, (page, row) in zip(result, group["rows"]):
            for field, cell in zip(group["fields"], row):
                if field:
                    _record(target, field, _text(cell), basis, f"page {page}")
    return result


def step_details(data: bytes, filename: str, count: int) -> list[dict]:
    """One dict of linked columns per operation (empty where the file supports no link)."""
    empty = [{} for _ in range(count)]
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            return _from_pdf(data, count)
        if suffix in (".xlsx", ".xls"):
            sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None, nrows=1000, dtype=object)
            tables = [(f"sheet {name}", sheet.values.tolist()) for name, sheet in sheets.items()]
        elif suffix == ".docx":
            tables = [(f"table {i}", [[c.text for c in row.cells] for row in t.rows])
                      for i, t in enumerate(Document(io.BytesIO(data)).tables, 1)]
        elif suffix in (".csv", ".tsv", ".txt"):
            frame = pd.read_csv(io.BytesIO(data), header=None, nrows=1000, dtype=object, sep=None, engine="python",
                                encoding="utf-8", encoding_errors="replace", on_bad_lines="skip", names=range(60))
            tables = [("file", frame.values.tolist())]
        else:
            return empty
        for where, rows in tables:
            found = _from_rows(rows, count, where)
            if found:
                return found
    except Exception:  # details are optional; the operations stand without them
        return empty
    return empty


def attach_details(data: bytes, filename: str, steps: list[dict]) -> list[dict]:
    """``steps`` from ``routing_steps``, each with its code and linked columns."""
    if not steps:
        return steps
    linked = step_details(data, filename, len(steps))
    return [{**step, "code": details.pop("code", ""), "details": details} for step, details in zip(steps, linked)]
