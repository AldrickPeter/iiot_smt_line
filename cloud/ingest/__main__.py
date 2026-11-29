"""MQTT -> database ingest service (L4).

    python -m cloud.ingest

Subscribes to smt/v1/# and stores every message with cloud.ingest.store.
Settings come from environment variables (see cloud/README.md):

    DATABASE_URL      postgres://... (hosted: sslmode=require is enforced);
                      INGEST_DATABASE_URL wins if set, L4_DSN is the old name
    MQTT_HOST         broker host                      (default localhost)
    MQTT_PORT         8883 with TLS, 1883 without       (default 8883)
    MQTT_USER / MQTT_PASSWORD
    MQTT_CA           path to certs/ca.crt; unset = no TLS
    MQTT_CLIENT_ID    fixed id so the broker queues QoS 1 while we are away (default ingest-1)
    MQTT_TOPIC        default smt/v1/#
    L4_APPLY_SCHEMA   1 = run cloud/sql/*.sql at start (default 1)

Delivery: QoS 1, persistent session (clean_session false). A message is
acknowledged to the broker only after it is committed, so a crash loses
nothing; the broker redelivers and the msg_id key drops the duplicate.
"""

from __future__ import annotations

import logging
import os
import signal
import ssl
import threading

import paho.mqtt.client as mqtt
import psycopg

from cloud.ingest.db import apply_schema, dsn_from_env
from cloud.ingest.store import store_message
from cloud.seed.master import seed_defaults, seed_for_run

log = logging.getLogger("cloud.ingest")


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = psycopg.connect(dsn_from_env("INGEST_DATABASE_URL", "DATABASE_URL", "L4_DSN"))
    if os.environ.get("L4_APPLY_SCHEMA", "1") == "1":
        log.info("schema: %s", ", ".join(apply_schema(conn)))
    seed_defaults(conn)
    conn.commit()

    lock = threading.Lock()
    stats = {"inserted": 0, "duplicate": 0, "rejected": 0}
    topic = os.environ.get("MQTT_TOPIC", "smt/v1/#")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=os.environ.get("MQTT_CLIENT_ID", "ingest-1"),
                         clean_session=False, manual_ack=True)
    if os.environ.get("MQTT_USER"):
        client.username_pw_set(os.environ["MQTT_USER"], os.environ.get("MQTT_PASSWORD"))
    if os.environ.get("MQTT_CA"):
        client.tls_set(ca_certs=os.environ["MQTT_CA"], tls_version=ssl.PROTOCOL_TLS_CLIENT)

    def on_connect(client, userdata, flags, reason_code, properties):
        log.info("connected to broker (%s), subscribing %s", reason_code, topic)
        client.subscribe(topic, qos=1)

    def on_message(client, userdata, msg):
        with lock:
            try:
                result = store_message(conn, msg.topic, msg.payload, on_run=seed_for_run)
                conn.commit()
            except (psycopg.DataError, psycopg.IntegrityError) as exc:
                # The message itself is bad (e.g. an unparsable timestamp): keep it, ack it,
                # so it is not redelivered forever.
                conn.rollback()
                conn.execute("INSERT INTO rejected_messages (topic, payload, error) VALUES (%s, %s, %s)",
                             (msg.topic, msg.payload.decode("utf-8", "replace"), str(exc)))
                conn.commit()
                result = "rejected"
            except psycopg.Error:
                # Database trouble: do not ack, the broker redelivers after we restart.
                log.exception("database error on %s; stopping without acknowledging", msg.topic)
                conn.rollback()
                stop.set()
                return
            stats[result] += 1
            total = sum(stats.values())
            if total % 1000 == 0:
                log.info("messages: %s", stats)
        client.ack(msg.mid, msg.qos)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(os.environ.get("MQTT_HOST", "localhost"), int(os.environ.get("MQTT_PORT", "8883")))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    client.loop_start()
    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
        conn.close()
        log.info("stopped, %s", stats)


if __name__ == "__main__":
    main()
