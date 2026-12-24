-- =============================================================================
-- SE-AI-VSM Database Schema (PostgreSQL 18+)
-- File: sql/schema.sql
-- Milestone: Day 2 - Persistent Relational Foundation
-- =============================================================================

-- =============================================================================
-- TIMEZONE POLICY & GUIDELINES:
-- -----------------------------------------------------------------------------
-- 1. Storage Standard:
--    All event and audit timestamps use TIMESTAMPTZ (timestamp with time zone).
--    PostgreSQL internally stores all TIMESTAMPTZ values as UTC (microsecond precision).
-- 2. Ingestion Policy:
--    Incoming timestamps without timezone metadata (e.g. naive CSV timestamps)
--    must be localized to the manufacturing facility's operational timezone 
--    (e.g., 'Asia/Kolkata' or plant-specific offset) prior to database insertion,
--    or supplied as explicit ISO 8601 strings with timezone offsets.
-- 3. Query & Presentation Policy:
--    Calculations (lead time, cycle time, waiting duration) are computed using
--    UTC arithmetic to prevent daylight saving / transition anomalies.
--    Client applications format timestamps to local plant time as needed
--    via SQL: `start_time AT TIME ZONE 'Asia/Kolkata'`.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Trigger Function: Automatic updated_at Maintenance
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fn_update_updated_at_timestamp()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- -----------------------------------------------------------------------------
-- Table 1: Organizational Master (Departments)
-- -----------------------------------------------------------------------------
-- Stores factory departments / cost centers (ADMIN, CNC, QUALITY, etc.).
-- Department represents an organizational unit, NOT a Lean value stream classification.
CREATE TABLE IF NOT EXISTS departments (
    department_id VARCHAR(30) PRIMARY KEY,
    department_name VARCHAR(100) NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -----------------------------------------------------------------------------
-- Table 2: Product Master (Product Families)
-- -----------------------------------------------------------------------------
-- Stores manufactured product families.
-- product_family_id serves as the primary key identifier.
-- product_family_name stores the unique human-readable business name.
CREATE TABLE IF NOT EXISTS product_families (
    product_family_id VARCHAR(50) PRIMARY KEY,
    product_family_name VARCHAR(100) NOT NULL UNIQUE,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -----------------------------------------------------------------------------
-- Table 3: Resource Master (Machines / Work Centers)
-- -----------------------------------------------------------------------------
-- Tracks manufacturing machinery (e.g., CNC-01 to CNC-04).
-- Non-machining departments or manual steps do not require a machine reference.
CREATE TABLE IF NOT EXISTS machines (
    machine_id VARCHAR(50) PRIMARY KEY,
    machine_name VARCHAR(100) NOT NULL,
    department_id VARCHAR(30) REFERENCES departments(department_id) ON UPDATE CASCADE ON DELETE SET NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -----------------------------------------------------------------------------
-- Table 4: Resource Master (Operators)
-- -----------------------------------------------------------------------------
-- Tracks production personnel (e.g., OP-01 to OP-12).
CREATE TABLE IF NOT EXISTS operators (
    operator_id VARCHAR(50) PRIMARY KEY,
    operator_name VARCHAR(100) NOT NULL,
    department_id VARCHAR(30) REFERENCES departments(department_id) ON UPDATE CASCADE ON DELETE SET NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -----------------------------------------------------------------------------
-- Table 5: Process Master (Activities)
-- -----------------------------------------------------------------------------
-- Standard manufacturing activities.
-- Activity names are unique within each department, allowing identical names
-- (e.g., 'Setup', 'Inspection', 'Cleaning') across different departments.
-- Value classification is NOT hardcoded here to allow contextual rules.
CREATE TABLE IF NOT EXISTS activities (
    activity_id SERIAL PRIMARY KEY,
    activity_name VARCHAR(100) NOT NULL,
    department_id VARCHAR(30) NOT NULL REFERENCES departments(department_id) ON UPDATE CASCADE ON DELETE RESTRICT,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_dept_activity UNIQUE (department_id, activity_name)
);

-- -----------------------------------------------------------------------------
-- Table 6: Value Stream Mapping (Activity Value Classifications)
-- -----------------------------------------------------------------------------
-- Decouples Lean value stream classification (VA, NVA, NNVA, UNKNOWN) from 
-- physical departments and fixed activity names.
-- A NULL product_family_id indicates the plant-wide default classification.
-- Specific product_family_id rows allow targeted classification overrides.
-- Uniqueness is enforced via two partial unique indexes (defined below).
CREATE TABLE IF NOT EXISTS activity_value_mappings (
    mapping_id SERIAL PRIMARY KEY,
    activity_id INT NOT NULL REFERENCES activities(activity_id) ON UPDATE CASCADE ON DELETE CASCADE,
    product_family_id VARCHAR(50) REFERENCES product_families(product_family_id) ON UPDATE CASCADE ON DELETE CASCADE,
    value_classification VARCHAR(10) NOT NULL CHECK (value_classification IN ('VA', 'NVA', 'NNVA', 'UNKNOWN')),
    rationale TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Trigger: Automatically update updated_at on modification
DROP TRIGGER IF EXISTS trg_avm_updated_at ON activity_value_mappings;
CREATE TRIGGER trg_avm_updated_at
BEFORE UPDATE ON activity_value_mappings
FOR EACH ROW
EXECUTE FUNCTION fn_update_updated_at_timestamp();

-- -----------------------------------------------------------------------------
-- Table 7: Case Header (Production Orders)
-- -----------------------------------------------------------------------------
-- Represents each production order instance (e.g., ORD-00001).
CREATE TABLE IF NOT EXISTS production_orders (
    case_id VARCHAR(50) PRIMARY KEY,
    product_family_id VARCHAR(50) NOT NULL REFERENCES product_families(product_family_id) ON UPDATE CASCADE ON DELETE RESTRICT,
    order_status VARCHAR(30) NOT NULL DEFAULT 'completed' CHECK (order_status IN ('pending', 'in_progress', 'completed', 'cancelled', 'on_hold')),
    planned_start_time TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -----------------------------------------------------------------------------
-- Table 8: Transactional Event Log (Production Events)
-- -----------------------------------------------------------------------------
-- Core log for process mining and VSM metric extraction.
-- Uses surrogate BIGSERIAL event_pk.
-- Preserves case-level sequence via event_id and provides source_record_id for lineage.
-- machine_id and operator_id are nullable for unassigned or manual/system tasks.
-- History protection: case_id uses ON DELETE RESTRICT to prevent accidental order deletion.
-- Unfinished events: end_time and duration_minutes are nullable; completed events require both.
CREATE TABLE IF NOT EXISTS production_events (
    event_pk BIGSERIAL PRIMARY KEY,
    source_record_id VARCHAR(100),
    case_id VARCHAR(50) NOT NULL REFERENCES production_orders(case_id) ON UPDATE CASCADE ON DELETE RESTRICT,
    event_id INT NOT NULL,
    activity_id INT NOT NULL REFERENCES activities(activity_id) ON UPDATE CASCADE ON DELETE RESTRICT,
    machine_id VARCHAR(50) REFERENCES machines(machine_id) ON UPDATE CASCADE ON DELETE SET NULL,
    operator_id VARCHAR(50) REFERENCES operators(operator_id) ON UPDATE CASCADE ON DELETE SET NULL,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ,
    duration_minutes NUMERIC(12,3),
    event_status VARCHAR(30) NOT NULL DEFAULT 'completed' CHECK (event_status IN ('pending', 'in_progress', 'completed', 'failed', 'cancelled')),
    is_rework BOOLEAN NOT NULL DEFAULT FALSE,
    data_origin VARCHAR(50) NOT NULL DEFAULT 'synthetic',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_case_event_seq UNIQUE (case_id, event_id),
    CONSTRAINT chk_positive_duration CHECK (duration_minutes IS NULL OR duration_minutes >= 0),
    CONSTRAINT chk_start_before_end CHECK (end_time IS NULL OR end_time >= start_time),
    CONSTRAINT chk_completed_event_timing CHECK (
        event_status != 'completed' OR (end_time IS NOT NULL AND duration_minutes IS NOT NULL)
    )
);

-- -----------------------------------------------------------------------------
-- Partial Unique Indexes: Activity Value Mappings
-- -----------------------------------------------------------------------------
-- 1. Enforces exactly ONE plant-wide default classification per activity:
CREATE UNIQUE INDEX IF NOT EXISTS uq_avm_activity_default 
ON activity_value_mappings (activity_id) 
WHERE product_family_id IS NULL;

-- 2. Enforces exactly ONE override classification per activity and product family:
CREATE UNIQUE INDEX IF NOT EXISTS uq_avm_activity_product_override 
ON activity_value_mappings (activity_id, product_family_id) 
WHERE product_family_id IS NOT NULL;

-- -----------------------------------------------------------------------------
-- Foreign Key & Performance Indexes
-- -----------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_machines_department_id ON machines (department_id);
CREATE INDEX IF NOT EXISTS idx_operators_department_id ON operators (department_id);
CREATE INDEX IF NOT EXISTS idx_activities_department_id ON activities (department_id);
CREATE INDEX IF NOT EXISTS idx_avm_activity_id ON activity_value_mappings (activity_id);
CREATE INDEX IF NOT EXISTS idx_avm_product_family_id ON activity_value_mappings (product_family_id);
CREATE INDEX IF NOT EXISTS idx_orders_product_family_id ON production_orders (product_family_id);
CREATE INDEX IF NOT EXISTS idx_events_case_id ON production_events (case_id);
CREATE INDEX IF NOT EXISTS idx_events_activity_id ON production_events (activity_id);
CREATE INDEX IF NOT EXISTS idx_events_machine_id ON production_events (machine_id);
CREATE INDEX IF NOT EXISTS idx_events_operator_id ON production_events (operator_id);
CREATE INDEX IF NOT EXISTS idx_events_start_time ON production_events (start_time);
CREATE INDEX IF NOT EXISTS idx_events_source_record_id ON production_events (source_record_id);

-- -----------------------------------------------------------------------------
-- Dynamic VSM Event Log View (Analytical & Process Mining Ready)
-- -----------------------------------------------------------------------------
-- Dynamically resolves value_classification without hardcoding:
-- 1. If is_rework is TRUE, Lean classifies it strictly as 'NVA'.
-- 2. Otherwise checks for product-family-specific classification override.
-- 3. Falls back to default activity-level classification.
-- 4. Defaults to 'UNKNOWN' if no mapping exists.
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
    CASE
        WHEN pe.is_rework = TRUE THEN 'NVA'
        WHEN avm_override.value_classification IS NOT NULL THEN avm_override.value_classification
        WHEN avm_default.value_classification IS NOT NULL THEN avm_default.value_classification
        ELSE 'UNKNOWN'
    END AS value_classification,
    pe.data_origin,
    pe.created_at
FROM production_events pe
JOIN production_orders po ON pe.case_id = po.case_id
JOIN activities a ON pe.activity_id = a.activity_id
JOIN departments d ON a.department_id = d.department_id
LEFT JOIN activity_value_mappings avm_override
    ON a.activity_id = avm_override.activity_id
    AND po.product_family_id = avm_override.product_family_id
LEFT JOIN activity_value_mappings avm_default
    ON a.activity_id = avm_default.activity_id
    AND avm_default.product_family_id IS NULL;
