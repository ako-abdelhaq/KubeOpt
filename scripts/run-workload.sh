#!/usr/bin/env bash
set -euo pipefail

# To run tests
# ./scripts/run-workload.sh steady 0.25 60
# ./scripts/run-workload.sh variable 0.25 80

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${PROJECT_ROOT}"
source "${PROJECT_ROOT}/.venv/bin/activate"


PROFILE="${1:-burst}"          # steady | burst | variable
TIME_SCALE="${2:-0.4}"         # 0.4 = 6-min fast verification; 1.0 = full 15-min benchmark
PEAK_USERS="${3:-80}"

EXPERIMENT_ID="a3-${PROFILE}-$(date -u +"%Y%m%dT%H%M%SZ")"
OUT_DIR="results/baseline-a3/${EXPERIMENT_ID}"
mkdir -p "${OUT_DIR}"

echo "=== [1/5] Setting LOG_ONLY=true on broadcaster-dep to prevent Telegram API rate limits ==="
kubectl set env deployment/broadcaster-dep -n production \
  LOG_ONLY="true" \
  TELEGRAM_BOT_TOKEN="" \
  TELEGRAM_CHAT_ID=""

kubectl rollout status deployment/broadcaster-dep -n production --timeout=90s
echo

echo "=== [2/5] Resolving Public Gateway URL (ako-todo-gateway) ==="
GATEWAY_HOST=$(kubectl get gateway ako-todo-gateway -n default -o jsonpath='{.status.addresses[0].value}')
TARGET_URL="http://${GATEWAY_HOST}"
echo "Target Endpoint: ${TARGET_URL}"

echo
echo "=== [3/5] Executing Locust Profile '${PROFILE}' (Experiment ID: ${EXPERIMENT_ID}) ==="
START_TS=$(date -u +%s)

KUBEOPT_WORKLOAD_PROFILE="${PROFILE}" \
KUBEOPT_TIME_SCALE="${TIME_SCALE}" \
KUBEOPT_PEAK_USERS="${PEAK_USERS}" \
"${PROJECT_ROOT}/.venv/bin/locust" -f src/workloads/locust/locustfile.py \
  --headless \
  --exit-code-on-error 0 \
  --host "${TARGET_URL}" \
  --csv "${OUT_DIR}/locust" \
  --csv-full-history \
  --html "${OUT_DIR}/locust_report.html"

END_TS=$(date -u +%s)

echo
echo "=== [4/5] Exporting Correlated Prometheus & Kubernetes Telemetry ==="
kubectl port-forward -n observability svc/kubeopt-prom-prometheus 9090:9090 >/dev/null 2>&1 &
PF_PID=$!
trap 'kill ${PF_PID} 2>/dev/null || true' EXIT
sleep 3

python3 src/tools/benchmark_exporter.py \
  --experiment-id "${EXPERIMENT_ID}" \
  --profile "${PROFILE}" \
  --start-ts "${START_TS}" \
  --end-ts "${END_TS}" \
  --prom-url "http://127.0.0.1:9090" \
  --output-dir "${OUT_DIR}"
echo

echo "=== [5/5] Summary of Exported Dataset (${OUT_DIR}) ==="
cat "${OUT_DIR}/prometheus_summary.csv"
echo ""
echo "Locust HTML Report: ${OUT_DIR}/locust_report.html"