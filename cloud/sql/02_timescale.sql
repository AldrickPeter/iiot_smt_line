-- Turn the time-series tables into TimescaleDB hypertables when the extension
-- is available. On plain PostgreSQL (CI, local tests) this does nothing, and
-- every view works the same either way.
DO $$
DECLARE
    t text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
        RAISE NOTICE 'timescaledb not available: keeping plain tables';
        RETURN;
    END IF;
    BEGIN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
    EXCEPTION WHEN others THEN
        RAISE NOTICE 'timescaledb could not be loaded (%): keeping plain tables', SQLERRM;
        RETURN;
    END;
    FOREACH t IN ARRAY ARRAY['state_events', 'intervals', 'station_counts', 'boards', 'buffer_snapshots'] LOOP
        PERFORM create_hypertable(t::regclass, 'ts', chunk_time_interval => INTERVAL '1 day',
                                  if_not_exists => TRUE, migrate_data => TRUE);
    END LOOP;
END
$$;
