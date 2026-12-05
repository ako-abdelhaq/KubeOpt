#!/usr/bin/env bash
set -euo pipefail

main() {
  local PROJECT_ROOT CLUSTER_NAME KARPENTER_TAG KARPENTER_CACHE CATALOG_FILE KWOK_JSON
  PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  cd "${PROJECT_ROOT}"
  [ -f "${PROJECT_ROOT}/.venv/bin/activate" ] && source "${PROJECT_ROOT}/.venv/bin/activate"

  CLUSTER_NAME="${KIND_CLUSTER_NAME:-kubeopt-kwok-benchmark}"
  KARPENTER_TAG="${KARPENTER_TAG:-v1.14.1}"
  KARPENTER_CACHE="${HOME}/.cache/karpenter-upstream-${KARPENTER_TAG}"
  CATALOG_FILE="${PROJECT_ROOT}/artifacts/catalog_eu_west_1.json"
  KWOK_JSON="${PROJECT_ROOT}/artifacts/kwok_instance_types.json"
  local KIND_VERSION="${KIND_VERSION:-v0.27.0}"
  local KUBECTL_VERSION="${KUBECTL_VERSION:-v1.32.2}"
  local HELM_VERSION="${HELM_VERSION:-v3.17.2}"
  local CNI_MODE="prefix_delegation"
  local ACTION="setup"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --cni-mode)       CNI_MODE="$2"; shift 2 ;;
      --reload-catalog) ACTION="reload"; CNI_MODE="$2"; shift 2 ;;
      --teardown)       ACTION="teardown"; shift ;;
      *) echo "Usage: $0 [--cni-mode prefix_delegation|standard_secondary_ip] [--reload-catalog <mode>] [--teardown]" >&2; exit 1 ;;
    esac
  done

  local OS ARCH
  case "$(uname -s)" in
    Linux)  OS="linux" ;;
    Darwin) OS="darwin" ;;
    *) echo "ERROR: Unsupported OS '$(uname -s)'." >&2; exit 1 ;;
  esac
  case "$(uname -m)" in
    x86_64|amd64)  ARCH="amd64" ;;
    arm64|aarch64) ARCH="arm64" ;;
    *) echo "ERROR: Unsupported architecture '$(uname -m)'." >&2; exit 1 ;;
  esac

  download_file() {
    local url="$1" dest="$2"
    if ! curl -4 -fsSL --connect-timeout 8 "${url}" -o "${dest}" 2>/dev/null; then
      rm -f "${dest}"
      if command -v curl.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
        curl.exe -fsSL --connect-timeout 10 "${url}" -o "$(wslpath -w "${dest}")"
      else
        echo "ERROR: Failed to download ${url}." >&2
        exit 1
      fi
    fi
  }

  mkdir -p "${HOME}/.local/bin"
  export PATH="${HOME}/.local/bin:$(go env GOPATH 2>/dev/null || echo "${HOME}/go")/bin:${PATH}"

  if [ "${ACTION}" = "teardown" ]; then
    if command -v kind >/dev/null 2>&1 && kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}"; then
      echo "Deleting kind cluster '${CLUSTER_NAME}'..."
      kind delete cluster --name "${CLUSTER_NAME}"
    fi
    return 0
  fi

  # 1. Verify Docker daemon & base CLI tools
  if ! docker info >/dev/null 2>&1; then
    echo "ERROR: Docker daemon is not running. Start Docker Desktop with WSL2 integration enabled." >&2
    exit 1
  fi
  for bin in docker git go make python3; do
    if ! command -v "${bin}" >/dev/null 2>&1; then
      echo "ERROR: Required tool '${bin}' is missing. Install '${bin}' and retry." >&2
      exit 1
    fi
  done

  # 2. Auto-install kubectl, helm, kind into ~/.local/bin (OS/arch-aware)
  if ! command -v kubectl >/dev/null 2>&1; then
    echo "--- Installing kubectl ${KUBECTL_VERSION} (${OS}/${ARCH}) into ${HOME}/.local/bin/kubectl ---"
    local tmp_kubectl="${PROJECT_ROOT}/.tmp_kubectl"
    download_file "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/${OS}/${ARCH}/kubectl" "${tmp_kubectl}"
    chmod +x "${tmp_kubectl}"
    mv "${tmp_kubectl}" "${HOME}/.local/bin/kubectl"
  fi

  if ! command -v helm >/dev/null 2>&1; then
    echo "--- Installing helm ${HELM_VERSION} (${OS}/${ARCH}) into ${HOME}/.local/bin/helm ---"
    local tmp_helm_dir
    tmp_helm_dir="$(mktemp -d)"
    download_file "https://get.helm.sh/helm-${HELM_VERSION}-${OS}-${ARCH}.tar.gz" "${tmp_helm_dir}/helm.tar.gz"
    tar -xzf "${tmp_helm_dir}/helm.tar.gz" -C "${tmp_helm_dir}"
    chmod +x "${tmp_helm_dir}/${OS}-${ARCH}/helm"
    mv "${tmp_helm_dir}/${OS}-${ARCH}/helm" "${HOME}/.local/bin/helm"
    rm -rf "${tmp_helm_dir}"
  fi

  if ! command -v kind >/dev/null 2>&1; then
    echo "--- Installing kind ${KIND_VERSION} (${OS}/${ARCH}) into ${HOME}/.local/bin/kind ---"
    local tmp_kind="${PROJECT_ROOT}/.tmp_kind"
    download_file "https://kind.sigs.k8s.io/dl/${KIND_VERSION}/kind-${OS}-${ARCH}" "${tmp_kind}"
    chmod +x "${tmp_kind}"
    mv "${tmp_kind}" "${HOME}/.local/bin/kind"
  fi

  # 3. Auto-install ko via Go
  if ! command -v ko >/dev/null 2>&1; then
    echo "--- Installing ko via go install ---"
    go install github.com/google/ko@latest
  fi

  detect_karpenter_ns() {
    kubectl get deploy -A -l app.kubernetes.io/name=karpenter -o jsonpath='{.items[0].metadata.namespace}' 2>/dev/null || true
  }

  isolate_kind_daemonsets() {
    echo "--- Isolating kind host DaemonSets (kindnet, kube-proxy) from fake KWOK nodes ---"
    for ds in kindnet kube-proxy; do
      if kubectl get daemonset "${ds}" -n kube-system >/dev/null 2>&1; then
        local patch_json
        patch_json="$(kubectl get daemonset "${ds}" -n kube-system -o json | python3 -c '
import json, sys
ds = json.load(sys.stdin)
spec = ds["spec"]["template"]["spec"]
aff = (spec.get("affinity") or {}).get("nodeAffinity") or {}
req = aff.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
terms = [json.loads(json.dumps(t)) for t in (req.get("nodeSelectorTerms") or [])]
required_exprs = [
    {"key": "kwok.x-k8s.io/node", "operator": "DoesNotExist"},
    {"key": "kubeopt.io/workload-tier", "operator": "DoesNotExist"},
]
if not terms:
    terms = [{"matchExpressions": list(required_exprs)}]
else:
    for t in terms:
        me = t.setdefault("matchExpressions", [])
        me[:] = [e for e in me if not (e.get("key") == "type" and e.get("operator") == "NotIn" and e.get("values") == ["kwok"])]
        for expr in required_exprs:
            if not any(e.get("key") == expr["key"] and e.get("operator") == expr["operator"] for e in me):
                me.append(expr)
print(json.dumps({
    "spec": {"template": {"spec": {"affinity": {"nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": terms}
    }}}}}
}))
')"
        kubectl patch daemonset "${ds}" -n kube-system --type=merge --patch "${patch_json}"
      fi
    done
    kubectl rollout status daemonset/kindnet -n kube-system --timeout=60s || true
    kubectl rollout status daemonset/kube-proxy -n kube-system --timeout=60s || true
  }

  patch_instance_types_cm() {
    local ns="$1"
    local container_name raw_img fixed_img pull_policy="IfNotPresent"
    container_name="$(kubectl get deployment/karpenter -n "${ns}" -o jsonpath='{.spec.template.spec.containers[0].name}')"
    raw_img="$(kubectl get deployment/karpenter -n "${ns}" -o jsonpath='{.spec.template.spec.containers[0].image}')"
    fixed_img="${raw_img}"
    if [[ "${raw_img}" == *"@"* && "${raw_img#*@}" != sha256:* ]]; then
      fixed_img="${raw_img%%@*}"
    fi
    if [[ "${fixed_img}" == kind.local/* ]]; then
      pull_policy="Never"
    fi

    echo "--- Mounting ${CNI_MODE} catalog & tuned batching/QPS into deployment/karpenter (ns: ${ns}, image: ${fixed_img}) ---"

    kubectl create configmap kwok-instance-types -n "${ns}" \
      --from-file=instance_types.json="${KWOK_JSON}" \
      --dry-run=client -o yaml | kubectl apply -f -

    kubectl patch deployment/karpenter -n "${ns}" --type=strategic --patch "{
      \"spec\": {
        \"replicas\": 1,
        \"strategy\": {
          \"type\": \"Recreate\",
          \"rollingUpdate\": null
        },
        \"template\": {
          \"spec\": {
            \"topologySpreadConstraints\": null,
            \"affinity\": {
              \"podAntiAffinity\": null
            },
            \"volumes\": [{\"name\": \"kwok-instance-types\", \"configMap\": {\"name\": \"kwok-instance-types\"}}],
            \"containers\": [{
              \"name\": \"${container_name}\",
              \"image\": \"${fixed_img}\",
              \"imagePullPolicy\": \"${pull_policy}\",
              \"resources\": {
                \"requests\": {\"cpu\": \"200m\", \"memory\": \"256Mi\"}
              },
              \"env\": [
                {\"name\": \"INSTANCE_TYPES_FILE_PATH\", \"value\": \"/etc/karpenter/instance_types.json\"},
                {\"name\": \"BATCH_IDLE_DURATION\", \"value\": \"1s\"},
                {\"name\": \"BATCH_MAX_DURATION\", \"value\": \"10s\"},
                {\"name\": \"KUBE_CLIENT_QPS\", \"value\": \"200\"},
                {\"name\": \"KUBE_CLIENT_BURST\", \"value\": \"300\"}
              ],
              \"volumeMounts\": [{\"name\": \"kwok-instance-types\", \"mountPath\": \"/etc/karpenter\", \"readOnly\": true}]
            }]
          }
        }
      }
    }"

    kubectl rollout restart deployment/karpenter -n "${ns}"
    if ! kubectl rollout status deployment/karpenter -n "${ns}" --timeout=120s; then
      echo ""
      echo "=== DIAGNOSTICS: deployment/karpenter failed to become Ready ==="
      kubectl get pods -n "${ns}" -o wide
      kubectl describe pods -n "${ns}" -l app.kubernetes.io/name=karpenter | tail -n 45
      kubectl logs -n "${ns}" -l app.kubernetes.io/name=karpenter --all-containers --tail=45 || true
      exit 1
    fi

    # Ensure KWOK controller pod is also Ready before starting benchmarks
    echo "--- Waiting for kwok-controller to become Ready ---"
    if ! kubectl wait --for=condition=Ready pod -n "${ns}" -l app=kwok-controller --timeout=180s 2>/dev/null; then
      kubectl get pods -n "${ns}" -o wide
    fi
  }

  # 3b. Auto-install yq (v4) and controller-gen required by Karpenter's `make verify`
  if ! command -v yq >/dev/null 2>&1; then
    echo "--- Installing yq v4 (${OS}/${ARCH}) into ${HOME}/.local/bin/yq ---"
    local tmp_yq="${PROJECT_ROOT}/.tmp_yq"
    download_file "https://github.com/mikefarah/yq/releases/latest/download/yq_${OS}_${ARCH}" "${tmp_yq}"
    chmod +x "${tmp_yq}"
    mv "${tmp_yq}" "${HOME}/.local/bin/yq"
  fi
  if ! command -v controller-gen >/dev/null 2>&1; then
    echo "--- Installing controller-gen via go install ---"
    go install sigs.k8s.io/controller-tools/cmd/controller-gen@latest
  fi

  # 4. Export catalog_eu_west_1.json -> kwok_instance_types.json
  echo "---     [.1/5] Exporting catalog (${CNI_MODE}) -> ${KWOK_JSON} ---"
  python3 src/tools/export_kwok_instance_types.py --catalog "${CATALOG_FILE}" --cni-mode "${CNI_MODE}" --out "${KWOK_JSON}"

  if [ "${ACTION}" = "reload" ]; then
    kubectl config use-context "kind-${CLUSTER_NAME}" >/dev/null
    isolate_kind_daemonsets
    local karp_ns
    karp_ns="$(detect_karpenter_ns)"
    [ -n "${karp_ns}" ] || { echo "ERROR: deployment/karpenter not found in kind-${CLUSTER_NAME}." >&2; exit 1; }
    patch_instance_types_cm "${karp_ns}"
    echo "[OK] Reloaded real Karpenter with '${CNI_MODE}' catalog."
    return 0
  fi

  # 5. Create local kind cluster & lock kubectl context
  echo "---     [.2/5] Ensuring local kind cluster '${CLUSTER_NAME}' exists ---"
  if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
    kind create cluster --name "${CLUSTER_NAME}"
  fi
  kubectl config use-context "kind-${CLUSTER_NAME}"
  isolate_kind_daemonsets

  # 6. Clone upstream Karpenter into native Linux ext4 cache
  echo "---     [.3/5] Preparing upstream kubernetes-sigs/karpenter (${KARPENTER_TAG}) ---"
  if [ ! -d "${KARPENTER_CACHE}/.git" ]; then
    mkdir -p "$(dirname "${KARPENTER_CACHE}")"
    git clone --depth 1 --branch "${KARPENTER_TAG}" https://github.com/kubernetes-sigs/karpenter.git "${KARPENTER_CACHE}"
  else
    git -C "${KARPENTER_CACHE}" checkout -- .
  fi

  # 7. Install KWOK + build & deploy real Karpenter provider into kind.local
  local existing_ns
  existing_ns="$(detect_karpenter_ns)"
  if [ -n "${existing_ns}" ] \
    && kubectl get crd kwoknodeclasses.karpenter.kwok.sh >/dev/null 2>&1 \
    && kubectl get deploy -A -o name | grep -q "kwok-controller"; then
    echo "---     [.4/5] Reusing existing Karpenter (ns: ${existing_ns}) & KWOK in kind-${CLUSTER_NAME} ---"
  else
    echo "---     [.4/5] Building & deploying real Karpenter KWOK provider into kind.local ---"
    local kwok_ref kwok_cache
    kwok_ref="$(grep -RhoE 'kubernetes-sigs/kwok[^"'"'"' ]*\?ref=v[0-9.]+' "${KARPENTER_CACHE}/hack" 2>/dev/null | head -n 1 | sed 's/.*ref=//' || true)"
    kwok_ref="${kwok_ref:-v0.6.0}"
    kwok_cache="${HOME}/.cache/kwok-upstream-${kwok_ref}"

    if [ ! -d "${kwok_cache}/.git" ]; then
      echo "--- Pre-cloning kubernetes-sigs/kwok (${kwok_ref}) into ${kwok_cache} ---"
      mkdir -p "$(dirname "${kwok_cache}")"
      git clone --depth 1 --branch "${kwok_ref}" https://github.com/kubernetes-sigs/kwok.git "${kwok_cache}"
    fi

    (
      cd "${KARPENTER_CACHE}"
      export KWOK_REPO="kind.local"
      export KIND_CLUSTER_NAME="${CLUSTER_NAME}"
      export GIT_CONFIG_COUNT=2
      export GIT_CONFIG_KEY_0="url.file://${kwok_cache}.insteadOf"
      export GIT_CONFIG_VALUE_0="https://github.com/kubernetes-sigs/kwok.git"
      export GIT_CONFIG_KEY_1="url.file://${kwok_cache}.insteadOf"
      export GIT_CONFIG_VALUE_1="https://github.com/kubernetes-sigs/kwok"
      make install-kwok
      make apply
    )
  fi

  local karp_ns
  karp_ns="$(detect_karpenter_ns)"
  [ -n "${karp_ns}" ] || { echo "ERROR: deployment/karpenter not found after 'make apply'." >&2; exit 1; }
  patch_instance_types_cm "${karp_ns}"

  # 8. Apply KWOKNodeClass & Dynamic Benchmark NodePool
  # We can use nodes: 100%
  echo "---     [.5/5] Applying KWOKNodeClass & Dynamic Benchmark NodePool ---"
  kubectl apply -f - <<'EOF'
apiVersion: karpenter.kwok.sh/v1alpha1
kind: KWOKNodeClass
metadata:
  name: default
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: kwok-benchmark
spec:
  disruption:
    consolidationPolicy: WhenEmptyOrUnderutilized
    consolidateAfter: 10s
    budgets:
      - nodes: "10%"
  template:
    metadata:
      labels:
        kubeopt.io/workload-tier: application
        kubeopt.io/capacity-mode: dynamic-karpenter
    spec:
      nodeClassRef:
        group: karpenter.kwok.sh
        kind: KWOKNodeClass
        name: default
      taints:
        - key: kubeopt.io/workload-tier
          value: application
          effect: NoSchedule
      requirements:
        - key: kubernetes.io/arch
          operator: In
          values: ["amd64"]
        - key: kubernetes.io/os
          operator: In
          values: ["linux"]
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["on-demand"]
        - key: topology.kubernetes.io/zone
          operator: In
          values: ["eu-west-1a", "eu-west-1b"]
EOF

  echo "=== [READY] Real Karpenter (${KARPENTER_TAG}) + KWOK active on kind-${CLUSTER_NAME} ==="
}

main "$@"
