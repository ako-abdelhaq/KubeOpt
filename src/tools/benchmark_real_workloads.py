#!/usr/bin/env python3
"""
Offline Real-Workload Benchmark & Proof Runner (W1-W5).
Tests all 63 AMD + Intel EC2 types in artifacts/catalog_eu_west_1.json
across Prefix Delegation vs Standard Secondary IP and ffd / sa / two_phase.
"""

import argparse
import csv
import datetime
import json
from pathlib import Path
import sys
import time
from typing import Any, Dict, List
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt  # noqa: E402
from kubeopt_policy.prod_policy import build_nodepools, validate_fleet_doc  # noqa: E402
from real_workloads import build_suite_instance, get_real_workload_suites  # noqa: E402


def _extract_sol(res: Any):
    if hasattr(res, "solution"):
        return res.solution
    if hasattr(res, "phase2") and hasattr(res.phase2, "solution"):
        return res.phase2.solution
    return res.phase1.solution


def _fleet_to_list(inst, sol) -> List[Dict[str, Any]]:
    comp = sol.composition(inst.k)
    return [
        {"instance_type": inst.types[j].name, "replicas": int(c)}
        for j, c in enumerate(comp)
        if int(c) > 0
    ]


def _build_fleet_intent(suite_id: str, cni_mode: str, solver: str, static_pools: List[Dict[str, Any]], catalog_doc: Dict[str, Any]) -> Dict[str, Any]:
    region = catalog_doc["aws_region"]
    azs = catalog_doc.get("cluster_assumptions", {}).get("required_azs", [f"{region}a", f"{region}b"])
    chosen = [p["instance_type"] for p in static_pools]
    cheapest = [i["instance_type"] for i in catalog_doc["instances"] if int(i["hardware_capacity"]["vcpu_count"]) in (2, 4)][:4]
    overflow_types = list(dict.fromkeys(chosen + cheapest))[:4]
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    return {
        "intent_id": f"bench-{suite_id}-{cni_mode}-{solver}-{ts}",
        "region": region,
        "allowed_azs": azs,
        "architecture": "amd64",
        "capacity_type": "on-demand",
        "node_class": "default",
        "static_pools": static_pools,
        "overflow_pool": {
            "instance_types": overflow_types,
            "max_cpu": "32",
            "max_memory": "128Gi",
            "consolidate_after": "60s",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run W1-W5 Real-Workload Benchmarks (Prefix vs Standard IP)")
    parser.add_argument("--catalog", default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument("--manifests-dir", default=str(PROJECT_ROOT / "datasets" / "real_manifests"))
    parser.add_argument("--iterations", type=int, default=3000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-csv", default=str(PROJECT_ROOT / "artifacts" / "real_workload" / "real_benchmark_report.csv"))
    parser.add_argument("--out-json", default=str(PROJECT_ROOT / "artifacts" / "real_workload" / "real_benchmark_report.json"))
    parser.add_argument("--manifests-out", default=str(PROJECT_ROOT / "manifests" / "generated" / "real_benchmarks"))
    parser.add_argument(
    "--strict-manifests",
    action="store_true",
    help="Fail loudly if any W1-W5 Kubernetes YAML manifest is missing (disables pinned fallbacks)",
    )
    args = parser.parse_args()

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    amd_count = sum(1 for i in catalog_doc["instances"] if i.get("processor_manufacturer") == "AMD")
    intel_count = sum(1 for i in catalog_doc["instances"] if i.get("processor_manufacturer") == "Intel")
    print(f"=== Catalog Loaded: {catalog_doc['aws_region']} | {len(catalog_doc['instances'])} Eligible Types (AMD={amd_count}, Intel={intel_count}) ===")

    # suites = get_real_workload_suites(Path(args.manifests_dir))
    suites = get_real_workload_suites(Path(args.manifests_dir), strict_manifests=args.strict_manifests)
    cni_modes = ["prefix_delegation", "standard_secondary_ip"]
    rows: List[Dict[str, Any]] = []
    t_start = time.time()

    for suite in suites:
        print(f"\n========================================================================")
        print(f" {suite.suite_id}: {suite.title}")
        print(f" Situation:  {suite.real_world_situation}")
        print(f" Provenance: {suite.provenance}")
        print(f"========================================================================")

        for cni_mode in cni_modes:
            inst = build_suite_instance(suite, catalog_doc, cni_mode=cni_mode)
            if cni_mode == "prefix_delegation":
                demand_line = " | ".join(
                    f"{s.name}: {s.n_pods} pods, {s.total_demand()[0]:.2f} vCPU, {s.total_demand()[1]:.2f} GiB (eps={s.epsilon})"
                    for s in inst.scenarios
                )
                print(f"  Scenarios: {demand_line}")

            cfg = kubeopt.SAConfig(iterations=args.iterations, seed=args.seed)
            solver_results = {
                "ffd": kubeopt.run_open_baseline(inst, "first_fit_decreasing_open"),
                "sa": kubeopt.simulated_annealing(inst, cfg),
                "two_phase": kubeopt.two_phase_annealing(
                    inst, cfg, eta=0.0, phase2_iterations=max(1000, args.iterations // 3), phase1_runs=2, phase2_runs=2
                ),
            }

            ffd_cost = float(solver_results["ffd"].evaluation.cost)

            for solver_name, res in solver_results.items():
                sol = _extract_sol(res)
                ev = res.evaluation
                val_report = kubeopt.validate_solution(inst, sol)
                assert val_report.valid, f"Independent validator failed for {suite.suite_id}/{cni_mode}/{solver_name}: {val_report.errors}"
                assert ev.violation == 0.0, f"Non-zero violation for {suite.suite_id}/{cni_mode}/{solver_name}"

                static_pools = _fleet_to_list(inst, sol)
                fleet_desc = ", ".join(f"{p['replicas']}x {p['instance_type']}" for p in static_pools)
                gain_pct = (1.0 - float(ev.cost) / ffd_cost) * 100.0 if ffd_cost > 0 else 0.0

                # Validate & generate Karpenter v1 NodePools for two_phase winner
                policy_ok = True
                generated_pools_count = 0
                if solver_name == "two_phase":
                    fleet_doc = _build_fleet_intent(suite.suite_id, cni_mode, solver_name, static_pools, catalog_doc)
                    policy_ok, p_errors, _ = validate_fleet_doc(fleet_doc, catalog_doc)
                    assert policy_ok, f"A5 policy rejected {suite.suite_id}/{cni_mode}: {p_errors}"
                    pools = build_nodepools(fleet_doc)
                    generated_pools_count = len(pools)

                    out_dir = Path(args.manifests_out) / f"{suite.suite_id}_{cni_mode}"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "fleet_intent.yaml").write_text(yaml.safe_dump(fleet_doc, sort_keys=False), encoding="utf-8")
                    (out_dir / "nodepools.yaml").write_text(yaml.safe_dump_all(pools, sort_keys=False), encoding="utf-8")

                row = {
                    "suite_id": suite.suite_id,
                    "cni_mode": cni_mode,
                    "solver": solver_name,
                    "cost_usd_hr": round(float(ev.cost), 5),
                    "gain_vs_ffd_pct": round(gain_pct, 2),
                    "n_nodes": int(ev.n_nodes),
                    "violation": round(float(ev.violation), 5),
                    "worst_balance": round(float(ev.worst_balance), 4),
                    "validator_passed": val_report.valid,
                    "policy_ok": policy_ok,
                    "karpenter_pools": generated_pools_count,
                    "fleet": fleet_desc,
                    "provenance": suite.provenance,
                }
                rows.append(row)
                print(
                    f"  [{cni_mode:<21} | {solver_name:<9}] "
                    f"${row['cost_usd_hr']:<7.4f}/hr ({row['gain_vs_ffd_pct']:+5.1f}% vs FFD) | "
                    f"Nodes={row['n_nodes']:<2} | Bal={row['worst_balance']:.4f} | Valid={row['validator_passed']} | {fleet_desc}"
                )

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    Path(args.out_json).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"\n[DONE] 36 benchmark runs completed in {time.time() - t_start:.1f}s -> {out_csv}")


if __name__ == "__main__":
    main()