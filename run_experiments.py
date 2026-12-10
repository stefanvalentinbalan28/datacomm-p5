"""
Runs the experiments automatically, one after another, and draws the figures at the end.

Usage (from the repository folder, with the services started: cd compose && docker compose up -d,
and the contract deployed: python chain/deploy.py  - or let start.sh do both):

    python run_experiments.py --plan all        the whole final matrix: 50 runs of 120 s, about 2 hours
    python run_experiments.py --plan core       3 modes x {50, 200} devices x 5 seeds = 30 runs
    python run_experiments.py --plan sweeps     anchoring at 200 devices: block period {1, 5} s and
                                                batch window {250, 1000} ms, one at a time = 20 runs
    python run_experiments.py --plan demo       nochain + anchoring at 50 devices, seed 1 (2 runs)
    python run_experiments.py --plan all --smoke    the whole plan, but 1 seed and 40 s per run: a quick test
    python run_experiments.py --plan all --resume results/matrix_20261116_210000
                                                continue an interrupted matrix (finished runs are skipped)

To keep the laptop awake while it runs (it goes back to normal afterwards):
    systemd-inhibit --what=sleep:idle:handle-lid-switch --why="experiments" python run_experiments.py --plan all

Every run:
    1. makes sure the chain is healthy (and resets it if a previous run left it stuck),
    2. starts the gateway in the right mode (it writes its logs into the run folder),
    3. starts the sensors container with the right seed (netem is switched on inside it),
    4. lets everything run for the run length (default 120 s),
    5. stops the sensors, then the gateway (it waits for the last transactions), then waits until the
       chain has absorbed everything the gateway sent.
All logs go into one folder: results/matrix_<date>_<time>/   File names end with the run's settings:
    <mode>_<time>_d<devices>_s<seed>[_bp<block period>][_bw<batch window>].csv
"""
import os
import sys
import json
import time
import signal
import subprocess
import urllib.request

DEFAULT_RUN_SECONDS = 120
SEEDS = [1, 2, 3, 4, 5]
DEFAULT_BLOCK_PERIOD = 2
DEFAULT_BATCH_MS = 500
WORKERS = 8                      # gateway worker threads (the same in every run, so runs are comparable)
GATEWAY_START_SECONDS = 3
SENSORS_STOP_SECONDS = 4         # after the sensors stop: the last messages are still on their way
GATEWAY_STOP_TIMEOUT = 120       # the gateway may wait up to 15 s for the chain before it stops
CHAIN_SETTLE_TIMEOUT = 150       # after a run: wait this long for the chain to absorb what was sent

PUBLIC_KEYS_FILE = "edge/keys/public_keys.json"
DEPLOYMENT_FILE = "chain/deployment.json"
GENESIS_FILE = "besu/genesis.json"
RPC_URL = "http://127.0.0.1:8545"
NEEDED_SERVICES = ["mosquitto", "influxdb", "besu-node1", "besu-node2", "besu-node3", "besu-node4"]

# The environment of every docker compose call (the genesis file changes with the block period)
compose_env = {}


# ---------- The plan: which runs, in which order ----------

def make_plan(plan_name, seeds):
    """A list of runs. Every run is a dict: mode, devices, seed, block_period, batch_ms."""
    runs = []

    def run(mode, devices, seed, block_period=DEFAULT_BLOCK_PERIOD, batch_ms=DEFAULT_BATCH_MS):
        runs.append({"mode": mode, "devices": devices, "seed": seed,
                     "block_period": block_period, "batch_ms": batch_ms})

    if plan_name == "demo":
        run("nochain", 50, 1)
        run("anchoring", 50, 1)
        return runs

    if plan_name in ("core", "all"):
        # Seed by seed, both scales, all three modes back to back: if the laptop drifts during
        # the evening, it drifts for all modes alike
        for seed in seeds:
            for devices in [50, 200]:
                for mode in ["nochain", "anchoring", "fullrecord"]:
                    run(mode, devices, seed)

    if plan_name in ("sweeps", "all"):
        # One factor at a time, anchoring at 200 devices. The batch window needs no chain reset;
        # the block period does, so those come last (and the chain goes back to 2 s at the end).
        for batch_ms in [250, 1000]:
            for seed in seeds:
                run("anchoring", 200, seed, batch_ms=batch_ms)
        for block_period in [1, 5]:
            for seed in seeds:
                run("anchoring", 200, seed, block_period=block_period)
    return runs


def run_tag(r):
    """The ending of the log file names: it carries the settings of the run."""
    tag = f"d{r['devices']}_s{r['seed']}"
    if r["block_period"] != DEFAULT_BLOCK_PERIOD:
        tag += f"_bp{r['block_period']}"
    if r["batch_ms"] != DEFAULT_BATCH_MS:
        tag += f"_bw{r['batch_ms']}"
    return tag


# ---------- Talking to the services ----------

def log(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(RPC_URL, data=body, headers={"Content-Type": "application/json"})
    answer = json.load(urllib.request.urlopen(request, timeout=10))
    return answer["result"]


def docker_compose(arguments, check=True):
    env = os.environ.copy()
    env.update(compose_env)
    return subprocess.run(["docker", "compose"] + arguments, cwd="compose", env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=check)


def running_services():
    env = os.environ.copy()
    env.update(compose_env)
    result = subprocess.run(["docker", "compose", "ps", "--status", "running", "--services"],
                            cwd="compose", capture_output=True, text=True, env=env)
    return result.stdout.split()


def gateway_account():
    with open(DEPLOYMENT_FILE) as f:
        deployment = json.load(f)
    from eth_account import Account
    return Account.from_key(deployment["gateway_private_key"]).address


def stray_gateways():
    """Process ids of gateways that are already running: two gateways would fight over the chain account."""
    output = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    found = []
    for line in output.splitlines():
        if "gateway/gateway.py" in line and "run_experiments" not in line:
            found.append(line.split()[0])
    return found


def chain_is_clean(address):
    """True if the chain produces blocks and the gateway account has nothing stuck in the pool."""
    try:
        latest = int(rpc("eth_getTransactionCount", [address, "latest"]), 16)
        pending = int(rpc("eth_getTransactionCount", [address, "pending"]), 16)
        pool = rpc("txpool_besuStatistics", [])
        first_block = int(rpc("eth_blockNumber", []), 16)
        time.sleep(DEFAULT_BLOCK_PERIOD * 2 + 1)
        second_block = int(rpc("eth_blockNumber", []), 16)
    except Exception:
        return False
    return latest == pending and pool["localCount"] == 0 and second_block > first_block


def wait_for_chain_to_settle(address, seconds):
    """After a run: wait until everything the gateway sent has been mined (nothing left in the pool)."""
    end = time.time() + seconds
    while time.time() < end:
        try:
            latest = int(rpc("eth_getTransactionCount", [address, "latest"]), 16)
            pending = int(rpc("eth_getTransactionCount", [address, "pending"]), 16)
            pool = rpc("txpool_besuStatistics", [])
            if latest == pending and pool["localCount"] == 0:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def reset_chain(block_period, folder):
    """A brand new chain (its own volumes are deleted) with the given block period, and the contract on it."""
    log(f"resetting the chain (block period {block_period} s)")
    with open(GENESIS_FILE) as f:
        genesis = json.load(f)
    genesis["config"]["qbft"]["blockperiodseconds"] = block_period
    genesis["config"]["qbft"]["requesttimeoutseconds"] = max(4, 2 * block_period)
    genesis_path = os.path.abspath(f"{folder}/genesis_bp{block_period}.json")
    with open(genesis_path, "w") as f:
        json.dump(genesis, f, indent=2)
    compose_env["GENESIS_FILE"] = genesis_path

    docker_compose(["down", "-v"])
    docker_compose(["up", "-d"])
    for _ in range(90):
        try:
            if int(rpc("eth_blockNumber", []), 16) > 0:
                break
        except Exception:
            pass
        time.sleep(2)
    else:
        print("The chain did not produce blocks after the reset")
        sys.exit(1)
    for _ in range(60):
        try:
            urllib.request.urlopen("http://127.0.0.1:8086/health", timeout=3)
            break
        except Exception:
            time.sleep(2)
    subprocess.run([sys.executable, "chain/deploy.py"], check=True, stdout=subprocess.DEVNULL)


def check_ready():
    """Stop early, with a clear message, if something needed is missing."""
    running = running_services()
    missing = [service for service in NEEDED_SERVICES if service not in running]
    if len(missing) > 0:
        print(f"These services are not running: {', '.join(missing)}")
        print("Start them first:  cd compose && docker compose up -d")
        sys.exit(1)
    if not os.path.exists(DEPLOYMENT_FILE):
        print("The Anchor contract is not deployed. Run:  npx hardhat compile && python chain/deploy.py")
        sys.exit(1)
    if len(stray_gateways()) > 0:
        print("A gateway is already running (process ids: " + ", ".join(stray_gateways()) + "). Stop it first.")
        sys.exit(1)


# ---------- One run ----------

def run_one(folder, r, run_seconds, current_block_period):
    mode = r["mode"]
    tag = run_tag(r)
    address = gateway_account()

    # The chain must be healthy and have the right block period before a run that uses it
    if r["block_period"] != current_block_period:
        reset_chain(r["block_period"], folder)
        current_block_period = r["block_period"]
    elif mode != "nochain" and not chain_is_clean(address):
        log("the chain is not clean (a previous run left transactions stuck): resetting it")
        reset_chain(current_block_period, folder)

    if os.path.exists(PUBLIC_KEYS_FILE):
        os.remove(PUBLIC_KEYS_FILE)

    # 1. Gateway, with its screen output saved to a file
    gateway_env = os.environ.copy()
    gateway_env["RESULTS_DIR"] = folder
    gateway_env["RUN_TAG"] = tag
    gateway_env["BATCH_MS"] = str(r["batch_ms"])
    gateway_env["WORKERS"] = str(WORKERS)
    gateway_output = open(f"{folder}/gateway_{mode}_{tag}.log", "w")
    gateway = subprocess.Popen([sys.executable, "-u", "gateway/gateway.py", mode],
                               env=gateway_env, stdout=gateway_output, stderr=subprocess.STDOUT)
    time.sleep(GATEWAY_START_SECONDS)
    if gateway.poll() is not None:
        print(f"The gateway stopped right away, see {folder}/gateway_{mode}_{tag}.log")
        sys.exit(1)

    # 2. Sensors: a fresh container every run, so netem and the seed are set from scratch
    compose_env["SEED"] = str(r["seed"])
    compose_env["DEVICES"] = str(r["devices"])
    docker_compose(["--profile", "sensors", "up", "-d", "--force-recreate", "edge"])

    # 3. Let it run
    time.sleep(run_seconds)

    # 4. Stop the sensors, let the last messages arrive, stop the gateway (like pressing Ctrl+C)
    docker_compose(["--profile", "sensors", "stop", "edge"])
    time.sleep(SENSORS_STOP_SECONDS)
    gateway.send_signal(signal.SIGINT)
    try:
        gateway.wait(timeout=GATEWAY_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        gateway.kill()
        log("the gateway had to be killed")
    gateway_output.close()

    # 5. Chain modes: wait until the chain has mined everything that was sent
    if mode != "nochain":
        if not wait_for_chain_to_settle(address, CHAIN_SETTLE_TIMEOUT):
            log("the chain still holds transactions after the settle time (it will be reset before the next chain run)")
    return current_block_period


def main():
    plan_name = "all"
    seeds = SEEDS
    run_seconds = DEFAULT_RUN_SECONDS
    resume_folder = None
    arguments = sys.argv[1:]
    i = 0
    while i < len(arguments):
        argument = arguments[i]
        if argument == "--plan":
            plan_name = arguments[i + 1]
            i += 1
        elif argument == "--quick":
            plan_name = "demo"
        elif argument == "--smoke":
            seeds = [1]
            run_seconds = 40
        elif argument == "--seconds":
            run_seconds = int(arguments[i + 1])
            i += 1
        elif argument == "--resume":
            resume_folder = arguments[i + 1]
            i += 1
        i += 1
    if "RUN_SECONDS" in os.environ:
        run_seconds = int(os.environ["RUN_SECONDS"])
    if plan_name not in ["demo", "core", "sweeps", "all"]:
        print("Plan must be demo, core, sweeps or all")
        sys.exit(1)

    check_ready()

    if resume_folder is not None:
        folder = resume_folder.rstrip("/")
    else:
        folder = f"results/matrix_{time.strftime('%Y%m%d_%H%M%S')}"
    os.makedirs(folder, exist_ok=True)

    plan = make_plan(plan_name, seeds)
    done_file = f"{folder}/done.txt"
    already_done = []
    if os.path.exists(done_file):
        with open(done_file) as f:
            already_done = f.read().split()

    minutes = len(plan) * (run_seconds + 30) / 60
    log(f"plan '{plan_name}': {len(plan)} runs of {run_seconds} s, about {minutes:.0f} minutes. Logs in {folder}/")
    with open(f"{folder}/plan.json", "w") as f:
        json.dump({"plan": plan_name, "run_seconds": run_seconds, "seeds": seeds, "workers": WORKERS,
                   "runs": plan}, f, indent=1)

    current_block_period = DEFAULT_BLOCK_PERIOD
    number = 0
    for r in plan:
        number = number + 1
        name = f"{r['mode']}_{run_tag(r)}"
        if name in already_done:
            log(f"run {number}/{len(plan)}: {name} already done, skipped")
            continue
        log(f"run {number}/{len(plan)}: {name}")
        current_block_period = run_one(folder, r, run_seconds, current_block_period)
        with open(done_file, "a") as f:
            f.write(name + "\n")

    if current_block_period != DEFAULT_BLOCK_PERIOD:
        reset_chain(DEFAULT_BLOCK_PERIOD, folder)      # leave the chain as the project defaults say

    log("all runs done, computing the results")
    if plan_name == "demo":
        log_files = sorted(f"{folder}/{n}" for n in os.listdir(folder) if n.endswith(".csv")
                           and not n.endswith("_batches.csv") and not n.endswith("_gateway.csv"))
        subprocess.run([sys.executable, "analysis/plot_latency.py"] + log_files)
    else:
        subprocess.run([sys.executable, "analysis/analyze_matrix.py", folder])


main()
