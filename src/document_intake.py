"""Read tables and pictures out of images, PDF and Word files, entirely on this computer."""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pandas as pd
import pdfplumber
import pillow_heif
from docx import Document
from PIL import Image, ImageOps, UnidentifiedImageError

pillow_heif.register_heif_opener()  # iPhone photos

IMAGE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".jfif", ".bmp", ".gif", ".tif", ".tiff", ".webp",
    ".avif", ".heic", ".heif", ".ico", ".ppm",
}
DOCUMENT_SUFFIXES = {".pdf", ".docx"}
MAX_PAGES = 30
MAX_TABLE_PAGES = 400
MAX_SIDE = 4000  # pixels; keeps pictures inside the flowchart reader's limits
MAX_UNPACKED_BYTES = 200 * 1024 * 1024


class IntakeError(ValueError):
    """The file could not be read."""


@dataclass
class Picture:
    name: str
    png: Callable[[], bytes]  # rendered only when chosen


@dataclass
class Intake:
    tables: list[tuple[str, pd.DataFrame]] = field(default_factory=list)
    pictures: list[Picture] = field(default_factory=list)


def _png(image: Image.Image) -> bytes:
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P"):  # put transparent drawings on white
        image = image.convert("RGBA")
        image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image)
    image = image.convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _frame_png(data: bytes, frame: int) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        image.seek(frame)
        return _png(image)


def _table(rows: list[list]) -> pd.DataFrame | None:
    """First row is the header. Returns None for layout tables that hold no data."""
    cells = [[" ".join(str(c or "").split()) for c in row] for row in rows]
    cells = [row for row in cells if any(row)]
    if len(cells) < 2 or len(cells[0]) < 2:
        return None
    header: list[str] = []
    for position, name in enumerate(cells[0], 1):
        name = name or f"column_{position}"
        header.append(f"{name}_{position}" if name in header else name)
    width = len(header)
    return pd.DataFrame([(row + [""] * width)[:width] for row in cells[1:]], columns=header)


# A routing sheet or process-flow table lists steps in order but records no timestamps.
_STEP_HEADER = re.compile(r"(operation|process step|process|process name|operation name|step name|step description|activity)", re.I)
_NUMBER_HEADER = re.compile(r"(step|op|operation|seq|sr|s)[ ._]*(no\.?|number|#)|sequence|seq\.?", re.I)
_LOG_HEADER = re.compile(r"start|end[ _]?time|finish|timestamp|date[ _]?time|case[ _]?id|order", re.I)
_TIME_HEADER = re.compile(r"(cycle|process|processing|standard|std|operation)[ ._]*time|duration|\((min|mins|minutes|sec|seconds|hr|hours)\)", re.I)


def routing_steps(rows: list[list]) -> list[dict]:
    """Steps of a process-flow table, wherever its header row sits. Empty for event logs."""
    cells = [[" ".join(str("" if c is None or c != c else c).split()) for c in row] for row in rows]
    for top, header in enumerate(cells[:40]):
        name = next((i for i, h in enumerate(header) if _STEP_HEADER.fullmatch(h)), None)
        if name is None or any(_LOG_HEADER.search(h) for h in header):
            continue
        # A lone "Operation" heading is too weak; a step number or code column confirms it.
        if not any(_NUMBER_HEADER.fullmatch(h) or "code" in h.lower() for h in header):
            continue
        time = next((i for i, h in enumerate(header) if _TIME_HEADER.search(h)), None)
        unit = header[time].lower() if time is not None else ""
        scale = 1 / 60 if "sec" in unit else 60 if ("hour" in unit or "hr" in unit) else 1
        steps: list[dict] = []
        for row in cells[top + 1:]:
            text = row[name] if name < len(row) else ""
            if not text or text == header[name]:
                continue
            step = {"name": text[:200], "minutes": None}
            try:
                value = float(row[time]) * scale if time is not None else 0
                if value > 0:
                    step["minutes"] = round(value, 2)
            except (ValueError, IndexError):
                pass
            steps.append(step)
        if len(steps) > 1:
            return steps[:200]
    return []


def spreadsheet_steps(data: bytes, filename: str) -> list[dict]:
    """``routing_steps`` for a CSV or Excel file, checking every sheet."""
    try:
        if Path(filename).suffix.lower() in (".xlsx", ".xls"):
            sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None, nrows=300, dtype=object).values()
        else:
            sheets = [pd.read_csv(io.BytesIO(data), header=None, nrows=300, dtype=object, sep=None,
                                  engine="python", encoding="utf-8", encoding_errors="replace", on_bad_lines="skip",
                                  names=range(60))]
        for sheet in sheets:
            steps = routing_steps(sheet.values.tolist())
            if steps:
                return steps
    except Exception:  # a file that is not a step sheet is simply not one
        return []
    return []


def _read_images(data: bytes, filename: str) -> Intake:
    with Image.open(io.BytesIO(data)) as image:
        pages = getattr(image, "n_frames", 1) if image.format == "TIFF" else 1
    pictures = [
        Picture(filename if pages == 1 else f"Page {i + 1}", lambda i=i: _frame_png(data, i))
        for i in range(min(pages, MAX_PAGES))
    ]
    return Intake(pictures=pictures)


def _text_table(pages: list[list[str]]) -> pd.DataFrame | None:
    """A table printed as plain text: delimited lines, or columns of numbers under a header."""
    # Titles and page numbers repeat on the pages; they are not rows.
    seen = Counter(line for page in pages for line in set(page))
    lines = [line.strip() for page in pages for line in page
             if not re.fullmatch(r"\s*(page\s*)?\d+(\s*of\s*\d+)?\s*", line, re.I)
             and not (len(pages) > 1 and seen[line] == len(pages))]
    for delimiter in (";", "\t", "|", ",", None):
        for start, line in enumerate(lines[:5]):
            header = line.split(delimiter)
            if len(header) < 2 or len(lines) - start < 4:
                continue
            rows = [row.split(delimiter) for row in lines[start + 1:]]
            fits = [row for row in rows if len(row) == len(header)]
            if delimiter is None:
                fits = [row for row in fits if all(re.fullmatch(r"-?\d+([.,]\d+)?", cell) for cell in row)]
            if len(fits) < 0.95 * len(rows):
                continue
            columns = [[cell.strip() for cell in column] for column in zip(*fits)]
            decimals = False
            for column in columns:
                # Decimal commas, or "7 01" where a printed spreadsheet split "7,01" into two cells.
                if delimiter == ";" and all(re.fullmatch(r"-?\d+[ ,]\d{1,2}", cell) for cell in column):
                    column[:] = [cell.replace(" ", ".").replace(",", ".") for cell in column]
                    decimals = True
            table = _table([[cell.strip() for cell in header], *map(list, zip(*columns))])
            if table is not None:
                table.attrs["decimals"] = decimals
            return table
    return None


def _read_pdf(data: bytes) -> Intake:
    def render(number: int) -> bytes:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return _png(pdf.pages[number].to_image(resolution=150).original)

    result = Intake()
    merged: list[list] = []  # [first page, last page, rows]
    texts: list[list[str]] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        # A table is read in full or not at all: a cut-off log would give wrong results without a sign.
        if len(pdf.pages) > MAX_TABLE_PAGES:
            raise IntakeError(f"This PDF has {len(pdf.pages)} pages; up to {MAX_TABLE_PAGES} can be read. "
                              "Upload the data as CSV or Excel.")
        for number, page in enumerate(pdf.pages):
            if number < MAX_PAGES:  # only these are offered as flowchart pictures
                result.pictures.append(Picture(f"Page {number + 1}", lambda n=number: render(n)))
            texts.append((page.extract_text() or "").splitlines())
            for rows in page.extract_tables():
                previous = merged[-1] if merged else None
                if previous and number == previous[1] + 1 and len(rows[0]) == len(previous[2][0]):
                    repeated = rows[0] == previous[2][0]
                    # A continued table repeats its header, or starts straight with data.
                    if repeated or any(ch.isdigit() for cell in rows[0] for ch in str(cell or "")):
                        previous[1] = number
                        previous[2].extend(rows[1:] if repeated else rows)
                        continue
                merged.append([number, number, list(rows)])
    for first, last, rows in merged:
        frame = _table(rows)
        if frame is not None:
            where = f"page {first + 1}" if first == last else f"pages {first + 1}–{last + 1}"
            result.tables.append((f"Table on {where}", frame))
    if not result.tables:
        frame = _text_table(texts)
        if frame is not None:
            note = " (numbers like 7,01 read as 7.01)" if frame.attrs.get("decimals") else ""
            result.tables.append((f"Table read from the text{note}", frame))
    return result


def _read_docx(data: bytes) -> Intake:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
            raise IntakeError("The Word file is too large once unpacked.")
    document = Document(io.BytesIO(data))
    result = Intake()
    for table in document.tables:
        frame = _table([[cell.text for cell in row.cells] for row in table.rows])
        if frame is not None:
            result.tables.append((f"Table {len(result.tables) + 1}", frame))
    for part in document.part.related_parts.values():
        if not str(part.content_type).startswith("image/"):
            continue
        blob = part.blob
        try:
            with Image.open(io.BytesIO(blob)) as image:
                if min(image.size) < 100:  # icons and bullets
                    continue
                image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            continue  # e.g. EMF drawings, which cannot be rendered offline
        if len(result.pictures) < MAX_PAGES:
            result.pictures.append(Picture(f"Picture {len(result.pictures) + 1}", lambda b=blob: _frame_png(b, 0)))
    return result


def read_document(data: bytes, filename: str) -> Intake:
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            return _read_pdf(data)
        if suffix == ".docx":
            return _read_docx(data)
        if suffix in IMAGE_SUFFIXES:
            return _read_images(data, filename)
    except IntakeError:
        raise
    except Exception as exc:  # the parsers raise many unrelated types for damaged files
        raise IntakeError("Could not read this file. It may be damaged or password protected.") from exc
    if suffix == ".doc":
        raise IntakeError("Old .doc files cannot be read. In Word, use Save As and choose .docx.")
    raise IntakeError("Upload a CSV, Excel, image, PDF or Word (.docx) file.")
