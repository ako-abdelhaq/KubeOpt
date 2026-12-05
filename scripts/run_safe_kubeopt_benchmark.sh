#!/usr/bin/env bash
# End-to-end Safe KubeOpt verification & live kind + KWOK + Karpenter benchmark runner.
#
# Stages:
#   1. Unit & regression tests (scheduler_sim + safe_kubeopt tools).
#   2. Live kind + KWOK + real Karpenter benchmark across CNI modes (W1-W6).
#   3. Automated pass/fail gate on generated CSV reports (asserts 0/0 Arm 2 live Pending
#      and computes portfolio totals vs. Raw KubeOpt & Real Karpenter).
#   4. End-to-end user tool validation (`kubeopt_safe_kwok.py` offline dry-run, plus optional
#      live `--apply-and-verify` check).
#
# How to run: 
# chmod +x scripts/run_safe_kubeopt_benchmark.sh

# 1. Full end-to-end run (unit tests + both CNI modes live + quality gate + offline E2E CLI check):
# ./scripts/run_safe_kubeopt_benchmark.sh

# 2. Fast targeted re-run on already-bootstrapped cluster (single CNI mode or specific suites):
# ./scripts/run_safe_kubeopt_benchmark.sh --skip-setup --cni-modes "prefix_delegation" --suites "W3_memory_data_tier W5a_flash_sale_static_only W6_bimodal_cpu_ram"

# 3. Full CI-grade run including live --apply-and-verify on Online Boutique + auto-teardown:
# ./scripts/run_safe_kubeopt_benchmark.sh --live-e2e-verify --teardown-after


set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
cd -- "${PROJECT_ROOT}"

# Defaults
CNI_MODES=("prefix_delegation" "standard_secondary_ip")
SUITES=()
CATALOG="${PROJECT_ROOT}/artifacts/catalog_eu_west_1.json"
OUT_DIR="${PROJECT_ROOT}/artifacts/scheduler_karpenter_benchmark"
E2E_MANIFEST="${PROJECT_ROOT}/datasets/real_manifests/online-boutique.yaml"
E2E_OUT_DIR="${PROJECT_ROOT}/out/test-online-boutique-kwok"
ITERATIONS=15000
SEED=42
SIM_TRIALS=100
STABLE_WINDOW_S=15

SKIP_UNIT_TESTS=false
SKIP_SETUP=false
SKIP_KARPENTER=false
SKIP_E2E_CLI=false
LIVE_E2E_VERIFY=false
TEARDOWN_AFTER=false

START_TS="$(date +%s)"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_FILE=""

# Structured logging
log_info()  { printf '[%s] [INFO ] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
log_ok()    { printf '[%s] [OK   ] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
log_warn()  { printf '[%s] [WARN ] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
log_error() { printf '[%s] [ERROR] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }

usage() {
  cat <<EOF
Usage: $0 [OPTIONS]

Options:
  --cni-modes "<m1> [m2]"   Space-separated CNI modes (default: "prefix_delegation standard_secondary_ip")
  --suites "<s1> [s2]"      Optional subset of suite IDs (e.g. "W3_memory_data_tier W6_bimodal_cpu_ram")
  --catalog <path>          EC2 catalog JSON path (default: artifacts/catalog_eu_west_1.json)
  --out-dir <path>          Benchmark output dir (default: artifacts/scheduler_karpenter_benchmark)
  --iterations <int>        Two-Phase SA iterations (default: 6000)
  --seed <int>              RNG seed (default: 42)
  --sim-trials <int>        Monte Carlo trials in scheduler_sim (default: 100)
  --stable-window-s <int>   Karpenter consolidation settle window in seconds (default: 15)
  --skip-unit-tests         Skip pytest stage
  --skip-setup              Reuse already-running kind+KWOK cluster without initial setup
  --skip-karpenter          Run only Arm 1 & Arm 2 (skip Arm 3 real Karpenter)
  --skip-e2e-cli            Skip Stage 4 kubeopt_safe_kwok.py check
  --live-e2e-verify         Also run kubeopt_safe_kwok.py --apply-and-verify live on kind+KWOK
  --teardown-after          Delete kind cluster on script exit
  -h, --help                Show this help message
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --cni-modes)       read -r -a CNI_MODES <<< "$2"; shift 2 ;;
      --suites)          read -r -a SUITES <<< "$2"; shift 2 ;;
      --catalog)         CATALOG="$2"; shift 2 ;;
      --out-dir)         OUT_DIR="$2"; shift 2 ;;
      --iterations)      ITERATIONS="$2"; shift 2 ;;
      --seed)            SEED="$2"; shift 2 ;;
      --sim-trials)      SIM_TRIALS="$2"; shift 2 ;;
      --stable-window-s) STABLE_WINDOW_S="$2"; shift 2 ;;
      --skip-unit-tests) SKIP_UNIT_TESTS=true; shift ;;
      --skip-setup)      SKIP_SETUP=true; shift ;;
      --skip-karpenter)  SKIP_KARPENTER=true; shift ;;
      --skip-e2e-cli)    SKIP_E2E_CLI=true; shift ;;
      --live-e2e-verify) LIVE_E2E_VERIFY=true; shift ;;
      --teardown-after)  TEARDOWN_AFTER=true; shift ;;
      -h|--help)         usage; exit 0 ;;
      *)                 log_error "Unknown argument: $1"; usage >&2; exit 2 ;;
    esac
  done
}

on_err() {
  local line="$1"
  local cmd="$2"
  log_error "Command failed at line ${line}: ${cmd}"
}

on_exit() {
  local code=$?
  if [[ "${TEARDOWN_AFTER}" == "true" ]]; then
    log_info "Tearing down kind cluster (--teardown-after)..."
    bash "${PROJECT_ROOT}/scripts/setup-kind-karpenter-kwok.sh" --teardown || true
  fi
  local elapsed=$(( $(date +%s) - START_TS ))
  if [[ ${code} -eq 0 ]]; then
    log_ok "Full benchmark pipeline PASSED in ${elapsed}s."
  else
    log_error "Pipeline FAILED (exit=${code}) after ${elapsed}s.${LOG_FILE:+ See log: ${LOG_FILE}}"
  fi
}

trap 'on_err "${LINENO}" "${BASH_COMMAND}"' ERR
trap on_exit EXIT

preflight() {
  log_info "=== Stage 0: Preflight & Environment Activation ==="
  if [[ -f "${PROJECT_ROOT}/.venv/bin/activate" ]]; then
    # shellcheck disable=SC1091
    source "${PROJECT_ROOT}/.venv/bin/activate"
    log_info "Activated virtualenv: ${PROJECT_ROOT}/.venv"
  fi

  export PYTHONPATH="${PROJECT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
  export PATH="${HOME}/.local/bin:${PATH}"

  for bin in python3 pytest docker kubectl; do
    if ! command -v "${bin}" >/dev/null 2>&1; then
      log_error "Required binary '${bin}' not found in PATH."
      exit 1
    fi
  done

  if ! docker info >/dev/null 2>&1; then
    log_error "Docker daemon is not running. Start Docker and retry."
    exit 1
  fi

  for f in \
    "${CATALOG}" \
    "${PROJECT_ROOT}/scripts/setup-kind-karpenter-kwok.sh" \
    "${PROJECT_ROOT}/src/tools/scheduler_sim.py" \
    "${PROJECT_ROOT}/src/tools/benchmark_static_scheduler_kwok.py" \
    "${PROJECT_ROOT}/src/tools/kubeopt_safe_kwok.py"; do
    if [[ ! -f "${f}" ]]; then
      log_error "Required file missing: ${f}"
      exit 1
    fi
  done

  if [[ ${#CNI_MODES[@]} -eq 0 ]]; then
    log_error "--cni-modes must specify at least one CNI mode."
    exit 2
  fi
  for mode in "${CNI_MODES[@]}"; do
    if [[ "${mode}" != "prefix_delegation" && "${mode}" != "standard_secondary_ip" ]]; then
      log_error "Unsupported CNI mode '${mode}'. Allowed: prefix_delegation, standard_secondary_ip"
      exit 2
    fi
  done

  mkdir -p "${OUT_DIR}"
  LOG_FILE="${OUT_DIR}/benchmark_run_${RUN_ID}.log"
  exec > >(tee -a "${LOG_FILE}") 2>&1
  log_info "Logging full output to: ${LOG_FILE}"
}

run_unit_tests() {
  if [[ "${SKIP_UNIT_TESTS}" == "true" ]]; then
    log_warn "Skipping Stage 1 unit tests (--skip-unit-tests)."
    return 0
  fi
  log_info "=== Stage 1: Unit & Regression Tests ==="
  pytest -v \
    "${PROJECT_ROOT}/tests/kubeopt/test_scheduler_sim.py" \
    "${PROJECT_ROOT}/tests/kubeopt/test_safe_kubeopt_tools.py"
  log_ok "Unit tests passed."
}

run_live_benchmarks() {
  log_info "=== Stage 2: Live kind + KWOK + Karpenter Benchmark (${CNI_MODES[*]}) ==="
  local idx=0
  for mode in "${CNI_MODES[@]}"; do
    log_info "--- Running live benchmark for CNI mode: ${mode} ---"

    local bench_args=(
      --catalog "${CATALOG}"
      --cni-mode "${mode}"
      --iterations "${ITERATIONS}"
      --seed "${SEED}"
      --sim-trials "${SIM_TRIALS}"
      --stable-window-s "${STABLE_WINDOW_S}"
      --out-dir "${OUT_DIR}"
    )

    if [[ ${idx} -eq 0 && "${SKIP_SETUP}" != "true" ]]; then
      : # Full setup-kind-karpenter-kwok.sh --cni-mode "${mode}" runs inside Python
    else
      log_info "Reloading Karpenter KWOK catalog for '${mode}'..."
      bash "${PROJECT_ROOT}/scripts/setup-kind-karpenter-kwok.sh" --reload-catalog "${mode}"
      bench_args+=(--skip-setup)
    fi

    if [[ "${SKIP_KARPENTER}" == "true" ]]; then
      bench_args+=(--skip-karpenter-arm)
    fi

    if [[ ${#SUITES[@]} -gt 0 ]]; then
      bench_args+=(--suites "${SUITES[@]}")
    fi

    python3 "${PROJECT_ROOT}/src/tools/benchmark_static_scheduler_kwok.py" "${bench_args[@]}"
    log_ok "Completed CNI mode '${mode}'."
    idx=$(( idx + 1 ))
  done
}

verify_benchmark_gate() {
  log_info "=== Stage 3: Automated Quality Gate & Portfolio Summary ==="
  python3 - "${OUT_DIR}" "${CNI_MODES[@]}" <<'PY'
import csv
import pathlib
import sys

out_dir = pathlib.Path(sys.argv[1])
modes = sys.argv[2:]
failures = []

for mode in modes:
    csv_path = out_dir / f"static_scheduler_reality_check_{mode}.csv"
    if not csv_path.is_file():
        failures.append(f"[{mode}] Missing report: {csv_path}")
        continue

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        failures.append(f"[{mode}] Empty CSV report: {csv_path}")
        continue

    total_pods = sum(int(r["pods"]) for r in rows)
    tot_raw = sum(float(r["raw_kubeopt_usd"]) for r in rows)
    tot_safe = sum(float(r["safe_kubeopt_usd"]) for r in rows)
    tot_karp = sum(float(r["karpenter_usd"]) for r in rows)

    raw_b_pend = sum(int(r["raw_live_batch_pending"]) for r in rows)
    raw_s_pend = sum(int(r["raw_live_staggered_pending"]) for r in rows)
    safe_b_pend = sum(int(r["safe_live_batch_pending"]) for r in rows)
    safe_s_pend = sum(int(r["safe_live_staggered_pending"]) for r in rows)

    tax_pct = ((tot_safe / tot_raw) - 1.0) * 100.0 if tot_raw > 0 else 0.0
    vs_karp = ((1.0 - (tot_safe / tot_karp)) * 100.0) if tot_karp > 0 else 0.0

    print(f"\n--- Summary [{mode}] ({len(rows)} suites, {total_pods} pods) ---")
    print(f"  Arm 1 Raw KubeOpt  : ${tot_raw:.4f}/hr | live pending B/S = {raw_b_pend}/{raw_s_pend}")
    print(f"  Arm 2 Safe KubeOpt : ${tot_safe:.4f}/hr | live pending B/S = {safe_b_pend}/{safe_s_pend} (safety tax: {tax_pct:+.2f}%)")
    if tot_karp > 0:
        print(f"  Arm 3 Karpenter    : ${tot_karp:.4f}/hr | Safe KubeOpt vs Karpenter = {vs_karp:+.2f}% (${tot_karp - tot_safe:+.4f}/hr)")
    print(f"  Markdown report    : {out_dir / f'static_scheduler_reality_check_{mode}.md'}")

    for r in rows:
        sb = int(r["safe_live_batch_pending"])
        ss = int(r["safe_live_staggered_pending"])
        if sb > 0 or ss > 0:
            failures.append(
                f"[{mode}] {r['suite_id']} failed Arm 2 zero-pending gate: batch={sb}, staggered={ss}"
            )

if failures:
    print("\nQUALITY GATE FAILED:", file=sys.stderr)
    for err in failures:
        print(f"  - {err}", file=sys.stderr)
    sys.exit(1)

print("\nQUALITY GATE PASSED: 0/0 live Pending across all Arm 2 suites and CNI modes.")
PY
}

run_e2e_cli_check() {
  if [[ "${SKIP_E2E_CLI}" == "true" ]]; then
    log_warn "Skipping Stage 4 user CLI check (--skip-e2e-cli)."
    return 0
  fi
  if [[ ! -f "${E2E_MANIFEST}" ]]; then
    log_warn "E2E manifest not found (${E2E_MANIFEST}); skipping Stage 4."
    return 0
  fi

  log_info "=== Stage 4: End-to-End User Tool Check (kubeopt_safe_kwok.py) ==="
  rm -rf -- "${E2E_OUT_DIR}"

  local cli_args=(
    --manifests "${E2E_MANIFEST}"
    --catalog "${CATALOG}"
    --cni-mode "prefix_delegation"
    --out "${E2E_OUT_DIR}"
    --no-cluster-setup
  )

  if [[ "${LIVE_E2E_VERIFY}" == "true" ]]; then
    log_info "Reloading prefix_delegation catalog and running live --apply-and-verify..."
    bash "${PROJECT_ROOT}/scripts/setup-kind-karpenter-kwok.sh" --reload-catalog prefix_delegation
    cli_args+=(--apply-and-verify)
  fi

  # Deliberately clear AWS credential env vars to prove offline --catalog mode never needs AWS creds
  env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN -u AWS_PROFILE \
    python3 "${PROJECT_ROOT}/src/tools/kubeopt_safe_kwok.py" "${cli_args[@]}"

  # Verify expected output artifacts exist
  for req_artifact in "${E2E_OUT_DIR}/fleet_intent.yaml" "${E2E_OUT_DIR}/nodepools.yaml"; do
    if [[ ! -s "${req_artifact}" ]]; then
      log_error "Expected generated artifact missing or empty: ${req_artifact}"
      exit 1
    fi
  done
  if ! compgen -G "${E2E_OUT_DIR}/catalog_*.json" >/dev/null; then
    log_error "Expected generated catalog JSON missing in ${E2E_OUT_DIR}"
    exit 1
  fi

  if [[ "${LIVE_E2E_VERIFY}" == "true" ]]; then
    log_info "Cleaning up live E2E test resources..."
    kubectl delete -f "${E2E_MANIFEST}" --ignore-not-found=true >/dev/null 2>&1 || true
    kubectl delete -f "${E2E_OUT_DIR}/nodepools.yaml" --ignore-not-found=true >/dev/null 2>&1 || true
  fi

  log_ok "End-to-end kubeopt_safe_kwok.py check passed (artifacts in ${E2E_OUT_DIR})."
}

main() {
  parse_args "$@"
  preflight
  run_unit_tests
  run_live_benchmarks
  verify_benchmark_gate
  run_e2e_cli_check
}

main "$@"