#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REQ_FILE="${REPO_ROOT}/src/kubeopt_dynamic/requirements.txt"

if [[ -f "${REPO_ROOT}/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.venv/bin/activate"
fi

echo "=== Installing kubeopt_dynamic dependencies ==="
echo "Python: $(python3 --version)"
echo "Requirements: ${REQ_FILE}"

python3 -m pip install --upgrade pip >/dev/null
python3 -m pip install -r "${REQ_FILE}"

echo "=== Verifying forecasting stack imports ==="
python3 - <<'PY'
import numpy
import pandas
import scipy
import statsmodels
import statsforecast
from statsforecast import StatsForecast
from statsforecast.models import AutoETS, MSTL, SeasonalNaive
from statsforecast.utils import ConformalIntervals

print(
    f"OK | numpy={numpy.__version__} | pandas={pandas.__version__} "
    f"| scipy={scipy.__version__} | statsmodels={statsmodels.__version__} "
    f"| statsforecast={statsforecast.__version__}"
)
PY