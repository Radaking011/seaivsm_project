"""Canonical ProcessGraph data contract and core manufacturing models.

Fully compliant with SE-AI-VSM Phase 0.5 architecture:
- Non-blank string identifiers on nodes, edges, and graphs.
- Strictly finite, non-negative nominal durations.
- Decoupled route-selection and process-failure probabilities.
- Per-batch vs per-unit setup time allocation representation.
- Lossless serialization and round-trip deserialization via Pydantic v2.
"""

from __future__ import annotations
import json
import math
from typing import Any, Dict, List, Optional
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from src.specification.enums import (
    BufferEpistemicState,
    ClassificationCategory,
    NodeType,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.exceptions import (
    IdentifierError,
    TimingValidationError,
)
from src.specification.provenance import (
    FieldProvenance,
    GraphProvenance,
)
from src.specification.time_units import normalize_to_seconds


class NominalDuration(BaseModel):
    """An explicit nominal duration with declared unit and canonical second normalization."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    declared_value: float
    declared_unit: TimeScaleUnit = TimeScaleUnit.MINUTES
    canonical_seconds: float = 0.0
    provenance: Optional[FieldProvenance[float]] = None

    @model_validator(mode="before")
    @classmethod
    def compute_canonical_seconds(cls, data: Any) -> Any:
        if isinstance(data, dict):
            val = data.get("declared_value")
            unit_val = data.get("declared_unit", TimeScaleUnit.MINUTES)
            if val is not None:
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise TimingValidationError(f"declared_value must be numeric, got {type(val).__name__}")
                if not math.isfinite(val):
                    raise TimingValidationError(f"declared_value must be finite, got {val}")
                if val < 0.0:
                    raise TimingValidationError(f"declared_value must be non-negative, got {val}")
                if not isinstance(unit_val, TimeScaleUnit):
                    unit_val = TimeScaleUnit(unit_val)
                sec = normalize_to_seconds(val, unit_val)
                data["canonical_seconds"] = sec
                data["declared_value"] = float(val)
                data["declared_unit"] = unit_val
        return data


class NominalTiming(BaseModel):
    """Aggregates declared manufacturing process timings.
    
    ZERO-FABRICATION RULE: Omitted timing attributes remain None.
    
    Timing Semantics Distinction:
    - queue_time: Pre-process waiting duration experienced before processing at a workstation (in-queue dwell).
    - buffer_time: Inter-operation inventory dwell, staging buffer, or transfer-related buffering time.
    """
    model_config = ConfigDict(frozen=False, extra="forbid")

    cycle_time: Optional[NominalDuration] = None
    setup_time: Optional[NominalDuration] = None
    setup_allocation_basis: SetupAllocationBasis = SetupAllocationBasis.UNKNOWN
    queue_time: Optional[NominalDuration] = Field(
        default=None,
        description="Waiting period before processing at a workstation (pre-operation/in-queue dwell)."
    )
    transport_time: Optional[NominalDuration] = Field(
        default=None,
        description="Transit or conveyance duration between locations or workstations."
    )
    buffer_time: Optional[NominalDuration] = Field(
        default=None,
        description="Inventory dwell, staging buffer, or transfer-related buffering time."
    )


class ResourceAssignment(BaseModel):
    """Manufacturing resources allocated to an activity."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    operator_count: Optional[FieldProvenance[int]] = None
    machine_id: Optional[FieldProvenance[str]] = None
    work_center: Optional[FieldProvenance[str]] = None
    department: Optional[FieldProvenance[str]] = None
    operator_role: Optional[FieldProvenance[str]] = None

    @field_validator("operator_count")
    @classmethod
    def validate_operator_count(
        cls, v: Optional[FieldProvenance[int]]
    ) -> Optional[FieldProvenance[int]]:
        if v is not None and v.normalized_value is not None:
            if v.normalized_value < 0:
                raise TimingValidationError(f"operator_count cannot be negative: {v.normalized_value}")
        return v


class ProcessNode(BaseModel):
    """A discrete operation, gateway, event, or buffer in the process specification."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    node_id: str
    node_type: NodeType
    name: str
    description: Optional[str] = None
    timing: NominalTiming = Field(default_factory=NominalTiming)
    classification: FieldProvenance[ClassificationCategory] = Field(
        default_factory=lambda: FieldProvenance(
            normalized_value=ClassificationCategory.UNKNOWN,
            extraction_confidence=None,
        )
    )
    resources: ResourceAssignment = Field(default_factory=ResourceAssignment)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("node_id", "name")
    @classmethod
    def validate_non_blank_id_and_name(cls, v: str, info) -> str:
        if not isinstance(v, str) or not v.strip():
            raise IdentifierError(f"ProcessNode '{info.field_name}' must be a non-empty string.")
        return v.strip()


class ProcessEdge(BaseModel):
    """A directed causal or sequence connection between two process nodes."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    edge_id: str
    source_node_id: str
    target_node_id: str
    condition_label: Optional[str] = None
    # STRICT SEPARATION: Route selection vs process defect failure
    route_selection_probability: Optional[FieldProvenance[float]] = None
    process_failure_probability: Optional[FieldProvenance[float]] = None
    buffer_time: Optional[NominalDuration] = Field(
        default=None,
        description="Inter-operation transit buffer or transfer-related waiting duration along this directed edge."
    )
    transfer_batch_size: Optional[FieldProvenance[int]] = None
    is_feedback_loop: bool = False
    buffer_time_epistemic_state: Optional[BufferEpistemicState] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_buffer_time_invariants(self) -> ProcessEdge:
        """Enforce fail-closed canonical invariants on buffer_time and its epistemic state."""
        res = resolve_effective_buffer_state(self)
        if not res.is_invariant_valid:
            raise TimingValidationError(
                res.invariant_error or f"Invalid canonical buffer state on edge '{self.edge_id}'."
            )
        return self

    @field_validator("edge_id", "source_node_id", "target_node_id")
    @classmethod
    def validate_non_blank_identifiers(cls, v: str, info) -> str:
        if not isinstance(v, str) or not v.strip():
            raise IdentifierError(f"ProcessEdge '{info.field_name}' must be a non-empty string.")
        return v.strip()

    @field_validator("route_selection_probability", "process_failure_probability")
    @classmethod
    def validate_probabilities(
        cls, v: Optional[FieldProvenance[float]], info
    ) -> Optional[FieldProvenance[float]]:
        if v is not None and v.normalized_value is not None:
            prob = v.normalized_value
            if not isinstance(prob, (int, float)) or isinstance(prob, bool):
                raise TimingValidationError(f"{info.field_name} must be numeric, got {prob}")
            if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
                raise TimingValidationError(
                    f"{info.field_name} must lie strictly within [0.0, 1.0], got {prob}"
                )
        return v


class BufferResolutionResult(BaseModel):
    """Deterministic epistemic resolution outcome for ProcessEdge.buffer_time."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    effective_state: BufferEpistemicState
    resolution_basis: str
    is_legacy_fallback: bool
    is_invariant_valid: bool = True
    invariant_error: Optional[str] = None
    has_metadata_conflict: bool = False


_BUFFER_AMBIGUOUS_META_KEYS = ("is_buffer_time_ambiguous", "ambiguous_buffer")
_BUFFER_UNKNOWN_META_KEYS = ("buffer_time_unknown", "unknown_buffer")
_BUFFER_PARTIAL_META_KEYS = ("buffer_time_partial",)


def _is_valid_finite_duration(duration: Optional[NominalDuration]) -> bool:
    return (
        duration is not None
        and duration.canonical_seconds is not None
        and math.isfinite(duration.canonical_seconds)
        and duration.canonical_seconds >= 0.0
    )


def resolve_effective_buffer_state(edge: ProcessEdge) -> BufferResolutionResult:
    """Resolve effective canonical buffer epistemic state fail-closed.

    Distinguishes explicit NOT_APPLICABLE from legacy None fallback, enforces
    canonical state-duration invariants (separating malformed states from source
    AMBIGUOUS evidence), and applies precedence:
    AMBIGUOUS > UNKNOWN > PARTIAL > MISSING > PROVIDED > NOT_APPLICABLE.
    """
    meta = edge.metadata or {}
    has_ambig_flag = any(bool(meta.get(k)) for k in _BUFFER_AMBIGUOUS_META_KEYS)
    has_unknown_flag = any(bool(meta.get(k)) for k in _BUFFER_UNKNOWN_META_KEYS)
    has_partial_flag = any(bool(meta.get(k)) for k in _BUFFER_PARTIAL_META_KEYS)

    active_legacy_states = [
        flag_state
        for is_set, flag_state in (
            (has_ambig_flag, BufferEpistemicState.AMBIGUOUS),
            (has_unknown_flag, BufferEpistemicState.UNKNOWN),
            (has_partial_flag, BufferEpistemicState.PARTIAL),
        )
        if is_set
    ]
    has_meta_conflict = len(active_legacy_states) > 1

    state = edge.buffer_time_epistemic_state
    dur = edge.buffer_time
    has_dur_obj = dur is not None
    has_valid_dur = _is_valid_finite_duration(dur)

    # Check malformed duration objects (excluding documented legacy unknown fixture)
    is_legacy_unknown_fixture = (
        state is None
        and has_dur_obj
        and dur.canonical_seconds is None
        and has_unknown_flag
    )
    if has_dur_obj and not has_valid_dur and not is_legacy_unknown_fixture:
        return BufferResolutionResult(
            effective_state=state or BufferEpistemicState.UNKNOWN,
            resolution_basis="malformed_duration_object",
            is_legacy_fallback=False,
            is_invariant_valid=False,
            invariant_error=(
                f"Edge '{edge.edge_id}' carries buffer_time with invalid or missing canonical_seconds."
            ),
            has_metadata_conflict=has_meta_conflict,
        )

    # Explicit epistemic state invariants (strictly checked; never treated as source AMBIGUOUS)
    if state is not None:
        if state == BufferEpistemicState.PROVIDED:
            if not has_valid_dur:
                return BufferResolutionResult(
                    effective_state=BufferEpistemicState.PROVIDED,
                    resolution_basis="malformed_invariant",
                    is_legacy_fallback=False,
                    is_invariant_valid=False,
                    invariant_error=(
                        f"Edge '{edge.edge_id}' declares BufferEpistemicState.PROVIDED without a valid finite non-negative duration."
                    ),
                    has_metadata_conflict=has_meta_conflict,
                )
            if active_legacy_states:
                return BufferResolutionResult(
                    effective_state=BufferEpistemicState.PROVIDED,
                    resolution_basis="malformed_invariant",
                    is_legacy_fallback=False,
                    is_invariant_valid=False,
                    invariant_error=(
                        f"Edge '{edge.edge_id}' declares BufferEpistemicState.PROVIDED in contradiction with legacy metadata flags {[s.value for s in active_legacy_states]}."
                    ),
                    has_metadata_conflict=True,
                )
            return BufferResolutionResult(
                effective_state=BufferEpistemicState.PROVIDED,
                resolution_basis="explicit_state",
                is_legacy_fallback=False,
                is_invariant_valid=True,
                has_metadata_conflict=False,
            )

        # Non-PROVIDED explicit states must never carry a duration
        if has_dur_obj:
            return BufferResolutionResult(
                effective_state=state,
                resolution_basis="malformed_invariant",
                is_legacy_fallback=False,
                is_invariant_valid=False,
                invariant_error=(
                    f"Edge '{edge.edge_id}' declares BufferEpistemicState.{state.value} and must not carry a duration."
                ),
                has_metadata_conflict=has_meta_conflict,
            )

        # Check explicit state vs conflicting legacy metadata flags
        if state in (BufferEpistemicState.NOT_APPLICABLE, BufferEpistemicState.MISSING):
            if active_legacy_states:
                return BufferResolutionResult(
                    effective_state=state,
                    resolution_basis="malformed_invariant",
                    is_legacy_fallback=False,
                    is_invariant_valid=False,
                    invariant_error=(
                        f"Edge '{edge.edge_id}' declares BufferEpistemicState.{state.value} in contradiction with legacy metadata flags {[s.value for s in active_legacy_states]}."
                    ),
                    has_metadata_conflict=True,
                )
        elif any(s != state for s in active_legacy_states):
            return BufferResolutionResult(
                effective_state=state,
                resolution_basis="malformed_invariant",
                is_legacy_fallback=False,
                is_invariant_valid=False,
                invariant_error=(
                    f"Edge '{edge.edge_id}' declares BufferEpistemicState.{state.value} in contradiction with legacy metadata flags {[s.value for s in active_legacy_states]}."
                ),
                has_metadata_conflict=True,
            )

        return BufferResolutionResult(
            effective_state=state,
            resolution_basis="explicit_state",
            is_legacy_fallback=False,
            is_invariant_valid=True,
            has_metadata_conflict=False,
        )

    # Legacy compatibility path (buffer_time_epistemic_state is None):
    # Fail-closed precedence: AMBIGUOUS > UNKNOWN > PARTIAL > PROVIDED > NOT_APPLICABLE
    if has_ambig_flag:
        return BufferResolutionResult(
            effective_state=BufferEpistemicState.AMBIGUOUS,
            resolution_basis="legacy_metadata_flag",
            is_legacy_fallback=False,
            is_invariant_valid=True,
            has_metadata_conflict=has_meta_conflict,
        )
    if has_unknown_flag:
        return BufferResolutionResult(
            effective_state=BufferEpistemicState.UNKNOWN,
            resolution_basis="legacy_metadata_flag",
            is_legacy_fallback=False,
            is_invariant_valid=True,
            has_metadata_conflict=has_meta_conflict,
        )
    if has_partial_flag:
        return BufferResolutionResult(
            effective_state=BufferEpistemicState.PARTIAL,
            resolution_basis="legacy_metadata_flag",
            is_legacy_fallback=False,
            is_invariant_valid=True,
            has_metadata_conflict=has_meta_conflict,
        )
    if has_valid_dur:
        return BufferResolutionResult(
            effective_state=BufferEpistemicState.PROVIDED,
            resolution_basis="inferred_from_duration",
            is_legacy_fallback=False,
            is_invariant_valid=True,
            has_metadata_conflict=False,
        )
    return BufferResolutionResult(
        effective_state=BufferEpistemicState.NOT_APPLICABLE,
        resolution_basis="legacy_default_fallback",
        is_legacy_fallback=True,
        is_invariant_valid=True,
        has_metadata_conflict=False,
    )


class ProcessGraph(BaseModel):
    """The root container representing a complete manufacturing process specification."""
    model_config = ConfigDict(frozen=False, extra="forbid")

    graph_id: str
    name: str
    provenance: GraphProvenance
    nodes: Dict[str, ProcessNode] = Field(default_factory=dict)
    edges: List[ProcessEdge] = Field(default_factory=list)
    product_family: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("graph_id", "name")
    @classmethod
    def validate_non_blank_graph_id_and_name(cls, v: str, info) -> str:
        if not isinstance(v, str) or not v.strip():
            raise IdentifierError(f"ProcessGraph '{info.field_name}' must be a non-empty string.")
        return v.strip()

    def add_node(self, node: ProcessNode) -> None:
        """Add a validated ProcessNode to the graph collection."""
        if not isinstance(node, ProcessNode):
            raise TypeError(f"Expected ProcessNode instance, got {type(node).__name__}")
        self.nodes[node.node_id] = node

    def add_edge(self, edge: ProcessEdge) -> None:
        """Add a validated ProcessEdge to the graph collection."""
        if not isinstance(edge, ProcessEdge):
            raise TypeError(f"Expected ProcessEdge instance, got {type(edge).__name__}")
        self.edges.append(edge)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize graph to a Python dictionary using ISO formatted timestamps."""
        return self.model_dump(mode="json")

    def to_json(self, indent: int = 2) -> str:
        """Serialize graph to a JSON formatted string."""
        return self.model_dump_json(indent=indent)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ProcessGraph:
        """Deserialize graph from a dictionary with strict validation."""
        return cls.model_validate(data)

    @classmethod
    def from_json(cls, json_str: str) -> ProcessGraph:
        """Deserialize graph from a JSON formatted string."""
        return cls.model_validate_json(json_str)
