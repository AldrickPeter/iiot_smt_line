# L3 Node-RED edge gateway

This folder implements the repository's I2 → I3 gateway from `docs/INTERFACES.md`.
The exported flow is `flows.json`; it resolves the `urn:smt-line:sim` namespace
at startup, subscribes to the lossless `LastEvent` / `LastBoard` streams and the
typed run, station, and buffer tags, then publishes I3 messages to Mosquitto.

## Run with Docker Compose

1. Follow `cloud/README.md` to create `cloud/.env` and the broker certificates.
   The Node-RED client trusts `cloud/certs/ca.crt`; do not copy a private key
   into `edge/` or commit one.
2. From the repository root, start `docker compose up -d`. The root compose
   includes the cloud services and mounts a persistent `/data` volume for
   Node-RED, plus the CA certificate at `/data/certs/ca.crt`.
3. Open the Node-RED editor at port 1880. In the `Mosquitto TLS` broker config,
   set username `edge-lab` and the value of `MQTT_EDGE_PASSWORD` from
   `cloud/.env`. Save and deploy.
4. Run the simulator's OPC UA server (`python -m opcua_server --factory`) on the Docker host at
   `opc.tcp://<host>:4840/smt/`. The imported endpoint defaults to
   `opc.tcp://host.docker.internal:4840/smt/`, which works with Docker Desktop;
   change it in the endpoint config on Linux or when Node-RED runs natively.
   The default `EDGE_LINES=line1,line2` is for the factory server; set
   `EDGE_LINES=line1` in the shell before Compose for a one-line server.
5. Check the Node-RED status indicators, then watch `smt/v1/lab/#` with an MQTT
   client using the committed CA certificate.

The flow uses development OPC UA security `None`, as specified by I2. MQTT uses
TLS 1.2+, verifies the broker certificate, sets persistent client ID `edge-lab`,
and uses QoS 1 for data. Configure `mqtt-in` read permission for `edge-lab` in
`cloud/mosquitto/aclfile`: the flow subscribes to its own published messages so
it removes a queued record only after the broker echoes its `msg_id` at QoS 1.
Mosquitto's ACL should remain scoped to `smt/v1/#`.

## Delivery behavior

The outbox and sequence cursors use Node-RED's `localfilesystem` context store
under `/data/context`; persist `/data` as a Docker volume. When MQTT reports a
disconnect, the flow holds the FIFO on disk. When the broker is reachable it
sends from a window over the head of the FIFO (up to 100 messages every 0.1 s,
in order) and removes each message only after the same `msg_id` comes back from
the broker subscription. A message not echoed within five seconds is sent again,
so duplicates are possible by design; L4's unique `msg_id` makes them idempotent.
The broker echo subscription also lets the flow show the actual queued count.

Every monitored item requests queue size 1000 and sampling interval 0, and the
LastEvent / LastBoard streams are subscribed last, because the server starts the
line as soon as a LastEvent is monitored. The flow tracks sequence gaps, closes
state intervals on the next event for that station, publishes current state
retained, and keeps board observations free of simulator ground truth.

Counts are emitted for each 60 simulated seconds and buffer levels for each 10.
The server groups notifications by node rather than by time, so the flow keeps
each typed tag's recent values keyed by their SourceTimestamp (epoch + sim time)
and builds every snapshot from the values in force at exactly that sim time. It
does this 3 wall-seconds after `Run.SimTime` passes the mark, once every
notification up to that time has arrived. The snapshots therefore equal the
oracle's at any server speed. Data timestamps use the I2 run epoch
and simulation time, never the wall clock. The `edge/status.wall_ts` heartbeat
is the sole wall-clock timestamp.

## Import without Docker

Install Node-RED 4.x and `node-red-contrib-opcua@0.2.348`, import `flows.json`,
and set the OPC UA endpoint and MQTT broker fields in the editor. Add the local
filesystem context store from `settings.js` to your Node-RED settings and set
its context directory to a persistent writable path. Without persistent context,
the outbox will not survive a Node-RED restart.

`python main.py up` / `python main.py e2e` at the repository root does all of
this automatically: it installs Node-RED into `.runtime/edge-npm`, writes a
user dir with this flow pointed at `127.0.0.1` (Node.js resolves `localhost` to
`::1`, which the local servers do not listen on), and fills in the broker
credentials.

## Contract limits

The initial `state` for each station comes from the first event; the live state
tags are monitored for reconnect status, but do not synthesize an interval for
an unknown pre-subscription start. The OPC UA server should expose both factory
lines and the complete tag set in I2. A single-line server will simply leave the
other line without snapshots. End-to-end contract parity still depends on L2's
stream sequence and timestamps matching `tools/oracle.py`.
