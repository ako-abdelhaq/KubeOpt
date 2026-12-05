#!/usr/bin/env python3
"""
KubeOpt Standalone AWS EC2 Instance Catalog CLI (Milestone A4).
"""

import argparse
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from kubeopt_catalog.builder import (  # noqa: E402
    build_instance_catalog,
    load_cached_catalog,
    validate_catalog_document,
)
from kubeopt_catalog.capacity_calculator import cross_check_with_live_nodes  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate and validate KubeOpt AWS EC2 Instance Catalog")
    parser.add_argument("--region", default="eu-west-1", help="Target AWS region (default: eu-west-1)")
    parser.add_argument(
        "--output",
        default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"),
        help="Output catalog JSON path",
    )
    parser.add_argument(
        "--schema",
        default=str(PROJECT_ROOT / "schemas" / "instance_catalog_v1.json"),
        help="Path to JSON Schema file",
    )
    parser.add_argument(
        "--cni-mode",
        choices=["prefix_delegation", "standard_secondary_ip"],
        default="prefix_delegation",
        help="Amazon VPC CNI IP allocation mode",
    )
    parser.add_argument(
        "--max-vcpus",
        type=int,
        default=16,
        help="Maximum vCPUs per instance candidate (default: 16 to fit account quota)",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Reuse existing catalog file if younger than --max-cache-age-seconds",
    )
    parser.add_argument(
        "--max-cache-age-seconds",
        type=int,
        default=86400,
        help="Maximum cache TTL in seconds (default: 86400)",
    )
    parser.add_argument(
        "--verify-live-nodes",
        default=str(PROJECT_ROOT / "artifacts" / "live_node_reference.json"),
        help="Optional path to captured kubectl get nodes -o json for model accuracy verification",
    )
    args = parser.parse_args()

    out_path = Path(args.output)
    schema_path = Path(args.schema)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    catalog = None
    if args.use_cache:
        catalog = load_cached_catalog(out_path, args.max_cache_age_seconds, schema_path)

    if catalog is None:
        catalog = build_instance_catalog(
            region=args.region,
            cni_mode=args.cni_mode,
            max_vcpus=args.max_vcpus,
        )
        validate_catalog_document(catalog, schema_path)
        out_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    else:
        out_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")

    summary = catalog["summary"]
    print(
        f"[OK] Catalog ({'CACHED' if catalog['is_cached'] else 'FRESH'}) written to {out_path}\n"
        f"     Region: {catalog['aws_region']} | CNI Mode: {args.cni_mode}\n"
        f"     Discovered: {summary['total_discovered_in_families']} | "
        f"Eligible: {summary['eligible_count']} | Quarantined: {summary['quarantined_count']}"
    )

    # Print top 10 most cost-effective eligible instances
    print("\n--- Top 10 Eligible Candidate Instance Types (Sorted by On-Demand USD/hr) ---")
    print(f"{'Instance':<14} {'Cat':<18} {'vCPU':<5} {'HW MiB':<8} {'Alloc CPU':<10} {'Alloc MiB':<10} {'MaxPods':<8} {'USD/hr':<8}")
    print("-" * 88)
    for inst in catalog["instances"][:10]:
        hw = inst["hardware_capacity"]
        k8s = inst["kubernetes_capacity"]
        alloc = k8s["node_allocatable"]
        pods = k8s["pod_capacity"]["effective_max_pods"]
        price = inst["pricing"]["on_demand_hourly_usd"]
        print(
            f"{inst['instance_type']:<14} {inst['category']:<18} {hw['vcpu_count']:<5} "
            f"{hw['memory_mib']:<8} {alloc['cpu_millicores']:<10} {alloc['memory_mib']:<10} "
            f"{pods:<8} ${price:<7.4f}"
        )

    live_ref = Path(args.verify_live_nodes)
    if live_ref.is_file():
        print(f"\n--- Cross-Checking Capacity Math Against Live EKS Nodes ({live_ref.name}) ---")
        live_payload = json.loads(live_ref.read_text(encoding="utf-8"))
        comparisons = cross_check_with_live_nodes(catalog["instances"], live_payload)
        for comp in comparisons:
            print(
                f"  Node {comp['node_name']} ({comp['instance_type']}): "
                f"CPU [Live={comp['live_allocatable_cpu_m']}m vs Pred={comp['predicted_allocatable_cpu_m']}m, Err={comp['cpu_error_pct']}%] | "
                f"Mem [Live={comp['live_allocatable_memory_mib']}MiB vs Pred={comp['predicted_allocatable_memory_mib']}MiB, Err={comp['memory_error_pct']}%] | "
                f"Pods [Live={comp['live_allocatable_pods']} vs Pred={comp['predicted_allocatable_pods']}, Match={comp['pods_exact_match']}]"
            )


if __name__ == "__main__":
    main()