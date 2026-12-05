#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "${PROJECT_ROOT}/.venv/bin/activate" ] && source "${PROJECT_ROOT}/.venv/bin/activate"
OUT_DIR="${PROJECT_ROOT}/datasets/real_manifests"
CACHE_DIR="${PROJECT_ROOT}/datasets/trace_cache"
FORCE="${1:-}"
mkdir -p "${OUT_DIR}" "${CACHE_DIR}"

download_file() {
  local url="$1"
  local target_tmp="$2"
  local extra_args=("${@:3}")

  if curl -4 -fsSL --connect-timeout 5 --max-time 60 "${extra_args[@]}" "${url}" -o "${target_tmp}" 2>/dev/null; then
    return 0
  fi
  rm -f "${target_tmp}"

  if command -v curl.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
    local win_tmp
    win_tmp="$(wslpath -w "${target_tmp}")"
    if curl.exe -fsSL --connect-timeout 8 --max-time 60 "${extra_args[@]}" "${url}" -o "${win_tmp}"; then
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
      sed -i 's/\r$//' "${tmp_file}"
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
  "https://github.com/open-telemetry/opentelemetry-demo/raw/main/kubernetes/opentelemetry-demo.yaml"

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
echo "=== [W7] Building Google Borg 2019 Cell-A Trace Suite (borg-2019-prod.yaml) ==="
BORG_YAML="${OUT_DIR}/borg-2019-prod.yaml"
BORG_SHARD_PREFIX="${CACHE_DIR}/clusterdata_2019_a_instance_events_000000000000_prefix.json.gz"
BORG_URL="https://storage.googleapis.com/clusterdata_2019_a/instance_events-000000000000.json.gz"

if [ "${FORCE}" != "--force" ] && [ -s "${BORG_YAML}" ] && grep -q "kind: Deployment" "${BORG_YAML}"; then
  echo "  [CACHE] Using existing ${BORG_YAML} (pass --force to rebuild)"
else
  if [ "${FORCE}" = "--force" ] || [ ! -s "${BORG_SHARD_PREFIX}" ]; then
    echo "  Fetching 24 MiB prefix of public Google Borg 2019 shard: ${BORG_URL}"
    download_file "${BORG_URL}" "${BORG_SHARD_PREFIX}.tmp" -r 0-25165823
    mv "${BORG_SHARD_PREFIX}.tmp" "${BORG_SHARD_PREFIX}"
  else
    echo "  [CACHE] Using cached Borg trace prefix ${BORG_SHARD_PREFIX}"
  fi

  python3 - "${BORG_SHARD_PREFIX}" "${BORG_YAML}" <<'PY'
import collections
import hashlib
import json
import math
import pathlib
import sys
import zlib
import yaml

gz_path = pathlib.Path(sys.argv[1])
out_path = pathlib.Path(sys.argv[2])

# Reference machine envelope matching catalog_eu_west_1.json (max_vcpus=16 -> 16 vCPU / 64 GiB)
REF_VCPU_M = 16000.0
REF_MEM_MIB = 65536.0
MAX_POD_CPU_M = 15000
MAX_POD_MEM_MIB = 118000
TARGET_PODS = 600
MAX_DEPLOYMENTS = 45

decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
buf = b""
# Map collection_id -> dict(instance_index -> (cpu_m, mem_mib))
col_instances = collections.defaultdict(dict)
events_read = 0

with gz_path.open("rb") as f:
    while True:
        chunk = f.read(262144)
        if not chunk:
            break
        try:
            data = decompressor.decompress(chunk)
        except zlib.error:
            break
        buf += data
        lines = buf.split(b"\n")
        buf = lines.pop()
        for raw_line in lines:
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            # Borg 2019 InstanceEvents: type == 3 is SCHEDULE (or fallback to any event with valid resource_request)
            ev_type = rec.get("type")
            if ev_type not in (3, "3", "SCHEDULE"):
                continue
            rr = rec.get("resource_request") or {}
            c_norm = float(rr.get("cpus") or 0.0)
            m_norm = float(rr.get("memory") or 0.0)
            if c_norm <= 0.0 or m_norm <= 0.0:
                continue

            cpu_m = int(max(50, round((c_norm * REF_VCPU_M) / 25.0) * 25))
            mem_mib = int(max(64, round((m_norm * REF_MEM_MIB) / 32.0) * 32))
            if cpu_m > MAX_POD_CPU_M or mem_mib > MAX_POD_MEM_MIB:
                continue

            cid = str(rec.get("collection_id", ""))
            idx = str(rec.get("instance_index", events_read))
            if not cid:
                continue
            col_instances[cid][idx] = (cpu_m, mem_mib)
            events_read += 1

# Summarize each Borg collection by median task request & active instance count
collections_summary = []
for cid, inst_map in col_instances.items():
    if len(inst_map) < 2:
        continue
    cpus = sorted(v[0] for v in inst_map.values())
    mems = sorted(v[1] for v in inst_map.values())
    med_c = cpus[len(cpus) // 2]
    med_m = mems[len(mems) // 2]
    # Cap a single Deployment at 40 replicas so the suite stays genuinely multi-service
    reps = min(len(inst_map), 40)
    collections_summary.append((cid, reps, med_c, med_m))

# Deterministic selection across diverse sizes/ratios up to TARGET_PODS
collections_summary.sort(key=lambda x: (-x[1], -x[2], x[0]))
if not collections_summary:
    raise RuntimeError("No valid SCHEDULE records extracted from Borg 2019 shard prefix.")

selected = []
total_pods = 0
for cid, reps, cpu_m, mem_mib in collections_summary:
    if len(selected) >= MAX_DEPLOYMENTS or total_pods >= TARGET_PODS:
        break
    take = min(reps, TARGET_PODS - total_pods)
    if take < 2:
        continue
    selected.append((cid, take, cpu_m, mem_mib))
    total_pods += take

docs = []
for i, (cid, reps, cpu_m, mem_mib) in enumerate(selected, start=1):
    short_hash = hashlib.sha1(cid.encode("utf-8")).hexdigest()[:8]
    dep_name = f"borg-col-{i:02d}-{short_hash}"
    docs.append(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": dep_name,
                "annotations": {
                    "kubeopt.io/source": "google-clusterdata-2019-cell-a",
                    "kubeopt.io/borg-collection-id": cid,
                    "kubeopt.io/borg-ref-envelope": "16vcpu-64gib",
                },
            },
            "spec": {
                "replicas": int(reps),
                "selector": {"matchLabels": {"app": dep_name}},
                "template": {
                    "metadata": {"labels": {"app": dep_name}},
                    "spec": {
                        "containers": [
                            {
                                "name": "task",
                                "image": "registry.k8s.io/pause:3.10",
                                "resources": {
                                    "requests": {
                                        "cpu": f"{cpu_m}m",
                                        "memory": f"{mem_mib}Mi",
                                    }
                                },
                            }
                        ]
                    },
                },
            },
        }
    )

header = (
    "# Provenance: Google Borg ClusterData 2019 Cell A (instance_events-000000000000.json.gz)\n"
    f"# Extracted {events_read} SCHEDULE events -> {len(docs)} Deployments, {total_pods} pods "
    "(ref envelope: 16 vCPU / 64 GiB, quantized to 25m / 32Mi)\n"
)
out_path.write_text(header + yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")
tot_c = sum(r * c for _, r, c, _ in selected) / 1000.0
tot_m = sum(r * m for _, r, _, m in selected) / 1024.0
print(f"  [OK] Saved {out_path} ({len(docs)} Deployments, {total_pods} pods | {tot_c:.2f}c / {tot_m:.2f}GiB)")
PY
fi

echo ""
echo "=== [W8] Building CNCF Production Cluster Suite (cncf-prod-cluster.yaml) ==="
CNCF_YAML="${OUT_DIR}/cncf-prod-cluster.yaml"
ARGOCD_HA_YAML="${CACHE_DIR}/argocd-ha-v3.6.4.yaml"
KUBEPROM_BUNDLE="${CACHE_DIR}/kube-prometheus-obs.yaml"

if [ "${FORCE}" != "--force" ] && [ -s "${CNCF_YAML}" ] && grep -q "kind: Deployment" "${CNCF_YAML}"; then
  echo "  [CACHE] Using existing ${CNCF_YAML} (pass --force to rebuild)"
else
  echo "  Fetching CNCF Argo CD HA (v3.6.4) via jsDelivr..."
  fetch_with_mirrors "${ARGOCD_HA_YAML}" \
    "https://cdn.jsdelivr.net/gh/argoproj/argo-cd@v3.6.4/manifests/ha/install.yaml" \
    "https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.4/manifests/ha/install.yaml"

  if [ "${FORCE}" = "--force" ] || [ ! -s "${KUBEPROM_BUNDLE}" ]; then
    echo "  Fetching CNCF kube-prometheus observability manifests via jsDelivr..."
    : > "${KUBEPROM_BUNDLE}.tmp"
    for f in prometheus-prometheus.yaml alertmanager-alertmanager.yaml grafana-deployment.yaml; do
      tmp_part="${CACHE_DIR}/${f}.tmp"
      ok=false
      for url in \
        "https://cdn.jsdelivr.net/gh/prometheus-operator/kube-prometheus@main/manifests/${f}" \
        "https://raw.githubusercontent.com/prometheus-operator/kube-prometheus/main/manifests/${f}"; do
        echo "  Trying: ${url}"
        if download_file "${url}" "${tmp_part}" && [ -s "${tmp_part}" ]; then
          sed -i 's/\r$//' "${tmp_part}"
          printf '\n---\n' >> "${KUBEPROM_BUNDLE}.tmp"
          cat "${tmp_part}" >> "${KUBEPROM_BUNDLE}.tmp"
          rm -f "${tmp_part}"
          ok=true
          break
        fi
        rm -f "${tmp_part}"
      done
      if [ "${ok}" != "true" ]; then
        rm -f "${KUBEPROM_BUNDLE}.tmp"
        echo "  [ERROR] Failed to fetch kube-prometheus/${f}" >&2
        exit 1
      fi
    done
    mv "${KUBEPROM_BUNDLE}.tmp" "${KUBEPROM_BUNDLE}"
    echo "  [OK] Saved ${KUBEPROM_BUNDLE}"
  else
    echo "  [CACHE] Using existing ${KUBEPROM_BUNDLE}"
  fi

  python3 - "${ARGOCD_HA_YAML}" "${KUBEPROM_BUNDLE}" "${OUT_DIR}/opentelemetry-demo.yaml" "${OUT_DIR}/online-boutique.yaml" "${CNCF_YAML}" <<'PY'
import pathlib
import re
import sys
import yaml

argocd_path = pathlib.Path(sys.argv[1])
kubeprom_path = pathlib.Path(sys.argv[2])
otel_path = pathlib.Path(sys.argv[3])
boutique_path = pathlib.Path(sys.argv[4])
out_path = pathlib.Path(sys.argv[5])

STATEFUL_HINTS = (
    "kafka", "opensearch", "postgres", "redis", "valkey", "mongo",
    "prometheus", "alertmanager", "jaeger", "application-controller",
)
# Uniform scaling across all external CNCF stacks (no per-app hand-tuning)
UNIFORM_STATELESS_MULT = 10
UNIFORM_STATEFUL_MULT = 2


def parse_cpu_m(val) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if s.endswith("m"):
        return int(round(float(s[:-1])))
    return int(round(float(s) * 1000.0))


def parse_mem_mib(val) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    units = {
        "Ki": 1.0 / 1024.0,
        "Mi": 1.0,
        "Gi": 1024.0,
        "Ti": 1024.0 * 1024.0,
        "K": 1000.0 / (1024.0 * 1024.0),
        "M": 1000.0 * 1000.0 / (1024.0 * 1024.0),
        "G": 1000.0 ** 3 / (1024.0 * 1024.0),
    }
    for u, mult in units.items():
        if s.endswith(u):
            return int(round(float(s[: -len(u)]) * mult))
    return max(1, int(round(float(s) / (1024.0 * 1024.0))))


def sanitize_name(prefix: str, raw: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", f"{prefix}-{raw}".lower()).strip("-")
    return s[:52].rstrip("-")


def extract_workloads(path: pathlib.Path, prefix: str, scale: bool = True):
    extracted = []
    for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind")
        meta = doc.get("metadata") or {}
        raw_name = str(meta.get("name") or "")
        spec = doc.get("spec") or {}

        # Materialize Prometheus / Alertmanager operator CRs as StatefulSets for KWOK scheduling
        if kind in ("Prometheus", "Alertmanager"):
            reps = max(1, int(spec.get("replicas") or 2))
            req = (spec.get("resources") or {}).get("requests") or {}
            default_c = 1000 if kind == "Prometheus" else 200
            default_m = 4096 if kind == "Prometheus" else 512
            cpu_m = max(100, parse_cpu_m(req.get("cpu")) or default_c)
            mem_mi = max(128, parse_mem_mib(req.get("memory")) or default_m)
            mult = UNIFORM_STATEFUL_MULT if scale else 1
            extracted.append((sanitize_name(prefix, f"{kind.lower()}-{raw_name}"), "StatefulSet", reps * mult, cpu_m, mem_mi))
            continue

        if kind not in ("Deployment", "StatefulSet"):
            continue
        if "loadgenerator" in raw_name.lower() or "load-generator" in raw_name.lower():
            continue

        base_reps = max(1, int(spec.get("replicas") or 1))
        pod_spec = ((spec.get("template") or {}).get("spec")) or {}
        containers = pod_spec.get("containers") or []
        cpu_m = 0
        mem_mi = 0
        for c in containers:
            res = c.get("resources") or {}
            req = res.get("requests") or res.get("limits") or {}
            cpu_m += parse_cpu_m(req.get("cpu"))
            mem_mi += parse_mem_mib(req.get("memory"))

        cpu_m = max(100, cpu_m or 150)
        mem_mi = max(128, mem_mi or 256)
        if cpu_m > 15000 or mem_mi > 118000:
            continue

        is_stateful = kind == "StatefulSet" or any(h in raw_name.lower() for h in STATEFUL_HINTS)
        if scale:
            reps = base_reps * (UNIFORM_STATEFUL_MULT if is_stateful else UNIFORM_STATELESS_MULT)
        else:
            reps = base_reps
        extracted.append((sanitize_name(prefix, raw_name), kind, reps, cpu_m, mem_mi))
    return extracted


items = []
items.extend(extract_workloads(argocd_path, "argocd", scale=False))
items.extend(extract_workloads(kubeprom_path, "obs", scale=True))
items.extend(extract_workloads(otel_path, "otel", scale=True))
items.extend(extract_workloads(boutique_path, "shop", scale=True))

seen = set()
docs = []
total_pods = 0
tot_c = 0
tot_m = 0
for name, kind, reps, cpu_m, mem_mi in items:
    final_name = name
    n = 2
    while final_name in seen:
        final_name = f"{name[:48]}-{n}"
        n += 1
    seen.add(final_name)
    total_pods += reps
    tot_c += reps * cpu_m
    tot_m += reps * mem_mi
    doc = {
        "apiVersion": "apps/v1",
        "kind": kind,
        "metadata": {"name": final_name},
        "spec": {
            "replicas": int(reps),
            "selector": {"matchLabels": {"app": final_name}},
            "template": {
                "metadata": {"labels": {"app": final_name}},
                "spec": {
                    "containers": [
                        {
                            "name": "app",
                            "image": "registry.k8s.io/pause:3.10",
                            "resources": {
                                "requests": {
                                    "cpu": f"{cpu_m}m",
                                    "memory": f"{mem_mi}Mi",
                                }
                            },
                        }
                    ]
                },
            },
        },
    }
    if kind == "StatefulSet":
        doc["spec"]["serviceName"] = final_name
    docs.append(doc)

header = (
    "# Provenance: CNCF Production Cluster = argoproj/argo-cd@v3.6.4 (HA) + "
    "prometheus-operator/kube-prometheus (Prometheus/Alertmanager/Grafana) + "
    "opentelemetry-demo@2.0.2 + microservices-demo (uniform 10x stateless / 2x stateful)\n"
    f"# Total: {len(docs)} workloads, {total_pods} pods | {tot_c/1000.0:.2f}c / {tot_m/1024.0:.2f}GiB\n"
)
out_path.write_text(header + yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")
print(f"  [OK] Saved {out_path} ({len(docs)} workloads, {total_pods} pods | {tot_c/1000.0:.2f}c / {tot_m/1024.0:.2f}GiB)")
PY
fi

echo ""
echo "All manifests ready with SHA256 checksums:"
sha256sum "${OUT_DIR}"/*.yaml