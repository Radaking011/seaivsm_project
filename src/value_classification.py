"""Value Classification Engine for SE-AI-VSM.

Implements research-correct Lean manufacturing value stream classification into
Value-Added (VA), Non-Value-Added (NVA), Necessary Non-Value-Added (NNVA), and
Guarded UNKNOWN.

Python is the single classification execution authority. Enforces deterministic
rule evaluation, evidence-based verification, strict rework validation, state
transition auditing, deduplication, row-level locking, and transactional safety.
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, OperationalError

logger = logging.getLogger(__name__)

# Rule versioning
DEFAULT_RULE_VERSION: str = "v1.0.0-rules"

# Allowed vocabulary matching PostgreSQL CHECK constraints
VALID_VALUE_CLASSIFICATIONS: Set[str] = {"VA", "NVA", "NNVA", "UNKNOWN"}
VALID_EVIDENCE_CATEGORIES: Set[str] = {
    "VERIFIED_CUSTOMER_SPEC",
    "APPROVED_ROUTING",
    "QUALITY_SYSTEM_MANDATE",
    "PROCESS_OWNER_CONFIRMED",
    "GENERAL_LEAN_HEURISTIC",
    "UNVERIFIED",
}
VALID_EXECUTION_STATUSES: Set[str] = {"EVALUATED", "FALLTHROUGH", "SKIPPED"}
VALID_REVIEW_STATUSES: Set[str] = {"automated", "pending_review", "verified", "disputed"}
VALID_CHANGE_REASONS: Set[str] = {
    "INITIAL_CLASSIFICATION",
    "RULE_UPDATE",
    "RULE_VERSION_UPDATE",
    "EVIDENCE_UPDATE",
    "MANUAL_OVERRIDE",
    "CORRECTION",
}


@dataclass(frozen=True)
class ClassificationResult:
    """Immutable result of a single event evaluation."""

    value_classification: str
    rule_id: str
    rationale: str
    evidence_category: str
    execution_status: str
    review_status: str

    def __post_init__(self) -> None:
        if self.value_classification not in VALID_VALUE_CLASSIFICATIONS:
            raise ValueError(f"Invalid value_classification: {self.value_classification}")
        if self.evidence_category not in VALID_EVIDENCE_CATEGORIES:
            raise ValueError(f"Invalid evidence_category: {self.evidence_category}")
        if self.execution_status not in VALID_EXECUTION_STATUSES:
            raise ValueError(f"Invalid execution_status: {self.execution_status}")
        if self.review_status not in VALID_REVIEW_STATUSES:
            raise ValueError(f"Invalid review_status: {self.review_status}")


class ValueClassificationEngine:
    """Deterministic, evidence-grounded Value Classification Engine."""

    def __init__(self, rule_version: str = DEFAULT_RULE_VERSION) -> None:
        self.rule_version = rule_version

    def evaluate_event(
        self,
        event: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> ClassificationResult:
        """Evaluate a single manufacturing event under Lean classification rules.

        Evaluates:
        1. Event integrity and data validity.
        2. Corrective rework validation.
        3. Multi-pass routing operations and adjustments.
        4. Transformation, customer value, and first-time-right execution (3 VA conditions).
        5. Operational necessity (SMED setup, quality gates, protective packaging).
        6. Default UNKNOWN fallback when supporting evidence is unverified.

        Args:
            event: Event attributes dictionary (activity, is_rework, start_time, end_time, duration_minutes, etc.).
            context: Optional contextual evidence dictionary (e.g. customer_spec_verified,
                rework_validated, routing_multipass, edge_honing_specified).

        Returns:
            ClassificationResult containing the evaluated classification and audit metadata.
        """
        ctx = context or {}

        # ---------------------------------------------------------------------
        # 1. Event Data Integrity Check
        # ---------------------------------------------------------------------
        review_status = str(ctx.get("review_status", "automated"))
        if review_status not in VALID_REVIEW_STATUSES:
            review_status = "automated"

        st = event.get("start_time")
        et = event.get("end_time")
        dur = event.get("duration_minutes")

        if pd.isna(st) or pd.isna(et) or pd.isna(dur) or (dur is not None and float(dur) < 0):
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-DATA-DEFECT",
                rationale="Event rejected from value classification due to missing or invalid timestamps/duration.",
                evidence_category="UNVERIFIED",
                execution_status="SKIPPED",
                review_status=review_status,
            )

        activity = str(event.get("activity", "")).strip()
        is_rework_raw = bool(event.get("is_rework", False))

        # ---------------------------------------------------------------------
        # 2. Corrective Rework Validation
        # ---------------------------------------------------------------------
        if is_rework_raw:
            # Policy: Only classify as NVA if the rework flag semantics are validated as corrective salvage.
            # In raw synthetic production data without non-conformance records, semantics remain unverified -> UNKNOWN.
            if ctx.get("rework_validated") is True or ctx.get("rework_type") == "corrective_salvage":
                return ClassificationResult(
                    value_classification="NVA",
                    rule_id="RULE-NVA-CONFIRMED-REWORK",
                    rationale="Confirmed corrective rework executed to salvage non-conforming part (Muda of Defects).",
                    evidence_category="QUALITY_SYSTEM_MANDATE",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-UNVALIDATED-REWORK",
                rationale="Event is marked with is_rework=True, but corrective rework semantics are unvalidated in production telemetry.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        # ---------------------------------------------------------------------
        # 3. Repeated Operations & Routing Sequences
        # ---------------------------------------------------------------------
        if ctx.get("is_repeated_operation") is True:
            if ctx.get("routing_multipass") is True:
                # Planned multi-pass operation (e.g. roughing pass then finish pass)
                if ctx.get("customer_spec_verified") is True:
                    return ClassificationResult(
                        value_classification="VA",
                        rule_id="RULE-ROUTING-MULTIPASS",
                        rationale="Planned multi-pass machining operation authorized in production routing.",
                        evidence_category="APPROVED_ROUTING",
                        execution_status="EVALUATED",
                        review_status=review_status,
                    )
            elif ctx.get("authorized_adjustment") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-ENG-ADJUST",
                    rationale="Authorized engineering adjustment/tool wear offset during machining.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            elif ctx.get("unplanned_repeat") is True:
                return ClassificationResult(
                    value_classification="NVA",
                    rule_id="RULE-NVA-UNPLANNED-REPEAT",
                    rationale="Unplanned repeated cut not authorized in routing (Muda of Overprocessing).",
                    evidence_category="PROCESS_OWNER_CONFIRMED",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            else:
                return ClassificationResult(
                    value_classification="UNKNOWN",
                    rule_id="RULE-UNKNOWN-REPETITION",
                    rationale="Repeated activity detected but process intent and routing authorization are unverified.",
                    evidence_category="UNVERIFIED",
                    execution_status="FALLTHROUGH",
                    review_status=review_status,
                )

        # ---------------------------------------------------------------------
        # 4. Activity-Specific Evidence & Transformation Evaluation
        # ---------------------------------------------------------------------
        if activity == "CNC Machining":
            # VA requires: Physical Transformation + Customer Value / Spec + First-Time-Right
            if ctx.get("customer_spec_verified") is True:
                return ClassificationResult(
                    value_classification="VA",
                    rule_id="RULE-VA-VERIFIED-TRANSFORM",
                    rationale="Primary CNC machining directly transforming cutting tool geometry to customer specification.",
                    evidence_category="VERIFIED_CUSTOMER_SPEC",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            # Without customer drawing and buyoff, first-pass machining remains UNKNOWN in production
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-MACHINING-SPEC",
                rationale="First-pass CNC machining performed, but customer drawing specifications and buyoff records are absent.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "Deburring":
            if ctx.get("edge_honing_specified") is True:
                return ClassificationResult(
                    value_classification="VA",
                    rule_id="RULE-VA-EDGE-HONING",
                    rationale="Controlled micro-edge honing/radius preparation explicitly specified on customer engineering drawing.",
                    evidence_category="VERIFIED_CUSTOMER_SPEC",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            elif ctx.get("standard_burr_removal") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-STANDARD-DEBURR",
                    rationale="Secondary edge burr removal required to meet part handling and safety standards.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-DEBURRING-SPEC",
                rationale="Deburring performed, but drawing edge preparation specification is unverified in dataset.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "CNC Setup":
            if ctx.get("setup_verified") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-APPROVED-SETUP",
                    rationale="Machine workholding clamping, tool presetting, and offset calibration under approved setup sheet.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-SETUP-DOC",
                rationale="CNC setup executed, but standard setup sheet or changeover documentation is absent.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity in ["Quality Inspection", "Defect Sorting"]:
            if activity == "Defect Sorting" or ctx.get("sorting_containment") is True:
                return ClassificationResult(
                    value_classification="NVA",
                    rule_id="RULE-NVA-DEFECT-SORTING",
                    rationale="Unapproved chronic 100% defect sorting resulting from unstable machining process (Muda of Defects).",
                    evidence_category="QUALITY_SYSTEM_MANDATE",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            elif ctx.get("post_rework_verified") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-REWORK-VERIFY",
                    rationale="Mandatory quality re-inspection following rework authorized under certified quality compliance procedure.",
                    evidence_category="QUALITY_SYSTEM_MANDATE",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            elif ctx.get("standard_quality_gate") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-QUALITY-GATE",
                    rationale="Planned first-pass dimensional inspection gate under quality management sampling protocol.",
                    evidence_category="QUALITY_SYSTEM_MANDATE",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-QUALITY-GATE",
                rationale="Inspection executed, but sampling plan and quality gate authorization records are absent.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "Packing":
            if ctx.get("custom_retail_paid") is True:
                return ClassificationResult(
                    value_classification="VA",
                    rule_id="RULE-VA-CUSTOM-PACK",
                    rationale="Custom retail packaging explicitly ordered and paid as a separate customer deliverable.",
                    evidence_category="VERIFIED_CUSTOMER_SPEC",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            elif ctx.get("protective_packaging") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-PROTECTIVE-PACK",
                    rationale="Protective packaging (anti-corrosion VCI dip, sleeve) necessary to preserve cutting edge integrity during logistics.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-PACKING-SPEC",
                rationale="Packing executed, but packaging standard or customer custom packaging agreement is unverified.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "Order Released":
            if ctx.get("admin_release_verified") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-ORDER-RELEASE",
                    rationale="Standard administrative production order release and routing activation.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-ORDER-RELEASE",
                rationale="Order released, but administrative routing authorization procedure is unverified.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "Material Issue":
            if ctx.get("store_issue_verified") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-MATERIAL-ISSUE",
                    rationale="Raw bar stock material kitting and custody issue to manufacturing cell.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-MATERIAL-ISSUE",
                rationale="Material issued, but store withdrawal and heat lot tracking records are unverified.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        elif activity == "Dispatch":
            if ctx.get("dispatch_verified") is True:
                return ClassificationResult(
                    value_classification="NNVA",
                    rule_id="RULE-NNVA-DISPATCH-HANDOVER",
                    rationale="Finished goods staging and shipping document transfer to logistics carrier.",
                    evidence_category="APPROVED_ROUTING",
                    execution_status="EVALUATED",
                    review_status=review_status,
                )
            return ClassificationResult(
                value_classification="UNKNOWN",
                rule_id="RULE-UNKNOWN-DISPATCH-DOC",
                rationale="Dispatch executed, but carrier bill of lading and logistics transfer documentation are absent.",
                evidence_category="UNVERIFIED",
                execution_status="FALLTHROUGH",
                review_status=review_status,
            )

        # ---------------------------------------------------------------------
        # 5. Default Fallthrough
        # ---------------------------------------------------------------------
        return ClassificationResult(
            value_classification="UNKNOWN",
            rule_id="RULE-UNKNOWN-FALLTHROUGH",
            rationale=f"Activity '{activity}' has no specific rule match or verified supporting evidence.",
            evidence_category="UNVERIFIED",
            execution_status="FALLTHROUGH",
            review_status=review_status,
        )

    def classify_events(
        self,
        events_df: pd.DataFrame,
        context_map: Optional[Dict[Any, Dict[str, Any]]] = None,
        batch_run_id: Optional[uuid.UUID] = None,
        rule_version: Optional[str] = None,
    ) -> pd.DataFrame:
        """Classify a DataFrame of events in-memory without database side effects.

        Does not modify the input DataFrame.

        Args:
            events_df: Input DataFrame containing event log data.
            context_map: Optional mapping from event identifier/index to context dict.
            batch_run_id: Optional UUID identifying this execution batch.
            rule_version: Optional rule version string.

        Returns:
            pd.DataFrame: A new DataFrame enriched with classification columns:
                ['value_classification', 'rule_id', 'rationale', 'evidence_category',
                 'execution_status', 'review_status', 'batch_run_id', 'rule_version'].
        """
        run_id = batch_run_id or uuid.uuid4()
        version = rule_version or self.rule_version
        ctx_map = context_map or {}

        result_df = events_df.copy()
        classifications: List[str] = []
        rule_ids: List[str] = []
        rationales: List[str] = []
        evidence_categories: List[str] = []
        execution_statuses: List[str] = []
        review_statuses: List[str] = []

        for idx, event_dict in zip(result_df.index, result_df.to_dict("records")):
            ctx = {**event_dict, **ctx_map.get(event_dict.get("event_pk", idx), {})}
            res = self.evaluate_event(event_dict, context=ctx)
            classifications.append(res.value_classification)
            rule_ids.append(res.rule_id)
            rationales.append(res.rationale)
            evidence_categories.append(res.evidence_category)
            execution_statuses.append(res.execution_status)
            review_statuses.append(res.review_status)

        result_df["value_classification"] = classifications
        result_df["rule_id"] = rule_ids
        result_df["rationale"] = rationales
        result_df["evidence_category"] = evidence_categories
        result_df["execution_status"] = execution_statuses
        result_df["review_status"] = review_statuses
        result_df["batch_run_id"] = str(run_id)
        result_df["rule_version"] = version

        return result_df

    def classify_and_persist(
        self,
        engine: Engine,
        case_ids: Optional[List[str]] = None,
        context_map: Optional[Dict[int, Dict[str, Any]]] = None,
        batch_run_id: Optional[uuid.UUID] = None,
        rule_version: Optional[str] = None,
        actor: str = "system_rules_v1",
        max_retries: int = 3,
        lock_timeout_seconds: float = 5.0,
    ) -> Dict[str, Any]:
        """Classify events and persist current state and history transitions transactionally.

        Guarantees:
        - Acquires deterministic row-level locks (SELECT ... FOR UPDATE ORDER BY event_pk ASC).
        - Reads current state under lock inside the active transaction.
        - Records history transition only when state genuinely changes or rule_version increments.
        - Deduplicates unchanged re-runs (zero history rows written).
        - Executes all writes atomically in a single transaction.
        - Retries bounded transient errors (lock timeout, deadlock) with backoff + jitter.
        - Preserves existing valid classifications on failure (full rollback).

        Args:
            engine: Connected SQLAlchemy Engine.
            case_ids: Optional list of case_ids to limit scope. If None, targets all unclassified or active events.
            context_map: Optional mapping from event_pk to context dict.
            batch_run_id: Optional UUID for this batch.
            rule_version: Rule version string. Defaults to engine rule_version.
            actor: Identity string of the classifying entity.
            max_retries: Maximum attempts for transient lock/concurrency errors.
            lock_timeout_seconds: Lock acquisition timeout in seconds.

        Returns:
            Dict[str, Any] summarizing batch execution metrics.
        """
        run_id = batch_run_id or uuid.uuid4()
        ver = rule_version or self.rule_version
        ctx_map = context_map or {}

        for attempt in range(1, max_retries + 1):
            try:
                with engine.connect() as conn:
                    with conn.begin():
                        # Set statement-level lock timeout
                        conn.execute(text(f"SET LOCAL lock_timeout = '{int(lock_timeout_seconds * 1000)}ms'"))

                        # 1. Deterministic Row-Level Lock Acquisition
                        # Lock target events ordered strictly by event_pk ASC to prevent deadlocks
                        if case_ids:
                            lock_sql = text("""
                                SELECT
                                    pe.event_pk,
                                    pe.source_record_id,
                                    pe.case_id,
                                    pe.event_id,
                                    a.activity_name AS activity,
                                    pe.is_rework,
                                    pe.start_time,
                                    pe.end_time,
                                    pe.duration_minutes,
                                    pe.event_status
                                FROM production_events pe
                                JOIN activities a ON pe.activity_id = a.activity_id
                                WHERE pe.case_id = ANY(:case_ids)
                                ORDER BY pe.event_pk ASC
                                FOR UPDATE OF pe;
                            """)
                            events_rows = conn.execute(lock_sql, {"case_ids": case_ids}).fetchall()
                        else:
                            lock_sql = text("""
                                SELECT
                                    pe.event_pk,
                                    pe.source_record_id,
                                    pe.case_id,
                                    pe.event_id,
                                    a.activity_name AS activity,
                                    pe.is_rework,
                                    pe.start_time,
                                    pe.end_time,
                                    pe.duration_minutes,
                                    pe.event_status
                                FROM production_events pe
                                JOIN activities a ON pe.activity_id = a.activity_id
                                ORDER BY pe.event_pk ASC
                                FOR UPDATE OF pe;
                            """)
                            events_rows = conn.execute(lock_sql).fetchall()

                        if not events_rows:
                            return {
                                "batch_run_id": str(run_id),
                                "rule_version": ver,
                                "events_processed": 0,
                                "initial_classifications": 0,
                                "rule_updates": 0,
                                "version_updates": 0,
                                "unchanged_events": 0,
                                "history_transitions_created": 0,
                            }

                        locked_pks = [row.event_pk for row in events_rows]

                        # 2. Read Active Current State under lock
                        active_sql = text("""
                            SELECT
                                event_pk,
                                value_classification,
                                rule_id,
                                rationale,
                                evidence_category,
                                execution_status,
                                review_status,
                                rule_version,
                                batch_run_id
                            FROM event_classifications
                            WHERE event_pk = ANY(:pks);
                        """)
                        active_rows = conn.execute(active_sql, {"pks": locked_pks}).fetchall()
                        active_map: Dict[int, Any] = {r.event_pk: r for r in active_rows}

                        # 3. Transition Evaluation & Deduplication
                        history_inserts: List[Dict[str, Any]] = []
                        current_upserts: List[Dict[str, Any]] = []

                        initial_count = 0
                        rule_update_count = 0
                        version_update_count = 0
                        unchanged_count = 0

                        for ev in events_rows:
                            ev_dict = {
                                "event_pk": ev.event_pk,
                                "source_record_id": ev.source_record_id,
                                "case_id": ev.case_id,
                                "event_id": ev.event_id,
                                "activity": ev.activity,
                                "is_rework": ev.is_rework,
                                "start_time": ev.start_time,
                                "end_time": ev.end_time,
                                "duration_minutes": ev.duration_minutes,
                                "event_status": ev.event_status,
                            }
                            ctx = ctx_map.get(ev.event_pk, {})
                            eval_res = self.evaluate_event(ev_dict, context=ctx)

                            prev = active_map.get(ev.event_pk)

                            if prev is None:
                                # First-time classification
                                initial_count += 1
                                history_inserts.append({
                                    "batch_run_id": run_id,
                                    "rule_version": ver,
                                    "event_pk": ev.event_pk,
                                    "source_record_id": ev.source_record_id,
                                    "case_id": ev.case_id,
                                    "change_reason": "INITIAL_CLASSIFICATION",
                                    "previous_value_classification": None,
                                    "previous_rule_id": None,
                                    "previous_evidence_category": None,
                                    "previous_execution_status": None,
                                    "previous_review_status": None,
                                    "previous_rationale": None,
                                    "new_value_classification": eval_res.value_classification,
                                    "new_rule_id": eval_res.rule_id,
                                    "new_evidence_category": eval_res.evidence_category,
                                    "new_execution_status": eval_res.execution_status,
                                    "new_review_status": eval_res.review_status,
                                    "new_rationale": eval_res.rationale,
                                    "transition_actor": actor,
                                })
                                current_upserts.append({
                                    "event_pk": ev.event_pk,
                                    "batch_run_id": run_id,
                                    "rule_version": ver,
                                    "value_classification": eval_res.value_classification,
                                    "rule_id": eval_res.rule_id,
                                    "rationale": eval_res.rationale,
                                    "evidence_category": eval_res.evidence_category,
                                    "execution_status": eval_res.execution_status,
                                    "review_status": eval_res.review_status,
                                    "classified_by": actor,
                                })
                            else:
                                # Previous active state exists
                                is_same_version = (prev.rule_version == ver)
                                is_same_state = (
                                    prev.value_classification == eval_res.value_classification
                                    and prev.rule_id == eval_res.rule_id
                                    and prev.evidence_category == eval_res.evidence_category
                                    and prev.execution_status == eval_res.execution_status
                                    and prev.review_status == eval_res.review_status
                                    and prev.rationale == eval_res.rationale
                                )

                                if is_same_version and is_same_state:
                                    # Deduplication: Unchanged re-run under same version -> No history, no update!
                                    unchanged_count += 1
                                    continue

                                if not is_same_version:
                                    change_reason = "RULE_VERSION_UPDATE"
                                    version_update_count += 1
                                elif prev.review_status != eval_res.review_status:
                                    change_reason = "MANUAL_OVERRIDE"
                                    rule_update_count += 1
                                elif prev.evidence_category != eval_res.evidence_category:
                                    change_reason = "EVIDENCE_UPDATE"
                                    rule_update_count += 1
                                else:
                                    change_reason = "RULE_UPDATE"
                                    rule_update_count += 1

                                history_inserts.append({
                                    "batch_run_id": run_id,
                                    "rule_version": ver,
                                    "event_pk": ev.event_pk,
                                    "source_record_id": ev.source_record_id,
                                    "case_id": ev.case_id,
                                    "change_reason": change_reason,
                                    "previous_value_classification": prev.value_classification,
                                    "previous_rule_id": prev.rule_id,
                                    "previous_evidence_category": prev.evidence_category,
                                    "previous_execution_status": prev.execution_status,
                                    "previous_review_status": prev.review_status,
                                    "previous_rationale": prev.rationale,
                                    "new_value_classification": eval_res.value_classification,
                                    "new_rule_id": eval_res.rule_id,
                                    "new_evidence_category": eval_res.evidence_category,
                                    "new_execution_status": eval_res.execution_status,
                                    "new_review_status": eval_res.review_status,
                                    "new_rationale": eval_res.rationale,
                                    "transition_actor": actor,
                                })
                                current_upserts.append({
                                    "event_pk": ev.event_pk,
                                    "batch_run_id": run_id,
                                    "rule_version": ver,
                                    "value_classification": eval_res.value_classification,
                                    "rule_id": eval_res.rule_id,
                                    "rationale": eval_res.rationale,
                                    "evidence_category": eval_res.evidence_category,
                                    "execution_status": eval_res.execution_status,
                                    "review_status": eval_res.review_status,
                                    "classified_by": actor,
                                })

                        # 4. Atomic Database Writes
                        if history_inserts:
                            insert_hist_sql = text("""
                                INSERT INTO classification_history (
                                    batch_run_id,
                                    rule_version,
                                    event_pk,
                                    source_record_id,
                                    case_id,
                                    change_reason,
                                    previous_value_classification,
                                    previous_rule_id,
                                    previous_evidence_category,
                                    previous_execution_status,
                                    previous_review_status,
                                    previous_rationale,
                                    new_value_classification,
                                    new_rule_id,
                                    new_evidence_category,
                                    new_execution_status,
                                    new_review_status,
                                    new_rationale,
                                    transition_actor
                                ) VALUES (
                                    :batch_run_id,
                                    :rule_version,
                                    :event_pk,
                                    :source_record_id,
                                    :case_id,
                                    :change_reason,
                                    :previous_value_classification,
                                    :previous_rule_id,
                                    :previous_evidence_category,
                                    :previous_execution_status,
                                    :previous_review_status,
                                    :previous_rationale,
                                    :new_value_classification,
                                    :new_rule_id,
                                    :new_evidence_category,
                                    :new_execution_status,
                                    :new_review_status,
                                    :new_rationale,
                                    :transition_actor
                                );
                            """)
                            conn.execute(insert_hist_sql, history_inserts)

                        if current_upserts:
                            upsert_curr_sql = text("""
                                INSERT INTO event_classifications (
                                    event_pk,
                                    batch_run_id,
                                    rule_version,
                                    value_classification,
                                    rule_id,
                                    rationale,
                                    evidence_category,
                                    execution_status,
                                    review_status,
                                    classified_by
                                ) VALUES (
                                    :event_pk,
                                    :batch_run_id,
                                    :rule_version,
                                    :value_classification,
                                    :rule_id,
                                    :rationale,
                                    :evidence_category,
                                    :execution_status,
                                    :review_status,
                                    :classified_by
                                )
                                ON CONFLICT (event_pk) DO UPDATE SET
                                    batch_run_id = EXCLUDED.batch_run_id,
                                    rule_version = EXCLUDED.rule_version,
                                    value_classification = EXCLUDED.value_classification,
                                    rule_id = EXCLUDED.rule_id,
                                    rationale = EXCLUDED.rationale,
                                    evidence_category = EXCLUDED.evidence_category,
                                    execution_status = EXCLUDED.execution_status,
                                    review_status = EXCLUDED.review_status,
                                    classified_at = CURRENT_TIMESTAMP,
                                    classified_by = EXCLUDED.classified_by;
                            """)
                            conn.execute(upsert_curr_sql, current_upserts)

                        # Transaction commits automatically on exiting conn.begin()
                        return {
                            "batch_run_id": str(run_id),
                            "rule_version": ver,
                            "events_processed": len(events_rows),
                            "initial_classifications": initial_count,
                            "rule_updates": rule_update_count,
                            "version_updates": version_update_count,
                            "unchanged_events": unchanged_count,
                            "history_transitions_created": len(history_inserts),
                        }

            except (OperationalError, DBAPIError) as exc:
                # Check for transient PostgreSQL error codes: 55P03 (lock_not_available), 40P01 (deadlock), 40001 (serialization)
                orig_pgcode = getattr(getattr(exc, "orig", None), "pgcode", None) or getattr(exc, "pgcode", None)
                is_transient = orig_pgcode in ("55P03", "40P01", "40001") or "could not obtain lock" in str(exc).lower()

                if is_transient and attempt < max_retries:
                    delay = 0.1 * (2 ** attempt) + random.uniform(0.01, 0.05)
                    logger.warning(
                        "Transient error %s on attempt %d/%d; retrying in %.2fs: %s",
                        orig_pgcode or "OperationalError",
                        attempt,
                        max_retries,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                    continue

                # Permanent error or max retries exceeded
                logger.error("Permanent error or retries exhausted on attempt %d/%d: %s", attempt, max_retries, exc)
                raise
