-- L4 raw tables and master data. Safe to run more than once.
--
-- One table per I3 message kind. Every time-series table is keyed on
-- (msg_id, ts): msg_id is deterministic (INTERFACES.md §4.3), so inserting with
-- ON CONFLICT DO NOTHING makes replays and edge resends idempotent. ts is part
-- of the key only because TimescaleDB requires the partitioning column in every
-- unique index; a msg_id always carries the same ts.
--
-- sim_time_s is stored next to ts. The views do their arithmetic on sim seconds
-- (exact multiples of 0.5 s) and turn them back into timestamps at the end.

-- ---- master data -----------------------------------------------------------

CREATE TABLE IF NOT EXISTS shifts (
    name            text PRIMARY KEY,
    start_offset_h  double precision NOT NULL CHECK (start_offset_h >= 0 AND start_offset_h < 24),
    length_h        double precision NOT NULL CHECK (length_h > 0)
);
INSERT INTO shifts (name, start_offset_h, length_h)
VALUES ('A', 0, 8), ('B', 8, 8), ('C', 16, 8)
ON CONFLICT (name) DO NOTHING;

-- run_id = '' is the default for every run on that line; a row with a real
-- run_id overrides it for that run (scenarios may change the line config).
CREATE TABLE IF NOT EXISTS ideal_cycle (
    run_id          text NOT NULL DEFAULT '',
    line            text NOT NULL,
    station         text NOT NULL,
    product         text NOT NULL,
    ideal_cycle_s   double precision NOT NULL CHECK (ideal_cycle_s > 0),
    PRIMARY KEY (run_id, line, station, product)
);

-- order_id = '' means "all good boards of this product" rather than one order.
CREATE TABLE IF NOT EXISTS targets (
    run_id      text NOT NULL,
    line        text NOT NULL,
    product     text NOT NULL,
    order_id    text NOT NULL DEFAULT '',
    target_qty  integer NOT NULL CHECK (target_qty >= 0),
    due_ts      timestamptz,
    PRIMARY KEY (run_id, line, product, order_id)
);

-- ---- I3 messages -----------------------------------------------------------

CREATE TABLE IF NOT EXISTS runs (
    run_id        text PRIMARY KEY,
    msg_id        text NOT NULL,
    site          text NOT NULL,
    epoch         timestamptz NOT NULL,
    speed_factor  double precision,
    seed          integer,
    scenario      text,
    lines         text[] NOT NULL DEFAULT '{}',
    received_at   timestamptz NOT NULL DEFAULT now()     -- wall time, for logs only
);

CREATE TABLE IF NOT EXISTS state_events (
    msg_id       text NOT NULL,
    ts           timestamptz NOT NULL,
    sim_time_s   double precision NOT NULL,
    run_id       text NOT NULL,
    site         text NOT NULL,
    line         text NOT NULL,
    station      text NOT NULL,
    seq          integer NOT NULL,              -- event seq, from msg_id
    state        text NOT NULL,
    reason_code  text,                          -- 'UNKNOWN' if a stop arrived without one
    category     text NOT NULL,
    product      text,
    received_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, ts)
);
CREATE INDEX IF NOT EXISTS state_events_station_idx ON state_events (run_id, line, station, seq DESC);

CREATE TABLE IF NOT EXISTS intervals (
    msg_id       text NOT NULL,
    ts           timestamptz NOT NULL,          -- = end
    sim_time_s   double precision NOT NULL,     -- = end, in sim seconds
    run_id       text NOT NULL,
    site         text NOT NULL,
    line         text NOT NULL,
    station      text NOT NULL,
    open_seq     integer NOT NULL,              -- seq of the event that opened it
    state        text NOT NULL,
    reason_code  text,
    category     text NOT NULL,
    start_ts     timestamptz NOT NULL,
    end_ts       timestamptz NOT NULL,
    start_s      double precision NOT NULL,
    duration_s   double precision NOT NULL CHECK (duration_s >= 0),
    product      text,
    received_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, ts)
);
CREATE INDEX IF NOT EXISTS intervals_station_idx ON intervals (run_id, line, station, open_seq);

CREATE TABLE IF NOT EXISTS station_counts (
    msg_id                 text NOT NULL,
    ts                     timestamptz NOT NULL,
    sim_time_s             double precision NOT NULL,
    run_id                 text NOT NULL,
    site                   text NOT NULL,
    line                   text NOT NULL,
    station                text NOT NULL,
    part_count             integer NOT NULL,
    reject_count           integer NOT NULL,
    part_count_by_product  jsonb NOT NULL DEFAULT '{}',
    speed_pct              double precision,
    extra                  jsonb NOT NULL DEFAULT '{}',
    received_at            timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, ts)
);
CREATE INDEX IF NOT EXISTS station_counts_station_idx ON station_counts (run_id, line, station, sim_time_s DESC);

CREATE TABLE IF NOT EXISTS boards (
    msg_id            text NOT NULL,
    ts                timestamptz NOT NULL,
    sim_time_s        double precision NOT NULL,
    run_id            text NOT NULL,
    site              text NOT NULL,
    line              text NOT NULL,
    serial            text NOT NULL,
    product           text NOT NULL,
    disposition       text NOT NULL CHECK (disposition IN ('good', 'rework', 'scrap')),
    rejected_at       text,
    detected_defects  jsonb NOT NULL DEFAULT '[]',
    false_calls       jsonb NOT NULL DEFAULT '[]',
    order_id          text,
    received_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, ts)
);
CREATE INDEX IF NOT EXISTS boards_line_idx ON boards (run_id, line, sim_time_s);

CREATE TABLE IF NOT EXISTS buffer_snapshots (
    msg_id       text NOT NULL,
    ts           timestamptz NOT NULL,
    sim_time_s   double precision NOT NULL,
    run_id       text NOT NULL,
    site         text NOT NULL,
    line         text NOT NULL,
    levels       jsonb NOT NULL,
    capacity     integer,
    received_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, ts)
);
CREATE INDEX IF NOT EXISTS buffer_snapshots_line_idx ON buffer_snapshots (run_id, line, sim_time_s DESC);

-- Latest sim time seen per run and line: "now" for the open intervals.
-- Kept by the ingest with GREATEST, so arrival order does not matter.
CREATE TABLE IF NOT EXISTS run_clock (
    run_id  text NOT NULL,
    line    text NOT NULL,
    end_s   double precision NOT NULL,
    PRIMARY KEY (run_id, line)
);

-- Latest edge/status per site (wall-clock health, not sim data).
CREATE TABLE IF NOT EXISTS edge_status (
    site             text PRIMARY KEY,
    online           boolean NOT NULL,
    wall_ts          timestamptz,
    queued           integer,
    event_seq_gaps   integer,
    opcua_connected  boolean,
    received_at      timestamptz NOT NULL DEFAULT now()
);

-- Messages the ingest could not store (bad JSON, schema errors, unknown topic).
CREATE TABLE IF NOT EXISTS rejected_messages (
    id           bigserial PRIMARY KEY,
    received_at  timestamptz NOT NULL DEFAULT now(),
    topic        text NOT NULL,
    payload      text,
    error        text NOT NULL
);
