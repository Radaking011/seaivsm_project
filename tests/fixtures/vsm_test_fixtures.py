"""Isolated hypothetical test fixtures for Value Stream Mapping classification rules.

These fixtures simulate evidence-backed manufacturing scenarios for unit testing.
THEY ARE NEVER INSERTED INTO THE PRODUCTION DATABASE.
"""

from typing import Any, Dict, Tuple
import pandas as pd


def get_va_machining_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Verified customer-valued transformation completed first-time-right."""
    event = {
        "event_pk": 9001,
        "case_id": "ORD-TEST-001",
        "event_id": 4,
        "activity": "CNC Machining",
        "start_time": pd.Timestamp("2026-02-01 08:00:00"),
        "end_time": pd.Timestamp("2026-02-01 09:30:00"),
        "duration_minutes": 90.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "customer_spec_verified": True,
        "dimensional_buyoff": True,
    }
    return event, context


def get_nnva_setup_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Machine tool setup verified under approved work instruction."""
    event = {
        "event_pk": 9002,
        "case_id": "ORD-TEST-001",
        "event_id": 3,
        "activity": "CNC Setup",
        "start_time": pd.Timestamp("2026-02-01 07:20:00"),
        "end_time": pd.Timestamp("2026-02-01 07:55:00"),
        "duration_minutes": 35.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "setup_verified": True,
    }
    return event, context


def get_nnva_quality_inspection_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Planned first-pass quality inspection gate under sampling protocol."""
    event = {
        "event_pk": 9003,
        "case_id": "ORD-TEST-001",
        "event_id": 6,
        "activity": "Quality Inspection",
        "start_time": pd.Timestamp("2026-02-01 10:00:00"),
        "end_time": pd.Timestamp("2026-02-01 10:25:00"),
        "duration_minutes": 25.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "standard_quality_gate": True,
    }
    return event, context


def get_nnva_post_rework_verification_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Mandatory re-inspection following rework authorized under quality compliance procedure."""
    event = {
        "event_pk": 9004,
        "case_id": "ORD-TEST-002",
        "event_id": 6,
        "activity": "Quality Inspection",
        "start_time": pd.Timestamp("2026-02-01 11:00:00"),
        "end_time": pd.Timestamp("2026-02-01 11:20:00"),
        "duration_minutes": 20.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "post_rework_verified": True,
    }
    return event, context


def get_nnva_protective_packing_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Protective packaging under approved standard packaging procedure."""
    event = {
        "event_pk": 9005,
        "case_id": "ORD-TEST-001",
        "event_id": 7,
        "activity": "Packing",
        "start_time": pd.Timestamp("2026-02-01 10:30:00"),
        "end_time": pd.Timestamp("2026-02-01 10:45:00"),
        "duration_minutes": 15.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "protective_packaging": True,
    }
    return event, context


def get_nva_confirmed_rework_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Confirmed corrective rework executed to salvage non-conforming part."""
    event = {
        "event_pk": 9006,
        "case_id": "ORD-TEST-002",
        "event_id": 5,
        "activity": "CNC Machining",
        "start_time": pd.Timestamp("2026-02-01 10:00:00"),
        "end_time": pd.Timestamp("2026-02-01 10:45:00"),
        "duration_minutes": 45.0,
        "is_rework": True,
        "event_status": "completed",
    }
    context = {
        "rework_validated": True,
        "rework_type": "corrective_salvage",
    }
    return event, context


def get_nva_unauthorized_repeat_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Unauthorized repeated processing not documented in routing."""
    event = {
        "event_pk": 9007,
        "case_id": "ORD-TEST-003",
        "event_id": 5,
        "activity": "CNC Machining",
        "start_time": pd.Timestamp("2026-02-01 10:00:00"),
        "end_time": pd.Timestamp("2026-02-01 10:30:00"),
        "duration_minutes": 30.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "is_repeated_operation": True,
        "unplanned_repeat": True,
    }
    return event, context


def get_nva_unauthorized_defect_sorting_fixture() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fixture: Unapproved chronic defect sorting resulting from unstable machining process."""
    event = {
        "event_pk": 9008,
        "case_id": "ORD-TEST-004",
        "event_id": 7,
        "activity": "Quality Inspection",
        "start_time": pd.Timestamp("2026-02-01 12:00:00"),
        "end_time": pd.Timestamp("2026-02-01 13:00:00"),
        "duration_minutes": 60.0,
        "is_rework": False,
        "event_status": "completed",
    }
    context = {
        "sorting_containment": True,
    }
    return event, context


def get_unverified_raw_dataset_fixtures() -> Dict[str, Dict[str, Any]]:
    """Fixtures representing raw synthetic dataset events where supporting evidence is absent."""
    return {
        "machining_first_pass": {
            "event_pk": 9101,
            "case_id": "ORD-RAW-001",
            "event_id": 4,
            "activity": "CNC Machining",
            "start_time": pd.Timestamp("2026-02-01 08:00:00"),
            "end_time": pd.Timestamp("2026-02-01 09:35:00"),
            "duration_minutes": 95.0,
            "is_rework": False,
            "event_status": "completed",
        },
        "machining_unvalidated_rework": {
            "event_pk": 9102,
            "case_id": "ORD-RAW-002",
            "event_id": 4,
            "activity": "CNC Machining",
            "start_time": pd.Timestamp("2026-02-01 08:00:00"),
            "end_time": pd.Timestamp("2026-02-01 10:24:00"),
            "duration_minutes": 144.0,
            "is_rework": True,
            "event_status": "completed",
        },
        "deburring_unverified": {
            "event_pk": 9103,
            "case_id": "ORD-RAW-001",
            "event_id": 5,
            "activity": "Deburring",
            "start_time": pd.Timestamp("2026-02-01 09:50:00"),
            "end_time": pd.Timestamp("2026-02-01 10:12:00"),
            "duration_minutes": 22.0,
            "is_rework": False,
            "event_status": "completed",
        },
        "setup_unverified": {
            "event_pk": 9104,
            "case_id": "ORD-RAW-001",
            "event_id": 3,
            "activity": "CNC Setup",
            "start_time": pd.Timestamp("2026-02-01 07:15:00"),
            "end_time": pd.Timestamp("2026-02-01 07:50:00"),
            "duration_minutes": 35.0,
            "is_rework": False,
            "event_status": "completed",
        },
    }
