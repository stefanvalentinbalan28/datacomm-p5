"""
Tamper test (project statement, P3): modify data and show that every change is detected.

    python tamper_test.py

Needs the services running (cd compose && docker compose up -d) and the Anchor contract deployed
(python chain/deploy.py). It does everything itself, in about 40 seconds:

    1. Starts the gateway in anchoring mode and publishes through MQTT:
         - 40 genuine messages from 8 test devices (signed like the real sensors),
         - 1 message whose payload was changed AFTER signing           -> "payload in flight"
         - 1 genuine, correctly signed message that is 30 s old       -> replay
    2. Stops the gateway (all batches get confirmed on the chain).
    3. Takes one stored record out of InfluxDB and checks it:
         signature valid?  and  does its Merkle proof lead to a root that the chain knows?
    4. TEST A  modifies that record in InfluxDB (changes the payload)   -> "record at rest"
       TEST B  deletes another record of the same batch                 -> deletion
       and checks again.

What "detected" means:
    - in flight: the gateway rejects the message (status invalid_signature in the message log);
    - at rest, changed record: the signature no longer fits AND the Merkle proof now leads to a root
      that was never anchored;
    - deleted record: fewer records are left in InfluxDB than the number the chain stored for the batch.

The result is written to results/tamper_<time>/tamper_report.md (and .json).
"""
import os
import sys
import csv
import json
import time
import signal
import hashlib
import subprocess
import urllib.request
from datetime import datetime, timezone, timedelta

sys.path.insert(0, "gateway")

import paho.mqtt.client as mqtt
from nacl.signing import SigningKey, VerifyKey
from nacl.exceptions import BadSignatureError
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

import merkle

SEED = 1
DEVICES = 8
GENUINE_MESSAGES = 40
PUBLIC_KEYS_FILE = "edge/keys/public_keys.json"
INFLUX_URL = "http://127.0.0.1:8086"
INFLUX_TOKEN = "token_secret_proiect5"
INFLUX_ORG = "proiect5"
INFLUX_BUCKET = "iot_data"
RUN_START = int(time.time())     # when this test run started: older test records are ignored


def private_key_of(device_id):
    """The same rule as in edge/main.py: the key is derived from the seed and the device name."""
    return SigningKey(hashlib.sha256(f"{SEED}:{device_id}".encode("utf-8")).digest())


def signed_message(device_id, seq, payload, ts_device):
    message = {"device_id": device_id, "ts_device": ts_device, "seq": seq, "payload": payload}
    text = json.dumps(message, sort_keys=True).encode("utf-8")
    message["sig"] = private_key_of(device_id).sign(text).signature.hex()
    return message


def root_from_proof(leaf, proof):
    """Walk from a leaf up to the root using its proof (the sibling hashes)."""
    current = leaf
    for side, sibling_hex in proof:
        sibling = bytes.fromhex(sibling_hex)
        if side == "L":
            current = merkle.hash_pair(sibling, current)
        else:
            current = merkle.hash_pair(current, sibling)
    return current


def signature_ok(record):
    """Is the signature of this stored record correct for its device?"""
    message = {"device_id": record["device_id"], "ts_device": record["ts_device"],
               "seq": record["seq"], "payload": record["payload"]}
    text = json.dumps(message, sort_keys=True).encode("utf-8")
    verify_key = private_key_of(record["device_id"]).verify_key
    try:
        verify_key.verify(text, bytes.fromhex(record["sig"]))
        return True
    except (BadSignatureError, ValueError):
        return False


def check_record(record):
    """Everything we can check about one stored record. Returns a dict."""
    import anchor_client
    proof = json.loads(record["merkle_proof"])
    full = {"device_id": record["device_id"], "ts_device": record["ts_device"], "seq": record["seq"],
            "payload": record["payload"], "sig": record["sig"]}
    leaf = merkle.hash_leaf(merkle.record_bytes(full))
    root = root_from_proof(leaf, proof)
    count, ts, block_number = anchor_client.get_batch(root)
    return {"signature_valid": signature_ok(record),
            "root": root.hex(),
            "root_on_chain": count > 0,
            "batch_count_on_chain": count,
            "block_number": block_number,
            "proof_hashes": len(proof),
            "proof_bytes": 32 * len(proof)}


def read_records(influx):
    """All test records in InfluxDB, with the exact timestamp in nanoseconds (t_ns)."""
    flux = f'''
        from(bucket: "{INFLUX_BUCKET}") |> range(start: {RUN_START})
          |> filter(fn: (r) => r._measurement == "sensor_measurements" and r.device_id =~ /^tamper_/)
          |> pivot(rowKey: ["_time", "device_id", "type"], columnKey: ["_field"], valueColumn: "_value")
          |> map(fn: (r) => ({{r with t_ns: uint(v: r._time)}}))
    '''
    records = []
    for table in influx.query_api().query(flux, org=INFLUX_ORG):
        for row in table.records:
            values = row.values
            if "merkle_proof" not in values or "batch_id" not in values:
                continue
            records.append({"device_id": values["device_id"], "type": values["type"],
                            "seq": int(values["seq"]), "ts_device": float(values["ts_device"]),
                            "payload": values["payload"], "sig": values["sig"],
                            "batch_id": int(values["batch_id"]), "merkle_proof": values["merkle_proof"],
                            "t_ns": int(values["t_ns"])})
    return records


def main():
    stamp = time.strftime("%Y%m%d_%H%M%S")
    folder = f"results/tamper_{stamp}"
    os.makedirs(folder, exist_ok=True)
    report = {"time": stamp, "results": {}}

    if not os.path.exists("chain/deployment.json"):
        print("The Anchor contract is not deployed. Run: python chain/deploy.py")
        sys.exit(1)

    # ---------- 1. public keys of the test devices, gateway, messages ----------
    device_ids = [f"tamper_{i}" for i in range(1, DEVICES + 1)]
    os.makedirs("edge/keys", exist_ok=True)
    if os.path.exists(PUBLIC_KEYS_FILE):
        os.remove(PUBLIC_KEYS_FILE)      # may have been written by the sensors container: replace it, do not overwrite
    with open(PUBLIC_KEYS_FILE, "w") as f:
        json.dump({d: private_key_of(d).verify_key.encode().hex() for d in device_ids}, f, indent=1)

    gateway_env = os.environ.copy()
    gateway_env["RESULTS_DIR"] = folder
    gateway_env["RUN_TAG"] = "tamper"
    gateway_env["WORKERS"] = "2"
    gateway_log = open(f"{folder}/gateway.log", "w")
    gateway = subprocess.Popen([sys.executable, "-u", "gateway/gateway.py", "anchoring"], env=gateway_env,
                               stdout=gateway_log, stderr=subprocess.STDOUT)
    time.sleep(3)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.connect("127.0.0.1", 1883)
    client.loop_start()

    def publish(message):
        client.publish("sensors/traffic", json.dumps(message)).wait_for_publish()

    print("Publishing messages...")
    seq = {d: 1 for d in device_ids}
    for i in range(GENUINE_MESSAGES):
        device = device_ids[i % DEVICES]
        publish(signed_message(device, seq[device], "X" * 200, time.time()))
        seq[device] += 1
        time.sleep(0.07)

    # Tamper in flight: a genuine signed message, payload changed before it reaches the gateway
    attack = signed_message("tamper_1", 9001, "X" * 200, time.time())
    attack["payload"] = "Y" * 200
    publish(attack)
    # Replay: a genuine, correctly signed message that is 30 s old
    publish(signed_message("tamper_2", 9002, "X" * 200, time.time() - 30))

    time.sleep(6)          # the last batches close and get confirmed
    client.loop_stop()
    gateway.send_signal(signal.SIGINT)
    gateway.wait(timeout=60)
    gateway_log.close()

    # ---------- 2. result of the in-flight tests, from the gateway's own message log ----------
    message_file = [n for n in os.listdir(folder) if n.endswith("_tamper.csv")][0]
    statuses = {}
    with open(f"{folder}/{message_file}") as f:
        for row in csv.DictReader(f):
            statuses[(row["device_id"], row["seq"])] = row["status"]
    genuine_ok = sum(1 for key, status in statuses.items() if status == "ok")
    flight_status = statuses.get(("tamper_1", "9001"))
    replay_status = statuses.get(("tamper_2", "9002"))
    report["results"]["in_flight"] = {
        "genuine_messages_accepted": f"{genuine_ok} of {GENUINE_MESSAGES}",
        "payload_changed_in_flight": flight_status,
        "detected_in_flight": flight_status == "invalid_signature",
        "replayed_old_message": replay_status,
        "detected_replay": replay_status == "too_old"}

    # ---------- 3. records in InfluxDB, checked against the chain ----------
    influx = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    write_api = influx.write_api(write_options=SYNCHRONOUS)
    records = read_records(influx)
    by_batch = {}
    for record in records:
        by_batch.setdefault(record["batch_id"], []).append(record)
    # a batch with at least 4 records, so the proofs are not trivial
    batch_id = max(by_batch, key=lambda b: len(by_batch[b]))
    batch = sorted(by_batch[batch_id], key=lambda r: r["t_ns"])
    victim = batch[1]
    to_delete = batch[2]

    before = check_record(victim)
    report["results"]["record_before"] = {"device": victim["device_id"], "seq": victim["seq"], "batch": batch_id,
                                          **before}
    batch_count_on_chain = before["batch_count_on_chain"]

    # ---------- TEST A: change the payload of the stored record ----------
    changed = Point("sensor_measurements").tag("device_id", victim["device_id"]).tag("type", victim["type"]) \
        .field("payload", "TAMPERED" + victim["payload"][8:]).time(victim["t_ns"], WritePrecision.NS)
    write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=changed)
    time.sleep(1)
    after_records = [r for r in read_records(influx) if r["device_id"] == victim["device_id"]
                     and r["seq"] == victim["seq"]]
    after = check_record(after_records[0])
    report["results"]["record_at_rest_changed"] = {
        "payload_now": after_records[0]["payload"][:16] + "...",
        "signature_valid": after["signature_valid"],
        "root_on_chain": after["root_on_chain"],
        "detected_by_signature": not after["signature_valid"],
        "detected_by_merkle_proof": not after["root_on_chain"],
        "proof_bytes": before["proof_bytes"]}

    # ---------- TEST B: delete another record of the same batch ----------
    start = datetime.fromtimestamp((to_delete["t_ns"] - 1000) / 1e9, tz=timezone.utc)
    stop = datetime.fromtimestamp((to_delete["t_ns"] + 1000) / 1e9, tz=timezone.utc)
    influx.delete_api().delete(start, stop, f'device_id="{to_delete["device_id"]}"',
                               bucket=INFLUX_BUCKET, org=INFLUX_ORG)
    time.sleep(1)
    left = [r for r in read_records(influx) if r["batch_id"] == batch_id]
    # the other, untouched records of the batch can still be proven on their own
    others = [r for r in left if not (r["device_id"] == victim["device_id"] and r["seq"] == victim["seq"])]
    others_ok = sum(1 for r in others if check_record(r)["root_on_chain"] and signature_ok(r))
    report["results"]["record_deleted"] = {
        "records_on_chain_for_batch": batch_count_on_chain,
        "records_left_in_influxdb": len(left),
        "detected_by_count": len(left) < batch_count_on_chain,
        "other_records_still_provable": f"{others_ok} of {len(others)}"}

    # ---------- report ----------
    r = report["results"]
    all_detected = (r["in_flight"]["detected_in_flight"] and r["in_flight"]["detected_replay"]
                    and r["record_at_rest_changed"]["detected_by_signature"]
                    and r["record_at_rest_changed"]["detected_by_merkle_proof"]
                    and r["record_deleted"]["detected_by_count"])
    report["all_detected"] = all_detected
    with open(f"{folder}/tamper_report.json", "w") as f:
        json.dump(report, f, indent=1)

    yes = lambda value: "DETECTED" if value else "NOT DETECTED"
    lines = [
        "# Tamper test",
        "",
        f"Batch {batch_id}: {batch_count_on_chain} messages on the chain, proof of one record = "
        f"{before['proof_hashes']} hashes = {before['proof_bytes']} bytes.",
        "",
        "| Attack | How it is detected | Result |",
        "|---|---|---|",
        f"| Payload changed in flight (after signing) | gateway rejects it: status `{flight_status}` | {yes(r['in_flight']['detected_in_flight'])} |",
        f"| Old, correctly signed message sent again (replay) | gateway rejects it: status `{replay_status}` | {yes(r['in_flight']['detected_replay'])} |",
        f"| Stored record changed in InfluxDB | signature no longer valid | {yes(r['record_at_rest_changed']['detected_by_signature'])} |",
        f"| Stored record changed in InfluxDB | its Merkle proof leads to a root the chain does not know | {yes(r['record_at_rest_changed']['detected_by_merkle_proof'])} |",
        f"| Stored record deleted from InfluxDB | {len(left)} records left, chain says {batch_count_on_chain} | {yes(r['record_deleted']['detected_by_count'])} |",
        "",
        f"The record before the change: signature valid = {before['signature_valid']}, "
        f"root on chain = {before['root_on_chain']} (block {before['block_number']}).",
        f"After the deletion, the other records of the batch can still be proven on their own: "
        f"{r['record_deleted']['other_records_still_provable']}.",
        "",
        f"**All attacks detected: {all_detected}**",
    ]
    with open(f"{folder}/tamper_report.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nSaved in {folder}/")
    sys.exit(0 if all_detected else 1)


main()
