# Project 5 — Blockchain-anchored IoT data over MQTT

**Final roadmap status (weeks 13–14).** Data Communications 2026–2027.
Team: Galea Andreea, Popescu Daniel, Bălan Ștefan. Variant: Hyperledger Besu with QBFT,
4 validators. Follows `Roadmap_midterm.md`.

## 1. Where we are

Every phase of the plan is done and measured.

| Phase | State |
|---|---|
| P0 Foundations | done |
| P1 Baseline (no-chain) | done |
| P2 Anchoring | done |
| P3 Full-record mode, core matrix, tamper test | **done** (`run_experiments.py`, `tamper_test.py`) |
| P4 Analysis and report | **done** (`analysis/analyze_matrix.py`, the report) |
| Extension B — signature schemes (HMAC / Ed25519 / ECDSA) | **done** (`analysis/signature_benchmark.py`) |
| Extension A — anomaly detection on gateway statistics | **done** (`analysis/anomaly_detection.py`) |

## 2. What we cut at the midterm, and what happened to it

| Cut at the midterm | Result |
|---|---|
| Full-record mode | done: one transaction per message; saturates the chain, backlog curve measured |
| Tamper test | done: payload changed in flight, replayed message, stored record changed, stored record deleted — all detected |
| 200 devices | done: needed a gateway with several workers (below) |
| Seeds 2–5, confidence intervals | done: 5 seeds per point, mean and 95 % confidence interval |
| Block period {1, 5} s and batch window {250, 1000} ms | done: one factor at a time, anchoring at 200 devices |
| Extensions | two done: B (signature schemes) and A (anomaly detection) |

## 3. What changed in the code since the midterm, and why

| Change | Why |
|---|---|
| **Gateway with several worker threads** (`WORKERS`, 8 in all experiments) | one worker waits for every InfluxDB write, so at 200 devices (about 470 msg/s) it is at its limit (about 430 msg/s in an early test) |
| **Anchor client rewritten**: one sender thread, one tracker thread | the old client started one thread per transaction, each polling the chain every 50 ms; when the chain stalled the threads piled up (CPU 110 %). Now one lookup per block, and several transactions per request |
| **Flow control in the anchor client** (at most 150 transactions in flight) | Besu refuses a transaction whose nonce is more than 200 ahead of the confirmed one. Without a limit, transactions were dropped and left nonce gaps that blocked all later ones |
| **Full-record mode** in the gateway | the third mode of the matrix |
| **Gateway reacts to Ctrl+C when started in the background** | a program started in the background by a script ignores SIGINT; the runner could not stop it cleanly |
| **`run_experiments.py` runs the whole matrix**, resumable, resets the chain when it is stuck or when the block period changes | 50 runs, about 2 hours, one command |
| **Per-second gateway log has two new columns**: chain backlog and failed transactions | the backlog curve of full-record mode |
| **Own Docker Compose project** (`p5final`) and own network range | resetting the chain for the block-period runs deletes its volumes; this keeps other copies of the project untouched |

200 devices run in **one** sensor container (about 470 msg/s from one Python process, measured),
not in 8–10 containers as the roadmap feared: the sensors are not the bottleneck.

## 4. Experiment matrix (as committed)

- 3 modes {no-chain, anchoring, full-record} × 2 scales {50, 200 devices} × 5 seeds × 120 s = **30 runs**
- anchoring at 200 devices, one factor at a time: block period {1, 5} s (default 2 s), batch window
  {250, 1000} ms (default 500 ms), 5 seeds each = **20 runs**
- **50 runs**, about 2 h 10 min including start and stop of every run. First 20 s of every run discarded.
