# L4 Cloud: time-series database, ingest and OEE views

This layer receives the I3 MQTT messages from the edge, stores them in TimescaleDB (PostgreSQL), and turns them into the I4 views that Ignition reads. OEE, first-pass yield, the downtime Pareto and reject attribution are all computed here as SQL views, so the dashboard and the cloud always report the same numbers.

```
Mosquitto (TLS 8883) ──► ingest (python -m cloud.ingest) ──► raw tables ──► l4_* helper views ──► v_* I4 views ──► Ignition (dashboard_ro)
```

## Layout

| Path | What it is |
|---|---|
| `sql/01_tables.sql` | Raw tables (one per message kind), master data (`shifts`, `ideal_cycle`, `targets`), `run_clock`, `edge_status`, `rejected_messages` |
| `sql/02_timescale.sql` | Turns the time-series tables into hypertables when TimescaleDB is installed. It does nothing on plain PostgreSQL. |
| `sql/03_views.sql` | The ten I4 views and the `l4_*` helpers behind them |
| `sql/04_roles.sql` | Two roles: `dashboard_ro` (SELECT on the I4 views only) and `ingest` (writes the tables) |
| `ingest/store.py` | `store_message(conn, topic, payload)`: validates a message against `contracts/schemas` and inserts it idempotently |
| `ingest/__main__.py` | The MQTT subscriber service (QoS 1, persistent session, acks only after commit) |
| `ingest/db.py` | `python -m cloud.ingest.db`: applies or migrates the schema. Every SQL file is idempotent. |
| `seed/master.py` | Ideal cycle times and order targets, taken from the simulator config |
| `docker-compose.yml`, `Dockerfile`, `docker/`, `mosquitto/`, `certs/` | The deployable stack |
| `tests/` | The L4 tests from TESTING.md §4 |

The two shared tools that belong to this layer are in `tools/`:

- `tools/mqtt_replay.py` publishes the oracle's I3 messages to a broker, or with `--dsn` stores them straight into a database.
- `tools/compare_to_truth.py --run-id <id>` checks the views against the simulator for that run.

## Run it

The database is a hosted PostgreSQL, so nothing has to be installed on your laptop. Timescale Cloud has the TimescaleDB extension. Neon works too: without the extension, the tables simply stay plain PostgreSQL tables and every view behaves the same.

### 1. Create the hosted database (once)

1. Create a database with Timescale Cloud or Neon (the free tier is enough) and copy its connection string. Use the owner login the provider gives you (`tsdbadmin` on Timescale Cloud, the project owner on Neon).
2. Copy `cloud/.env.example` to `cloud/.env`. Put the connection string in `DATABASE_URL` and choose passwords for `DASHBOARD_RO_PASSWORD` and `INGEST_PASSWORD`. `cloud/.env` is git-ignored, so never commit it.
3. Create the schema and set the role passwords:

   ```powershell
   pip install -r cloud/requirements.txt
   python -m cloud.ingest.db --set-passwords
   ```

Every tool reads `DATABASE_URL` from the environment or from `cloud/.env`. TLS is required for any host other than this machine. `sslmode=require` is added when the URL has none, and `sslmode=disable` is refused. Run the same command again after pulling new views. It is idempotent.

### 2. Put data in and check it

Without a broker, store a simulated run straight into the database:

```powershell
python tools/mqtt_replay.py --scenario nozzle_fault --seed 1 --hours 1 --epoch 2026-10-21T06:00:00Z --to-db
python tools/compare_to_truth.py --run-id 20261021T0600Z-s1-nozzle_fault
```

### 3. Broker and ingest service (Docker)

```bash
cd cloud
sh certs/make_certs.sh broker localhost host.docker.internal   # add the VM's DNS name / IP for a cloud deployment
docker compose up -d                      # Mosquitto + ingest, writing to DATABASE_URL
python ../tools/mqtt_replay.py --scenario nozzle_fault --seed 1 --hours 1 --epoch 2026-10-21T06:00:00Z     --host localhost --port 8883 --ca certs/ca.crt --user replay --password <MQTT_REPLAY_PASSWORD>
```

The ingest logs in with `INGEST_DATABASE_URL` if you set it (the limited `ingest` role), and otherwise with `DATABASE_URL`. `docker compose --profile local-db up -d` also starts a local TimescaleDB for working offline. When `DATABASE_URL` is empty, the ingest uses that local database, and `docker/initdb.sh` sets it up.

Only `certs/ca.crt` should ever be committed. The private keys are git-ignored.

### 4. Ignition (the `SMT_OEE` connection)

In the Gateway, go to **Config > Databases > Connections** and add a PostgreSQL connection named `SMT_OEE`:

| Field | Value |
|---|---|
| Connect URL | `jdbc:postgresql://<host>:<port>/<database>?sslmode=require` (the host, port and database from your provider's connection string) |
| Username | `dashboard_ro` |
| Password | `DASHBOARD_RO_PASSWORD` from `cloud/.env` |

`dashboard_ro` can read the ten I4 views and nothing else, and the Named Queries in `ignition/` only read those views. Some notes for each provider:

- **Neon:** use the direct (non-pooler) host, since JDBC works best without PgBouncer.
- **Timescale Cloud:** use the service host and port it shows.
- **IP allow-list:** if the provider has one, add the Gateway's public IP and the machine that runs the ingest.

### Ingest settings

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | from `cloud/.env` | Database (`INGEST_DATABASE_URL` wins for the ingest; `L4_DSN` is still accepted) |
| `MQTT_HOST`, `MQTT_PORT` | `localhost`, `8883` | Broker |
| `MQTT_USER`, `MQTT_PASSWORD` | none | Per-client credentials |
| `MQTT_CA` | none | CA certificate. If unset, the ingest connects without TLS (tests only). |
| `MQTT_CLIENT_ID` | `ingest-1` | Fixed, so the broker queues QoS 1 messages while the ingest is down |
| `L4_APPLY_SCHEMA` | `1` | Apply `sql/*.sql` at start. Needs a role that owns the schema. |

## How the database follows the contract

- **Idempotent storage.** Every time-series table has the key `(msg_id, ts)` and every insert uses `ON CONFLICT DO NOTHING`. Resends, replays and duplicates after an edge restart therefore change nothing. `ts` is in the key only because TimescaleDB needs the partitioning column in every unique index.
- **Order does not matter.** "Now" for each run and line (`run_clock`) is kept with `GREATEST`, and every view is a pure function of the stored rows. The tests insert every message twice, shuffled, and the views come out identical.
- **Normalisation on the way in.** The ingest recomputes `category` from `state` (INTERFACES §1.3) and stores a stop that arrives without a reason as `UNKNOWN`.
- **Bad input is kept.** Messages that fail their JSON Schema, fail to parse or arrive on an unknown topic go to `rejected_messages` together with the error. They are acknowledged so the broker does not redeliver them forever.
- **Exact arithmetic.** Views calculate in sim seconds, which are exact multiples of 0.5 s, and only convert back to `timestamptz` at the end.
- **Shifts.** An interval that crosses a shift boundary is split at the boundary. In `v_downtime_pareto`, the occurrence counts in the shift where the stop began, so the shifts add up to the whole-run count. Multi-day runs repeat the shifts every 24 h. `v_station_oee` and `v_line_oee` give one row per shift instance (`shift_start`), while `v_quality`, `v_reject_blame` and `v_downtime_pareto` group by shift name.
- **The open interval.** Each station's latest `state` message is counted up to the latest sim time seen for that run and line.
- **NULL, never 0, for an empty denominator.** For example, a shift spent entirely in PM gives `availability` NULL.

### Additions to the contract (non-breaking)

These follow INTERFACES §1.5 ("adding a field is non-breaking"):

- `ideal_cycle.run_id`: `''` holds the line default, and a row with a real run id overrides it. When a new `run` message arrives, the ingest seeds that run's ideal cycles by building the same simulator config the run used (scenario, or `config/factory.yaml` for several lines). A scenario that changes the line config therefore still gets the right values.
- `targets.order_id`: when this is set, `good_out` counts only good boards carrying that `order_id`. `''` means every good board of the product. `on_track` is true once the target is met and false once it is past due. Before that, it is true when the current good-board rate, projected to the due time, reaches the target.
- `v_line_oee.planned_s` is the observed time of the shift, without subtracting PM. This matches `smt_sim.metrics.line_oee` and the oracle. INTERFACES §5 defines `planned_s = observed − PM` for stations, so the team should confirm which one it wants for the line. The two are the same in every current scenario, since none of them has PM.

## Tests

```powershell
pip install -r cloud/requirements.txt
python -m pytest cloud/tests
```

Where the tests run:

1. `$env:L4_TEST_DSN`, if it is set (in CI, a Postgres or TimescaleDB service container).
2. Otherwise, a private PostgreSQL that the `pgserver` package starts. It runs on this laptop with nothing installed.
3. If pgserver can't start, or you set `$env:L4_TEST_USE_DATABASE_URL = "1"`, the hosted `DATABASE_URL`.

Each test gets its own throwaway schema (`l4test_*`), which is dropped afterwards, so the real data in `public` is never touched. Without psycopg installed, the folder is skipped. The suite covers the following:

- **Contract.** Every view has the columns in `contracts/db_views.json`, and every example message is stored.
- **Accuracy.** For the `nozzle_fault`, two-line factory and 9 h `feeder_depletion` runs, the views match `run_oracle(...).i4_expected` exactly. That includes the station ratios, line OEE, FPY, board counts, the full downtime Pareto and the reject blame. `compare_to_truth.compare` passes.
- **Repeats and order.** Ingesting every message twice in a shuffled order gives the same view contents.
- **Known answers.** These cover a shift-boundary split, all-PM giving NULL, reflow performance being 1.0, a stop without a reason showing as `UNKNOWN`, the open interval counting up to now, bad messages being rejected, and the edge last will.
- **Roles.** `dashboard_ro` can read every view but no table.
- **Ignition.** Every Named Query in `ignition/` runs as `dashboard_ro` and returns rows.

Checked by hand as well:

- The per-shift numbers in `ignition/TEST_CHECKLIST.md` (stencil wear, feeder depletion and nozzle fault) come out of the views exactly.
- On a 24 h two-line run (78k messages), each Ignition Named Query takes ≤ 125 ms on a laptop.
