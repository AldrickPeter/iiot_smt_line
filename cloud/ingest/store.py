"""Store one I3 MQTT message in the L4 database.

    store_message(conn, topic, payload)   -> "inserted" | "duplicate" | "rejected"

Every insert uses ON CONFLICT DO NOTHING on the deterministic msg_id, so the
edge may resend freely and a replay changes nothing (INTERFACES.md §4.3).
Messages that fail their JSON Schema, or come on an unknown topic, are kept in
`rejected_messages` instead of being dropped silently.

The ingest normalises two things on the way in (INTERFACES.md §1.3):
- `category` is recomputed from `state`, so every row uses one classification;
- a stop state without a reason code is stored as `UNKNOWN`.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "contracts" / "schemas"

CATEGORY = {
    "RUNNING": "productive",
    "STARVED": "external", "BLOCKED": "external",
    "DOWN": "own_loss", "STARVED_MATERIAL": "own_loss", "SETUP": "own_loss",
    "PM": "planned",
}
STOP_CATEGORIES = {"own_loss", "planned"}

# topic tail -> schema name
SCHEMA_FOR = {"state": "mqtt_state", "interval": "mqtt_interval", "counts": "mqtt_counts",
              "board": "mqtt_board", "buffers": "mqtt_buffers", "run": "mqtt_run",
              "edge/status": "mqtt_edge_status"}


class RejectedMessage(ValueError):
    pass


@lru_cache(maxsize=None)
def _validator(name: str) -> jsonschema.Draft202012Validator | None:
    path = SCHEMAS / f"{name}.schema.json"
    if not path.exists():   # e.g. a deployment that ships without contracts/
        return None
    return jsonschema.Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def parse_topic(topic: str) -> tuple[str, str, str | None, str | None]:
    """'smt/v1/lab/line1/pnp/state' -> ('state', 'lab', 'line1', 'pnp')."""
    parts = topic.split("/")
    if len(parts) < 4 or parts[0] != "smt" or parts[1] != "v1":
        raise RejectedMessage(f"not an smt/v1 topic: {topic}")
    site, rest = parts[2], parts[3:]
    if rest == ["run"]:
        return "run", site, None, None
    if rest == ["edge", "status"]:
        return "edge/status", site, None, None
    if len(rest) == 2 and rest[1] in ("board", "buffers"):
        return rest[1], site, rest[0], None
    if len(rest) == 3 and rest[2] in ("state", "interval", "counts"):
        return rest[2], site, rest[0], rest[1]
    raise RejectedMessage(f"unknown topic: {topic}")


def _reason(state: str, reason_code: str | None) -> str | None:
    if not reason_code and CATEGORY[state] in STOP_CATEGORIES:
        return "UNKNOWN"
    return reason_code or None


def _seq(msg_id: str) -> int:
    return int(msg_id.rsplit("/", 1)[-1])


def _insert(conn, sql: str, params: dict[str, Any]) -> bool:
    return conn.execute(sql, params).rowcount > 0


def store_message(conn, topic: str, payload: dict | str | bytes, on_run=None) -> str:
    """Validate and store one message. Does not commit; the caller does.

    `on_run(conn, row)` is called once when a new run is first stored, e.g. to
    seed master data for it (see cloud.seed.master).
    """
    try:
        if isinstance(payload, (bytes, str)):
            payload = json.loads(payload)
        kind, site, line, station = parse_topic(topic)
        validator = _validator(SCHEMA_FOR[kind])
        if validator is not None:
            errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
            if errors:
                raise RejectedMessage("; ".join(f"{list(e.path)}: {e.message}" for e in errors[:5]))
        if line is not None and payload.get("line", line) != line:
            raise RejectedMessage(f"topic line {line} != payload line {payload.get('line')}")
        if station is not None and payload.get("station", station) != station:
            raise RejectedMessage(f"topic station {station} != payload station {payload.get('station')}")
        inserted = _STORE[kind](conn, payload, site, line, station, on_run)
        if inserted and line is not None:
            conn.execute("""
                INSERT INTO run_clock (run_id, line, end_s) VALUES (%s, %s, %s)
                ON CONFLICT (run_id, line) DO UPDATE SET end_s = GREATEST(run_clock.end_s, EXCLUDED.end_s)""",
                (payload["run_id"], line, payload["sim_time_s"]))
        return "inserted" if inserted else "duplicate"
    except (RejectedMessage, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        log.warning("rejected message on %s: %s", topic, exc)
        text = payload if isinstance(payload, str) else (
            payload.decode("utf-8", "replace") if isinstance(payload, bytes) else json.dumps(payload))
        conn.execute("INSERT INTO rejected_messages (topic, payload, error) VALUES (%s, %s, %s)",
                     (topic, text, str(exc)))
        return "rejected"


def _store_run(conn, p, site, line, station, on_run) -> bool:
    row = {"run_id": p["run_id"], "msg_id": p["msg_id"], "site": site, "epoch": p["epoch"],
           "speed_factor": p.get("speed_factor"), "seed": p.get("seed"), "scenario": p.get("scenario"),
           "lines": list(p.get("lines") or [])}
    inserted = _insert(conn, """
        INSERT INTO runs (run_id, msg_id, site, epoch, speed_factor, seed, scenario, lines)
        VALUES (%(run_id)s, %(msg_id)s, %(site)s, %(epoch)s, %(speed_factor)s, %(seed)s, %(scenario)s, %(lines)s)
        ON CONFLICT (run_id) DO NOTHING""", row)
    if inserted and on_run is not None:
        on_run(conn, row)
    return inserted


def _store_state(conn, p, site, line, station, on_run) -> bool:
    state = p["state"]
    return _insert(conn, """
        INSERT INTO state_events (msg_id, ts, sim_time_s, run_id, site, line, station, seq,
                                  state, reason_code, category, product)
        VALUES (%(msg_id)s, %(ts)s, %(sim_time_s)s, %(run_id)s, %(site)s, %(line)s, %(station)s, %(seq)s,
                %(state)s, %(reason_code)s, %(category)s, %(product)s)
        ON CONFLICT DO NOTHING""",
        {**_env(p, site), "line": line, "station": station, "seq": _seq(p["msg_id"]), "state": state,
         "reason_code": _reason(state, p.get("reason_code")), "category": CATEGORY[state],
         "product": p.get("product")})


def _store_interval(conn, p, site, line, station, on_run) -> bool:
    state = p["state"]
    return _insert(conn, """
        INSERT INTO intervals (msg_id, ts, sim_time_s, run_id, site, line, station, open_seq, state,
                               reason_code, category, start_ts, end_ts, start_s, duration_s, product)
        VALUES (%(msg_id)s, %(ts)s, %(sim_time_s)s, %(run_id)s, %(site)s, %(line)s, %(station)s, %(seq)s,
                %(state)s, %(reason_code)s, %(category)s, %(start)s, %(end)s, %(start_s)s, %(duration_s)s,
                %(product)s)
        ON CONFLICT DO NOTHING""",
        {**_env(p, site), "line": line, "station": station, "seq": _seq(p["msg_id"]), "state": state,
         "reason_code": _reason(state, p.get("reason_code")), "category": CATEGORY[state],
         "start": p["start"], "end": p["end"], "start_s": p["sim_time_s"] - p["duration_s"],
         "duration_s": p["duration_s"], "product": p.get("product")})


def _store_counts(conn, p, site, line, station, on_run) -> bool:
    return _insert(conn, """
        INSERT INTO station_counts (msg_id, ts, sim_time_s, run_id, site, line, station, part_count,
                                    reject_count, part_count_by_product, speed_pct, extra)
        VALUES (%(msg_id)s, %(ts)s, %(sim_time_s)s, %(run_id)s, %(site)s, %(line)s, %(station)s,
                %(part_count)s, %(reject_count)s, %(by_product)s, %(speed_pct)s, %(extra)s)
        ON CONFLICT DO NOTHING""",
        {**_env(p, site), "line": line, "station": station, "part_count": p["part_count"],
         "reject_count": p["reject_count"], "by_product": Jsonb(p.get("part_count_by_product") or {}),
         "speed_pct": p.get("speed_pct"), "extra": Jsonb(p.get("extra") or {})})


def _store_board(conn, p, site, line, station, on_run) -> bool:
    return _insert(conn, """
        INSERT INTO boards (msg_id, ts, sim_time_s, run_id, site, line, serial, product, disposition,
                            rejected_at, detected_defects, false_calls, order_id)
        VALUES (%(msg_id)s, %(ts)s, %(sim_time_s)s, %(run_id)s, %(site)s, %(line)s, %(serial)s, %(product)s,
                %(disposition)s, %(rejected_at)s, %(detected)s, %(false_calls)s, %(order_id)s)
        ON CONFLICT DO NOTHING""",
        {**_env(p, site), "line": line, "serial": p["serial"], "product": p["product"],
         "disposition": p["disposition"], "rejected_at": p.get("rejected_at"),
         "detected": Jsonb(p.get("detected_defects") or []), "false_calls": Jsonb(p.get("false_calls") or []),
         "order_id": p.get("order_id")})


def _store_buffers(conn, p, site, line, station, on_run) -> bool:
    return _insert(conn, """
        INSERT INTO buffer_snapshots (msg_id, ts, sim_time_s, run_id, site, line, levels, capacity)
        VALUES (%(msg_id)s, %(ts)s, %(sim_time_s)s, %(run_id)s, %(site)s, %(line)s, %(levels)s, %(capacity)s)
        ON CONFLICT DO NOTHING""",
        {**_env(p, site), "line": line, "levels": Jsonb(p["levels"]), "capacity": p.get("capacity")})


def _store_edge_status(conn, p, site, line, station, on_run) -> bool:
    # Latest status wins; an LWT carries only {"v":1,"online":false}, so keep the old counters.
    return _insert(conn, """
        INSERT INTO edge_status (site, online, wall_ts, queued, event_seq_gaps, opcua_connected, received_at)
        VALUES (%(site)s, %(online)s, %(wall_ts)s, %(queued)s, %(gaps)s, %(opcua)s, now())
        ON CONFLICT (site) DO UPDATE SET
            online = EXCLUDED.online,
            wall_ts = COALESCE(EXCLUDED.wall_ts, edge_status.wall_ts),
            queued = COALESCE(EXCLUDED.queued, edge_status.queued),
            event_seq_gaps = COALESCE(EXCLUDED.event_seq_gaps, edge_status.event_seq_gaps),
            opcua_connected = COALESCE(EXCLUDED.opcua_connected, edge_status.opcua_connected),
            received_at = now()""",
        {"site": site, "online": p["online"], "wall_ts": p.get("wall_ts"), "queued": p.get("queued"),
         "gaps": p.get("event_seq_gaps"), "opcua": p.get("opcua_connected")})


def _env(p: dict, site: str) -> dict:
    return {"msg_id": p["msg_id"], "ts": p["ts"], "sim_time_s": p["sim_time_s"], "run_id": p["run_id"],
            "site": site}


_STORE = {"run": _store_run, "state": _store_state, "interval": _store_interval, "counts": _store_counts,
          "board": _store_board, "buffers": _store_buffers, "edge/status": _store_edge_status}
