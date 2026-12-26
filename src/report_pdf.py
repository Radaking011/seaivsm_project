"""The analysis as a PDF report. Everything in it comes from the sections passed in."""

from __future__ import annotations

import io
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

TEAL = colors.HexColor("#0f6b66")
MAX_ROWS, PER_ROW = 40, 5


def _value(value) -> str:
    if value is None:
        return "Unavailable"
    if isinstance(value, float):
        return "Unavailable" if value != value else f"{value:,.2f}"
    return str(value)


def _grid(cells: list[list], width: float, header: bool = True, boxes: bool = False) -> Table:
    small = getSampleStyleSheet()["BodyText"].clone("cell", fontSize=8, leading=10)
    body = [[Paragraph(escape(_value(c)).replace("\n", "<br/>"), small) for c in row] for row in cells]
    table = Table(body, colWidths=[width / len(cells[0])] * len(cells[0]), repeatRows=1 if header else 0)
    style = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("GRID", (0, 0), (-1, -1), 1.2 if boxes else 0.4,
                                                   TEAL if boxes else colors.lightgrey)]
    if header:
        style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9f0ee")))
    table.setStyle(TableStyle(style))
    return table


def build(title: str, sections: list[dict]) -> bytes:
    """``sections``: heading with any of text (list), flow (list of box texts), rows (list of dicts)."""
    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), title=title, leftMargin=36, rightMargin=36,
                                 topMargin=32, bottomMargin=32)
    styles = getSampleStyleSheet()
    story = [Paragraph(escape(title), styles["Title"]),
             Paragraph(f"SE-AI-VSM report, {datetime.now():%d %B %Y %H:%M}", styles["Normal"]), Spacer(1, 10)]
    for section in sections:
        story.append(Paragraph(escape(section["heading"]), styles["Heading2"]))
        for line in section.get("text", []):
            story.append(Paragraph(escape(str(line)), styles["BodyText"]))
        boxes = section.get("flow") or []
        for start in range(0, len(boxes), PER_ROW):
            row = boxes[start:start + PER_ROW]
            row = row + [""] * (PER_ROW - len(row))
            story += [_grid([row], document.width, header=False, boxes=True), Spacer(1, 6)]
        rows = section.get("rows") or []
        if rows:
            columns = list(rows[0])
            story.append(_grid([[c.replace("_", " ").capitalize() for c in columns]] +
                               [[r.get(c) for c in columns] for r in rows[:MAX_ROWS]], document.width))
            if len(rows) > MAX_ROWS:
                story.append(Paragraph(f"First {MAX_ROWS} of {len(rows)} rows. The Excel export has all of them.",
                                       styles["Italic"]))
        story.append(Spacer(1, 8))
    document.build(story)
    return buffer.getvalue()
