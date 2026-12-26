import io

import pandas as pd
import pytest
from docx import Document
from PIL import Image

from src.document_intake import IntakeError, read_document, routing_steps, spreadsheet_steps

ROWS = [["case_id", "activity", "duration_minutes"], ["A-1", "Cut", "5"], ["A-1", "Pack", "3"]]


@pytest.mark.parametrize("kind,suffix", [("BMP", "bmp"), ("TIFF", "tif"), ("WEBP", "webp"), ("GIF", "gif")])
def test_any_image_becomes_png(kind, suffix):
    buffer = io.BytesIO()
    Image.new("RGB", (300, 200), "white").save(buffer, kind)
    intake = read_document(buffer.getvalue(), f"flow.{suffix}")
    assert intake.pictures[0].png().startswith(b"\x89PNG")


def test_word_tables_and_pictures():
    picture = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(picture, "PNG")
    document = Document()
    table = document.add_table(rows=len(ROWS), cols=3)
    for r, row in enumerate(ROWS):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    document.add_picture(io.BytesIO(picture.getvalue()))
    buffer = io.BytesIO()
    document.save(buffer)

    intake = read_document(buffer.getvalue(), "log.docx")
    frame = intake.tables[0][1]
    assert list(frame.columns) == ROWS[0] and frame.values.tolist() == ROWS[1:]
    assert len(intake.pictures) == 1


def test_pdf_page_is_offered_as_a_picture():
    buffer = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(buffer, "PDF")
    intake = read_document(buffer.getvalue(), "scan.pdf")
    assert [p.name for p in intake.pictures] == ["Page 1"]
    assert intake.pictures[0].png().startswith(b"\x89PNG")


@pytest.mark.parametrize("name", ["old.doc", "broken.pdf", "broken.png", "movie.mp4"])
def test_unreadable_files_are_refused(name):
    with pytest.raises(IntakeError):
        read_document(b"not really", name)


def test_process_flow_sheet_with_title_block_is_read_as_steps():
    rows = [["Process Flow Diagram", "", ""], ["Part Number", "EML-1", ""], ["Original Date", "03/18/2026", ""],
            ["Step Number", "Operation", "Operation Code"], ["1", "Receiving Inspection", "RI-001"],
            ["2", "Saw / Cut-Off", "SAW-001"]]
    buffer = io.BytesIO()
    pd.DataFrame(rows).to_excel(buffer, index=False, header=False)
    assert [s["name"] for s in spreadsheet_steps(buffer.getvalue(), "flow.xlsx")] == ["Receiving Inspection", "Saw / Cut-Off"]


def test_event_log_is_not_mistaken_for_a_step_sheet():
    log = [["case_id", "operation", "step no", "start_time"], ["A", "Cut", "1", "2026-01-01"], ["A", "Pack", "2", "2026-01-01"]]
    assert routing_steps(log) == []


def test_a_long_pdf_table_is_read_past_the_picture_limit():
    import io

    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

    from src.document_intake import MAX_PAGES, read_document

    rows = [["order", "operation"]] + [[f"O{i}", "Cut"] for i in range(1500)]
    buffer = io.BytesIO()
    SimpleDocTemplate(buffer).build([Table(rows, repeatRows=1, style=TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))])
    found = read_document(buffer.getvalue(), "long.pdf")
    assert len(found.pictures) == MAX_PAGES
    assert sum(len(table) for _, table in found.tables) == 1500
