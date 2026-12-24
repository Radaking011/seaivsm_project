-- =============================================================================
-- SE-AI-VSM: Test Database Setup & Role Authorization
-- File: sql/setup_test_db.sql
-- Checkpoint: Checkpoint 1 (Test Isolation)
-- =============================================================================

-- Step 1: Cluster-level role creation for test execution (idempotent)
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'seaivsm_test_app_user') THEN
        CREATE ROLE seaivsm_test_app_user WITH LOGIN PASSWORD 'SeaivsmTestAppPassword_2026_Secure!';
    END IF;
END $$;

ALTER ROLE seaivsm_test_app_user WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

-- Step 2: Database recreation (Executed while connected to maintenance DB 'postgres')
-- DROP DATABASE IF EXISTS seaivsm_test WITH (FORCE);
-- CREATE DATABASE seaivsm_test;

-- Step 3: Grants applied strictly inside seaivsm_test
-- (Execute the following inside seaivsm_test after schema and migration scripts have run)
GRANT CONNECT ON DATABASE seaivsm_test TO seaivsm_test_app_user;
GRANT USAGE ON SCHEMA public TO seaivsm_test_app_user;

-- Master reference tables (strictly read/seed: SELECT, INSERT only; no UPDATE, no DELETE, no TRUNCATE)
GRANT SELECT, INSERT ON departments, product_families, machines, operators, activities, activity_value_mappings TO seaivsm_test_app_user;
REVOKE UPDATE, DELETE, TRUNCATE ON activities FROM seaivsm_test_app_user;

-- Transactional tables
GRANT SELECT, INSERT ON production_orders TO seaivsm_test_app_user;
GRANT SELECT, INSERT, UPDATE ON production_events TO seaivsm_test_app_user;
REVOKE DELETE, TRUNCATE ON production_events FROM seaivsm_test_app_user;

-- Classification tables
GRANT SELECT, INSERT, UPDATE ON event_classifications TO seaivsm_test_app_user;
REVOKE DELETE, TRUNCATE ON event_classifications FROM seaivsm_test_app_user;

-- Audit history ledger (strictly append-only)
GRANT SELECT, INSERT ON classification_history TO seaivsm_test_app_user;
REVOKE UPDATE, DELETE, TRUNCATE ON classification_history FROM seaivsm_test_app_user;

-- Views and sequences
GRANT SELECT ON v_vsm_event_log TO seaivsm_test_app_user;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seaivsm_test_app_user;
