"""
Real-World Kubernetes Workload Parser & W1-W5 Production Benchmark Suite.
Parses authentic Kubernetes Deployment/StatefulSet YAML resource requests
and builds Workstream B Instance objects over all eligible AWS EC2 types.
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
    exclude_names: Tuple[str, ...] = ("loadgenerator", "load-generator"),
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Parses real Kubernetes Deployment/StatefulSet YAML manifests and extracts
    summed per-pod container requests (falling back to limits if requests omitted,
    matching Kubernetes LimitRanger/kube-scheduler semantics).
    Returns (list of service dicts, sha256_hex).
    """
    raw_bytes = manifest_path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()[:16]
    services: List[Dict[str, Any]] = []

    for doc in yaml.safe_load_all(raw_bytes.decode("utf-8")):
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") not in ("Deployment", "StatefulSet"):
            continue
        name = doc.get("metadata", {}).get("name", "")
        if not name or any(ex in name.lower() for ex in exclude_names):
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
            res = c.get("resources", {})
            req = res.get("requests", {})
            lim = res.get("limits", {})
            cpu_val = req.get("cpu") or lim.get("cpu") or "100m"
            mem_val = req.get("memory") or lim.get("memory") or "128Mi"
            pod_cpu_m += parse_k8s_cpu_millicores(cpu_val)
            pod_mem_mib += parse_k8s_memory_mib(mem_val)

        if pod_cpu_m > 0 and pod_mem_mib > 0:
            services.append({"name": name, "cpu_m": pod_cpu_m, "mem_mib": pod_mem_mib})

    return services, sha256_hex


@dataclass
class WorkloadSuiteSpec:
    suite_id: str
    title: str
    real_world_situation: str
    provenance: str
    services: List[Dict[str, Any]]
    scenario_replicas: Dict[str, Dict[str, int]]
    scenario_epsilons: Dict[str, float]


def get_real_workload_suites(manifests_dir: Optional[Path] = None) -> List[WorkloadSuiteSpec]:
    """
    Returns W1-W5 (including W5a vs W5b) representing genuine production
    Kubernetes workloads and operational scaling situations.
    """
    # --- W1: Google Cloud Online Boutique (parse live manifest if fetched) ---
    w1_manifest = manifests_dir / "online-boutique.yaml" if manifests_dir else None
    w1_provenance = "GoogleCloudPlatform/microservices-demo (release/kubernetes-manifests.yaml)"
    w1_services: List[Dict[str, Any]] = [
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
    if w1_manifest and w1_manifest.is_file():
        parsed_svcs, sha = parse_k8s_manifest_workloads(w1_manifest)
        if len(parsed_svcs) >= 10:
            w1_services = parsed_svcs
            w1_provenance = f"Parsed live YAML: {w1_manifest.name} (sha256:{sha})"

    w1_mults = {
        "steady": {
            s["name"]: (
                4 if s["name"] == "frontend"
                else 3 if s["name"] in ("cartservice", "productcatalogservice", "recommendationservice", "adservice")
                else 1 if s["name"] in ("emailservice", "redis-cart")
                else 2
            )
            for s in w1_services
        },
        "variable": {
            s["name"]: (
                6 if s["name"] == "frontend"
                else 5 if s["name"] in ("cartservice", "productcatalogservice", "recommendationservice", "adservice")
                else 1 if s["name"] == "redis-cart"
                else 2 if s["name"] == "emailservice"
                else 3
            )
            for s in w1_services
        },
        "burst": {
            s["name"]: (
                10 if s["name"] == "frontend"
                else 8 if s["name"] in ("cartservice", "productcatalogservice", "recommendationservice", "adservice")
                else 5 if s["name"] == "checkoutservice"
                else 1 if s["name"] == "redis-cart"
                else 2 if s["name"] == "emailservice"
                else 4
            )
            for s in w1_services
        },
    }

    # --- W2: CNCF OpenTelemetry Astronomy Shop (Polyglot + Observability/Search) ---
    w2_provenance = "CNCF open-telemetry/opentelemetry-demo (polyglot Go/Rust/Java/.NET/Python + Kafka/OpenSearch/Jaeger)"
    w2_services = [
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
    w2_mults = {
        "steady": {
            s["name"]: (
                3 if s["name"] in ("frontend-proxy", "frontend", "otel-collector", "opensearch")
                else 2 if s["name"] in ("ad", "cart", "checkout", "recommendation", "product-catalog", "kafka", "jaeger-collector")
                else 1
            )
            for s in w2_services
        },
        "variable": {
            s["name"]: (
                5 if s["name"] in ("frontend-proxy", "frontend", "otel-collector")
                else 3 if s["name"] in ("ad", "cart", "checkout", "recommendation", "product-catalog", "fraud-detection", "opensearch", "kafka", "jaeger-collector")
                else 2 if s["name"] in ("payment", "currency", "shipping")
                else 1
            )
            for s in w2_services
        },
        "burst": {
            s["name"]: (
                8 if s["name"] in ("frontend-proxy", "frontend", "otel-collector")
                else 5 if s["name"] in ("ad", "cart", "checkout", "recommendation", "product-catalog", "fraud-detection")
                else 4 if s["name"] in ("opensearch", "kafka", "jaeger-collector")
                else 2
            )
            for s in w2_services
        },
    }

    # --- W3: Production Memory-Heavy Data, Caching & Stream Processing Tier ---
    w3_services = [
        {"name": "opensearch-data", "cpu_m": 1000, "mem_mib": 8192},
        {"name": "redis-cluster-shard", "cpu_m": 500, "mem_mib": 4096},
        {"name": "kafka-broker", "cpu_m": 1000, "mem_mib": 6144},
        {"name": "flink-taskmanager", "cpu_m": 1000, "mem_mib": 8192},
        {"name": "query-api-gateway", "cpu_m": 500, "mem_mib": 512},
    ]
    w3_mults = {
        "steady": {"opensearch-data": 3, "redis-cluster-shard": 4, "kafka-broker": 3, "flink-taskmanager": 2, "query-api-gateway": 4},
        "variable": {"opensearch-data": 4, "redis-cluster-shard": 6, "kafka-broker": 3, "flink-taskmanager": 3, "query-api-gateway": 6},
        "burst": {"opensearch-data": 5, "redis-cluster-shard": 8, "kafka-broker": 4, "flink-taskmanager": 5, "query-api-gateway": 10},
    }

    # --- W4: High-Density Stateless Microservices (100 -> 150 -> 200 tiny pods) ---
    w4_services = [
        {"name": "edge-auth-proxy", "cpu_m": 40, "mem_mib": 64},
        {"name": "webhook-relay", "cpu_m": 40, "mem_mib": 64},
        {"name": "event-consumer", "cpu_m": 60, "mem_mib": 96},
        {"name": "feature-flag-eval", "cpu_m": 40, "mem_mib": 64},
        {"name": "api-router", "cpu_m": 75, "mem_mib": 128},
    ]
    w4_mults = {
        "steady": {"edge-auth-proxy": 24, "webhook-relay": 22, "event-consumer": 22, "feature-flag-eval": 18, "api-router": 14},
        "variable": {"edge-auth-proxy": 36, "webhook-relay": 32, "event-consumer": 32, "feature-flag-eval": 28, "api-router": 22},
        "burst": {"edge-auth-proxy": 48, "webhook-relay": 44, "event-consumer": 44, "feature-flag-eval": 36, "api-router": 28},
    }

    # --- W5: Severe 4x Flash-Sale Burst (Pure Static vs Static + Karpenter Overflow) ---
    w5_services = [
        {"name": "frontend", "cpu_m": 200, "mem_mib": 128},
        {"name": "cartservice", "cpu_m": 250, "mem_mib": 128},
        {"name": "productcatalogservice", "cpu_m": 150, "mem_mib": 128},
        {"name": "checkoutservice", "cpu_m": 200, "mem_mib": 128},
        {"name": "recommendationservice", "cpu_m": 200, "mem_mib": 384},
        {"name": "adservice", "cpu_m": 300, "mem_mib": 256},
        {"name": "redis-cart", "cpu_m": 200, "mem_mib": 512},
    ]
    w5_mults = {
        "steady": {"frontend": 6, "cartservice": 4, "productcatalogservice": 4, "checkoutservice": 3, "recommendationservice": 4, "adservice": 3, "redis-cart": 2},
        "variable": {"frontend": 10, "cartservice": 7, "productcatalogservice": 7, "checkoutservice": 5, "recommendationservice": 6, "adservice": 5, "redis-cart": 2},
        "burst": {"frontend": 24, "cartservice": 18, "productcatalogservice": 16, "checkoutservice": 12, "recommendationservice": 14, "adservice": 12, "redis-cart": 3},
    }

    return [
        WorkloadSuiteSpec(
            suite_id="W1_online_boutique",
            title="Google Cloud Online Boutique (E-Commerce)",
            real_world_situation="Compute-leaning stateless microservices scaling across steady/promo/flash-sale HPA tiers",
            provenance=w1_provenance,
            services=w1_services,
            scenario_replicas=w1_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.20},
        ),
        WorkloadSuiteSpec(
            suite_id="W2_otel_astronomy",
            title="CNCF OpenTelemetry Astronomy Shop (Polyglot + Search)",
            real_world_situation="Heterogeneous polyglot services (Go/Rust/JVM/.NET/Python) co-scheduled with OpenSearch, Kafka & Jaeger",
            provenance=w2_provenance,
            services=w2_services,
            scenario_replicas=w2_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.20},
        ),
        WorkloadSuiteSpec(
            suite_id="W3_memory_data_tier",
            title="Memory-Heavy Data, Caching & Stream Analytics",
            real_world_situation="High RAM/CPU ratio (~6.3 GiB/vCPU) OpenSearch/Redis/Flink/Kafka data nodes paired with CPU-bound query APIs",
            provenance="Production Helm chart defaults (OpenSearch / Bitnami Redis Cluster / Strimzi Kafka / Flink)",
            services=w3_services,
            scenario_replicas=w3_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.15},
        ),
        WorkloadSuiteSpec(
            suite_id="W4_high_density_pods",
            title="High-Density Stateless Microservices (Pod-Count Stress)",
            real_world_situation="100->200 lightweight Go/Rust edge pods exposing EKS ENI IP exhaustion (Standard IP vs Prefix Delegation)",
            provenance="Cloud-native high-density service mesh / webhook relay pod specs (40m-75m CPU, 64-128Mi RAM)",
            services=w4_services,
            scenario_replicas=w4_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
        ),
        WorkloadSuiteSpec(
            suite_id="W5a_flash_sale_static_only",
            title="Flash-Sale 4x Traffic Spike (Pure Static Sizing, eps=0.0)",
            real_world_situation="24/7 static fleet sized for rare 4x Black-Friday burst with zero dynamic overflow",
            provenance="Online Boutique scaled 4x for peak flash-sale baseline comparison",
            services=w5_services,
            scenario_replicas=w5_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
        ),
        WorkloadSuiteSpec(
            suite_id="W5b_flash_sale_hybrid_overflow",
            title="Flash-Sale 4x Traffic Spike (Hybrid Static + Dynamic Overflow, eps=0.35)",
            real_world_situation="Static fleet sized for steady/variable load while routing short 35% flash-sale burst to Karpenter dynamic-overflow",
            provenance="Online Boutique scaled 4x with Karpenter Static + Overflow elasticity",
            services=w5_services,
            scenario_replicas=w5_mults,
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.35},
        ),
    ]


def catalog_to_all_ws_b_types(
    catalog_doc: Dict[str, Any],
    cni_mode: str = "prefix_delegation",
) -> Tuple[List[InstanceType], Tuple[float, float, float]]:
    """
    Loads ALL eligible instances (both AMD and Intel, 1-16 vCPU) from catalog_eu_west_1.json
    with exact 4-tier Kubernetes allocatable capacity and selected CNI max_pods mode.
    """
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