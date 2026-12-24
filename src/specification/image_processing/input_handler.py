"""Image validation and coordinate-traceable preprocessing for flowchart ingestion.

Handles PNG and JPG/JPEG image inputs safely:
- Validates extensions alongside actual container/magic signatures via Pillow.
- Enforces file-size and pixel-dimension bounds against malformed payloads.
- Preserves original image bytes and SHA-256 checksums without mutation.
- Produces preprocessed images (grayscale, denoise, CLAHE contrast, thresholding,
  bounded deskew, aspect-preserving resize) while preserving bijective coordinate
  mapping back to original pixel space and canonical normalized [ymin, xmin, ymax, xmax].
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from src.specification.enums import ContainerFormat


DEFAULT_MAX_IMAGE_FILE_BYTES = 15 * 1024 * 1024  # 15 MiB
DEFAULT_MIN_IMAGE_DIM = 32
DEFAULT_MAX_IMAGE_DIM = 10000
DEFAULT_MAX_IMAGE_PIXELS = 40_000_000
DEFAULT_TARGET_MAX_WORK_DIM = 2000

_EXTENSION_TO_EXPECTED_PIL = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
}
_PIL_TO_CONTAINER_FORMAT = {
    "PNG": ContainerFormat.PNG,
    "JPEG": ContainerFormat.JPG,
}


class ImageInputError(ValueError):
    """Base error raised when an uploaded image fails validation or decoding."""


class UnsupportedImageFormatError(ImageInputError):
    """Raised when the file extension or decoded image container is not PNG/JPEG."""


class CorruptedImageError(ImageInputError):
    """Raised when an image payload is empty, truncated, or cannot be decoded."""


class ImageSizeLimitError(ImageInputError):
    """Raised when an image exceeds byte-size or pixel-dimension limits."""


@dataclass(frozen=True)
class ImageValidationLimits:
    """Configurable safety bounds for uploaded raster flowchart images."""

    max_file_bytes: int = DEFAULT_MAX_IMAGE_FILE_BYTES
    min_width: int = DEFAULT_MIN_IMAGE_DIM
    min_height: int = DEFAULT_MIN_IMAGE_DIM
    max_width: int = DEFAULT_MAX_IMAGE_DIM
    max_height: int = DEFAULT_MAX_IMAGE_DIM
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS


@dataclass(frozen=True)
class PreprocessingConfig:
    """Controls image preprocessing stages prior to OCR and geometric extraction."""

    enable_grayscale: bool = True
    enable_denoise: bool = True
    enable_contrast: bool = True
    enable_threshold: bool = True
    enable_deskew: bool = True
    max_working_dimension: int = DEFAULT_TARGET_MAX_WORK_DIM
    max_abs_deskew_deg: float = 15.0
    min_abs_deskew_deg: float = 0.5


@dataclass(frozen=True)
class CoordinateMapper:
    """Maps processed-image coordinates back to original-image pixels and normalized [0, 1]."""

    original_width: int
    original_height: int
    processed_width: int
    processed_height: int
    scale_x: float
    scale_y: float
    deskew_angle_deg: float = 0.0
    # 2x3 inverse affine matrix mapping processed (x, y) -> scaled pre-deskew (x, y)
    inverse_deskew_matrix: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None

    def processed_point_to_original(self, x: float, y: float) -> Tuple[float, float]:
        """Map a point (x, y) from processed pixel space into original pixel space."""
        px, py = float(x), float(y)
        if self.inverse_deskew_matrix is not None:
            r0, r1 = self.inverse_deskew_matrix
            ux = r0[0] * px + r0[1] * py + r0[2]
            uy = r1[0] * px + r1[1] * py + r1[2]
        else:
            ux, uy = px, py
        ox = ux / self.scale_x if self.scale_x > 0 else ux
        oy = uy / self.scale_y if self.scale_y > 0 else uy
        ox = max(0.0, min(float(self.original_width), ox))
        oy = max(0.0, min(float(self.original_height), oy))
        return ox, oy

    def processed_bbox_to_original_xyxy(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
    ) -> Tuple[float, float, float, float]:
        """Map a processed axis-aligned bbox (xmin, ymin, xmax, ymax) to original pixel bounds."""
        corners = (
            (xmin, ymin),
            (xmax, ymin),
            (xmax, ymax),
            (xmin, ymax),
        )
        mapped = [self.processed_point_to_original(cx, cy) for cx, cy in corners]
        ox_vals = [p[0] for p in mapped]
        oy_vals = [p[1] for p in mapped]
        ox_min = max(0.0, min(ox_vals))
        oy_min = max(0.0, min(oy_vals))
        ox_max = min(float(self.original_width), max(ox_vals))
        oy_max = min(float(self.original_height), max(oy_vals))
        if ox_max < ox_min:
            ox_min, ox_max = ox_max, ox_min
        if oy_max < oy_min:
            oy_min, oy_max = oy_max, oy_min
        return ox_min, oy_min, ox_max, oy_max

    def original_bbox_to_norm_yxyx(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
    ) -> Tuple[float, float, float, float]:
        """Normalize original pixel bounds to SourceLocation [ymin, xmin, ymax, xmax] within [0, 1]."""
        w = max(1.0, float(self.original_width))
        h = max(1.0, float(self.original_height))
        ny_min = max(0.0, min(1.0, float(ymin) / h))
        nx_min = max(0.0, min(1.0, float(xmin) / w))
        ny_max = max(0.0, min(1.0, float(ymax) / h))
        nx_max = max(0.0, min(1.0, float(xmax) / w))
        if ny_max < ny_min:
            ny_min, ny_max = ny_max, ny_min
        if nx_max < nx_min:
            nx_min, nx_max = nx_max, nx_min
        return (round(ny_min, 6), round(nx_min, 6), round(ny_max, 6), round(nx_max, 6))

    def processed_bbox_to_norm_yxyx(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
    ) -> Tuple[float, float, float, float]:
        """Map processed pixel bounds directly to canonical SourceLocation [ymin, xmin, ymax, xmax]."""
        ox_min, oy_min, ox_max, oy_max = self.processed_bbox_to_original_xyxy(xmin, ymin, xmax, ymax)
        return self.original_bbox_to_norm_yxyx(ox_min, oy_min, ox_max, oy_max)


@dataclass
class PreprocessedImageArtifact:
    """Holds immutable original payload metadata alongside preprocessed extraction matrices."""

    source_filename: str
    container_format: ContainerFormat
    original_bytes: bytes
    original_sha256: str
    original_width: int
    original_height: int
    processed_width: int
    processed_height: int
    processed_rgb: np.ndarray
    gray_image: np.ndarray
    denoised_image: np.ndarray
    contrast_image: np.ndarray
    binary_image: np.ndarray
    coordinate_mapper: CoordinateMapper
    deskew_angle_deg: float = 0.0
    applied_steps: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def encode_image_array_to_png_bytes(image_array: np.ndarray) -> bytes:
    """Encode an RGB or grayscale numpy uint8 array into PNG bytes without mutating originals."""
    if image_array.ndim == 2:
        pil_img = Image.fromarray(image_array, mode="L")
    else:
        pil_img = Image.fromarray(image_array, mode="RGB")
    buf = io.BytesIO()
    pil_img.save(buf, format="PNG")
    return buf.getvalue()


def _estimate_skew_angle_deg(binary_fg_white: np.ndarray, max_abs_deg: float) -> float:
    """Estimate dominant near-horizontal/vertical text/edge skew angle in [-max_abs_deg, max_abs_deg]."""
    edges = cv2.Canny(binary_fg_white, 50, 150, apertureSize=3)
    lines = cv2.HoughLinesP(
        edges,
        rho=1.0,
        theta=np.pi / 180.0,
        threshold=40,
        minLineLength=max(24, min(binary_fg_white.shape[:2]) // 12),
        maxLineGap=10,
    )
    if lines is None or len(lines) == 0:
        return 0.0

    angles: List[float] = []
    for line in np.reshape(lines, (-1, 4)):
        x1, y1, x2, y2 = line
        dx = float(x2 - x1)
        dy = float(y2 - y1)
        length = float(np.hypot(dx, dy))
        if length < 20.0:
            continue
        raw_deg = float(np.degrees(np.arctan2(dy, dx)))
        # Fold angle into nearest orthogonal axis offset [-45, 45]
        while raw_deg <= -45.0:
            raw_deg += 90.0
        while raw_deg > 45.0:
            raw_deg -= 90.0
        if abs(raw_deg) <= max_abs_deg:
            angles.append(raw_deg)

    if len(angles) < 3:
        return 0.0
    return float(np.median(angles))


def load_and_preprocess_image(
    image_bytes: bytes,
    filename: str,
    *,
    limits: Optional[ImageValidationLimits] = None,
    config: Optional[PreprocessingConfig] = None,
) -> PreprocessedImageArtifact:
    """Validate uploaded PNG/JPG bytes and construct a traceably preprocessed working image.

    Preserves ``image_bytes`` untouched and never writes back to source payloads.
    """
    limits = limits or ImageValidationLimits()
    config = config or PreprocessingConfig()

    clean_name = Path(filename or "").name.strip()
    if not clean_name:
        raise UnsupportedImageFormatError("Uploaded filename cannot be empty.")

    ext = Path(clean_name).suffix.lower()
    if ext not in _EXTENSION_TO_EXPECTED_PIL:
        raise UnsupportedImageFormatError(
            f"Unsupported image extension '{ext or '<none>'}'. Only PNG, JPG, and JPEG are accepted."
        )

    if not isinstance(image_bytes, (bytes, bytearray)) or len(image_bytes) == 0:
        raise CorruptedImageError("Uploaded image payload is empty.")

    payload = bytes(image_bytes)
    if len(payload) > limits.max_file_bytes:
        raise ImageSizeLimitError(
            f"Image size ({len(payload):,} bytes) exceeds limit ({limits.max_file_bytes:,} bytes)."
        )

    sha256_hex = hashlib.sha256(payload).hexdigest()

    prev_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = limits.max_pixels
    try:
        with Image.open(io.BytesIO(payload)) as probe:
            actual_pil_format = (probe.format or "").upper()
            if actual_pil_format not in _PIL_TO_CONTAINER_FORMAT:
                raise UnsupportedImageFormatError(
                    f"Unsupported image content format '{actual_pil_format or 'UNKNOWN'}'. "
                    "Only valid PNG and JPEG images are permitted."
                )
            probe.verify()

        with Image.open(io.BytesIO(payload)) as img:
            img.load()
            actual_pil_format = (img.format or "").upper()
            expected_pil_format = _EXTENSION_TO_EXPECTED_PIL[ext]
            warnings: List[str] = []
            if actual_pil_format != expected_pil_format:
                warnings.append(
                    f"Filename extension '{ext}' differs from detected container '{actual_pil_format}'; "
                    "using actual decoded container format."
                )
            container_format = _PIL_TO_CONTAINER_FORMAT[actual_pil_format]

            transposed = ImageOps.exif_transpose(img)
            rgb_pil = transposed.convert("RGB")
            orig_w, orig_h = rgb_pil.size
    except ImageInputError:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageSizeLimitError(f"Image exceeds safe decompression pixel limits: {exc}") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise CorruptedImageError(f"Unable to decode '{clean_name}' as a valid image: {exc}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max_pixels

    if orig_w < limits.min_width or orig_h < limits.min_height:
        raise ImageSizeLimitError(
            f"Image dimensions ({orig_w}x{orig_h}) are smaller than minimum "
            f"({limits.min_width}x{limits.min_height})."
        )
    if orig_w > limits.max_width or orig_h > limits.max_height or (orig_w * orig_h) > limits.max_pixels:
        raise ImageSizeLimitError(
            f"Image dimensions ({orig_w}x{orig_h}) exceed maximum allowed bounds "
            f"({limits.max_width}x{limits.max_height}, {limits.max_pixels:,} pixels)."
        )

    applied_steps: List[str] = ["validate_format_and_decode"]
    working_rgb = np.array(rgb_pil, dtype=np.uint8)

    # Aspect-preserving downscale only when exceeding working bound
    max_dim = max(orig_w, orig_h)
    scale_x = 1.0
    scale_y = 1.0
    if config.max_working_dimension > 0 and max_dim > config.max_working_dimension:
        ratio = float(config.max_working_dimension) / float(max_dim)
        target_w = max(1, int(round(orig_w * ratio)))
        target_h = max(1, int(round(orig_h * ratio)))
        working_rgb = cv2.resize(working_rgb, (target_w, target_h), interpolation=cv2.INTER_AREA)
        scale_x = float(target_w) / float(orig_w)
        scale_y = float(target_h) / float(orig_h)
        applied_steps.append(f"resize({orig_w}x{orig_h}->{target_w}x{target_h})")

    work_h, work_w = working_rgb.shape[:2]

    # Grayscale + denoise + contrast + adaptive threshold prior to skew check
    if config.enable_grayscale:
        gray = cv2.cvtColor(working_rgb, cv2.COLOR_RGB2GRAY)
        applied_steps.append("grayscale")
    else:
        gray = cv2.cvtColor(working_rgb, cv2.COLOR_RGB2GRAY)

    if config.enable_denoise:
        denoised = cv2.GaussianBlur(gray, (3, 3), 0)
        applied_steps.append("gaussian_denoise")
    else:
        denoised = gray.copy()

    if config.enable_contrast:
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        contrast = clahe.apply(denoised)
        applied_steps.append("clahe_contrast")
    else:
        contrast = denoised.copy()

    if config.enable_threshold:
        binary = cv2.adaptiveThreshold(
            contrast,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV,
            21,
            10,
        )
        applied_steps.append("adaptive_threshold_inv")
    else:
        _, binary = cv2.threshold(contrast, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    deskew_angle = 0.0
    inverse_matrix: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None
    if config.enable_deskew:
        est_angle = _estimate_skew_angle_deg(binary, config.max_abs_deskew_deg)
        if config.min_abs_deskew_deg <= abs(est_angle) <= config.max_abs_deskew_deg:
            center = (work_w / 2.0, work_h / 2.0)
            rot_mat = cv2.getRotationMatrix2D(center, est_angle, 1.0)
            inv_mat = cv2.getRotationMatrix2D(center, -est_angle, 1.0)
            working_rgb = cv2.warpAffine(
                working_rgb,
                rot_mat,
                (work_w, work_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=(255, 255, 255),
            )
            gray = cv2.warpAffine(
                gray,
                rot_mat,
                (work_w, work_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=255,
            )
            denoised = cv2.warpAffine(
                denoised,
                rot_mat,
                (work_w, work_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=255,
            )
            contrast = cv2.warpAffine(
                contrast,
                rot_mat,
                (work_w, work_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=255,
            )
            binary = cv2.warpAffine(
                binary,
                rot_mat,
                (work_w, work_h),
                flags=cv2.INTER_NEAREST,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
            deskew_angle = round(est_angle, 4)
            inverse_matrix = (
                (float(inv_mat[0, 0]), float(inv_mat[0, 1]), float(inv_mat[0, 2])),
                (float(inv_mat[1, 0]), float(inv_mat[1, 1]), float(inv_mat[1, 2])),
            )
            applied_steps.append(f"deskew({deskew_angle:+.2f}deg)")

    mapper = CoordinateMapper(
        original_width=orig_w,
        original_height=orig_h,
        processed_width=work_w,
        processed_height=work_h,
        scale_x=scale_x,
        scale_y=scale_y,
        deskew_angle_deg=deskew_angle,
        inverse_deskew_matrix=inverse_matrix,
    )

    return PreprocessedImageArtifact(
        source_filename=clean_name,
        container_format=container_format,
        original_bytes=payload,
        original_sha256=sha256_hex,
        original_width=orig_w,
        original_height=orig_h,
        processed_width=work_w,
        processed_height=work_h,
        processed_rgb=working_rgb,
        gray_image=gray,
        denoised_image=denoised,
        contrast_image=contrast,
        binary_image=binary,
        coordinate_mapper=mapper,
        deskew_angle_deg=deskew_angle,
        applied_steps=applied_steps,
        warnings=warnings,
    )
