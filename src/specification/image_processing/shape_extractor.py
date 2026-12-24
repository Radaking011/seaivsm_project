"""OpenCV Headless geometric shape and directional connector extraction for flowcharts.

Detects candidate shapes (rectangles, diamonds, start/end terminators, unknown shapes)
and candidate connectors (directional arrows vs undirected/crossing lines).
Uncertain or ambiguous geometries are preserved with explicit flags rather than
silently resolved or inferred without visual evidence.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from src.specification.enums import ContainerFormat, ReviewStatus
from src.specification.image_processing.input_handler import PreprocessedImageArtifact
from src.specification.image_processing.ocr_engine import OcrExtractionResult
from src.specification.provenance import SourceLocation


class CandidateShapeType(str, Enum):
    RECTANGLE = "RECTANGLE"
    DIAMOND = "DIAMOND"
    TERMINATOR = "TERMINATOR"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class CandidateShape:
    """Candidate geometric flowchart node extracted from contour analysis."""

    shape_id: str
    shape_type: CandidateShapeType
    bbox_processed_xyxy: Tuple[float, float, float, float]
    bbox_original_xyxy: Tuple[float, float, float, float]
    bbox_norm_yxyx: Tuple[float, float, float, float]
    center_processed: Tuple[float, float]
    area_px: float
    aspect_ratio: float
    extent: float
    solidity: float
    vertex_count: int
    confidence: float
    source_location: SourceLocation
    is_ambiguous: bool = False
    ambiguity_reasons: Tuple[str, ...] = ()
    review_status: ReviewStatus = ReviewStatus.DRAFT_EXTRACTION


@dataclass(frozen=True)
class CandidateConnector:
    """Candidate directed or undirected connector extracted between flowchart elements."""

    connector_id: str
    bbox_processed_xyxy: Tuple[float, float, float, float]
    bbox_original_xyxy: Tuple[float, float, float, float]
    bbox_norm_yxyx: Tuple[float, float, float, float]
    start_point_processed: Tuple[float, float]
    end_point_processed: Tuple[float, float]
    has_arrowhead: bool
    direction_known: bool
    source_shape_id: Optional[str]
    target_shape_id: Optional[str]
    confidence: float
    source_location: SourceLocation
    is_ambiguous: bool = False
    is_crossing_or_branching: bool = False
    ambiguity_reasons: Tuple[str, ...] = ()
    review_status: ReviewStatus = ReviewStatus.DRAFT_EXTRACTION


@dataclass
class GeometryExtractionResult:
    """All candidate geometric elements and diagnostics extracted from an image."""

    source_filename: str
    source_sha256: str
    container_format: ContainerFormat
    shapes: List[CandidateShape] = field(default_factory=list)
    connectors: List[CandidateConnector] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ShapeExtractorConfig:
    """Configurable thresholds for contour and connector detection."""

    min_shape_area_px: float = 550.0
    max_shape_area_fraction: float = 0.72
    min_shape_dim_px: int = 26
    min_connector_span_px: float = 18.0
    max_connector_snap_px: float = 34.0
    ambiguity_snap_delta_px: float = 6.0


def _bbox_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1e-6, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1e-6, (bx2 - bx1) * (by2 - by1))
    return inter / max(1e-6, area_a + area_b - inter)


def _point_to_bbox_distance(pt: Tuple[float, float], bbox: Tuple[float, float, float, float]) -> float:
    px, py = pt
    x1, y1, x2, y2 = bbox
    dx = max(x1 - px, 0.0, px - x2)
    dy = max(y1 - py, 0.0, py - y2)
    return float(math.hypot(dx, dy))


def _classify_contour(
    contour: np.ndarray,
    *,
    img_w: int,
    img_h: int,
) -> Tuple[CandidateShapeType, float, bool, Tuple[str, ...], int, float, float]:
    area = float(cv2.contourArea(contour))
    peri = float(cv2.arcLength(contour, True))
    x, y, w, h = cv2.boundingRect(contour)
    extent = area / max(1.0, float(w * h))

    hull = cv2.convexHull(contour)
    hull_area = float(cv2.contourArea(hull))
    solidity = area / max(1.0, hull_area)

    approx_fine = cv2.approxPolyDP(contour, 0.025 * peri, True)
    approx_coarse = cv2.approxPolyDP(contour, 0.045 * peri, True)
    v_fine = len(approx_fine)
    v_coarse = len(approx_coarse)

    (_, _), (rw, rh), _ = cv2.minAreaRect(contour)
    min_rect_area = max(1.0, float(rw * rh))
    rect_extent = area / min_rect_area
    circularity = (4.0 * math.pi * area) / max(1e-6, peri * peri)

    reasons: List[str] = []

    # Reject whole-page outer frames
    if w > 0.90 * img_w and h > 0.90 * img_h:
        return CandidateShapeType.UNKNOWN, 0.0, True, ("Outer image frame ignored",), v_coarse, extent, solidity

    # Diamond check: 4-vertex rotated rhombus (~0.5 axis extent, high minAreaRect extent, vertices near midpoints)
    if v_coarse == 4 and 0.36 <= extent <= 0.66 and rect_extent >= 0.72 and solidity >= 0.85:
        pts = np.reshape(approx_coarse, (-1, 2))
        mid_top_dist = min(abs(float(p[0]) - (x + w / 2.0)) / max(1.0, float(w)) for p in pts)
        if mid_top_dist < 0.18:
            conf = 0.88 if rect_extent >= 0.84 else 0.72
            return CandidateShapeType.DIAMOND, conf, False, (), v_coarse, extent, solidity

    # Rectangle check: 4 sharp corners filling bounding box cleanly
    if v_coarse == 4 and extent >= 0.82 and rect_extent >= 0.85 and solidity >= 0.90:
        conf = 0.90 if extent >= 0.90 else 0.78
        return CandidateShapeType.RECTANGLE, conf, False, (), v_coarse, extent, solidity

    # Terminator check: circle/ellipse/pill stadium with curved ends and >=6 fine vertices
    aspect = max(w, h) / max(1.0, float(min(w, h)))
    if solidity >= 0.86 and v_fine >= 6:
        if (0.64 <= extent <= 0.88 and circularity >= 0.65) or (
            aspect >= 1.35 and 0.72 <= extent <= 0.91 and v_coarse >= 5
        ):
            conf = 0.84 if circularity >= 0.72 or extent <= 0.87 else 0.68
            ambig = conf < 0.75
            if ambig:
                reasons.append("Borderline rounded rectangle vs terminator oval")
            return CandidateShapeType.TERMINATOR, conf, ambig, tuple(reasons), v_fine, extent, solidity

    # Soft fallback for slightly rounded rectangles that approximate to 4 coarse or 5-8 fine corners with high extent
    if extent >= 0.88 and solidity >= 0.88:
        reasons.append("Slightly rounded or irregular quadrilateral boundary")
        return CandidateShapeType.RECTANGLE, 0.68, True, tuple(reasons), v_fine, extent, solidity

    reasons.append(
        f"Unclassified closed contour (vertices={v_coarse}/{v_fine}, extent={extent:.2f}, solidity={solidity:.2f})"
    )
    return CandidateShapeType.UNKNOWN, 0.45, True, tuple(reasons), v_fine, extent, solidity


def _fill_small_internal_holes(mask_roi: np.ndarray, max_hole_area: float = 250.0) -> np.ndarray:
    """Fill tiny enclosed loops (e.g. hollowed adaptive-thresholded arrowheads) prior to thinning."""
    filled = mask_roi.copy()
    contours, hier = cv2.findContours(filled, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if contours and hier is not None:
        h = hier[0]
        for idx, contour in enumerate(contours):
            if int(h[idx][3]) >= 0 and float(cv2.contourArea(contour)) <= max_hole_area:
                cv2.drawContours(filled, contours, idx, 255, thickness=-1)
    return filled


def _morphological_skeleton(mask_roi: np.ndarray) -> np.ndarray:
    """Compute an 8-connected 1-pixel topological skeleton via vectorized Zhang-Suen thinning."""
    solid = _fill_small_internal_holes(mask_roi)
    img = (solid > 0).astype(np.uint8)
    padded = np.pad(img, 1, mode="constant", constant_values=0)

    def _thin_step(grid: np.ndarray, step: int) -> np.ndarray:
        p2 = grid[0:-2, 1:-1]
        p3 = grid[0:-2, 2:]
        p4 = grid[1:-1, 2:]
        p5 = grid[2:, 2:]
        p6 = grid[2:, 1:-1]
        p7 = grid[2:, 0:-2]
        p8 = grid[1:-1, 0:-2]
        p9 = grid[0:-2, 0:-2]

        neighbors = [p2, p3, p4, p5, p6, p7, p8, p9]
        b = p2 + p3 + p4 + p5 + p6 + p7 + p8 + p9
        transitions = np.zeros_like(b, dtype=np.uint8)
        for a, nxt in zip(neighbors, neighbors[1:] + [p2]):
            transitions += ((a == 0) & (nxt == 1)).astype(np.uint8)

        center = grid[1:-1, 1:-1] == 1
        cond_b = (b >= 2) & (b <= 6)
        cond_a = transitions == 1
        if step == 1:
            cond_1 = (p2 * p4 * p6) == 0
            cond_2 = (p4 * p6 * p8) == 0
        else:
            cond_1 = (p2 * p4 * p8) == 0
            cond_2 = (p2 * p6 * p8) == 0
        return center & cond_b & cond_a & cond_1 & cond_2

    for _ in range(120):
        changed = False
        m1 = _thin_step(padded, 1)
        if np.any(m1):
            padded[1:-1, 1:-1][m1] = 0
            changed = True
        m2 = _thin_step(padded, 2)
        if np.any(m2):
            padded[1:-1, 1:-1][m2] = 0
            changed = True
        if not changed:
            break

    return padded[1:-1, 1:-1] * 255


def _prune_short_spurs(skel: np.ndarray, max_spur_len: int = 8) -> np.ndarray:
    """Remove shortest staircase/arrowhead side spurs attached to junctions without shortening main tips."""
    fg = (skel > 0).astype(np.uint8)
    h, w = fg.shape

    def _neighbors(y: int, x: int) -> List[Tuple[int, int]]:
        res: List[Tuple[int, int]] = []
        for ny in range(max(0, y - 1), min(h, y + 2)):
            for nx in range(max(0, x - 1), min(w, x + 2)):
                if (ny != y or nx != x) and fg[ny, nx]:
                    res.append((ny, nx))
        return res

    while True:
        ys, xs = np.where(fg > 0)
        endpoints = [(y, x) for y, x in zip(ys.tolist(), xs.tolist()) if len(_neighbors(y, x)) == 1]
        candidate_spurs: List[Tuple[int, Tuple[int, int], List[Tuple[int, int]]]] = []
        for ey, ex in endpoints:
            path: List[Tuple[int, int]] = [(ey, ex)]
            prev: Optional[Tuple[int, int]] = None
            curr = (ey, ex)
            for _ in range(max_spur_len):
                nbrs = [p for p in _neighbors(curr[0], curr[1]) if p != prev]
                if len(nbrs) == 0:
                    break
                if len(nbrs) >= 2:
                    candidate_spurs.append((len(path), curr, path))
                    break
                nxt = nbrs[0]
                if len(_neighbors(nxt[0], nxt[1])) >= 3:
                    candidate_spurs.append((len(path), nxt, path))
                    break
                path.append(nxt)
                prev, curr = curr, nxt

        if not candidate_spurs:
            break
        # Prune strictly shortest spur per pass so junction drops degree cleanly without deleting real tips
        candidate_spurs.sort(key=lambda item: item[0])
        pruned_any = False
        for _, junction_pt, spur_path in candidate_spurs:
            if len(_neighbors(junction_pt[0], junction_pt[1])) >= 3:
                for py, px in spur_path:
                    fg[py, px] = 0
                pruned_any = True
                break
        if not pruned_any:
            break
    return fg * 255


def _analyze_skeleton_topology(skel: np.ndarray) -> Tuple[List[Tuple[int, int]], int]:
    """Return degree-1 endpoints (x, y) and count of branch/crossing pixels (degree >= 3)."""
    pruned = _prune_short_spurs(skel, max_spur_len=8)
    fg = (pruned > 0).astype(np.uint8)
    ys, xs = np.where(fg > 0)
    if len(xs) == 0:
        return [], 0

    h, w = fg.shape
    endpoints: List[Tuple[int, int]] = []
    junction_count = 0
    for y, x in zip(ys.tolist(), xs.tolist()):
        y0, y1 = max(0, y - 1), min(h, y + 2)
        x0, x1 = max(0, x - 1), min(w, x + 2)
        neighbors = int(fg[y0:y1, x0:x1].sum()) - 1
        if neighbors <= 1:
            endpoints.append((x, y))
        elif neighbors >= 3:
            junction_count += 1
    return endpoints, junction_count


def _cluster_close_points(
    points: List[Tuple[float, float]], min_sep_px: float = 8.0
) -> List[Tuple[float, float]]:
    clustered: List[Tuple[float, float]] = []
    for px, py in points:
        if not any(math.hypot(px - cx, py - cy) <= min_sep_px for cx, cy in clustered):
            clustered.append((px, py))
    return clustered


def _endpoint_arrowhead_score(
    comp_mask: np.ndarray,
    dist_map: np.ndarray,
    pt_local: Tuple[float, float],
    probe_radius: float = 16.0,
) -> Tuple[float, float]:
    """Measure local mass and max distance-transform radius near an endpoint (arrowhead cue)."""
    h, w = comp_mask.shape
    px, py = pt_local
    x0 = max(0, int(math.floor(px - probe_radius)))
    x1 = min(w, int(math.ceil(px + probe_radius + 1)))
    y0 = max(0, int(math.floor(py - probe_radius)))
    y1 = min(h, int(math.ceil(py + probe_radius + 1)))
    if x1 <= x0 or y1 <= y0:
        return 0.0, 0.0

    yy, xx = np.ogrid[y0:y1, x0:x1]
    circle = ((xx - px) ** 2 + (yy - py) ** 2) <= (probe_radius ** 2)
    roi_mask = (comp_mask[y0:y1, x0:x1] > 0) & circle
    mass = float(np.count_nonzero(roi_mask))
    if mass == 0.0:
        return 0.0, 0.0
    max_thick = float(np.max(dist_map[y0:y1, x0:x1][roi_mask]))
    return mass, max_thick


def _snap_endpoint_to_shape(
    pt: Tuple[float, float],
    shapes: List[CandidateShape],
    *,
    max_snap_px: float,
    ambiguity_delta_px: float,
) -> Tuple[Optional[str], bool]:
    """Attach a connector endpoint to nearest shape boundary within threshold."""
    if not shapes:
        return None, False
    scored = sorted(
        (
            (_point_to_bbox_distance(pt, sh.bbox_processed_xyxy), sh.shape_id)
            for sh in shapes
        ),
        key=lambda item: item[0],
    )
    best_dist, best_id = scored[0]
    if best_dist > max_snap_px:
        return None, False
    is_ambig = len(scored) > 1 and (scored[1][0] <= max_snap_px) and (scored[1][0] - best_dist <= ambiguity_delta_px)
    return best_id, is_ambig


class FlowchartShapeExtractor:
    """Detects candidate flowchart shapes and connectors using OpenCV Headless."""

    def __init__(self, config: Optional[ShapeExtractorConfig] = None) -> None:
        self.config = config or ShapeExtractorConfig()

    def extract(
        self,
        artifact: PreprocessedImageArtifact,
        ocr_result: Optional[OcrExtractionResult] = None,
    ) -> GeometryExtractionResult:
        """Extract candidate shapes and directional connectors without fabricating edges."""
        img_h, img_w = artifact.binary_image.shape[:2]
        img_area = float(img_w * img_h)
        warnings: List[str] = []

        binary = artifact.binary_image.copy()
        # Slightly close 1-2px gaps in box borders on a working copy only for hole detection
        close_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        closed_for_shapes = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, close_kernel, iterations=1)

        raw_candidates: List[Tuple[Tuple[float, float, float, float], CandidateShapeType, float, bool, Tuple[str, ...], int, float, float, float]] = []

        # Pass 1: Closed outline shapes (children holes from RETR_TREE avoid merged touching arrows!)
        contours, hierarchy = cv2.findContours(
            closed_for_shapes, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE
        )
        if contours and hierarchy is not None:
            hier = hierarchy[0]
            for idx, contour in enumerate(contours):
                area = float(cv2.contourArea(contour))
                if area < self.config.min_shape_area_px:
                    continue
                if area > img_area * self.config.max_shape_area_fraction:
                    continue
                x, y, w, h = cv2.boundingRect(contour)
                if w < self.config.min_shape_dim_px or h < self.config.min_shape_dim_px:
                    continue
                if w > 0.90 * img_w and h > 0.90 * img_h:
                    continue

                parent_idx = int(hier[idx][3])
                # Accept interior holes (parent >= 0) cleanly; for top-level contours without
                # children holes, skip if hugely concave (likely merged shapes+arrows)
                if parent_idx < 0:
                    has_large_child = False
                    child_idx = int(hier[idx][2])
                    while child_idx != -1:
                        if float(cv2.contourArea(contours[child_idx])) >= self.config.min_shape_area_px:
                            has_large_child = True
                            break
                        child_idx = int(hier[child_idx][0])
                    if has_large_child:
                        # Prefer the cleaner inner hole contour to avoid touching-arrow distortion
                        continue

                hull = cv2.convexHull(contour)
                solidity = area / max(1.0, float(cv2.contourArea(hull)))
                if parent_idx < 0 and solidity < 0.78:
                    continue

                shape_type, conf, ambig, reasons, v_cnt, extent, sol = _classify_contour(
                    contour, img_w=img_w, img_h=img_h
                )
                if conf == 0.0:
                    continue

                # Expand inner-hole bbox slightly by 2px to cover border thickness
                pad = 2.0 if parent_idx >= 0 else 0.0
                bx1 = max(0.0, float(x) - pad)
                by1 = max(0.0, float(y) - pad)
                bx2 = min(float(img_w), float(x + w) + pad)
                by2 = min(float(img_h), float(y + h) + pad)
                raw_candidates.append(
                    ((bx1, by1, bx2, by2), shape_type, conf, ambig, reasons, v_cnt, area, extent, sol)
                )

        # Pass 2: Solid filled shapes (darker than light background even without black outline)
        non_white = (artifact.gray_image < 240).astype(np.uint8) * 255
        open_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
        solid_blobs = cv2.morphologyEx(non_white, cv2.MORPH_OPEN, open_kernel, iterations=1)
        solid_contours, _ = cv2.findContours(solid_blobs, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in solid_contours:
            area = float(cv2.contourArea(contour))
            if area < self.config.min_shape_area_px or area > img_area * self.config.max_shape_area_fraction:
                continue
            x, y, w, h = cv2.boundingRect(contour)
            if w < self.config.min_shape_dim_px or h < self.config.min_shape_dim_px:
                continue
            cand_bbox = (float(x), float(y), float(x + w), float(y + h))
            if any(_bbox_iou(cand_bbox, existing[0]) > 0.45 for existing in raw_candidates):
                continue
            shape_type, conf, ambig, reasons, v_cnt, extent, sol = _classify_contour(
                contour, img_w=img_w, img_h=img_h
            )
            if conf == 0.0:
                continue
            raw_candidates.append((cand_bbox, shape_type, conf, ambig, reasons, v_cnt, area, extent, sol))

        # Deduplicate overlapping boxes (keep largest area or higher-confidence classification)
        raw_candidates.sort(key=lambda item: (item[6], item[2]), reverse=True)
        filtered: List[Tuple[Tuple[float, float, float, float], CandidateShapeType, float, bool, Tuple[str, ...], int, float, float, float]] = []
        for cand in raw_candidates:
            bbox = cand[0]
            duplicate = False
            for idx_kept, kept in enumerate(filtered):
                if _bbox_iou(bbox, kept[0]) > 0.65:
                    duplicate = True
                    break
                # Inner border vs outer border containment: keep outer if similar aspect, ignore tiny nested box inside same box
                kx1, ky1, kx2, ky2 = kept[0]
                if bbox[0] >= kx1 - 4 and bbox[1] >= ky1 - 4 and bbox[2] <= kx2 + 4 and bbox[3] <= ky2 + 4:
                    if cand[6] >= 0.72 * kept[6]:
                        duplicate = True
                        break
            if not duplicate:
                filtered.append(cand)

        # Deterministic top-to-bottom, left-to-right ordering
        filtered.sort(key=lambda item: (round(item[0][1] / 20.0), item[0][0]))

        shapes: List[CandidateShape] = []
        shape_mask = np.zeros((img_h, img_w), dtype=np.uint8)
        for idx, (bbox, stype, conf, ambig, reasons, v_cnt, area, extent, sol) in enumerate(filtered, start=1):
            shape_id = f"shape_{idx:03d}"
            px1, py1, px2, py2 = bbox
            orig_xyxy = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(px1, py1, px2, py2)
            norm_yxyx = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(px1, py1, px2, py2)
            loc = SourceLocation(
                source_file_name=artifact.source_filename,
                source_format=artifact.container_format,
                bounding_box_norm=norm_yxyx,
                element_id=shape_id,
                source_sha256=artifact.original_sha256,
            )
            shapes.append(
                CandidateShape(
                    shape_id=shape_id,
                    shape_type=stype,
                    bbox_processed_xyxy=bbox,
                    bbox_original_xyxy=orig_xyxy,
                    bbox_norm_yxyx=norm_yxyx,
                    center_processed=((px1 + px2) / 2.0, (py1 + py2) / 2.0),
                    area_px=round(area, 2),
                    aspect_ratio=round(max(px2 - px1, py2 - py1) / max(1.0, min(px2 - px1, py2 - py1)), 3),
                    extent=round(extent, 3),
                    solidity=round(sol, 3),
                    vertex_count=v_cnt,
                    confidence=round(conf, 4),
                    source_location=loc,
                    is_ambiguous=ambig,
                    ambiguity_reasons=reasons,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )
            )
            cv2.rectangle(
                shape_mask,
                (max(0, int(math.floor(px1)) - 2), max(0, int(math.floor(py1)) - 2)),
                (min(img_w - 1, int(math.ceil(px2)) + 2), min(img_h - 1, int(math.ceil(py2)) + 2)),
                255,
                thickness=-1,
            )

        # Pass 3: Connector & Arrow extraction outside detected shapes
        connector_fg = cv2.bitwise_and(binary, cv2.bitwise_not(shape_mask))
        # Suppress OCR text labels outside shapes (so isolated "Yes"/"No" captions do not look like connectors)
        if ocr_result is not None:
            for reg in ocr_result.regions:
                rx1, ry1, rx2, ry2 = reg.bbox_processed_xyxy
                # Mask strictly inside text bbox without cutting far beyond
                cv2.rectangle(
                    connector_fg,
                    (max(0, int(math.floor(rx1)) - 1), max(0, int(math.floor(ry1)) - 1)),
                    (min(img_w - 1, int(math.ceil(rx2)) + 1), min(img_h - 1, int(math.ceil(ry2)) + 1)),
                    0,
                    thickness=-1,
                )

        # Light closing helps bridge tiny 1-2px gaps between arrow shaft and detached arrowhead triangle
        conn_close = cv2.morphologyEx(
            connector_fg,
            cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)),
            iterations=1,
        )
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(conn_close, connectivity=8)

        connectors: List[CandidateConnector] = []
        raw_connectors: List[Tuple[Tuple[float, float, float, float], Tuple[float, float], Tuple[float, float], bool, bool, Optional[str], Optional[str], float, bool, bool, Tuple[str, ...]]] = []

        for lbl in range(1, num_labels):
            cx, cy, cw, ch, comp_area = stats[lbl]
            span = math.hypot(float(cw), float(ch))
            if span < self.config.min_connector_span_px or comp_area < 18:
                continue

            roi_mask = (labels[cy : cy + ch, cx : cx + cw] == lbl).astype(np.uint8) * 255
            # Check raw un-closed foreground pixel fill ratio to reject dense square blobs/text clutter
            raw_roi = connector_fg[cy : cy + ch, cx : cx + cw] & roi_mask
            if cv2.countNonZero(raw_roi) < 16:
                continue

            skel = _morphological_skeleton(roi_mask)
            endpoints_local, junction_px = _analyze_skeleton_topology(skel)
            endpoints_clustered = _cluster_close_points(
                [(float(px), float(py)) for px, py in endpoints_local], min_sep_px=18.0
            )
            # Fall back to global component extreme points if skeleton endpoints collapse cleanly on thick blobs
            if len(endpoints_clustered) < 2:
                ys_fg, xs_fg = np.where(roi_mask > 0)
                if len(xs_fg) < 2:
                    continue
                if cw >= ch:
                    i_min = int(np.argmin(xs_fg))
                    i_max = int(np.argmax(xs_fg))
                else:
                    i_min = int(np.argmin(ys_fg))
                    i_max = int(np.argmax(ys_fg))
                endpoints_clustered = [
                    (float(xs_fg[i_min]), float(ys_fg[i_min])),
                    (float(xs_fg[i_max]), float(ys_fg[i_max])),
                ]

            dist_map = cv2.distanceTransform(roi_mask, cv2.DIST_L2, 5)
            ambig_reasons: List[str] = []
            is_crossing = len(endpoints_clustered) >= 3

            if is_crossing:
                ambig_reasons.append(
                    f"Crossing or branching connector detected (endpoints={len(endpoints_clustered)}, junctions={junction_px})"
                )

            # Pick primary endpoint pair for bounding localization even when ambiguous
            if len(endpoints_clustered) == 2:
                ep_a, ep_b = endpoints_clustered[0], endpoints_clustered[1]
            else:
                # Farthest pair solely for reporting span; kept flagged as crossing/ambiguous!
                best_pair = (endpoints_clustered[0], endpoints_clustered[1])
                best_d = -1.0
                for i in range(len(endpoints_clustered)):
                    for j in range(i + 1, len(endpoints_clustered)):
                        d = math.hypot(
                            endpoints_clustered[i][0] - endpoints_clustered[j][0],
                            endpoints_clustered[i][1] - endpoints_clustered[j][1],
                        )
                        if d > best_d:
                            best_d = d
                            best_pair = (endpoints_clustered[i], endpoints_clustered[j])
                ep_a, ep_b = best_pair

            # Determine arrowhead presence via width & pixel mass asymmetry near endpoints
            # Using slightly shorter tail vs wider arrowhead tip
            mass_a, thick_a = _endpoint_arrowhead_score(raw_roi, dist_map, ep_a, probe_radius=14.0)
            mass_b, thick_b = _endpoint_arrowhead_score(raw_roi, dist_map, ep_b, probe_radius=14.0)

            has_arrowhead = False
            direction_known = False
            start_local, end_local = ep_a, ep_b

            max_m = max(mass_a, mass_b)
            min_m = min(mass_a, mass_b)
            max_t = max(thick_a, thick_b)
            min_t = min(thick_a, thick_b)
            ratio_mass = max_m / max(1.0, min_m)
            ratio_thick = max_t / max(0.5, min_t)

            if not is_crossing and (ratio_mass >= 1.32 or ratio_thick >= 1.35):
                has_arrowhead = True
                direction_known = True
                if (mass_b > mass_a and mass_b / max(1.0, mass_a) >= 1.20) or (
                    thick_b > thick_a and thick_b / max(0.5, thick_a) >= 1.25
                ):
                    start_local, end_local = ep_a, ep_b
                else:
                    start_local, end_local = ep_b, ep_a
            else:
                if not is_crossing:
                    ambig_reasons.append("No unambiguous directional arrowhead detected at connector endpoints")

            start_global = (float(cx) + start_local[0], float(cy) + start_local[1])
            end_global = (float(cx) + end_local[0], float(cy) + end_local[1])

            src_id, src_ambig = _snap_endpoint_to_shape(
                start_global,
                shapes,
                max_snap_px=self.config.max_connector_snap_px,
                ambiguity_delta_px=self.config.ambiguity_snap_delta_px,
            )
            tgt_id, tgt_ambig = _snap_endpoint_to_shape(
                end_global,
                shapes,
                max_snap_px=self.config.max_connector_snap_px,
                ambiguity_delta_px=self.config.ambiguity_snap_delta_px,
            )
            if src_id is None or tgt_id is None:
                ambig_reasons.append("Connector endpoint is detached from detected candidate shapes")
            if src_ambig or tgt_ambig:
                ambig_reasons.append("Multiple candidate shapes equidistant to connector endpoint")
            if src_id is not None and tgt_id is not None and src_id == tgt_id:
                ambig_reasons.append("Connector snaps to the same shape at both endpoints")

            is_ambig = bool(ambig_reasons) or is_crossing or (not direction_known)
            if is_crossing:
                conf = 0.42
            elif not direction_known or src_id is None or tgt_id is None:
                conf = 0.55
            else:
                conf = round(min(0.92, 0.72 + 0.08 * min(2.5, ratio_mass - 1.0)), 4)

            bbox = (float(cx), float(cy), float(cx + cw), float(cy + ch))
            raw_connectors.append(
                (
                    bbox,
                    start_global,
                    end_global,
                    has_arrowhead,
                    direction_known,
                    src_id,
                    tgt_id,
                    conf,
                    is_ambig,
                    is_crossing,
                    tuple(ambig_reasons),
                )
            )

        raw_connectors.sort(key=lambda item: (round(item[0][1] / 20.0), item[0][0]))
        for idx, (bbox, sp, ep, arrow, dir_ok, sid, tid, conf, is_ambig, crossing, reasons) in enumerate(
            raw_connectors, start=1
        ):
            conn_id = f"conn_{idx:03d}"
            orig_xyxy = artifact.coordinate_mapper.processed_bbox_to_original_xyxy(*bbox)
            norm_yxyx = artifact.coordinate_mapper.processed_bbox_to_norm_yxyx(*bbox)
            loc = SourceLocation(
                source_file_name=artifact.source_filename,
                source_format=artifact.container_format,
                bounding_box_norm=norm_yxyx,
                element_id=conn_id,
                source_sha256=artifact.original_sha256,
            )
            connectors.append(
                CandidateConnector(
                    connector_id=conn_id,
                    bbox_processed_xyxy=bbox,
                    bbox_original_xyxy=orig_xyxy,
                    bbox_norm_yxyx=norm_yxyx,
                    start_point_processed=sp,
                    end_point_processed=ep,
                    has_arrowhead=arrow,
                    direction_known=dir_ok,
                    source_shape_id=sid,
                    target_shape_id=tid,
                    confidence=round(conf, 4),
                    source_location=loc,
                    is_ambiguous=is_ambig,
                    is_crossing_or_branching=crossing,
                    ambiguity_reasons=reasons,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )
            )

        if not shapes:
            warnings.append("No closed candidate flowchart shapes were detected.")
        if not connectors:
            warnings.append("No candidate connector lines or arrows were detected.")

        return GeometryExtractionResult(
            source_filename=artifact.source_filename,
            source_sha256=artifact.original_sha256,
            container_format=artifact.container_format,
            shapes=shapes,
            connectors=connectors,
            warnings=warnings,
        )
