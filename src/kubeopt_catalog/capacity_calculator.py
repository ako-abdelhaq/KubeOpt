"""
Four-Tier EKS Node Capacity, Allocatable & VPC CNI Pod-Density Calculator.
Models Amazon EKS v1.36 with Amazon Linux 2023 (nodeadm) reservation formulas.
"""

from typing import Any, Dict, List


# Baseline per-node DaemonSet requests (aws-node + kube-proxy + ebs-csi-node + node-exporter)
DEFAULT_DAEMONSET_CPU_M = 125
DEFAULT_DAEMONSET_MEMORY_MIB = 220
HARD_EVICTION_MEMORY_MIB = 100
KERNEL_MEMORY_RETENTION_FACTOR = 0.963  # AL2023 x86_64 reports ~96.3% of raw MiB in status.capacity


def calculate_kube_reserved_cpu_m(vcpu_count: int) -> int:
    """
    Standard EKS graduated kube-reserved CPU formula (in millicores):
      - 1st core: 60m (6.0%)
      - 2nd core: 10m (1.0%)
      - 3rd & 4th cores: 5m per core (0.5%)
      - 5th+ cores: 2.5m per core (0.25%)
    """
    if vcpu_count <= 0:
        return 0
    reserved = 60.0
    if vcpu_count >= 2:
        reserved += 10.0
    if vcpu_count >= 3:
        cores_3_to_4 = min(vcpu_count, 4) - 2
        reserved += cores_3_to_4 * 5.0
    if vcpu_count > 4:
        reserved += (vcpu_count - 4) * 2.5
    return int(round(reserved))


def calculate_max_pods_standard_ip(max_enis: int, ipv4_per_eni: int) -> int:
    """
    Standard Amazon VPC CNI secondary IPv4 pod limit formula:
      min(110, (max_enis * (ipv4_per_eni - 1)) + 2)
    """
    raw_pods = (max_enis * max(1, ipv4_per_eni - 1)) + 2
    return min(110, max(2, raw_pods))


def calculate_max_pods_prefix_delegation(max_enis: int, ipv4_per_eni: int) -> int:
    """
    Amazon VPC CNI Prefix Delegation (/28 = 16 IPs per slot) pod limit formula:
      min(110, (max_enis * (ipv4_per_eni - 1) * 16) + 2)
    """
    raw_pods = (max_enis * max(1, ipv4_per_eni - 1) * 16) + 2
    return min(110, max(2, raw_pods))


def compute_kubernetes_capacity_tiers(
    vcpu_count: int,
    hardware_memory_mib: int,
    max_enis: int,
    ipv4_per_eni: int,
    cni_mode: str = "prefix_delegation",
) -> Dict[str, Any]:
    """
    Computes all 4 Kubernetes capacity tiers from raw EC2 hardware specifications.
    """
    hardware_cpu_m = vcpu_count * 1000

    # Tier 2: Kubernetes Node Capacity (after Linux kernel memory reservation)
    node_capacity_cpu_m = hardware_cpu_m
    node_capacity_memory_mib = int(round(hardware_memory_mib * KERNEL_MEMORY_RETENTION_FACTOR))

    # Tier 4 (Pod limits computed early because EKS kube-reserved memory uses ENI max_pods)
    max_pods_standard = calculate_max_pods_standard_ip(max_enis, ipv4_per_eni)
    max_pods_prefix = calculate_max_pods_prefix_delegation(max_enis, ipv4_per_eni)
    effective_max_pods = (
        max_pods_prefix if cni_mode == "prefix_delegation" else max_pods_standard
    )

    # Tier 3: Kube-reserved & Node Allocatable
    kube_reserved_cpu_m = calculate_kube_reserved_cpu_m(vcpu_count)
    # EKS AL2023 nodeadm memory reservation: 11 MiB * max_pods_standard + 255 MiB
    kube_reserved_memory_mib = (11 * max_pods_standard) + 255

    allocatable_cpu_m = max(100, node_capacity_cpu_m - kube_reserved_cpu_m)
    allocatable_memory_mib = max(
        256,
        node_capacity_memory_mib - kube_reserved_memory_mib - HARD_EVICTION_MEMORY_MIB,
    )

    effective_workload_cpu_m = max(100, allocatable_cpu_m - DEFAULT_DAEMONSET_CPU_M)
    effective_workload_memory_mib = max(
        128, allocatable_memory_mib - DEFAULT_DAEMONSET_MEMORY_MIB
    )

    return {
        "node_capacity": {
            "cpu_millicores": node_capacity_cpu_m,
            "memory_mib": node_capacity_memory_mib,
        },
        "reservations": {
            "kube_reserved_cpu_m": kube_reserved_cpu_m,
            "kube_reserved_memory_mib": kube_reserved_memory_mib,
            "hard_eviction_memory_mib": HARD_EVICTION_MEMORY_MIB,
        },
        "node_allocatable": {
            "cpu_millicores": allocatable_cpu_m,
            "memory_mib": allocatable_memory_mib,
        },
        "daemonset_overhead": {
            "cpu_millicores": DEFAULT_DAEMONSET_CPU_M,
            "memory_mib": DEFAULT_DAEMONSET_MEMORY_MIB,
        },
        "effective_workload_allocatable": {
            "cpu_millicores": effective_workload_cpu_m,
            "memory_mib": effective_workload_memory_mib,
        },
        "pod_capacity": {
            "max_pods_standard_secondary_ip": max_pods_standard,
            "max_pods_prefix_delegation": max_pods_prefix,
            "active_cluster_mode": cni_mode,
            "effective_max_pods": effective_max_pods,
            "calculation_provenance": (
                "eks_v1.36_al2023_nodeadm_formula: "
                "maxPods=min(110, ENI*(IPs-1)*16+2), "
                "memReserved=(11MiB*stdMaxPods)+255MiB+100MiB_eviction"
            ),
        },
    }


def parse_k8s_quantity_to_int(val_str: str, resource_type: str) -> int:
    """Converts Kubernetes capacity/allocatable strings (e.g. '1930m', '2', '7314928Ki') to int."""
    s = str(val_str).strip()
    if resource_type == "cpu":
        if s.endswith("m"):
            return int(s[:-1])
        return int(float(s) * 1000)
    if resource_type == "memory":
        if s.endswith("Ki"):
            return int(round(int(s[:-2]) / 1024.0))
        if s.endswith("Mi"):
            return int(s[:-2])
        if s.endswith("Gi"):
            return int(s[:-2]) * 1024
        return int(round(int(s) / (1024.0 * 1024.0)))
    return int(s)


def cross_check_with_live_nodes(
    catalog_instances: List[Dict[str, Any]],
    live_nodes_payload: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """
    Compares catalog-predicted allocatable CPU, memory, and pods against
    captured live EKS node state (from artifacts/live_node_reference.json).
    """
    by_type = {item["instance_type"]: item for item in catalog_instances}
    comparisons = []

    for node in live_nodes_payload.get("items", []):
        labels = node.get("metadata", {}).get("labels", {})
        inst_type = labels.get("node.kubernetes.io/instance-type")
        if not inst_type:
            continue

        alloc = node.get("status", {}).get("allocatable", {})
        live_cpu_m = parse_k8s_quantity_to_int(alloc.get("cpu", "0"), "cpu")
        live_mem_mib = parse_k8s_quantity_to_int(alloc.get("memory", "0Ki"), "memory")
        live_pods = int(alloc.get("pods", "0"))

        # Even if a system node is t3.large (burstable, excluded from app catalog),
        # we can compare against either its catalog entry or on-the-fly formula
        if inst_type in by_type:
            k8s_cap = by_type[inst_type]["kubernetes_capacity"]
        else:
            cap = node.get("status", {}).get("capacity", {})
            vcpus = parse_k8s_quantity_to_int(cap.get("cpu", "2"), "cpu") // 1000
            # Approximate raw hardware memory as 2^n GiB nearest to capacity
            cap_mem_mib = parse_k8s_quantity_to_int(cap.get("memory", "8000Mi"), "memory")
            hw_mem_mib = int(round(cap_mem_mib / KERNEL_MEMORY_RETENTION_FACTOR / 512.0)) * 512
            k8s_cap = compute_kubernetes_capacity_tiers(vcpus, hw_mem_mib, 3, 12, "prefix_delegation")

        pred_cpu_m = k8s_cap["node_allocatable"]["cpu_millicores"]
        pred_mem_mib = k8s_cap["node_allocatable"]["memory_mib"]
        pred_pods = k8s_cap["pod_capacity"]["effective_max_pods"]

        cpu_diff_pct = abs(pred_cpu_m - live_cpu_m) / max(1, live_cpu_m) * 100.0
        mem_diff_pct = abs(pred_mem_mib - live_mem_mib) / max(1, live_mem_mib) * 100.0

        comparisons.append({
            "node_name": node.get("metadata", {}).get("name"),
            "instance_type": inst_type,
            "live_allocatable_cpu_m": live_cpu_m,
            "predicted_allocatable_cpu_m": pred_cpu_m,
            "cpu_error_pct": round(cpu_diff_pct, 2),
            "live_allocatable_memory_mib": live_mem_mib,
            "predicted_allocatable_memory_mib": pred_mem_mib,
            "memory_error_pct": round(mem_diff_pct, 2),
            "live_allocatable_pods": live_pods,
            "predicted_allocatable_pods": pred_pods,
            "pods_exact_match": (live_pods == pred_pods),
        })

    return comparisons