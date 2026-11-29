"""L4 tests (docs/TESTING.md §4): ingest, idempotency, accuracy against the
oracle, known answers, view columns, roles and Ignition's Named Queries."""

import json
import math
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cloud.ingest.store import store_message
from cloud.seed.master import seed_for_run
from tools.compare_to_truth import compare, oracle_for_run, whole_run
from tools.oracle import iso, run_oracle

ROOT = Path(__file__).resolve().parents[2]
EPOCH = datetime(2026, 10, 21, 6, 0, tzinfo=timezone.utc)
VIEWS = json.loads((ROOT / "contracts" / "db_views.json").read_text())


def ingest(conn, messages):
    results = [store_message(conn, t, p, on_run=seed_for_run) for t, p in messages]
    conn.commit()
    return results


@pytest.fixture(scope="module")
def nozzle_run():
    return run_oracle(seed=1, scenario="nozzle_fault", hours=1, epoch=EPOCH)


@pytest.fixture(scope="module")
def factory_run():
    return run_oracle(seed=3, factory_config=str(ROOT / "config" / "factory.yaml"), hours=0.5, epoch=EPOCH)


@pytest.fixture(scope="module")
def shift_run():
    """Long enough to cross the A/B boundary at 8 h."""
    return run_oracle(seed=1, scenario="feeder_depletion", hours=9, epoch=EPOCH)


def snapshot(conn):
    out = {}
    for view in VIEWS:
        rows = conn.execute(f"SELECT * FROM {view}").fetchall()
        out[view] = sorted(json.dumps(r, default=str, sort_keys=True) for r in rows)
    return out


# ---- contract: columns ----------------------------------------------------------


def test_views_have_the_contract_columns(db):
    for view, columns in VIEWS.items():
        got = [r["column_name"] for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = %s ORDER BY ordinal_position",
            (view,))]
        assert got, f"{view} missing"
        assert set(columns) <= set(got), f"{view}: missing {set(columns) - set(got)}"


def test_schema_can_be_applied_twice(db):
    from cloud.ingest.db import apply_schema
    apply_schema(db)
    apply_schema(db)


@pytest.mark.parametrize("path", sorted((ROOT / "contracts" / "examples").glob("mqtt_*.json")), ids=lambda p: p.stem)
def test_every_example_message_is_stored(db, path):
    payload = json.loads(path.read_text())
    kind = path.stem.removeprefix("mqtt_")
    topic = {"state": "smt/v1/lab/{line}/{station}/state", "interval": "smt/v1/lab/{line}/{station}/interval",
             "counts": "smt/v1/lab/{line}/{station}/counts", "board": "smt/v1/lab/{line}/board",
             "buffers": "smt/v1/lab/{line}/buffers", "run": "smt/v1/lab/run",
             "edge_status": "smt/v1/lab/edge/status"}[kind].format(**payload) if kind != "run" else "smt/v1/lab/run"
    assert ingest(db, [(topic, payload)]) == ["inserted"]


# ---- accuracy against the oracle ---------------------------------------------------


@pytest.mark.parametrize("run", ["nozzle_run", "factory_run", "shift_run"])
def test_views_match_the_simulator(db, run, request):
    result = request.getfixturevalue(run)
    assert set(ingest(db, result.i3_messages)) == {"inserted"}
    assert compare(db, result) == []

    # Tolerance is there for the last open interval, but with replayed data the
    # match is exact: check the whole-run numbers tightly too.
    for line, exp in result.i4_expected["lines"].items():
        got = whole_run(db, result.run_id, line)
        for station, e in exp["station_oee"].items():
            for key in ("running_s", "availability", "performance", "quality", "oee"):
                a, b = got["station_oee"][station][key], e[key]
                assert (a is None and math.isnan(b)) or math.isclose(a, b, abs_tol=1e-9), (line, station, key)
        assert math.isclose(got["line_oee"], exp["line_oee"]["oee"], abs_tol=1e-9)
        assert [(r["station"], r["reason_code"], r["state"], round(r["total_s"], 6), r["occurrences"])
                for r in got["pareto"]] == \
               [(r["station"], r["reason_code"], r["state"], round(r["total_s"], 6), r["occurrences"])
                for r in exp["downtime_pareto"]]
        assert [(r["blamed_station"], r["defect_type"], r["count"]) for r in got["blame"]] == \
               [(r["blamed_station"], r["defect_type"], r["count"]) for r in exp["reject_blame"]]


def test_compare_to_truth_finds_the_run_by_its_id(db, nozzle_run):
    ingest(db, nozzle_run.i3_messages)
    again = oracle_for_run(db, nozzle_run.run_id)
    assert again.i4_expected == nozzle_run.i4_expected


def test_shifts_are_split_at_the_boundary(db, shift_run):
    ingest(db, shift_run.i3_messages)
    rows = db.execute("SELECT shift, shift_start, planned_s, running_s, starved_s, blocked_s, own_loss_s "
                      "FROM v_station_oee WHERE run_id = %s AND station = 'pnp' ORDER BY shift_start",
                      (shift_run.run_id,)).fetchall()
    assert [r["shift"] for r in rows] == ["A", "B"]
    assert rows[0]["shift_start"] == EPOCH and rows[1]["shift_start"] == EPOCH + timedelta(hours=8)
    assert rows[0]["planned_s"] == 8 * 3600 and rows[1]["planned_s"] == 3600
    for r in rows:   # every second of the shift is in exactly one state
        assert math.isclose(r["running_s"] + r["starved_s"] + r["blocked_s"] + r["own_loss_s"], r["planned_s"])
    q = db.execute("SELECT shift, finished FROM v_quality WHERE run_id = %s ORDER BY shift",
                   (shift_run.run_id,)).fetchall()
    assert sum(r["finished"] for r in q) == shift_run.i4_expected["lines"]["line1"]["quality"]["finished"]


def test_repeats_and_order_do_not_change_the_views(db, nozzle_run, factory_run):
    messages = nozzle_run.i3_messages + factory_run.i3_messages
    ingest(db, messages)
    expected = snapshot(db)

    shuffled = messages + messages
    random.Random(7).shuffle(shuffled)
    db.execute("TRUNCATE runs, state_events, intervals, station_counts, boards, buffer_snapshots, "
               "edge_status, targets, run_clock")
    db.execute("DELETE FROM ideal_cycle WHERE run_id <> ''")
    db.commit()
    results = ingest(db, shuffled)
    assert results.count("inserted") == len(messages)
    assert results.count("duplicate") == len(messages)
    assert snapshot(db) == expected


# ---- known answers with hand-made messages ------------------------------------------

RUN = "20261021T0600Z-s9-handmade"
BUFFERS = ["buf_printer_spi", "buf_spi_pnp", "buf_pnp_reflow", "buf_reflow_aoi", "buf_aoi_ict"]


def _env(kind_id, t):
    return {"v": 1, "msg_id": f"{RUN}/line1/{kind_id}", "run_id": RUN, "ts": iso(EPOCH, t), "sim_time_s": t}


CATEGORY = {"RUNNING": "productive", "STARVED": "external", "BLOCKED": "external", "DOWN": "own_loss",
            "STARVED_MATERIAL": "own_loss", "SETUP": "own_loss", "PM": "planned"}


def timeline(station, spans, end_s, product="CTRL-BOARD-A", first_seq=1):
    """spans: [(start_s, state, reason)]. Messages for those states up to end_s; last one stays open."""
    msgs = []
    for i, (start, state, reason) in enumerate(spans):
        seq = first_seq + i
        msgs.append((f"smt/v1/lab/line1/{station}/state", {
            **_env(f"state/{seq}", start), "line": "line1", "station": station, "state": state,
            "reason_code": reason, "category": CATEGORY[state], "product": product}))
        if i + 1 < len(spans):
            end = spans[i + 1][0]
            msgs.append((f"smt/v1/lab/line1/{station}/interval", {
                **_env(f"interval/{seq}", end), "line": "line1", "station": station, "state": state,
                "reason_code": reason, "category": CATEGORY[state], "start": iso(EPOCH, start),
                "end": iso(EPOCH, end), "duration_s": end - start, "product": product}))
    msgs.append((f"smt/v1/lab/line1/{station}/counts", {
        **_env(f"counts/{station}/{int(end_s)}", end_s), "line": "line1", "station": station,
        "part_count": 0, "reject_count": 0, "part_count_by_product": {}, "speed_pct": 100.0, "extra": {}}))
    return msgs


def test_interval_crossing_a_shift_boundary_is_split(db):
    h = 3600.0
    ingest(db, timeline("pnp", [(0, "STARVED", None), (7 * h, "DOWN", "NOZZLE_CLOG"), (9 * h, "RUNNING", None)],
                        10 * h))
    rows = {r["shift"]: r for r in db.execute(
        "SELECT * FROM v_downtime_pareto WHERE run_id = %s", (RUN,)).fetchall()}
    assert rows["A"]["total_s"] == h and rows["B"]["total_s"] == h
    assert rows["A"]["occurrences"] + rows["B"]["occurrences"] == 1
    oee = {r["shift"]: r for r in db.execute("SELECT * FROM v_station_oee WHERE run_id = %s", (RUN,)).fetchall()}
    assert oee["A"]["own_loss_s"] == h and oee["B"]["own_loss_s"] == h
    assert oee["B"]["running_s"] == h       # the open RUNNING interval, 9 h -> 10 h


def test_all_pm_gives_null_not_zero(db):
    ingest(db, timeline("printer", [(0, "PM", "MANUAL_STOP")], 600))
    r = db.execute("SELECT * FROM v_station_oee WHERE run_id = %s", (RUN,)).fetchone()
    assert r["planned_s"] == 0
    assert r["availability"] is None and r["performance"] is None and r["quality"] is None and r["oee"] is None
    q = db.execute("SELECT * FROM v_quality WHERE run_id = %s", (RUN,)).fetchone()
    assert q["finished"] == 0 and q["fpy"] is None


def test_reflow_performance_is_one(db):
    ingest(db, timeline("reflow", [(0, "RUNNING", None)], 600))
    r = db.execute("SELECT performance FROM v_station_oee WHERE run_id = %s", (RUN,)).fetchone()
    assert r["performance"] == 1.0


def test_stop_without_reason_is_unknown(db):
    ingest(db, timeline("spi", [(0, "RUNNING", None), (60, "DOWN", None), (120, "RUNNING", None)], 180))
    rows = db.execute("SELECT reason_code, total_s FROM v_downtime_pareto WHERE run_id = %s", (RUN,)).fetchall()
    assert rows == [{"reason_code": "UNKNOWN", "total_s": 60.0}]


def test_open_interval_counts_up_to_the_latest_message(db):
    msgs = timeline("aoi", [(0, "RUNNING", None), (100, "DOWN", "VISION_FAULT")], 100)
    ingest(db, msgs)
    status = db.execute("SELECT state, since_ts FROM v_station_status WHERE run_id = %s", (RUN,)).fetchone()
    assert status == {"state": "DOWN", "since_ts": EPOCH + timedelta(seconds=100)}
    # Later data for the line (a buffers snapshot at 400 s) moves "now" forward.
    ingest(db, [("smt/v1/lab/line1/buffers", {**_env("buffers/400", 400.0), "line": "line1",
                                              "levels": dict.fromkeys(BUFFERS, 2), "capacity": 5})])
    r = db.execute("SELECT total_s FROM v_downtime_pareto WHERE run_id = %s", (RUN,)).fetchone()
    assert r["total_s"] == 300.0
    tl = db.execute("SELECT state, end_ts FROM v_state_timeline WHERE run_id = %s ORDER BY start_ts DESC",
                    (RUN,)).fetchall()
    assert tl[0] == {"state": "DOWN", "end_ts": EPOCH + timedelta(seconds=400)}


def test_bad_messages_are_kept_not_stored(db):
    assert ingest(db, [("smt/v1/lab/line1/pnp/state", b"{not json"),
                       ("smt/v1/lab/line1/pnp/state", {"v": 1}),
                       ("other/topic", {"v": 1})]) == ["rejected"] * 3
    assert db.execute("SELECT count(*) AS n FROM rejected_messages").fetchone()["n"] == 3
    assert db.execute("SELECT count(*) AS n FROM state_events").fetchone()["n"] == 0


def test_edge_status_and_last_will(db):
    ingest(db, [("smt/v1/lab/edge/status", {"v": 1, "online": True, "wall_ts": "2026-10-21T14:03:11Z",
                                            "queued": 4, "event_seq_gaps": 0, "opcua_connected": True})])
    ingest(db, [("smt/v1/lab/edge/status", {"v": 1, "online": False})])
    r = db.execute("SELECT * FROM v_edge_health").fetchone()
    assert r["site"] == "lab" and r["online"] is False and r["queued"] == 4


def test_output_vs_target(db, nozzle_run):
    ingest(db, nozzle_run.i3_messages)
    good = nozzle_run.i4_expected["lines"]["line1"]["quality"]["good"]
    db.execute("INSERT INTO targets (run_id, line, product, order_id, target_qty, due_ts) VALUES "
               "(%(r)s, 'line1', 'CTRL-BOARD-A', 'met', %(g)s, %(due)s), "
               "(%(r)s, 'line1', 'CTRL-BOARD-A', 'late', %(more)s, %(past)s), "
               "(%(r)s, 'line1', 'CTRL-BOARD-A', 'ahead', %(more)s, %(far)s)",
               {"r": nozzle_run.run_id, "g": good, "more": good + 1, "due": EPOCH + timedelta(hours=8),
                "past": EPOCH + timedelta(minutes=30), "far": EPOCH + timedelta(hours=8)})
    db.commit()
    rows = db.execute("SELECT * FROM v_output_vs_target WHERE run_id = %s ORDER BY due_ts, target_qty",
                      (nozzle_run.run_id,)).fetchall()
    # Order ids filter by board.order_id; this run has none, so only '' targets see boards.
    assert all(r["good_out"] == 0 for r in rows)
    db.execute("UPDATE targets SET order_id = '' WHERE order_id = 'met'")
    db.commit()
    by_qty = {r["target_qty"]: r for r in db.execute(
        "SELECT * FROM v_output_vs_target WHERE run_id = %s AND good_out > 0", (nozzle_run.run_id,))}
    assert by_qty[good]["on_track"] is True


# ---- connection settings ---------------------------------------------------------


def test_remote_hosts_must_use_tls():
    from cloud.ingest.db import require_tls
    assert require_tls("postgresql://u:p@ep-x.neon.tech/smt") == "postgresql://u:p@ep-x.neon.tech/smt?sslmode=require"
    assert require_tls("postgres://u:p@h.tsdb.cloud.timescale.com:3456/tsdb?sslmode=verify-full").endswith(
        "sslmode=verify-full")
    assert require_tls("postgresql://postgres@localhost:5432/smt") == "postgresql://postgres@localhost:5432/smt"
    with pytest.raises(ValueError):
        require_tls("postgresql://u:p@ep-x.neon.tech/smt?sslmode=disable")


def test_env_file_is_read(tmp_path, monkeypatch):
    from cloud.ingest import db as dbmod
    env = tmp_path / ".env"
    env.write_text('# comment\nDATABASE_URL="postgresql://u:p@example.neon.tech/smt"\n')
    monkeypatch.setattr(dbmod, "ENV_FILES", [env])
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("L4_DSN", raising=False)
    assert dbmod.dsn_from_env() == "postgresql://u:p@example.neon.tech/smt?sslmode=require"


# ---- roles -------------------------------------------------------------------


def test_dashboard_role_reads_views_but_not_tables(db, nozzle_run, as_dashboard):
    import psycopg
    ingest(db, nozzle_run.i3_messages)
    as_dashboard(db)
    for view in VIEWS:
        db.execute(f"SELECT * FROM {view} LIMIT 1").fetchall()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT * FROM boards LIMIT 1")
    db.rollback()


# ---- Ignition's Named Queries --------------------------------------------------


NAMED_QUERIES = sorted((ROOT / "ignition" / "project" / "ignition" / "named-query").glob("*/query.sql"))


@pytest.mark.parametrize("path", NAMED_QUERIES, ids=lambda p: p.parent.name)
def test_ignition_named_query_runs(db, factory_run, path, as_dashboard):
    ingest(db, factory_run.i3_messages)
    sql = re.sub(r":(\w+)", r"%(\1)s", path.read_text())
    params = {"run_id": factory_run.run_id, "line": "line1", "shift": "*", "run_choice": "__latest__"}
    as_dashboard(db)
    rows = db.execute(sql, params).fetchall()
    db.rollback()
    if path.parent.name not in ("Output",):   # no targets in this run
        assert rows, f"{path.parent.name} returned no rows"
