#!/usr/bin/env bash
# Starts the whole project, runs the experiments and draws the figures. One command, from a clean clone.
#
#   bash start.sh            demo: no-chain and anchoring at 50 devices, 2 runs of 120 s (about 6 minutes)
#   bash start.sh tamper     the tamper test (about 1 minute)
#   bash start.sh matrix     the full final matrix: 50 runs of 120 s (about 2 hours and 10 minutes)
#   RUN_SECONDS=60 bash start.sh     a shorter demo
#
# Needs only Docker, Python 3, Node.js and curl. The first start also creates the Python
# environment (.venv) and compiles the contract; later starts skip that.
set -e
cd "$(dirname "$0")"
WHAT="${1:-demo}"

echo "== 1/5 Python environment and contract =="
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
PY=".venv/bin/python"
if [ ! -f artifacts/contracts/Anchor.sol/Anchor.json ]; then
  [ -d node_modules ] || npm install --silent
  npx hardhat compile
fi

echo "== 2/5 services (Mosquitto, InfluxDB, Grafana, 4 Besu validators) =="
(cd compose && docker compose up -d)

echo "== 3/5 waiting for InfluxDB and for the chain to produce blocks =="
ready=0
for _ in $(seq 1 60); do
  influx_ok=0
  curl -s --max-time 2 http://127.0.0.1:8086/health | grep -q pass && influx_ok=1
  bn=$(curl -s --max-time 2 -X POST http://127.0.0.1:8545 \
       -H 'Content-Type: application/json' \
       --data '{"jsonrpc":"2.0","method":"eth_blockNumber","params":[],"id":1}' \
       | sed -n 's/.*"result":"\(0x[0-9a-f]*\)".*/\1/p')
  if [ "$influx_ok" = 1 ] && [ -n "$bn" ] && [ "$bn" != "0x0" ]; then
    echo "  ok, InfluxDB is ready, the chain is at block $bn"
    ready=1
    break
  fi
  printf '.'
  sleep 2
done
if [ "$ready" != 1 ]; then
  echo
  echo "  not ready after 2 minutes. Look at:"
  echo "  (cd compose && docker compose ps; docker compose logs --tail 30 influxdb besu-node1)"
  exit 1
fi

echo "== 4/5 contract on the chain =="
"$PY" chain/deploy.py

echo "== 5/5 $WHAT =="
case "$WHAT" in
  demo)
    "$PY" run_experiments.py --plan demo
    png="$(ls -td results/matrix_* | head -1)/latency.png"
    ;;
  tamper)
    "$PY" tamper_test.py
    png=""
    ;;
  matrix)
    systemd-inhibit --what=sleep:idle:handle-lid-switch --why="experiments" "$PY" run_experiments.py --plan all \
      || "$PY" run_experiments.py --plan all
    png="$(ls -td results/matrix_* | head -1)/fig_latency.png"
    ;;
  *)
    echo "Unknown option '$WHAT'. Use: demo, tamper or matrix"
    exit 1
    ;;
esac

echo
[ -n "$png" ] && echo "figure:   $png"
echo "grafana:  http://localhost:3000   (admin / admin)"
echo "influxdb: http://localhost:8086   (admin / parolasecreta)"
[ -n "$png" ] && (xdg-open "$png" 2>/dev/null || true)
