#!/usr/bin/env python3
"""
Lean Integration Bridge: Workstream A (A4 Catalog + A3 Workloads)
  -> Workstream B (src/kubeopt Optimizer)
  -> Workstream A (A5 Policy Manager -> Karpenter Static + Dynamic Overflow NodePools).
"""

import argparse
import csv
import datetime
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Tuple
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import kubeopt  # noqa: E402
from kubeopt.models import Instance, InstanceType, Reservation, Scenario, Workload  # noqa: E402
from kubeopt_policy.simple_policy import build_nodepools, validate_fleet_doc  # noqa: E402


def catalog_to_ws_b_types(
    catalog_doc: Dict[str, Any],
    max_vcpus_per_node: int = 4,
    max_total_vcpus: int = 6,
) -> Tuple[List[InstanceType], Tuple[float, float, float]]:
    """
    Converts A4 catalog_eu_west_1.json entries into Workstream B InstanceType objects
    with exact 4-tier Kubernetes allocatable capacity (no double subtraction).
    """
    ws_types: List[InstanceType] = []
    ds_cpu_vcpu = 0.0
    ds_ram_gib = 0.0

    for item in catalog_doc.get("instances", []):
        hw = item["hardware_capacity"]
        vcpus = int(hw["vcpu_count"])
        if vcpus > max_vcpus_per_node:
            continue

        k8s = item["kubernetes_capacity"]
        alloc = k8s["node_allocatable"]
        ds = k8s["daemonset_overhead"]
        pods = int(k8s["pod_capacity"]["effective_max_pods"])
        price = float(item["pricing"]["on_demand_hourly_usd"])

        hw_cpu_m = int(hw["cpu_millicores"])
        hw_mem_mib = int(hw["memory_mib"])

        # Fixed reservation = (hardware - node_allocatable), which includes kernel + kube-reserved + eviction
        cpu_res_vcpu = max(0.0, (hw_cpu_m - int(alloc["cpu_millicores"])) / 1000.0)
        ram_res_gib = max(0.0, (hw_mem_mib - int(alloc["memory_mib"])) / 1024.0)

        ds_cpu_vcpu = int(ds["cpu_millicores"]) / 1000.0
        ds_ram_gib = int(ds["memory_mib"]) / 1024.0

        max_count = max(1, max_total_vcpus // vcpus)

        ws_types.append(
            InstanceType(
                name=item["instance_type"],
                price=price,
                vcpu=float(vcpus),
                ram_gib=hw_mem_mib / 1024.0,
                bw_mbps=0.0,
                reservation=Reservation(cpu_fixed=cpu_res_vcpu, ram_fixed=ram_res_gib),
                arch=item.get("architecture", "x86_64"),
                family=item.get("instance_family", ""),
                max_pods=pods,
                max_count=max_count,
                labels=frozenset({"kubeopt.io/workload-tier=application"}),
                taints=frozenset({"kubeopt.io/workload-tier=application:NoSchedule"}),
            )
        )

    if not ws_types:
        raise ValueError(f"No eligible catalog instances found with vcpus <= {max_vcpus_per_node}")

    return ws_types, (ds_cpu_vcpu, ds_ram_gib, 0.0)


def read_replicas_from_a3_summary(csv_path: Path) -> Tuple[int, int]:
    """Reads (avg_replicas, max_replicas) of ako-project-dep from an A3 prometheus_summary.csv."""
    avg_rep, max_rep = 2, 8
    with csv_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("metric") == "app_desired_replicas":
                avg_val = float(row.get("avg", 2))
                max_val = float(row.get("max", 8))
                avg_rep = max(1, int(math.ceil(avg_val)))
                max_rep = max(avg_rep, int(math.ceil(max_val)))
                break
    return avg_rep, max_rep


def build_ws_b_instance(
    catalog_doc: Dict[str, Any],
    steady_app_replicas: int,
    burst_app_replicas: int,
    broadcaster_replicas: int = 6,
    burst_epsilon: float = 0.25,
    max_vcpus_per_node: int = 4,
    max_total_vcpus: int = 6,
    max_total_nodes: int = 3,
) -> Instance:
    """
    Constructs a Workstream B Instance matching production.yml pod specs:
      - ako-project-dep: 200m CPU (0.2 vCPU), 128Mi RAM (0.125 GiB)
      - broadcaster-dep:  50m CPU (0.05 vCPU),  64Mi RAM (0.0625 GiB)
    """
    ws_types, ds_overhead = catalog_to_ws_b_types(
        catalog_doc,
        max_vcpus_per_node=max_vcpus_per_node,
        max_total_vcpus=max_total_vcpus,
    )

    selector = frozenset({"kubeopt.io/workload-tier=application"})
    tolerations = frozenset({"kubeopt.io/workload-tier=application:NoSchedule"})

    max_app = max(steady_app_replicas, burst_app_replicas)
    workloads: List[Workload] = []
    # Indices 0 .. broadcaster_replicas-1: broadcaster-dep pods
    for i in range(broadcaster_replicas):
        workloads.append(
            Workload(
                name=f"broadcaster-{i}",
                cpu=0.05,
                ram_gib=64.0 / 1024.0,
                arch="x86_64",
                node_selector=selector,
                tolerations=tolerations,
            )
        )
    # Indices broadcaster_replicas .. broadcaster_replicas+max_app-1: ako-project-dep pods
    for i in range(max_app):
        workloads.append(
            Workload(
                name=f"ako-project-{i}",
                cpu=0.20,
                ram_gib=128.0 / 1024.0,
                arch="x86_64",
                node_selector=selector,
                tolerations=tolerations,
            )
        )

    steady_members = list(range(broadcaster_replicas + steady_app_replicas))
    burst_members = list(range(broadcaster_replicas + burst_app_replicas))

    scenarios = (
        Scenario.from_base_requests("steady", workloads, steady_members, epsilon=0.0),
        Scenario.from_base_requests("burst", workloads, burst_members, epsilon=burst_epsilon),
    )

    return Instance(
        types=tuple(ws_types),
        workloads=tuple(workloads),
        scenarios=scenarios,
        daemonset_overhead=ds_overhead,
        bandwidth_active=False,
        n_max_total=max_total_nodes,
        name=f"kubeopt-{catalog_doc['aws_region']}-production",
        provenance="workstream-a-catalog-eu-west-1",
    )


def _extract_solution(solver_result: Any):
    """Safely retrieves the Solution object from Workstream B's baseline or SA result."""
    if hasattr(solver_result, "solution"):
        return solver_result.solution
    if hasattr(solver_result, "phase2") and hasattr(solver_result.phase2, "solution"):
        return solver_result.phase2.solution
    if hasattr(solver_result, "phase1") and hasattr(solver_result.phase1, "solution"):
        return solver_result.phase1.solution
    raise AttributeError(f"Could not locate Solution object on solver result: {type(solver_result)}")


def solve_and_build_fleet_doc(
    inst: Instance,
    catalog_doc: Dict[str, Any],
    solver: str = "two_phase",
    iterations: int = 4000,
    seed: int = 42,
    max_hourly_usd: float = 0.35,
    max_vcpus: int = 6,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Runs Workstream B optimizer and translates its winning Solution into
    the declarative fleet YAML dict expected by A5 simple_policy.py.
    """
    if solver == "ffd":
        res = kubeopt.run_open_baseline(inst, "first_fit_decreasing_open")
    elif solver == "sa":
        cfg = kubeopt.SAConfig(iterations=iterations, seed=seed)
        res = kubeopt.simulated_annealing(inst, cfg)
    else:
        cfg = kubeopt.SAConfig(iterations=iterations, seed=seed)
        res = kubeopt.two_phase_annealing(
            inst, cfg, eta=0.0, phase2_iterations=max(1000, iterations // 3), phase1_runs=2, phase2_runs=2
        )

    sol = _extract_solution(res)
    ev = res.evaluation
    composition = sol.composition(inst.k)

    static_pools = []
    chosen_types = []
    for j, count in enumerate(composition):
        if int(count) > 0:
            itype = inst.types[j].name
            static_pools.append({"instance_type": itype, "replicas": int(count)})
            chosen_types.append(itype)

    # Overflow candidates: chosen static types + cheapest eligible .large types in catalog
    cheapest_types = [
        item["instance_type"]
        for item in catalog_doc.get("instances", [])
        if int(item["hardware_capacity"]["vcpu_count"]) <= 2
    ][:4]
    overflow_types = list(dict.fromkeys(chosen_types + cheapest_types))[:4]

    ts_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    region = catalog_doc["aws_region"]
    required_azs = catalog_doc.get("cluster_assumptions", {}).get("required_azs", [f"{region}a", f"{region}b"])

    fleet_doc = {
        "intent_id": f"ws-b-{solver}-{ts_tag}",
        "region": region,
        "allowed_azs": required_azs,
        "architecture": "amd64",
        "capacity_type": "on-demand",
        "node_class": "default",
        "max_hourly_usd": max_hourly_usd,
        "max_vcpus": max_vcpus,
        "min_cpu_m": 500,
        "min_memory_mib": 512,
        "static_pools": static_pools,
        "overflow_pool": {
            "instance_types": overflow_types,
            "max_cpu": "4",
            "max_memory": "16Gi",
            "consolidate_after": "60s",
        },
    }

    solver_metrics = {
        "solver": solver,
        "cost_usd_per_hour": round(float(ev.cost), 5),
        "n_nodes": int(ev.n_nodes),
        "violation": round(float(ev.violation), 5),
        "worst_balance": round(float(ev.worst_balance), 5),
        "static_pools": static_pools,
    }
    return fleet_doc, solver_metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="Workstream A <-> Workstream B Integration Bridge")
    parser.add_argument(
        "--catalog",
        default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"),
        help="Path to Workstream A4 EC2 catalog JSON",
    )
    parser.add_argument(
        "--a3-summary-csv",
        help="Optional path to A3 prometheus_summary.csv to auto-read steady/burst replica counts",
    )
    parser.add_argument("--steady-replicas", type=int, default=4, help="ako-project-dep replicas in steady scenario")
    parser.add_argument("--burst-replicas", type=int, default=12, help="ako-project-dep replicas in burst scenario")
    parser.add_argument("--burst-epsilon", type=float, default=0.25, help="Allowed overflow ratio during burst (0..0.99)")
    parser.add_argument("--solver", choices=["two_phase", "sa", "ffd"], default="two_phase")
    parser.add_argument("--iterations", type=int, default=4000, help="SA iterations (fast default: 4000)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-hourly-usd", type=float, default=0.35, help="Free-credit static burn cap ($/hr)")
    parser.add_argument("--max-vcpus", type=int, default=6, help="Free-credit static vCPU cap")
    parser.add_argument(
        "--fleet-out",
        default=str(PROJECT_ROOT / "artifacts" / "ws_b_fleet_intent.yaml"),
        help="Output path for generated declarative fleet YAML",
    )
    parser.add_argument(
        "--nodepools-out",
        default=str(PROJECT_ROOT / "manifests" / "generated" / "prod_integration" / "nodepools.yaml"),
        help="Output path for generated Karpenter v1 NodePools YAML",
    )
    args = parser.parse_args()

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))

    steady_rep, burst_rep = args.steady_replicas, args.burst_replicas
    if args.a3_summary_csv:
        steady_rep, burst_rep = read_replicas_from_a3_summary(Path(args.a3_summary_csv))
        print(f"[INFO] Loaded A3 replica targets from {args.a3_summary_csv}: steady={steady_rep}, burst={burst_rep}")

    inst = build_ws_b_instance(
        catalog_doc=catalog_doc,
        steady_app_replicas=steady_rep,
        burst_app_replicas=burst_rep,
        burst_epsilon=args.burst_epsilon,
        max_vcpus_per_node=min(4, args.max_vcpus),
        max_total_vcpus=args.max_vcpus,
        max_total_nodes=3,
    )

    fleet_doc, metrics = solve_and_build_fleet_doc(
        inst=inst,
        catalog_doc=catalog_doc,
        solver=args.solver,
        iterations=args.iterations,
        seed=args.seed,
        max_hourly_usd=args.max_hourly_usd,
        max_vcpus=args.max_vcpus,
    )

    # Validate Workstream B's recommendation through A5 Policy Manager guardrails
    ok, errors, summary = validate_fleet_doc(fleet_doc, catalog_doc)
    if not ok:
        print("A5 POLICY VALIDATION REJECTED WORKSTREAM B OUTPUT:")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)

    fleet_out = Path(args.fleet_out)
    fleet_out.parent.mkdir(parents=True, exist_ok=True)
    fleet_out.write_text(yaml.safe_dump(fleet_doc, sort_keys=False), encoding="utf-8")

    nodepools = build_nodepools(fleet_doc)
    np_out = Path(args.nodepools_out)
    np_out.parent.mkdir(parents=True, exist_ok=True)
    np_out.write_text(yaml.safe_dump_all(nodepools, sort_keys=False), encoding="utf-8")

    print("=== Kubeopt Integration Test Complete ===")
    print(f"  Solver:          {metrics['solver']} (violation={metrics['violation']}, worst_balance={metrics['worst_balance']})")
    print(f"  Selected Fleet:  {metrics['static_pools']} (${metrics['cost_usd_per_hour']:.4f}/hr)")
    print(f"  A5 Validated:    {summary['total_static_nodes']} static nodes ({summary['total_static_vcpus']} vCPUs, ${summary['estimated_hourly_usd']:.4f}/hr)")
    print(f"  Fleet YAML:      {fleet_out}")
    print(f"  Karpenter YAML:  {np_out} ({len(nodepools)} NodePools: {len(nodepools) - 1} Static + 1 Dynamic Overflow)")


if __name__ == "__main__":
    main()