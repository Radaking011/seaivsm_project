"""Offline RapidOCR integration preserving bounding boxes, confidence, and source provenance.

Executes locally via ``rapidocr-onnxruntime`` with zero cloud calls.
All extracted regions remain ``ReviewStatus.DRAFT_EXTRACTION`` and never
automatically promote to confirmed process activities.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Callable, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from src.specification.enums import ContainerFormat, ReviewStatus
from src.specification.image_processing.input_handler import PreprocessedImageArtifact
from src.specification.provenance import SourceLocation

DEFAULT_LOW_CONFIDENCE_THRESHOLD = 0.70
_HAS_ALNUM_PATTERN = re.compile(r"[A-Za-z0-9]")

_OCR_INSTANCE_LOCK = Lock()
_DEFAULT_RAPID_OCR: Optional[Any] = None


def _get_default_rapidocr() -> Any:
    """Lazily initialize the local RapidOCR engine cleanly across calls."""
    global _DEFAULT_RAPID_OCR
    if _DEFAULT_RAPID_OCR is None:
        with _OCR_INSTANCE_LOCK:
            if _DEFAULT_RAPID_OCR is None:
                from rapidocr_onnxruntime import RapidOCR

                _DEFAULT_RAPID_OCR = RapidOCR()
    return _DEFAULT_RAPID_OCR


@dataclass(frozen=True)
class OcrTextRegion:
    """Single text box extracted locally by RapidOCR with source traceability."""

    region_id: str
    text: str
    confidence: float
    polygon_processed: Tuple[Tuple[float, float], ...]
    bbox_processed_xyxy: Tuple[float, float, float, float]
    bbox_original_xyxy: Tuple[float, float, float, float]
    bbox_norm_yxyx: Tuple[float, float, float, float]
    source_location: SourceLocation
    is_low_confidence: bool = False
    is_unreadable_or_noise: bool = False
    review_status: ReviewStatus = ReviewStatus.DRAFT_EXTRACTION

    @property
    def center_processed(self) -> Tuple[float, float]:
        x1, y1, x2, y2 = self.bbox_processed_xyxy
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)

    @property
    def uncertainty_reasons(self) -> List[str]:
        reasons: List[str] = []
        if self.is_low_confidence:
            reasons.append(f"Low OCR confidence ({self.confidence:.2f})")
        if self.is_unreadable_or_noise:
            reasons.append("Text contains no clear alphanumeric content")
        return reasons


@dataclass
class OcrExtractionResult:
    """Structured outcome of offline OCR extraction separate from confirmed ProcessGraph data."""

    source_filename: str
    source_sha256: str
    container_format: ContainerFormat
    ocr_succeeded: bool
    regions: List[OcrTextRegion] = field(default_factory=list)
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    elapsed_seconds: Optional[float] = None
    engine_name: str = "rapidocr-onnxruntime"

    @property
    def uncertain_regions(self) -> List[OcrTextRegion]:
        return [r for r in self.regions if r.is_low_confidence or r.is_unreadable_or_noise]

    @property
    def combined_text(self) -> str:
        return "\n".join(r.text for r in self.regions if r.text)


def _normalize_confidence(raw_conf: Any) -> float:
    try:
        val = float(raw_conf)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return max(0.0, min(1.0, val))


def _parse_polygon_points(raw_box: Any) -> Optional[Tuple[Tuple[float, float], ...]]:
    if raw_box is None:
        return None
    pts: List[Tuple[float, float]] = []
    try:
        for item in raw_box:
            if len(item) < 2:
                return None
            x, y = float(item[0]), float(item[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                return None
            pts.append((x, y))
    except (TypeError, ValueError):
        return None
    if len(pts) < 4:
        return None
    return tuple(pts)


class OfflineOcrEngine:
    """Runs offline RapidOCR extraction over preprocessed image artifacts."""

    def __init__(
        self,
        *,
        low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        ocr_callable: Optional[Callable[[np.ndarray], Tuple[Optional[Sequence[Any]], Any]]] = None,
    ) -> None:
        if not (0.0 <= low_confidence_threshold <= 1.0):
            raise ValueError("low_confidence_threshold must lie within [0.0, 1.0].")
        self.low_confidence_threshold = float(low_confidence_threshold)
        self._ocr_callable = ocr_callable

    def extract(self, artifact: PreprocessedImageArtifact) -> OcrExtractionResult:
        """Run offline OCR on ``artifact``; returns structured diagnostics on failure."""
        warnings: List[str] = []
        try:
            runner = self._ocr_callable if self._ocr_callable is not None else _get_default_rapidocr()
            raw_output = runner(artifact.processed_rgb)
            if isinstance(raw_output, tuple) and len(raw_output) >= 1:
                raw_items = raw_output[0]
                elapsed_raw = raw_output[1] if len(raw_output) > 1 else None
            else:
                raw_items = raw_output
                elapsed_raw = None

            # If primary pass yielded no text, try contrast-enhanced grayscale view for faint scans.
            if (not raw_items) and artifact.contrast_image is not None and self._ocr_callable is None:
                contrast_bgr = cv2.cvtColor(artifact.contrast_image, cv2.COLOR_GRAY2BGR)
                retry_out = runner(contrast_bgr)
                if isinstance(retry_out, tuple) and len(retry_out) >= 1 and retry_out[0]:
                    raw_items = retry_out[0]
                    elapsed_raw = retry_out[1] if len(retry_out) > 1 else elapsed_raw
                    warnings.append("OCR fell back to contrast-enhanced grayscale representation.")
        except Exception as exc:
            return OcrExtractionResult(
                source_filename=artifact.source_filename,
                source_sha256=artifact.original_sha256,
                container_format=artifact.container_format,
                ocr_succeeded=False,
                regions=[],
                low_confidence_threshold=self.low_confidence_threshold,
                error_message=f"Offline OCR failed safely: {exc}",
                warnings=warnings,
            )

        elapsed_sec: Optional[float] = None
        if isinstance(elapsed_raw, (list, tuple)) and elapsed_raw:
            try:
                elapsed_sec = float(sum(float(x) for x in elapsed_raw))
            except (TypeError, ValueError):
                elapsed_sec = None
        elif isinstance(elapsed_raw, (int, float)) and math.isfinite(elapsed_raw):
            elapsed_sec = float(elapsed_raw)

        regions: List[OcrTextRegion] = []
        if raw_items:
            parsed_candidates: List[Tuple[Tuple[Tuple[float, float], ...], str, float]] = []
            for item in raw_items:
                if not isinstance(item, (list, tuple)) or len(item) < 3:
                    continue
                poly = _parse_polygon_points(item[0])
                if poly is None:
                    continue
                text_str = str(item[1] if item[1] is not None else "").strip()
                conf = _normalize_confidence(item[2])
                parsed_candidates.append((poly, text_str, conf))

            # Deterministic reading order: top-to-bottom bands then left-to-right
            parsed_candidates.sort(
                key=lambda entry: (
                    round(min(p[1] for p in entry[0]) / 15.0),
                    min(p[0] for p in entry[0]),
                )
            )

            for idx, (poly, text_str, conf) in enumerate(parsed_candidates, start=1):
                xs = [p[0] for p in poly]
                ys = [p[1] for p in poly]
                px_min = max(0.0, min(xs))
                py_min = max(0.0, min(ys))
                px_max = min(float(artifact.processed_width), max(xs))
                py_max = min(float(artifact.processed_height), max(ys))
                if px_max < px_min:
                    px_min, px_max = px_max, px_min
                if py_max < py_min:
                    py_min, py_max = py_max, py_min

                orig_xyxy = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(
                    px_min, py_min, px_max, py_max
                )
                norm_yxyx = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(
                    px_min, py_min, px_max, py_max
                )
                region_id = f"ocr_{idx:03d}"
                is_low_conf = conf < self.low_confidence_threshold
                is_unreadable = (not text_str) or (_HAS_ALNUM_PATTERN.search(text_str) is None)

                loc = SourceLocation(
                    source_file_name=artifact.source_filename,
                    source_format=artifact.container_format,
                    bounding_box_norm=norm_yxyx,
                    element_id=region_id,
                    source_sha256=artifact.original_sha256,
                )
                regions.append(
                    OcrTextRegion(
                        region_id=region_id,
                        text=text_str,
                        confidence=round(conf, 4),
                        polygon_processed=poly,
                        bbox_processed_xyxy=(px_min, py_min, px_max, py_max),
                        bbox_original_xyxy=orig_xyxy,
                        bbox_norm_yxyx=norm_yxyx,
                        source_location=loc,
                        is_low_confidence=is_low_conf,
                        is_unreadable_or_noise=is_unreadable,
                        review_status=ReviewStatus.DRAFT_EXTRACTION,
                    )
                )

        if not regions:
            warnings.append("No text regions were detected in the uploaded image.")

        return OcrExtractionResult(
            source_filename=artifact.source_filename,
            source_sha256=artifact.original_sha256,
            container_format=artifact.container_format,
            ocr_succeeded=True,
            regions=regions,
            low_confidence_threshold=self.low_confidence_threshold,
            error_message=None,
            warnings=warnings,
            elapsed_seconds=elapsed_sec,
        )

    def extract_region_crop(
        self,
        artifact: PreprocessedImageArtifact,
        bbox_processed_xyxy: Tuple[float, float, float, float],
        *,
        region_id_prefix: str = "ocr_crop",
        start_index: int = 1,
    ) -> List[OcrTextRegion]:
        """Run offline OCR on a padded crop inside a detected shape when full-page OCR missed short text."""
        x1, y1, x2, y2 = bbox_processed_xyxy
        h, w = artifact.processed_rgb.shape[:2]
        # Inset slightly or pad inside shape avoiding thick outer border lines interfering with DBNet
        inset_x1 = max(0, int(math.floor(x1)) + 4)
        inset_y1 = max(0, int(math.floor(y1)) + 4)
        inset_x2 = min(w, int(math.ceil(x2)) - 4)
        inset_y2 = min(h, int(math.ceil(y2)) - 4)
        if inset_x2 - inset_x1 < 12 or inset_y2 - inset_y1 < 10:
            return []

        crop = artifact.processed_rgb[inset_y1:inset_y2, inset_x1:inset_x2]
        # Upscale small crops 2x and pad with white border so RapidOCR DBNet detects short labels like 'End'
        scale = 2.0 if min(crop.shape[0], crop.shape[1]) < 160 else 1.0
        if scale != 1.0:
            crop_resized = cv2.resize(
                crop,
                (int(round(crop.shape[1] * scale)), int(round(crop.shape[0] * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        else:
            crop_resized = crop
        pad_px = 24
        padded = cv2.copyMakeBorder(
            crop_resized, pad_px, pad_px, pad_px, pad_px, cv2.BORDER_CONSTANT, value=(255, 255, 255)
        )

        try:
            runner = self._ocr_callable if self._ocr_callable is not None else _get_default_rapidocr()
            raw_output = runner(padded)
            raw_items = raw_output[0] if isinstance(raw_output, tuple) and len(raw_output) >= 1 else raw_output
        except Exception:
            return []

        if not raw_items:
            return []

        recovered: List[OcrTextRegion] = []
        for offset, item in enumerate(raw_items):
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            poly_crop = _parse_polygon_points(item[0])
            if poly_crop is None:
                continue
            text_str = str(item[1] if item[1] is not None else "").strip()
            if not text_str:
                continue
            conf = _normalize_confidence(item[2])
            poly_proc = tuple(
                (
                    inset_x1 + max(0.0, (pt[0] - pad_px) / scale),
                    inset_y1 + max(0.0, (pt[1] - pad_px) / scale),
                )
                for pt in poly_crop
            )
            xs = [p[0] for p in poly_proc]
            ys = [p[1] for p in poly_proc]
            px_min, px_max = max(0.0, min(xs)), min(float(w), max(xs))
            py_min, py_max = max(0.0, min(ys)), min(float(h), max(ys))
            orig_xyxy = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(
                px_min, py_min, px_max, py_max
            )
            norm_yxyx = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(
                px_min, py_min, px_max, py_max
            )
            reg_id = f"{region_id_prefix}_{start_index + offset:03d}"
            loc = SourceLocation(
                source_file_name=artifact.source_filename,
                source_format=artifact.container_format,
                bounding_box_norm=norm_yxyx,
                element_id=reg_id,
                source_sha256=artifact.original_sha256,
            )
            recovered.append(
                OcrTextRegion(
                    region_id=reg_id,
                    text=text_str,
                    confidence=round(conf, 4),
                    polygon_processed=poly_proc,
                    bbox_processed_xyxy=(px_min, py_min, px_max, py_max),
                    bbox_original_xyxy=orig_xyxy,
                    bbox_norm_yxyx=norm_yxyx,
                    source_location=loc,
                    is_low_confidence=(conf < self.low_confidence_threshold),
                    is_unreadable_or_noise=(_HAS_ALNUM_PATTERN.search(text_str) is None),
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )
            )
        return recovered
