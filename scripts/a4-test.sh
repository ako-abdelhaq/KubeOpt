#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${PROJECT_ROOT}"
source "${PROJECT_ROOT}/.venv/bin/activate"
pip install pyyaml

EVIDENCE_FILE="docs/validation/a4-evidence.log"
CATALOG_FILE="artifacts/catalog_eu_west_1.json"
mkdir -p docs/validation artifacts
exec > >(tee "${EVIDENCE_FILE}") 2>&1

echo "=== Milestone A4 Verification Started at $(date -u +"%Y-%m-%dT%H:%M:%SZ") ==="

echo "--- [1/4] Running Offline pytest Unit Test Suite (Pagination, Pricing, Calculations & Schema) ---"
pytest -v tests/catalog/test_catalog.py

echo ""
echo "--- [2/4] Generating Fresh AWS EC2 Instance Catalog for eu-west-1 ---"
python3 src/tools/ec2_catalog.py \
  --region eu-west-1 \
  --cni-mode prefix_delegation \
  --max-vcpus 16 \
  --output "${CATALOG_FILE}"

echo ""
echo "--- [3/4] Verifying Fresh vs. Cached Provenance Behavior ---"
IS_CACHED_FRESH=$(python3 -c "import json; print(json.load(open('${CATALOG_FILE}'))['is_cached'])")
echo "Fresh generation is_cached flag: ${IS_CACHED_FRESH}"
if [ "${IS_CACHED_FRESH}" != "False" ]; then
  echo "ERROR: Expected is_cached=False on fresh generation!"
  exit 1
fi

python3 src/tools/ec2_catalog.py \
  --region eu-west-1 \
  --use-cache \
  --max-cache-age-seconds 3600 \
  --output "${CATALOG_FILE}" >/dev/null

IS_CACHED_RELOAD=$(python3 -c "import json; print(json.load(open('${CATALOG_FILE}'))['is_cached'])")
echo "Cached reload is_cached flag:    ${IS_CACHED_RELOAD}"
if [ "${IS_CACHED_RELOAD}" != "True" ]; then
  echo "ERROR: Expected is_cached=True on cached reload!"
  exit 1
fi

echo ""
echo "--- [4/4] Inspecting Sample Normalized Record (c6i.large) from ${CATALOG_FILE} ---"
python3 -c "
import json
cat = json.load(open('${CATALOG_FILE}'))
matches = [i for i in cat['instances'] if i['instance_type'] == 'c6i.large'] or cat['instances'][:1]
print(json.dumps(matches[0], indent=2))
"

echo "=== PASS: Milestone A4 Verification Complete! Evidence saved to ${EVIDENCE_FILE} ==="