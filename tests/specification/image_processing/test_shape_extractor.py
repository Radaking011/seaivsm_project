"""Unit tests for Stage 3 OpenCV shape and connector extraction."""

import io
import math
import unittest

from PIL import Image, ImageDraw

from src.specification.enums import ReviewStatus
from src.specification.image_processing.input_handler import load_and_preprocess_image
from src.specification.image_processing.shape_extractor import (
    CandidateShapeType,
    FlowchartShapeExtractor,
)


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    width: int = 3,
    head_len: int = 14,
    head_half_w: int = 7,
) -> None:
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill="black", width=width)
    dx = x2 - x1
    dy = y2 - y1
    length = max(1e-6, math.hypot(dx, dy))
    ux, uy = dx / length, dy / length
    px, py = -uy, ux
    bx = x2 - ux * head_len
    by = y2 - uy * head_len
    draw.polygon(
        [(x2, y2), (bx + px * head_half_w, by + py * head_half_w), (bx - px * head_half_w, by - py * head_half_w)],
        fill="black",
    )


def _to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestShapeAndConnectorExtractor(unittest.TestCase):
    def test_detects_rectangles_terminators_diamonds_and_directional_arrows(self) -> None:
        img = Image.new("RGB", (980, 260), "white")
        draw = ImageDraw.Draw(img)

        # Start terminator (oval / pill)
        draw.rounded_rectangle((30, 85, 150, 155), radius=35, outline="black", width=3)
        # Process rectangle
        draw.rectangle((220, 80, 380, 160), outline="black", width=3)
        # Decision diamond
        draw.polygon([(530, 65), (610, 120), (530, 175), (450, 120)], outline="black", width=3)
        # End terminator
        draw.rounded_rectangle((690, 85, 810, 155), radius=35, outline="black", width=3)

        # Directional arrows (both near and touching)
        _draw_arrow(draw, (152, 120), (218, 120))
        _draw_arrow(draw, (382, 120), (448, 120))
        _draw_arrow(draw, (612, 120), (688, 120))

        artifact = load_and_preprocess_image(_to_png(img), "shapes.png")
        geom = FlowchartShapeExtractor().extract(artifact)

        self.assertGreaterEqual(len(geom.shapes), 4)
        types = [s.shape_type for s in geom.shapes]
        self.assertIn(CandidateShapeType.TERMINATOR, types)
        self.assertIn(CandidateShapeType.RECTANGLE, types)
        self.assertIn(CandidateShapeType.DIAMOND, types)

        directed = [c for c in geom.connectors if c.has_arrowhead and c.direction_known]
        self.assertEqual(len(directed), 3)
        for c in directed:
            self.assertEqual(c.review_status, ReviewStatus.DRAFT_EXTRACTION)
            self.assertIsNotNone(c.source_shape_id)
            self.assertIsNotNone(c.target_shape_id)
            self.assertNotEqual(c.source_shape_id, c.target_shape_id)
            # All 3 arrows go left-to-right
            self.assertLess(c.start_point_processed[0], c.end_point_processed[0])

    def test_undirected_plain_line_remains_ambiguous(self) -> None:
        img = Image.new("RGB", (500, 220), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 60, 160, 150), outline="black", width=3)
        draw.rectangle((320, 60, 440, 150), outline="black", width=3)
        # Plain symmetric line without arrowhead
        draw.line((164, 105, 316, 105), fill="black", width=3)

        artifact = load_and_preprocess_image(_to_png(img), "plain_line.png")
        geom = FlowchartShapeExtractor().extract(artifact)

        self.assertEqual(len(geom.shapes), 2)
        self.assertEqual(len(geom.connectors), 1)
        conn = geom.connectors[0]
        self.assertFalse(conn.direction_known)
        self.assertTrue(conn.is_ambiguous)
        self.assertFalse(conn.is_crossing_or_branching)

    def test_crossing_connectors_flagged_ambiguous_never_silently_resolved(self) -> None:
        img = Image.new("RGB", (520, 360), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 140, 140, 220), outline="black", width=3)
        draw.rectangle((380, 140, 480, 220), outline="black", width=3)
        draw.rectangle((210, 30, 310, 100), outline="black", width=3)
        draw.rectangle((210, 260, 310, 330), outline="black", width=3)
        # Crossing lines in the center
        _draw_arrow(draw, (144, 180), (376, 180))
        _draw_arrow(draw, (260, 104), (260, 256))

        artifact = load_and_preprocess_image(_to_png(img), "crossing.png")
        geom = FlowchartShapeExtractor().extract(artifact)

        self.assertTrue(any(c.is_crossing_or_branching for c in geom.connectors))
        self.assertTrue(all(c.is_ambiguous for c in geom.connectors if c.is_crossing_or_branching))

    def test_missing_connectors_and_detached_arrows_reported_honestly(self) -> None:
        img = Image.new("RGB", (600, 240), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 70, 180, 150), outline="black", width=3)
        draw.rectangle((400, 70, 540, 150), outline="black", width=3)
        # Floating detached arrow far from both boxes
        _draw_arrow(draw, (240, 110), (330, 110))

        artifact = load_and_preprocess_image(_to_png(img), "detached.png")
        geom = FlowchartShapeExtractor().extract(artifact)

        self.assertEqual(len(geom.shapes), 2)
        self.assertEqual(len(geom.connectors), 1)
        conn = geom.connectors[0]
        self.assertIsNone(conn.source_shape_id)
        self.assertIsNone(conn.target_shape_id)
        self.assertTrue(conn.is_ambiguous)


if __name__ == "__main__":
    unittest.main()
