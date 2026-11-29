-- I4 views (INTERFACES.md §5) and the l4_* helper views they are built from.
-- Ignition reads only the v_* views; the l4_* views are internal.
--
-- Formulas follow smt_sim/metrics.py:
--   planned_s    = observed_s - PM_s
--   availability = running_s / (planned_s - starved_s - blocked_s)
--   performance  = ideal_work_s / running_s            (reflow: 1.0)
--   quality      = 1 - boards blamed on station / boards processed by it
--   oee          = availability * performance * quality
--   line oee     = sum_p good_out(p) * max_station ideal_cycle_s(p) / observed_s
--   fpy          = good / finished
-- Intervals crossing a shift boundary are split at it. Zero denominators give
-- NULL. The interval still open is counted from the station's latest state
-- message up to the latest sim time seen for that run and line.

DROP VIEW IF EXISTS
    v_station_status, v_buffer_levels, v_station_oee, v_line_oee, v_downtime_pareto,
    v_state_timeline, v_quality, v_reject_blame, v_output_vs_target, v_edge_health,
    l4_span_piece, l4_shift_instance, l4_spans, l4_bottleneck, l4_ideal, l4_run_line
CASCADE;

-- '20261021T0600Z-s1-base' -> 2026-10-21 06:00 UTC. Used only if the run
-- message has not arrived (yet).
CREATE OR REPLACE FUNCTION l4_epoch_from_run_id(run_id text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN run_id ~ '^\d{8}T\d{4}Z'
                THEN to_timestamp(substr(run_id, 1, 13), 'YYYYMMDD"T"HH24MI')::timestamp AT TIME ZONE 'UTC'
           END
$$;

CREATE OR REPLACE FUNCTION l4_ts(epoch timestamptz, sim_s double precision) RETURNS timestamptz
LANGUAGE sql IMMUTABLE AS $$
    SELECT epoch + make_interval(secs => sim_s)
$$;

-- Every (run, line) with data, its epoch and the latest sim time seen ("now").
CREATE VIEW l4_run_line AS
SELECT c.run_id, c.line,
       COALESCE(r.epoch, l4_epoch_from_run_id(c.run_id)) AS epoch,
       c.end_s
FROM run_clock c
LEFT JOIN runs r ON r.run_id = c.run_id;

-- Ideal cycle per run: the run's own rows win over the line default (run_id '').
CREATE VIEW l4_ideal AS
SELECT DISTINCT ON (rl.run_id, rl.line, ic.station, ic.product)
       rl.run_id, rl.line, ic.station, ic.product, ic.ideal_cycle_s
FROM l4_run_line rl
JOIN ideal_cycle ic ON ic.line = rl.line AND ic.run_id IN (rl.run_id, '')
ORDER BY rl.run_id, rl.line, ic.station, ic.product, ic.run_id DESC;

-- The line's ideal pace per product = the slowest station's ideal cycle.
CREATE VIEW l4_bottleneck AS
SELECT run_id, line, product, max(ideal_cycle_s) AS ideal_cycle_s
FROM l4_ideal
GROUP BY run_id, line, product;

-- Every state interval: the closed ones plus each station's open one.
CREATE VIEW l4_spans AS
SELECT i.run_id, i.line, i.station, i.open_seq AS seq, i.state, i.reason_code, i.category, i.product,
       i.start_s, i.sim_time_s AS end_s, false AS is_open
FROM intervals i
UNION ALL
SELECT e.run_id, e.line, e.station, e.seq, e.state, e.reason_code, e.category, e.product,
       e.sim_time_s, GREATEST(rl.end_s, e.sim_time_s), true
FROM (SELECT DISTINCT ON (run_id, line, station) *
      FROM state_events
      ORDER BY run_id, line, station, seq DESC) e
JOIN l4_run_line rl ON rl.run_id = e.run_id AND rl.line = e.line
WHERE NOT EXISTS (SELECT 1 FROM intervals i
                  WHERE i.run_id = e.run_id AND i.line = e.line
                    AND i.station = e.station AND i.open_seq = e.seq);

-- Every shift that has started in each run, in sim seconds from the epoch.
CREATE VIEW l4_shift_instance AS
SELECT rl.run_id, rl.line, rl.epoch, sh.name AS shift,
       d.day * 86400.0 + sh.start_offset_h * 3600.0                     AS start_s,
       d.day * 86400.0 + (sh.start_offset_h + sh.length_h) * 3600.0     AS end_s,
       LEAST(d.day * 86400.0 + (sh.start_offset_h + sh.length_h) * 3600.0, rl.end_s) AS observed_end_s
FROM l4_run_line rl
CROSS JOIN LATERAL generate_series(0, floor(rl.end_s / 86400.0)::int) AS d(day)
CROSS JOIN shifts sh
WHERE d.day * 86400.0 + sh.start_offset_h * 3600.0 < rl.end_s;

-- Spans cut at shift boundaries. is_first_piece marks the piece in which the
-- span started, so occurrences are counted once.
CREATE VIEW l4_span_piece AS
SELECT s.run_id, s.line, s.station, s.seq, s.state, s.reason_code, s.category, s.product, s.is_open,
       si.shift, si.start_s AS shift_start_s,
       GREATEST(s.start_s, si.start_s) AS piece_start_s,
       LEAST(s.end_s, si.end_s)        AS piece_end_s,
       LEAST(s.end_s, si.end_s) - GREATEST(s.start_s, si.start_s) AS piece_s,
       s.start_s >= si.start_s AS is_first_piece
FROM l4_spans s
JOIN l4_shift_instance si
  ON si.run_id = s.run_id AND si.line = s.line
 AND s.start_s < si.end_s AND s.end_s > si.start_s
WHERE s.end_s > s.start_s;

-- ---- I4 views -----------------------------------------------------------------

CREATE VIEW v_station_status AS
SELECT DISTINCT ON (e.run_id, e.line, e.station)
       e.run_id, e.line, e.station, e.state, e.reason_code, e.category,
       e.ts AS since_ts, e.product
FROM state_events e
ORDER BY e.run_id, e.line, e.station, e.seq DESC;

CREATE VIEW v_buffer_levels AS
SELECT b.run_id, b.line, b.ts, kv.key AS buffer, kv.value::int AS level, b.capacity
FROM buffer_snapshots b
CROSS JOIN LATERAL jsonb_each_text(b.levels) AS kv;

CREATE VIEW v_station_oee AS
WITH stations AS (
    SELECT DISTINCT run_id, line, station FROM l4_spans
),
times AS (
    SELECT si.run_id, si.line, st.station, si.shift, si.epoch, si.start_s, si.end_s, si.observed_end_s,
           si.observed_end_s - si.start_s AS observed_s,
           COALESCE(sum(p.piece_s) FILTER (WHERE p.state = 'RUNNING'), 0)       AS running_s,
           COALESCE(sum(p.piece_s) FILTER (WHERE p.state = 'STARVED'), 0)       AS starved_s,
           COALESCE(sum(p.piece_s) FILTER (WHERE p.state = 'BLOCKED'), 0)       AS blocked_s,
           COALESCE(sum(p.piece_s) FILTER (WHERE p.state = 'PM'), 0)            AS pm_s,
           COALESCE(sum(p.piece_s) FILTER (WHERE p.category = 'own_loss'), 0)   AS own_loss_s
    FROM l4_shift_instance si
    JOIN stations st ON st.run_id = si.run_id AND st.line = si.line
    LEFT JOIN l4_span_piece p
           ON p.run_id = si.run_id AND p.line = si.line AND p.station = st.station
          AND p.shift_start_s = si.start_s
    GROUP BY si.run_id, si.line, st.station, si.shift, si.epoch, si.start_s, si.end_s, si.observed_end_s
),
blamed AS (
    -- Boards (not defects) with at least one detected defect blamed on the station.
    SELECT si.run_id, si.line, si.start_s, o.station, count(*) AS blamed
    FROM l4_shift_instance si
    JOIN boards b
      ON b.run_id = si.run_id AND b.line = si.line
     AND b.sim_time_s >= si.start_s AND b.sim_time_s < si.end_s
    CROSS JOIN LATERAL (SELECT DISTINCT d ->> 'attributed_origin' AS station
                        FROM jsonb_array_elements(b.detected_defects) d) o
    GROUP BY si.run_id, si.line, si.start_s, o.station
),
counted AS (
    -- Counters are cumulative: boards in a shift = counter at its end - counter at its start.
    SELECT t.*,
           COALESCE(ce.part_count, 0) - COALESCE(cs.part_count, 0) AS boards,
           (SELECT CASE WHEN bool_and(ic.ideal_cycle_s IS NOT NULL OR n.delta = 0)
                        THEN COALESCE(sum(n.delta * ic.ideal_cycle_s), 0) END
            FROM (SELECT e.key AS product,
                         e.value::int - COALESCE((cs.part_count_by_product ->> e.key)::int, 0) AS delta
                  FROM jsonb_each_text(COALESCE(ce.part_count_by_product, '{}')) e) n
            LEFT JOIN LATERAL (SELECT i.ideal_cycle_s FROM ideal_cycle i
                               WHERE i.line = t.line AND i.station = t.station AND i.product = n.product
                                 AND i.run_id IN (t.run_id, '')
                               ORDER BY i.run_id DESC LIMIT 1) ic ON true) AS ideal_work_s,
           COALESCE(bl.blamed, 0) AS blamed
    FROM times t
    LEFT JOIN blamed bl
           ON bl.run_id = t.run_id AND bl.line = t.line AND bl.station = t.station AND bl.start_s = t.start_s
    LEFT JOIN LATERAL (SELECT c.part_count, c.part_count_by_product
                       FROM station_counts c
                       WHERE c.run_id = t.run_id AND c.line = t.line AND c.station = t.station
                         AND c.sim_time_s <= t.observed_end_s
                       ORDER BY c.sim_time_s DESC LIMIT 1) ce ON true
    LEFT JOIN LATERAL (SELECT c.part_count, c.part_count_by_product
                       FROM station_counts c
                       WHERE c.run_id = t.run_id AND c.line = t.line AND c.station = t.station
                         AND c.sim_time_s <= t.start_s
                       ORDER BY c.sim_time_s DESC LIMIT 1) cs ON true
),
ratios AS (
    SELECT c.*,
           c.observed_s - c.pm_s AS planned_s,
           c.running_s / NULLIF(c.observed_s - c.pm_s - c.starved_s - c.blocked_s, 0) AS availability,
           CASE WHEN c.station = 'reflow' THEN 1.0::float8
                ELSE c.ideal_work_s / NULLIF(c.running_s, 0) END AS performance,
           CASE WHEN c.boards > 0 THEN 1.0 - c.blamed::float8 / c.boards END AS quality
    FROM counted c
)
SELECT run_id, line, station, shift, l4_ts(epoch, start_s) AS shift_start,
       planned_s, running_s, starved_s, blocked_s, own_loss_s, boards, ideal_work_s,
       availability, performance, quality,
       availability * performance * quality AS oee
FROM ratios;

CREATE VIEW v_line_oee AS
WITH good AS (
    SELECT si.run_id, si.line, si.shift, si.epoch, si.start_s,
           si.observed_end_s - si.start_s AS planned_s,
           b.product, count(b.msg_id) AS n
    FROM l4_shift_instance si
    LEFT JOIN boards b
           ON b.run_id = si.run_id AND b.line = si.line AND b.disposition = 'good'
          AND b.sim_time_s >= si.start_s AND b.sim_time_s < si.end_s
    GROUP BY si.run_id, si.line, si.shift, si.epoch, si.start_s, si.observed_end_s, b.product
),
valued AS (
    SELECT g.run_id, g.line, g.shift, g.epoch, g.start_s, g.planned_s,
           sum(g.n)::int AS good_out,
           CASE WHEN bool_and(g.n = 0 OR bn.ideal_cycle_s IS NOT NULL)
                THEN COALESCE(sum(g.n * bn.ideal_cycle_s) FILTER (WHERE g.n > 0), 0) END AS ideal_output_s
    FROM good g
    LEFT JOIN l4_bottleneck bn ON bn.run_id = g.run_id AND bn.line = g.line AND bn.product = g.product
    GROUP BY g.run_id, g.line, g.shift, g.epoch, g.start_s, g.planned_s
)
SELECT run_id, line, shift, l4_ts(epoch, start_s) AS shift_start, planned_s, good_out, ideal_output_s,
       ideal_output_s / NULLIF(planned_s, 0) AS oee
FROM valued;

-- Own stops and PM only: STARVED/BLOCKED are symptoms, not causes.
CREATE VIEW v_downtime_pareto AS
SELECT run_id, line, station, COALESCE(reason_code, 'UNKNOWN') AS reason_code, state,
       sum(piece_s) AS total_s,
       (count(*) FILTER (WHERE is_first_piece))::int AS occurrences,
       shift
FROM l4_span_piece
WHERE category IN ('own_loss', 'planned')
GROUP BY run_id, line, station, COALESCE(reason_code, 'UNKNOWN'), state, shift;

CREATE VIEW v_state_timeline AS
SELECT s.run_id, s.line, s.station,
       l4_ts(rl.epoch, s.start_s) AS start_ts, l4_ts(rl.epoch, s.end_s) AS end_ts,
       s.state, s.reason_code
FROM l4_spans s
JOIN l4_run_line rl ON rl.run_id = s.run_id AND rl.line = s.line
WHERE s.end_s > s.start_s;

CREATE VIEW v_quality AS
SELECT si.run_id, si.line, si.shift,
       count(b.msg_id)::int                                             AS finished,
       (count(*) FILTER (WHERE b.disposition = 'good'))::int            AS good,
       (count(*) FILTER (WHERE b.disposition = 'rework'))::int          AS rework,
       (count(*) FILTER (WHERE b.disposition = 'scrap'))::int           AS scrap,
       (count(*) FILTER (WHERE b.disposition = 'good'))::float8 / NULLIF(count(b.msg_id), 0) AS fpy
FROM l4_shift_instance si
LEFT JOIN boards b
       ON b.run_id = si.run_id AND b.line = si.line
      AND b.sim_time_s >= si.start_s AND b.sim_time_s < si.end_s
GROUP BY si.run_id, si.line, si.shift;

-- One row per detected defect, blamed on the station inspection attributed it to.
CREATE VIEW v_reject_blame AS
SELECT si.run_id, si.line, si.shift,
       d ->> 'attributed_origin' AS blamed_station, d ->> 'type' AS defect_type,
       count(*)::int AS count
FROM l4_shift_instance si
JOIN boards b
  ON b.run_id = si.run_id AND b.line = si.line
 AND b.sim_time_s >= si.start_s AND b.sim_time_s < si.end_s
CROSS JOIN LATERAL jsonb_array_elements(b.detected_defects) AS d
GROUP BY si.run_id, si.line, si.shift, d ->> 'attributed_origin', d ->> 'type';

-- on_track: target already met -> true; past due and not met -> false;
-- otherwise the current good-board rate, projected to the due time, must reach it.
CREATE VIEW v_output_vs_target AS
WITH t AS (
    SELECT tg.run_id, tg.line, tg.product, tg.order_id, tg.target_qty, tg.due_ts,
           rl.epoch, rl.end_s,
           (SELECT count(*)::int FROM boards b
            WHERE b.run_id = tg.run_id AND b.line = tg.line AND b.product = tg.product
              AND b.disposition = 'good'
              AND (tg.order_id = '' OR b.order_id = tg.order_id)) AS good_out
    FROM targets tg
    LEFT JOIN l4_run_line rl ON rl.run_id = tg.run_id AND rl.line = tg.line
)
SELECT run_id, line, product, target_qty, good_out, due_ts,
       CASE WHEN good_out >= target_qty THEN true
            WHEN end_s IS NULL OR end_s <= 0 OR due_ts IS NULL THEN NULL
            WHEN l4_ts(epoch, end_s) >= due_ts THEN false
            ELSE good_out / end_s * EXTRACT(EPOCH FROM (due_ts - epoch)) >= target_qty
       END AS on_track
FROM t;

CREATE VIEW v_edge_health AS
SELECT site, online, wall_ts AS last_seen_wall, queued, event_seq_gaps
FROM edge_status;
