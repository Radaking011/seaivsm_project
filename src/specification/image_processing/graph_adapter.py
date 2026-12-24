"""Image-to-Specification adapter reconstructing canonical ProcessGraph models.

Connects Stage 1 preprocessing, Stage 2 offline RapidOCR, and Stage 3 OpenCV shape/
connector geometry to the existing CanonicalProcessGraphBridge, validate_process_graph,
and SpecificationAnalyticsEngine without modifying protected pipeline modules.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from src.specification.analytics import SpecificationAnalyticsEngine
from src.specification.analytics_models import ProcessGraphAnalytics
from src.specification.enums import (
    ClassificationCategory,
    InputRepresentation,
    NodeType,
    ReviewStatus,
    TimeScaleUnit,
)
from src.specification.graph_validation import ValidationResult, validate_process_graph
from src.specification.image_processing.input_handler import (
    PreprocessedImageArtifact,
    PreprocessingConfig,
    ImageValidationLimits,
    load_and_preprocess_image,
)
from src.specification.image_processing.ocr_engine import (
    OcrExtractionResult,
    OcrTextRegion,
    OfflineOcrEngine,
)
from src.specification.image_processing.shape_extractor import (
    CandidateConnector,
    CandidateShape,
    CandidateShapeType,
    FlowchartShapeExtractor,
    GeometryExtractionResult,
    ShapeExtractorConfig,
)
from src.specification.ingestion.bridge import CanonicalProcessGraphBridge
from src.specification.ingestion.models import (
    AttributePresence,
    BridgeResult,
    ExtractionBundle,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    RawExtractedAttribute,
    RawExtractedEdge,
    RawExtractedNode,
)
from src.specification.process_models import ProcessEdge, ProcessGraph, ProcessNode
from src.specification.provenance import FieldProvenance

_START_WORDS = ("start", "begin", "trigger", "order release", "raw material")
_END_WORDS = ("end", "stop", "finish", "complete", "completed", "ship", "done", "exit")
_INSPECT_WORDS = ("inspect", "inspection", "qc", "quality check", "audit", "test", "verify")


@dataclass
class FlowchartExtractionPipelineResult:
    """End-to-end outcome from image preprocessing through canonical graph validation."""

    preprocessed: PreprocessedImageArtifact
    ocr_result: OcrExtractionResult
    geometry_result: GeometryExtractionResult
    extraction_bundle: ExtractionBundle
    bridge_result: BridgeResult
    validation_result: Optional[ValidationResult]
    analytics_result: Optional[ProcessGraphAnalytics]
    shape_text_map: Dict[str, List[OcrTextRegion]] = field(default_factory=dict)
    connector_text_map: Dict[str, List[OcrTextRegion]] = field(default_factory=dict)
    unassigned_ocr_regions: List[OcrTextRegion] = field(default_factory=list)
    unmapped_connectors: List[CandidateConnector] = field(default_factory=list)
    node_id_by_shape_id: Dict[str, str] = field(default_factory=dict)

    @property
    def canonical_graph(self) -> Optional[ProcessGraph]:
        return self.bridge_result.canonical_graph


def _bbox_intersection_area(
    a: Tuple[float, float, float, float],
    b: Tuple[float, float, float, float],
) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    return (ix2 - ix1) * (iy2 - iy1)


def _point_to_bbox_distance(pt: Tuple[float, float], bbox: Tuple[float, float, float, float]) -> float:
    dx = max(bbox[0] - pt[0], 0.0, pt[0] - bbox[2])
    dy = max(bbox[1] - pt[1], 0.0, pt[1] - bbox[3])
    return float(math.hypot(dx, dy))


def _associate_text_to_shapes_and_connectors(
    ocr_result: OcrExtractionResult,
    shapes: List[CandidateShape],
    connectors: List[CandidateConnector],
    *,
    shape_padding_px: float = 8.0,
    connector_max_dist_px: float = 34.0,
) -> Tuple[
    Dict[str, List[OcrTextRegion]],
    Dict[str, List[OcrTextRegion]],
    List[OcrTextRegion],
]:
    """Assign OCR regions inside shapes to nodes and nearby edge text to connectors."""
    shape_text_map: Dict[str, List[OcrTextRegion]] = {s.shape_id: [] for s in shapes}
    connector_text_map: Dict[str, List[OcrTextRegion]] = {c.connector_id: [] for c in connectors}
    unassigned: List[OcrTextRegion] = []

    for region in ocr_result.regions:
        rcx, rcy = region.center_processed
        rx1, ry1, rx2, ry2 = region.bbox_processed_xyxy
        reg_area = max(1.0, (rx2 - rx1) * (ry2 - ry1))

        best_shape: Optional[CandidateShape] = None
        best_score = -1.0
        for sh in shapes:
            sx1, sy1, sx2, sy2 = sh.bbox_processed_xyxy
            inside_padded = (
                (sx1 - shape_padding_px) <= rcx <= (sx2 + shape_padding_px)
                and (sy1 - shape_padding_px) <= rcy <= (sy2 + shape_padding_px)
            )
            inter_ratio = _bbox_intersection_area(region.bbox_processed_xyxy, sh.bbox_processed_xyxy) / reg_area
            if inside_padded or inter_ratio >= 0.40:
                dist = math.hypot(rcx - sh.center_processed[0], rcy - sh.center_processed[1])
                score = inter_ratio * 100.0 - dist * 0.05
                if score > best_score:
                    best_score = score
                    best_shape = sh

        if best_shape is not None:
            shape_text_map[best_shape.shape_id].append(region)
            continue

        # Check proximity to connectors for branch conditions ("Yes", "No", etc.)
        best_conn: Optional[CandidateConnector] = None
        best_conn_dist = connector_max_dist_px
        for conn in connectors:
            dist = _point_to_bbox_distance((rcx, rcy), conn.bbox_processed_xyxy)
            if dist <= best_conn_dist:
                best_conn_dist = dist
                best_conn = conn

        if best_conn is not None:
            connector_text_map[best_conn.connector_id].append(region)
        else:
            unassigned.append(region)

    # Sort text top-to-bottom within each shape and connector
    for sid in shape_text_map:
        shape_text_map[sid].sort(key=lambda r: (round(r.bbox_processed_xyxy[1] / 12.0), r.bbox_processed_xyxy[0]))
    for cid in connector_text_map:
        connector_text_map[cid].sort(key=lambda r: (round(r.bbox_processed_xyxy[1] / 12.0), r.bbox_processed_xyxy[0]))

    return shape_text_map, connector_text_map, unassigned


def _infer_candidate_node_type(
    shape: CandidateShape,
    label_text: str,
    *,
    in_degree: int,
    out_degree: int,
) -> Tuple[RawExtractedAttribute[NodeType], List[str], bool]:
    """Derive candidate NodeType attribute honestly without hiding uncertainty."""
    lower = label_text.lower().strip()
    notes: List[str] = list(shape.ambiguity_reasons)
    needs_review = shape.is_ambiguous

    if shape.shape_type == CandidateShapeType.DIAMOND:
        return (
            RawExtractedAttribute[NodeType].provided(
                value=NodeType.DECISION_GATEWAY_XOR,
                raw_text="DIAMOND",
                confidence=shape.confidence,
                location=shape.source_location,
                notes="Candidate decision gateway from diamond contour.",
            ),
            notes,
            needs_review or (shape.confidence < 0.75),
        )

    if shape.shape_type == CandidateShapeType.TERMINATOR:
        has_start_kw = any(re.search(rf"\b{re.escape(w)}\b", lower) for w in _START_WORDS)
        has_end_kw = any(re.search(rf"\b{re.escape(w)}\b", lower) for w in _END_WORDS)
        if has_start_kw and not has_end_kw:
            return (
                RawExtractedAttribute[NodeType].provided(
                    value=NodeType.START_EVENT,
                    raw_text=label_text or "TERMINATOR",
                    confidence=round(min(0.95, shape.confidence), 4),
                    location=shape.source_location,
                    notes="Start event suggested by terminator geometry and label.",
                ),
                notes,
                needs_review,
            )
        if has_end_kw and not has_start_kw:
            return (
                RawExtractedAttribute[NodeType].provided(
                    value=NodeType.END_EVENT,
                    raw_text=label_text or "TERMINATOR",
                    confidence=round(min(0.95, shape.confidence), 4),
                    location=shape.source_location,
                    notes="End event suggested by terminator geometry and label.",
                ),
                notes,
                needs_review,
            )
        if in_degree == 0 and out_degree > 0:
            notes.append("Terminator role (START_EVENT) inferred from zero incoming connectors; confirm in review")
            return (
                RawExtractedAttribute[NodeType].provided(
                    value=NodeType.START_EVENT,
                    raw_text="TERMINATOR",
                    confidence=round(min(0.70, shape.confidence), 4),
                    location=shape.source_location,
                    notes="Terminator has outgoing flow only.",
                ),
                notes,
                True,
            )
        if in_degree > 0 and out_degree == 0:
            notes.append("Terminator role (END_EVENT) inferred from zero outgoing connectors; confirm in review")
            return (
                RawExtractedAttribute[NodeType].provided(
                    value=NodeType.END_EVENT,
                    raw_text="TERMINATOR",
                    confidence=round(min(0.70, shape.confidence), 4),
                    location=shape.source_location,
                    notes="Terminator has incoming flow only.",
                ),
                notes,
                True,
            )
        notes.append("Terminator shape could be START_EVENT or END_EVENT; ambiguous connectivity/label")
        return (
            RawExtractedAttribute[NodeType].ambiguous(
                candidates=["START_EVENT", "END_EVENT"],
                raw_text=label_text or "TERMINATOR",
                location=shape.source_location,
                notes="Terminator cannot be unambiguously classified as Start or End.",
            ),
            notes,
            True,
        )

    if shape.shape_type == CandidateShapeType.RECTANGLE:
        is_inspect = any(re.search(rf"\b{re.escape(w)}\b", lower) for w in _INSPECT_WORDS)
        cand_type = NodeType.QUALITY_INSPECTION if is_inspect else NodeType.OPERATION
        if is_inspect:
            notes.append("Inspection node type suggested from label keywords; confirm in review")
        else:
            notes.append("Rectangle treated as candidate operation pending human confirmation")
        return (
            RawExtractedAttribute[NodeType].provided(
                value=cand_type,
                raw_text="RECTANGLE",
                confidence=round(min(0.85, shape.confidence), 4),
                location=shape.source_location,
                notes="Candidate activity/inspection from rectangular geometry.",
            ),
            notes,
            True,
        )

    notes.append("Contour geometry could not be reliably typed; requires human selection")
    return (
        RawExtractedAttribute[NodeType].ambiguous(
            candidates=["OPERATION", "DECISION_GATEWAY_XOR", "START_EVENT", "END_EVENT"],
            raw_text="UNKNOWN_SHAPE",
            location=shape.source_location,
            notes="Uncertain geometric contour.",
        ),
        notes,
        True,
    )


class ImageToSpecificationAdapter:
    """Reconstructs an ExtractionBundle and canonical ProcessGraph from a flowchart image."""

    def __init__(
        self,
        *,
        ocr_engine: Optional[OfflineOcrEngine] = None,
        shape_extractor: Optional[FlowchartShapeExtractor] = None,
        bridge: Optional[CanonicalProcessGraphBridge] = None,
        analytics_engine: Optional[SpecificationAnalyticsEngine] = None,
    ) -> None:
        self.ocr_engine = ocr_engine or OfflineOcrEngine()
        self.shape_extractor = shape_extractor or FlowchartShapeExtractor()
        self.bridge = bridge or CanonicalProcessGraphBridge(engine_version="milestone1-image-1.0.0")
        self.analytics_engine = analytics_engine or SpecificationAnalyticsEngine(target_unit=TimeScaleUnit.MINUTES)

    def build_extraction_bundle(
        self,
        artifact: PreprocessedImageArtifact,
        ocr_result: OcrExtractionResult,
        geometry_result: GeometryExtractionResult,
        *,
        graph_name: Optional[str] = None,
        include_dangling_edges: bool = False,
    ) -> Tuple[
        ExtractionBundle,
        Dict[str, List[OcrTextRegion]],
        Dict[str, List[OcrTextRegion]],
        List[OcrTextRegion],
        List[CandidateConnector],
        Dict[str, str],
    ]:
        """Fuse OCR regions and geometric detections into an intermediate ExtractionBundle."""
        issues: List[IngestionIssue] = []

        for w in artifact.warnings:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=w,
                )
            )
        if not ocr_result.ocr_succeeded and ocr_result.error_message:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                    message=ocr_result.error_message,
                )
            )
        for w in geometry_result.warnings:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=w,
                )
            )

        shape_text_map, connector_text_map, unassigned_ocr = _associate_text_to_shapes_and_connectors(
            ocr_result, geometry_result.shapes, geometry_result.connectors
        )

        # Focused crop OCR ONLY when full-page OCR succeeded without locating text inside a shape
        if ocr_result.ocr_succeeded:
            next_crop_idx = len(ocr_result.regions) + 1
            for shape in geometry_result.shapes:
                if not shape_text_map.get(shape.shape_id):
                    crop_regions = self.ocr_engine.extract_region_crop(
                        artifact,
                        shape.bbox_processed_xyxy,
                        region_id_prefix="ocr_crop",
                        start_index=next_crop_idx,
                    )
                    if crop_regions:
                        shape_text_map[shape.shape_id] = crop_regions
                        ocr_result.regions.extend(crop_regions)
                        next_crop_idx += len(crop_regions)

        # Compute rough directed in/out degrees from valid directed connectors for terminator disambiguation
        in_deg: Dict[str, int] = {s.shape_id: 0 for s in geometry_result.shapes}
        out_deg: Dict[str, int] = {s.shape_id: 0 for s in geometry_result.shapes}
        for conn in geometry_result.connectors:
            if (
                conn.direction_known
                and not conn.is_crossing_or_branching
                and conn.source_shape_id in out_deg
                and conn.target_shape_id in in_deg
                and conn.source_shape_id != conn.target_shape_id
            ):
                out_deg[conn.source_shape_id] += 1
                in_deg[conn.target_shape_id] += 1

        node_id_by_shape_id: Dict[str, str] = {}
        raw_nodes: List[RawExtractedNode] = []

        for idx, shape in enumerate(geometry_result.shapes, start=1):
            node_id = f"IMG_N_{idx:03d}"
            node_id_by_shape_id[shape.shape_id] = node_id

            assigned_regions = shape_text_map.get(shape.shape_id, [])
            readable_texts = [r.text.strip() for r in assigned_regions if r.text.strip()]
            joined_label = " ".join(readable_texts).strip()
            mean_ocr_conf = (
                sum(r.confidence for r in assigned_regions) / len(assigned_regions)
                if assigned_regions
                else 0.0
            )
            has_low_conf_ocr = any(r.is_low_confidence or r.is_unreadable_or_noise for r in assigned_regions)

            node_type_attr, review_notes, type_needs_review = _infer_candidate_node_type(
                shape,
                joined_label,
                in_degree=in_deg.get(shape.shape_id, 0),
                out_degree=out_deg.get(shape.shape_id, 0),
            )

            if joined_label and not all(r.is_unreadable_or_noise for r in assigned_regions):
                name_loc = assigned_regions[0].source_location if assigned_regions else shape.source_location
                name_attr = RawExtractedAttribute[str].provided(
                    value=joined_label,
                    raw_text=joined_label,
                    confidence=round(mean_ocr_conf, 4),
                    location=name_loc,
                    notes="OCR text matched inside shape boundary.",
                )
            else:
                name_attr = RawExtractedAttribute[str].missing(
                    raw_text=joined_label or None,
                    location=shape.source_location,
                    notes="No readable OCR text found inside candidate shape; label requires human entry.",
                )
                review_notes.append("Missing or unreadable OCR label inside shape")
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=f"Candidate node '{node_id}' ({shape.shape_type.value}) lacks readable text label.",
                        location=shape.source_location,
                        entity_id=node_id,
                    )
                )

            if has_low_conf_ocr:
                review_notes.append(f"Low OCR confidence ({mean_ocr_conf:.2f}) requires verification")

            needs_review = True  # All extracted raster nodes remain unconfirmed drafts until human review
            is_uncertain = bool(
                type_needs_review
                or shape.is_ambiguous
                or has_low_conf_ocr
                or not joined_label
                or node_type_attr.presence == AttributePresence.AMBIGUOUS
            )

            raw_nodes.append(
                RawExtractedNode(
                    node_id=node_id,
                    node_type=node_type_attr,
                    name=name_attr,
                    location=shape.source_location,
                    metadata={
                        "source_shape_id": shape.shape_id,
                        "detected_shape_type": shape.shape_type.value,
                        "shape_confidence": shape.confidence,
                        "ocr_confidence": round(mean_ocr_conf, 4) if assigned_regions else None,
                        "ocr_region_ids": [r.region_id for r in assigned_regions],
                        "bbox_norm_yxyx": list(shape.bbox_norm_yxyx),
                        "bbox_original_xyxy": [round(x, 2) for x in shape.bbox_original_xyxy],
                        "bbox_processed_xyxy": [round(x, 2) for x in shape.bbox_processed_xyxy],
                        "review_status": ReviewStatus.DRAFT_EXTRACTION.value,
                        "needs_human_review": needs_review,
                        "is_uncertain": is_uncertain,
                        "review_reasons": review_notes,
                    },
                )
            )

        raw_edges: List[RawExtractedEdge] = []
        unmapped_connectors: List[CandidateConnector] = []

        for idx, conn in enumerate(geometry_result.connectors, start=1):
            edge_id = f"IMG_E_{idx:03d}"
            src_nid = node_id_by_shape_id.get(conn.source_shape_id) if conn.source_shape_id else None
            tgt_nid = node_id_by_shape_id.get(conn.target_shape_id) if conn.target_shape_id else None

            edge_regions = connector_text_map.get(conn.connector_id, [])
            cond_label = " ".join(r.text.strip() for r in edge_regions if r.text.strip()) or None
            edge_ocr_conf = (
                sum(r.confidence for r in edge_regions) / len(edge_regions)
                if edge_regions
                else None
            )

            can_map = (
                conn.direction_known
                and not conn.is_crossing_or_branching
                and src_nid is not None
                and tgt_nid is not None
                and src_nid != tgt_nid
            )
            if can_map or include_dangling_edges:
                raw_edges.append(
                    RawExtractedEdge(
                        edge_id=edge_id,
                        source_node_id=src_nid,
                        target_node_id=tgt_nid,
                        condition_label=cond_label,
                        location=conn.source_location,
                        metadata={
                            "source_connector_id": conn.connector_id,
                            "connector_confidence": conn.confidence,
                            "condition_ocr_confidence": round(edge_ocr_conf, 4) if edge_ocr_conf is not None else None,
                            "bbox_norm_yxyx": list(conn.bbox_norm_yxyx),
                            "review_status": ReviewStatus.DRAFT_EXTRACTION.value,
                            "needs_human_review": True,
                            "is_uncertain": bool(conn.is_ambiguous or (edge_ocr_conf is not None and edge_ocr_conf < 0.70)),
                            "review_reasons": list(conn.ambiguity_reasons),
                        },
                    )
                )
                if conn.is_ambiguous:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.WARNING,
                            code=IngestionIssueCode.AMBIGUOUS_VALUE,
                            message=f"Edge '{edge_id}' requires review: {'; '.join(conn.ambiguity_reasons)}",
                            location=conn.source_location,
                            entity_id=edge_id,
                        )
                    )
            else:
                unmapped_connectors.append(conn)
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.UNCONNECTED_FLOW,
                        message=(
                            f"Connector '{conn.connector_id}' could not be safely mapped to a directed edge: "
                            f"{'; '.join(conn.ambiguity_reasons) or 'detached or uncertain endpoints'}."
                        ),
                        location=conn.source_location,
                        entity_id=conn.connector_id,
                    )
                )

        if unassigned_ocr:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=(
                        f"{len(unassigned_ocr)} OCR text region(s) could not be linked to any shape or connector "
                        "(e.g. " + ", ".join(repr(r.text) for r in unassigned_ocr[:4]) + ")."
                    ),
                )
            )

        bundle = ExtractionBundle(
            source_file_name=artifact.source_filename,
            container_format=artifact.container_format,
            input_representation=InputRepresentation.RASTER_IMAGE,
            file_sha256=artifact.original_sha256,
            raw_nodes=raw_nodes,
            raw_edges=raw_edges,
            graph_name=graph_name or artifact.source_filename,
            parser_name="image_flowchart_adapter",
            parser_version="1.0.0",
            issues=issues,
            metadata={
                "source_type": "raster_flowchart_image",
                "original_dimensions": [artifact.original_width, artifact.original_height],
                "processed_dimensions": [artifact.processed_width, artifact.processed_height],
                "deskew_angle_deg": artifact.deskew_angle_deg,
                "preprocessing_steps": list(artifact.applied_steps),
                "ocr_region_count": len(ocr_result.regions),
                "ocr_uncertain_count": len(ocr_result.uncertain_regions),
                "shape_count": len(geometry_result.shapes),
                "connector_count": len(geometry_result.connectors),
                "unmapped_connector_ids": [c.connector_id for c in unmapped_connectors],
                "unassigned_ocr_ids": [r.region_id for r in unassigned_ocr],
                "is_human_confirmed": False,
            },
        )
        return (
            bundle,
            shape_text_map,
            connector_text_map,
            unassigned_ocr,
            unmapped_connectors,
            node_id_by_shape_id,
        )

    def reconstruct_from_components(
        self,
        artifact: PreprocessedImageArtifact,
        ocr_result: OcrExtractionResult,
        geometry_result: GeometryExtractionResult,
        *,
        graph_name: Optional[str] = None,
        include_dangling_edges: bool = False,
    ) -> FlowchartExtractionPipelineResult:
        """Build ExtractionBundle, run CanonicalProcessGraphBridge, and validate ProcessGraph."""
        (
            bundle,
            shape_text_map,
            connector_text_map,
            unassigned_ocr,
            unmapped_connectors,
            node_id_by_shape_id,
        ) = self.build_extraction_bundle(
            artifact,
            ocr_result,
            geometry_result,
            graph_name=graph_name,
            include_dangling_edges=include_dangling_edges,
        )
        bridge_res = self.bridge.bridge(bundle)

        analytics_res: Optional[ProcessGraphAnalytics] = None
        if bridge_res.canonical_graph is not None:
            analytics_res = self.analytics_engine.compute_analytics(bridge_res.canonical_graph)

        return FlowchartExtractionPipelineResult(
            preprocessed=artifact,
            ocr_result=ocr_result,
            geometry_result=geometry_result,
            extraction_bundle=bundle,
            bridge_result=bridge_res,
            validation_result=bridge_res.validation_result,
            analytics_result=analytics_res,
            shape_text_map=shape_text_map,
            connector_text_map=connector_text_map,
            unassigned_ocr_regions=unassigned_ocr,
            unmapped_connectors=unmapped_connectors,
            node_id_by_shape_id=node_id_by_shape_id,
        )

    def process_image_bytes(
        self,
        image_bytes: bytes,
        filename: str,
        *,
        graph_name: Optional[str] = None,
        limits: Optional[ImageValidationLimits] = None,
        preprocess_config: Optional[PreprocessingConfig] = None,
        shape_config: Optional[ShapeExtractorConfig] = None,
    ) -> FlowchartExtractionPipelineResult:
        """Execute Stages 1–4 end-to-end on PNG/JPG bytes cleanly in memory."""
        artifact = load_and_preprocess_image(
            image_bytes,
            filename,
            limits=limits,
            config=preprocess_config,
        )
        ocr_result = self.ocr_engine.extract(artifact)
        extractor = FlowchartShapeExtractor(config=shape_config) if shape_config else self.shape_extractor
        geom_result = extractor.extract(artifact, ocr_result=ocr_result)
        return self.reconstruct_from_components(
            artifact,
            ocr_result,
            geom_result,
            graph_name=graph_name,
        )


# =============================================================================
# Human Review Mutation, Status Tracking, and Validation Helpers (Stage 5 Support)
# =============================================================================


def _touch_graph_unconfirmed(graph: ProcessGraph, *, reviewer: Optional[str] = None) -> None:
    graph.metadata["is_human_confirmed"] = False
    graph.metadata["last_edited_utc"] = datetime.now(timezone.utc).isoformat()
    if reviewer:
        graph.metadata["last_edited_by"] = reviewer


def rename_graph_node(
    graph: ProcessGraph,
    node_id: str,
    new_name: str,
    *,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Return an updated ProcessGraph with a renamed node marked HUMAN_OVERRIDDEN."""
    clean_name = (new_name or "").strip()
    if not clean_name:
        raise ValueError("Node name cannot be empty.")
    updated = ProcessGraph.from_dict(graph.to_dict())
    if node_id not in updated.nodes:
        raise KeyError(f"Node '{node_id}' does not exist.")
    node = updated.nodes[node_id]
    node.name = clean_name
    node.metadata["review_status"] = ReviewStatus.HUMAN_OVERRIDDEN.value
    node.metadata["needs_human_review"] = False
    node.metadata["is_uncertain"] = False
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def change_graph_node_type(
    graph: ProcessGraph,
    node_id: str,
    new_node_type: NodeType,
    *,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Return an updated ProcessGraph with an updated NodeType marked HUMAN_OVERRIDDEN."""
    updated = ProcessGraph.from_dict(graph.to_dict())
    if node_id not in updated.nodes:
        raise KeyError(f"Node '{node_id}' does not exist.")
    node = updated.nodes[node_id]
    node.node_type = new_node_type
    node.metadata["review_status"] = ReviewStatus.HUMAN_OVERRIDDEN.value
    node.metadata["needs_human_review"] = False
    node.metadata["is_uncertain"] = False
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def add_graph_node(
    graph: ProcessGraph,
    node_id: str,
    name: str,
    node_type: NodeType = NodeType.OPERATION,
    *,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Add a new human-created node cleanly to ProcessGraph."""
    clean_id = (node_id or "").strip()
    clean_name = (name or "").strip()
    if not clean_id:
        raise ValueError("Node ID cannot be empty.")
    if not clean_name:
        raise ValueError("Node name cannot be empty.")
    updated = ProcessGraph.from_dict(graph.to_dict())
    if clean_id in updated.nodes:
        raise ValueError(f"Node ID '{clean_id}' already exists.")
    node = ProcessNode(
        node_id=clean_id,
        node_type=node_type,
        name=clean_name,
        classification=FieldProvenance[ClassificationCategory](
            normalized_value=ClassificationCategory.UNKNOWN,
            review_status=ReviewStatus.HUMAN_OVERRIDDEN,
            reviewed_by=reviewer,
            reviewed_at_utc=datetime.now(timezone.utc),
        ),
        metadata={
            "review_status": ReviewStatus.HUMAN_OVERRIDDEN.value,
            "added_manually": True,
            "needs_human_review": False,
            "is_uncertain": False,
        },
    )
    updated.add_node(node)
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def remove_graph_node(
    graph: ProcessGraph,
    node_id: str,
    *,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Remove a node and all incident edges from ProcessGraph."""
    updated = ProcessGraph.from_dict(graph.to_dict())
    if node_id not in updated.nodes:
        raise KeyError(f"Node '{node_id}' does not exist.")
    del updated.nodes[node_id]
    updated.edges = [
        e for e in updated.edges if e.source_node_id != node_id and e.target_node_id != node_id
    ]
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def add_graph_edge(
    graph: ProcessGraph,
    source_node_id: str,
    target_node_id: str,
    *,
    edge_id: Optional[str] = None,
    condition_label: Optional[str] = None,
    is_feedback_loop: bool = False,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Add a directed edge connecting two existing nodes, marked HUMAN_OVERRIDDEN."""
    updated = ProcessGraph.from_dict(graph.to_dict())
    if source_node_id not in updated.nodes:
        raise KeyError(f"Source node '{source_node_id}' does not exist.")
    if target_node_id not in updated.nodes:
        raise KeyError(f"Target node '{target_node_id}' does not exist.")

    existing_ids: Set[str] = {e.edge_id for e in updated.edges}
    if edge_id and edge_id.strip():
        chosen_id = edge_id.strip()
        if chosen_id in existing_ids:
            raise ValueError(f"Edge ID '{chosen_id}' already exists.")
    else:
        seq = len(updated.edges) + 1
        while f"MAN_E_{seq:03d}" in existing_ids:
            seq += 1
        chosen_id = f"MAN_E_{seq:03d}"

    clean_cond = condition_label.strip() if condition_label and condition_label.strip() else None
    edge = ProcessEdge(
        edge_id=chosen_id,
        source_node_id=source_node_id,
        target_node_id=target_node_id,
        condition_label=clean_cond,
        is_feedback_loop=bool(is_feedback_loop),
        metadata={
            "review_status": ReviewStatus.HUMAN_OVERRIDDEN.value,
            "added_manually": True,
            "needs_human_review": False,
            "is_uncertain": False,
        },
    )
    updated.add_edge(edge)
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def remove_graph_edge(
    graph: ProcessGraph,
    edge_id: str,
    *,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Remove an edge by ID from ProcessGraph."""
    updated = ProcessGraph.from_dict(graph.to_dict())
    before = len(updated.edges)
    updated.edges = [e for e in updated.edges if e.edge_id != edge_id]
    if len(updated.edges) == before:
        raise KeyError(f"Edge '{edge_id}' does not exist.")
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def update_graph_edge(
    graph: ProcessGraph,
    edge_id: str,
    *,
    condition_label: Optional[str] = None,
    is_feedback_loop: Optional[bool] = None,
    reviewer: Optional[str] = None,
) -> ProcessGraph:
    """Update condition label or feedback-loop marker on an existing edge."""
    updated = ProcessGraph.from_dict(graph.to_dict())
    target_edge = next((e for e in updated.edges if e.edge_id == edge_id), None)
    if target_edge is None:
        raise KeyError(f"Edge '{edge_id}' does not exist.")
    if condition_label is not None:
        clean = condition_label.strip()
        target_edge.condition_label = clean if clean else None
    if is_feedback_loop is not None:
        target_edge.is_feedback_loop = bool(is_feedback_loop)
    target_edge.metadata["review_status"] = ReviewStatus.HUMAN_OVERRIDDEN.value
    target_edge.metadata["needs_human_review"] = False
    target_edge.metadata["is_uncertain"] = False
    _touch_graph_unconfirmed(updated, reviewer=reviewer)
    return updated


def confirm_graph_review(
    graph: ProcessGraph,
    *,
    reviewer: str,
) -> Tuple[ProcessGraph, ValidationResult]:
    """Explicitly mark a structurally valid ProcessGraph as human-confirmed.

    Refuses confirmation fail-closed when structural validation fails.
    """
    updated = ProcessGraph.from_dict(graph.to_dict())
    val = validate_process_graph(updated)
    if not val.is_valid:
        raise ValueError(
            "Cannot confirm graph while structural validation errors exist ("
            + "; ".join(i.message for i in val.issues if i.severity.value == "ERROR")
            + ")."
        )
    now_iso = datetime.now(timezone.utc).isoformat()
    for node in updated.nodes.values():
        prev_status = node.metadata.get("review_status")
        if prev_status != ReviewStatus.HUMAN_OVERRIDDEN.value:
            node.metadata["review_status"] = ReviewStatus.HUMAN_CONFIRMED.value
        node.metadata["needs_human_review"] = False
        node.metadata["is_uncertain"] = False
        node.metadata["confirmed_by"] = reviewer
        node.metadata["confirmed_at_utc"] = now_iso
    for edge in updated.edges:
        prev_status = edge.metadata.get("review_status")
        if prev_status != ReviewStatus.HUMAN_OVERRIDDEN.value:
            edge.metadata["review_status"] = ReviewStatus.HUMAN_CONFIRMED.value
        edge.metadata["needs_human_review"] = False
        edge.metadata["is_uncertain"] = False
    updated.metadata["is_human_confirmed"] = True
    updated.metadata["confirmed_by"] = reviewer
    updated.metadata["confirmed_at_utc"] = now_iso
    return updated, val


def summarize_graph_review_state(graph: ProcessGraph) -> Dict[str, Any]:
    """Summarize node/edge review statuses for UI badges and completeness checks."""
    counts = {
        "draft": 0,
        "uncertain": 0,
        "corrected": 0,
        "confirmed": 0,
        "total_nodes": len(graph.nodes),
        "total_edges": len(graph.edges),
        "is_human_confirmed": bool(graph.metadata.get("is_human_confirmed", False)),
    }
    for entity_meta in [n.metadata for n in graph.nodes.values()] + [e.metadata for e in graph.edges]:
        status = entity_meta.get("review_status", ReviewStatus.DRAFT_EXTRACTION.value)
        if entity_meta.get("is_uncertain"):
            counts["uncertain"] += 1
        if status == ReviewStatus.HUMAN_OVERRIDDEN.value:
            counts["corrected"] += 1
        elif status == ReviewStatus.HUMAN_CONFIRMED.value:
            counts["confirmed"] += 1
        else:
            counts["draft"] += 1
    return counts
