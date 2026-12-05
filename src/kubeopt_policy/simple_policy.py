import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple
import yaml


def load_fleet_doc(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) if path.suffix.lower() in (".yaml", ".yml") else json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"Fleet document '{path}' must be a YAML/JSON mapping")
    return data


def validate_fleet_doc(
    fleet_doc: Dict[str, Any],
    catalog_doc: Dict[str, Any],
) -> Tuple[bool, List[str], Dict[str, Any]]:
    """
    Validates a declarative fleet document against the A4 regional EC2 catalog
    and basic platform/cost constraints.
    Returns (is_valid, errors, summary_metrics).
    """
    errors: List[str] = []
    catalog_map = {item["instance_type"]: item for item in catalog_doc.get("instances", [])}

    # Required metadata & environment checks
    if not fleet_doc.get("intent_id"):
        errors.append("Missing required field: intent_id")

    region = fleet_doc.get("region")
    cat_region = catalog_doc.get("aws_region")
    if region != cat_region:
        errors.append(f"Region mismatch: fleet region '{region}' != catalog region '{cat_region}'")

    if fleet_doc.get("architecture", "amd64") != "amd64":
        errors.append("Only architecture 'amd64' (x86_64) is supported in MVP")

    if fleet_doc.get("capacity_type", "on-demand") != "on-demand":
        errors.append("Only capacity_type 'on-demand' is supported in MVP")

    allowed_azs = fleet_doc.get("allowed_azs") or [f"{cat_region}a", f"{cat_region}b"]
    if not isinstance(allowed_azs, list) or not allowed_azs:
        errors.append("allowed_azs must be a non-empty list of Availability Zones")

    # Static pools validation
    max_hourly = float(fleet_doc.get("max_hourly_usd", 0.35))
    max_vcpus = int(fleet_doc.get("max_vcpus", 6))
    min_cpu_m = int(fleet_doc.get("min_cpu_m", 500))
    min_mem_mib = int(fleet_doc.get("min_memory_mib", 512))

    total_cost = 0.0
    total_vcpus = 0
    total_nodes = 0
    total_alloc_cpu_m = 0
    total_alloc_mem_mib = 0

    static_pools = fleet_doc.get("static_pools", [])
    if not isinstance(static_pools, list) or not static_pools:
        errors.append("static_pools must contain at least one entry")

    seen_types = set()
    for pool in static_pools if isinstance(static_pools, list) else []:
        itype = pool.get("instance_type")
        replicas = int(pool.get("replicas", 0))

        if not itype:
            errors.append("Every static_pools entry must specify instance_type")
            continue
        if itype in seen_types:
            errors.append(f"Duplicate static instance_type '{itype}': use 1 Static NodePool per instance type")
        seen_types.add(itype)

        if replicas < 1:
            errors.append(f"Static pool '{itype}' replicas must be >= 1 (got {replicas})")

        if itype not in catalog_map:
            errors.append(f"Static instance_type '{itype}' is not in the eligible {cat_region} catalog")
            continue

        item = catalog_map[itype]
        offered_azs = item["availability"]["available_azs"]
        missing_azs = [az for az in allowed_azs if az not in offered_azs]
        if missing_azs:
            errors.append(f"Static instance_type '{itype}' is not offered in AZs {missing_azs}")

        vcpus = int(item["hardware_capacity"]["vcpu_count"])
        eff = item["kubernetes_capacity"]["effective_workload_allocatable"]
        price = float(item["pricing"]["on_demand_hourly_usd"])

        total_nodes += max(0, replicas)
        total_vcpus += max(0, replicas) * vcpus
        total_alloc_cpu_m += max(0, replicas) * int(eff["cpu_millicores"])
        total_alloc_mem_mib += max(0, replicas) * int(eff["memory_mib"])
        total_cost += max(0, replicas) * price

    # Dynamic overflow pool validation
    overflow = fleet_doc.get("overflow_pool")
    if not isinstance(overflow, dict) or not overflow.get("instance_types"):
        errors.append("overflow_pool must define a non-empty list of instance_types")
    else:
        for itype in overflow["instance_types"]:
            if itype not in catalog_map:
                errors.append(f"Overflow instance_type '{itype}' is not in the eligible {cat_region} catalog")
                continue
            offered_azs = catalog_map[itype]["availability"]["available_azs"]
            missing_azs = [az for az in allowed_azs if az not in offered_azs]
            if missing_azs:
                errors.append(f"Overflow instance_type '{itype}' is not offered in AZs {missing_azs}")

    # Capacity & Credit guardrails
    if total_nodes > 0:
        if total_alloc_cpu_m < min_cpu_m:
            errors.append(
                f"Static fleet allocatable CPU ({total_alloc_cpu_m}m) < min_cpu_m ({min_cpu_m}m)"
            )
        if total_alloc_mem_mib < min_mem_mib:
            errors.append(
                f"Static fleet allocatable memory ({total_alloc_mem_mib} MiB) < min_memory_mib ({min_mem_mib} MiB)"
            )

    if total_vcpus > max_vcpus:
        errors.append(f"Total static vCPUs ({total_vcpus}) exceeds max_vcpus ({max_vcpus})")

    if total_cost > max_hourly:
        errors.append(
            f"Estimated static cost (${total_cost:.4f}/hr) exceeds max_hourly_usd (${max_hourly:.4f}/hr)"
        )

    summary = {
        "intent_id": fleet_doc.get("intent_id", "unknown"),
        "total_static_nodes": total_nodes,
        "total_static_vcpus": total_vcpus,
        "total_allocatable_cpu_m": total_alloc_cpu_m,
        "total_allocatable_memory_mib": total_alloc_mem_mib,
        "estimated_hourly_usd": round(total_cost, 5),
    }
    return (len(errors) == 0), errors, summary


def build_nodepools(fleet_doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Generates Karpenter v1 (karpenter.sh/v1) NodePools:
      - One Static NodePool per instance type (spec.replicas, limits.nodes = replicas + 1, no weight/consolidation).
      - One separate Dynamic Overflow NodePool (no spec.replicas, WhenEmptyOrUnderutilized consolidation).
    """
    intent_id = str(fleet_doc.get("intent_id", "default-intent"))
    node_class = str(fleet_doc.get("node_class", "default"))
    arch = str(fleet_doc.get("architecture", "amd64"))
    cap_type = str(fleet_doc.get("capacity_type", "on-demand"))
    allowed_azs = list(fleet_doc.get("allowed_azs", ["eu-west-1a", "eu-west-1b"]))

    manifests: List[Dict[str, Any]] = []

    # Static NodePools (1 per instance type)
    for pool in fleet_doc["static_pools"]:
        itype = pool["instance_type"]
        replicas = int(pool["replicas"])
        headroom = int(pool.get("drift_headroom", 1))
        pool_name = f"static-{itype.lower().replace('.', '-')}"

        manifests.append({
            "apiVersion": "karpenter.sh/v1",
            "kind": "NodePool",
            "metadata": {
                "name": pool_name,
                "labels": {
                    "kubeopt.io/managed-by": "policy-manager",
                    "kubeopt.io/intent-id": intent_id,
                    "kubeopt.io/capacity-mode": "static",
                },
            },
            "spec": {
                "replicas": replicas,
                "limits": {
                    # Static NodePools only allow limits.nodes; +headroom permits drift replacement
                    "nodes": replicas + headroom,
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "kubeopt.io/workload-tier": "application",
                            "kubeopt.io/capacity-mode": "static",
                            "kubeopt.io/pool-name": pool_name,
                        }
                    },
                    "spec": {
                        "nodeClassRef": {
                            "group": "karpenter.k8s.aws",
                            "kind": "EC2NodeClass",
                            "name": node_class,
                        },
                        "taints": [
                            {
                                "key": "kubeopt.io/workload-tier",
                                "value": "application",
                                "effect": "NoSchedule",
                            }
                        ],
                        "requirements": [
                            {"key": "node.kubernetes.io/instance-type", "operator": "In", "values": [itype]},
                            {"key": "karpenter.sh/capacity-type", "operator": "In", "values": [cap_type]},
                            {"key": "kubernetes.io/arch", "operator": "In", "values": [arch]},
                            {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
                            {"key": "topology.kubernetes.io/zone", "operator": "In", "values": allowed_azs},
                        ],
                    },
                },
            },
        })

    # Separate Dynamic Overflow NodePool (no spec.replicas)
    overflow = fleet_doc["overflow_pool"]
    manifests.append({
        "apiVersion": "karpenter.sh/v1",
        "kind": "NodePool",
        "metadata": {
            "name": "dynamic-overflow",
            "labels": {
                "kubeopt.io/managed-by": "policy-manager",
                "kubeopt.io/intent-id": intent_id,
                "kubeopt.io/capacity-mode": "overflow",
            },
        },
        "spec": {
            "limits": {
                "cpu": str(overflow.get("max_cpu", "4")),
                "memory": str(overflow.get("max_memory", "16Gi")),
            },
            "disruption": {
                "consolidationPolicy": "WhenEmptyOrUnderutilized",
                "consolidateAfter": str(overflow.get("consolidate_after", "60s")),
            },
            "template": {
                "metadata": {
                    "labels": {
                        "kubeopt.io/workload-tier": "application",
                        "kubeopt.io/capacity-mode": "overflow",
                        "kubeopt.io/pool-name": "dynamic-overflow",
                    }
                },
                "spec": {
                    "nodeClassRef": {
                        "group": "karpenter.k8s.aws",
                        "kind": "EC2NodeClass",
                        "name": node_class,
                    },
                    "taints": [
                        {
                            "key": "kubeopt.io/workload-tier",
                            "value": "application",
                            "effect": "NoSchedule",
                        }
                    ],
                    "requirements": [
                        {
                            "key": "node.kubernetes.io/instance-type",
                            "operator": "In",
                            "values": list(overflow["instance_types"]),
                        },
                        {"key": "karpenter.sh/capacity-type", "operator": "In", "values": [cap_type]},
                        {"key": "kubernetes.io/arch", "operator": "In", "values": [arch]},
                        {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
                        {"key": "topology.kubernetes.io/zone", "operator": "In", "values": allowed_azs},
                    ],
                },
            },
        },
    })

    return copy.deepcopy(manifests)