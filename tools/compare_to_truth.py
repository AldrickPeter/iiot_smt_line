"""Compare the L4 views with the simulator's own metrics for the same run.

    python tools/compare_to_truth.py --run-id 20261021T0600Z-s1-nozzle_fault [--dsn ...]

The run id says the epoch, seed and scenario; the database says how long the
run went on and which lines it had. This re-runs tools/oracle.py with those
settings and checks the views against `i4_expected` (INTERFACES.md §6):

    station availability / performance / quality / OEE   ±0.5 pp
    line OEE, FPY                                         ±0.5 pp
    good / rework / scrap                                 exact
    downtime Pareto top 3 (station, reason)               same order
    reject blame top cause                                same station and type
    state events / intervals / boards                     no gaps, none missing

The views report per shift; the comparison adds the shifts back up into the
whole run first. Exit status 0 = everything within tolerance.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from tools.oracle import OracleResult, run_oracle  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RATIO_TOL = 0.005          # ±0.5 percentage points
RUN_ID = re.compile(r"^(\d{8}T\d{4}Z)-s(\d+|default)-(.+)$")


def parse_run_id(run_id: str) -> tuple[datetime, int | None, str | None]:
    m = RUN_ID.match(run_id)
    if not m:
        raise ValueError(f"not a run id: {run_id}")
    epoch = datetime.strptime(m.group(1), "%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
    seed = None if m.group(2) == "default" else int(m.group(2))
    scenario = None if m.group(3) == "base" else m.group(3)
    return epoch, seed, scenario


def _ratio(a, b):
    return a / b if b else None


def whole_run(conn, run_id: str, line: str) -> dict:
    """Read the I4 views for one run and line and add the shifts back up."""
    q = lambda sql: conn.execute(sql, {"run_id": run_id, "line": line}).fetchall()  # noqa: E731
    stations = defaultdict(lambda: defaultdict(float))
    for r in q("SELECT * FROM v_station_oee WHERE run_id = %(run_id)s AND line = %(line)s"):
        s = stations[r["station"]]
        for k in ("planned_s", "running_s", "starved_s", "blocked_s", "ideal_work_s"):
            s[k] += r[k] or 0.0
        s["boards"] += r["boards"]
        s["blamed"] += round((1 - r["quality"]) * r["boards"]) if r["quality"] is not None else 0
    station_oee = {}
    for name, s in stations.items():
        a = _ratio(s["running_s"], s["planned_s"] - s["starved_s"] - s["blocked_s"])
        p = 1.0 if name == "reflow" else _ratio(s["ideal_work_s"], s["running_s"])
        qual = 1 - s["blamed"] / s["boards"] if s["boards"] else None
        station_oee[name] = {"running_s": s["running_s"], "boards": int(s["boards"]), "availability": a,
                             "performance": p, "quality": qual,
                             "oee": a * p * qual if None not in (a, p, qual) else None}

    lo = q("SELECT sum(planned_s) AS planned, sum(ideal_output_s) AS ideal, sum(good_out) AS good "
           "FROM v_line_oee WHERE run_id = %(run_id)s AND line = %(line)s")[0]
    qu = q("SELECT sum(finished) AS finished, sum(good) AS good, sum(rework) AS rework, sum(scrap) AS scrap "
           "FROM v_quality WHERE run_id = %(run_id)s AND line = %(line)s")[0]
    pareto = q("SELECT station, reason_code, state, sum(total_s) AS total_s, sum(occurrences) AS occurrences "
               "FROM v_downtime_pareto WHERE run_id = %(run_id)s AND line = %(line)s "
               "GROUP BY station, reason_code, state ORDER BY sum(total_s) DESC, station, reason_code")
    blame = q("SELECT blamed_station, defect_type, sum(count) AS count FROM v_reject_blame "
              "WHERE run_id = %(run_id)s AND line = %(line)s GROUP BY blamed_station, defect_type "
              "ORDER BY sum(count) DESC, blamed_station, defect_type")
    return {
        "station_oee": station_oee,
        "line_oee": _ratio(lo["ideal"] or 0.0, lo["planned"] or 0.0),
        "good_out": int(lo["good"] or 0),
        "quality": {k: int(qu[k] or 0) for k in ("finished", "good", "rework", "scrap")}
                   | {"fpy": _ratio(qu["good"] or 0, qu["finished"] or 0)},
        "pareto": [dict(r) for r in pareto],
        "blame": [dict(r) for r in blame],
    }


def _close(got, exp, tol=RATIO_TOL) -> bool:
    exp_missing = exp is None or (isinstance(exp, float) and math.isnan(exp))
    if got is None or exp_missing:
        return got is None and exp_missing
    return abs(got - exp) <= tol


def _stream_problems(conn, result: OracleResult, run_id: str, line: str) -> list[str]:
    problems = []
    want_events = len(result.i2_events[line])
    want_boards = len(result.i2_boards[line])
    want_intervals = sum(1 for t, p in result.i3_messages if t.endswith("/interval") and p["line"] == line)
    row = conn.execute("""
        SELECT (SELECT count(*) FROM state_events WHERE run_id = %(r)s AND line = %(l)s) AS events,
               (SELECT coalesce(max(seq), 0) FROM state_events WHERE run_id = %(r)s AND line = %(l)s) AS max_seq,
               (SELECT count(*) FROM intervals WHERE run_id = %(r)s AND line = %(l)s) AS intervals,
               (SELECT count(*) FROM boards WHERE run_id = %(r)s AND line = %(l)s) AS boards""",
        {"r": run_id, "l": line}).fetchone()
    if row["events"] != row["max_seq"]:
        problems.append(f"{line}: state events have gaps ({row['events']} stored, max seq {row['max_seq']})")
    for name, got, want in (("state events", row["events"], want_events),
                            ("intervals", row["intervals"], want_intervals),
                            ("boards", row["boards"], want_boards)):
        if got != want:
            problems.append(f"{line}: {name} {got}, expected {want}")
    return problems


def compare(conn, result: OracleResult, run_id: str | None = None) -> list[str]:
    """Every difference between the views and the oracle, as readable lines. Empty = pass."""
    run_id = run_id or result.run_id
    conn.row_factory = dict_row
    problems = []
    for line, exp in result.i4_expected["lines"].items():
        got = whole_run(conn, run_id, line)
        problems += _stream_problems(conn, result, run_id, line)
        for station, e in exp["station_oee"].items():
            g = got["station_oee"].get(station)
            if g is None:
                problems.append(f"{line}/{station}: missing from v_station_oee")
                continue
            if g["boards"] != e["boards"]:
                problems.append(f"{line}/{station}: boards {g['boards']}, expected {e['boards']}")
            for key in ("availability", "performance", "quality", "oee"):
                if not _close(g[key], e[key]):
                    problems.append(f"{line}/{station}: {key} {g[key]}, expected {e[key]}")
        if not _close(got["line_oee"], exp["line_oee"]["oee"]):
            problems.append(f"{line}: line OEE {got['line_oee']}, expected {exp['line_oee']['oee']}")
        if got["good_out"] != exp["line_oee"]["good_out"]:
            problems.append(f"{line}: good_out {got['good_out']}, expected {exp['line_oee']['good_out']}")
        for key in ("finished", "good", "rework", "scrap"):
            if got["quality"][key] != exp["quality"][key]:
                problems.append(f"{line}: {key} {got['quality'][key]}, expected {exp['quality'][key]}")
        if not _close(got["quality"]["fpy"], exp["quality"]["fpy"]):
            problems.append(f"{line}: FPY {got['quality']['fpy']}, expected {exp['quality']['fpy']}")
        top_got = [(r["station"], r["reason_code"]) for r in got["pareto"][:3]]
        top_exp = [(r["station"], r["reason_code"]) for r in exp["downtime_pareto"][:3]]
        if top_got != top_exp:
            problems.append(f"{line}: downtime Pareto top 3 {top_got}, expected {top_exp}")
        if exp["reject_blame"]:
            want = (exp["reject_blame"][0]["blamed_station"], exp["reject_blame"][0]["defect_type"])
            have = (got["blame"][0]["blamed_station"], got["blame"][0]["defect_type"]) if got["blame"] else None
            if have != want:
                problems.append(f"{line}: top reject cause {have}, expected {want}")
    return problems


def oracle_for_run(conn, run_id: str) -> OracleResult:
    """Re-run the simulator with the settings the stored run was made with."""
    epoch, seed, scenario = parse_run_id(run_id)
    row = conn.execute("""
        SELECT max(end_s) AS end_s, array_agg(DISTINCT line ORDER BY line) AS lines
        FROM l4_run_line WHERE run_id = %s""", (run_id,)).fetchone()
    end_s, lines = (row["end_s"], row["lines"]) if isinstance(row, dict) else row
    if end_s is None:
        raise SystemExit(f"no data for run {run_id}")
    run = conn.execute("SELECT lines FROM runs WHERE run_id = %s", (run_id,)).fetchone()
    if run is not None:
        lines = run["lines"] if isinstance(run, dict) else run[0]
    factory = None if scenario else (str(ROOT / "config" / "factory.yaml") if list(lines) != ["line1"] else None)
    return run_oracle(seed=seed, scenario=scenario, hours=end_s / 3600, factory_config=factory, epoch=epoch)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--dsn", default=None, help="default: $DATABASE_URL (or cloud/.env)")
    args = parser.parse_args()
    from cloud.ingest.db import dsn_from_env, require_tls
    with psycopg.connect(require_tls(args.dsn) if args.dsn else dsn_from_env(), row_factory=dict_row) as conn:
        result = oracle_for_run(conn, args.run_id)
        problems = compare(conn, result, args.run_id)
    if problems:
        print(f"FAIL {args.run_id}: {len(problems)} difference(s)")
        for p in problems:
            print("  " + p)
        sys.exit(1)
    print(f"PASS {args.run_id}: views match the simulator for lines {', '.join(result.i4_expected['lines'])}")


if __name__ == "__main__":
    main()
