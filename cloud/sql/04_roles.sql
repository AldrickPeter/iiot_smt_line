-- Database roles. Passwords are not set here: the deployment sets them
-- (cloud/docker/initdb.sh uses the DASHBOARD_RO_PASSWORD and INGEST_PASSWORD
-- environment variables).
--
--   dashboard_ro  Ignition (L5): SELECT on the I4 views only, never the tables.
--   ingest        the MQTT ingest service: writes the raw and master tables.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dashboard_ro') THEN
        CREATE ROLE dashboard_ro LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ingest') THEN
        CREATE ROLE ingest LOGIN;
    END IF;
END
$$;

-- The schema the L4 objects live in (public, or a test schema via search_path).
DO $$
BEGIN
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO dashboard_ro, ingest', current_schema());
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM dashboard_ro', current_schema());
END
$$;
GRANT SELECT ON
    v_station_status, v_buffer_levels, v_station_oee, v_line_oee, v_downtime_pareto,
    v_state_timeline, v_quality, v_reject_blame, v_output_vs_target, v_edge_health
TO dashboard_ro;

GRANT SELECT, INSERT, UPDATE ON
    runs, state_events, intervals, station_counts, boards, buffer_snapshots,
    edge_status, rejected_messages, ideal_cycle, targets, run_clock
TO ingest;
GRANT SELECT ON shifts TO ingest;
GRANT USAGE ON SEQUENCE rejected_messages_id_seq TO ingest;
