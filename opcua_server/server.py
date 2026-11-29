"""L2: an OPC UA server that runs the simulator and exposes it as I2.

The address space, node ids and types are fixed by docs/INTERFACES.md §3 and
contracts/opcua_nodes.csv. In short:

    Objects/Run/{RunId, Epoch, SimTime, SpeedFactor, Scenario}
    Objects/<line>/<station>/{State, ReasonCode, StateSince, Product, IdealCycle_s,
                              PartCount, RejectCount, SpeedPct, Extra/<tag>}
    Objects/<line>/Buffers/<buffer>/{Level, Capacity}
    Objects/<line>/Stream/{EventSeq, LastEvent, BoardSeq, LastBoard}

NodeIds are string ids equal to the browse path joined by dots, in the
namespace `urn:smt-line:sim`, e.g. `ns=<idx>;s=line1.pnp.State`.

Two kinds of data:
- Typed variables (live status) are refreshed once per simulated second, and
  only written when their value changed. `Run.SimTime` is written last, so a
  client that sees a new SimTime has already been sent the tags for it.
- Stream nodes are written once per event / finished board, in order, so a
  client subscribed with samplingInterval=0 and a big queue gets every one.

Every value carries its simulation time as the SourceTimestamp. The wall clock
only appears as the ServerTimestamp.

Pacing: `speed` sim-seconds per wall-second (60 = the default), or 0 to run as
fast as possible. In both modes the loop holds back while a subscriber's
notification queue is filling up, so a slow client never loses stream data.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from asyncua import Server, ua

from opcua_server.streams import LineStream
from smt_sim.factory import Factory
from tools.oracle import buffer_id

log = logging.getLogger("opcua_server")

NAMESPACE_URI = "urn:smt-line:sim"
DEFAULT_ENDPOINT = "opc.tcp://0.0.0.0:4840/smt/"

TAG_EVERY_S = 1.0            # typed variables: once per sim-second (INTERFACES §2)
YIELD_EVERY_TICKS = 20       # let the server answer clients even when running flat out
QUEUE_HIGH_WATER = 400       # pending notifications per monitored item before the loop waits
QUEUE_LOW_WATER = 50         # ... and the level it waits for
MAX_LAG_WALL_S = 5.0         # paced mode: further behind than this, re-anchor instead of racing

VT = ua.VariantType

# Extra tags a station only reports once something is loaded (the printer's stencil
# counters appear with the first stencil). INTERFACES §3 lists them, so they exist from
# the start: a client that subscribes before they appear would otherwise get
# BadNodeIdUnknown and never see them.
LATE_EXTRA_TAGS: dict[str, dict[str, Any]] = {"printer": {"prints_since_wipe": 0, "stencil_cycles": 0}}


@dataclass(frozen=True)
class RunInfo:
    run_id: str
    epoch: datetime
    scenario: str | None = None


def _variant_type(value: Any) -> VT:
    if isinstance(value, bool):
        return VT.Boolean
    if isinstance(value, int):
        return VT.Int32
    if isinstance(value, float):
        return VT.Double
    return VT.String


def _cast(value: Any, vt: VT) -> Any:
    if vt in (VT.UInt32, VT.Int32):
        return int(value)
    if vt == VT.Double:
        return float(value)
    if vt == VT.Boolean:
        return bool(value)
    if vt == VT.String:
        return "" if value is None else str(value)
    return value


class SmtOpcUaServer:
    def __init__(self, factory: Factory, run: RunInfo, endpoint: str = DEFAULT_ENDPOINT,
                 speed: float = 60.0) -> None:
        if speed < 0:
            raise ValueError("speed must be >= 0 (0 = unpaced)")
        self.factory = factory
        self.run_info = run
        self.endpoint = endpoint
        self.speed = speed
        self.server = Server()
        self.ns = 0
        self.streams = {line: LineStream(line, sim, run.epoch) for line, sim in factory.lines.items()}
        self._nodes: dict[str, tuple[ua.NodeId, VT]] = {}   # path -> (node id, type)
        self._last: dict[str, Any] = {}                     # path -> last value written
        self._state_since: dict[str, dict[str, float]] = {line: {} for line in factory.lines}
        self._ideal: dict[tuple[str, str, str], float] = {}
        self._folders: dict[str, Any] = {}
        self._next_tag_s = 0.0
        self.running = False

    # ---- set-up --------------------------------------------------------------

    async def init(self) -> None:
        await self.server.init()
        self.server.set_endpoint(self.endpoint)
        self.server.set_server_name("SMT line simulator (smt_sim)")
        self.server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        self.ns = await self.server.register_namespace(NAMESPACE_URI)
        await self._build_address_space()

    async def _folder(self, path: str) -> Any:
        if path in self._folders:
            return self._folders[path]
        parent_path, _, name = path.rpartition(".")
        parent = await self._folder(parent_path) if parent_path else self.server.nodes.objects
        folder = await parent.add_folder(ua.NodeId(path, self.ns), ua.QualifiedName(name, self.ns))
        self._folders[path] = folder
        return folder

    async def _variable(self, path: str, value: Any, vt: VT) -> None:
        parent_path, _, name = path.rpartition(".")
        parent = await self._folder(parent_path)
        value = _cast(value, vt)
        await parent.add_variable(ua.NodeId(path, self.ns), ua.QualifiedName(name, self.ns),
                                  ua.Variant(value, vt), varianttype=vt)
        self._nodes[path] = (ua.NodeId(path, self.ns), vt)
        self._last[path] = value

    async def _build_address_space(self) -> None:
        epoch = self.run_info.epoch
        await self._variable("Run.RunId", self.run_info.run_id, VT.String)
        await self._variable("Run.Epoch", epoch, VT.DateTime)
        await self._variable("Run.SimTime", epoch, VT.DateTime)
        await self._variable("Run.SpeedFactor", float(self.speed), VT.Double)
        await self._variable("Run.Scenario", self.run_info.scenario or "", VT.String)

        for line, sim in self.factory.lines.items():
            tags = sim.get_tags()
            for st in sim.stations:
                p = f"{line}.{st.name}"
                for name, vt in [("State", VT.String), ("ReasonCode", VT.String), ("StateSince", VT.DateTime),
                                 ("Product", VT.String), ("IdealCycle_s", VT.Double), ("PartCount", VT.UInt32),
                                 ("RejectCount", VT.UInt32), ("SpeedPct", VT.Double)]:
                    initial = epoch if vt == VT.DateTime else "" if vt == VT.String else 0
                    await self._variable(f"{p}.{name}", initial, vt)
                extras = {**LATE_EXTRA_TAGS.get(st.name, {}), **self._extra_tags(sim, st, tags[st.name])}
                for key, value in extras.items():
                    vt = VT.UInt32 if key.startswith("parts_") else _variant_type(value)
                    await self._variable(f"{p}.Extra.{key}", value, vt)
            for buf in sim.buffers:
                p = f"{line}.Buffers.{buffer_id(buf.name)}"
                await self._variable(f"{p}.Level", len(buf), VT.UInt32)
                await self._variable(f"{p}.Capacity", buf.capacity, VT.UInt32)
            await self._variable(f"{line}.Stream.EventSeq", 0, VT.UInt32)
            await self._variable(f"{line}.Stream.LastEvent", "", VT.String)
            await self._variable(f"{line}.Stream.BoardSeq", 0, VT.UInt32)
            await self._variable(f"{line}.Stream.LastBoard", "", VT.String)

    @staticmethod
    def _extra_tags(sim, station, tags: dict[str, Any]) -> dict[str, Any]:
        standard = {"state", "reason_code", "part_count", "reject_count", "speed_pct"}
        extra = {k: v for k, v in tags.items() if k not in standard}
        for product in sim.products:
            extra[f"parts_{product}"] = station.parts_by_product.get(product, 0)
        return extra

    # ---- writing -------------------------------------------------------------

    async def _write(self, path: str, value: Any, sim_time_s: float, force: bool = False) -> None:
        if path not in self._nodes:   # a station tag that did not exist at start
            await self._variable(path, value, _variant_type(value))
        node_id, vt = self._nodes[path]
        value = _cast(value, vt)
        if not force and self._last.get(path) == value:
            return
        self._last[path] = value
        dv = ua.DataValue(Value=ua.Variant(value, vt),
                          SourceTimestamp=self.run_info.epoch + timedelta(seconds=sim_time_s),
                          ServerTimestamp=datetime.now(timezone.utc))
        await self.server.write_attribute_value(node_id, dv)

    async def _write_tags(self, now_s: float) -> None:
        epoch = self.run_info.epoch
        for line, sim in self.factory.lines.items():
            tags = sim.get_tags()
            since = self._state_since[line]
            for st in sim.stations:
                p, t = f"{line}.{st.name}", tags[st.name]
                product = st.current_product or ""
                await self._write(f"{p}.State", t["state"], now_s)
                await self._write(f"{p}.ReasonCode", t["reason_code"], now_s)
                await self._write(f"{p}.StateSince", epoch + timedelta(seconds=since.get(st.name, 0.0)), now_s)
                await self._write(f"{p}.Product", product, now_s)
                await self._write(f"{p}.IdealCycle_s", self._ideal_cycle(line, st.name, product), now_s)
                await self._write(f"{p}.PartCount", t["part_count"], now_s)
                await self._write(f"{p}.RejectCount", t["reject_count"], now_s)
                await self._write(f"{p}.SpeedPct", t["speed_pct"], now_s)
                for key, value in self._extra_tags(sim, st, t).items():
                    await self._write(f"{p}.Extra.{key}", value, now_s)
            for buf in sim.buffers:
                await self._write(f"{line}.Buffers.{buffer_id(buf.name)}.Level", len(buf), now_s)
        await self._write("Run.SimTime", epoch + timedelta(seconds=now_s), now_s)

    def _ideal_cycle(self, line: str, station: str, product: str) -> float:
        if not product:
            return 0.0
        key = (line, station, product)
        if key not in self._ideal:
            self._ideal[key] = self.factory.lines[line].ideal_cycle_time_s(station, product)
        return self._ideal[key]

    # ---- running -------------------------------------------------------------

    async def start(self) -> None:
        """Start serving. The simulator stays at t=0 until `run()` is called."""
        await self.server.start()
        await self._write_tags(self.factory.time_s)
        self._next_tag_s = self.factory.time_s + TAG_EVERY_S
        log.info("OPC UA server on %s (ns=%d %s), run %s, speed %s", self.endpoint, self.ns,
                 NAMESPACE_URI, self.run_info.run_id, self.speed or "unpaced")

    async def stop(self) -> None:
        self.running = False
        await self.server.stop()

    async def tick(self) -> None:
        """Advance every line by one tick and publish what happened."""
        tick_time_s = self.factory.time_s
        self.factory.step()
        now_s = self.factory.time_s
        for line, stream in self.streams.items():
            events, boards = stream.collect(tick_time_s)
            for e in events:
                self._state_since[line][e["station"]] = e["sim_time_s"]
                await self._write(f"{line}.Stream.LastEvent", _json(e), e["sim_time_s"], force=True)
            if events:
                await self._write(f"{line}.Stream.EventSeq", stream.event_seq, now_s)
            for b in boards:
                await self._write(f"{line}.Stream.LastBoard", _json(b), b["sim_time_s"], force=True)
            if boards:
                await self._write(f"{line}.Stream.BoardSeq", stream.board_seq, now_s)
        if now_s >= self._next_tag_s - 1e-9:
            await self._write_tags(now_s)
            self._next_tag_s += TAG_EVERY_S

    async def run(self, until_s: float | None = None) -> None:
        """Run the line until sim time `until_s` (or forever), paced by `speed`."""
        self.running = True
        anchor_wall, anchor_sim = time.perf_counter(), self.factory.time_s
        ticks = 0
        while self.running and (until_s is None or self.factory.time_s < until_s - 1e-9):
            if self.speed > 0:
                due_s = anchor_sim + (time.perf_counter() - anchor_wall) * self.speed
                ahead_s = self.factory.time_s - due_s
                if ahead_s >= 0:
                    await asyncio.sleep(min(max(ahead_s / self.speed, 0.001), 0.05))
                    continue
                if -ahead_s / self.speed > MAX_LAG_WALL_S:
                    log.warning("Running %.1f wall-s behind %gx; re-anchoring", -ahead_s / self.speed, self.speed)
                    anchor_wall, anchor_sim = time.perf_counter(), self.factory.time_s
            await self.tick()
            ticks += 1
            if ticks % YIELD_EVERY_TICKS == 0:
                await asyncio.sleep(0)
            if self._max_pending() >= QUEUE_HIGH_WATER:
                waited = await self._wait_for_subscribers()
                if self.speed > 0:   # don't race to catch up after a stall
                    anchor_wall, anchor_sim = time.perf_counter(), self.factory.time_s
                if waited > 1.0:
                    log.warning("Paused %.1f s for a slow OPC UA subscriber", waited)
        self.running = False

    def _max_pending(self) -> int:
        """Longest queue of notifications not yet sent to any client."""
        subs = self.server.iserver.subscription_service.subscriptions.values()
        return max((len(q) for sub in subs for q in sub._triggered_datachanges.values()), default=0)

    async def _wait_for_subscribers(self) -> float:
        start = time.perf_counter()
        while self.running and self._max_pending() > QUEUE_LOW_WATER:
            await asyncio.sleep(0.005)
        return time.perf_counter() - start

    async def wait_for_subscriber(self, poll_s: float = 0.2, settle_s: float = 1.0) -> None:
        """Block until some client monitors a `Stream.LastEvent` node, then `settle_s` more.

        A client creates its monitored items one at a time; the extra second lets it
        finish (the other lines' streams, typed tags) before the line starts moving.
        """
        wanted = {self._nodes[f"{line}.Stream.LastEvent"][0] for line in self.factory.lines}
        while True:
            for sub in self.server.iserver.subscription_service.subscriptions.values():
                for item in sub.monitored_item_srv._monitored_items.values():
                    if item.read_value_id.NodeId in wanted:
                        await asyncio.sleep(settle_s)
                        return
            await asyncio.sleep(poll_s)


def _json(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))
