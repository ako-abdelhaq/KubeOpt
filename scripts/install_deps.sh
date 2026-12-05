#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# KubeOpt Universal Dependency Installer
# Creates and populates ${PROJECT_ROOT}/.venv on Linux, macOS, and WSL2
# (including repos under /mnt/c). Never renames .venv and never runs benchmarks.
#
# Usage:
#   ./install_deps.sh                         Install core + dynamic (if present) deps into ./.venv
#   ./install_deps.sh --project-dir /path     Explicitly specify KubeOpt repo root
#   ./install_deps.sh --skip-dynamic          Skip src/kubeopt_dynamic/requirements.txt
#   ./install_deps.sh --with-loadtest         Also install optional locust package
#   ./install_deps.sh --download-wheels       Download offline wheels into ./wheels
#   ./install_deps.sh --recreate              Delete and rebuild ./.venv from scratch
#
# Optional environment variables:
#   PYTHON_BIN=python3.12                     Override base Python interpreter (>=3.10)
# ==============================================================================

log()  { printf '[%s] [SETUP] %s\n' "$(date +%H:%M:%S)" "$*"; }
warn() { printf '[%s] [WARN]  %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
fail() { printf '[%s] [ERROR] %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

WITH_LOADTEST=0
SKIP_DYNAMIC=0
DOWNLOAD_WHEELS=0
RECREATE=0
PROJECT_DIR_ARG=""

while (( $# > 0 )); do
  case "$1" in
    --project-dir)
      [[ $# -ge 2 ]] || fail "--project-dir requires a path argument"
      PROJECT_DIR_ARG="$2"
      shift 2
      ;;
    --with-loadtest)
      WITH_LOADTEST=1
      shift
      ;;
    --skip-dynamic)
      SKIP_DYNAMIC=1
      shift
      ;;
    --download-wheels)
      DOWNLOAD_WHEELS=1
      shift
      ;;
    --recreate)
      RECREATE=1
      shift
      ;;
    -h|--help)
      sed -n '4,19p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      fail "Unknown option: $1 (use --help for usage)"
      ;;
  esac
done

# ------------------------------------------------------------------------------
# 1. Locate KubeOpt repository root (works from repo root, scripts/, or subdirs)
# ------------------------------------------------------------------------------
is_kubeopt_root() {
  local d="$1"
  [[ -d "${d}/src/kubeopt" || -f "${d}/kubeopt/__init__.py" || -d "${d}/kubeopt" ]]
}

find_root_upward() {
  local cur="$1"
  while [[ -n "$cur" && "$cur" != "/" ]]; do
    if is_kubeopt_root "$cur"; then
      printf '%s\n' "$cur"
      return 0
    fi
    cur="$(dirname "$cur")"
  done
  return 1
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT=""

if [[ -n "$PROJECT_DIR_ARG" ]]; then
  PROJECT_ROOT="$(cd "$PROJECT_DIR_ARG" && pwd)"
elif PROJECT_ROOT="$(find_root_upward "$PWD")"; then
  :
elif PROJECT_ROOT="$(find_root_upward "$SCRIPT_DIR")"; then
  :
else
  fail "Could not locate KubeOpt repo root (expected src/kubeopt or kubeopt/). cd into the repo or pass --project-dir /path/to/KubeOpt"
fi

is_kubeopt_root "$PROJECT_ROOT" || fail "Directory '$PROJECT_ROOT' does not contain src/kubeopt or kubeopt/"
cd "$PROJECT_ROOT"
log "Repository root: $PROJECT_ROOT"

# Always use ${PROJECT_ROOT}/.venv so all existing scripts work unmodified
VENV_DIR="${PROJECT_ROOT}/.venv"
DYNAMIC_REQ="${PROJECT_ROOT}/src/kubeopt_dynamic/requirements.txt"

# Required third-party PyPI packages (botocore comes with boto3)
REQUIRED_PACKAGES=(
  "numpy>=1.24"
  "scipy>=1.11"
  "pyyaml>=6.0"
  "jsonschema>=4.18"
  "boto3>=1.28"
  "pytest>=7"
)

if (( WITH_LOADTEST == 1 )); then
  REQUIRED_PACKAGES+=("locust>=2.20")
fi

# ------------------------------------------------------------------------------
# 2. Verify base Python >= 3.10
# ------------------------------------------------------------------------------
PYTHON_BIN="${PYTHON_BIN:-python3}"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || fail "python3 not found. Install Python 3.10+ first."

"$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || fail "Python 3.10+ required; found $("$PYTHON_BIN" --version 2>&1)"

if (( RECREATE == 1 )) && [[ -d "$VENV_DIR" ]]; then
  log "Removing existing ${VENV_DIR}"
  rm -rf "$VENV_DIR"
fi

# ------------------------------------------------------------------------------
# 3. Robust download helper (IPv4-first + WSL2 curl.exe fallback)
# ------------------------------------------------------------------------------
download_file() {
  local url="$1"
  local dest="$2"
  if command -v curl >/dev/null 2>&1; then
    if curl -4 -fsSL --retry 3 --connect-timeout 10 "$url" -o "$dest" 2>/dev/null; then
      return 0
    fi
    if curl -fsSL --retry 2 --connect-timeout 10 "$url" -o "$dest" 2>/dev/null; then
      return 0
    fi
  fi
  rm -f "$dest"
  if command -v curl.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
    curl.exe -fsSL --connect-timeout 15 "$url" -o "$(wslpath -w "$dest")" && return 0
  fi
  return 1
}

# ------------------------------------------------------------------------------
# 4. Create ./.venv & ensure working pip (handles broken Ubuntu python3-pip-whl)
# ------------------------------------------------------------------------------
ensure_venv_pip() {
  local vpy="${VENV_DIR}/bin/python"

  if [[ ! -x "$vpy" ]]; then
    log "Creating ${VENV_DIR}"
    if ! "$PYTHON_BIN" -m venv --without-pip "$VENV_DIR" 2>/dev/null; then
      warn "Standard venv failed; retrying with --without-pip --copies"
      rm -rf "$VENV_DIR"
      "$PYTHON_BIN" -m venv --without-pip --copies "$VENV_DIR"
    fi
  fi

  if ! "$vpy" -c "import pip, pip._vendor.urllib3.util.wait" >/dev/null 2>&1; then
    log "Bootstrapping clean pip into ${VENV_DIR}"
    local get_pip_tmp
    get_pip_tmp="$(mktemp "${TMPDIR:-/tmp}/get-pip.XXXXXX.py")"
    trap 'rm -f "${get_pip_tmp:-}"' RETURN
    download_file "https://bootstrap.pypa.io/get-pip.py" "$get_pip_tmp" \
      || fail "Failed to download get-pip.py. Check internet/DNS or IPv6 routing."
    "$vpy" "$get_pip_tmp" --no-warn-script-location
    rm -f "$get_pip_tmp"
  fi
}

# ------------------------------------------------------------------------------
# 5. Optional: download offline wheels into ./wheels and exit
# ------------------------------------------------------------------------------
if (( DOWNLOAD_WHEELS == 1 )); then
  ensure_venv_pip
  mkdir -p "${PROJECT_ROOT}/wheels"
  log "Downloading wheels into ${PROJECT_ROOT}/wheels ..."
  dl_args=(setuptools wheel "${REQUIRED_PACKAGES[@]}")
  if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
    dl_args+=(-r "$DYNAMIC_REQ")
  fi
  "${VENV_DIR}/bin/python" -m pip download -d "${PROJECT_ROOT}/wheels" "${dl_args[@]}"
  log "Done. Copy the repo (including ./wheels) to an offline machine with matching OS/Python and run ./install_deps.sh"
  exit 0
fi

# ------------------------------------------------------------------------------
# 6. Install dependencies into ./.venv (supports offline ./wheels, uv, or pip)
# ------------------------------------------------------------------------------
WHEELS_DIR="${PROJECT_ROOT}/wheels"
USE_OFFLINE=0
if [[ -d "$WHEELS_DIR" ]] && compgen -G "${WHEELS_DIR}/*.whl" >/dev/null 2>&1; then
  USE_OFFLINE=1
  log "Offline wheelhouse detected at $WHEELS_DIR"
fi

if command -v uv >/dev/null 2>&1; then
  log "Using uv to populate ${VENV_DIR}"
  [[ -x "${VENV_DIR}/bin/python" ]] || uv venv "$VENV_DIR" --python "$PYTHON_BIN"

  if (( USE_OFFLINE == 1 )); then
    uv pip install --python "${VENV_DIR}/bin/python" --no-index --find-links "$WHEELS_DIR" "${REQUIRED_PACKAGES[@]}"
    if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
      uv pip install --python "${VENV_DIR}/bin/python" --no-index --find-links "$WHEELS_DIR" -r "$DYNAMIC_REQ"
    fi
    if [[ -f "${PROJECT_ROOT}/pyproject.toml" ]]; then
      uv pip install --python "${VENV_DIR}/bin/python" --no-index --find-links "$WHEELS_DIR" --no-deps --no-build-isolation -e "$PROJECT_ROOT"
    fi
  else
    uv pip install --python "${VENV_DIR}/bin/python" "${REQUIRED_PACKAGES[@]}"
    if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
      uv pip install --python "${VENV_DIR}/bin/python" -r "$DYNAMIC_REQ"
    fi
    if [[ -f "${PROJECT_ROOT}/pyproject.toml" ]]; then
      uv pip install --python "${VENV_DIR}/bin/python" -e "${PROJECT_ROOT}[dev]"
    fi
  fi
else
  ensure_venv_pip
  VPY="${VENV_DIR}/bin/python"

  if (( USE_OFFLINE == 1 )); then
    log "Installing packages offline from $WHEELS_DIR"
    "$VPY" -m pip install --no-index --find-links "$WHEELS_DIR" setuptools wheel "${REQUIRED_PACKAGES[@]}"
    if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
      "$VPY" -m pip install --no-index --find-links "$WHEELS_DIR" -r "$DYNAMIC_REQ"
    fi
    if [[ -f "${PROJECT_ROOT}/pyproject.toml" ]]; then
      "$VPY" -m pip install --no-index --find-links "$WHEELS_DIR" --no-deps --no-build-isolation -e "$PROJECT_ROOT"
    fi
  else
    log "Installing packages with pip into ${VENV_DIR}"
    "$VPY" -m pip install --upgrade setuptools wheel
    if [[ -f "${PROJECT_ROOT}/pyproject.toml" ]]; then
      "$VPY" -m pip install -e "${PROJECT_ROOT}[dev]"
    fi
    "$VPY" -m pip install "${REQUIRED_PACKAGES[@]}"
    if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
      log "Installing kubeopt_dynamic requirements from ${DYNAMIC_REQ}"
      "$VPY" -m pip install -r "$DYNAMIC_REQ"
    fi
  fi
fi

# ------------------------------------------------------------------------------
# 7. Register local repo module directories via .pth inside ./.venv
# ------------------------------------------------------------------------------
VPY="${VENV_DIR}/bin/python"
SITE_PACKAGES="$("$VPY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
PTH_FILE="${SITE_PACKAGES}/kubeopt_local_paths.pth"
: > "$PTH_FILE"

add_pth() {
  local p="$1"
  if [[ -d "$p" ]] && ! grep -Fxq "$p" "$PTH_FILE" 2>/dev/null; then
    printf '%s\n' "$p" >> "$PTH_FILE"
  fi
}

[[ -d "${PROJECT_ROOT}/src/kubeopt" ]] && add_pth "${PROJECT_ROOT}/src"
[[ -d "${PROJECT_ROOT}/kubeopt" ]]     && add_pth "${PROJECT_ROOT}"
[[ -d "${PROJECT_ROOT}/src/tools" ]]   && add_pth "${PROJECT_ROOT}/src/tools"
[[ -d "${PROJECT_ROOT}/tools" ]]       && add_pth "${PROJECT_ROOT}/tools"

log "Registered local Python paths in $PTH_FILE:"
sed 's/^/  - /' "$PTH_FILE"

# ------------------------------------------------------------------------------
# 8. Verify imports and pytest binary inside ./.venv
# ------------------------------------------------------------------------------
CHECK_DYNAMIC=0
if (( SKIP_DYNAMIC == 0 )) && [[ -f "$DYNAMIC_REQ" ]]; then
  CHECK_DYNAMIC=1
fi

log "Verifying ./.venv modules..."
"$VPY" - "$WITH_LOADTEST" "$CHECK_DYNAMIC" <<'EOF'
import importlib
import sys

with_loadtest = sys.argv[1] == "1"
check_dynamic = sys.argv[2] == "1"

required = ["kubeopt", "numpy", "scipy", "yaml", "jsonschema", "boto3", "botocore", "pytest"]
if with_loadtest:
    required.append("locust")
if check_dynamic:
    required.extend(["pandas", "statsmodels", "statsforecast"])

missing = []
for mod in required:
    try:
        m = importlib.import_module(mod)
        if mod == "kubeopt":
            print(f"kubeopt: {getattr(m, '__file__', m)}")
    except Exception as exc:
        missing.append(f"{mod} ({exc})")

if missing:
    raise SystemExit("Verification failed; missing modules: " + ", ".join(missing))

print("All Python dependencies verified:", ", ".join(required))
EOF

"${VENV_DIR}/bin/pytest" --version

cat <<EOF

========================================================================
Done. Python dependencies are installed in:
  ${VENV_DIR}

Activate before running tests or benchmarks:
  source .venv/bin/activate

Next steps (if setting up the local Kind + Karpenter + KWOK cluster):
  ./scripts/setup-kind-karpenter-kwok.sh
  ./scripts/check_benchmark_ready.sh
========================================================================
EOF
