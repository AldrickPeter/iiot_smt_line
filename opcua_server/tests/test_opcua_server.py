"""L2 tests (docs/TESTING.md §4): a real asyncua client against the server.

The server runs in-process, unpaced (speed 0), on a free port. What a client
receives must equal tools/oracle.py's expected I2 output for the same seed.
"""

import asyncio
import csv
import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema
import pytest
from asyncua import Client, ua

from opcua_server.__main__ import build_factory
from opcua_server.server import NAMESPACE_URI, RunInfo, SmtOpcUaServer
from opcua_server.streams import LineStream
from smt_sim.events import StationState
from tools.oracle import make_run_id, run_oracle

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
EPOCH = datetime(2026, 10, 21, 6, 0, tzinfo=timezone.utc)
STATIONS = ["printer", "spi", "pnp", "reflow", "aoi", "ict"]
BUFFERS = ["buf_printer_spi", "buf_spi_pnp", "buf_pnp_reflow", "buf_reflow_aoi", "buf_aoi_ict"]
CSV_TYPES = {"String": ua.VariantType.String, "DateTime": ua.VariantType.DateTime,
             "Double": ua.VariantType.Double, "UInt32": ua.VariantType.UInt32}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def schema(name: str) -> dict:
    return json.loads((CONTRACTS / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))


class Collector:
    """Subscription handler: keeps every LastEvent / LastBoard it is sent, per line."""

    def __init__(self, node_to_key: dict) -> None:
        self.node_to_key = node_to_key
        self.received: dict[tuple[str, str], list[dict]] = {k: [] for k in node_to_key.values()}

    def datachange_notification(self, node, val, data) -> None:
        if val:   # the initial "" before the first event
            self.received[self.node_to_key[node.nodeid]].append(json.loads(val))


async def start_server(seed, scenario=None, factory_config=None):
    factory = build_factory(seed, scenario, factory_config)
    port = free_port()
    server = SmtOpcUaServer(factory, RunInfo(make_run_id(EPOCH, seed, scenario), EPOCH, scenario),
                            f"opc.tcp://127.0.0.1:{port}/smt/", speed=0)
    await server.init()
    await server.start()
    return server, f"opc.tcp://127.0.0.1:{port}/smt/"


async def stream_run(seed, hours, scenario=None, factory_config=None):
    """Subscribe like L3 must (samplingInterval 0, queue 1000), run, collect everything."""
    server, url = await start_server(seed, scenario, factory_config)
    try:
        async with Client(url) as client:
            ns = await client.get_namespace_index(NAMESPACE_URI)
            keys = {}
            for line in server.factory.lines:
                for stream in ("LastEvent", "LastBoard"):
                    keys[ua.NodeId(f"{line}.Stream.{stream}", ns)] = (line, stream)
            collector = Collector(keys)
            sub = await client.create_subscription(
                ua.CreateSubscriptionParameters(RequestedPublishingInterval=50, RequestedMaxKeepAliveCount=100,
                                                RequestedLifetimeCount=1000, MaxNotificationsPerPublish=0),
                collector)
            await sub.subscribe_data_change([client.get_node(n) for n in keys], queuesize=1000,
                                            sampling_interval=0)
            await server.run(hours * 3600)
            # Wait until the last seq of every stream has arrived.
            for _ in range(400):
                done = True
                for (line, s), got in collector.received.items():
                    seq_node = "EventSeq" if s == "LastEvent" else "BoardSeq"
                    want = server._last[f"{line}.Stream.{seq_node}"]
                    if (got[-1]["seq"] if got else 0) < want:
                        done = False
                if done:
                    break
                await asyncio.sleep(0.05)
            return server, collector.received
    finally:
        await server.stop()


@pytest.fixture(scope="module")
def nozzle_run():
    return asyncio.run(stream_run(seed=1, hours=1, scenario="nozzle_fault"))


# ---- streams equal the oracle -----------------------------------------------------


def test_streams_match_oracle_single_line(nozzle_run):
    _, received = nozzle_run
    oracle = run_oracle(seed=1, scenario="nozzle_fault", hours=1, epoch=EPOCH)
    assert received[("line1", "LastEvent")] == oracle.i2_events["line1"]
    assert received[("line1", "LastBoard")] == oracle.i2_boards["line1"]
    assert len(oracle.i2_events["line1"]) > 100 and len(oracle.i2_boards["line1"]) > 20


def test_stream_seq_has_no_gaps(nozzle_run):
    _, received = nozzle_run
    for items in received.values():
        assert [x["seq"] for x in items] == list(range(1, len(items) + 1))


def test_stream_payloads_validate_against_schemas(nozzle_run):
    _, received = nozzle_run
    event_schema, board_schema = schema("opcua_last_event"), schema("opcua_last_board")
    for (_, stream), items in received.items():
        for item in items:
            jsonschema.validate(item, event_schema if stream == "LastEvent" else board_schema)
            assert "true_defects" not in item


def test_streams_match_oracle_factory():
    _, received = asyncio.run(stream_run(seed=3, hours=0.5, factory_config="config/factory.yaml"))
    oracle = run_oracle(seed=3, hours=0.5, factory_config="config/factory.yaml", epoch=EPOCH)
    assert set(oracle.i2_events) == {"line1", "line2"}
    for line in oracle.i2_events:
        assert received[(line, "LastEvent")] == oracle.i2_events[line]
        assert received[(line, "LastBoard")] == oracle.i2_boards[line]


# ---- address space -----------------------------------------------------------------


def contract_paths(lines: list[str], extra: dict[str, list[str]]) -> list[tuple[str, str]]:
    """Expand contracts/opcua_nodes.csv into concrete (path, type) pairs."""
    out = []
    with open(CONTRACTS / "opcua_nodes.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            path, dtype = row["path"], row["data_type"]
            if "<tag>" in path:
                for line in lines:
                    for station, tags in extra.items():
                        out += [(f"{line}.{station}.Extra.{t}", "any") for t in tags]
                continue
            for line in (lines if "<line>" in path else [None]):
                p = path.replace("<line>", line) if line else path
                if "<station>" in p:
                    out += [(p.replace("<station>", s), dtype) for s in STATIONS]
                elif "<buffer>" in p:
                    out += [(p.replace("<buffer>", b), dtype) for b in BUFFERS]
                else:
                    out.append((p, dtype))
    return out


async def check_address_space():
    server, url = await start_server(seed=3, factory_config="config/factory.yaml")
    try:
        await server.run(120)
        async with Client(url) as client:
            namespaces = await client.get_namespace_array()
            ns = namespaces.index(NAMESPACE_URI)
            assert ns == await client.get_namespace_index(NAMESPACE_URI)
            products = ["CTRL-BOARD-A", "SENSOR-BOARD-B", "POWER-BOARD-C"]
            extra = {s: [f"parts_{p}" for p in products] for s in STATIONS}
            extra["printer"] += ["paste_g", "prints_since_wipe", "stencil_cycles"]
            extra["pnp"] += [f"slot{i}_{k}" for i in range(1, 13) for k in ("part", "qty")] + ["mispick_count"]
            extra["reflow"] += ["peak_zone_offset_c"]
            paths = contract_paths(["line1", "line2"], extra)
            assert len(paths) > 200
            for path, dtype in paths:
                node = client.get_node(ua.NodeId(path, ns))
                vt = await node.read_data_type_as_variant_type()
                if dtype in CSV_TYPES:
                    assert vt == CSV_TYPES[dtype], path
                if path.endswith(tuple(f"parts_{p}" for p in products)):
                    assert vt == ua.VariantType.UInt32, path
            # Browse path matches the string id: Objects/line1/pnp/State.
            node = await client.nodes.objects.get_child([f"{ns}:line1", f"{ns}:pnp", f"{ns}:State"])
            assert node.nodeid == ua.NodeId("line1.pnp.State", ns)
    finally:
        await server.stop()


def test_address_space_matches_contract():
    asyncio.run(check_address_space())


# ---- typed tags ----------------------------------------------------------------------


async def check_typed_tags():
    server, url = await start_server(seed=1, scenario="nozzle_fault")
    try:
        await server.run(2400)   # past the injected clog at 1800 s
        sim = server.factory.lines["line1"]
        tags = sim.get_tags()
        async with Client(url) as client:
            ns = await client.get_namespace_index(NAMESPACE_URI)

            async def read(path):
                return await client.get_node(ua.NodeId(path, ns)).read_value()

            assert await read("Run.RunId") == "20261021T0600Z-s1-nozzle_fault"
            assert await read("Run.Scenario") == "nozzle_fault"
            assert await read("Run.SpeedFactor") == 0.0
            assert _utc(await read("Run.Epoch")) == EPOCH
            assert _utc(await read("Run.SimTime")) == EPOCH + timedelta(seconds=2400)
            for st in sim.stations:
                p, t = f"line1.{st.name}", tags[st.name]
                assert await read(f"{p}.State") == t["state"]
                assert StationState(await read(f"{p}.State"))
                assert await read(f"{p}.ReasonCode") == t["reason_code"]
                assert await read(f"{p}.PartCount") == t["part_count"]
                assert await read(f"{p}.RejectCount") == t["reject_count"]
                assert await read(f"{p}.SpeedPct") == t["speed_pct"]
                assert await read(f"{p}.Product") == (st.current_product or "")
                assert await read(f"{p}.IdealCycle_s") == pytest.approx(
                    sim.ideal_cycle_time_s(st.name, st.current_product))
                last = [e for e in sim.event_log.events if e.station == st.name][-1]
                assert _utc(await read(f"{p}.StateSince")) == EPOCH + timedelta(seconds=last.sim_time_s)
                for key, value in t.items():
                    if key not in {"state", "reason_code", "part_count", "reject_count", "speed_pct"}:
                        assert await read(f"{p}.Extra.{key}") == value, key
                for product, n in st.parts_by_product.items():
                    assert await read(f"{p}.Extra.parts_{product}") == n
            for buf in sim.buffers:
                b = "buf_" + buf.name.replace("->", "_")
                assert await read(f"line1.Buffers.{b}.Level") == len(buf)
                assert await read(f"line1.Buffers.{b}.Capacity") == buf.capacity
            stream = server.streams["line1"]
            assert await read("line1.Stream.EventSeq") == stream.event_seq == len(sim.event_log)
            assert await read("line1.Stream.BoardSeq") == stream.board_seq
            last_event = json.loads(await read("line1.Stream.LastEvent"))
            assert last_event["seq"] == stream.event_seq
            # SourceTimestamp is simulation time, not the wall clock.
            dv = await client.get_node(ua.NodeId("Run.SimTime", ns)).read_data_value()
            assert _utc(dv.SourceTimestamp) == EPOCH + timedelta(seconds=2400)
    finally:
        await server.stop()


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def test_typed_tags_equal_get_tags():
    asyncio.run(check_typed_tags())


# ---- pacing --------------------------------------------------------------------------


async def check_pacing():
    factory = build_factory(1, None, None)
    server = SmtOpcUaServer(factory, RunInfo("t", EPOCH), f"opc.tcp://127.0.0.1:{free_port()}/smt/", speed=60)
    await server.init()
    await server.start()
    try:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await server.run(60)   # 60 sim-s at 60x = about 1 wall-s
        elapsed = loop.time() - t0
    finally:
        await server.stop()
    assert 0.8 < elapsed < 2.5, elapsed


def test_paced_mode_runs_at_speed_factor():
    asyncio.run(check_pacing())


# ---- L1 hooks ------------------------------------------------------------------------


def test_line_stream_without_opcua_matches_oracle():
    factory = build_factory(2, "stencil_wear", None)
    streams = {line: LineStream(line, sim, EPOCH) for line, sim in factory.lines.items()}
    events, boards = [], []
    while factory.time_s < 1800:
        t = factory.time_s
        factory.step()
        e, b = streams["line1"].collect(t)
        events += e
        boards += b
    oracle = run_oracle(seed=2, scenario="stencil_wear", hours=0.5, epoch=EPOCH)
    assert events == oracle.i2_events["line1"]
    assert boards == oracle.i2_boards["line1"]
