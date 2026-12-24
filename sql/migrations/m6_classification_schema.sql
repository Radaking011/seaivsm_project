-- =============================================================================
-- Milestone 6 Migration: Value Classification Schema & Audit History
-- File: sql/migrations/m6_classification_schema.sql
-- =============================================================================
-- Creates the persistent current-state event_classifications table,
-- the append-only classification_history audit ledger, protective triggers,
-- role permissions, and updates v_vsm_event_log view preserving all 17 original columns.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. Current-State Table: event_classifications
-- -----------------------------------------------------------------------------
-- Holds exactly one active classification per production event.
CREATE TABLE IF NOT EXISTS event_classifications (
    classification_pk BIGSERIAL PRIMARY KEY,
    event_pk BIGINT NOT NULL UNIQUE REFERENCES production_events(event_pk) ON DELETE CASCADE,
    batch_run_id UUID NOT NULL,
    rule_version VARCHAR(30) NOT NULL,
    value_classification VARCHAR(10) NOT NULL CHECK (value_classification IN ('VA', 'NVA', 'NNVA', 'UNKNOWN')),
    rule_id VARCHAR(50) NOT NULL,
    rationale TEXT NOT NULL,
    evidence_category VARCHAR(30) NOT NULL CHECK (evidence_category IN (
        'VERIFIED_CUSTOMER_SPEC',
        'APPROVED_ROUTING',
        'QUALITY_SYSTEM_MANDATE',
        'PROCESS_OWNER_CONFIRMED',
        'GENERAL_LEAN_HEURISTIC',
        'UNVERIFIED'
    )),
    execution_status VARCHAR(20) NOT NULL DEFAULT 'EVALUATED' CHECK (execution_status IN ('EVALUATED', 'FALLTHROUGH', 'SKIPPED')),
    review_status VARCHAR(20) NOT NULL DEFAULT 'automated' CHECK (review_status IN ('automated', 'pending_review', 'verified', 'disputed')),
    classified_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    classified_by VARCHAR(50) NOT NULL DEFAULT 'system_rules_v1'
);

-- Performance Index on value_classification for analytical queries
-- (Note: Redundant index on event_pk omitted; UNIQUE constraint creates an index)
CREATE INDEX IF NOT EXISTS idx_ec_val_class ON event_classifications (value_classification);

-- -----------------------------------------------------------------------------
-- 2. Audit Ledger: classification_history
-- -----------------------------------------------------------------------------
-- Append-only historical transition ledger.
-- Deliberately omits ON DELETE CASCADE on event_pk to preserve history even if
-- transactional event records are archived or purged.
CREATE TABLE IF NOT EXISTS classification_history (
    history_pk BIGSERIAL PRIMARY KEY,
    batch_run_id UUID NOT NULL,
    rule_version VARCHAR(30) NOT NULL,
    event_pk BIGINT,               -- Retained audit reference; NO CASCADE DELETION
    source_record_id VARCHAR(100), -- Preserves lineage if transactional records are purged
    case_id VARCHAR(50) NOT NULL,
    change_reason VARCHAR(50) NOT NULL CHECK (change_reason IN (
        'INITIAL_CLASSIFICATION',
        'RULE_UPDATE',
        'RULE_VERSION_UPDATE',
        'EVIDENCE_UPDATE',
        'MANUAL_OVERRIDE',
        'CORRECTION'
    )),
    
    -- Transition State: Previous Values (NULL for first-time classification)
    previous_value_classification VARCHAR(10) CHECK (previous_value_classification IS NULL OR previous_value_classification IN ('VA', 'NVA', 'NNVA', 'UNKNOWN')),
    previous_rule_id VARCHAR(50),
    previous_evidence_category VARCHAR(30) CHECK (previous_evidence_category IS NULL OR previous_evidence_category IN (
        'VERIFIED_CUSTOMER_SPEC',
        'APPROVED_ROUTING',
        'QUALITY_SYSTEM_MANDATE',
        'PROCESS_OWNER_CONFIRMED',
        'GENERAL_LEAN_HEURISTIC',
        'UNVERIFIED'
    )),
    previous_execution_status VARCHAR(20) CHECK (previous_execution_status IS NULL OR previous_execution_status IN ('EVALUATED', 'FALLTHROUGH', 'SKIPPED')),
    previous_review_status VARCHAR(20) CHECK (previous_review_status IS NULL OR previous_review_status IN ('automated', 'pending_review', 'verified', 'disputed')),
    previous_rationale TEXT,

    -- Transition State: New Values
    new_value_classification VARCHAR(10) NOT NULL CHECK (new_value_classification IN ('VA', 'NVA', 'NNVA', 'UNKNOWN')),
    new_rule_id VARCHAR(50) NOT NULL,
    new_evidence_category VARCHAR(30) NOT NULL CHECK (new_evidence_category IN (
        'VERIFIED_CUSTOMER_SPEC',
        'APPROVED_ROUTING',
        'QUALITY_SYSTEM_MANDATE',
        'PROCESS_OWNER_CONFIRMED',
        'GENERAL_LEAN_HEURISTIC',
        'UNVERIFIED'
    )),
    new_execution_status VARCHAR(20) NOT NULL CHECK (new_execution_status IN ('EVALUATED', 'FALLTHROUGH', 'SKIPPED')),
    new_review_status VARCHAR(20) NOT NULL CHECK (new_review_status IN ('automated', 'pending_review', 'verified', 'disputed')),
    new_rationale TEXT NOT NULL,

    -- Audit Metadata
    transition_timestamp TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    transition_actor VARCHAR(50) NOT NULL
);

-- Indices for audit, timeline analysis, and event lifecycle queries
CREATE INDEX IF NOT EXISTS idx_ch_event_pk ON classification_history (event_pk);
CREATE INDEX IF NOT EXISTS idx_ch_batch_run ON classification_history (batch_run_id);
CREATE INDEX IF NOT EXISTS idx_ch_case_id ON classification_history (case_id);

-- Enforce transition consistency between change_reason and previous-state nullability
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_history_transition_consistency'
    ) THEN
        ALTER TABLE classification_history
            ADD CONSTRAINT chk_history_transition_consistency CHECK (
                (
                    change_reason = 'INITIAL_CLASSIFICATION'
                    AND previous_value_classification IS NULL
                    AND previous_rule_id IS NULL
                    AND previous_evidence_category IS NULL
                    AND previous_execution_status IS NULL
                    AND previous_review_status IS NULL
                    AND previous_rationale IS NULL
                )
                OR
                (
                    change_reason IN ('RULE_UPDATE', 'RULE_VERSION_UPDATE', 'EVIDENCE_UPDATE', 'MANUAL_OVERRIDE', 'CORRECTION')
                    AND previous_value_classification IS NOT NULL
                    AND previous_rule_id IS NOT NULL
                    AND previous_evidence_category IS NOT NULL
                    AND previous_execution_status IS NOT NULL
                    AND previous_review_status IS NOT NULL
                    AND previous_rationale IS NOT NULL
                )
            );
    END IF;
END $$;

-- -----------------------------------------------------------------------------
-- 3. Append-Only Protective Triggers on classification_history
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fn_prevent_history_modification()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'classification_history is an append-only audit ledger and cannot be modified, deleted, or truncated. Attempted operation: %', TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;

-- Row-level trigger: prevents UPDATE and DELETE on rows
DROP TRIGGER IF EXISTS trg_protect_classification_history_row ON classification_history;
CREATE TRIGGER trg_protect_classification_history_row
BEFORE UPDATE OR DELETE ON classification_history
FOR EACH ROW
EXECUTE FUNCTION fn_prevent_history_modification();

-- Statement-level trigger: prevents TRUNCATE on table
DROP TRIGGER IF EXISTS trg_protect_classification_history_stmt ON classification_history;
CREATE TRIGGER trg_protect_classification_history_stmt
BEFORE TRUNCATE ON classification_history
FOR EACH STATEMENT
EXECUTE FUNCTION fn_prevent_history_modification();

-- -----------------------------------------------------------------------------
-- 4. Role Permissions & Privilege Separation
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'seaivsm_app_user') THEN
        CREATE ROLE seaivsm_app_user;
    END IF;
END $$;

-- Revoke all permissions on classification_history from PUBLIC
REVOKE ALL ON TABLE classification_history FROM PUBLIC;
-- Application role: SELECT, INSERT only (NO UPDATE, DELETE, TRUNCATE)
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE classification_history FROM seaivsm_app_user;
GRANT SELECT, INSERT ON TABLE classification_history TO seaivsm_app_user;
GRANT USAGE, SELECT ON SEQUENCE classification_history_history_pk_seq TO seaivsm_app_user;

-- Application role on event_classifications: SELECT, INSERT, UPDATE only (NO DELETE, TRUNCATE)
REVOKE ALL ON TABLE event_classifications FROM PUBLIC;
REVOKE DELETE, TRUNCATE ON TABLE event_classifications FROM seaivsm_app_user;
GRANT SELECT, INSERT, UPDATE ON TABLE event_classifications TO seaivsm_app_user;
GRANT USAGE, SELECT ON SEQUENCE event_classifications_classification_pk_seq TO seaivsm_app_user;

-- -----------------------------------------------------------------------------
-- 5. Updated Analytical View: v_vsm_event_log
-- -----------------------------------------------------------------------------
-- Reads persisted classifications from event_classifications table.
-- Preserves exactly the original 17 column names, order, and data types.
-- Appends audit metadata columns strictly after the first 17 columns.
CREATE OR REPLACE VIEW v_vsm_event_log AS
SELECT
    pe.event_pk,
    pe.source_record_id,
    pe.case_id,
    pe.event_id,
    a.activity_name AS activity,
    d.department_id AS department,
    po.product_family_id AS product_family,
    pe.machine_id,
    pe.operator_id,
    pe.start_time,
    pe.end_time,
    pe.duration_minutes,
    pe.event_status,
    pe.is_rework,
    COALESCE(ec.value_classification, 'UNKNOWN') AS value_classification,
    pe.data_origin,
    pe.created_at,
    -- Appended audit fields (non-breaking extension, columns 18-23)
    ec.rule_id,
    ec.evidence_category,
    ec.execution_status,
    ec.review_status,
    ec.batch_run_id,
    ec.rule_version
FROM production_events pe
JOIN production_orders po ON pe.case_id = po.case_id
JOIN activities a ON pe.activity_id = a.activity_id
JOIN departments d ON a.department_id = d.department_id
LEFT JOIN event_classifications ec ON pe.event_pk = ec.event_pk;
