# Cloud-Connected OEE Monitoring for a Simulated SMT PCB Assembly Line

*Shao-Chi Cheng · Aldrick Peter · Yi-Hung Ting*

## Project summary

**Objective:** measure OEE (Overall Equipment Effectiveness) live across a six-station SMT (surface-mount technology) PCB assembly line, and show *why* time and boards are lost, not just how much.

**Problem:** a single OEE number does not say whether the loss came from changeovers, empty feeders, paste defects or starved stations, and on a real line the true cause of a loss is rarely known, so a monitoring system is hard to validate. Since no real line was available, we built a deterministic Python simulator that keeps ground truth (each board's real defects and their origin) separate from what inspection observes.

**What we built:** a full five-layer IIoT stack. The simulator is exposed over OPC UA, a Node-RED edge gateway turns tags into events and publishes them over MQTT/TLS, a PostgreSQL/TimescaleDB cloud layer computes OEE, first-pass yield and downtime Pareto as SQL views, and an Ignition Perspective dashboard displays them.

**Result:** for three injected faults (stencil wear, feeder depletion, nozzle clog) the dashboard points to the injected root cause, and the database figures match the simulator's ground truth exactly.

![Live view of the two-line factory](docs/figures/viewer_factory.png)

*The pygame view of the two-line factory at 3 h of simulated time. Each station is coloured by its state, the stacks between stations are the buffers, and line 1's pick-and-place has been slowed to 85 % from the keyboard.*

![The Ignition dashboard on a live run](docs/figures/ignition_overview.png)

*The Ignition Perspective dashboard (L5) on a live two-line run fed through every layer. The tiles summarise the latest shift; below them, SPI is blocked between two full buffers while the rest of the line runs. [Full page](docs/figures/ignition_full.png).*

---

## 1. The problem and our objectives

An OEE figure on its own says little. In our 24-hour baseline run the line reached an OEE of 59 %, but that number alone does not say whether the time was lost to changeovers, empty feeders, paste defects or stations waiting on a neighbour, and each of these needs a different fix. A monitoring stack that claims to tell these causes apart is also hard to validate on a real line, because the true cause of a loss is rarely known. Our simulator addresses this by keeping **ground truth separate from observation**: every board carries its true defects (for example "misplacement caused by nozzle 1 while clogged") and, separately, records what each inspection station detected and which station it blamed. The dashboard's conclusions can therefore be checked against what really happened.

The project has five objectives:

- **Measure OEE live:** Availability × performance × quality, per station, per shift and for the whole line, computed in the cloud.
- **Explain downtime:** Raw state changes become downtime events with reason codes, ranked by lost time.
- **Trace every reject:** Each board is serialised, so a reject found at SPI, AOI or ICT is blamed on the station that created it, and quality is reported as first-pass yield (FPY).
- **Find the bottleneck:** Starved and blocked time is separated from true faults to show which station limits the line.
- **Prove it works:** Scripted faults must lead an operator on the dashboard to the correct root cause.

## 2. Architecture

The system follows the five-layer IIoT stack, with data flowing from the simulator at the bottom to the dashboard at the top. Each pair of neighbouring layers is joined by a written contract (I1 to I4), which is described in Section 3.

![Architecture: five layers joined by four contracts](docs/figures/architecture.svg)

| Layer | What it is | Folder | Interface to the layer above |
|---|---|---|---|
| L5 Application | Ignition Perspective HMI | `ignition/` | — |
| L4 Cloud | MQTT ingest into PostgreSQL / TimescaleDB; OEE, FPY and Pareto as SQL views | `cloud/` | I4: SQL views only, through Ignition Named Queries |
| L3 Edge | Node-RED gateway: intervals, counts, boards, durable buffering | `edge/` | I3: MQTT over TLS (port 8883), JSON v1 |
| L2 Network | OPC UA server wrapping the simulator | `opcua_server/` | I2: OPC UA subscription (port 4840) |
| L1 Device | `smt_sim`, the line simulator | `smt_sim/` | I1: in-process Python API |

| Step | Layer | Status |
|---|---|---|
| 1 | L1 simulator and OEE metrics | Done |
| — | Contracts, test tools and contract tests | Done (`contracts/`, `tools/oracle.py`, `tests/test_contracts.py`) |
| 2 | L2 OPC UA server on the simulator tags | [Done](opcua_server/README.md): asyncua server, paced or unpaced, streams equal the oracle's I2 output |
| 3 | L3 Node-RED gateway: events, buffering, MQTT over TLS | [Done](edge/README.md): durable windowed outbox, counts and buffer snapshots exact against the oracle at 60x and 300x |
| 4 | L4 cloud database and OEE calculations | [Done](cloud/README.md): TimescaleDB schema, MQTT ingest, I4 views, `mqtt_replay.py`, `compare_to_truth.py`; run end to end with `main.py` (local PostgreSQL), Docker stack not yet run |
| 5 | L5 Ignition dashboard as the HMI | [Done](ignition/README.md): Perspective page with a KPI row, a live line diagram and the I4 tables, running against the live stack on Ignition 8.3 |
| 6 | End-to-end validation with the three scripted faults | [All three pass](validation/RESULTS.md) through L1–L5: every message stored, views match the simulator, the dashboard leads with the injected cause and shows the checklist numbers exactly. The [blind operator test](validation/OPERATOR_TEST.md) still needs a person |

The dashboard is built in Ignition, since that is the platform used in our course. Ignition could do most of the stack by itself (it has its own OPC UA client, MQTT modules and historian), so one rule keeps the architecture honest: **Ignition reads only the L4 database views** and never calculates OEE, yield or Pareto itself. All metrics therefore come from one place, and the dashboard and the cloud cannot disagree.

## 3. How the team works

Steps 2 to 5 are split across the four of us, with one owner per layer. Although each owner is free to choose their own tools and internal design, the inputs and outputs of every layer are fixed by contract, so the layers fit together without constant coordination. The rules are kept in three documents:

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md):** Who builds what, the technology choices, how to work in parallel against stand-ins, and the week-by-week plan.
- **[docs/INTERFACES.md](docs/INTERFACES.md):** The contract itself, covering identifiers, simulation time, state categories, the OPC UA address space, MQTT topics and payloads, the database views and the OEE formulas.
- **[docs/TESTING.md](docs/TESTING.md):** The four levels of testing (unit, contract, pairwise integration and end-to-end) and exactly what each layer must test.

Machine-readable versions of the contracts live in [`contracts/`](contracts): a JSON Schema and an example for every message, the list of required OPC UA nodes, and the required view columns. A contract change goes through a pull request approved by both the producing and the consuming layer, and it updates the document, the schema and the example together.

## 4. The simulated line (L1)

```
Stencil Printer -> [buf] -> SPI -> [buf] -> Pick-and-Place -> [buf] -> Reflow Oven -> [buf] -> AOI -> [buf] -> ICT
```

Rather than using a discrete-event library such as SimPy, the simulator is deliberately tick-based, so that it can stream its state in real time to the IIoT layers. The line runs in fixed 0.5 s ticks, and stations are updated from downstream to upstream so that a slot freed in a buffer can be used upstream in the same tick. Buffers hold five boards, so a stoppage spreads: downstream stations go STARVED and upstream stations go BLOCKED. Although a tick loop is less efficient than jumping from one event to the next, the simulation still runs headless at roughly 30,000 times real time, which is fast enough for tests over many seeds.

The modelling follows four rules throughout:

- **Randomness lives in physical quantities, not in defect decisions:** A defect is never a dice roll. Stencil clogging, stencil wear and paste drying reduce the paste volume on each pad, nozzle wear and clogs widen the placement offset, and a drifting oven zone moves the peak temperature. A defect exists only when that measured quantity is out of specification, and every defect record carries its cause.
- **Normal noise for continuous quantities, hazard rates for discrete events:** Cycle times, paste volumes and offsets use normal noise. Breakdowns use exponential (random) or Weibull (wear-out) time-to-failure, and repair times are lognormal.
- **Determinism:** A single seeded random generator is passed to every component, so the same seed and configuration always give an identical run. This makes runs reproducible, lets a scenario be compared fairly against a baseline, and allows the expected output of every layer to be computed in advance (Section 7).
- **Everything in YAML:** Cycle times, failure rates, feeder parts, changeover times and inspection rates are all kept in `config/default.yaml`, so none of them are hard-coded and any of them can be tuned without touching the code.

| Station | What is modelled |
|---|---|
| Stencil printer | Paste consumption and refills, wipe every 10 prints, aperture clogging, stencil wear, paste drying; one stencil per product |
| SPI (solder paste inspection) | Re-measures paste volume with noise and rejects pads outside 70-130 % |
| Pick-and-place | 12 feeder slots with reels and splicing, round-robin nozzles with a Weibull clog model, placement offsets, mispicks, head speed setting |
| Reflow oven | A 16-board conveyor pipeline, drifting peak-zone temperature, cold joints, voids and tombstones |
| AOI (automated optical inspection) | Imperfect detection per defect type, plus false calls |
| ICT (in-circuit test) | Catches electrical defects that AOI missed, with a fixture changeover per product |

Three products share the line: a 120-part control board, a 104-part sensor board and a 96-part power board. Each station changes over when the first board of a new product reaches it, so a product change ripples down the line rather than stopping it all at once. A second line, configured in `config/factory.yaml`, has a faster placement machine; as a result, its bottleneck moves from the pick-and-place to the ICT station. The simulator can also track customer orders (`config/orders/`), replacing rejected boards until each order has its good boards.

## 5. Getting started

Python 3.11 or newer is required. The dependencies are installed and the test suite is run with:

```bash
pip install -r requirements.txt
python -m pytest
```

The suite contains 148 tests (112 simulator tests grouped by milestone, 28 contract tests and 8 OPC UA server tests) and takes approximately two minutes. With `pip install -r cloud/requirements.txt` it also runs the 37 L4 database tests in `cloud/tests/` (185 in all, about four minutes); they start their own throwaway PostgreSQL. `python main.py test` runs the same suite. The main entry points are listed below.

```bash
python scripts/run_headless.py --hours 24                        # one line, full metrics report
python scripts/run_headless.py --factory --hours 24              # both lines
python scripts/run_headless.py --scenario nozzle_fault --seed 1  # an injected fault (add --baseline to compare)
python viz/pygame_view.py --factory                              # live view of both lines
python tools/oracle.py --scenario nozzle_fault --seed 1 --hours 1 --epoch 2026-10-21T06:00:00Z --out out/oracle
python -m opcua_server --factory                                 # L2: OPC UA server on opc.tcp://0.0.0.0:4840/smt/
```

In the viewer, Up/Down changes the simulation speed from 1x to 3600x, Space pauses, Tab selects a station, and Left/Right changes that station's speed. The last command writes the expected output of every interface for that run to `out/oracle/` (Section 7).

### Sample dataset

[`sample_data/`](sample_data/) holds small CSV outputs so the data can be inspected without running anything: an 8-hour baseline run and the 4-hour `nozzle_fault` run (seed 1), each with a board table, a state-change event log and the printed metrics report. [sample_data/README.md](sample_data/README.md) describes the columns and the command that regenerates each file.

### Running the whole stack on one machine (`main.py`)

`main.py` starts L1 to L4 together without Docker, which is the quickest way to see data flow from the simulator into the database views and the dashboard. It needs `pip install -r requirements.txt -r cloud/requirements.txt` and Node.js:

```bash
python main.py test                                  # every test suite
python main.py e2e                                   # one nozzle_fault run through L1..L4, then compare_to_truth
python main.py e2e --scenario stencil_wear --hours 2 # any scenario, seed, length or --speed
python main.py up --factory                          # live stack until Ctrl+C; prints the database URL for Ignition
python main.py status                                # runs stored in the database
```

It runs each layer as its own process, with logs in `.runtime/logs/`. The database is `DATABASE_URL` from `cloud/.env` if that is set, otherwise a private local PostgreSQL (`pgserver`); `e2e` always uses a throwaway one unless `--keep-db` is given. The broker is MQTT over TLS on 8883 with the passwords and ACLs from `cloud/mosquitto/`: Mosquitto if it is on `PATH`, otherwise the pure-Python `amqtt` broker. The edge is Node-RED running `edge/flows.json`, installed once with npm into `.runtime/edge-npm` (Node.js is required). Certificates and MQTT passwords are generated once into `.runtime/` (git-ignored). The Docker files remain the way to deploy.

`up` dates each run from today's 06:00 UTC (the start of shift A), so the dashboard shows current dates; `e2e` uses a fixed date (2026-10-21) so its run id never changes. Pass `--epoch` to choose. Ignition is not started by `main.py`: point the Gateway's `SMT_OEE` connection at the database URL that `up` prints (the local server listens on `127.0.0.1:54329`, user `postgres`, no password, for local use only) and open the Perspective project from `ignition/`. The dashboard shows times in the Gateway's time zone, while shifts are defined in UTC.

`e2e` checks three things: every message the oracle predicts arrived, every counts and buffers snapshot holds exactly the oracle's values, and `tools/compare_to_truth.py` passes. A one-hour run at the default 60x takes about a minute (both lines: about 4,000 messages), and the same check passes at 300x.

## 6. Simulator results

Over 24 simulated hours with the default three-product plan, line 1 delivers 1,445 good boards at a line OEE of 59 %. Although that figure looks low, most of the loss is planned changeover time rather than breakdowns. With a product change every 100-150 boards, the stencil, feeder, oven profile and ICT fixture changes add up to roughly 35 minutes of lost line time per switch. The active-period method identifies the pick-and-place as the bottleneck, and this is confirmed by blocked time building up upstream of it and starved time downstream.

To check that the metrics point to the right cause, three faults can be injected through the scenario files in `config/scenarios/`. These are the same three faults the finished dashboard must diagnose in step 6. Each scenario is compared with the same run without the fault (seed 1):

| Scenario | Injected fault | What the diagnosis reports | Effect against baseline |
|---|---|---|---|
| Stencil wear | Stencil wears 12x faster from 2 h | Insufficient paste, blamed on the printer | 127 paste defects instead of 55; FPY 82.7 % instead of 88.8 % |
| Feeder depletion | Low-reel calls missed, 10 min operator response | FEEDER_EMPTY is the bottleneck's largest stop | 116 min of empty-feeder stops instead of 7; 506 good boards instead of 588 |
| Nozzle fault | Nozzle 1 clogs at 30 min, lenient vision check | Misplacement, blamed on the pick-and-place | 124 misplacement rejects; FPY 66.2 % instead of 89.7 % |

In all three cases the diagnosis names the injected cause, and the ground-truth records agree. The same holds after the data has gone through every layer of the stack: [validation/RESULTS.md](validation/RESULTS.md) runs each scenario from the simulator to the database and reads it back through the dashboard's own queries. The nozzle scenario also produced a lesson we had not planned for. Nozzle 1's injected clog was caught after about 10 minutes, but nozzle 3 then clogged on its own, and the lenient vision check let it run for about 1.6 hours. Consequently, the real root cause was the lenient check rather than any one nozzle—a fault injected in one place exposed a weakness somewhere else.

## 7. Contracts and the test oracle

Because the simulator is deterministic, the expected output of every layer can be computed rather than written by hand. `tools/oracle.py` runs the simulator once and records everything each interface should carry: the OPC UA event and board stream (I2), every MQTT message with its `msg_id` (I3), and the metrics that the database views must show, together with the ideal cycle times L4 needs as master data (I4). Each layer's tests compare its real output with the oracle's, so a test never depends on hand-typed expected values.

The 28 contract tests in `tests/test_contracts.py` check that the schemas, the examples and the simulator's own states, reason codes and defect types agree, and that everything the oracle produces passes the schemas with no gaps in its sequence numbers. The most useful of them rebuilds OEE, first-pass yield and the downtime Pareto from the MQTT messages alone, and the result matches the simulator's own metrics exactly. This confirms that the MQTT contract carries everything the cloud layer needs, and the code doubles as a worked example for the L4 implementation.

## 8. Limitations and future work

The simulator is a model, not a digital twin of a specific factory, and its parameters are plausible placeholders rather than measured values. While this rules out any claim about absolute OEE or yield figures, the relationships between causes and effects are what this project relies on, and those relationships are tested explicitly.

### 8.1 Control path

Version 1 of the contracts carries data upwards only. Writing back to the line, such as station speed setpoints and kill switches for the simulator, will be added near the end of the project as a new contract version, so that it does not disturb the layers already built.

### 8.2 Security

The MQTT link uses TLS with per-client credentials from the start. The OPC UA link runs without security during development, and signed and encrypted OPC UA with self-signed certificates is a stretch goal.

### 8.3 Further metrics

The architecture can later be extended to energy per board, and to a fuller view of multiple products and changeovers on the dashboard.

## 9. Repository layout

```
config/
  default.yaml            line, products, stations, consumables, failures, inspection
  factory.yaml            two lines: base config plus per-line overrides
  scenarios/              stencil_wear, feeder_depletion, nozzle_fault
  orders/                 demo, tight and large customer order books
smt_sim/                  L1: the simulator core (no pygame)
  sim.py, station.py, stations/, components.py, failures.py, defects.py,
  metrics.py, events.py, orders.py, factory.py, scenarios.py, export.py
viz/pygame_view.py        live view of one line or the factory
scripts/                  headless runner
contracts/                JSON Schemas, examples, OPC UA node list, view columns
tools/oracle.py           expected output of every interface for any seed
tools/mqtt_replay.py      publish a run's I3 messages (or store them straight into L4)
tools/compare_to_truth.py check the L4 views against the simulator for a run id
main.py                   run L1–L4 on one machine (test, e2e, up, status); state in .runtime/
ignition/                 L5: Perspective project, Named Queries, acceptance checklist,
                          build_overview.py (generates the KPI row and line diagram)
edge/                     L3: Node-RED flow, settings and Docker image
cloud/                    L4: SQL schema and I4 views, MQTT ingest, master-data seed, Docker stack, tests
opcua_server/             L2: asyncua OPC UA server around the simulator, and its tests
tests/                    simulator milestone tests and contract tests
validation/               step 6: end-to-end runs of the three faults, RESULTS.md, operator test
docs/                     ARCHITECTURE.md, INTERFACES.md, TESTING.md, figures/
OEE_Monitoring_SMT_Line.pptx   project proposal presentation
```

The L3 Node-RED flow and run instructions are in [edge/README.md](edge/README.md).
The root `docker-compose.yml` includes the cloud services and Node-RED edge. Run the
OPC UA server (`python -m opcua_server --factory`, see [opcua_server/README.md](opcua_server/README.md)) on the host for the edge to connect to.
Without Docker, `python main.py up` runs all of this on one machine (Section 5).
