# L2 OPC UA server

This folder is the L2 layer: a Python [`asyncua`](https://github.com/FreeOpcUa/opcua-asyncio)
server that runs `smt_sim` in-process (contract I1) and exposes it as the I2
address space in [docs/INTERFACES.md §3](../docs/INTERFACES.md). The Node-RED edge
(`edge/`) subscribes to it.

## Run it

```bash
pip install -r requirements.txt
python -m opcua_server --factory                    # both lines, 60x, opc.tcp://0.0.0.0:4840/smt/
python -m opcua_server                              # one line (set EDGE_LINES=line1 for the edge)
python -m opcua_server --scenario nozzle_fault --seed 1 --epoch 2026-10-21T06:00:00Z
python -m opcua_server --factory --speed 0 --hours 1 --wait-for-subscriber --exit-when-done
```

| Option | Meaning |
|---|---|
| `--factory [path]` / `--scenario NAME` / neither | The same choice of lines as `tools/oracle.py`, so the same arguments give the same run and the same `run_id` |
| `--seed`, `--epoch` | Seed and sim t=0. Pass a fixed epoch whenever you compare with the oracle |
| `--speed` | Sim-seconds per wall-second, default 60. `0` runs as fast as the subscribers can take it |
| `--hours` | Stop the line after this much sim time. The server keeps serving the final values unless `--exit-when-done` |
| `--wait-for-subscriber` | Hold at t=0 until a client monitors a `Stream.LastEvent` node, plus 1 s for it to finish subscribing, so the client gets the stream from `seq` 1 |
| `--host`, `--port` | Default `0.0.0.0:4840`. The endpoint path is always `/smt/` |

Browse it with UaExpert at `opc.tcp://localhost:4840/smt/`, security `None`.

## What it publishes

- **Namespace** `urn:smt-line:sim`. Node ids are string ids equal to the
  browse path joined by dots (`ns=<idx>;s=line1.pnp.State`). Every node in
  `contracts/opcua_nodes.csv` exists with the listed type; `Extra/` holds every
  station-specific tag from `get_tags()` (ints as Int32, floats as Double,
  strings as String) plus `parts_<PRODUCT>` (UInt32) for each product.
- **Typed variables** are refreshed once per simulated second and only written
  when they change. `Run.SimTime` is written last in each refresh.
- **Stream nodes**: `LastEvent` is written once for every state change and
  `LastBoard` once for every board that reaches the line exit or a reject
  bin, in order, as compact JSON. `EventSeq` / `BoardSeq` hold the latest
  `seq`. The JSON equals `run_oracle(...).i2_events` / `i2_boards` exactly.
- **Timestamps**: every value's SourceTimestamp is `epoch + sim_time_s`.
  The wall clock only appears as the ServerTimestamp.

## Not losing stream data

asyncua drops the oldest notification once a monitored item's queue is full.
Clients must subscribe to the stream nodes with `samplingInterval = 0` and
`queueSize >= 1000` (INTERFACES §3). On top of that, the run loop watches the
server's pending notification queues and pauses the simulation while any of
them is above 400 entries, both paced and unpaced. A slow subscriber therefore
slows the line down rather than missing events. At 60x the queues never get
near that limit; in unpaced mode this is what keeps the speed-0 tests lossless.

A client that subscribes after the run has started gets only what happens
from then on. Start the server with `--wait-for-subscriber` when the full
stream matters.

Extra tags that a station only reports once something is loaded (the printer's
`prints_since_wipe` and `stencil_cycles` arrive with the first stencil) are
created at start with value 0. A client can therefore subscribe to every
`Extra/` tag in INTERFACES §3 before the line runs.

## L1 additions

Two small hooks in `smt_sim` (ARCHITECTURE §4), tested in `tests/test_l1_hooks.py`:

- `EventLog.add_listener(fn)`: called for every event recorded afterwards.
  The initial state of each station is logged while the line is built, so
  `LineStream` takes those from `event_log.events` and sends them with the
  first tick, exactly as the oracle does.
- `Simulator.add_board_listener(fn)`: called once per board arriving at the
  line exit or a reject bin. It chains onto any listener already there, such
  as order tracking.

The product, ideal-cycle and per-product tags are read straight from the
station objects (`current_product`, `ideal_cycle_time_s`, `parts_by_product`)
instead of being added to `get_tags()`, so the oracle's `counts.extra` and the
L3/L4 contracts are unchanged.

## Tests

`opcua_server/tests/` (pytest, part of `python -m pytest` at the repo root)
starts the server in-process on a free port with `--speed 0` and connects a
real asyncua client:

- **Stream**: subscribes to `LastEvent` / `LastBoard` (sampling 0, queue
  1000), runs seed 1 `nozzle_fault` for 1 h and factory seed 3 for 0.5 h, and
  checks that what arrives equals the oracle's `i2_events` / `i2_boards`
  exactly, with no `seq` gaps and every payload valid against its schema.
- **Address space**: every path in `contracts/opcua_nodes.csv`, expanded for
  both lines, all stations and buffers, exists with the right data type, and
  the browse path matches the string node id.
- **Typed tags**: after 40 sim-minutes, `State`, `PartCount`, `Product`,
  `IdealCycle_s`, `StateSince`, `Extra/*`, buffer levels and the `Run` nodes
  equal the simulator's own values.
- **Pacing**: 60 sim-s at 60x takes about 1 wall-second.

## Not in v1

Security is `None`; Basic256Sha256 / SignAndEncrypt with self-signed
certificates is a stretch goal. All nodes are read-only. Writable `SpeedPct`
and kill switches come with the control path (a new contract version).
