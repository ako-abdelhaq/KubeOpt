#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${PROJECT_ROOT}"
source "${PROJECT_ROOT}/.venv/bin/activate"
export PYTHONPATH="${PROJECT_ROOT}/src:${PYTHONPATH:-}"

KUBEOPT_PKG="${PROJECT_ROOT}/src/kubeopt"
KUBEOPT_TESTS="${PROJECT_ROOT}/tests/kubeopt"
INTEGRATION_TEST="${PROJECT_ROOT}/tests/integration/feed_catalog_workload_test.py"
CATALOG_FILE="${PROJECT_ROOT}/artifacts/catalog_eu_west_1.json"
BRIDGE_SCRIPT="${PROJECT_ROOT}/src/tools/kubeopt_integrator.py"
POLICY_SCRIPT="${PROJECT_ROOT}/src/tools/policy_manager.py"
[ -f "${POLICY_SCRIPT}" ] || POLICY_SCRIPT="${PROJECT_ROOT}/tools/policy_manager.py"

OUT_ROOT="${PROJECT_ROOT}/artifacts/integration_runs"
EVIDENCE_FILE="${PROJECT_ROOT}/docs/validation/integration-evidence.log"
SA_ITERATIONS="${SA_ITERATIONS:-2000}"
LIVE_FLAG="${1:-}"

A3_RUNS=(
  "burst:docs/results/baseline-a3/a3-burst-20261102T003712Z/prometheus_summary.csv"
  "steady:docs/results/baseline-a3/a3-steady-20261102T005143Z/prometheus_summary.csv"
  "variable:docs/results/baseline-a3/a3-variable-20261102T005602Z/prometheus_summary.csv"
)

SOLVERS=("ffd" "sa" "two_phase")

mkdir -p "${OUT_ROOT}" "$(dirname "${EVIDENCE_FILE}")"
exec > >(tee "${EVIDENCE_FILE}") 2>&1

echo "========================================================================"
echo " KubeOpt End-to-End Integration Verification (Workstream A <-> B)"
echo " Started at: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
echo "========================================================================"

# ------------------------------------------------------------------------------
# [1/7] Prerequisites & Input Artifact Checks
# ------------------------------------------------------------------------------
echo ""
echo "--- [1/7] Checking Required Packages, Tests, Catalog & A3 Telemetry ---"
for required_path in \
  "${KUBEOPT_PKG}" \
  "${KUBEOPT_TESTS}" \
  "${INTEGRATION_TEST}" \
  "${CATALOG_FILE}" \
  "${BRIDGE_SCRIPT}" \
  "${POLICY_SCRIPT}"; do
  if [ ! -e "${required_path}" ]; then
    echo "ERROR: Missing required path: ${required_path}"
    exit 1
  fi
  echo "  [OK] ${required_path}"
done

for entry in "${A3_RUNS[@]}"; do
  csv_path="${entry#*:}"
  if [ ! -s "${csv_path}" ]; then
    echo "ERROR: Missing or empty A3 telemetry file: ${csv_path}"
    exit 1
  fi
  echo "  [OK] ${csv_path}"
done

# ------------------------------------------------------------------------------
# [2/7] Workstream A Unit Tests (A4 EC2 Catalog + A5 Policy Manager)
# ------------------------------------------------------------------------------
echo ""
echo "--- [2/7] Running Workstream A Unit Tests (Catalog & Policy Manager) ---"
pytest -v tests/catalog/test_catalog.py tests/policy/test_simple_policy.py

# ------------------------------------------------------------------------------
# [3/7] Workstream B Unit Tests (Models, Baselines, SA, Two-Phase Balance)
# ------------------------------------------------------------------------------
echo ""
echo "--- [3/7] Running Workstream B Unit Tests (tests/kubeopt) ---"
PYTHONPATH="${PROJECT_ROOT}/src:${KUBEOPT_TESTS}:${PYTHONPATH}" \
  pytest -q "${KUBEOPT_TESTS}"

# ------------------------------------------------------------------------------
# [4/7] Integration Bridge Unit Tests (Unit Conversions & E2E Plumbing)
# ------------------------------------------------------------------------------
echo ""
echo "--- [4/7] Running Integration Bridge pytest Suite ---"
pytest -v "${INTEGRATION_TEST}"

# ------------------------------------------------------------------------------
# [5/7] Full Matrix Execution: 3 A3 Profiles x 3 Solvers (ffd, sa, two_phase)
# ------------------------------------------------------------------------------
echo ""
echo "--- [5/7] Executing Integration Matrix (burst/steady/variable x ffd/sa/two_phase) ---"
for entry in "${A3_RUNS[@]}"; do
  profile="${entry%%:*}"
  csv_path="${entry#*:}"

  # Burst allows 25% overflow to dynamic-overflow; steady & variable fit more tightly on static
  case "${profile}" in
    burst)    epsilon="0.25" ;;
    variable) epsilon="0.15" ;;
    steady)   epsilon="0.0"  ;;
  esac

  for solver in "${SOLVERS[@]}"; do
    run_dir="${OUT_ROOT}/${profile}_${solver}"
    mkdir -p "${run_dir}"
    fleet_out="${run_dir}/fleet_intent.yaml"
    np_out="${run_dir}/nodepools.yaml"

    echo ""
    echo ">>> Running Profile='${profile}' (${csv_path}) | Solver='${solver}' \vert{} epsilon=${epsilon}"
    python3 "${BRIDGE_SCRIPT}" \
      --catalog "${CATALOG_FILE}" \
      --a3-summary-csv "${csv_path}" \
      --burst-epsilon "${epsilon}" \
      --solver "${solver}" \
      --iterations "${SA_ITERATIONS}" \
      --seed 42 \
      --max-hourly-usd 0.35 \
      --max-vcpus 6 \
      --fleet-out "${fleet_out}" \
      --nodepools-out "${np_out}"
  done
done

# ------------------------------------------------------------------------------
# [6/7] A5 Policy Manager Handoff, Approval Gate & Karpenter v1 Invariant Audit
# ------------------------------------------------------------------------------
echo ""
echo "--- [6/7] Auditing Generated Karpenter v1 Manifests & Policy Manager Handoff ---"

FINAL_FLEET="${OUT_ROOT}/burst_two_phase/fleet_intent.yaml"
FINAL_NODEPOOLS="${PROJECT_ROOT}/manifests/generated/integration/nodepools.yaml"

python3 "${POLICY_SCRIPT}" \
  --fleet "${FINAL_FLEET}" \
  --catalog "${CATALOG_FILE}" \
  --out-file "${FINAL_NODEPOOLS}" \
  --diff

if python3 "${POLICY_SCRIPT}" \
  --fleet "${FINAL_FLEET}" \
  --catalog "${CATALOG_FILE}" \
  --out-file "${FINAL_NODEPOOLS}" \
  --apply; then
  echo "ERROR: Unapproved --apply should have been blocked by approval gate!"
  exit 1
else
  echo "[PASS] Approval gate blocked unapproved --apply on Workstream B fleet."
fi

# Programmatically audit every generated NodePool YAML across all 9 matrix runs
python3 - "${OUT_ROOT}" "${CATALOG_FILE}" <<'PY'
import json
from pathlib import Path
import sys
import yaml

root = Path(sys.argv[1])
catalog = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
prices = {i["instance_type"]: float(i["pricing"]["on_demand_hourly_usd"]) for i in catalog["instances"]}

profiles = ["burst", "steady", "variable"]
solvers = ["ffd", "sa", "two_phase"]

print("\n=== Integration Matrix Summary (3 A3 Profiles x 3 Solvers) ===")
print(f"{'Profile':<10} {'Solver':<11} {'Static Fleet':<28} {'Nodes':<6} {'Static $/hr':<12} {'Pools (S+O)'}")
print("-" * 82)

for profile in profiles:
    for solver in solvers:
        run_dir = root / f"{profile}_{solver}"
        fleet = yaml.safe_load((run_dir / "fleet_intent.yaml").read_text(encoding="utf-8"))
        pools = list(yaml.safe_load_all((run_dir / "nodepools.yaml").read_text(encoding="utf-8")))

        static_pools = [p for p in pools if "replicas" in p["spec"]]
        overflow_pools = [p for p in pools if p["metadata"]["name"] == "dynamic-overflow"]

        assert len(static_pools) == len(fleet["static_pools"]), f"{profile}/{solver}: static pool count mismatch"
        assert len(overflow_pools) == 1, f"{profile}/{solver}: expected exactly 1 dynamic-overflow pool"

        for sp in static_pools:
            assert sp["apiVersion"] == "karpenter.sh/v1"
            assert sp["kind"] == "NodePool"
            rep = int(sp["spec"]["replicas"])
            assert rep >= 1
            assert sp["spec"]["limits"] == {"nodes": rep + 1}, f"{sp['metadata']['name']}: invalid limits"
            assert "weight" not in sp["spec"], f"{sp['metadata']['name']}: weight forbidden on static pool"
            assert "disruption" not in sp["spec"], f"{sp['metadata']['name']}: disruption forbidden on static pool"
            assert sp["spec"]["template"]["metadata"]["labels"]["kubeopt.io/capacity-mode"] == "static"
            tpl_spec = sp["spec"]["template"]["spec"]
            assert tpl_spec["nodeClassRef"]["name"] == fleet["node_class"]
            req_keys = {r["key"] for r in tpl_spec["requirements"]}
            assert "topology.kubernetes.io/zone" in req_keys

        ov = overflow_pools[0]
        assert "replicas" not in ov["spec"]
        assert ov["spec"]["disruption"]["consolidationPolicy"] == "WhenEmptyOrUnderutilized"
        assert ov["spec"]["template"]["metadata"]["labels"]["kubeopt.io/capacity-mode"] == "overflow"

        fleet_desc = ", ".join(f"{x['replicas']}x {x['instance_type']}" for x in fleet["static_pools"])
        total_nodes = sum(int(x["replicas"]) for x in fleet["static_pools"])
        total_cost = sum(int(x["replicas"]) * prices[x["instance_type"]] for x in fleet["static_pools"])
        assert total_cost <= float(fleet["max_hourly_usd"]), f"{profile}/{solver}: exceeded Free-Credit cap!"

        print(f"{profile:<10} {solver:<11} {fleet_desc:<28} {total_nodes:<6} ${total_cost:<11.4f} {len(static_pools)}S + {len(overflow_pools)}O")

print("\n[PASS] All 9 matrix runs passed Karpenter v1 Static/Overflow & Free-Credit invariant checks.")
PY

# ------------------------------------------------------------------------------
# [7/7] Optional Live Server-Side Dry-Run (--live)
# ------------------------------------------------------------------------------
if [ "${LIVE_FLAG}" = "--live" ]; then
  echo ""
  echo "--- [7/7] Running Live EKS Karpenter Webhook Dry-Run (--live) ---"
  python3 "${POLICY_SCRIPT}" \
    --fleet "${FINAL_FLEET}" \
    --catalog "${CATALOG_FILE}" \
    --out-file "${FINAL_NODEPOOLS}" \
    --dry-run
else
  echo ""
  echo "--- [7/7] Offline Mode Complete ($0.00 AWS Spend) ---"
  echo "  Promoted burst/two_phase Karpenter manifests -> ${FINAL_NODEPOOLS}"
  echo "  To validate against a live EKS cluster later, run: ./scripts/verify-integration.sh --live"
fi

echo "========================================================================"
echo " PASS: Full Work "