# datacomm-p5

Project 5 — Blockchain-anchored IoT data over MQTT: integrity vs overhead.
Data Communications, 2026–2027. Team: Galea Andreea, Popescu Daniel, Bălan Ștefan.
Variant: Hyperledger Besu with QBFT, 4 validators.

Simulated IoT sensors sign their own messages and publish them over MQTT. A gateway verifies
every signature, stores the full record in InfluxDB and — in *anchoring* mode — closes a
batch every 500 ms, builds a Merkle tree over it and writes only the root on a private
blockchain. We then measure what that integrity costs, against the same pipeline without a
chain.

Final report: `docs/final_report/report.pdf` (source `report.tex`) · Roadmap: [`docs/Roadmap_final.md`](docs/Roadmap_final.md) (current) ·
[`docs/Roadmap_midterm.md`](docs/Roadmap_midterm.md) · [`docs/Plan_Project5.docx`](docs/Plan_Project5.docx) (week-4 original)

## Status — final

Every phase is done and measured: baseline, anchoring, full-record mode, tamper test, the full
experiment matrix (50 runs, 5 seeds per point, 95 % confidence intervals), the analysis, the
report and two extensions (B: HMAC vs Ed25519 vs ECDSA; A: anomaly detection on gateway statistics).

| Phase | State |
|---|---|
| P0 Foundations — Mosquitto, InfluxDB, Grafana, Besu devnet, one confirmed anchor from Python | done |
| P1 Baseline (no-chain) | done |
| P2 Anchoring — 500 ms batches, Merkle root on chain | done |
| P3 Full-record mode, core matrix, tamper test | done |
| P4 Analysis and report | done |
| Extension B — signature schemes | done |
| Extension A — anomaly detection | done |

## How to run

One command, from a clean clone, with Docker running (Python 3, Node.js and curl on the host):

```bash
bash start.sh              # demo: no-chain and anchoring at 50 devices, 2 runs of 120 s (about 6 minutes)
bash start.sh tamper       # the tamper test (about 1 minute)
bash start.sh matrix       # the whole final matrix: 50 runs of 120 s (about 2 hours 10 minutes)
RUN_SECONDS=60 bash start.sh     # a shorter demo
```

The first start creates the Python environment (`.venv`) and compiles the contract. The matrix
is resumable: if it is interrupted, run `python run_experiments.py --plan all --resume <results folder>`.
When it ends it writes the summary tables, the figures and the per-run CSVs into `results/matrix_<time>/`
(`analysis/analyze_matrix.py`; run it again on any such folder to redraw everything).

Other scripts:

```bash
python analysis/signature_benchmark.py results/extension_b      # extension B
python analysis/anomaly_detection.py results/final_matrix       # extension A (reads the final matrix logs)
bash analysis/compress_logs.sh results/matrix_<time>            # gzip the raw logs
python analysis/make_numbers.py results/final_matrix docs/final_report/numbers.tex   # numbers for the report
python test/test_merkle.py                                      # Merkle tree unit tests
npx hardhat test                                                # contract tests
```

For a live demo that keeps running until you stop it (everything in Docker):

```bash
bash startinf.sh     # anchoring mode, 50 sensors; Ctrl+C or bash stop.sh to stop
```

Grafana is at <http://localhost:3000> (dashboard `p5-live`, login `admin` / `admin`), InfluxDB at
<http://localhost:8086> (`admin` / `parolasecreta`).

The Docker Compose project has its own name (`p5final`), volumes and network range, so it does not
touch other copies of the project on the same machine.

## KPI definitions

Each KPI is defined once, here, and every number in the report refers back to these.
All timestamps come from one machine, so they share one clock. The first **20 s** of every
run are discarded as warm-up. p99 is reported only when a run yields at least 1000 samples.

| KPI | Definition |
|---|---|
| **L1** — device → gateway | `t_gw − t_pub`, where `t_pub` is set by the sensor just before publishing and `t_gw` the instant the gateway's MQTT callback receives the message. Includes the netem impairment (20 ms delay, 5 ms jitter, 1 % loss) and the broker. |
| **L2** — gateway → InfluxDB | `t_db − t_gw`: signature verification plus the acknowledged write of the full record. |
| **L3** — batch close → on chain | `t_confirmed − t_batch_close`, per batch, not per message. Confirmation happens per block, so L3 averages at least half a block period; the four clusters in `docs/figures/midterm_l3_distribution.png` are the four 500 ms batch windows that fit in one 2 s block. In full-record mode there is no batch: `t_batch_close` is the moment the message's own transaction is handed to the chain client, so L3 is the wait for confirmation. |
| **End to end** | no-chain: `t_db − t_pub` (message stored). Anchoring and full-record: `t_confirmed − t_pub` (message stored *and* its batch root confirmed on chain). Reported as p50/p95 (p99 where sample count allows). |
| **Ingest throughput** | accepted messages per second at the gateway, over the measured window. Reported next to the offered load in kbps and the run duration. |
| **On-chain rate** | transactions per second confirmed, and messages anchored per second (= batch sizes summed over time). **Anchored share** = share of the messages stored in the measured window whose root was confirmed before the run ended. |
| **Gateway backlog** | length of the queue between the MQTT receive thread and the 8 worker threads, sampled once a second; reported as mean and maximum. The number of transactions waiting for the chain is logged next to it. Failed and unconfirmed transactions are counted separately. |
| **Signature verification cost** | microseconds of CPU spent verifying one Ed25519 signature, measured around the verify call, plus total gateway CPU per second. |
| **Packet loss** | missing messages, found as gaps in each sensor's own `seq` counter. |

## Final results

3 modes × {50, 200} devices × 5 seeds × 120 s (first 20 s discarded), plus anchoring at 200 devices
with block period {1, 5} s and batch window {250, 1000} ms, one factor at a time. Mean over 5 seeds
± 95 % confidence interval. Raw logs: `results/final_matrix/` (gzipped CSVs, committed), figures
`results/final_matrix/fig_*.png`. The gateway uses 8 worker threads in every run.

| Mode | Devices | Stored msg/s | L2 p50 [ms] | L3 p50 [ms] | End to end p50 [ms] | End to end p95 [ms] | Anchored share | tx/s on chain | Gateway CPU |
|---|---|---|---|---|---|---|---|---|---|
| no-chain | 50 | 118 ± 0 | 2.9 ± 0.0 | — | 32 ± 1 | 63 ± 2 | — | — | 17 % |
| anchoring | 50 | 118 ± 0 | 2.9 ± 0.1 | 1144 ± 384 | 1479 ± 118 | 2380 ± 128 | 100 % | 2.0 | 19 % |
| full-record | 50 | 118 ± 0 | 4.7 ± 0.2 | 31578 ± 171 | 31623 ± 163 | 49169 ± 129 | 69 % | 75.0 | 60 % |
| no-chain | 200 | 471 ± 0 | 2.9 ± 0.0 | — | 31 ± 1 | 79 ± 15 | — | — | 37 % |
| anchoring | 200 | 471 ± 0 | 2.9 ± 0.0 | 1086 ± 365 | 1328 ± 151 | 2227 ± 141 | 100 % | 2.0 | 40 % |
| full-record | 200 | 470 ± 0 | 5.8 ± 0.3 | 111285 ± 452 | 111328 ± 458 | 116745 ± 524 | 2 % | 75.0 | 88 % |

For full-record mode, L3 and end to end exist only for the messages confirmed before the run ended,
which are the oldest ones; the queue at the end holds 5 180 (50 devices) and 47 200 (200 devices)
messages, so the real wait of the last messages is much longer.

* **Anchoring costs nothing on the ingest path.** L1 and L2 are the same as without a chain at both
  scales, the backlog stays at a few messages, and 100 % of the messages get their root confirmed.
  All the added latency is waiting (for the batch to close and for the next block) and does not grow
  with the number of devices: 2 transactions per second protect 118 or 471 messages per second.
* **Full-record mode cannot keep up at either scale.** One sending account confirms about 75 transactions
  per second (Besu allows about 200 pending transactions per sender, blocks come every 2 s), so a queue
  builds up during the whole run.
* **Block period sets the floor, batch window sets the load.** At 200 devices, L3 p50 is 662 ms at a
  1 s block period, 1086 ms at 2 s and 2589 ms at 5 s. The batch window changes the transaction rate
  (4, 2 and 1 tx/s for 250, 500 and 1000 ms) and moves the end-to-end median from 1201 to 1666 ms.

Full tables: `results/final_matrix/results_table.md` and `sweeps_table.md`.

## Tamper test

`python tamper_test.py` (report in `results/tamper_final/`). All four attacks are detected: a payload
changed in flight (invalid signature), a replayed old message (too old), a stored record changed
(signature no longer valid and its Merkle proof leads to a root the chain does not know), and a stored
record deleted (fewer records left than the count on the chain). The proof of a record in a batch of
7 messages is 3 hashes, 96 bytes.

## Extension B — HMAC, Ed25519, ECDSA

`results/extension_b/signature_benchmark.md`: cost per message of the three ways to authenticate a
sensor message (2000 messages, 5 repeats).

| Scheme | Sign [µs] | Verify [µs] | Signature [bytes] | Can the gateway forge messages? |
|---|---|---|---|---|
| HMAC-SHA256 | 2.6 | 2.8 | 32 | yes |
| Ed25519 | 21.5 | 53.0 | 64 | no |
| ECDSA secp256k1 (pure Python) | 2180 | 4026 | 65 | no |

We keep Ed25519: the gateway can verify but never forge, and checking every message costs under
3 % of a core at 470 messages per second.

## Extension A — anomaly detection

`python analysis/anomaly_detection.py results/final_matrix` (results in `results/extension_a/`).
Seeded anomalies (duplicate messages, timestamps going backwards, runs of failed batches, 3 strengths each,
plus harmless single events that must not raise an alarm) are put into a copy of the 10 anchoring runs. Per
second the detector computes three statistics over the last 3 s and raises an alarm at a threshold learned on
the runs of seeds 1–3; it is evaluated only on seeds 4 and 5. All 36 test episodes are found, the first alarm
comes within a second, and the harmless single events cause no alarm (learned threshold 2 for every kind).
The anomalies are inserted into recorded logs, not produced live by the sensors.

## Contributions

| Package | Owner | Scope |
|---|---|---|
| A | Popescu Daniel | Simulated devices and Ed25519 signing, netem, the experiment harness and the final experiment matrix, aggregation and plots, the signature comparison extension. Owns L1 and the KPI definitions. |
| B | Galea Andreea | The gateway: signature verification, Merkle tree and proofs, 500 ms batching, InfluxDB writes, full-record mode, Grafana dashboards, the tamper test. Owns L2, signature cost and backlog. |
| C | Bălan Ștefan | The Besu QBFT devnet and validators, `Anchor.sol` and its tests, the web3.py anchor client, the demo scripts, the anomaly detection extension. Owns L3 and transactions/s. |

## Repository layout

```
edge/        simulated sensors, their keys, the container that applies netem
gateway/     the gateway, the Merkle tree, the web3 anchor client
contracts/   Anchor.sol
test/        Hardhat tests for the contract, test_merkle.py
chain/       deployment script
besu/        QBFT genesis and the four validator keys
compose/     docker-compose, Mosquitto config, Grafana provisioning
run_experiments.py   the experiment matrix (resumable)
tamper_test.py       the tamper test
analysis/    analyze_matrix.py (KPIs, tables, figures), plot_latency.py (midterm plot), signature_benchmark.py, make_numbers.py
results/     final_matrix/ (50 runs), tamper_final/, extension_b/ — run logs (CSV, gzipped) and plots
docs/        roadmaps, final report (docs/final_report), figures
```
