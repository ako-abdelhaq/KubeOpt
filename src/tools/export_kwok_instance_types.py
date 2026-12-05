#!/usr/bin/env python3
"""
Exports Workstream A4 EC2 catalog (artifacts/catalog_eu_west_1.json) into the exact
JSON schema expected by upstream sigs.k8s.io/karpenter/kwok (INSTANCE_TYPES_FILE_PATH).
"""

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List


def export_kwok_instance_types(
    catalog_doc: Dict[str, Any],
    cni_mode: str = "prefix_delegation",
    kwok_cpu_overhead_m: int = 100,
    kwok_mem_overhead_mi: int = 10,
) -> List[Dict[str, Any]]:
    if cni_mode not in ("prefix_delegation", "standard_secondary_ip"):
        raise ValueError(f"Unsupported cni_mode: {cni_mode}")

    exported: List[Dict[str, Any]] = []
    for item in catalog_doc.get("instances", []):
        itype = item["instance_type"]
        k8s = item["kubernetes_capacity"]
        eff = k8s["effective_workload_allocatable"]
        pod_cap = k8s["pod_capacity"]
        price = float(item["pricing"]["on_demand_hourly_usd"])
        azs = list(item["availability"]["available_azs"])

        max_pods = int(
            pod_cap["max_pods_prefix_delegation"]
            if cni_mode == "prefix_delegation"
            else pod_cap["max_pods_standard_secondary_ip"]
        )

        # Compensate for KWOK provider's internal KubeReserved so node.status.allocatable
        # equals A4 effective_workload_allocatable 1:1
        cpu_m = int(eff["cpu_millicores"]) + int(kwok_cpu_overhead_m)
        mem_mi = int(eff["memory_mib"]) + int(kwok_mem_overhead_mi)

        offerings = [
            {
                "Price": price,
                "Available": True,
                "Requirements": [
                    {"key": "karpenter.sh/capacity-type", "operator": "In", "values": ["on-demand"]},
                    {"key": "topology.kubernetes.io/zone", "operator": "In", "values": [az]},
                ],
            }
            for az in azs
        ]

        raw_arch = item.get("architecture", "x86_64")
        k8s_arch = "amd64" if raw_arch == "x86_64" else raw_arch

        exported.append(
            {
                "name": itype,
                "offerings": offerings,
                "architecture": k8s_arch,
                "operatingSystems": ["linux"],
                "resources": {
                    "cpu": f"{cpu_m}m",
                    "memory": f"{mem_mi}Mi",
                    "ephemeral-storage": "20Gi",
                    "pods": str(max_pods),
                },
            }
        )

    return exported


def main() -> None:
    project_root = Path(__file__).resolve().parent.parent.parent
    parser = argparse.ArgumentParser(description="Export A4 EC2 Catalog to Karpenter KWOK instance_types.json")
    parser.add_argument("--catalog", default=str(project_root / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument(
        "--cni-mode",
        choices=["prefix_delegation", "standard_secondary_ip"],
        default="prefix_delegation",
    )
    parser.add_argument("--kwok-cpu-overhead-m", type=int, default=100)
    parser.add_argument("--kwok-mem-overhead-mi", type=int, default=10)
    parser.add_argument(
        "--out",
        default=str(project_root / "artifacts" / "kwok_instance_types.json"),
    )
    args = parser.parse_args()

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    kwok_types = export_kwok_instance_types(
        catalog_doc=catalog_doc,
        cni_mode=args.cni_mode,
        kwok_cpu_overhead_m=args.kwok_cpu_overhead_m,
        kwok_mem_overhead_mi=args.kwok_mem_overhead_mi,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(kwok_types, indent=2), encoding="utf-8")
    print(f"[OK] Exported {len(kwok_types)} EC2 types ({args.cni_mode}) -> {out_path}")


if __name__ == "__main__":
    main()