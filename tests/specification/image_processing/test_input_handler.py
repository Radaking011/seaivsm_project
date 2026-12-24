"""Unit tests for Stage 1 image validation and coordinate-traceable preprocessing."""

import io
import hashlib
import unittest

import numpy as np
from PIL import Image, ImageDraw

from src.specification.enums import ContainerFormat
from src.specification.image_processing.input_handler import (
    CorruptedImageError,
    ImageSizeLimitError,
    ImageValidationLimits,
    PreprocessingConfig,
    UnsupportedImageFormatError,
    encode_image_array_to_png_bytes,
    load_and_preprocess_image,
)


def _make_png_bytes(width: int = 320, height: int = 200) -> bytes:
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 50, 220, 140), outline="black", width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(width: int = 320, height: int = 200) -> bytes:
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 50, 220, 140), outline="black", width=3)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class TestImageInputAndPreprocessing(unittest.TestCase):
    def test_valid_png_preserves_original_and_builds_preprocessed_views(self) -> None:
        raw = _make_png_bytes(400, 240)
        expected_sha = hashlib.sha256(raw).hexdigest()

        artifact = load_and_preprocess_image(raw, "diagram.png")
        self.assertEqual(artifact.container_format, ContainerFormat.PNG)
        self.assertEqual(artifact.original_bytes, raw)
        self.assertEqual(artifact.original_sha256, expected_sha)
        self.assertEqual((artifact.original_width, artifact.original_height), (400, 240))
        self.assertEqual(artifact.gray_image.ndim, 2)
        self.assertEqual(artifact.binary_image.ndim, 2)
        self.assertIn("grayscale", artifact.applied_steps)
        self.assertIn("adaptive_threshold_inv", artifact.applied_steps)

        preview_png = encode_image_array_to_png_bytes(artifact.processed_rgb)
        self.assertGreater(len(preview_png), 0)

    def test_valid_jpeg_accepted(self) -> None:
        raw = _make_jpeg_bytes(360, 220)
        artifact = load_and_preprocess_image(raw, "photo_flowchart.JPG")
        self.assertEqual(artifact.container_format, ContainerFormat.JPG)
        self.assertEqual(artifact.original_bytes, raw)
        self.assertEqual((artifact.original_width, artifact.original_height), (360, 220))

    def test_invalid_non_image_file_rejected(self) -> None:
        with self.assertRaises(UnsupportedImageFormatError):
            load_and_preprocess_image(b"col1,col2\n1,2\n", "data.csv")

        # Spoofed extension with text payload
        with self.assertRaises(CorruptedImageError):
            load_and_preprocess_image(b"not really a png file", "fake.png")

    def test_corrupted_truncated_png_rejected(self) -> None:
        raw = _make_png_bytes(200, 150)
        truncated = raw[: len(raw) // 3]
        with self.assertRaises(CorruptedImageError):
            load_and_preprocess_image(truncated, "broken.png")

        with self.assertRaises(CorruptedImageError):
            load_and_preprocess_image(b"", "empty.png")

    def test_unsupported_bmp_even_with_png_extension_rejected(self) -> None:
        img = Image.new("RGB", (120, 120), "white")
        buf = io.BytesIO()
        img.save(buf, format="BMP")
        with self.assertRaises(UnsupportedImageFormatError):
            load_and_preprocess_image(buf.getvalue(), "spoofed.png")

    def test_oversized_and_undersized_image_rejected(self) -> None:
        raw = _make_png_bytes(200, 160)
        with self.assertRaises(ImageSizeLimitError):
            load_and_preprocess_image(
                raw,
                "too_big_bytes.png",
                limits=ImageValidationLimits(max_file_bytes=64),
            )
        with self.assertRaises(ImageSizeLimitError):
            load_and_preprocess_image(
                raw,
                "too_wide.png",
                limits=ImageValidationLimits(max_width=100, max_height=100),
            )
        tiny = _make_png_bytes(16, 16)
        with self.assertRaises(ImageSizeLimitError):
            load_and_preprocess_image(tiny, "tiny.png")

    def test_resize_and_deskew_coordinate_mapping_back_to_original(self) -> None:
        # Build 1200x800 image downscaled to max_working_dimension=600 (0.5 scale)
        raw = _make_png_bytes(1200, 800)
        artifact = load_and_preprocess_image(
            raw,
            "large.png",
            config=PreprocessingConfig(max_working_dimension=600, enable_deskew=False),
        )
        self.assertEqual((artifact.processed_width, artifact.processed_height), (600, 400))
        ox1, oy1, ox2, oy2 = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(100, 50, 200, 150)
        self.assertAlmostEqual(ox1, 200.0, places=2)
        self.assertAlmostEqual(oy1, 100.0, places=2)
        self.assertAlmostEqual(ox2, 400.0, places=2)
        self.assertAlmostEqual(oy2, 300.0, places=2)

        # SourceLocation canonical normalized [ymin, xmin, ymax, xmax]
        ny1, nx1, ny2, nx2 = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(100, 50, 200, 150)
        self.assertAlmostEqual(ny1, 100.0 / 800.0, places=4)
        self.assertAlmostEqual(nx1, 200.0 / 1200.0, places=4)
        self.assertAlmostEqual(ny2, 300.0 / 800.0, places=4)
        self.assertAlmostEqual(nx2, 400.0 / 1200.0, places=4)

    def test_tilted_diagram_triggers_bounded_deskew_and_inverse_mapping(self) -> None:
        img = Image.new("RGB", (400, 300), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((70, 80, 330, 220), outline="black", width=4)
        tilted = img.rotate(-5.0, fillcolor="white")
        buf = io.BytesIO()
        tilted.save(buf, format="PNG")

        artifact = load_and_preprocess_image(buf.getvalue(), "tilted.png")
        self.assertNotEqual(artifact.deskew_angle_deg, 0.0)
        self.assertLessEqual(abs(artifact.deskew_angle_deg), 15.0)
        self.assertIsNotNone(artifact.coordinate_mapper.inverse_deskew_matrix)
        ox1, oy1, ox2, oy2 = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(70, 80, 330, 220)
        self.assertLess(ox1, ox2)
        self.assertLess(oy1, oy2)
        ny1, nx1, ny2, nx2 = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(70, 80, 330, 220)
        self.assertTrue(0.0 <= ny1 <= ny2 <= 1.0)
        self.assertTrue(0.0 <= nx1 <= nx2 <= 1.0)


if __name__ == "__main__":
    unittest.main()
