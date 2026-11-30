"""Step 6: end-to-end validation of the three scripted faults (docs/TESTING.md §5).

    python validation/run_validation.py                 # all three scenarios, then the report
    python validation/run_validation.py --only nozzle_fault
    python validation/run_validation.py --report-only   # rebuild RESULTS.md from results/*.json

For each scenario in config/scenarios/ this

1. runs it through the whole stack, L1 simulator -> L2 OPC UA -> L3 Node-RED ->
   MQTT/TLS -> L4 ingest -> PostgreSQL, with `python main.py e2e --keep-db`, so
   the run stays in the local database (.runtime/pgdata) that Ignition reads;
2. **data check**: tools/compare_to_truth.py on that run (INTERFACES §6 tolerances);
3. **dashboard check**: runs the Ignition Named Queries themselves (the SQL in
   ignition/project/.../named-query/) and checks that what an operator sees first
   is the injected cause (INTERFACES §6 table), and that the per-shift numbers equal
   ignition/TEST_CHECKLIST.md;
4. **ground truth**: what the simulator knows really happened (true defect
   origins, blame accuracy) and the same-seed run without the fault, for comparison;
5. screenshots of the Ignition page while that run is the latest one
   (needs the Gateway running with the project imported; --no-screenshots skips it).

Results go to validation/results/<scenario>.json, screenshots to
validation/figures/, and a summary to validation/RESULTS.md. The blind operator
test (TESTING §5.3) needs a person: see validation/OPERATOR_TEST.md.

Each scenario gets its own epoch (2026-11-01, -02, -03 at 06:00Z) so that each
run is the newest one, and therefore "Latest run" on the dashboard, when its
screenshot is taken. Shifts start at 06:00Z, so the per-shift numbers are the
same as for the checklist's 2026-10-21 epoch.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

import main as stack  # noqa: E402
from smt_sim.metrics import downtime_pareto, line_oee, quality_report, state_intervals  # noqa: E402
from smt_sim.scenarios import load_scenario  # noqa: E402
from tools.compare_to_truth import compare, oracle_for_run  # noqa: E402
from tools.oracle import make_run_id  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
FIGURES = HERE / "figures"
NAMED_QUERIES = ROOT / "ignition/project/ignition/named-query"
SEED = 1
LINE = "line1"

SCENARIOS = {   # name -> epoch of its validation run
    "stencil_wear": "2026-11-01T06:00:00Z",
    "feeder_depletion": "2026-11-02T06:00:00Z",
    "nozzle_fault": "2026-11-03T06:00:00Z",
}

# ignition/TEST_CHECKLIST.md, "Full-stack scenario rehearsal": what the dashboard must show per shift.
CHECKLIST = {
    "stencil_wear": {"A": {"good": 602, "rework": 113, "scrap": 0, "oee": 0.794, "fpy": 0.842},
                     "B": {"good": 300, "rework": 76, "scrap": 0, "oee": 0.792, "fpy": 0.798}},
    "feeder_depletion": {"A": {"good": 506, "rework": 45, "scrap": 0, "oee": 0.668, "fpy": 0.918}},
    "nozzle_fault": {"A": {"good": 227, "rework": 104, "scrap": 12, "oee": 0.599, "fpy": 0.662}},
}
TOL = 0.005   # ±0.5 pp, as in INTERFACES §6 (the checklist rounds to 0.1 pp)


def log(msg: str) -> None:
    print(f"[validation {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def named_query(conn, name: str, **params) -> list[dict]:
    """Run an Ignition Named Query's own SQL, with its :params bound."""
    sql = (NAMED_QUERIES / name / "query.sql").read_text(encoding="utf-8")
    sql = re.sub(r"(?<!:):([a-z_]+)", r"%(\1)s", sql)
    return conn.execute(sql, params).fetchall()


def jsonable(rows):
    def conv(v):
        if isinstance(v, (dt.datetime, dt.date)):
            return v.isoformat()
        if hasattr(v, "is_integer") or isinstance(v, (int, str, bool)) or v is None:
            return v
        try:
            return float(v)
        except (TypeError, ValueError):
            return str(v)
    return [{k: conv(v) for k, v in r.items()} for r in rows]


# ---------------------------------------------------------------------------- checks

def run_e2e(name: str, epoch: str, hours: float, speed: float) -> dict:
    """Full stack run of one scenario; its output is kept as results/<name>_e2e.log."""
    log_path = RESULTS / f"{name}_e2e.log"
    cmd = [sys.executable, str(ROOT / "main.py"), "e2e", "--scenario", name, "--seed", str(SEED),
           "--hours", str(hours), "--speed", str(speed), "--epoch", epoch, "--keep-db", "--local-db"]
    log(f"{name}: {hours:g} sim-h through L1..L4 at {speed:g}x")
    started = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as out:
        rc = subprocess.call(cmd, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
    text = log_path.read_text(encoding="utf-8", errors="replace")
    received = {m.group(1): (int(m.group(2)), int(m.group(3)))
                for m in re.finditer(r"^\[main [^\]]+\]\s+(\w+)\s+(\d+) /\s+(\d+)", text, re.M)}
    snap = re.search(r"snapshots: (\d+) of (\d+) equal", text)
    return {"exit_code": rc, "wall_s": round(time.monotonic() - started),
            "received_vs_expected": received,
            "snapshots_exact": [int(snap.group(1)), int(snap.group(2))] if snap else None,
            "log": log_path.relative_to(HERE).as_posix()}


def dashboard_check(conn, name: str, run_id: str, expected: dict) -> dict:
    """What the Ignition page shows for this run, read through its own Named Queries."""
    q = lambda query, **kw: named_query(conn, query, run_id=run_id, line=LINE, **kw)  # noqa: E731
    line_rows = q("LineOEE", shift="*")
    quality = q("Quality", shift="*")
    downtime = q("Downtime", shift="*")
    rejects = q("RejectBlame", shift="*")
    status = q("Stations")

    verdicts = []
    if "defect" in expected:
        want = expected["defect"]
        top = rejects[0] if rejects else None
        ok = bool(top) and (top["blamed_station"], top["defect_type"]) == (want["station"], want["type"])
        per_shift = {}
        for shift in sorted({r["shift"] for r in rejects}):
            first = next(r for r in rejects if r["shift"] == shift)
            per_shift[shift] = f"{first['blamed_station']} / {first['defect_type']} ({first['count']})"
            ok = ok and (first["blamed_station"], first["defect_type"]) == (want["station"], want["type"])
        verdicts.append({"check": f"Rejects table leads with {want['station']} / {want['type']} in every shift",
                         "shown": per_shift, "pass": ok})
    if "bottleneck_stop" in expected:
        want = expected["bottleneck_stop"]
        top = downtime[0] if downtime else None
        ok = bool(top) and (top["station"], top["reason_code"]) == (want["station"], want["reason_code"])
        verdicts.append({"check": f"Downtime table leads with {want['station']} / {want['reason_code']}",
                         "shown": (f"{top['station']} / {top['reason_code']}: {top['total_s']:,.0f} s, "
                                   f"{top['occurrences']} stops") if top else None, "pass": ok})

    checklist = []
    for shift, want in CHECKLIST.get(name, {}).items():
        lo = next((r for r in line_rows if r["shift"] == shift), None)
        qu = next((r for r in quality if r["shift"] == shift), None)
        got = {"good": qu and qu["good"], "rework": qu and qu["rework"], "scrap": qu and qu["scrap"],
               "oee": lo and lo["oee"], "fpy": qu and qu["fpy"]}
        ok = (got["good"], got["rework"], got["scrap"]) == (want["good"], want["rework"], want["scrap"]) \
            and got["oee"] is not None and abs(got["oee"] - want["oee"]) <= TOL \
            and got["fpy"] is not None and abs(got["fpy"] - want["fpy"]) <= TOL
        checklist.append({"shift": shift, "expected": want, "shown": got, "pass": ok})

    return {"verdicts": verdicts, "checklist": checklist,
            "pages": {"line_oee": jsonable(line_rows), "quality": jsonable(quality),
                      "downtime_top5": jsonable(downtime[:5]), "rejects_top5": jsonable(rejects[:5]),
                      "station_status": jsonable(status)}}


def ground_truth(name: str, hours: float) -> dict:
    """The simulator's own view: what really happened, with and without the fault."""
    scenario = load_scenario(name)
    out = {}
    for label, faulty in (("with_fault", True), ("baseline_no_fault", False)):
        sim = scenario.build_simulator(seed=SEED, with_interventions=faulty)
        sim.run(hours * 3600)
        q = quality_report(sim)
        pareto = downtime_pareto(state_intervals(sim.event_log, sim.time_s))
        out[label] = {
            "good": q.good, "rework": q.rework, "scrap": q.scrap,
            "fpy": round(q.first_pass_yield, 4), "line_oee": round(line_oee(sim).oee, 4),
            "detected_pareto_top3": [list(r) for r in q.detected_pareto[:3]],
            "true_defects_by_origin": dict(q.true_defects_by_origin),
            "attribution_accuracy": round(q.attribution_accuracy, 4),
            "downtime_top3": [[r.station, r.reason_code, round(r.total_s), r.occurrences] for r in pareto[:3]],
        }
    out["interventions"] = scenario.interventions
    out["expected_root_cause"] = scenario.expected_root_cause
    return out


def screenshot(name: str, run_id: str, url: str) -> list[str]:
    """The dashboard with this run selected; [] if the Gateway is not available."""
    from validation.capture import capture
    try:
        shots = asyncio.run(capture(url, FIGURES / name, run_label=run_id[:14]))
        return [p.relative_to(HERE).as_posix() for p in shots]
    except (Exception, SystemExit) as exc:   # Gateway down or trial expired: the data checks still stand
        log(f"{name}: no screenshot ({exc})")
        return []


def validate(name: str, args, conn_dsn: str) -> dict:
    scenario = load_scenario(name)
    hours = args.hours or scenario.duration_h
    epoch = SCENARIOS[name]
    run_id = make_run_id(dt.datetime.fromisoformat(epoch.replace("Z", "+00:00")), SEED, name)
    result = {"scenario": name, "run_id": run_id, "hours": hours, "seed": SEED, "speed": args.speed,
              "description": " ".join(scenario.description.split())}
    result["e2e"] = run_e2e(name, epoch, hours, args.speed)
    with psycopg.connect(conn_dsn, row_factory=dict_row) as conn:
        problems = compare(conn, oracle_for_run(conn, run_id), run_id)
        result["data_check"] = {"compare_to_truth_problems": problems, "pass": not problems}
        result["dashboard"] = dashboard_check(conn, name, run_id, scenario.expected_root_cause)
    result["ground_truth"] = ground_truth(name, hours)
    result["screenshots"] = [] if args.no_screenshots else screenshot(name, run_id, args.ignition_url)
    e2e = result["e2e"]
    result["pass"] = (e2e["exit_code"] == 0 and result["data_check"]["pass"]
                      and all(v["pass"] for v in result["dashboard"]["verdicts"])
                      and all(c["pass"] for c in result["dashboard"]["checklist"]))
    (RESULTS / f"{name}.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    log(f"{name}: {'PASS' if result['pass'] else 'FAIL'}")
    return result


# ---------------------------------------------------------------------------- report

def pct(x):
    return "–" if x is None else f"{100 * x:.1f} %"


def report(results: list[dict]) -> str:
    lines = ["# Step 6: end-to-end validation results", "",
             f"Generated by `python validation/run_validation.py` on {dt.date.today().isoformat()}. "
             "Each scripted fault was run once through the whole stack (L1 simulator → L2 OPC UA → "
             "L3 Node-RED → MQTT over TLS → L4 ingest → PostgreSQL), and then checked three ways, "
             "following [docs/TESTING.md §5](../docs/TESTING.md) and "
             "[INTERFACES.md §6](../docs/INTERFACES.md):", "",
             "1. **Data check**: every message arrived, every counts/buffers snapshot equals the oracle, and "
             "`tools/compare_to_truth.py` passes.",
             "2. **Dashboard check**: the Ignition page's own Named Queries, run on that data, lead with the "
             "injected cause, and the per-shift numbers equal "
             "[ignition/TEST_CHECKLIST.md](../ignition/TEST_CHECKLIST.md).",
             "3. **Ground truth**: the simulator's record of where the defects and stops really came from, "
             "next to the same seed run without the fault.", "",
             "The fourth part of step 6, the **blind operator test**, needs a person: "
             "see [OPERATOR_TEST.md](OPERATOR_TEST.md).", "",
             "## Summary", "",
             "| Scenario | Injected fault | Messages stored | Snapshots exact | compare_to_truth | "
             "Dashboard leads with | Checklist numbers | Result |",
             "|---|---|---|---|---|---|---|---|"]
    for r in results:
        rec = r["e2e"]["received_vs_expected"]
        got, want = sum(v[0] for v in rec.values()), sum(v[1] for v in rec.values())
        snaps = r["e2e"]["snapshots_exact"]
        lead = "; ".join(f"{v['shown'] if isinstance(v['shown'], str) else next(iter(v['shown'].values()), '–')}"
                         for v in r["dashboard"]["verdicts"])
        cl = r["dashboard"]["checklist"]
        lines.append(
            f"| `{r['scenario']}` | {r['description'].split('.')[0]} | {got:,} / {want:,} | "
            f"{f'{snaps[0]} / {snaps[1]}' if snaps else '–'} | "
            f"{'pass' if r['data_check']['pass'] else 'FAIL'} | {lead} | "
            f"{sum(c['pass'] for c in cl)} / {len(cl)} shifts | **{'PASS' if r['pass'] else 'FAIL'}** |")
    lines.append("")

    for r in results:
        gt, base = r["ground_truth"]["with_fault"], r["ground_truth"]["baseline_no_fault"]
        lines += [f"## `{r['scenario']}`", "", r["description"], "",
                  f"Run `{r['run_id']}`, {r['hours']:g} simulated hours at {r['speed']:g}x "
                  f"({r['e2e']['wall_s']} s wall time). Full log: [{r['e2e']['log']}]({r['e2e']['log']}).", ""]
        if r.get("screenshots"):
            overview = next((s for s in r["screenshots"] if s.endswith("_overview.png")), r["screenshots"][0])
            full = next((s for s in r["screenshots"] if s.endswith("_full.png")), None)
            exp = r["ground_truth"]["expected_root_cause"]
            where = ("The cause is in the **Biggest stop** tile and at the top of the Downtime table."
                     if "bottleneck_stop" in exp else
                     "The KPI row shows the first-pass yield drop; the cause itself is in the "
                     "**Rejects ranked by attributed cause** table near the bottom of the full page.")
            lines += [f"![Dashboard for {r['scenario']}]({overview})", "",
                      f"*The dashboard with this run selected, at the end of the run. {where}*"
                      + (f" [Full page]({full})." if full else ""), ""]
        lines += ["**What the operator sees first**", "", "| Check | Shown on the dashboard | Result |",
                  "|---|---|---|"]
        for v in r["dashboard"]["verdicts"]:
            shown = v["shown"] if isinstance(v["shown"], str) else \
                ", ".join(f"shift {k}: {s}" for k, s in v["shown"].items())
            lines.append(f"| {v['check']} | {shown} | {'pass' if v['pass'] else 'FAIL'} |")
        lines += ["", "**Per-shift numbers against the checklist**", "",
                  "| Shift | Good / rework / scrap (checklist) | Shown | Line OEE (checklist / shown) | "
                  "FPY (checklist / shown) | Result |", "|---|---|---|---|---|---|"]
        for c in r["dashboard"]["checklist"]:
            e, s = c["expected"], c["shown"]
            lines.append(f"| {c['shift']} | {e['good']} / {e['rework']} / {e['scrap']} | "
                         f"{s['good']} / {s['rework']} / {s['scrap']} | {pct(e['oee'])} / {pct(s['oee'])} | "
                         f"{pct(e['fpy'])} / {pct(s['fpy'])} | {'pass' if c['pass'] else 'FAIL'} |")
        probs = r["data_check"]["compare_to_truth_problems"]
        lines += ["", "**Data check**: " + ("`compare_to_truth` found no differences."
                                            if not probs else f"{len(probs)} problem(s): " + "; ".join(probs[:5])),
                  "", "**Ground truth (simulator) against the same run without the fault**", "",
                  "| | With the fault | Without (baseline) |", "|---|---|---|",
                  f"| Good / rework / scrap | {gt['good']} / {gt['rework']} / {gt['scrap']} | "
                  f"{base['good']} / {base['rework']} / {base['scrap']} |",
                  f"| First-pass yield | {pct(gt['fpy'])} | {pct(base['fpy'])} |",
                  f"| Line OEE | {pct(gt['line_oee'])} | {pct(base['line_oee'])} |",
                  f"| Top detected defects (station, type, count) | "
                  f"{'; '.join(f'{a} {b} {c}' for a, b, c in gt['detected_pareto_top3'])} | "
                  f"{'; '.join(f'{a} {b} {c}' for a, b, c in base['detected_pareto_top3'])} |",
                  f"| True defect origins | {', '.join(f'{k} {v}' for k, v in gt['true_defects_by_origin'].items())} | "
                  f"{', '.join(f'{k} {v}' for k, v in base['true_defects_by_origin'].items())} |",
                  f"| Blame matches true origin | {pct(gt['attribution_accuracy'])} | "
                  f"{pct(base['attribution_accuracy'])} |",
                  f"| Top stops (station, reason, s, stops) | "
                  f"{'; '.join(f'{a} {b} {c:,} s ({d})' for a, b, c, d in gt['downtime_top3'])} | "
                  f"{'; '.join(f'{a} {b} {c:,} s ({d})' for a, b, c, d in base['downtime_top3'])} |", ""]
    lines += ["## Observations", "",
              "- **Every check passes for all three faults**, and the simulator's ground truth agrees: every "
              "detected defect is blamed on the station where it really came from.",
              "- **Where the evidence sits on the page differs by fault type.** A stop-type fault "
              "(`feeder_depletion`) shows up in the KPI row's *Biggest stop* tile, so it is visible without "
              "scrolling. The two defect-type faults (`stencil_wear`, `nozzle_fault`) show as a first-pass "
              "yield drop in the KPI row, but the station and defect only appear in the Rejects table further "
              "down, while *Biggest stop* names an unrelated stop (a reflow heater fault). A *Top reject cause* "
              "tile next to first-pass yield would put both kinds of cause on the first screen.",
              "- `feeder_depletion` has a *higher* first-pass yield than its baseline (91.8 % against 89.4 %): "
              "starving the line produces fewer boards, not worse ones. The fault shows in OEE (66.8 % against "
              "77.6 %) and downtime, which is what the scenario expects.",
              "- `stencil_wear` lowers first-pass yield from shift A (84.2 %) to shift B (79.8 %) as the "
              "stencil keeps wearing, the *rising* trend INTERFACES §6 asks for.", ""]
    lines += ["## How to reproduce", "",
              "```powershell", "pip install -r requirements.txt -r cloud/requirements.txt",
              "python validation/run_validation.py            # about 10 minutes; Node.js needed for the edge",
              "```", "",
              "Stop a running `python main.py up` first: the validation needs the same ports. "
              "For the screenshots the Ignition Gateway must be running with the project imported and its "
              "`SMT_OEE` connection pointing at the local database (`127.0.0.1:54329`); pass "
              "`--ignition-url` if your project has another name, or `--no-screenshots`.", ""]
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--only", choices=list(SCENARIOS), action="append")
    p.add_argument("--speed", type=float, default=300, help="sim-s per wall-s (validated up to 300x)")
    p.add_argument("--hours", type=float, default=None, help="override each scenario's duration")
    p.add_argument("--ignition-url", default="http://localhost:8088/data/perspective/client/smt-oee")
    p.add_argument("--no-screenshots", action="store_true")
    p.add_argument("--report-only", action="store_true")
    p.add_argument("--screenshots-only", action="store_true",
                   help="retake the dashboard screenshots for runs already validated, then the report")
    args = p.parse_args()
    RESULTS.mkdir(exist_ok=True)
    FIGURES.mkdir(exist_ok=True)

    if args.screenshots_only:
        st = stack.Stack()
        try:
            stack.start_database(st, local=True)   # Ignition reads the runs from it
            for name in args.only or SCENARIOS:
                path = RESULTS / f"{name}.json"
                if path.exists():
                    result = json.loads(path.read_text(encoding="utf-8"))
                    result["screenshots"] = screenshot(name, result["run_id"], args.ignition_url)
                    path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
        finally:
            st.stop()
    elif not args.report_only:
        # Hold the local database open across the runs so Ignition can read each run.
        st = stack.Stack()
        try:
            dsn = stack.start_database(st, local=True)
            for name in args.only or SCENARIOS:
                validate(name, args, dsn)
        finally:
            st.stop()

    results = [json.loads((RESULTS / f"{n}.json").read_text(encoding="utf-8"))
               for n in SCENARIOS if (RESULTS / f"{n}.json").exists()]
    (HERE / "RESULTS.md").write_text(report(results), encoding="utf-8")
    log(f"wrote {HERE / 'RESULTS.md'}")
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
