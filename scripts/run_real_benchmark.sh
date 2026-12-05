#!/usr/bin/env bash
set -euo pipefail

main() {
  PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  cd "${PROJECT_ROOT}"
  source "${PROJECT_ROOT}/.venv/bin/activate"
  export PYTHONPATH="${PROJECT_ROOT}/src:${PYTHONPATH:-}"

  EVIDENCE_FILE="${PROJECT_ROOT}/docs/validation/real-workloads-benchmark.log"
  mkdir -p "$(dirname "${EVIDENCE_FILE}")"
  exec > >(tee "${EVIDENCE_FILE}") 2>&1

  echo "=== [1/3] Fetching Official Upstream Kubernetes Manifests (Optional Online Pull) ==="
  if [ -f "./scripts/fetch_real_manifests.sh" ]; then
    ./scripts/fetch_real_manifests.sh || echo "[INFO] Offline environment detected; using pinned verbatim upstream specs."
  else 
    echo "[ERROR] No fetch script found in ${PROJECT_ROOT}/scripts"
    exit 1
  fi

  echo ""
  echo "=== [2/3] Running Automated Real-Workload Proof Suite (pytest) ==="
  pytest -v tests/integration/test_real_workloads_benchmark.py

  echo ""
  echo "=== [3/3] Running Full Real Workload Benchmark Matrix (All AMD+Intel Types | Prefix vs Standard IP) ==="
  python3 src/tools/benchmark_real_workloads.py --catalog artifacts/catalog_eu_west_1.json --strict-manifests --iterations 3600 --seed 42

  echo ""
  echo "=== PASS: All Real-Workload Proofs & Benchmarks Complete ==="
  echo "Report CSV:  artifacts/real_benchmark_report.csv"
  echo "Evidence:    ${EVIDENCE_FILE}"
}

main "$@"