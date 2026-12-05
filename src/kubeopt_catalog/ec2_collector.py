"""
Paginated AWS EC2 Instance Specifications & AZ Offerings Collector.
"""

import datetime
from typing import Any, Dict, List, Optional, Set, Tuple


FAMILY_CATEGORY_MAP = {
    "m5": "general_purpose",
    "m6i": "general_purpose",
    "m6a": "general_purpose",
    "m7i": "general_purpose",
    "m7a": "general_purpose",
    "c5": "compute_optimized",
    "c6i": "compute_optimized",
    "c6a": "compute_optimized",
    "c7i": "compute_optimized",
    "c7a": "compute_optimized",
    "r5": "memory_optimized",
    "r6i": "memory_optimized",
    "r6a": "memory_optimized",
    "r7i": "memory_optimized",
    "r7a": "memory_optimized",
}

ALLOWED_FAMILIES = sorted(FAMILY_CATEGORY_MAP.keys())


def get_instance_family(instance_type: str) -> str:
    return instance_type.split(".")[0] if "." in instance_type else instance_type


def collect_az_offerings(ec2_client: Any) -> Tuple[Dict[str, List[str]], str]:
    """
    Collects all Availability Zone offerings in the target region using Boto3 paginator.
    Returns (map of instance_type -> sorted list of AZs, ISO-8601 collection timestamp).
    """
    collected_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    paginator = ec2_client.get_paginator("describe_instance_type_offerings")
    page_iterator = paginator.paginate(LocationType="availability-zone")

    az_map: Dict[str, Set[str]] = {}
    for page in page_iterator:
        for offering in page.get("InstanceTypeOfferings", []):
            inst_type = offering.get("InstanceType")
            location = offering.get("Location")
            if inst_type and location:
                az_map.setdefault(inst_type, set()).add(location)

    normalized_map = {k: sorted(list(v)) for k, v in az_map.items()}
    return normalized_map, collected_ts


def is_eligible_candidate(raw: Dict[str, Any], allowed_families: Set[str], max_vcpus: Optional[int] = None) -> Tuple[bool, str]:
    """
    Evaluates whether a raw DescribeInstanceTypes record meets KubeOpt MVP scope criteria.
    """
    inst_type = raw.get("InstanceType", "")
    family = get_instance_family(inst_type)

    if family not in allowed_families:
        return False, f"Family '{family}' not in allowed candidate families"

    if raw.get("BareMetal", False):
        return False, "Bare-metal instances are excluded"

    if raw.get("BurstablePerformanceSupported", False):
        return False, "Burstable instances are excluded"

    # Exclude GPU / FPGA / Inference accelerators
    for accel_key in ("GpuInfo", "FpgaInfo", "InferenceAcceleratorInfo", "MediaAcceleratorInfo", "NeuronInfo"):
        if raw.get(accel_key):
            return False, f"Accelerated instance ({accel_key}) excluded"

    arch_list = raw.get("ProcessorInfo", {}).get("SupportedArchitectures", [])
    if "x86_64" not in arch_list:
        return False, f"Architecture {arch_list} does not support x86_64"

    # Exclude instances with local NVMe disk variants (e.g., c6id, m6id) to keep base pool uniform
    if raw.get("InstanceStorageSupported", False):
        return False, "Instance-store (d-variant) excluded from baseline standard pools"

    vcpus = raw.get("VCpuInfo", {}).get("DefaultVCpus", 0)
    if vcpus <= 0:
        return False, "Missing or invalid vCPU count"

    if max_vcpus is not None and vcpus > max_vcpus:
        return False, f"vCPU count ({vcpus}) exceeds configured max_vcpus ({max_vcpus})"

    return True, "Eligible"


def collect_candidate_hardware_specs(
    ec2_client: Any,
    allowed_families: Optional[List[str]] = None,
    max_vcpus: Optional[int] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, str]], str]:
    """
    Queries DescribeInstanceTypes via paginator, filters eligible candidates,
    and normalizes hardware attributes.
    """
    collected_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    families_set = set(allowed_families or ALLOWED_FAMILIES)

    paginator = ec2_client.get_paginator("describe_instance_types")
    # Server-side filter for non-bare-metal & non-burstable to reduce payload size
    page_iterator = paginator.paginate(
        Filters=[
            {"Name": "bare-metal", "Values": ["false"]},
            {"Name": "burstable-performance-supported", "Values": ["false"]},
            {"Name": "processor-info.supported-architecture", "Values": ["x86_64"]},
        ]
    )

    eligible_specs: Dict[str, Dict[str, Any]] = {}
    quarantined: List[Dict[str, str]] = []

    for page in page_iterator:
        for raw in page.get("InstanceTypes", []):
            inst_type = raw.get("InstanceType", "")
            family = get_instance_family(inst_type)
            if family not in families_set:
                continue

            ok, reason = is_eligible_candidate(raw, families_set, max_vcpus=max_vcpus)
            if not ok:
                quarantined.append({"instance_type": inst_type, "reason": reason})
                continue

            vcpu_info = raw.get("VCpuInfo", {})
            mem_info = raw.get("MemoryInfo", {})
            net_info = raw.get("NetworkInfo", {})
            ebs_info = raw.get("EbsInfo", {})
            proc_info = raw.get("ProcessorInfo", {})

            vcpus = int(vcpu_info.get("DefaultVCpus", 0))
            mem_mib = int(mem_info.get("SizeInMiB", 0))
            max_enis = int(net_info.get("MaximumNetworkInterfaces", 0))
            ipv4_per_eni = int(net_info.get("Ipv4AddressesPerInterface", 0))

            if vcpus <= 0 or mem_mib <= 0 or max_enis <= 0 or ipv4_per_eni <= 0:
                quarantined.append({
                    "instance_type": inst_type,
                    "reason": "Missing mandatory hardware capacity or ENI attribute",
                })
                continue

            ebs_baseline_mbps = (
                ebs_info.get("EbsOptimizedInfo", {}).get("BaselineBandwidthInMbps")
            )

            eligible_specs[inst_type] = {
                "instance_type": inst_type,
                "instance_family": family,
                "category": FAMILY_CATEGORY_MAP[family],
                "current_generation": bool(raw.get("CurrentGeneration", True)),
                "architecture": "x86_64",
                "processor_manufacturer": proc_info.get("Manufacturer", "Unknown"),
                "sustained_clock_speed_ghz": proc_info.get("SustainedClockSpeedInGhz"),
                "hardware_capacity": {
                    "vcpu_count": vcpus,
                    "cpu_millicores": vcpus * 1000,
                    "memory_mib": mem_mib,
                    "max_enis": max_enis,
                    "ipv4_per_eni": ipv4_per_eni,
                    "network_performance": net_info.get("NetworkPerformance", "Unknown"),
                    "ebs_optimized": ebs_info.get("EbsOptimizedSupport") in ("default", "supported"),
                    "ebs_baseline_mbps": float(ebs_baseline_mbps) if ebs_baseline_mbps is not None else None,
                    "has_instance_store": bool(raw.get("InstanceStorageSupported", False)),
                },
            }

    return eligible_specs, quarantined, collected_ts