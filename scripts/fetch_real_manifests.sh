#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${PROJECT_ROOT}/datasets/real_manifests"
FORCE="${1:-}"
mkdir -p "${OUT_DIR}"

download_file() {
  local url="$1"
  local target_tmp="$2"

  if curl -4 -fsSL --connect-timeout 5 --max-time 30 "${url}" -o "${target_tmp}" 2>/dev/null; then
    return 0
  fi
  rm -f "${target_tmp}"

  if command -v curl.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
    local win_tmp
    win_tmp="$(wslpath -w "${target_tmp}")"
    if curl.exe -fsSL --connect-timeout 8 --max-time 30 "${url}" -o "${win_tmp}"; then
      sed -i 's/\r$//' "${target_tmp}"
      return 0
    fi
    rm -f "${target_tmp}"
  fi

  return 1
}

fetch_with_mirrors() {
  local target_file="$1"
  shift
  local tmp_file="${target_file}.tmp"

  if [ "${FORCE}" != "--force" ] && [ -s "${target_file}" ] && grep -q "kind: Deployment" "${target_file}"; then
    echo "  [CACHE] Using existing ${target_file} (pass --force to re-download)"
    return 0
  fi

  for url in "$@"; do
    echo "  Trying: ${url}"
    if download_file "${url}" "${tmp_file}" \
      && [ -s "${tmp_file}" ] \
      && grep -q "kind: Deployment" "${tmp_file}"; then
      mv "${tmp_file}" "${target_file}"
      echo "  [OK] Saved ${target_file}"
      return 0
    fi
    rm -f "${tmp_file}"
  done

  echo "  [ERROR] All mirrors failed for $(basename "${target_file}")." >&2
  return 1
}

echo "=== [W1 & W5] Fetching Google Cloud Online Boutique (microservices-demo) ==="
fetch_with_mirrors "${OUT_DIR}/online-boutique.yaml" \
  "https://cdn.jsdelivr.net/gh/GoogleCloudPlatform/microservices-demo@main/release/kubernetes-manifests.yaml" \
  "https://raw.githubusercontent.com/GoogleCloudPlatform/microservices-demo/main/release/kubernetes-manifests.yaml" \
  "https://github.com/GoogleCloudPlatform/microservices-demo/raw/main/release/kubernetes-manifests.yaml"

echo ""
echo "=== [W2] Fetching CNCF OpenTelemetry Astronomy Shop (opentelemetry-demo) ==="
fetch_with_mirrors "${OUT_DIR}/opentelemetry-demo.yaml" \
  "https://cdn.jsdelivr.net/gh/open-telemetry/opentelemetry-demo@2.0.2/kubernetes/opentelemetry-demo.yaml" \
  "https://raw.githubusercontent.com/open-telemetry/opentelemetry-demo/2.0.2/kubernetes/opentelemetry-demo.yaml" \
  "https://github.com/open-telemetry/opentelemetry-demo/raw/2.0.2/kubernetes/opentelemetry-demo.yaml"

echo ""
echo "=== [W3] Writing Kubernetes Manifest: memory-data-tier.yaml ==="
cat <<'EOF' > "${OUT_DIR}/memory-data-tier.yaml"
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: opensearch-data
spec:
  serviceName: opensearch-data
  replicas: 3
  selector:
    matchLabels: { app: opensearch-data }
  template:
    metadata:
      labels: { app: opensearch-data }
    spec:
      containers:
        - name: opensearch
          image: opensearchproject/opensearch:2.17.1
          resources:
            requests: { cpu: "1000m", memory: "8192Mi" }
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: redis-cluster-shard
spec:
  serviceName: redis-cluster-shard
  replicas: 4
  selector:
    matchLabels: { app: redis-cluster-shard }
  template:
    metadata:
      labels: { app: redis-cluster-shard }
    spec:
      containers:
        - name: redis
          image: redis:7.4-alpine
          resources:
            requests: { cpu: "500m", memory: "4096Mi" }
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: kafka-broker
spec:
  serviceName: kafka-broker
  replicas: 3
  selector:
    matchLabels: { app: kafka-broker }
  template:
    metadata:
      labels: { app: kafka-broker }
    spec:
      containers:
        - name: kafka
          image: apache/kafka:3.8.0
          resources:
            requests: { cpu: "1000m", memory: "6144Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: flink-taskmanager
spec:
  replicas: 2
  selector:
    matchLabels: { app: flink-taskmanager }
  template:
    metadata:
      labels: { app: flink-taskmanager }
    spec:
      containers:
        - name: taskmanager
          image: flink:1.20
          resources:
            requests: { cpu: "1000m", memory: "8192Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: query-api-gateway
spec:
  replicas: 4
  selector:
    matchLabels: { app: query-api-gateway }
  template:
    metadata:
      labels: { app: query-api-gateway }
    spec:
      containers:
        - name: gateway
          image: nginx:1.27-alpine
          resources:
            requests: { cpu: "500m", memory: "512Mi" }
EOF
echo "  [OK] Saved ${OUT_DIR}/memory-data-tier.yaml"

echo ""
echo "=== [W4] Writing Kubernetes Manifest: high-density-pods.yaml ==="
cat <<'EOF' > "${OUT_DIR}/high-density-pods.yaml"
apiVersion: apps/v1
kind: Deployment
metadata:
  name: edge-auth-proxy
spec:
  replicas: 24
  selector:
    matchLabels: { app: edge-auth-proxy }
  template:
    metadata:
      labels: { app: edge-auth-proxy }
    spec:
      containers:
        - name: auth-proxy
          image: registry.k8s.io/pause:3.10
          resources:
            requests: { cpu: "40m", memory: "64Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: webhook-relay
spec:
  replicas: 22
  selector:
    matchLabels: { app: webhook-relay }
  template:
    metadata:
      labels: { app: webhook-relay }
    spec:
      containers:
        - name: relay
          image: registry.k8s.io/pause:3.10
          resources:
            requests: { cpu: "40m", memory: "64Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: event-consumer
spec:
  replicas: 22
  selector:
    matchLabels: { app: event-consumer }
  template:
    metadata:
      labels: { app: event-consumer }
    spec:
      containers:
        - name: consumer
          image: registry.k8s.io/pause:3.10
          resources:
            requests: { cpu: "60m", memory: "96Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: feature-flag-eval
spec:
  replicas: 18
  selector:
    matchLabels: { app: feature-flag-eval }
  template:
    metadata:
      labels: { app: feature-flag-eval }
    spec:
      containers:
        - name: flag-eval
          image: registry.k8s.io/pause:3.10
          resources:
            requests: { cpu: "40m", memory: "64Mi" }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api-router
spec:
  replicas: 14
  selector:
    matchLabels: { app: api-router }
  template:
    metadata:
      labels: { app: api-router }
    spec:
      containers:
        - name: router
          image: registry.k8s.io/pause:3.10
          resources:
            requests: { cpu: "75m", memory: "128Mi" }
EOF
echo "  [OK] Saved ${OUT_DIR}/high-density-pods.yaml"

echo ""
echo "All W1-W5 manifests ready with SHA256 checksums:"
sha256sum "${OUT_DIR}"/*.yaml