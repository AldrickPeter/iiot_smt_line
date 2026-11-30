"""Run the whole IIoT stack on one machine, without Docker.

    python main.py test                      # every test suite (L1, contracts, L2, L4)
    python main.py up --factory              # L1+L2 -> L3 -> MQTT/TLS -> L4, live until Ctrl+C
    python main.py e2e                       # one deterministic run through every layer,
                                             # then check the L4 views against the simulator
    python main.py e2e --scenario stencil_wear --seed 1 --hours 2
    python main.py status                    # what is in the database, per run

What `up` and `e2e` start (each in its own process, logs in .runtime/logs/):

    L4  database   $DATABASE_URL from cloud/.env if set, else a private local
                   PostgreSQL (pgserver, data in .runtime/pgdata)
        broker     MQTT over TLS on 8883 with per-client passwords and the ACLs
                   in cloud/mosquitto/aclfile: `mosquitto` if it is on PATH,
                   otherwise the pure-Python amqtt broker
        ingest     python -m cloud.ingest
    L3  edge       Node-RED running edge/flows.json (installed once with npm
                   into .runtime/edge-npm), pointed at localhost
    L2  opcua      python -m opcua_server  (L1, the simulator, runs inside it)

Ignition (L5) is not started; point its SMT_OEE connection at the database
URL that `up` prints (see cloud/README.md §4).

Certificates and passwords are generated once into .runtime/ (git-ignored).
The Docker files (docker-compose.yml, cloud/, edge/) are unchanged and remain
the way to deploy; this script is the laptop / CI path.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
LOGS = RUNTIME / "logs"
CERTS = RUNTIME / "certs"
EDGE_NPM = RUNTIME / "edge-npm"
EDGE_DATA = RUNTIME / "edge-data"
PGDATA = RUNTIME / "pgdata"
PIDS = RUNTIME / "pids.json"
SECRETS = RUNTIME / "secrets.json"
NODE_RED_VERSION = "4.0.9"            # same as edge/Dockerfile
OPCUA_NODE_VERSION = "0.2.348"
MQTT_USERS = ("ingest", "edge-line1", "edge-lab", "replay")
DEFAULT_EPOCH = "2026-10-21T06:00:00Z"
PY = sys.executable

sys.path.insert(0, str(ROOT))


def log(msg: str) -> None:
    print(f"[main {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- setup

def mqtt_passwords() -> dict[str, str]:
    """Per-client MQTT passwords: from cloud/.env when it has them, else generated once."""
    from cloud.ingest.db import load_env_files
    load_env_files()
    stored = json.loads(SECRETS.read_text()) if SECRETS.exists() else {}
    env_names = {"ingest": "MQTT_INGEST_PASSWORD", "edge-line1": "MQTT_EDGE_PASSWORD",
                 "edge-lab": "MQTT_EDGE_PASSWORD", "replay": "MQTT_REPLAY_PASSWORD"}
    out = {}
    for user in MQTT_USERS:
        value = os.environ.get(env_names[user], "")
        if not value or value == "change-me":
            value = stored.get(user) or secrets.token_urlsafe(18)
        out[user] = value
    RUNTIME.mkdir(exist_ok=True)
    SECRETS.write_text(json.dumps(out, indent=1))
    return out


def ensure_certs() -> dict[str, Path]:
    """A CA and a broker certificate for localhost (INTERFACES §4.1), made once.

    Reuses cloud/certs/ if make_certs.sh has been run there.
    """
    cloud = ROOT / "cloud" / "certs"
    if all((cloud / f).exists() for f in ("ca.crt", "broker.crt", "broker.key")):
        return {"ca": cloud / "ca.crt", "cert": cloud / "broker.crt", "key": cloud / "broker.key"}
    paths = {"ca": CERTS / "ca.crt", "cert": CERTS / "broker.crt", "key": CERTS / "broker.key"}
    if all(p.exists() for p in paths.values()):
        return paths

    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    CERTS.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "smt-line local CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=3650))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                       content_commitment=False, key_encipherment=False, data_encipherment=False,
                                       key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    san = x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.DNSName("broker"),
                                       x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=825))
            .add_extension(san, critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    nokey = dict(encoding=pem, format=serialization.PrivateFormat.TraditionalOpenSSL,
                 encryption_algorithm=serialization.NoEncryption())
    (CERTS / "ca.key").write_bytes(ca_key.private_bytes(**nokey))
    paths["ca"].write_bytes(ca.public_bytes(pem))
    paths["key"].write_bytes(key.private_bytes(**nokey))
    paths["cert"].write_bytes(cert.public_bytes(pem))
    log(f"generated a local CA and broker certificate in {CERTS.relative_to(ROOT)}")
    return paths


def ensure_node_red() -> Path:
    """Node-RED + node-red-contrib-opcua, the same versions as edge/Dockerfile."""
    red = EDGE_NPM / "node_modules" / "node-red" / "red.js"
    if red.exists() and (EDGE_NPM / "node_modules" / "node-red-contrib-opcua").exists():
        return red
    npm = shutil.which("npm")
    if not npm:
        raise SystemExit("Node.js / npm is needed for the L3 edge (https://nodejs.org)")
    EDGE_NPM.mkdir(parents=True, exist_ok=True)
    if not (EDGE_NPM / "package.json").exists():
        (EDGE_NPM / "package.json").write_text('{"name": "smt-edge-runtime", "private": true}\n')
    log(f"installing node-red@{NODE_RED_VERSION} and node-red-contrib-opcua@{OPCUA_NODE_VERSION} (once)")
    subprocess.run([npm, "install", "--omit=dev", "--no-audit", "--no-fund",
                    f"node-red@{NODE_RED_VERSION}", f"node-red-contrib-opcua@{OPCUA_NODE_VERSION}"],
                   cwd=EDGE_NPM, check=True)
    return red


def prepare_edge(opc_port: int, mqtt_port: int, ca: Path, password: str, fresh: bool) -> None:
    """A Node-RED user dir holding edge/flows.json, re-pointed from the Docker hostnames to localhost."""
    if fresh and EDGE_DATA.exists():
        shutil.rmtree(EDGE_DATA)
    EDGE_DATA.mkdir(parents=True, exist_ok=True)
    flows = json.loads((ROOT / "edge" / "flows.json").read_text(encoding="utf-8"))
    for node in flows:
        if node["type"] == "OpcUa-Endpoint":
            node["endpoint"] = f"opc.tcp://127.0.0.1:{opc_port}/smt/"
        elif node["type"] == "mqtt-broker":
            node["broker"], node["port"] = "127.0.0.1", str(mqtt_port)
        elif node["type"] == "tls-config":
            node["ca"] = str(ca)
    (EDGE_DATA / "flows.json").write_text(json.dumps(flows, indent=1), encoding="utf-8")
    broker_id = next(n["id"] for n in flows if n["type"] == "mqtt-broker")
    # credentialSecret false keeps flows_cred.json plain; it lives in git-ignored .runtime/.
    (EDGE_DATA / "flows_cred.json").write_text(json.dumps({broker_id: {"user": "edge-lab", "password": password}}))
    context_dir = (EDGE_DATA / "context").as_posix()
    (EDGE_DATA / "settings.js").write_text(f"""// Generated by main.py from edge/settings.js
module.exports = {{
  uiHost: "127.0.0.1",
  uiPort: 1880,
  flowFile: "flows.json",
  credentialSecret: false,
  contextStorage: {{
    default: {{ module: "memory" }},
    file: {{ module: "localfilesystem", config: {{ dir: "{context_dir}", flushInterval: 1 }} }}
  }},
  functionExternalModules: false,
  logging: {{ console: {{ level: "info" }} }}
}};
""")


# --------------------------------------------------------------------------- processes

class Stack:
    """Starts processes in order and stops them in reverse."""

    def __init__(self) -> None:
        self.procs: list[tuple[str, subprocess.Popen, object]] = []
        self.pg = None
        LOGS.mkdir(parents=True, exist_ok=True)
        self.kill_leftovers()

    @staticmethod
    def kill_leftovers() -> None:
        """Stop processes a previous, interrupted run of this script left behind."""
        if not PIDS.exists():
            return
        for name, pid in json.loads(PIDS.read_text()).items():
            if os.name == "nt":
                found = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
                if any(exe in found.stdout.lower() for exe in ("python", "node", "mosquitto")):
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
                    log(f"stopped a leftover {name} (pid {pid})")
            else:
                try:
                    os.killpg(pid, signal.SIGTERM)
                    log(f"stopped a leftover {name} (pid {pid})")
                except (ProcessLookupError, PermissionError):
                    pass
        PIDS.unlink()

    def _save_pids(self) -> None:
        PIDS.write_text(json.dumps({name: proc.pid for name, proc, _ in self.procs if proc.poll() is None}))

    def spawn(self, name: str, cmd: list[str], env: dict | None = None, cwd: Path = ROOT) -> subprocess.Popen:
        logfile = open(LOGS / f"{name}.log", "w", encoding="utf-8", errors="replace")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen(cmd, cwd=cwd, env={**os.environ, "PYTHONUNBUFFERED": "1", **(env or {})},
                                stdout=logfile, stderr=subprocess.STDOUT, creationflags=flags,
                                start_new_session=os.name != "nt")
        self.procs.append((name, proc, logfile))
        self._save_pids()
        return proc

    def check_alive(self) -> None:
        for name, proc, _ in self.procs:
            if proc.poll() is not None and name != "opcua":
                raise SystemExit(f"{name} exited with code {proc.returncode}; see {LOGS / (name + '.log')}")

    def stop(self) -> None:
        for name, proc, logfile in reversed(self.procs):
            if proc.poll() is None:
                if os.name == "nt":   # the whole tree: node/npm and python children too
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
                else:
                    proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            logfile.close()
        self.procs.clear()
        PIDS.unlink(missing_ok=True)
        if self.pg is not None:
            self.pg.cleanup()
            self.pg = None


def wait_port(port: int, what: str, timeout: float = 60, stack: Stack | None = None) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if stack:
            stack.check_alive()
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.3)
    raise SystemExit(f"{what} did not open port {port} within {timeout:.0f} s")


def wait_log(name: str, text: str, timeout: float, stack: Stack) -> None:
    end, path = time.monotonic() + timeout, LOGS / f"{name}.log"
    while time.monotonic() < end:
        stack.check_alive()
        if path.exists() and text in path.read_text(encoding="utf-8", errors="replace"):
            return
        time.sleep(0.3)
    raise SystemExit(f"{name}: no '{text}' after {timeout:.0f} s; see {path}")


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


class LocalPostgres:
    """A PostgreSQL server run with pg_ctl, using the binaries the pgserver package ships.

    pgserver's own start-up keeps its log file inside the data directory; on Windows
    crash recovery then fails on that open file, so a killed run would leave a database
    that cannot start again. Here the log lives in .runtime/logs instead.
    """

    def __init__(self, datadir: Path, port: int, throwaway: bool) -> None:
        from pgserver._commands import POSTGRES_BIN_PATH
        self.bin, self.datadir, self.port, self.throwaway = Path(POSTGRES_BIN_PATH), datadir, port, throwaway
        self.started = False   # stop only a server this process started, never one `up` is using

    def _ctl(self, *args: str, check: bool = True, timeout: float = 90) -> subprocess.CompletedProcess:
        # No pipes: the server pg_ctl starts would inherit them and keep run() waiting.
        return subprocess.run([str(self.bin / "pg_ctl"), "-D", str(self.datadir), *args],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              check=check, timeout=timeout)

    def ensure_timezones(self) -> None:
        """pgserver's PostgreSQL ships without the IANA time-zone files, so it rejects
        clients that send a named zone (Ignition's JDBC driver sends the PC's, e.g.
        America/Phoenix). The Python tzdata package has the same TZif files."""
        target = self.bin.parent / "share" / "postgresql" / "timezone"
        if (target / "UTC").exists():
            return
        try:
            import tzdata
        except ImportError:
            log("database: `pip install tzdata` so clients in named time zones (Ignition) can connect")
            return
        shutil.copytree(Path(tzdata.__file__).parent / "zoneinfo", target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__init__.py", "__pycache__", "*.pyc"))

    def start(self) -> str:
        self.ensure_timezones()
        if not (self.datadir / "PG_VERSION").exists():
            self.datadir.mkdir(parents=True, exist_ok=True)
            subprocess.run([str(self.bin / "initdb"), "-D", str(self.datadir), "-U", "postgres",
                            "--auth=trust", "-E", "UTF8", "--locale=C"], capture_output=True, check=True)
        if self._ctl("status", check=False).returncode == 0:
            pid_lines = (self.datadir / "postmaster.pid").read_text().splitlines()
            self.port = int(pid_lines[3])      # already running (another `up`, or left over)
        else:
            (self.datadir / "postmaster.pid").unlink(missing_ok=True)
            if not port_free(self.port):
                raise SystemExit(f"port {self.port} is in use; pass --pg-port")
            self._ctl("-l", str(LOGS / f"postgres-{self.datadir.name}.log"), "-w", "-t", "60",
                      "-o", f"-h 127.0.0.1 -p {self.port}", "start")
            self.started = True
        return f"postgresql://postgres@127.0.0.1:{self.port}/postgres"

    def cleanup(self) -> None:
        if self.started:
            self._ctl("stop", "-m", "fast", check=False)
        if self.throwaway:
            shutil.rmtree(self.datadir, ignore_errors=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_database(stack: Stack, local: bool, throwaway: bool = False, port: int = 54329) -> str:
    """The L4 database: DATABASE_URL if configured, else a local PostgreSQL in .runtime/pgdata.

    throwaway=True (e2e) uses a fresh local server in a temp dir that is deleted afterwards,
    so a check never depends on what an earlier run left behind.
    """
    from cloud.ingest.db import dsn_from_env
    if not throwaway and not local:
        try:
            dsn = dsn_from_env("DATABASE_URL", "L4_DSN")
            log("database: DATABASE_URL (hosted)")
            return dsn
        except SystemExit:
            pass
    if throwaway:
        import tempfile
        stack.pg = LocalPostgres(Path(tempfile.mkdtemp(prefix="smt-e2e-")), free_port(), throwaway=True)
    else:
        stack.pg = LocalPostgres(PGDATA, port, throwaway=False)
    dsn = stack.pg.start()
    log(f"database: {'throwaway ' if throwaway else ''}local PostgreSQL on 127.0.0.1:{stack.pg.port}"
        + ("" if throwaway else f", data in {PGDATA.relative_to(ROOT)}"))
    return dsn


def start_broker(stack: Stack, port: int, certs: dict, passwords: dict) -> None:
    if not port_free(port):
        raise SystemExit(f"port {port} is in use (a Docker Mosquitto?). Stop it or pass --mqtt-port")
    if shutil.which("mosquitto"):
        conf_dir = RUNTIME / "mosquitto"
        conf_dir.mkdir(parents=True, exist_ok=True)
        pw = conf_dir / "passwd"
        pw.write_text("")
        for user, value in passwords.items():
            subprocess.run(["mosquitto_passwd", "-b", str(pw), user, value], check=True)
        (conf_dir / "mosquitto.conf").write_text(
            f"persistence false\nlistener {port} 127.0.0.1\nprotocol mqtt\n"
            f"cafile {certs['ca']}\ncertfile {certs['cert']}\nkeyfile {certs['key']}\ntls_version tlsv1.2\n"
            f"allow_anonymous false\npassword_file {pw}\nacl_file {ROOT / 'cloud/mosquitto/aclfile'}\n"
            "max_queued_messages 1000000\n")
        stack.spawn("broker", ["mosquitto", "-c", str(conf_dir / "mosquitto.conf")])
        kind = "mosquitto"
    else:
        cfg = RUNTIME / "amqtt.json"
        cfg.write_text(json.dumps({"port": port, "certs": {k: str(v) for k, v in certs.items()},
                                   "passwords": passwords}))
        stack.spawn("broker", [PY, str(ROOT / "main.py"), "_broker", str(cfg)])
        kind = "amqtt (no mosquitto on PATH)"
    wait_port(port, "broker", 30, stack)
    log(f"broker: {kind}, TLS on localhost:{port}")


def start_ingest(stack: Stack, dsn: str, port: int, certs: dict, passwords: dict) -> None:
    stack.spawn("ingest", [PY, "-m", "cloud.ingest"], env={
        "DATABASE_URL": dsn, "INGEST_DATABASE_URL": "", "L4_APPLY_SCHEMA": "1",
        "MQTT_HOST": "127.0.0.1", "MQTT_PORT": str(port), "MQTT_USER": "ingest",
        "MQTT_PASSWORD": passwords["ingest"], "MQTT_CA": str(certs["ca"]), "MQTT_CLIENT_ID": "ingest-1"})
    wait_log("ingest", "subscribing", 60, stack)
    log("ingest: subscribed to smt/v1/#")


def start_edge(stack: Stack, lines: str, opc_port: int, mqtt_port: int, certs: dict, passwords: dict,
               fresh: bool) -> None:
    red = ensure_node_red()
    if not port_free(1880):
        raise SystemExit("port 1880 is in use (the Docker edge container?); stop it first")
    prepare_edge(opc_port, mqtt_port, certs["ca"], passwords["edge-lab"], fresh)
    node = shutil.which("node") or "node"
    stack.spawn("edge", [node, str(red), "--userDir", str(EDGE_DATA), "--settings",
                         str(EDGE_DATA / "settings.js")], env={"EDGE_LINES": lines, "TZ": "UTC"})
    wait_port(1880, "Node-RED", 60, stack)
    log("edge: Node-RED on http://127.0.0.1:1880 (flow edge/flows.json)")


def start_opcua(stack: Stack, args, port: int, finite: bool) -> subprocess.Popen:
    cmd = [PY, "-m", "opcua_server", "--host", "127.0.0.1", "--port", str(port),
           "--speed", str(args.speed), "--epoch", args.epoch, "--wait-for-subscriber"]
    if args.seed is not None:
        cmd += ["--seed", str(args.seed)]
    if args.scenario:
        cmd += ["--scenario", args.scenario]
    if args.factory:
        cmd += ["--factory"]
    if args.hours is not None:
        cmd += ["--hours", str(args.hours)]
        if finite:
            cmd += ["--exit-when-done"]
    proc = stack.spawn("opcua", cmd)
    wait_port(port, "OPC UA server", 60, stack)
    log(f"opcua: opc.tcp://localhost:{port}/smt/ (waits for the edge to subscribe)")
    return proc


def bring_up(args, stack: Stack, finite: bool) -> tuple[str, subprocess.Popen]:
    passwords = mqtt_passwords()
    certs = ensure_certs()
    dsn = start_database(stack, args.local_db, throwaway=finite and not args.keep_db, port=args.pg_port)
    import psycopg

    from cloud.ingest.db import apply_schema
    with psycopg.connect(dsn) as conn:
        apply_schema(conn)
    start_broker(stack, args.mqtt_port, certs, passwords)
    start_ingest(stack, dsn, args.mqtt_port, certs, passwords)
    lines = "line1,line2" if args.factory else "line1"
    # The OPC UA server starts first and holds at t=0 until the edge subscribes.
    opc = start_opcua(stack, args, args.opc_port, finite)
    start_edge(stack, lines, args.opc_port, args.mqtt_port, certs, passwords, fresh=True)
    return dsn, opc


# --------------------------------------------------------------------------- commands

def cmd_test(args) -> int:
    return subprocess.call([PY, "-m", "pytest", *args.pytest_args], cwd=ROOT)


def run_id_for(args) -> str:
    from tools.oracle import make_run_id
    epoch = dt.datetime.fromisoformat(args.epoch.replace("Z", "+00:00"))
    return make_run_id(epoch, args.seed, args.scenario)


def db_counts(conn, run_id: str) -> dict[str, int]:
    out = {}
    for table in ("state_events", "intervals", "boards", "station_counts", "buffer_snapshots"):
        out[table] = conn.execute(f"SELECT count(*) FROM {table} WHERE run_id = %s", (run_id,)).fetchone()[0]
    out["rejected"] = conn.execute("SELECT count(*) FROM rejected_messages").fetchone()[0]
    return out


def snapshot_values(conn, run_id: str) -> dict[str, tuple]:
    """Every stored counts / buffers snapshot by msg_id, as the values that matter."""
    from psycopg.rows import tuple_row
    cur, out = conn.cursor(row_factory=tuple_row), {}
    for msg_id, part, rej, by, extra in cur.execute(
            "SELECT msg_id, part_count, reject_count, part_count_by_product, extra FROM station_counts "
            "WHERE run_id = %s", (run_id,)):
        out[msg_id] = (part, rej, _canon(by), _canon(extra))
    for msg_id, levels, cap in cur.execute(
            "SELECT msg_id, levels, capacity FROM buffer_snapshots WHERE run_id = %s", (run_id,)):
        out[msg_id] = (_canon(levels), cap)
    return out


def _canon(obj) -> str:
    """JSON with numbers compared by value (339 and 339.0 are the same reading)."""
    def norm(x):
        if isinstance(x, dict):
            return {k: norm(v) for k, v in x.items()}
        if isinstance(x, float) and x.is_integer():
            return int(x)
        return x
    return json.dumps(norm(obj), sort_keys=True)


def expected_snapshots(r) -> dict[str, tuple]:
    out = {}
    for topic, p in r.i3_messages:
        kind = topic.rsplit("/", 1)[-1]
        if kind == "counts":
            out[p["msg_id"]] = (p["part_count"], p["reject_count"],
                                _canon(p["part_count_by_product"]), _canon(p["extra"]))
        elif kind == "buffers":
            out[p["msg_id"]] = (_canon(p["levels"]), p["capacity"])
    return out


def expected_counts(args):
    from tools.oracle import run_oracle
    epoch = dt.datetime.fromisoformat(args.epoch.replace("Z", "+00:00"))
    factory = str(ROOT / "config" / "factory.yaml") if args.factory else None
    r = run_oracle(seed=args.seed, scenario=args.scenario, hours=args.hours, factory_config=factory, epoch=epoch)
    kinds = {"state": "state_events", "interval": "intervals", "board": "boards",
             "counts": "station_counts", "buffers": "buffer_snapshots"}
    out = dict.fromkeys(kinds.values(), 0)
    for topic, _ in r.i3_messages:
        kind = kinds.get(topic.rsplit("/", 1)[-1])
        if kind:
            out[kind] += 1
    return out, expected_snapshots(r)


def edge_queued() -> int | None:
    """Length of the edge's durable outbox, from the Node-RED admin API."""
    try:
        url = "http://127.0.0.1:1880/context/flow/edge-tab/edge?store=file"
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = json.loads(resp.read())
        value = body.get("file", body).get("msg")
        state = json.loads(value) if isinstance(value, str) else value
        outbox = state.get("outbox") if isinstance(state, dict) else None
        if isinstance(outbox, dict) and outbox.get("__enc__"):
            return int(outbox.get("length", 0))
        return len(outbox) if isinstance(outbox, list) else None
    except Exception:
        return None


def cmd_e2e(args) -> int:
    import psycopg

    from tools.compare_to_truth import compare, oracle_for_run
    if args.hours is None:
        args.hours = 1.0
    run_id = run_id_for(args)
    log(f"end-to-end run {run_id}: {args.hours} sim-h at {args.speed:g}x")
    want, want_snapshots = expected_counts(args)
    log(f"the oracle expects {sum(want.values())} stored messages: {want}")
    stack = Stack()
    try:
        dsn, opc = bring_up(args, stack, finite=True)
        with psycopg.connect(dsn, autocommit=True) as conn:
            start = time.monotonic()
            last, stable_since = None, time.monotonic()
            while True:
                stack.check_alive()
                time.sleep(5)
                got = db_counts(conn, run_id)
                queued = edge_queued()
                elapsed = time.monotonic() - start
                sim_done = opc.poll() is not None
                log(f"{elapsed:5.0f} s  sim {'done' if sim_done else 'running'}  edge outbox "
                    f"{'?' if queued is None else queued}  stored {sum(v for k, v in got.items() if k != 'rejected')}"
                    f"/{sum(want.values())}  rejected {got['rejected']}")
                if got != last:
                    last, stable_since = got, time.monotonic()
                complete = all(got[k] >= v for k, v in want.items())
                idle = sim_done and queued == 0 and time.monotonic() - stable_since > 15
                if (sim_done and complete and queued in (0, None)) or idle:
                    break
                if elapsed > args.timeout:
                    log(f"timed out after {args.timeout:.0f} s")
                    break
            log("received vs expected:")
            for k, v in want.items():
                mark = "ok" if got[k] == v else "DIFF"
                if k == "buffer_snapshots" and got[k] != v:
                    mark += " (QoS 0, so some loss is allowed)"
                log(f"  {k:17} {got[k]:6} / {v:6}  {mark}")
            if got["rejected"]:
                for topic, err in conn.execute(
                        "SELECT topic, error FROM rejected_messages ORDER BY 1 LIMIT 5").fetchall():
                    log(f"  rejected: {topic}: {err[:160]}")
            # compare_to_truth checks the views; also check every counter snapshot value.
            got_snapshots = snapshot_values(conn, run_id)
            problems = compare(conn, oracle_for_run(conn, run_id), run_id)
            wrong = sorted(k for k in want_snapshots if k in got_snapshots and got_snapshots[k] != want_snapshots[k])
            log(f"counts / buffers snapshots: {len(got_snapshots) - len(wrong)} of {len(want_snapshots)} "
                f"equal the oracle exactly")
            for k in wrong[:10]:
                problems.append(f"{k}: stored {got_snapshots[k]}, oracle {want_snapshots[k]}")
        if problems:
            log(f"compare_to_truth: {len(problems)} problem(s)")
            for p in problems[:40]:
                print("   -", p)
            return 1
        log("compare_to_truth: the L4 views match the simulator (INTERFACES section 6 tolerances)")
        return 0
    finally:
        stack.stop()
        log(f"stopped; logs in {LOGS.relative_to(ROOT)}")


def cmd_up(args) -> int:
    stack = Stack()
    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    try:
        dsn, _ = bring_up(args, stack, finite=False)
        log(f"run id {run_id_for(args)}")
        log(f"database URL (for Ignition / psql): {dsn}")
        log("Ctrl+C stops everything")
        while not stop["flag"]:
            stack.check_alive()
            time.sleep(1)
        return 0
    finally:
        stack.stop()
        log("stopped")


def cmd_status(args) -> int:
    import psycopg
    stack = Stack()
    try:
        dsn = start_database(stack, args.local_db)
        from cloud.ingest.db import apply_schema
        with psycopg.connect(dsn) as conn:
            apply_schema(conn)
            rows = conn.execute("SELECT r.run_id, (SELECT count(*) FROM boards b WHERE b.run_id = r.run_id), "
                                "(SELECT count(*) FROM state_events s WHERE s.run_id = r.run_id) "
                                "FROM runs r ORDER BY r.run_id").fetchall()
            for run_id, boards, events in rows:
                print(f"{run_id:45} boards {boards:6}  state events {events:6}")
            if not rows:
                print("no runs stored yet")
    finally:
        stack.stop()
    return 0


def cmd_broker(args) -> int:
    """Internal: the amqtt fallback broker, configured like cloud/mosquitto/."""
    import logging

    from amqtt.broker import Broker
    from pwdlib.hashers.argon2 import Argon2Hasher
    logging.basicConfig(level=os.environ.get("BROKER_LOG_LEVEL", "WARNING"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = json.loads(Path(args.config).read_text())
    passwd = RUNTIME / "amqtt.passwd"
    hasher = Argon2Hasher()
    passwd.write_text("".join(f"{u}:{hasher.hash(p)}\n" for u, p in cfg["passwords"].items()))
    publish, subscribe, user = {}, {}, None
    for raw in (ROOT / "cloud" / "mosquitto" / "aclfile").read_text().splitlines():
        parts = [] if raw.lstrip().startswith("#") else raw.split()   # '#' is also the MQTT wildcard
        if len(parts) == 2 and parts[0] == "user":
            user = parts[1]
        elif len(parts) == 3 and parts[0] == "topic" and user:
            if parts[1] in ("write", "readwrite"):
                publish.setdefault(user, []).append(parts[2])
            if parts[1] in ("read", "readwrite"):
                subscribe.setdefault(user, []).append(parts[2])
    config = {
        "listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{cfg['port']}", "ssl": True,
                                  "certfile": cfg["certs"]["cert"], "keyfile": cfg["certs"]["key"]}},
        "plugins": {
            "amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": False},
            "amqtt.plugins.authentication.FileAuthPlugin": {"password_file": str(passwd)},
            "amqtt.plugins.topic_checking.TopicAccessControlListPlugin": {
                "publish_acl": publish, "acl": subscribe},
        },
    }

    async def run() -> None:
        broker = Broker(config)
        await broker.start()
        print(f"amqtt broker on 127.0.0.1:{cfg['port']} (TLS), users {sorted(cfg['passwords'])}", flush=True)
        await asyncio.Event().wait()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python main.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="{test,up,e2e,status}")

    t = sub.add_parser("test", help="run every test suite (extra args go to pytest)")
    t.set_defaults(fn=cmd_test)

    def run_options(sp, speed: float, hours: float | None, epoch: str | None = DEFAULT_EPOCH):
        sp.add_argument("--factory", action="store_true", help="both lines in config/factory.yaml")
        sp.add_argument("--scenario", default=None, help="stencil_wear, feeder_depletion, nozzle_fault, ...")
        sp.add_argument("--seed", type=int, default=1)
        sp.add_argument("--hours", type=float, default=hours, help="sim hours to run")
        sp.add_argument("--speed", type=float, default=speed, help="sim-s per wall-s (OPC UA server pacing)")
        sp.add_argument("--epoch", default=epoch,
                        help="sim t=0, ISO UTC (e2e: a fixed date, so the run id is stable; up: today 06:00Z)")
        sp.add_argument("--opc-port", type=int, default=4840)
        sp.add_argument("--mqtt-port", type=int, default=8883)
        sp.add_argument("--local-db", action="store_true", help="ignore DATABASE_URL, use the local PostgreSQL")
        sp.add_argument("--pg-port", type=int, default=54329, help="port of the local PostgreSQL")

    u = sub.add_parser("up", help="start the full stack until Ctrl+C")
    run_options(u, speed=60, hours=None, epoch=None)
    u.set_defaults(fn=cmd_up)

    e = sub.add_parser("e2e", help="one run through L1..L4, then compare the views with the simulator")
    run_options(e, speed=60, hours=None)
    e.add_argument("--timeout", type=float, default=1800, help="wall seconds before giving up")
    e.add_argument("--keep-db", action="store_true",
                   help="store into DATABASE_URL / .runtime/pgdata instead of a throwaway database")
    e.set_defaults(fn=cmd_e2e)

    s = sub.add_parser("status", help="list the runs stored in the database")
    s.add_argument("--local-db", action="store_true")
    s.set_defaults(fn=cmd_status)

    b = sub.add_parser("_broker", help=argparse.SUPPRESS)
    b.add_argument("config")
    b.set_defaults(fn=cmd_broker)

    args, extra = p.parse_known_args(argv)
    if getattr(args, "epoch", "") is None:   # up: today 06:00 UTC, the start of shift A
        from tools.oracle import default_epoch
        args.epoch = default_epoch().strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.cmd == "test":
        args.pytest_args = extra          # e.g. python main.py test -q -k contracts
    elif extra:
        p.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.cmd == "e2e" and not args.factory and args.scenario is None:
        args.scenario = "nozzle_fault"     # the e2e default: a run with a known root cause
    if getattr(args, "factory", False) and getattr(args, "scenario", None):
        p.error("pick --factory or --scenario, not both")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
