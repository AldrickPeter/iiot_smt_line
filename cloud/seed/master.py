"""Master data for L4, seeded from the simulator's config (INTERFACES.md §5).

- ideal_cycle: ideal cycle time per (line, station, product), asked from the
  simulator itself, so it always agrees with how the line is configured.
- targets: customer orders of a line config, or an order file.

    python -m cloud.seed.master --defaults                  # line defaults (run_id '')
    python -m cloud.seed.master --run-id <id> --scenario nozzle_fault
    python -m cloud.seed.master --run-id <id> --orders config/orders/demo_order.yaml --line line1

The ingest service also calls `seed_for_run` when a new `run` message
arrives, so a replayed or live run gets its own master data automatically.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta
from pathlib import Path

import psycopg

from smt_sim import Simulator
from smt_sim.factory import Factory
from smt_sim.orders import Order, load_orders
from smt_sim.scenarios import load_scenario

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
FACTORY_CONFIG = ROOT / "config" / "factory.yaml"


def build_lines(lines: list[str] | None = None, scenario: str | None = None) -> dict[str, Simulator]:
    """The simulators a run was made from, without running them.

    Mirrors tools/oracle.run_oracle: a scenario is one line ('line1'); more
    than one line, or any line other than line1, means config/factory.yaml.
    """
    if scenario:
        return Factory.single(load_scenario(scenario).build_simulator(seed=0)).lines
    if lines and list(lines) != ["line1"]:
        return Factory.from_config(FACTORY_CONFIG, seed=0).lines
    return {"line1": Simulator(seed=0)}


def ideal_cycle_rows(sims: dict[str, Simulator]) -> list[tuple[str, str, str, float]]:
    return [(line, st.name, product, sim.ideal_cycle_time_s(st.name, product))
            for line, sim in sims.items() for st in sim.stations for product in sim.products]


def upsert_ideal_cycles(conn, rows, run_id: str = "") -> int:
    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO ideal_cycle (run_id, line, station, product, ideal_cycle_s)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (run_id, line, station, product) DO UPDATE SET ideal_cycle_s = EXCLUDED.ideal_cycle_s""",
            [(run_id, *r) for r in rows])
    return len(rows)


def upsert_targets(conn, run_id: str, line: str, orders: list[Order], epoch: datetime) -> int:
    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO targets (run_id, line, product, order_id, target_qty, due_ts)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, line, product, order_id)
            DO UPDATE SET target_qty = EXCLUDED.target_qty, due_ts = EXCLUDED.due_ts""",
            [(run_id, line, o.product, o.id, o.quantity, epoch + timedelta(seconds=o.due_s)) for o in orders])
    return len(orders)


def seed_defaults(conn) -> int:
    """Line defaults (run_id ''): line1 from default.yaml, line2 from factory.yaml."""
    sims = {"line1": Simulator(seed=0), **{k: v for k, v in build_lines(["line1", "line2"]).items()
                                           if k != "line1"}}
    return upsert_ideal_cycles(conn, ideal_cycle_rows(sims))


def seed_for_run(conn, run: dict) -> None:
    """on_run hook for the ingest: master data for a run that just started."""
    try:
        sims = build_lines(run.get("lines"), run.get("scenario"))
    except Exception as exc:   # an unknown scenario must not stop ingestion
        log.warning("no master data for run %s: %s", run["run_id"], exc)
        return
    upsert_ideal_cycles(conn, ideal_cycle_rows(sims), run["run_id"])
    epoch = run["epoch"]
    if isinstance(epoch, str):
        epoch = datetime.fromisoformat(epoch.replace("Z", "+00:00"))
    for line, sim in sims.items():
        if sim.orders:
            upsert_targets(conn, run["run_id"], line, sim.orders, epoch)


def main() -> None:
    from cloud.ingest.db import dsn_from_env
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn", default=None, help="default: $DATABASE_URL (or cloud/.env)")
    parser.add_argument("--defaults", action="store_true", help="seed line-default ideal cycles")
    parser.add_argument("--run-id")
    parser.add_argument("--scenario")
    parser.add_argument("--factory", action="store_true", help="the run used config/factory.yaml")
    parser.add_argument("--orders", help="order file to load as targets for --run-id / --line")
    parser.add_argument("--line", default="line1")
    parser.add_argument("--epoch", help="ISO epoch of the run (default: parsed from run_id)")
    args = parser.parse_args()

    from cloud.ingest.db import require_tls
    with psycopg.connect(require_tls(args.dsn) if args.dsn else dsn_from_env()) as conn:
        if args.defaults:
            print("ideal_cycle defaults:", seed_defaults(conn))
        if args.run_id:
            epoch = (datetime.fromisoformat(args.epoch.replace("Z", "+00:00")) if args.epoch else
                     conn.execute("SELECT l4_epoch_from_run_id(%s)", (args.run_id,)).fetchone()[0])
            run = {"run_id": args.run_id, "scenario": args.scenario, "epoch": epoch,
                   "lines": ["line1", "line2"] if args.factory else ["line1"]}
            if args.scenario or args.factory or not args.orders:
                seed_for_run(conn, run)
                print("ideal_cycle for", args.run_id)
            if args.orders:
                print("targets:", upsert_targets(conn, args.run_id, args.line, load_orders(args.orders), epoch))
        conn.commit()


if __name__ == "__main__":
    main()
