"""Tabular schema normalization, column mapping, and cell value parsing helpers.

Provides shared utilities for CSV and XLSX adapters:
- Column header normalization and canonical attribute identification.
- Epistemic cell value parsing into RawExtractedAttribute (PROVIDED, MISSING, UNKNOWN, AMBIGUOUS).
- Unit detection and validation against canonical TimeScaleUnit.
- Numeric bounds, non-finite checks, and boolean rejection.
- Zero-preservation, False-preservation, and zero-fabrication discipline.
"""

from __future__ import annotations

import math
import re
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

from src.specification.enums import (
    ClassificationCategory,
    NodeType,
    SetupAllocationBasis,
    TimeScaleUnit,
)
from src.specification.ingestion.models import (
    AttributePresence,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    RawExtractedAttribute,
)
from src.specification.provenance import SourceLocation


class CanonicalColumn(str, Enum):
    """Normalized canonical column names recognized across tabular layouts."""

    # Node attributes
    NODE_ID = "node_id"
    NODE_TYPE = "node_type"
    NAME = "name"
    DESCRIPTION = "description"
    CYCLE_TIME = "cycle_time"
    CYCLE_TIME_UNIT = "cycle_time_unit"
    SETUP_TIME = "setup_time"
    SETUP_TIME_UNIT = "setup_time_unit"
    SETUP_ALLOCATION_BASIS = "setup_allocation_basis"
    QUEUE_TIME = "queue_time"
    QUEUE_TIME_UNIT = "queue_time_unit"
    TRANSPORT_TIME = "transport_time"
    TRANSPORT_TIME_UNIT = "transport_time_unit"
    BUFFER_TIME = "buffer_time"
    BUFFER_TIME_UNIT = "buffer_time_unit"
    CLASSIFICATION = "classification"
    OPERATOR_COUNT = "operator_count"
    MACHINE_ID = "machine_id"
    WORK_CENTER = "work_center"
    DEPARTMENT = "department"
    OPERATOR_ROLE = "operator_role"

    # Edge attributes
    EDGE_ID = "edge_id"
    SOURCE_NODE_ID = "source_node_id"
    TARGET_NODE_ID = "target_node_id"
    EDGE_TYPE = "edge_type"
    CONDITION_LABEL = "condition_label"
    ROUTE_SELECTION_PROBABILITY = "route_selection_probability"
    PROCESS_FAILURE_PROBABILITY = "process_failure_probability"
    EDGE_BUFFER_TIME = "edge_buffer_time"
    EDGE_BUFFER_TIME_UNIT = "edge_buffer_time_unit"
    TRANSFER_BATCH_SIZE = "transfer_batch_size"
    IS_FEEDBACK_LOOP = "is_feedback_loop"

    # Single-table relationship columns
    PREDECESSOR = "predecessor"
    SUCCESSOR = "successor"


# Synonyms and alias mappings to canonical columns
_COLUMN_ALIASES: Dict[CanonicalColumn, Set[str]] = {
    CanonicalColumn.NODE_ID: {
        "node_id", "id", "node", "step_id", "op_id", "operation_id",
        "activity_id", "task_id", "nodeid", "stepid", "opid",
    },
    CanonicalColumn.NODE_TYPE: {
        "node_type", "type", "kind", "element_type", "nodetype", "activity_type",
    },
    CanonicalColumn.NAME: {
        "name", "node_name", "step_name", "operation_name", "label",
        "title", "activity", "operation", "step", "task_name",
    },
    CanonicalColumn.DESCRIPTION: {
        "description", "desc", "details", "notes", "comment", "comments",
    },
    CanonicalColumn.CYCLE_TIME: {
        "cycle_time", "ct", "cycle_time_val", "processing_time", "pt",
        "run_time", "cycletime", "process_time", "duration",
    },
    CanonicalColumn.CYCLE_TIME_UNIT: {
        "cycle_time_unit", "ct_unit", "time_unit", "unit", "ct_time_unit",
    },
    CanonicalColumn.SETUP_TIME: {
        "setup_time", "st", "changeover_time", "setup", "setuptime",
        "c/o_time", "co_time",
    },
    CanonicalColumn.SETUP_TIME_UNIT: {
        "setup_time_unit", "st_unit", "setup_unit",
    },
    CanonicalColumn.SETUP_ALLOCATION_BASIS: {
        "setup_allocation_basis", "setup_basis", "allocation_basis",
        "setup_type", "setup_allocation", "allocation",
    },
    CanonicalColumn.QUEUE_TIME: {
        "queue_time", "qt", "wait_time", "queue", "queuetime", "waittime",
    },
    CanonicalColumn.QUEUE_TIME_UNIT: {
        "queue_time_unit", "qt_unit", "queue_unit",
    },
    CanonicalColumn.TRANSPORT_TIME: {
        "transport_time", "tt", "move_time", "transporttime", "movetime",
    },
    CanonicalColumn.TRANSPORT_TIME_UNIT: {
        "transport_time_unit", "tt_unit", "transport_unit",
    },
    CanonicalColumn.BUFFER_TIME: {
        "buffer_time", "bt", "holding_time", "buffertime", "storage_time",
    },
    CanonicalColumn.BUFFER_TIME_UNIT: {
        "buffer_time_unit", "bt_unit", "buffer_unit",
    },
    CanonicalColumn.CLASSIFICATION: {
        "classification", "value_category", "value_type", "va_nva",
        "category", "lean_classification", "value_stream_type",
    },
    CanonicalColumn.OPERATOR_COUNT: {
        "operator_count", "operators", "headcount", "crew_size",
        "operator", "fte", "staff",
    },
    CanonicalColumn.MACHINE_ID: {
        "machine_id", "machine", "equipment_id", "equipment", "asset_id",
    },
    CanonicalColumn.WORK_CENTER: {
        "work_center", "workcenter", "work_centre", "cell", "station",
        "line", "area",
    },
    CanonicalColumn.DEPARTMENT: {
        "department", "dept", "function", "group",
    },
    CanonicalColumn.OPERATOR_ROLE: {
        "operator_role", "role", "skill", "job_title",
    },
    CanonicalColumn.EDGE_ID: {
        "edge_id", "edgeid", "link_id", "flow_id", "transition_id",
    },
    CanonicalColumn.SOURCE_NODE_ID: {
        "source_node_id", "source", "source_id", "from", "from_node",
        "from_step", "source_node", "sourceid", "from_id",
    },
    CanonicalColumn.TARGET_NODE_ID: {
        "target_node_id", "target", "target_id", "to", "to_node",
        "to_step", "target_node", "targetid", "to_id",
    },
    CanonicalColumn.EDGE_TYPE: {
        "edge_type", "link_type", "flow_type",
    },
    CanonicalColumn.CONDITION_LABEL: {
        "condition_label", "condition", "guard", "branch_condition",
    },
    CanonicalColumn.ROUTE_SELECTION_PROBABILITY: {
        "route_selection_probability", "route_prob", "routing_probability",
        "route_probability", "probability", "branch_prob", "routing_prob",
    },
    CanonicalColumn.PROCESS_FAILURE_PROBABILITY: {
        "process_failure_probability", "failure_probability", "rework_probability",
        "failure_prob", "defect_rate", "scrap_rate", "rework_prob",
    },
    CanonicalColumn.EDGE_BUFFER_TIME: {
        "edge_buffer_time", "link_buffer_time", "transfer_time", "wait_between_steps",
    },
    CanonicalColumn.EDGE_BUFFER_TIME_UNIT: {
        "edge_buffer_time_unit", "edge_time_unit",
    },
    CanonicalColumn.TRANSFER_BATCH_SIZE: {
        "transfer_batch_size", "batch_size", "transfer_batch", "lot_size",
        "batch", "lotsize",
    },
    CanonicalColumn.IS_FEEDBACK_LOOP: {
        "is_feedback_loop", "is_feedback", "feedback", "rework",
        "is_rework", "feedback_loop", "rework_loop", "loop",
    },
    CanonicalColumn.PREDECESSOR: {
        "predecessor", "predecessors", "prev", "previous",
        "previous_step", "inputs", "upstream",
    },
    CanonicalColumn.SUCCESSOR: {
        "successor", "successors", "next", "next_step",
        "outputs", "downstream", "then",
    },
}

# Inverted mapping: normalized alias -> CanonicalColumn
_ALIAS_LOOKUP: Dict[str, CanonicalColumn] = {}
for col, aliases in _COLUMN_ALIASES.items():
    for alias in aliases:
        norm = re.sub(r"[^a-z0-9_]", "", alias.lower().strip())
        _ALIAS_LOOKUP[norm] = col


def normalize_column_name(raw_name: str) -> Optional[CanonicalColumn]:
    """Normalize a raw header string to its canonical column definition."""
    if not raw_name or not str(raw_name).strip():
        return None
    cleaned = re.sub(r"[^a-z0-9_]", "", str(raw_name).lower().strip())
    return _ALIAS_LOOKUP.get(cleaned)


def is_explicit_unknown(val_str: str) -> bool:
    """Check if a string explicitly declares an unknown/unstated epistemic value."""
    cleaned = val_str.strip().lower()
    return cleaned in {"unknown", "unk", "?", "n/a", "na", "unstated", "tbd", "none", "null", "-"}


VALID_NA_POLICIES = ("unknown", "not_applicable")
_EXPLICIT_NOT_APPLICABLE_PHRASES = {"not applicable", "not_applicable"}
_EXPLICIT_NA_TOKENS = {"n/a", "na", "-"}
_EXPLICIT_PARTIAL_TOKENS = {"partial", "incomplete"}
_EXPLICIT_STRICT_UNKNOWN_TOKENS = {"unknown", "unk", "?", "unstated", "tbd", "none", "null"}


def validate_na_policy(na_policy: str) -> str:
    """Validate explicit parsing policy for bare 'N/A'/'na'/'-' tokens."""
    if na_policy not in VALID_NA_POLICIES:
        raise ValueError(f"Unsupported na_policy '{na_policy}'. Allowed: {VALID_NA_POLICIES}.")
    return na_policy


def check_ambiguous_value(val_str: str) -> Tuple[bool, List[str]]:
    """Check if a string represents an ambiguous set of candidate values.
    
    Examples: '10 or 15', '10 / 15', '10|15', 'true | false', 'yes / no'.
    """
    cleaned = val_str.strip()
    # Check 'or'
    if re.search(r"\b(or)\b", cleaned, re.IGNORECASE):
        parts = [p.strip() for p in re.split(r"\b(?:or)\b", cleaned, flags=re.IGNORECASE) if p.strip()]
        if len(parts) >= 2:
            return True, parts

    # Check '|'
    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|") if p.strip()]
        if len(parts) >= 2:
            return True, parts

    # Check '/' (excluding date patterns like YYYY/MM/DD)
    if "/" in cleaned and not re.match(r"^\d{4}/\d{1,2}/\d{1,2}$", cleaned):
        parts = [p.strip() for p in cleaned.split("/") if p.strip()]
        if len(parts) >= 2:
            return True, parts

    return False, []


_UNIT_PATTERNS = {
    TimeScaleUnit.SECONDS: re.compile(r"^(s|sec|secs|seconds?)$", re.IGNORECASE),
    TimeScaleUnit.MINUTES: re.compile(r"^(m|min|mins|minutes?)$", re.IGNORECASE),
    TimeScaleUnit.HOURS: re.compile(r"^(h|hr|hrs|hours?)$", re.IGNORECASE),
    TimeScaleUnit.DAYS: re.compile(r"^(d|day|days)$", re.IGNORECASE),
}


def normalize_time_unit(unit_str: Optional[str]) -> Optional[TimeScaleUnit]:
    """Normalize a raw unit string to a canonical TimeScaleUnit."""
    if not unit_str or not str(unit_str).strip():
        return None
    cleaned = str(unit_str).strip().lower()
    for canonical_unit, pattern in _UNIT_PATTERNS.items():
        if pattern.match(cleaned):
            return canonical_unit
    return None


def extract_number_and_unit(val_str: str) -> Tuple[Optional[float], Optional[str]]:
    """Extract numeric value and attached unit string from a value string."""
    cleaned = val_str.strip()
    match = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]+)?$", cleaned)
    if match:
        num = float(match.group(1))
        unit = match.group(2)
        return num, unit
    return None, None


# =============================================================================
# Cell Value Parsers
# =============================================================================

def parse_duration_field(
    val: Any,
    unit_val: Any = None,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    field_name: str = "duration",
    entity_id: Optional[str] = None,
    has_column: Optional[bool] = None,
    na_policy: str = "unknown",
) -> RawExtractedAttribute[float]:
    """Parse a cell value into a duration RawExtractedAttribute."""
    validate_na_policy(na_policy)

    if val is None or (isinstance(val, str) and not val.strip()):
        if has_column is True:
            unit_present = unit_val is not None and str(unit_val).strip() != ""
            notes = "column_present_unit_only_missing_value" if unit_present else "column_present_blank"
            return RawExtractedAttribute[float].missing(raw_text="", location=location, notes=notes)
        if has_column is False:
            return RawExtractedAttribute[float].missing(location=None, notes="column_absent")
        return RawExtractedAttribute[float].missing()

    # Boolean is rejected as numeric duration (both bool type and 'true'/'false' strings)
    if isinstance(val, bool) or (isinstance(val, str) and val.strip().lower() in ("true", "false")):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Boolean value '{val}' rejected as numeric {field_name} for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=str(val),
                )
            )
        return RawExtractedAttribute[float].missing(raw_text=str(val), location=location, notes="invalid_rejected")

    val_str = str(val).strip()
    cleaned_lower = val_str.lower()

    # Documented explicit N/A / partial / unknown token rules (WP-B)
    if cleaned_lower in _EXPLICIT_NOT_APPLICABLE_PHRASES:
        return RawExtractedAttribute[float].missing(
            raw_text=val_str,
            location=location,
            notes="explicit_not_applicable",
        )
    if cleaned_lower in _EXPLICIT_NA_TOKENS:
        if na_policy == "not_applicable":
            return RawExtractedAttribute[float].missing(
                raw_text=val_str,
                location=location,
                notes="explicit_na_token_as_not_applicable",
            )
        return RawExtractedAttribute[float].unknown(
            raw_text=val_str,
            location=location,
            notes="explicit_na_token_as_unknown",
        )
    if cleaned_lower in _EXPLICIT_PARTIAL_TOKENS:
        return RawExtractedAttribute[float].missing(
            raw_text=val_str,
            location=location,
            notes="partial_value",
        )

    # Epistemic checks
    if cleaned_lower in _EXPLICIT_STRICT_UNKNOWN_TOKENS or is_explicit_unknown(val_str):
        return RawExtractedAttribute[float].unknown(
            raw_text=val_str,
            location=location,
            notes="explicit_unknown_token",
        )

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[float].ambiguous(
            candidates=candidates,
            raw_text=val_str,
            location=location,
            notes="ambiguous_candidates",
        )

    # Number and unit extraction
    num: Optional[float] = None
    unit_raw: Optional[str] = None

    if isinstance(val, (int, float)):
        num = float(val)
        if unit_val is not None and str(unit_val).strip():
            unit_raw = str(unit_val).strip()
    else:
        num, attached_unit = extract_number_and_unit(val_str)
        if attached_unit:
            unit_raw = attached_unit
        elif unit_val is not None and str(unit_val).strip():
            unit_raw = str(unit_val).strip()

    if num is None:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Cannot parse numeric {field_name} from '{val_str}' for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing(raw_text=val_str, location=location, notes="invalid_rejected")

    # Validate finite and non-negative
    if math.isnan(num) or math.isinf(num):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Non-finite {field_name} value '{num}' rejected for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing(raw_text=val_str, location=location, notes="invalid_rejected")

    if num < 0.0:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Negative {field_name} '{num}' rejected for entity '{entity_id}'. Durations must be non-negative.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing(raw_text=val_str, location=location, notes="invalid_rejected")

    # Validate unit
    unit_str: Optional[str] = None
    if unit_raw:
        canonical_unit = normalize_time_unit(unit_raw)
        if canonical_unit is not None:
            unit_str = canonical_unit.value
        else:
            if issues is not None:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.INVALID_UNIT,
                        message=f"Unrecognized time scale unit '{unit_raw}' for {field_name} on entity '{entity_id}'. Allowed: SECONDS, MINUTES, HOURS, DAYS.",
                        location=location,
                        entity_id=entity_id,
                        raw_snippet=unit_raw,
                    )
                )
            return RawExtractedAttribute[float].missing(raw_text=val_str, location=location, notes="invalid_rejected")

    return RawExtractedAttribute[float].provided(
        value=num,
        raw_text=val_str,
        unit=unit_str,
        confidence=1.0,
        location=location,
        notes="explicit_numeric",
    )


def parse_probability_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    field_name: str = "probability",
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[float]:
    """Parse a probability cell value [0.0, 1.0], rejecting booleans, percentages, and out-of-bound numbers."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return RawExtractedAttribute[float].missing()

    # Boolean is rejected as probability (both bool type and 'true'/'false' strings)
    if isinstance(val, bool) or (isinstance(val, str) and val.strip().lower() in ("true", "false")):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Boolean value '{val}' rejected as numeric {field_name} for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=str(val),
                )
            )
        return RawExtractedAttribute[float].missing()

    val_str = str(val).strip()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[float].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[float].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    num: Optional[float] = None
    try:
        if val_str.endswith("%"):
            num = float(val_str[:-1].strip()) / 100.0
        else:
            num = float(val_str)
    except (ValueError, TypeError):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Cannot parse numeric {field_name} from '{val_str}' for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing()

    if math.isnan(num) or math.isinf(num):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Non-finite {field_name} value '{num}' rejected for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing()

    if num < 0.0 or num > 1.0:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"{field_name} '{num}' out of bounds for entity '{entity_id}'. Must be in [0.0, 1.0].",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[float].missing()

    return RawExtractedAttribute[float].provided(
        value=num,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_classification_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[ClassificationCategory]:
    """Parse a value classification string into ClassificationCategory."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return RawExtractedAttribute[ClassificationCategory].missing()

    val_str = str(val).strip()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[ClassificationCategory].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[ClassificationCategory].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    norm = re.sub(r"[^A-Za-z]", "", val_str).upper()

    if norm in {"VA", "VALUEADDED", "VALUE"}:
        cat = ClassificationCategory.VA
    elif norm in {"NVA", "NONVALUEADDED", "WASTE"}:
        cat = ClassificationCategory.NVA
    elif norm in {"NNVA", "NECESSARYNONVALUEADDED", "BUSINESSVALUEADDED", "BVA", "SUPPORTING"}:
        cat = ClassificationCategory.NNVA
    elif norm in {"UNKNOWN", "UNSTATED"}:
        cat = ClassificationCategory.UNKNOWN
    else:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.UNKNOWN_ELEMENT_TYPE,
                    message=f"Unrecognized classification '{val_str}' for node '{entity_id}'. Allowed: VA, NVA, NNVA, UNKNOWN.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[ClassificationCategory].unknown(raw_text=val_str, location=location)

    return RawExtractedAttribute[ClassificationCategory].provided(
        value=cat,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_setup_allocation_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[SetupAllocationBasis]:
    """Parse a setup allocation basis string into SetupAllocationBasis."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return RawExtractedAttribute[SetupAllocationBasis].missing()

    val_str = str(val).strip()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[SetupAllocationBasis].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[SetupAllocationBasis].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    norm = re.sub(r"[^A-Za-z]", "", val_str).upper()

    if norm in {"PERBATCH", "BATCH", "LOT", "PERLOT"}:
        basis = SetupAllocationBasis.PER_BATCH
    elif norm in {"PERUNIT", "UNIT", "PIECE", "PERPIECE", "EACH"}:
        basis = SetupAllocationBasis.PER_UNIT
    elif norm in {"UNKNOWN", "UNSTATED", "NONE"}:
        basis = SetupAllocationBasis.UNKNOWN
    else:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.UNKNOWN_ELEMENT_TYPE,
                    message=f"Unrecognized setup allocation basis '{val_str}' for node '{entity_id}'. Allowed: PER_BATCH, PER_UNIT, UNKNOWN.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[SetupAllocationBasis].unknown(raw_text=val_str, location=location)

    return RawExtractedAttribute[SetupAllocationBasis].provided(
        value=basis,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_node_type_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[NodeType]:
    """Parse node type string into canonical NodeType."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return RawExtractedAttribute[NodeType].missing()

    val_str = str(val).strip()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[NodeType].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[NodeType].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    norm = re.sub(r"[^A-Za-z0-9]", "", val_str).upper()

    mapping = {
        "OPERATION": NodeType.OPERATION,
        "OP": NodeType.OPERATION,
        "TASK": NodeType.OPERATION,
        "ACTIVITY": NodeType.OPERATION,
        "STARTEVENT": NodeType.START_EVENT,
        "START": NodeType.START_EVENT,
        "ENDEVENT": NodeType.END_EVENT,
        "END": NodeType.END_EVENT,
        "TERMINAL": NodeType.END_EVENT,
        "DECISIONGATEWAYXOR": NodeType.DECISION_GATEWAY_XOR,
        "XOR": NodeType.DECISION_GATEWAY_XOR,
        "DECISION": NodeType.DECISION_GATEWAY_XOR,
        "GATEWAY": NodeType.DECISION_GATEWAY_XOR,
        "INCLUSIVEGATEWAYOR": NodeType.INCLUSIVE_GATEWAY_OR,
        "OR": NodeType.INCLUSIVE_GATEWAY_OR,
        "PARALLELFORKAND": NodeType.PARALLEL_FORK_AND,
        "ANDFORK": NodeType.PARALLEL_FORK_AND,
        "FORK": NodeType.PARALLEL_FORK_AND,
        "PARALLELJOINAND": NodeType.PARALLEL_JOIN_AND,
        "ANDJOIN": NodeType.PARALLEL_JOIN_AND,
        "JOIN": NodeType.PARALLEL_JOIN_AND,
        "QUALITYINSPECTION": NodeType.QUALITY_INSPECTION,
        "INSPECTION": NodeType.QUALITY_INSPECTION,
        "QUALITY": NodeType.QUALITY_INSPECTION,
        "BUFFERSTORAGE": NodeType.BUFFER_STORAGE,
        "BUFFER": NodeType.BUFFER_STORAGE,
        "STORAGE": NodeType.BUFFER_STORAGE,
        "TRANSPORT": NodeType.TRANSPORT,
        "MOVE": NodeType.TRANSPORT,
        "SUBPROCESS": NodeType.SUBPROCESS,
    }

    node_type = mapping.get(norm)
    if node_type is None:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.UNKNOWN_ELEMENT_TYPE,
                    message=f"Unrecognized node type '{val_str}' for node '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[NodeType].missing()

    return RawExtractedAttribute[NodeType].provided(
        value=node_type,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_integer_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    field_name: str = "integer",
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[int]:
    """Parse an integer cell value."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return RawExtractedAttribute[int].missing()

    if isinstance(val, bool) or (isinstance(val, str) and val.strip().lower() in ("true", "false")):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Boolean value '{val}' rejected as numeric {field_name} for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=str(val),
                )
            )
        return RawExtractedAttribute[int].missing()

    val_str = str(val).strip()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[int].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[int].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    try:
        num = int(float(val_str))
    except (ValueError, TypeError):
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.INVALID_NUMERIC,
                    message=f"Cannot parse integer {field_name} from '{val_str}' for entity '{entity_id}'.",
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[int].missing()

    return RawExtractedAttribute[int].provided(
        value=num,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_string_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    field_name: str = "string",
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[str]:
    """Parse a textual cell value preserving epistemic status."""
    if val is None:
        return RawExtractedAttribute[str].missing()

    val_str = str(val).strip()
    if not val_str:
        return RawExtractedAttribute[str].missing()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[str].unknown(raw_text=val_str, location=location)

    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        return RawExtractedAttribute[str].ambiguous(candidates=candidates, raw_text=val_str, location=location)

    return RawExtractedAttribute[str].provided(
        value=val_str,
        raw_text=val_str,
        confidence=1.0,
        location=location,
    )


def parse_boolean_field(
    val: Any,
    location: Optional[SourceLocation] = None,
    issues: Optional[List[IngestionIssue]] = None,
    field_name: str = "is_feedback_loop",
    entity_id: Optional[str] = None,
) -> RawExtractedAttribute[bool]:
    """Parse boolean cell values into RawExtractedAttribute[bool].

    Preserves epistemic distinctions:
    - Explicit true / yes / 1 / 1.0 -> PROVIDED(True)
    - Explicit false / no / 0 / 0.0 -> PROVIDED(False)
    - Blank or absent cell -> MISSING
    - Explicit unknown strings ('unknown', '?', 'n/a', 'none') -> UNKNOWN
    - Multiple conflicting candidates (e.g. 'true | false', 'yes or no') -> AMBIGUOUS
    - Non-empty unrecognized values (e.g. 'maybe') -> emits ERROR diagnostic and returns MISSING with raw_text
    """
    if val is None:
        return RawExtractedAttribute[bool].missing()

    if isinstance(val, bool):
        return RawExtractedAttribute[bool].provided(
            value=val,
            raw_text=str(val).lower(),
            confidence=1.0,
            location=location,
        )

    val_str = str(val).strip()
    if not val_str:
        return RawExtractedAttribute[bool].missing()

    if is_explicit_unknown(val_str):
        return RawExtractedAttribute[bool].unknown(raw_text=val_str, location=location)

    # Check for ambiguity patterns (e.g. 'true | false', 'yes / no', '1 or 0')
    is_ambig, candidates = check_ambiguous_value(val_str)
    if is_ambig:
        if issues is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"Ambiguous boolean value '{val_str}' for {field_name} on '{entity_id or 'unknown'}'. "
                        f"Candidates: [{', '.join(repr(c) for c in candidates)}]."
                    ),
                    location=location,
                    entity_id=entity_id,
                    raw_snippet=val_str,
                )
            )
        return RawExtractedAttribute[bool].ambiguous(
            candidates=candidates,
            raw_text=val_str,
            location=location,
        )

    cleaned = val_str.lower()
    if cleaned in {"true", "1", "1.0", "yes", "y", "t"}:
        return RawExtractedAttribute[bool].provided(
            value=True,
            raw_text=val_str,
            confidence=1.0,
            location=location,
        )
    if cleaned in {"false", "0", "0.0", "no", "n", "f"}:
        return RawExtractedAttribute[bool].provided(
            value=False,
            raw_text=val_str,
            confidence=1.0,
            location=location,
        )

    # Non-empty unrecognized value (e.g. 'maybe') -> explicit blocking error
    if issues is not None:
        issues.append(
            IngestionIssue(
                severity=IngestionSeverity.ERROR,
                code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                message=(
                    f"Invalid boolean value '{val_str}' for {field_name} on '{entity_id or 'unknown'}'. "
                    "Expected true/false, yes/no, or 1/0."
                ),
                location=location,
                entity_id=entity_id,
                raw_snippet=val_str,
            )
        )
    return RawExtractedAttribute[bool](
        presence=AttributePresence.MISSING,
        raw_value=val_str,
        location=location,
    )


def parse_relation_identifiers(val: Any) -> List[str]:
    """Parse a string containing one or multiple node identifiers separated by commas, semicolons, or pipes."""
    if val is None:
        return []
    val_str = str(val).strip()
    if not val_str or is_explicit_unknown(val_str):
        return []
    parts = re.split(r"[,;|\n]+", val_str)
    return [p.strip() for p in parts if p.strip()]


def resolve_edge_buffer_attribute(
    val_edge_bt: Any,
    val_node_bt: Any,
    unit_edge_bt: Any,
    unit_node_bt: Any,
    has_edge_bt_col: bool,
    has_node_bt_col: bool,
    has_edge_unit_col: bool,
    has_node_unit_col: bool,
    loc_edge_bt: Optional[SourceLocation],
    loc_node_bt: Optional[SourceLocation],
    loc_edge_unit: Optional[SourceLocation],
    loc_node_unit: Optional[SourceLocation],
    issues: List[IngestionIssue],
    row_idx: int,
    entity_id: Optional[str] = None,
    na_policy: str = "unknown",
) -> RawExtractedAttribute:
    """Resolve edge buffer time and unit safely with alias support and dual-column conflict detection.

    In edge-table context:
    - Resolves 'edge_buffer_time' and 'buffer_time' aliases.
    - Resolves 'edge_buffer_time_unit' and 'buffer_time_unit' aliases.
    - Emits controlled AMBIGUOUS_VALUE error if both aliases exist with conflicting non-empty values.
    - Preserves column presence, blank-cell location, and documented N/A / partial / unknown evidence.
    """
    validate_na_policy(na_policy)

    def _is_non_empty(v: Any) -> bool:
        return v is not None and str(v).strip() != ""

    edge_str = str(val_edge_bt).strip() if _is_non_empty(val_edge_bt) else None
    node_str = str(val_node_bt).strip() if _is_non_empty(val_node_bt) else None

    # Check for value conflict when both columns are present in the table
    if has_edge_bt_col and has_node_bt_col and edge_str is not None and node_str is not None:
        conflict = False
        if edge_str != node_str:
            try:
                f1 = float(edge_str)
                f2 = float(node_str)
                if math.isnan(f1) or math.isnan(f2) or not math.isclose(f1, f2, rel_tol=1e-9, abs_tol=1e-9):
                    conflict = True
            except ValueError:
                conflict = True
        if conflict:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"Conflicting buffer time values in edge table row {row_idx}: "
                        f"edge_buffer_time='{edge_str}' vs buffer_time='{node_str}'."
                    ),
                    location=loc_edge_bt or loc_node_bt,
                    entity_id=entity_id,
                )
            )
            return RawExtractedAttribute.ambiguous(
                candidates=[edge_str, node_str],
                raw_text=f"{edge_str} vs {node_str}",
                location=loc_edge_bt or loc_node_bt,
                notes="dual_column_conflict",
            )

    edge_u_str = str(unit_edge_bt).strip() if _is_non_empty(unit_edge_bt) else None
    node_u_str = str(unit_node_bt).strip() if _is_non_empty(unit_node_bt) else None

    # Check for unit conflict when both unit columns are present in the table
    if has_edge_unit_col and has_node_unit_col and edge_u_str is not None and node_u_str is not None:
        if edge_u_str.lower() != node_u_str.lower():
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"Conflicting buffer time unit values in edge table row {row_idx}: "
                        f"edge_buffer_time_unit='{edge_u_str}' vs buffer_time_unit='{node_u_str}'."
                    ),
                    location=loc_edge_unit or loc_node_unit,
                    entity_id=entity_id,
                )
            )
            return RawExtractedAttribute.ambiguous(
                candidates=[edge_u_str, node_u_str],
                raw_text=f"{edge_u_str} vs {node_u_str}",
                location=loc_edge_unit or loc_node_unit,
                notes="dual_column_unit_conflict",
            )

    # Resolve value and unit without conflict
    if edge_str is not None:
        final_val = val_edge_bt
        final_loc = loc_edge_bt
    elif node_str is not None:
        final_val = val_node_bt
        final_loc = loc_node_bt
    else:
        final_val = None
        final_loc = loc_edge_bt if has_edge_bt_col else (loc_node_bt if has_node_bt_col else None)

    final_unit = unit_edge_bt if edge_u_str is not None else (unit_node_bt if node_u_str is not None else None)

    return parse_duration_field(
        final_val,
        unit_val=final_unit,
        location=final_loc,
        issues=issues,
        field_name="buffer_time",
        entity_id=entity_id,
        has_column=(has_edge_bt_col or has_node_bt_col),
        na_policy=na_policy,
    )


def build_edge_buffer_evidence_metadata(
    buffer_attr: RawExtractedAttribute[float],
    has_buffer_column: bool,
    original_header: Optional[str],
    na_policy: str = "unknown",
) -> Dict[str, Any]:
    """Build normalized metadata preserving tabular buffer source evidence for Bridge mapping."""
    meta: Dict[str, Any] = {
        "has_buffer_column": has_buffer_column,
        "buffer_original_header": original_header,
        "buffer_na_policy": na_policy,
        "buffer_evidence_type": buffer_attr.notes or buffer_attr.presence.value.lower(),
    }
    if buffer_attr.notes == "partial_value":
        meta["buffer_time_partial"] = True
    elif buffer_attr.notes in ("explicit_not_applicable", "explicit_na_token_as_not_applicable"):
        meta["buffer_time_explicit_not_applicable"] = True
    elif buffer_attr.presence == AttributePresence.UNKNOWN:
        meta["buffer_time_unknown"] = True
    elif buffer_attr.presence == AttributePresence.AMBIGUOUS:
        meta["is_buffer_time_ambiguous"] = True
        if buffer_attr.ambiguity_candidates:
            meta["buffer_time_candidates"] = list(buffer_attr.ambiguity_candidates)
    return meta
