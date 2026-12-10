"""
The gateway: receives the sensor messages from Mosquitto, checks them, stores them in InfluxDB
and (in the chain modes) puts Merkle roots on the blockchain.

Usage (from the repository folder):
    python gateway/gateway.py              -> mode "nochain"    (no blockchain, the reference)
    python gateway/gateway.py anchoring    -> mode "anchoring"  (500 ms batches, one Merkle root per batch)
    python gateway/gateway.py fullrecord   -> mode "fullrecord" (one transaction per message)

How the work is split between threads (parts of the program that run at the same time):
    MQTT thread   - receives a message, notes t_gw and puts it in the queue. Nothing else.
    workers       - WORKERS threads take messages from the queue: verify, store in InfluxDB,
                    add to the batch (anchoring) or hand the message to the chain (fullrecord).
    main loop     - every batch window closes the batch (anchoring); every second writes the stats.
    chain threads - in anchor_client.py: one sender and one tracker for ALL transactions.
The queue between the MQTT thread and the workers is the gateway BACKLOG we have to measure.
"""
import os
import sys
import csv
import json
import time
import queue
import signal
import threading
import paho.mqtt.client as mqtt
from nacl.signing import VerifyKey
from nacl.exceptions import BadSignatureError
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

import merkle
import anchor_client

# ---------- Settings ----------

MODE = "nochain"
if len(sys.argv) > 1:
    MODE = sys.argv[1]
if MODE not in ["nochain", "anchoring", "fullrecord"]:
    print("Mode must be 'nochain', 'anchoring' or 'fullrecord'")
    sys.exit(1)

# Batch window, default 500 ms; the matrix also needs 250 and 1000:
#    BATCH_MS=250 python gateway/gateway.py anchoring
BATCH_SECONDS = int(os.environ.get("BATCH_MS", "500")) / 1000
MAX_AGE_SECONDS = 5      # older messages are rejected

# How many worker threads store messages in parallel. One worker waits for every database write,
# so at 200 devices (about 470 msg/s) it is at its limit. Several workers keep the queue short.
WORKERS = int(os.environ.get("WORKERS", "8"))

# At the end of a run: how long to wait for the last transactions to be confirmed
DRAIN_SECONDS = int(os.environ.get("DRAIN_SECONDS", "15"))

MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")

# The sensors' PUBLIC keys (written by edge/main.py). With a public key we can only
# VERIFY a signature, not create one -> the gateway cannot forge sensor messages.
PUBLIC_KEYS_FILE = "edge/keys/public_keys.json"
public_keys = {}

# InfluxDB connection settings (must match compose/docker-compose.yml)
INFLUX_URL = os.environ.get("INFLUX_URL", "http://127.0.0.1:8086")
INFLUX_TOKEN = "token_secret_proiect5"
INFLUX_ORG = "proiect5"
INFLUX_BUCKET = "iot_data"

influx_client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG,
                               connection_pool_maxsize=WORKERS + 4)
write_api = influx_client.write_api(write_options=SYNCHRONOUS)

# ---------- Log files (all in results/, same name start for one run) ----------
#   results/anchoring_20261105_101500.csv          one row per message
#   results/anchoring_20261105_101500_batches.csv  one row per batch / per anchored message (chain modes)
#   results/anchoring_20261105_101500_gateway.csv  one row per second: backlog, CPU, chain backlog

# run_experiments.py can choose the folder and add a tag (e.g. the seed) to the names
RESULTS_DIR = os.environ.get("RESULTS_DIR", "results")
RUN_TAG = os.environ.get("RUN_TAG", "")

os.makedirs(RESULTS_DIR, exist_ok=True)
run_name = f"{RESULTS_DIR}/{MODE}_{time.strftime('%Y%m%d_%H%M%S')}"
if RUN_TAG != "":
    run_name = run_name + "_" + RUN_TAG

message_file = open(run_name + ".csv", "w", newline="")
message_log = csv.writer(message_file)
message_log.writerow(["device_id", "type", "seq", "size_bytes", "msg_bytes",
                      "t_pub", "t_gw", "t_db", "verify_us", "status", "batch_id"])
message_log_lock = threading.Lock()   # several workers write at the same time

batch_file = None
batch_log = None
batch_log_lock = threading.Lock()     # the chain tracker thread and the main loop may write at the same time
if MODE != "nochain":
    batch_file = open(run_name + "_batches.csv", "w", newline="")
    batch_log = csv.writer(batch_file)
    batch_log.writerow(["batch_id", "count", "root", "proof_bytes",
                        "t_batch_close", "t_tx_sent", "t_confirmed", "block_number", "status"])

stats_file = open(run_name + "_gateway.csv", "w", newline="")
stats_log = csv.writer(stats_file)
stats_log.writerow(["t", "backlog", "cpu_percent", "saved", "rejected",
                    "anchor_pending", "tx_confirmed", "tx_failed"])

# ---------- Shared state ----------

incoming = queue.Queue()      # messages waiting for a worker = the backlog

current_batch = []            # messages of the batch that is still open (anchoring)
current_batch_id = 1
batch_lock = threading.Lock()  # the workers add to the batch while the main loop closes it

totals = {"saved": 0, "rejected": 0, "tx_confirmed": 0, "tx_failed": 0}
totals_lock = threading.Lock()  # several workers count at the same time

next_record_id = 1            # fullrecord: every message is its own "batch" with its own number
record_id_lock = threading.Lock()


# ---------- Signatures ----------

def load_public_keys():
    """(Re)read the public keys file. Called again when an unknown sensor shows up,
    because the sensors may have been started after the gateway."""
    global public_keys
    if os.path.exists(PUBLIC_KEYS_FILE):
        with open(PUBLIC_KEYS_FILE) as f:
            public_keys = json.load(f)


def signature_is_valid(message, received_sig):
    """True if the signature was made with the private key of the sensor named in the message."""
    device_id = message.get("device_id")
    if device_id not in public_keys:
        load_public_keys()
    if device_id not in public_keys:
        return False  # unknown sensor

    verify_key = VerifyKey(bytes.fromhex(public_keys[device_id]))
    signed_text = json.dumps(message, sort_keys=True).encode('utf-8')
    try:
        verify_key.verify(signed_text, bytes.fromhex(received_sig))
        return True
    except (BadSignatureError, ValueError):
        return False  # wrong signature, or "sig" is not even valid hex text


# ---------- Receiving (MQTT thread) ----------

def on_mqtt_message(client, userdata, msg):
    """Runs for every message. Only notes the arrival time and queues the message,
    so receiving never waits for the database or the blockchain."""
    t_gw = time.time()
    incoming.put([t_gw, msg.topic, msg.payload])


def on_mqtt_connect(client, userdata, flags, reason_code, properties):
    """Runs after every (re)connection to Mosquitto. Subscribing here, and not only once at
    the start, means the gateway keeps receiving even if Mosquitto is restarted."""
    client.subscribe("sensors/#")  # # = every topic under sensors/
    print("Connected to Mosquitto, subscribed to sensors/#")


# ---------- Chain outcome (called by the chain tracker thread) ----------

def on_anchor_done(job):
    """A root has an outcome (confirmed, failed, timeout...): write its row in the batch log."""
    with batch_log_lock:
        batch_log.writerow([job["batch_id"], job["count"], job["root"].hex(), job["proof_bytes"],
                            job["t_batch_close"], job["t_tx_sent"], job["t_confirmed"],
                            job["block_number"], job["status"]])
    with totals_lock:
        if job["status"] == "confirmed":
            totals["tx_confirmed"] += 1
        else:
            totals["tx_failed"] += 1
    if MODE == "anchoring" and job["status"] == "confirmed":
        print(f"batch {job['batch_id']}: {job['count']} messages, root {job['root'].hex()[:12]}... "
              f"confirmed in block {job['block_number']}")


# ---------- Processing (worker threads) ----------

def write_message_log(message, sensor_type, msg_bytes, t_gw, t_db, verify_us, status, batch_id):
    # size_bytes = payload only (200/300/500), msg_bytes = whole MQTT message (for the load in kbps)
    with message_log_lock:
        message_log.writerow([message.get("device_id"), sensor_type, message.get("seq"),
                              len(message.get("payload", "")), msg_bytes, message.get("ts_device"),
                              t_gw, t_db, round(verify_us, 1), status, batch_id])


def process_message(t_gw, topic, raw_payload):
    global next_record_id
    sensor_type = topic.split("/")[-1]    # "sensors/traffic" -> "traffic"
    msg_bytes = len(raw_payload)
    message = json.loads(raw_payload.decode('utf-8'))

    # Take the signature out of the message (empty text if the message has no signature)
    received_sig = message.pop("sig", "")

    # 1. Verify the signature, and measure how long that takes (KPI: µs per message)
    verify_start = time.perf_counter()
    sig_ok = signature_is_valid(message, received_sig)
    verify_us = (time.perf_counter() - verify_start) * 1_000_000

    if not sig_ok:
        print(f"invalid signature from {message.get('device_id')}: rejected")
        write_message_log(message, sensor_type, msg_bytes, t_gw, "", verify_us, "invalid_signature", "")
        with totals_lock:
            totals["rejected"] += 1
        return

    # 2. Reject messages that are too old (protection against replaying old messages)
    if t_gw - message["ts_device"] > MAX_AGE_SECONDS:
        print(f"message from {message['device_id']} older than {MAX_AGE_SECONDS} s: rejected")
        write_message_log(message, sensor_type, msg_bytes, t_gw, "", verify_us, "too_old", "")
        with totals_lock:
            totals["rejected"] += 1
        return

    # 3. Store the FULL original record (raw record) in InfluxDB
    point_time_ns = time.time_ns()   # remembered: the Merkle proof is added to this same point later
    point = Point("sensor_measurements") \
        .tag("device_id", message["device_id"]) \
        .tag("type", sensor_type) \
        .field("seq", message["seq"]) \
        .field("ts_device", message["ts_device"]) \
        .field("payload", message["payload"]) \
        .field("sig", received_sig) \
        .field("size_bytes", len(message["payload"])) \
        .time(point_time_ns, WritePrecision.NS)

    batch_id = ""
    root = None
    if MODE == "fullrecord":
        # One message = one "batch" of one leaf: its root is the leaf hash, its proof is empty.
        # Written together with the record, so there is only one InfluxDB write per message.
        message["sig"] = received_sig
        root = merkle.hash_leaf(merkle.record_bytes(message))
        with record_id_lock:
            batch_id = next_record_id
            next_record_id += 1
        point = point.field("batch_id", batch_id).field("merkle_proof", "[]")

    write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)
    t_db = time.time()               # moment InfluxDB confirmed the write

    # 4a. Anchoring mode: the message joins the batch that is open right now
    if MODE == "anchoring":
        message["sig"] = received_sig   # the record in the tree is the full message, with signature
        with batch_lock:
            current_batch.append({"record": message, "type": sensor_type,
                                  "point_time_ns": point_time_ns})
            batch_id = current_batch_id

    # 4b. Full-record mode: the message's own root goes to the chain right away
    if MODE == "fullrecord":
        anchor_client.submit({"batch_id": batch_id, "root": root, "count": 1, "ts_ms": int(t_db * 1000),
                              "proof_bytes": 0, "t_batch_close": t_db, "on_done": on_anchor_done})

    write_message_log(message, sensor_type, msg_bytes, t_gw, t_db, verify_us, "ok", batch_id)
    with totals_lock:
        totals["saved"] += 1


def worker_loop():
    while True:
        t_gw, topic, raw_payload = incoming.get()   # waits until there is a message
        try:
            process_message(t_gw, topic, raw_payload)
        except Exception as error:
            print(f"could not process a message: {error}")


# ---------- Batches (main loop) ----------

def close_batch():
    """Close the open batch, build its Merkle tree, store the proofs, hand the root to the chain."""
    global current_batch, current_batch_id

    with batch_lock:
        items = current_batch
        batch_id = current_batch_id
        current_batch = []
        current_batch_id = current_batch_id + 1
    t_batch_close = time.time()

    if len(items) == 0:
        return  # nothing arrived in this window

    # Merkle tree: one leaf per message, in the order they arrived
    leaves = []
    for item in items:
        leaves.append(merkle.hash_leaf(merkle.record_bytes(item["record"])))
    levels = merkle.build_tree(leaves)
    root = merkle.get_root(levels)

    # Add batch id and proof to each stored record: same measurement, tags and time
    # as the record itself, so InfluxDB adds these fields to the existing point
    points = []
    proof_bytes = 0
    for i in range(len(items)):
        proof = merkle.get_proof(levels, i)
        proof_bytes = max(proof_bytes, 32 * len(proof))   # largest proof in this batch
        point = Point("sensor_measurements") \
            .tag("device_id", items[i]["record"]["device_id"]) \
            .tag("type", items[i]["type"]) \
            .field("batch_id", batch_id) \
            .field("merkle_proof", json.dumps(proof)) \
            .time(items[i]["point_time_ns"], WritePrecision.NS)
        points.append(point)
    write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=points)

    # Hand the root to the chain threads and go on: waiting for a block takes about a second,
    # and meanwhile the next batches must keep closing on time
    anchor_client.submit({"batch_id": batch_id, "root": root, "count": len(items),
                          "ts_ms": int(t_batch_close * 1000), "proof_bytes": proof_bytes,
                          "t_batch_close": t_batch_close, "on_done": on_anchor_done})


# ---------- Gateway stats (main loop) ----------

last_stats = {"wall": time.time(), "cpu": time.process_time(), "saved": 0, "rejected": 0}


def write_stats():
    """Once per second: backlog, CPU used by the gateway, messages saved and rejected, chain backlog."""
    now = time.time()
    cpu_now = time.process_time()   # CPU seconds used by this program (all threads together)
    cpu_percent = 100 * (cpu_now - last_stats["cpu"]) / (now - last_stats["wall"])

    with totals_lock:
        saved_total = totals["saved"]
        rejected_total = totals["rejected"]
        tx_confirmed = totals["tx_confirmed"]
        tx_failed = totals["tx_failed"]
    saved = saved_total - last_stats["saved"]
    rejected = rejected_total - last_stats["rejected"]
    backlog = incoming.qsize()
    anchor_pending = 0
    if MODE != "nochain" and anchor_client.CHAIN_READY:
        anchor_pending = anchor_client.pending_count()

    stats_log.writerow([now, backlog, round(cpu_percent, 1), saved, rejected,
                        anchor_pending, tx_confirmed, tx_failed])
    stats_file.flush()
    if batch_file is not None:
        with batch_log_lock:
            batch_file.flush()
    with message_log_lock:
        message_file.flush()
    print(f"{saved} saved, {rejected} rejected, backlog {backlog}, CPU {cpu_percent:.0f}%, "
          f"chain pending {anchor_pending}")

    last_stats["wall"] = now
    last_stats["cpu"] = cpu_now
    last_stats["saved"] = saved_total
    last_stats["rejected"] = rejected_total


# ---------- Start ----------

def stop_on_sigterm(signum, frame):
    raise KeyboardInterrupt()


signal.signal(signal.SIGTERM, stop_on_sigterm)   # "docker stop" and "kill" end the program cleanly too
# A program started in the background by a script ignores Ctrl+C (SIGINT) unless it asks for it:
signal.signal(signal.SIGINT, signal.default_int_handler)

load_public_keys()

mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
mqtt_client.on_connect = on_mqtt_connect
mqtt_client.on_message = on_mqtt_message
mqtt_client.connect(MQTT_HOST, 1883)
mqtt_client.loop_start()            # MQTT thread starts: connects, subscribes, receives

for _ in range(WORKERS):
    threading.Thread(target=worker_loop, daemon=True).start()

print(f"Gateway running in mode '{MODE}', {WORKERS} workers, batch window {BATCH_SECONDS * 1000:.0f} ms. "
      f"Logs: {run_name}*.csv. Waiting for data...")
if MODE != "nochain" and not anchor_client.CHAIN_READY:
    print("blockchain client not ready (chain/deployment.json missing): roots are built but not sent")

next_batch_close = time.time() + BATCH_SECONDS
next_stats = time.time() + 1
try:
    while True:
        time.sleep(0.01)
        now = time.time()
        if MODE == "anchoring" and now >= next_batch_close:
            close_batch()
            next_batch_close = next_batch_close + BATCH_SECONDS
        if now >= next_stats:
            write_stats()
            next_stats = next_stats + 1
except KeyboardInterrupt:
    print("\nStopping...")
finally:
    mqtt_client.loop_stop()
    if MODE != "nochain" and anchor_client.CHAIN_READY:
        if MODE == "anchoring":
            close_batch()                         # the batch that was still open
        anchor_client.drain(DRAIN_SECONDS)        # wait for the last blocks
        left = anchor_client.abandon_remaining()  # whatever is still not confirmed
        if left > 0:
            print(f"{left} transactions were not confirmed before the end of the run")
    write_stats()
    print("Stopped.")
    message_file.close()
    stats_file.close()
    if batch_file is not None:
        batch_file.close()
