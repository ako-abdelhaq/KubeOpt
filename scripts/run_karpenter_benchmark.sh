#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="${KIND_CLUSTER_NAME:-kubeopt-kwok}"
KEEP_CLUSTER="false"

cleanup() {
  if [ "${KEEP_CLUSTER:-false}" = "false" ]; then
    echo ""
    echo "=== Cleaning up local kind cluster '${CLUSTER_NAME:-kubeopt-kwok}' ==="
    ./scripts/setup-kind-karpenter-kwok.sh --teardown || true
  else
    echo ""
    echo "=== Keeping kind cluster '${CLUSTER_NAME:-kubeopt-kwok}' running (--keep-cluster) ==="
  fi
}

main() {
  local PROJECT_ROOT EVIDENCE_FILE SA_ITERATIONS
  PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  cd "${PROJECT_ROOT}"
  source "${PROJECT_ROOT}/.venv/bin/activate"
  export PYTHONPATH="${PROJECT_ROOT}/src:${PROJECT_ROOT}/src/tools:${PYTHONPATH:-}"
  export PATH="${HOME}/.local/bin:$(go env GOPATH 2>/dev/null || echo "${HOME}/go")/bin:${PATH}"

  EVIDENCE_FILE="${PROJECT_ROOT}/docs/validation/live-karpenter-kwok.log"
  SA_ITERATIONS="${SA_ITERATIONS:-6000}"

  OUT_DIR="${PROJECT_ROOT}/artifacts/karpenter_benchmark"
  mkdir -p "$(dirname "${EVIDENCE_FILE}")" "${OUT_DIR}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --keep-cluster) KEEP_CLUSTER="true"; shift ;;
      --iterations)   SA_ITERATIONS="$2"; shift 2 ;;
      *) echo "Usage: $0 [--iterations N] [--keep-cluster]" >&2; exit 1 ;;
    esac
  done

  mkdir -p "$(dirname "${EVIDENCE_FILE}")"
  exec > >(tee "${EVIDENCE_FILE}") 2>&1
  trap cleanup EXIT

  assert_kind_context() {
    local ctx
    ctx="$(kubectl config current-context 2>/dev/null || true)"
    if [ "${ctx}" != "kind-${CLUSTER_NAME}" ]; then
      echo "ERROR: Refusing to run benchmark against non-kind context '${ctx}' (expected 'kind-${CLUSTER_NAME}')." >&2
      exit 1
    fi
  }

  echo "========================================================================"
  echo " Live Real-Karpenter (kind + KWOK) vs. KubeOpt Benchmark Runner"
  echo " Started at: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  echo "========================================================================"

  # Step 1: Ensure real W1-W5 YAML manifests are present
  if [ ! -s "${PROJECT_ROOT}/datasets/real_manifests/online-boutique.yaml" ] \
    || [ ! -s "${PROJECT_ROOT}/datasets/real_manifests/opentelemetry-demo.yaml" ] \
    || [ ! -s "${PROJECT_ROOT}/datasets/real_manifests/memory-data-tier.yaml" ] \
    || [ ! -s "${PROJECT_ROOT}/datasets/real_manifests/high-density-pods.yaml" ]; then
    echo "--- [1/5] Fetching W1-W5 Kubernetes YAML Manifests ---"
    ./scripts/fetch_real_manifests.sh
  else
    echo "--- [1/5] Using existing W1-W5 Kubernetes YAML Manifests ---"
  fi

  # Step 2: Setup kind + KWOK + real Karpenter (Prefix Delegation)
  echo ""
  echo "--- [2/5] Setting up kind + KWOK + Real Karpenter (prefix_delegation) ---"
  ./scripts/setup-kind-karpenter-kwok.sh --cni-mode prefix_delegation
  assert_kind_context

  # Step 2b: Zero-Drift Parity Audit (prefix_delegation)
  echo ""
  echo "--- [2b/5] Auditing Zero-Drift Parity (prefix_delegation) ---"
  python3 src/tools/verify_kwok_parity.py \
    --catalog "${PROJECT_ROOT}/artifacts/catalog_eu_west_1.json" \
    --kwok-json "${PROJECT_ROOT}/artifacts/kwok_instance_types.json" \
    --cni-mode prefix_delegation

  # Step 3: Benchmark W1-W6 under Prefix Delegation
  echo ""
  echo "--- [3/5] Running Live Benchmark W1-W6 (prefix_delegation) ---"
  python3 src/tools/benchmark_live_karpenter_kwok.py \
    --cni-mode prefix_delegation \
    --out-dir "${OUT_DIR}" \
    --iterations "${SA_ITERATIONS}" \
    --seed 42

  # Step 4: Hot-swap Karpenter catalog -> Standard Secondary IP & benchmark W1-W6
  echo ""
  echo "--- [4/5] Reloading Real Karpenter with standard_secondary_ip & Benchmarking *W ---"
  ./scripts/setup-kind-karpenter-kwok.sh --reload-catalog standard_secondary_ip
  assert_kind_context

  python3 src/tools/verify_kwok_parity.py \
    --catalog "${PROJECT_ROOT}/artifacts/catalog_eu_west_1.json" \
    --kwok-json "${PROJECT_ROOT}/artifacts/kwok_instance_types.json" \
    --cni-mode standard_secondary_ip

  python3 src/tools/benchmark_live_karpenter_kwok.py \
    --cni-mode standard_secondary_ip \
    --out-dir "${OUT_DIR}" \
    --iterations "${SA_ITERATIONS}" \
    --seed 42

  # Step 5: Print both generated Markdown reports
  echo ""
  echo "--- [5/5] Final Live Real-Karpenter vs. KubeOpt Reports ---"
  echo ""
  cat "${OUT_DIR}/live_karpenter_kwok_report_prefix_delegation.md"
  echo ""
  cat "${OUT_DIR}/live_karpenter_kwok_report_standard_secondary_ip.md"
  echo ""
  echo "=== PASS: Live Real-Karpenter Benchmark Complete ==="
  echo "Evidence saved to: ${EVIDENCE_FILE}"
}

main "$@"