-- Small presentation fixture. Run once in a disposable PostgreSQL database.
BEGIN;
CREATE SCHEMA ignition_demo;
SET LOCAL search_path TO ignition_demo;

CREATE VIEW v_station_status (run_id, line, station, state, reason_code, category, since_ts, product) AS
SELECT run_id, line, station, state, reason_code, category, since_ts, 'CTRL-BOARD-A'::text
FROM (VALUES
    ('20261022T0600Z-s1-base', 'line1', 'printer', 'BLOCKED', NULL, 'external', TIMESTAMPTZ '2026-10-22 15:42:00+00'),
    ('20261022T0600Z-s1-base', 'line1', 'spi', 'BLOCKED', NULL, 'external', TIMESTAMPTZ '2026-10-22 15:40:47+00'),
    ('20261022T0600Z-s1-base', 'line1', 'pnp', 'STARVED_MATERIAL', 'FEEDER_EMPTY', 'own_loss', TIMESTAMPTZ '2026-10-22 15:39:30+00'),
    ('20261022T0600Z-s1-base', 'line1', 'reflow', 'RUNNING', NULL, 'productive', TIMESTAMPTZ '2026-10-22 15:32:00+00'),
    ('20261022T0600Z-s1-base', 'line1', 'aoi', 'STARVED', NULL, 'external', TIMESTAMPTZ '2026-10-22 15:42:00+00'),
    ('20261022T0600Z-s1-base', 'line1', 'ict', 'RUNNING', NULL, 'productive', TIMESTAMPTZ '2026-10-22 15:41:40+00'),
    ('20261022T0600Z-s1-base', 'line2', 'pnp', 'RUNNING', NULL, 'productive', TIMESTAMPTZ '2026-10-22 07:41:28+00'),
    ('20261021T0600Z-s2-base', 'line1', 'pnp', 'RUNNING', NULL, 'productive', TIMESTAMPTZ '2026-10-21 06:35:00+00')
) AS sample(run_id, line, station, state, reason_code, category, since_ts);

CREATE VIEW v_buffer_levels (run_id, line, ts, buffer, level, capacity) AS
SELECT p.run_id, p.line, snapshot.ts, snapshot.buffer, snapshot.level, 5
FROM (VALUES
    (TIMESTAMPTZ '2026-10-22 15:41:55+00', 'buf_spi_pnp', 4),
    (TIMESTAMPTZ '2026-10-22 15:42:00+00', 'buf_printer_spi', 5),
    (TIMESTAMPTZ '2026-10-22 15:42:00+00', 'buf_spi_pnp', 5),
    (TIMESTAMPTZ '2026-10-22 15:42:00+00', 'buf_pnp_reflow', 1),
    (TIMESTAMPTZ '2026-10-22 15:42:00+00', 'buf_reflow_aoi', 0),
    (TIMESTAMPTZ '2026-10-22 15:42:00+00', 'buf_aoi_ict', 1)
) AS snapshot(ts, buffer, level)
CROSS JOIN (SELECT run_id, line FROM v_station_status WHERE station = 'pnp' AND state = 'STARVED_MATERIAL') AS p;

CREATE VIEW v_station_oee
    (run_id, line, station, shift, shift_start, planned_s, running_s, starved_s, blocked_s,
     own_loss_s, boards, ideal_work_s, availability, performance, quality, oee) AS
SELECT '20261022T0600Z-s1-base'::text, 'line1'::text, 'pnp'::text, 'B'::text,
       TIMESTAMPTZ '2026-10-22 14:00:00+00', 6120, 4800, 240, 120,
       960, 118, 4484, 0.8333, 0.9342, 0.9576, 0.7455;

CREATE VIEW v_line_oee (run_id, line, shift, shift_start, planned_s, good_out, ideal_output_s, oee) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'A', TIMESTAMPTZ '2026-10-22 06:00:00+00', 28800, 425, 16150, 0.5608),
    ('20261022T0600Z-s1-base', 'line1', 'B', TIMESTAMPTZ '2026-10-22 14:00:00+00', 6120, 100, 3800, 0.6209),
    ('20261022T0600Z-s1-base', 'line2', 'A', TIMESTAMPTZ '2026-10-22 06:00:00+00', 6120, 142, 4260, 0.6961),
    ('20261021T0600Z-s2-base', 'line1', 'A', TIMESTAMPTZ '2026-10-21 06:00:00+00', 2100, 42, 1596, 0.7600);

CREATE VIEW v_downtime_pareto (run_id, line, station, reason_code, state, total_s, occurrences, shift) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'printer', 'STENCIL_WIPE', 'DOWN', 225.0, 9, 'B'),
    ('20261022T0600Z-s1-base', 'line1', 'pnp', 'FEEDER_EMPTY', 'STARVED_MATERIAL', 900.0, 2, 'B'),
    ('20261022T0600Z-s1-base', 'line1', 'pnp', 'NOZZLE_CLOG', 'DOWN', 180.0, 2, 'A');

CREATE VIEW v_state_timeline (run_id, line, station, start_ts, end_ts, state, reason_code) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'pnp', TIMESTAMPTZ '2026-10-22 15:24:30+00', TIMESTAMPTZ '2026-10-22 15:39:30+00', 'STARVED_MATERIAL', 'FEEDER_EMPTY'),
    ('20261022T0600Z-s1-base', 'line1', 'pnp', TIMESTAMPTZ '2026-10-22 15:00:00+00', TIMESTAMPTZ '2026-10-22 15:24:30+00', 'RUNNING', NULL);

CREATE VIEW v_quality (run_id, line, shift, finished, good, rework, scrap, fpy) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'A', 500, 425, 65, 10, 0.8500),
    ('20261022T0600Z-s1-base', 'line1', 'B', 120, 100, 16, 4, 0.8333),
    ('20261022T0600Z-s1-base', 'line2', 'A', 150, 142, 7, 1, 0.9467),
    ('20261021T0600Z-s2-base', 'line1', 'A', 50, 42, 8, 0, 0.8400);

CREATE VIEW v_reject_blame (run_id, line, shift, blamed_station, defect_type, count) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'B', 'printer', 'INSUFFICIENT_PASTE', 6),
    ('20261022T0600Z-s1-base', 'line1', 'B', 'pnp', 'MISPLACEMENT', 12),
    ('20261022T0600Z-s1-base', 'line1', 'A', 'printer', 'INSUFFICIENT_PASTE', 30);

CREATE VIEW v_output_vs_target (run_id, line, product, target_qty, good_out, due_ts, on_track) AS
VALUES
    ('20261022T0600Z-s1-base', 'line1', 'CTRL-BOARD-A', 600, 525, TIMESTAMPTZ '2026-10-22 22:00:00+00', false),
    ('20261022T0600Z-s1-base', 'line2', 'CTRL-BOARD-A', 140, 142, TIMESTAMPTZ '2026-10-22 14:00:00+00', true),
    ('20261021T0600Z-s2-base', 'line1', 'CTRL-BOARD-A', 50, 42, TIMESTAMPTZ '2026-10-21 14:00:00+00', NULL);

COMMIT;
