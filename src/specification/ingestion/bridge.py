"""Canonical ProcessGraph Bridge for specification ingestion.

Maps an intermediate ExtractionBundle into a validated canonical ProcessGraph:
- Preserves missing values as missing (zero fabrication).
- Normalizes declared time units to canonical seconds.
- Preserves field-level provenance referencing physical source locations.
- Invokes validate_process_graph() and gates analytical eligibility.
- Preserves input extraction data without in-place mutation.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    ContainerFormat,
    InformationType,
    InputRepresentation,
    NodeType,
    ProcessingRoute,
    ReviewStatus,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.exceptions import (
    ProvenanceError,
    TimingValidationError,
    UnitConversionError,
)
from src.specification.graph_validation import (
    ValidationResult,
    validate_process_graph,
)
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
from src.specification.process_models import (
    NominalDuration,
    NominalTiming,
    ProcessEdge,
    ProcessGraph,
    ProcessNode,
    ResourceAssignment,
)
from src.specification.provenance import (
    FieldProvenance,
    GraphProvenance,
    SourceLocation,
)
from src.specification.time_units import normalize_to_seconds

_DEFAULT_SHA256 = "0" * 64
_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-\.]+$")


class CanonicalProcessGraphBridge:
    """Transforms an ExtractionBundle into an immutable, validated ProcessGraph."""

    def __init__(self, engine_version: str = "1.0.0"):
        self.engine_version = engine_version

    def bridge(self, bundle: ExtractionBundle) -> BridgeResult:
        """Map an ExtractionBundle into a canonical ProcessGraph and validate.
        
        Args:
            bundle: The intermediate extraction bundle to bridge.
            
        Returns:
            BridgeResult with mapping status, canonical graph (if successful),
            and validation results.
        """
        # Collect diagnostic issues without mutating the bundle
        issues: List[IngestionIssue] = list(bundle.issues)

        # 1. Check for blocking extraction errors
        if bundle.has_blocking_errors:
            return BridgeResult(
                extraction_bundle=bundle,
                canonical_graph=None,
                mapping_success=False,
                validation_result=None,
                is_structurally_valid=False,
                is_analytically_eligible=False,
                is_human_confirmed=False,
                issues=issues,
            )

        # 2. Check for empty extraction
        if not bundle.raw_nodes:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.EMPTY_GRAPH,
                    message="ExtractionBundle contains zero nodes. Cannot construct a ProcessGraph.",
                )
            )
            return BridgeResult(
                extraction_bundle=bundle,
                canonical_graph=None,
                mapping_success=False,
                validation_result=None,
                is_structurally_valid=False,
                is_analytically_eligible=False,
                is_human_confirmed=False,
                issues=issues,
            )

        # 3. Map Nodes
        nodes: Dict[str, ProcessNode] = {}
        seen_node_ids: Set[str] = set()
        raw_to_canonical_node_id: Dict[str, str] = {}

        for idx, raw_node in enumerate(bundle.raw_nodes, start=1):
            # A. Node ID
            node_metadata = raw_node.metadata.copy()
            raw_id = raw_node.node_id
            if raw_id and raw_id.strip():
                original_id = raw_id.strip()
                node_metadata["is_generated_id"] = False
                node_metadata["source_id"] = original_id
                node_metadata["id_generation_basis"] = "supplied"
                if not _SAFE_ID_PATTERN.match(original_id):
                    node_id = re.sub(r"[^A-Za-z0-9_\-\.]", "_", original_id)
                    node_metadata["sanitized_from_id"] = original_id
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.WARNING,
                            code=IngestionIssueCode.IDENTIFIER_INVALID,
                            message=f"Node ID '{original_id}' contains special characters; sanitized to '{node_id}'. Original source ID preserved in metadata.",
                            location=raw_node.location,
                            entity_id=node_id,
                        )
                    )
                else:
                    node_id = original_id
                raw_to_canonical_node_id[original_id] = node_id
            else:
                node_id = f"N_{idx:03d}"
                node_metadata["is_generated_id"] = True
                node_metadata["source_id"] = None
                node_metadata["id_generation_basis"] = f"synthesized_from_index_{idx:03d}"
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.INFO,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=f"Node identifier missing; synthesized deterministic identifier '{node_id}'. Source ID was not provided.",
                        location=raw_node.location,
                        entity_id=node_id,
                    )
                )
            raw_to_canonical_node_id[node_id] = node_id

            if node_id in seen_node_ids:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DUPLICATE_NODE_ID,
                        message=f"Duplicate node identifier '{node_id}' detected.",
                        location=raw_node.location,
                        entity_id=node_id,
                    )
                )
            seen_node_ids.add(node_id)

            # B. Ambiguity Diagnostics (Correction C)
            node_attrs = [
                ("node_type", raw_node.node_type),
                ("name", raw_node.name),
                ("cycle_time", raw_node.cycle_time),
                ("setup_time", raw_node.setup_time),
                ("setup_allocation_basis", raw_node.setup_allocation_basis),
                ("queue_time", raw_node.queue_time),
                ("transport_time", raw_node.transport_time),
                ("buffer_time", raw_node.buffer_time),
                ("classification", raw_node.classification),
                ("operator_count", raw_node.operator_count),
                ("machine_id", raw_node.machine_id),
                ("work_center", raw_node.work_center),
                ("department", raw_node.department),
                ("operator_role", raw_node.operator_role),
            ]
            self._scan_for_ambiguous_attributes(node_attrs, node_id, issues)

            # C. Node Name
            if raw_node.name.presence == AttributePresence.PROVIDED and raw_node.name.parsed_value:
                node_name = str(raw_node.name.parsed_value).strip()
            else:
                node_name = node_id
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.INFO,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=f"Node name missing for '{node_id}'; defaulted to node ID.",
                        location=raw_node.location,
                        entity_id=node_id,
                    )
                )

            # D. Node Type
            node_type = self._map_node_type(raw_node.node_type, node_id, raw_node.location, issues)

            # E. Nominal Timing
            nominal_timing = self._map_nominal_timing(raw_node, node_id, issues)

            # F. Value Classification
            classification = self._map_classification(raw_node.classification, node_id)

            # G. Resource Assignment
            resources = self._map_resources(raw_node, node_id, issues)

            # Construct ProcessNode
            pnode = ProcessNode(
                node_id=node_id,
                node_type=node_type,
                name=node_name,
                description=raw_node.description,
                timing=nominal_timing,
                classification=classification,
                resources=resources,
                metadata=node_metadata,
            )
            nodes[node_id] = pnode

        # 4. Map Edges
        edges: List[ProcessEdge] = []
        seen_edge_ids: Set[str] = set()

        for idx, raw_edge in enumerate(bundle.raw_edges, start=1):
            raw_src = (raw_edge.source_node_id or "").strip()
            raw_tgt = (raw_edge.target_node_id or "").strip()
            src = raw_to_canonical_node_id.get(raw_src, raw_src)
            tgt = raw_to_canonical_node_id.get(raw_tgt, raw_tgt)

            # Validate source and target exist
            if not src:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DANGLING_EDGE_SOURCE,
                        message=f"Edge index {idx} has an empty source node ID.",
                        location=raw_edge.location,
                    )
                )
            elif src not in nodes:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DANGLING_EDGE_SOURCE,
                        message=f"Edge references nonexistent source node '{src}'.",
                        location=raw_edge.location,
                        entity_id=src,
                    )
                )

            if not tgt:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DANGLING_EDGE_TARGET,
                        message=f"Edge index {idx} has an empty target node ID.",
                        location=raw_edge.location,
                    )
                )
            elif tgt not in nodes:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DANGLING_EDGE_TARGET,
                        message=f"Edge references nonexistent target node '{tgt}'.",
                        location=raw_edge.location,
                        entity_id=tgt,
                    )
                )

            # Determine edge ID
            edge_metadata = raw_edge.metadata.copy()
            if raw_edge.edge_id and raw_edge.edge_id.strip():
                original_eid = raw_edge.edge_id.strip()
                edge_metadata["is_generated_id"] = False
                edge_metadata["source_id"] = original_eid
                edge_metadata["id_generation_basis"] = "supplied"
                edge_id = original_eid
            else:
                edge_id = f"E_{src}_{tgt}_{idx:03d}"
                edge_metadata["is_generated_id"] = True
                edge_metadata["source_id"] = None
                edge_metadata["id_generation_basis"] = f"synthesized_from_endpoints_{src}_{tgt}_{idx:03d}"
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.INFO,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=f"Edge identifier missing; synthesized deterministic identifier '{edge_id}'. Source ID was not provided.",
                        location=raw_edge.location,
                        entity_id=edge_id,
                    )
                )

            if edge_id in seen_edge_ids:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.DUPLICATE_EDGE_ID,
                        message=f"Duplicate edge identifier '{edge_id}' detected.",
                        location=raw_edge.location,
                        entity_id=edge_id,
                    )
                )
            seen_edge_ids.add(edge_id)

            # Ambiguity Diagnostics (Correction C)
            edge_attrs = [
                ("route_selection_probability", raw_edge.route_selection_probability),
                ("process_failure_probability", raw_edge.process_failure_probability),
                ("buffer_time", raw_edge.buffer_time),
                ("transfer_batch_size", raw_edge.transfer_batch_size),
            ]
            self._scan_for_ambiguous_attributes(edge_attrs, edge_id, issues)

            # Probabilities (Route Selection vs Failure)
            route_prob = self._map_probability(
                raw_edge.route_selection_probability,
                "route_selection_probability",
                edge_id,
                raw_edge.location,
                issues,
            )
            fail_prob = self._map_probability(
                raw_edge.process_failure_probability,
                "process_failure_probability",
                edge_id,
                raw_edge.location,
                issues,
            )

            # Buffer time on edge & canonical six-state mapping (WP-B)
            buffer_time = self._map_duration(
                raw_edge.buffer_time,
                "edge_buffer_time",
                edge_id,
                raw_edge.location,
                issues,
            )
            buffer_state, resolution_desc = self._map_edge_buffer_epistemic_state(
                raw_edge=raw_edge,
                mapped_duration=buffer_time,
                edge_id=edge_id,
                edge_metadata=edge_metadata,
                issues=issues,
            )
            edge_metadata["buffer_time_provenance"] = {
                "presence": raw_edge.buffer_time.presence.value,
                "raw_value": raw_edge.buffer_time.raw_value,
                "unit": raw_edge.buffer_time.unit,
                "notes": raw_edge.buffer_time.notes,
                "ambiguity_candidates": list(raw_edge.buffer_time.ambiguity_candidates),
                "location": (
                    raw_edge.buffer_time.location.model_dump(mode="json")
                    if raw_edge.buffer_time.location is not None
                    else (
                        raw_edge.location.model_dump(mode="json")
                        if raw_edge.location is not None
                        else None
                    )
                ),
                "has_buffer_column": edge_metadata.get("has_buffer_column"),
                "original_header": edge_metadata.get("buffer_original_header"),
                "na_policy": edge_metadata.get("buffer_na_policy"),
                "epistemic_state": buffer_state.value if buffer_state is not None else None,
                "resolution_basis": resolution_desc,
            }

            # Transfer batch size
            batch_size_fp: Optional[FieldProvenance[int]] = None
            if (
                raw_edge.transfer_batch_size.presence == AttributePresence.PROVIDED
                and raw_edge.transfer_batch_size.parsed_value is not None
            ):
                batch_size_fp = FieldProvenance[int](
                    raw_text=raw_edge.transfer_batch_size.raw_value,
                    normalized_value=int(raw_edge.transfer_batch_size.parsed_value),
                    source_location=raw_edge.transfer_batch_size.location,
                    extraction_confidence=raw_edge.transfer_batch_size.confidence or 1.0,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )

            is_feedback = bool(raw_edge.is_feedback_loop) if raw_edge.is_feedback_loop is not None else False
            is_feedback_ambig = bool(
                (raw_edge.feedback_loop and raw_edge.feedback_loop.presence == AttributePresence.AMBIGUOUS)
                or raw_edge.metadata.get("is_feedback_loop_ambiguous")
                or raw_edge.metadata.get("ambiguous_feedback")
            )
            if is_feedback_ambig:
                is_feedback = False
                already_logged = any(
                    i.code == IngestionIssueCode.AMBIGUOUS_VALUE
                    and i.entity_id == edge_id
                    and "feedback" in i.message.lower()
                    for i in issues
                )
                if not already_logged:
                    candidates_str = ""
                    if raw_edge.feedback_loop and raw_edge.feedback_loop.ambiguity_candidates:
                        candidates_str = f" with candidates: [{', '.join(repr(c) for c in raw_edge.feedback_loop.ambiguity_candidates)}]."
                    elif raw_edge.metadata.get("feedback_loop_candidates"):
                        candidates_str = f" with candidates: [{', '.join(repr(c) for c in raw_edge.metadata['feedback_loop_candidates'])}]."
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.WARNING,
                            code=IngestionIssueCode.AMBIGUOUS_VALUE,
                            message=(
                                f"Feedback loop declaration on edge '{edge_id}' is AMBIGUOUS{candidates_str} "
                                "Stated status cannot be deterministically resolved; unstated in canonical model."
                            ),
                            location=raw_edge.location,
                            entity_id=edge_id,
                            raw_snippet=raw_edge.feedback_loop.raw_value if raw_edge.feedback_loop else None,
                        )
                    )

            # If edge has valid source and target, construct it
            if src in nodes and tgt in nodes:
                pedge = ProcessEdge(
                    edge_id=edge_id,
                    source_node_id=src,
                    target_node_id=tgt,
                    condition_label=raw_edge.condition_label,
                    route_selection_probability=route_prob,
                    process_failure_probability=fail_prob,
                    buffer_time=buffer_time,
                    transfer_batch_size=batch_size_fp,
                    is_feedback_loop=is_feedback,
                    buffer_time_epistemic_state=buffer_state,
                    metadata=edge_metadata,
                )
                edges.append(pedge)

        # 5. Check if mapping encountered blocking / error issues
        has_errors = any(
            i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING)
            for i in issues
        )
        if has_errors:
            return BridgeResult(
                extraction_bundle=bundle,
                canonical_graph=None,
                mapping_success=False,
                validation_result=None,
                is_structurally_valid=False,
                is_analytically_eligible=False,
                is_human_confirmed=False,
                issues=issues,
            )

        # 6. Build GraphProvenance
        raw_hash = bundle.file_sha256 or _DEFAULT_SHA256
        safe_hash = raw_hash.strip().lower()
        if len(safe_hash) != 64 or not all(c in "0123456789abcdef" for c in safe_hash):
            safe_hash = _DEFAULT_SHA256

        graph_prov = GraphProvenance(
            source_file_name=bundle.source_file_name,
            file_sha256=safe_hash,
            container_format=bundle.container_format,
            input_representation=bundle.input_representation,
            information_type=InformationType.PROCESS_SPECIFICATION,
            processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
            ingested_at_utc=bundle.extracted_at_utc,
            extractor_engine_version=self.engine_version,
        )

        # 7. Construct Canonical ProcessGraph
        safe_graph_id = re.sub(
            r"[^A-Za-z0-9_\-\.]", "_", bundle.graph_name or bundle.source_file_name
        )
        if not safe_graph_id or not safe_graph_id.strip("_"):
            safe_graph_id = f"G_{safe_hash[:8]}"

        canonical_metadata = bundle.metadata.copy()
        analytical_ambiguity_issues = [
            i for i in issues if i.code == IngestionIssueCode.AMBIGUOUS_VALUE
        ]
        blocking_unsupported_issues = [
            i
            for i in issues
            if i.code == IngestionIssueCode.UNSUPPORTED_CONSTRUCT
            and i.severity != IngestionSeverity.INFO
        ]
        if analytical_ambiguity_issues:
            canonical_metadata["has_unresolved_ambiguity"] = True
        if blocking_unsupported_issues:
            canonical_metadata["has_blocking_unsupported_constructs"] = True

        canonical_graph = ProcessGraph(
            graph_id=safe_graph_id,
            name=bundle.graph_name or bundle.source_file_name,
            provenance=graph_prov,
            nodes=nodes,
            edges=edges,
            product_family=bundle.product_family,
            metadata=canonical_metadata,
        )

        # 8. Invoke Existing Graph Validator
        val_result = validate_process_graph(canonical_graph)

        # Translate validation issues into ingestion diagnostics
        for vi in val_result.issues:
            first_entity = vi.node_ids[0] if vi.node_ids else (vi.edge_ids[0] if vi.edge_ids else None)
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING if vi.severity.value == "WARNING" else IngestionSeverity.ERROR,
                    code=IngestionIssueCode.VALIDATION_FAILURE,
                    message=f"[{vi.issue_code.value}] {vi.message}",
                    entity_id=first_entity,
                )
            )

        # 9. Analytical Eligibility Harmonization
        is_structurally_valid = val_result.is_valid

        if analytical_ambiguity_issues:
            is_analytically_eligible = False
            affected_entities = sorted(list({i.entity_id for i in analytical_ambiguity_issues if i.entity_id}))
            entities_str = f" on entity/entities: {', '.join(affected_entities)}" if affected_entities else ""
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.VALIDATION_FAILURE,
                    message=(
                        f"ProcessGraph is structurally valid but analytically ineligible: "
                        f"contains {len(analytical_ambiguity_issues)} unresolved semantic ambiguity issue(s){entities_str}. "
                        "Analytical calculations requiring deterministic semantic inputs are blocked or restricted."
                    ),
                    entity_id=affected_entities[0] if affected_entities else None,
                )
            )
        elif blocking_unsupported_issues:
            is_analytically_eligible = False
        else:
            is_analytically_eligible = val_result.is_analytically_eligible

        return BridgeResult(
            extraction_bundle=bundle,
            canonical_graph=canonical_graph,
            mapping_success=True,
            validation_result=val_result,
            is_structurally_valid=is_structurally_valid,
            is_analytically_eligible=is_analytically_eligible,
            is_human_confirmed=False,
            issues=issues,
        )

    # -------------------------------------------------------------------------
    # Helper mapping routines
    # -------------------------------------------------------------------------

    def _map_edge_buffer_epistemic_state(
        self,
        raw_edge: RawExtractedEdge,
        mapped_duration: Optional[NominalDuration],
        edge_id: str,
        edge_metadata: Dict[str, Any],
        issues: List[IngestionIssue],
    ) -> Tuple[Optional[BufferEpistemicState], str]:
        """Map extracted edge buffer evidence into canonical BufferEpistemicState without legacy fallback when known."""
        attr = raw_edge.buffer_time
        meta = raw_edge.metadata or {}
        notes = attr.notes

        # Contradictory explicit flags with duration -> guard fail-closed
        has_ambig_flag = bool(meta.get("is_buffer_time_ambiguous") or meta.get("ambiguous_buffer"))
        has_partial_flag = bool(meta.get("buffer_time_partial")) or notes == "partial_value"
        has_unknown_flag = bool(meta.get("buffer_time_unknown") or meta.get("unknown_buffer"))
        has_explicit_na = bool(meta.get("buffer_time_explicit_not_applicable")) or notes in (
            "explicit_not_applicable",
            "explicit_na_token_as_not_applicable",
        )

        if attr.presence == AttributePresence.AMBIGUOUS or has_ambig_flag:
            edge_metadata["is_buffer_time_ambiguous"] = True
            if attr.ambiguity_candidates:
                edge_metadata["buffer_time_candidates"] = list(attr.ambiguity_candidates)
            return BufferEpistemicState.AMBIGUOUS, "source_ambiguous"

        if attr.presence == AttributePresence.PROVIDED and mapped_duration is not None:
            if has_partial_flag or has_unknown_flag or has_explicit_na:
                edge_metadata["is_buffer_time_ambiguous"] = True
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.AMBIGUOUS_VALUE,
                        message=(
                            f"Edge '{edge_id}' combines numeric buffer duration with conflicting metadata flags; "
                            "buffer state set AMBIGUOUS without silent duration selection."
                        ),
                        location=attr.location or raw_edge.location,
                        entity_id=edge_id,
                    )
                )
                return BufferEpistemicState.AMBIGUOUS, "conflicting_duration_and_metadata"
            edge_metadata["buffer_time_applicability_source"] = "source_provided"
            return BufferEpistemicState.PROVIDED, "explicit_numeric"

        if attr.presence == AttributePresence.UNKNOWN or has_unknown_flag and not has_partial_flag:
            edge_metadata["buffer_time_unknown"] = True
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=(
                        f"Buffer time on edge '{edge_id}' was explicitly stated as unknown ({attr.raw_value!r}); "
                        "preserved as BufferEpistemicState.UNKNOWN."
                    ),
                    location=attr.location or raw_edge.location,
                    entity_id=edge_id,
                    raw_snippet=attr.raw_value,
                )
            )
            return BufferEpistemicState.UNKNOWN, notes or "explicit_unknown"

        if has_partial_flag:
            edge_metadata["buffer_time_partial"] = True
            edge_metadata.pop("buffer_time_unknown", None)
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=(
                        f"Buffer time on edge '{edge_id}' contains partial evidence ({attr.raw_value!r}); "
                        "preserved as BufferEpistemicState.PARTIAL."
                    ),
                    location=attr.location or raw_edge.location,
                    entity_id=edge_id,
                    raw_snippet=attr.raw_value,
                )
            )
            return BufferEpistemicState.PARTIAL, notes or "partial_evidence"

        # AttributePresence.MISSING with explicit source evidence
        if has_explicit_na:
            edge_metadata["buffer_time_applicability_source"] = notes or "explicit_not_applicable"
            return BufferEpistemicState.NOT_APPLICABLE, notes or "explicit_not_applicable"

        if notes == "column_absent" or meta.get("has_buffer_column") is False:
            edge_metadata["buffer_time_applicability_source"] = "tabular_column_absent"
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=(
                        f"Edge '{edge_id}' does not supply a buffer-time column in the tabular source; "
                        "preserved as BufferEpistemicState.MISSING without inferring zero or NOT_APPLICABLE."
                    ),
                    location=raw_edge.location,
                    entity_id=edge_id,
                )
            )
            return BufferEpistemicState.MISSING, "tabular_column_absent"

        if notes in ("column_present_blank", "column_present_unit_only_missing_value") or meta.get("has_buffer_column") is True:
            edge_metadata["buffer_time_applicability_source"] = notes or "column_present_blank"
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                    message=(
                        f"Edge '{edge_id}' has a present buffer column with blank cell; "
                        "preserved as BufferEpistemicState.MISSING without zero imputation."
                    ),
                    location=attr.location or raw_edge.location,
                    entity_id=edge_id,
                )
            )
            return BufferEpistemicState.MISSING, notes or "column_present_blank"

        # Unannotated manually constructed RawExtractedEdge (no column evidence provided)
        return None, "legacy_unannotated_raw_edge"

    def _scan_for_ambiguous_attributes(
        self,
        attributes: List[Tuple[str, RawExtractedAttribute]],
        entity_id: str,
        issues: List[IngestionIssue],
    ) -> None:
        """Detect presence=AMBIGUOUS attributes and emit structured AMBIGUOUS_VALUE issues."""
        for field_name, attr in attributes:
            if attr.presence == AttributePresence.AMBIGUOUS:
                already_logged = any(
                    i.code == IngestionIssueCode.AMBIGUOUS_VALUE
                    and i.entity_id == entity_id
                    and field_name in i.message
                    for i in issues
                )
                if not already_logged:
                    candidates_str = ", ".join(repr(c) for c in attr.ambiguity_candidates)
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.WARNING,
                            code=IngestionIssueCode.AMBIGUOUS_VALUE,
                            message=(
                                f"Attribute '{field_name}' on '{entity_id}' is AMBIGUOUS with "
                                f"candidates: [{candidates_str}]. No candidate selected; unstated in canonical model."
                            ),
                            location=attr.location,
                            entity_id=entity_id,
                            raw_snippet=attr.raw_value,
                        )
                    )

    def _map_node_type(
        self,
        attr: RawExtractedAttribute[NodeType],
        node_id: str,
        loc: Optional[SourceLocation],
        issues: List[IngestionIssue],
    ) -> NodeType:
        if attr.presence == AttributePresence.PROVIDED and attr.parsed_value:
            val = attr.parsed_value
            if isinstance(val, NodeType):
                return val
            try:
                return NodeType(str(val).upper())
            except ValueError:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.UNKNOWN_ELEMENT_TYPE,
                        message=f"Unrecognized NodeType '{val}' for node '{node_id}'; defaulted to OPERATION.",
                        location=loc,
                        entity_id=node_id,
                    )
                )
                return NodeType.OPERATION
        return NodeType.OPERATION

    def _map_nominal_timing(
        self,
        raw_node: RawExtractedNode,
        node_id: str,
        issues: List[IngestionIssue],
    ) -> NominalTiming:
        cycle_time = self._map_duration(
            raw_node.cycle_time, "cycle_time", node_id, raw_node.location, issues
        )
        setup_time = self._map_duration(
            raw_node.setup_time, "setup_time", node_id, raw_node.location, issues
        )
        queue_time = self._map_duration(
            raw_node.queue_time, "queue_time", node_id, raw_node.location, issues
        )
        transport_time = self._map_duration(
            raw_node.transport_time, "transport_time", node_id, raw_node.location, issues
        )
        buffer_time = self._map_duration(
            raw_node.buffer_time, "buffer_time", node_id, raw_node.location, issues
        )

        # Setup Allocation Basis: Never silently allocate setup time when allocation basis is unknown!
        alloc_basis = SetupAllocationBasis.UNKNOWN
        if (
            raw_node.setup_allocation_basis.presence == AttributePresence.PROVIDED
            and raw_node.setup_allocation_basis.parsed_value
        ):
            val = raw_node.setup_allocation_basis.parsed_value
            if isinstance(val, SetupAllocationBasis):
                alloc_basis = val
            else:
                try:
                    alloc_basis = SetupAllocationBasis(str(val).upper())
                except ValueError:
                    alloc_basis = SetupAllocationBasis.UNKNOWN

        return NominalTiming(
            cycle_time=cycle_time,
            setup_time=setup_time,
            setup_allocation_basis=alloc_basis,
            queue_time=queue_time,
            transport_time=transport_time,
            buffer_time=buffer_time,
        )

    def _map_duration(
        self,
        attr: RawExtractedAttribute[float],
        field_name: str,
        entity_id: str,
        loc: Optional[SourceLocation],
        issues: List[IngestionIssue],
    ) -> Optional[NominalDuration]:
        """Convert a raw duration attribute into a canonical NominalDuration."""
        if attr.presence != AttributePresence.PROVIDED or attr.parsed_value is None:
            # Preserved strictly as None (Zero-Fabrication Rule)
            return None

        val = attr.parsed_value
        raw_unit_str = attr.unit or "MINUTES"

        try:
            unit = TimeScaleUnit(raw_unit_str.upper())
        except (ValueError, AttributeError):
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_UNIT,
                    message=f"Unsupported time unit '{raw_unit_str}' on {field_name} for '{entity_id}'.",
                    location=attr.location or loc,
                    entity_id=entity_id,
                )
            )
            return None

        try:
            canonical_secs = normalize_to_seconds(val, unit)
        except TimingValidationError as e:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Invalid duration value {val} on {field_name} for '{entity_id}': {e}",
                    location=attr.location or loc,
                    entity_id=entity_id,
                )
            )
            return None

        conf = attr.confidence
        if conf is not None:
            if not isinstance(conf, (int, float)) or not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.INVALID_NUMERIC,
                        message=f"Invalid confidence {conf} on {field_name} for '{entity_id}'. Must be finite float in [0.0, 1.0].",
                        location=attr.location or loc,
                        entity_id=entity_id,
                    )
                )
                return None

        try:
            field_prov = FieldProvenance[float](
                raw_text=attr.raw_value or str(val),
                normalized_value=float(val),
                unit=unit.value,
                source_location=attr.location or loc,
                extraction_confidence=conf if conf is not None else 1.0,
                review_status=ReviewStatus.DRAFT_EXTRACTION,
            )
        except ProvenanceError as e:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Provenance error on {field_name} for '{entity_id}': {e}",
                    location=attr.location or loc,
                    entity_id=entity_id,
                )
            )
            return None

        return NominalDuration(
            declared_value=float(val),
            declared_unit=unit,
            canonical_seconds=canonical_secs,
            provenance=field_prov,
        )

    def _map_classification(
        self,
        attr: RawExtractedAttribute[ClassificationCategory],
        node_id: str,
    ) -> FieldProvenance[ClassificationCategory]:
        if attr.presence == AttributePresence.PROVIDED and attr.parsed_value:
            val = attr.parsed_value
            if isinstance(val, ClassificationCategory):
                cat = val
            else:
                try:
                    cat = ClassificationCategory(str(val).upper())
                except ValueError:
                    cat = ClassificationCategory.UNKNOWN

            conf = attr.confidence
            if conf is not None:
                if not isinstance(conf, (int, float)) or not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
                    conf = None

            try:
                return FieldProvenance[ClassificationCategory](
                    raw_text=attr.raw_value or cat.value,
                    normalized_value=cat,
                    source_location=attr.location,
                    extraction_confidence=conf if conf is not None else 1.0,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )
            except ProvenanceError:
                return FieldProvenance[ClassificationCategory](
                    normalized_value=ClassificationCategory.UNKNOWN,
                    extraction_confidence=None,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )

        return FieldProvenance[ClassificationCategory](
            normalized_value=ClassificationCategory.UNKNOWN,
            extraction_confidence=None,
            review_status=ReviewStatus.DRAFT_EXTRACTION,
        )

    def _map_probability(
        self,
        attr: RawExtractedAttribute[float],
        field_name: str,
        entity_id: str,
        loc: Optional[SourceLocation],
        issues: List[IngestionIssue],
    ) -> Optional[FieldProvenance[float]]:
        if attr.presence != AttributePresence.PROVIDED or attr.parsed_value is None:
            return None

        val = float(attr.parsed_value)
        if not math.isfinite(val) or val < 0.0 or val > 1.0:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"{field_name} must lie within [0.0, 1.0], got {val} on '{entity_id}'.",
                    location=attr.location or loc,
                    entity_id=entity_id,
                )
            )
            return None

        conf = attr.confidence
        if conf is not None:
            if not isinstance(conf, (int, float)) or not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.INVALID_NUMERIC,
                        message=f"Invalid confidence {conf} on {field_name} for '{entity_id}'. Must be finite float in [0.0, 1.0].",
                        location=attr.location or loc,
                        entity_id=entity_id,
                    )
                )
                return None

        try:
            return FieldProvenance[float](
                raw_text=attr.raw_value or str(val),
                normalized_value=val,
                source_location=attr.location or loc,
                extraction_confidence=conf if conf is not None else 1.0,
                review_status=ReviewStatus.DRAFT_EXTRACTION,
            )
        except ProvenanceError as e:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Provenance error on {field_name} for '{entity_id}': {e}",
                    location=attr.location or loc,
                    entity_id=entity_id,
                )
            )
            return None

    def _map_resources(
        self,
        raw_node: RawExtractedNode,
        node_id: str,
        issues: List[IngestionIssue],
    ) -> ResourceAssignment:
        def _make_res_fp(attr: RawExtractedAttribute[Any], field_name: str, target_type):
            if attr.presence != AttributePresence.PROVIDED or attr.parsed_value is None:
                return None
            conf = attr.confidence
            if conf is not None:
                if not isinstance(conf, (int, float)) or not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.INVALID_NUMERIC,
                            message=f"Invalid confidence {conf} on resource '{field_name}' for '{node_id}'.",
                            location=attr.location,
                            entity_id=node_id,
                        )
                    )
                    return None
            try:
                val = target_type(attr.parsed_value)
                return FieldProvenance(
                    raw_text=attr.raw_value or str(val),
                    normalized_value=val,
                    source_location=attr.location,
                    extraction_confidence=conf if conf is not None else 1.0,
                    review_status=ReviewStatus.DRAFT_EXTRACTION,
                )
            except (ProvenanceError, ValueError) as e:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.INVALID_NUMERIC,
                        message=f"Error constructing resource '{field_name}' for '{node_id}': {e}",
                        location=attr.location,
                        entity_id=node_id,
                    )
                )
                return None

        return ResourceAssignment(
            operator_count=_make_res_fp(raw_node.operator_count, "operator_count", int),
            machine_id=_make_res_fp(raw_node.machine_id, "machine_id", str),
            work_center=_make_res_fp(raw_node.work_center, "work_center", str),
            department=_make_res_fp(raw_node.department, "department", str),
            operator_role=_make_res_fp(raw_node.operator_role, "operator_role", str),
        )
