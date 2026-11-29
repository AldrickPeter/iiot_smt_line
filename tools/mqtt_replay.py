"""Publish a simulator run's I3 messages, skipping L2 and L3.

    python tools/mqtt_replay.py --scenario nozzle_fault --seed 1 --hours 1 \
        --epoch 2026-10-21T06:00:00Z --host localhost --port 8883 --ca certs/ca.crt \
        --user replay --password ... [--speed 60]

The messages are exactly `run_oracle(...).i3_messages`, so L4 gets real,
contract-correct input from day 1 (ARCHITECTURE.md §5). `--speed N` paces
them at N x real time by sim_time_s; `--speed 0` (default) sends them as fast
as possible. `--shuffle` and `--duplicate` are for idempotency tests.

`--to-db` writes straight into the database ($DATABASE_URL, or cloud/.env)
through cloud.ingest.store instead of a broker, for working without
Mosquitto; `--dsn` does the same for an explicit connection string.
"""

from __future__ import annotations

import argparse
import json
import random
import ssl
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.oracle import run_oracle  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def topic_options(topic: str) -> tuple[int, bool]:
    """(QoS, retain) per INTERFACES.md §4.2."""
    tail = topic.rsplit("/", 1)[-1]
    if tail == "buffers":
        return 0, False
    return 1, tail in ("state", "run") or topic.endswith("edge/status")


def build_messages(args) -> tuple[str, list[tuple[str, dict]]]:
    epoch = datetime.fromisoformat(args.epoch.replace("Z", "+00:00")) if args.epoch else None
    factory = str(ROOT / "config" / "factory.yaml") if args.factory else None
    result = run_oracle(seed=args.seed, scenario=args.scenario, hours=args.hours,
                        factory_config=factory, epoch=epoch, speed_factor=args.speed or 60.0)
    msgs = list(result.i3_messages)
    if args.duplicate:
        msgs = msgs + msgs
    if args.shuffle:
        random.Random(0).shuffle(msgs)
    return result.run_id, msgs


def replay_to_db(dsn: str, msgs) -> dict:
    import psycopg

    from cloud.ingest.db import apply_schema
    from cloud.ingest.store import store_message
    from cloud.seed.master import seed_defaults, seed_for_run
    stats = {"inserted": 0, "duplicate": 0, "rejected": 0}
    with psycopg.connect(dsn) as conn:
        apply_schema(conn)
        seed_defaults(conn)
        for topic, payload in msgs:
            stats[store_message(conn, topic, payload, on_run=seed_for_run)] += 1
        conn.commit()
    return stats


def replay_to_broker(args, msgs) -> int:
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=args.client_id)
    if args.user:
        client.username_pw_set(args.user, args.password)
    if args.ca:
        client.tls_set(ca_certs=args.ca, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    client.connect(args.host, args.port)
    client.loop_start()
    start = time.monotonic()
    sent = 0
    for topic, payload in msgs:
        if args.speed:
            wait = payload.get("sim_time_s", 0) / args.speed - (time.monotonic() - start)
            if wait > 0:
                time.sleep(wait)
        qos, retain = topic_options(topic)
        client.publish(topic, json.dumps(payload), qos=qos, retain=retain).wait_for_publish()
        sent += 1
    client.loop_stop()
    client.disconnect()
    return sent


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--scenario", default=None)
    p.add_argument("--factory", action="store_true", help="both lines from config/factory.yaml")
    p.add_argument("--hours", type=float, default=1.0)
    p.add_argument("--epoch", default=None, help="ISO time of sim t=0, default today 06:00Z")
    p.add_argument("--speed", type=float, default=0.0, help="x real time; 0 = unpaced")
    p.add_argument("--shuffle", action="store_true")
    p.add_argument("--duplicate", action="store_true")
    p.add_argument("--host", default="localhost")
    p.add_argument("--port", type=int, default=8883)
    p.add_argument("--ca", default=None, help="CA certificate; omit for a plain (non-TLS) broker")
    p.add_argument("--user", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--client-id", default="replay")
    p.add_argument("--dsn", default=None, help="store straight into this database instead of MQTT")
    p.add_argument("--to-db", action="store_true", help="store straight into $DATABASE_URL instead of MQTT")
    args = p.parse_args()

    run_id, msgs = build_messages(args)
    if args.dsn or args.to_db:
        from cloud.ingest.db import dsn_from_env, require_tls
        print(f"{run_id}: {replay_to_db(require_tls(args.dsn) if args.dsn else dsn_from_env(), msgs)}")
    else:
        print(f"{run_id}: published {replay_to_broker(args, msgs)} messages to {args.host}:{args.port}")


if __name__ == "__main__":
    main()
