"""Run the SMT line simulator behind an OPC UA server (L2, contract I2).

    python -m opcua_server                                  # one line, 60x, opc.tcp://0.0.0.0:4840/smt/
    python -m opcua_server --factory                        # both lines in config/factory.yaml
    python -m opcua_server --scenario nozzle_fault --seed 1 --epoch 2026-10-21T06:00:00Z
    python -m opcua_server --speed 0 --hours 1 --wait-for-subscriber   # unpaced, for tests

Choose the line(s) the same way as tools/oracle.py, so the same arguments give
the same run (and the same run_id) as the oracle's expected output.
"""

import argparse
import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # allow running without install

from opcua_server.server import RunInfo, SmtOpcUaServer  # noqa: E402
from smt_sim import Simulator  # noqa: E402
from smt_sim.factory import DEFAULT_FACTORY_PATH, Factory  # noqa: E402
from smt_sim.scenarios import load_scenario  # noqa: E402
from tools.oracle import default_epoch, make_run_id  # noqa: E402


def build_factory(seed: int | None, scenario: str | None, factory_config: str | None) -> Factory:
    """Same choice of line(s) as tools/oracle.run_oracle()."""
    if scenario and factory_config:
        raise SystemExit("Pick --scenario (one line) or --factory, not both")
    if scenario:
        return Factory.single(load_scenario(scenario).build_simulator(seed=seed))
    if factory_config:
        return Factory.from_config(factory_config, seed=seed)
    return Factory.single(Simulator(seed=seed))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m opcua_server", description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=4840)
    parser.add_argument("--speed", type=float, default=60.0, help="sim-s per wall-s; 0 = as fast as possible")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--scenario", default=None, help="name in config/scenarios/ or a path")
    parser.add_argument("--factory", nargs="?", const=str(DEFAULT_FACTORY_PATH), default=None,
                        help="run every line in a factory file (default config/factory.yaml)")
    parser.add_argument("--epoch", default=None, help="ISO time of sim t=0, default today 06:00Z")
    parser.add_argument("--hours", type=float, default=None, help="stop the line after this; default run forever")
    parser.add_argument("--wait-for-subscriber", action="store_true",
                        help="hold at t=0 until a client monitors a Stream.LastEvent node")
    parser.add_argument("--exit-when-done", action="store_true",
                        help="with --hours: shut down when the run ends instead of serving the final values")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


async def serve(args: argparse.Namespace) -> None:
    epoch = datetime.fromisoformat(args.epoch.replace("Z", "+00:00")) if args.epoch else default_epoch()
    factory = build_factory(args.seed, args.scenario, args.factory)
    run = RunInfo(make_run_id(epoch, args.seed, args.scenario), epoch, args.scenario)
    server = SmtOpcUaServer(factory, run, f"opc.tcp://{args.host}:{args.port}/smt/", args.speed)
    await server.init()
    await server.start()
    log = logging.getLogger("opcua_server")
    log.info("Lines: %s", ", ".join(factory.lines))
    try:
        if args.wait_for_subscriber:
            log.info("Waiting for a client to subscribe to Stream.LastEvent ...")
            await server.wait_for_subscriber()
        await server.run(args.hours * 3600 if args.hours is not None else None)
        log.info("Run finished at sim time %.0f s", factory.time_s)
        if not args.exit_when_done:
            await asyncio.Event().wait()   # keep serving the final values until Ctrl+C
        else:
            await asyncio.sleep(2.0)       # give subscribers time to fetch the last notifications
    finally:
        await server.stop()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("asyncua", "asyncua.server", "asyncua.common"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
