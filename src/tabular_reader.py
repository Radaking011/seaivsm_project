"""Read a CSV/Excel upload whatever its separator, decimal mark or title rows."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

import pandas as pd

DELIMITERS = (",", ";", "\t", "|")
_DECIMAL_COMMA = r"^\s*-?\d+(?:,\d+)?\s*$"
_VALUE = re.compile(r"\s*(?:[-+]?\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?|nan|\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}(?:[ T][\d:.]+)?)\s*", re.I)


def sniff_delimiter(data: bytes) -> str:
    """The separator that splits the header and the first rows into the same number of fields."""
    lines = [line for line in data[:20_000].decode("latin1").splitlines() if line.strip()][:20]
    if len(lines) > 1 and len(data) > 20_000:
        lines = lines[:-1]  # the last one may be cut
    best, best_score = ",", (0.0, 0)
    for delimiter in DELIMITERS:
        widths = [len(row) for row in csv.reader(lines, delimiter=delimiter)]
        if not widths or widths[0] < 2:
            continue
        score = (sum(w == widths[0] for w in widths) / len(widths), widths[0])
        if score > best_score:
            best, best_score = delimiter, score
    if best_score == (0.0, 0) and len(lines) > 1:
        # No punctuation separates the fields: try runs of spaces (common for sensor dumps).
        widths = [len(row) for row in csv.reader([" ".join(line.split()) for line in lines], delimiter=" ")]
        if widths[0] > 1 and widths.count(widths[0]) == len(widths):
            best = " "
    return best


def has_header(data: bytes, delimiter: str) -> bool:
    """False when every field of the first line is a number or a date, i.e. it is already data."""
    first = next((line for line in data[:100_000].decode("utf-8-sig", errors="replace").splitlines() if line.strip()), "")
    cells = next(csv.reader([" ".join(first.split()) if delimiter == " " else first], delimiter=delimiter), [])
    cells = [c for c in cells if c.strip()]
    return not cells or not all(_VALUE.fullmatch(c) for c in cells)


def _decimal_commas(frame: pd.DataFrame) -> list[str]:
    """Turn columns written like 12,5 into numbers (only used when ',' is not the separator)."""
    changed = []
    for column in frame.columns[frame.dtypes == object]:
        text = frame[column].dropna().astype(str)
        if len(text) and text.str.match(_DECIMAL_COMMA).all() and text.str.contains(",").any():
            frame[column] = pd.to_numeric(frame[column].astype(str).str.strip().str.replace(",", ".", regex=False),
                                          errors="coerce")
            changed.append(str(column))
    return changed


def _header_row(frame: pd.DataFrame, data: bytes, sheet) -> pd.DataFrame:
    """Skip title rows above the real header of a spreadsheet."""
    unnamed = sum(str(c).startswith("Unnamed") for c in frame.columns)
    if len(frame.columns) < 2 or unnamed * 2 < len(frame.columns):
        return frame
    raw = pd.read_excel(io.BytesIO(data), sheet_name=sheet, header=None, nrows=30)
    for index, row in enumerate(raw.itertuples(index=False)):
        cells = [c for c in row if pd.notna(c) and str(c).strip()]
        if len(cells) >= max(2, 0.6 * len(raw.columns)) and all(isinstance(c, str) for c in cells):
            return pd.read_excel(io.BytesIO(data), sheet_name=sheet, skiprows=index)
    return frame


def read_table(data: bytes, filename: str, sheet=0, nrows: int | None = None) -> tuple[pd.DataFrame, list[str]]:
    """The table and notes on anything that had to be worked out to read it."""
    if not data:
        return pd.DataFrame(), []
    if Path(filename).suffix.lower() in (".xlsx", ".xls", ".xlsm"):
        frame = pd.read_excel(io.BytesIO(data), sheet_name=sheet, nrows=nrows)
        return (_header_row(frame, data, sheet) if nrows is None or len(frame) else frame), []
    delimiter = sniff_delimiter(data)
    named = has_header(data, delimiter)
    options = {"sep": r"\s+" if delimiter == " " else delimiter, "nrows": nrows, "header": 0 if named else None}
    try:
        frame = pd.read_csv(io.BytesIO(data), encoding="utf-8-sig", **options)
    except UnicodeDecodeError:
        encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "latin1"
        frame = pd.read_csv(io.BytesIO(data), encoding=encoding, **options)
    notes = []
    if not named:
        frame.columns = [f"column_{i}" for i in range(1, len(frame.columns) + 1)]
        notes.append("The file has no header row, so columns are numbered and the first line is kept as data.")
    if delimiter != ",":
        shown = {"\t": "tab", " ": "spaces"}.get(delimiter, f"'{delimiter}'")
        notes.append(f"Columns are separated by {shown}.")
        converted = _decimal_commas(frame)
        if converted:
            notes.append(f"Decimal commas were read as decimals in: {', '.join(converted)}.")
    return frame, notes
