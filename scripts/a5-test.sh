#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${PROJECT_ROOT}"
source "${PROJECT_ROOT}/.venv/bin/activate"
pip install pyyaml

LIVE_CHECK="${1:-}"
EVIDENCE_FILE="docs/validation/a5-evidence.log"
OUT_YAML="manifests/generated/nodepools.yaml"
mkdir -p docs/validation manifests/generated
exec > >(tee "${EVIDENCE_FILE}") 2>&1

echo "=== Milestone A5 Verification Started at $(date -u +"%Y-%m-%dT%H:%M:%SZ") ==="

echo "--- [1/5] Running Offline pytest Suite ---"
pytest -v tests/policy/test_simple_policy.py

echo ""
echo "--- [2/5] Verifying Rejection of Invalid Fleet Document ---"
if python3 src/tools/policy_manager.py --fleet tests/fleet_intent/invalid_fleet.yaml --out-file "${OUT_YAML}"; then
  echo "FAIL: invalid_fleet.yaml should have been rejected!"
  exit 1
else
  echo "[PASS] invalid_fleet.yaml rejected as expected."
fi

echo ""
echo "--- [3/5] Generating Static + Dynamic Overflow NodePools from simple_fleet.yaml ---"
python3 src/tools/policy_manager.py \
  --fleet tests/fleet_intent/simple_fleet.yaml \
  --out-file "${OUT_YAML}" \
  --diff

echo ""
echo "--- [4/5] Verifying Approval Gate Blocks Unapproved --apply ---"
if python3 src/tools/policy_manager.py \
  --fleet tests/fleet_intent/simple_fleet.yaml \
  --out-file "${OUT_YAML}" \
  --apply; then
  echo "FAIL: Unapproved --apply should have been blocked!"
  exit 1
else
  echo "[PASS] Unapproved --apply blocked as expected."
fi

echo ""
echo "--- [5/5] Inspecting Generated Karpenter v1 Manifests (${OUT_YAML}) ---"
cat "${OUT_YAML}"

if [ "${LIVE_CHECK}" = "--live" ]; then
  echo ""
  echo "--- [LIVE BONUS] Running Kubernetes Server-Side Webhook Dry-Run ---"
  python3 src/tools/policy_manager.py \
    --fleet tests/fleet_intent/simple_fleet.yaml \
    --out-file "${OUT_YAML}" \
    --dry-run
fi

echo ""
echo "=== PASS: Milestone A5 Verification Complete! Evidence saved to ${EVIDENCE_FILE} ==="