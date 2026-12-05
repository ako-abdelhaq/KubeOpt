"""
Real-World Kubernetes Workload Parser & W1-W5 Production Benchmark Suite.
Dynamically parses Kubernetes Deployment/StatefulSet YAML resource requests
for ALL workloads W1-W5 with SHA256 provenance and optional --strict-manifests mode.
"""

from dataclasses import dataclass
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

from kubeopt.models import Instance, InstanceType, Reservation, Scenario, Workload


def parse_k8s_cpu_millicores(raw: Any) -> int:
    s = str(raw).strip()
    if s.endswith("m"):
        return int(round(float(s[:-1])))
    return int(round(float(s) * 1000.0))


def parse_k8s_memory_mib(raw: Any) -> int:
    s = str(raw).strip()
    multipliers = {
        "Ki": 1.0 / 1024.0,
        "Mi": 1.0,
        "Gi": 1024.0,
        "Ti": 1024.0 * 1024.0,
        "K": 1000.0 / (1024.0 * 1024.0),
        "M": 1_000_000.0 / (1024.0 * 1024.0),
        "G": 1_000_000_000.0 / (1024.0 * 1024.0),
    }
    for suffix, mult in multipliers.items():
        if s.endswith(suffix):
            return max(1, int(round(float(s[: -len(suffix)]) * mult)))
    return max(1, int(round(float(s) / (1024.0 * 1024.0))))


def parse_k8s_manifest_workloads(
    manifest_path: Path,
    exclude_names: Tuple[str, ...] = ("loadgenerator", "load-generator", "imageprovider", "grafana", "prometheus"),
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Parses real Kubernetes Deployment/StatefulSet YAML manifests and extracts
    summed per-pod container requests (falling back to limits when requests are
    omitted, matching Kubernetes LimitRanger/kube-scheduler semantics).
    Returns (list of service dicts, sha256_prefix).
    """
    raw_bytes = manifest_path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()[:16]
    services: List[Dict[str, Any]] = []
    seen_names = set()

    for doc in yaml.safe_load_all(raw_bytes.decode("utf-8")):
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") not in ("Deployment", "StatefulSet"):
            continue
        name = str(doc.get("metadata", {}).get("name", "")).strip()
        if not name or name in seen_names or any(ex in name.lower() for ex in exclude_names):
            continue

        containers = (
            doc.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers", [])
        )
        pod_cpu_m = 0
        pod_mem_mib = 0
        for c in containers:
            res = c.get("resources") or {}
            req = res.get("requests") or {}
            lim = res.get("limits") or {}
            cpu_val = req.get("cpu") or lim.get("cpu") or "100m"
            mem_val = req.get("memory") or lim.get("memory") or "128Mi"
            pod_cpu_m += parse_k8s_cpu_millicores(cpu_val)
            pod_mem_mib += parse_k8s_memory_mib(mem_val)

        if pod_cpu_m > 0 and pod_mem_mib > 0:
            seen_names.add(name)
            services.append({"name": name, "cpu_m": pod_cpu_m, "mem_mib": pod_mem_mib})

    return services, sha256_hex


def _load_manifest_or_fallback(
    manifests_dir: Optional[Path],
    filename: str,
    min_services: int,
    fallback_services: List[Dict[str, Any]],
    fallback_provenance: str,
    strict_manifests: bool,
    exclude_names: Tuple[str, ...] = ("loadgenerator", "load-generator"),
) -> Tuple[List[Dict[str, Any]], str]:
    manifest_path = (manifests_dir / filename) if manifests_dir else None
    if manifest_path and manifest_path.is_file():
        parsed, sha = parse_k8s_manifest_workloads(manifest_path, exclude_names=exclude_names)
        if len(parsed) >= min_services:
            return parsed, f"Parsed live YAML: {manifest_path.name} ({len(parsed)} services, sha256:{sha})"
        if strict_manifests:
            raise ValueError(
                f"--strict-manifests failed: {manifest_path} yielded only {len(parsed)} services (expected >= {min_services})"
            )
    elif strict_manifests:
        raise FileNotFoundError(
            f"--strict-manifests failed: required manifest not found at {manifest_path}. "
            "Run ./scripts/fetch-real-manifests.sh first."
        )
    return fallback_services, f"Pinned fallback: {fallback_provenance}"


def _scale_boutique(services: List[Dict[str, Any]], flash_sale: bool = False) -> Dict[str, Dict[str, int]]:
    rep: Dict[str, Dict[str, int]] = {"steady": {}, "variable": {}, "burst": {}}
    for s in services:
        n = s["name"].lower()
        if flash_sale:
            if "frontend" in n:
                st, va, bu = 8, 12, 32
            elif "redis" in n:
                st, va, bu = 2, 2, 4
            elif any(k in n for k in ("cart", "catalog", "recommend", "adservice")):
                st, va, bu = 5, 8, 22
            else:
                st, va, bu = 3, 5, 14
        else:
            if "frontend" in n:
                st, va, bu = 4, 6, 10
            elif "redis" in n:
                st, va, bu = 1, 1, 1
            elif "email" in n:
                st, va, bu = 1, 2, 2
            elif "checkout" in n:
                st, va, bu = 2, 3, 5
            elif any(k in n for k in ("cart", "catalog", "recommend", "adservice")):
                st, va, bu = 3, 5, 8
            else:
                st, va, bu = 2, 3, 4
        rep["steady"][s["name"]] = st
        rep["variable"][s["name"]] = va
        rep["burst"][s["name"]] = bu
    return rep


def _scale_otel(services: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    rep: Dict[str, Dict[str, int]] = {"steady": {}, "variable": {}, "burst": {}}
    for s in services:
        n = s["name"].lower()
        if any(k in n for k in ("frontend", "otelcol", "collector", "proxy")):
            st, va, bu = 3, 5, 8
        elif any(k in n for k in ("opensearch", "kafka", "jaeger", "valkey", "redis", "postgres")):
            st, va, bu = 2, 3, 4
        elif any(k in n for k in ("ad", "cart", "checkout", "recommend", "catalog", "fraud")):
            st, va, bu = 2, 3, 5
        else:
            st, va, bu = 1, 2, 2
        rep["steady"][s["name"]] = st
        rep["variable"][s["name"]] = va
        rep["burst"][s["name"]] = bu
    return rep


def _scale_memory_data_tier(services: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    rep: Dict[str, Dict[str, int]] = {"steady": {}, "variable": {}, "burst": {}}
    for s in services:
        n = s["name"].lower()
        if "opensearch" in n:
            st, va, bu = 3, 4, 5
        elif "redis" in n:
            st, va, bu = 4, 6, 8
        elif "kafka" in n:
            st, va, bu = 3, 3, 4
        elif "flink" in n:
            st, va, bu = 2, 3, 5
        else:
            st, va, bu = 4, 6, 10
        rep["steady"][s["name"]] = st
        rep["variable"][s["name"]] = va
        rep["burst"][s["name"]] = bu
    return rep


def _scale_high_density(services: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    rep: Dict[str, Dict[str, int]] = {"steady": {}, "variable": {}, "burst": {}}
    for s in services:
        n = s["name"].lower()
        if "auth" in n:
            st, va, bu = 24, 36, 48
        elif "webhook" in n or "consumer" in n:
            st, va, bu = 22, 32, 44
        elif "flag" in n:
            st, va, bu = 18, 28, 36
        else:
            st, va, bu = 14, 22, 28
        rep["steady"][s["name"]] = st
        rep["variable"][s["name"]] = va
        rep["burst"][s["name"]] = bu
    return rep


@dataclass
class WorkloadSuiteSpec:
    suite_id: str
    title: str
    real_world_situation: str
    provenance: str
    services: List[Dict[str, Any]]
    scenario_replicas: Dict[str, Dict[str, int]]
    scenario_epsilons: Dict[str, float]


def get_real_workload_suites(
    manifests_dir: Optional[Path] = None,
    strict_manifests: bool = False,
) -> List[WorkloadSuiteSpec]:
    """
    Loads ALL workloads W1-W5 (including W5a & W5b) by parsing real Kubernetes YAML manifests
    from `manifests_dir`. When `strict_manifests=True`, raises immediately if any YAML is missing.
    """
    w1_fallback = [
        {"name": "frontend", "cpu_m": 100, "mem_mib": 64},
        {"name": "cartservice", "cpu_m": 200, "mem_mib": 64},
        {"name": "productcatalogservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "currencyservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "paymentservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "shippingservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "emailservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "checkoutservice", "cpu_m": 100, "mem_mib": 64},
        {"name": "recommendationservice", "cpu_m": 100, "mem_mib": 220},
        {"name": "adservice", "cpu_m": 200, "mem_mib": 180},
        {"name": "redis-cart", "cpu_m": 70, "mem_mib": 200},
    ]
    w2_fallback = [
        {"name": "frontend-proxy", "cpu_m": 200, "mem_mib": 128},
        {"name": "frontend", "cpu_m": 250, "mem_mib": 512},
        {"name": "ad", "cpu_m": 300, "mem_mib": 512},
        {"name": "cart", "cpu_m": 200, "mem_mib": 256},
        {"name": "checkout", "cpu_m": 200, "mem_mib": 128},
        {"name": "currency", "cpu_m": 100, "mem_mib": 64},
        {"name": "email", "cpu_m": 100, "mem_mib": 128},
        {"name": "fraud-detection", "cpu_m": 300, "mem_mib": 512},
        {"name": "payment", "cpu_m": 150, "mem_mib": 160},
        {"name": "product-catalog", "cpu_m": 150, "mem_mib": 128},
        {"name": "quote", "cpu_m": 150, "mem_mib": 128},
        {"name": "recommendation", "cpu_m": 300, "mem_mib": 768},
        {"name": "shipping", "cpu_m": 100, "mem_mib": 128},
        {"name": "accounting", "cpu_m": 150, "mem_mib": 256},
        {"name": "kafka", "cpu_m": 500, "mem_mib": 2048},
        {"name": "opensearch", "cpu_m": 500, "mem_mib": 4096},
        {"name": "jaeger-collector", "cpu_m": 400, "mem_mib": 2048},
        {"name": "otel-collector", "cpu_m": 300, "mem_mib": 1024},
    ]
    w3_fallback = [
        {"name": "opensearch-data", "cpu_m": 1000, "mem_mib": 8192},
        {"name": "redis-cluster-shard", "cpu_m": 500, "mem_mib": 4096},
        {"name": "kafka-broker", "cpu_m": 1000, "mem_mib": 6144},
        {"name": "flink-taskmanager", "cpu_m": 1000, "mem_mib": 8192},
        {"name": "query-api-gateway", "cpu_m": 500, "mem_mib": 512},
    ]
    w4_fallback = [
        {"name": "edge-auth-proxy", "cpu_m": 40, "mem_mib": 64},
        {"name": "webhook-relay", "cpu_m": 40, "mem_mib": 64},
        {"name": "event-consumer", "cpu_m": 60, "mem_mib": 96},
        {"name": "feature-flag-eval", "cpu_m": 40, "mem_mib": 64},
        {"name": "api-router", "cpu_m": 75, "mem_mib": 128},
    ]

    w1_services, w1_prov = _load_manifest_or_fallback(
        manifests_dir, "online-boutique.yaml", 10, w1_fallback,
        "GoogleCloudPlatform/microservices-demo", strict_manifests,
        exclude_names=("loadgenerator", "load-generator"),
    )
    w2_services, w2_prov = _load_manifest_or_fallback(
        manifests_dir, "opentelemetry-demo.yaml", 12, w2_fallback,
        "CNCF open-telemetry/opentelemetry-demo@2.0.2", strict_manifests,
        exclude_names=("loadgenerator", "load-generator", "grafana", "prometheus"),
    )
    w3_services, w3_prov = _load_manifest_or_fallback(
        manifests_dir, "memory-data-tier.yaml", 5, w3_fallback,
        "memory-data-tier.yaml", strict_manifests,
    )
    w4_services, w4_prov = _load_manifest_or_fallback(
        manifests_dir, "high-density-pods.yaml", 5, w4_fallback,
        "high-density-pods.yaml", strict_manifests,
    )

    w5_reps = _scale_boutique(w1_services, flash_sale=True)

    return [
        WorkloadSuiteSpec(
            suite_id="W1_online_boutique",
            title="Google Cloud Online Boutique (E-Commerce)",
            real_world_situation="Compute-leaning stateless microservices scaling across steady/promo/flash-sale HPA tiers",
            provenance=w1_prov,
            services=w1_services,
            scenario_replicas=_scale_boutique(w1_services, flash_sale=False),
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.20},
        ),
        WorkloadSuiteSpec(
            suite_id="W2_otel_astronomy",
            title="CNCF OpenTelemetry Astronomy Shop (Polyglot + Search)",
            real_world_situation="Heterogeneous polyglot services (Go/Rust/JVM/.NET/Python) co-scheduled with OpenSearch, Kafka & Jaeger",
            provenance=w2_prov,
            services=w2_services,
            scenario_replicas=_scale_otel(w2_services),
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.20},
        ),
        WorkloadSuiteSpec(
            suite_id="W3_memory_data_tier",
            title="Memory-Heavy Data, Caching & Stream Analytics",
            real_world_situation="High RAM/CPU ratio (~6.1 GiB/vCPU) OpenSearch/Redis/Flink/Kafka data nodes paired with CPU-bound query APIs",
            provenance=w3_prov,
            services=w3_services,
            scenario_replicas=_scale_memory_data_tier(w3_services),
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.15},
        ),
        WorkloadSuiteSpec(
            suite_id="W4_high_density_pods",
            title="High-Density Stateless Microservices (Pod-Count Stress)",
            real_world_situation="100->200 lightweight Go/Rust edge pods exposing EKS ENI IP exhaustion (Standard IP vs Prefix Delegation)",
            provenance=w4_prov,
            services=w4_services,
            scenario_replicas=_scale_high_density(w4_services),
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
        ),
        WorkloadSuiteSpec(
            suite_id="W5a_flash_sale_static_only",
            title="Flash-Sale 4x Traffic Spike (Pure Static Sizing, eps=0.0)",
            real_world_situation="24/7 static fleet sized for rare 4x Black-Friday burst with zero dynamic overflow",
            provenance=f"{w1_prov} [4x Flash-Sale Static-Only]",
            services=w1_services,
            scenario_replicas=w5_reps,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
        ),
        WorkloadSuiteSpec(
            suite_id="W5b_flash_sale_hybrid_overflow",
            title="Flash-Sale 4x Traffic Spike (Hybrid Static + Dynamic Overflow, eps=0.35)",
            real_world_situation="Static fleet sized for steady/variable load while routing short 35% flash-sale burst to Karpenter dynamic-overflow",
            provenance=f"{w1_prov} [4x Flash-Sale Hybrid Overflow]",
            services=w1_services,
            scenario_replicas=w5_reps,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.35},
        ),
    ]


def catalog_to_all_ws_b_types(
    catalog_doc: Dict[str, Any],
    cni_mode: str = "prefix_delegation",
) -> Tuple[List[InstanceType], Tuple[float, float, float]]:
    if cni_mode not in ("prefix_delegation", "standard_secondary_ip"):
        raise ValueError(f"Unsupported cni_mode: {cni_mode}")

    ws_types: List[InstanceType] = []
    ds_cpu_vcpu, ds_ram_gib = 0.0, 0.0

    for item in catalog_doc.get("instances", []):
        hw = item["hardware_capacity"]
        k8s = item["kubernetes_capacity"]
        alloc = k8s["node_allocatable"]
        ds = k8s["daemonset_overhead"]
        pod_cap = k8s["pod_capacity"]

        max_pods = int(
            pod_cap["max_pods_prefix_delegation"]
            if cni_mode == "prefix_delegation"
            else pod_cap["max_pods_standard_secondary_ip"]
        )
        cpu_res_vcpu = max(0.0, (int(hw["cpu_millicores"]) - int(alloc["cpu_millicores"])) / 1000.0)
        ram_res_gib = max(0.0, (int(hw["memory_mib"]) - int(alloc["memory_mib"])) / 1024.0)

        ds_cpu_vcpu = int(ds["cpu_millicores"]) / 1000.0
        ds_ram_gib = int(ds["memory_mib"]) / 1024.0

        ws_types.append(
            InstanceType(
                name=item["instance_type"],
                price=float(item["pricing"]["on_demand_hourly_usd"]),
                vcpu=float(hw["vcpu_count"]),
                ram_gib=int(hw["memory_mib"]) / 1024.0,
                bw_mbps=0.0,
                reservation=Reservation(cpu_fixed=cpu_res_vcpu, ram_fixed=ram_res_gib),
                arch=item.get("architecture", "x86_64"),
                family=item.get("instance_family", ""),
                max_pods=max_pods,
                max_count=None,
                labels=frozenset({"kubeopt.io/workload-tier=application"}),
                taints=frozenset({"kubeopt.io/workload-tier=application:NoSchedule"}),
            )
        )

    return ws_types, (ds_cpu_vcpu, ds_ram_gib, 0.0)


def build_suite_instance(
    suite: WorkloadSuiteSpec,
    catalog_doc: Dict[str, Any],
    cni_mode: str = "prefix_delegation",
) -> Instance:
    ws_types, ds_overhead = catalog_to_all_ws_b_types(catalog_doc, cni_mode=cni_mode)
    selector = frozenset({"kubeopt.io/workload-tier=application"})
    tolerations = frozenset({"kubeopt.io/workload-tier=application:NoSchedule"})

    workloads: List[Workload] = []
    svc_indices: Dict[str, List[int]] = {}
    for svc in suite.services:
        max_r = max(rep_map[svc["name"]] for rep_map in suite.scenario_replicas.values())
        idxs = []
        for r in range(max_r):
            idxs.append(len(workloads))
            workloads.append(
                Workload(
                    name=f"{svc['name']}-{r}",
                    cpu=svc["cpu_m"] / 1000.0,
                    ram_gib=svc["mem_mib"] / 1024.0,
                    arch="x86_64",
                    node_selector=selector,
                    tolerations=tolerations,
                )
            )
        svc_indices[svc["name"]] = idxs

    scenarios = []
    for s_name, rep_map in suite.scenario_replicas.items():
        members: List[int] = []
        for svc in suite.services:
            members.extend(svc_indices[svc["name"]][: rep_map[svc["name"]]])
        scenarios.append(
            Scenario.from_base_requests(
                s_name, workloads, members, epsilon=suite.scenario_epsilons[s_name]
            )
        )

    return Instance(
        types=tuple(ws_types),
        workloads=tuple(workloads),
        scenarios=tuple(scenarios),
        daemonset_overhead=ds_overhead,
        bandwidth_active=False,
        n_max_total=None,
        name=f"{suite.suite_id}_{cni_mode}",
        provenance=suite.provenance,
    )