"""Unit tests for Stage 2 offline RapidOCR extraction."""

import io
import unittest

from PIL import Image, ImageDraw, ImageFont

from src.specification.enums import ReviewStatus
from src.specification.image_processing.input_handler import load_and_preprocess_image
from src.specification.image_processing.ocr_engine import OfflineOcrEngine


def _png_with_text(labels: list[tuple[int, int, str]], width: int = 720, height: int = 240) -> bytes:
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=22)
    for x, y, txt in labels:
        draw.rectangle((x - 15, y - 15, x + 230, y + 45), outline="black", width=3)
        draw.text((x, y), txt, fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestOfflineOcrEngine(unittest.TestCase):
    def test_extracts_text_regions_with_confidence_and_provenance(self) -> None:
        raw = _png_with_text([(50, 80, "CNC Machining"), (380, 80, "Inspection")])
        artifact = load_and_preprocess_image(raw, "shop_flow.png")

        engine = OfflineOcrEngine()
        res = engine.extract(artifact)

        self.assertTrue(res.ocr_succeeded)
        self.assertIsNone(res.error_message)
        self.assertGreaterEqual(len(res.regions), 2)
        joined = res.combined_text.lower()
        self.assertIn("machining", joined)
        self.assertIn("inspection", joined)

        for region in res.regions:
            self.assertEqual(region.review_status, ReviewStatus.DRAFT_EXTRACTION)
            self.assertGreaterEqual(region.confidence, 0.0)
            self.assertLessEqual(region.confidence, 1.0)
            self.assertEqual(region.source_location.source_sha256, artifact.original_sha256)
            self.assertEqual(region.source_location.source_file_name, "shop_flow.png")
            self.assertIsNotNone(region.source_location.bounding_box_norm)

    def test_empty_image_handled_gracefully(self) -> None:
        img = Image.new("RGB", (320, 200), "white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        artifact = load_and_preprocess_image(buf.getvalue(), "blank.png")

        res = OfflineOcrEngine().extract(artifact)
        self.assertTrue(res.ocr_succeeded)
        self.assertEqual(len(res.regions), 0)
        self.assertGreater(len(res.warnings), 0)

    def test_unreadable_and_low_confidence_regions_flagged_not_confirmed(self) -> None:
        img = Image.new("RGB", (320, 200), "white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        artifact = load_and_preprocess_image(buf.getvalue(), "low_conf.png")

        def _fake_ocr(_arr):
            return (
                [
                    [[[10, 10], [90, 10], [90, 40], [10, 40]], "???", 0.35],
                    [[[120, 10], [220, 10], [220, 40], [120, 40]], "Unclear Step", 0.55],
                ],
                [0.01],
            )

        res = OfflineOcrEngine(low_confidence_threshold=0.70, ocr_callable=_fake_ocr).extract(artifact)
        self.assertTrue(res.ocr_succeeded)
        self.assertEqual(len(res.regions), 2)
        self.assertEqual(len(res.uncertain_regions), 2)
        self.assertTrue(res.regions[0].is_unreadable_or_noise)
        self.assertTrue(res.regions[0].is_low_confidence)
        self.assertTrue(res.regions[1].is_low_confidence)
        self.assertEqual(res.regions[0].review_status, ReviewStatus.DRAFT_EXTRACTION)
        self.assertEqual(res.regions[1].review_status, ReviewStatus.DRAFT_EXTRACTION)

    def test_ocr_failure_does_not_crash_pipeline(self) -> None:
        img = Image.new("RGB", (320, 200), "white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        artifact = load_and_preprocess_image(buf.getvalue(), "fail.png")

        def _failing_ocr(_arr):
            raise RuntimeError("Simulated ONNX runtime failure")

        res = OfflineOcrEngine(ocr_callable=_failing_ocr).extract(artifact)
        self.assertFalse(res.ocr_succeeded)
        self.assertEqual(res.regions, [])
        self.assertIn("Simulated ONNX runtime failure", res.error_message or "")


if __name__ == "__main__":
    unittest.main()
