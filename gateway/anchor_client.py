"""
Sends Merkle roots to the blockchain: anchor(root, count, ts), and tells the gateway when each
transaction is confirmed in a block.

Two background threads do all the blockchain work (so the gateway never needs one thread per batch):

    sender  - takes jobs from a queue, signs one transaction per job (with its own nonce) and sends
              them to the node. Several waiting jobs are sent in ONE request (JSON-RPC batch).
    tracker - once every 50 ms asks "is there a new block?". For a new block it reads the list of
              transaction hashes in it and confirms the jobs whose transaction is there.
              One lookup per block, not one per transaction, so waiting costs almost nothing.

Where to send is read from chain/deployment.json, written by chain/deploy.py.
If that file does not exist, CHAIN_READY is False and nothing is sent.
"""
import os
import json
import time
import queue
import threading
import requests
from web3 import Web3

DEPLOYMENT_FILE = "chain/deployment.json"
TRACKER_POLL_SECONDS = 0.05    # how often we ask "is there a new block?" -> precision of t_confirmed
TX_TIMEOUT_SECONDS = 60        # a transaction not in a block after this long is given up (status "timeout")
GAS_LIMIT = 200_000            # more than enough for one anchor() call
MAX_SEND_BATCH = 100           # at most this many transactions in one request
# Besu refuses a transaction whose nonce is more than 200 ahead of the account's confirmed nonce
# ("Transaction nonce is too distant"). So at most this many transactions may be sent and not yet
# mined; the rest wait in the queue. With a block every 2 s this caps one account at about
# MAX_IN_FLIGHT / 2 transactions per second, which is what saturates the chain in full-record mode.
MAX_IN_FLIGHT = 150
SEND_RETRIES = 3               # a rejected transaction is sent again this many times

CHAIN_READY = os.path.exists(DEPLOYMENT_FILE)

w3 = None
contract = None
account = None
rpc_url = None
next_nonce = None

# Jobs waiting to be sent, and transactions sent but not yet confirmed
send_queue = queue.Queue()
pending = {}                      # tx hash (text) -> job
pending_lock = threading.Lock()
counters = {"sent": 0, "confirmed": 0, "send_errors": 0, "retries": 0, "timeouts": 0}
counters_lock = threading.Lock()
http = requests.Session()         # one open connection, reused for every request


def rpc_call(method, params):
    """One JSON-RPC call to the node; returns the result."""
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    answer = http.post(rpc_url, json=body, timeout=30).json()
    if "error" in answer:
        raise RuntimeError(f"{method}: {answer['error']}")
    return answer["result"]


if CHAIN_READY:
    with open(DEPLOYMENT_FILE) as f:
        deployment = json.load(f)
    # inside a container the node is reached as besu-node1, not 127.0.0.1 -> RPC_URL wins over the file
    rpc_url = os.environ.get("RPC_URL", deployment["rpc_url"])
    w3 = Web3(Web3.HTTPProvider(rpc_url))
    contract = w3.eth.contract(address=deployment["address"], abi=deployment["abi"])
    account = w3.eth.account.from_key(deployment["gateway_private_key"])
    # Every transaction of an account has a number (nonce): 0, 1, 2, ... The node only accepts them
    # in order. We count them ourselves, starting from what the chain already knows.
    next_nonce = int(rpc_call("eth_getTransactionCount", [account.address, "pending"]), 16)


def submit(job):
    """Hand one anchor job to the sender and return at once. The job is a dict with:
        root, count, ts_ms       - what goes on the chain
        on_done(job)             - called from the tracker thread when the job has an outcome;
                                   before that call the job also holds: t_tx_sent, t_confirmed,
                                   block_number, status ("confirmed", "failed", "send_error", "timeout")
    """
    if not CHAIN_READY:
        job["t_tx_sent"] = time.time()
        job["t_confirmed"] = None
        job["block_number"] = None
        job["status"] = "no_chain_yet"
        job["on_done"](job)
        return
    send_queue.put(job)


def pending_count():
    """Jobs not finished yet: waiting to be sent + sent but not confirmed. This is the anchoring backlog."""
    with pending_lock:
        in_blocks_pending = len(pending)
    return send_queue.qsize() + in_blocks_pending


def get_counters():
    with counters_lock:
        return dict(counters)


# ---------- Sender thread ----------

def sender_loop():
    global next_nonce
    print(f"anchor client: account {account.address}, first nonce {next_nonce}")
    while True:
        # Flow control: never have more than MAX_IN_FLIGHT transactions sent and not yet mined
        with pending_lock:
            free = MAX_IN_FLIGHT - len(pending)
        if free <= 0:
            time.sleep(0.02)
            continue
        try:
            job = send_queue.get(timeout=0.1)  # waits until there is something to send
        except queue.Empty:
            continue
        jobs = [job]
        while len(jobs) < min(free, MAX_SEND_BATCH):
            try:
                jobs.append(send_queue.get_nowait())
            except queue.Empty:
                break

        # Sign every job with its own nonce
        raws = []
        for job in jobs:
            data = contract.encode_abi("anchor", args=[job["root"], job["count"], job["ts_ms"]])
            transaction = {"to": contract.address, "value": 0, "data": data, "gas": GAS_LIMIT,
                           "gasPrice": 0, "nonce": next_nonce, "chainId": deployment["chain_id"]}
            signed = account.sign_transaction(transaction)
            job["tx_hash"] = "0x" + signed.hash.hex().removeprefix("0x")
            raws.append("0x" + signed.raw_transaction.hex().removeprefix("0x"))
            next_nonce = next_nonce + 1
            with pending_lock:
                pending[job["tx_hash"]] = job          # registered BEFORE sending: never miss a fast block

        # Send them all in one request. A rejected one is sent again a few times: the same signed
        # transaction, so its nonce is kept and no gap appears.
        todo = list(range(len(jobs)))
        for attempt in range(SEND_RETRIES + 1):
            if len(todo) == 0:
                break
            body = [{"jsonrpc": "2.0", "id": i, "method": "eth_sendRawTransaction", "params": [raws[i]]}
                    for i in todo]
            try:
                answers = http.post(rpc_url, json=body, timeout=30).json()
                if isinstance(answers, dict):          # the node answered with one error for the whole request
                    answers = [{"id": i, "error": answers.get("error", answers)} for i in todo]
            except Exception as error:
                answers = [{"id": i, "error": str(error)} for i in todo]
            t_sent = time.time()
            failed = []
            for answer in answers:
                i = answer["id"]
                error = answer.get("error")
                already_known = error is not None and "known" in str(error).lower()
                if error is None or already_known:
                    jobs[i]["t_tx_sent"] = t_sent
                    with counters_lock:
                        counters["sent"] += 1
                else:
                    failed.append(i)
            if len(failed) > 0 and attempt < SEND_RETRIES:
                with counters_lock:
                    counters["retries"] += len(failed)
                time.sleep(0.2)
            todo = failed

        for i in todo:                                 # still rejected after all retries
            job = jobs[i]
            with pending_lock:
                pending.pop(job["tx_hash"], None)
            with counters_lock:
                counters["send_errors"] += 1
            job["t_tx_sent"] = time.time()
            job["t_confirmed"] = None
            job["block_number"] = None
            job["status"] = "send_error"
            job["on_done"](job)


# ---------- Tracker thread ----------

def finish(job, t_confirmed, block_number, status):
    job["t_confirmed"] = t_confirmed
    job["block_number"] = block_number
    job["status"] = status
    job["on_done"](job)


def tracker_loop():
    last_block = int(rpc_call("eth_blockNumber", []), 16)
    while True:
        time.sleep(TRACKER_POLL_SECONDS)
        try:
            latest = int(rpc_call("eth_blockNumber", []), 16)
            while last_block < latest:
                block_number = last_block + 1
                t_seen = time.time()
                block = rpc_call("eth_getBlockByNumber", [hex(block_number), False])
                for tx_hash in block["transactions"]:
                    with pending_lock:
                        job = pending.pop(tx_hash.lower(), None)
                    if job is None:
                        continue                       # not ours (e.g. the contract deployment)
                    receipt = rpc_call("eth_getTransactionReceipt", [tx_hash])
                    status = "confirmed" if int(receipt["status"], 16) == 1 else "failed"
                    with counters_lock:
                        counters["confirmed"] += 1
                    finish(job, t_seen, block_number, status)
                last_block = block_number
        except Exception as error:
            print(f"tracker: {error}")
            time.sleep(0.5)

        # Give up on transactions that stayed too long without a block
        now = time.time()
        with pending_lock:
            late = [h for h, j in pending.items() if j.get("t_tx_sent") is not None
                    and now - j["t_tx_sent"] > TX_TIMEOUT_SECONDS]
            late_jobs = [pending.pop(h) for h in late]
        for job in late_jobs:
            with counters_lock:
                counters["timeouts"] += 1
            finish(job, None, None, "timeout")


def drain(max_seconds):
    """At the end of a run: wait for the sent transactions to be confirmed, at most max_seconds."""
    end = time.time() + max_seconds
    while time.time() < end and pending_count() > 0:
        time.sleep(0.2)


def abandon_remaining():
    """Whatever is still not confirmed gets the status "unconfirmed" (the run ended before the chain caught up)."""
    jobs = []
    while True:
        try:
            jobs.append(send_queue.get_nowait())
        except queue.Empty:
            break
    with pending_lock:
        jobs.extend(pending.values())
        pending.clear()
    for job in jobs:
        if job.get("t_tx_sent") is None:
            job["t_tx_sent"] = None
        finish(job, None, None, "unconfirmed")
    return len(jobs)


if CHAIN_READY:
    threading.Thread(target=sender_loop, daemon=True).start()
    threading.Thread(target=tracker_loop, daemon=True).start()


# ---------- Helpers for the tamper test ----------

def get_batch(root):
    """What the chain says about this root: (count, ts, block number). count 0 = never anchored."""
    count, ts, block_number = contract.functions.batches(root).call()
    return count, ts, block_number


def is_anchored(root):
    """How many messages the chain says this root has (0 = never anchored)."""
    return get_batch(root)[0]
