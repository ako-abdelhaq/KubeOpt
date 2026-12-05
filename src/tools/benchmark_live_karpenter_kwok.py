#!/usr/bin/env python3
"""
Live Local Benchmark: Real Upstream Karpenter Go Controller (kind + KWOK)
vs. Naive FFD vs. KubeOpt Two-Phase Simulated Annealing across W1-W6.
"""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Tuple
import numpy as np
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt  # noqa: E402
from kubeopt.models import Instance, Scenario  # noqa: E402
from real_workloads import (  # noqa: E402
    WorkloadSuiteSpec,
    build_suite_instance,
    get_real_workload_suites,
    parse_k8s_cpu_millicores,
    parse_k8s_memory_mib,
)


def _kubectl_json(args: List[str]) -> Dict[str, Any]:
    out = subprocess.check_output(["kubectl", *args, "-o", "json"], text=True)
    return json.loads(out)


def _kubectl_apply_yaml(docs: List[Dict[str, Any]]) -> None:
    payload = yaml.safe_dump_all(docs, sort_keys=False)
    subprocess.run(["kubectl", "apply", "-f", "-"], input=payload, text=True, check=True, stdout=subprocess.DEVNULL)


def _wait_zero_kwok_nodes(timeout_s: int = 120) -> None:
    # Actively delete leftover NodeClaims between suites so Karpenter doesn't
    # waste cycles consolidating half-terminated pods from the previous suite.
    subprocess.run(
        ["kubectl", "delete", "nodeclaims", "--all", "--ignore-not-found", "--wait=false"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    deadline = time.time() + timeout_s
    last_nuke = time.time()
    while time.time() < deadline:
        ncs = _kubectl_json(["get", "nodeclaims"]).get("items", [])
        kwok_nodes = _kubectl_json(["get", "nodes", "-l", "type=kwok"]).get("items", [])
        if not ncs and not kwok_nodes:
            return
        # Re-issue delete every 15s in case Karpenter spawned a replacement NodeClaim mid-teardown
        if ncs and (time.time() - last_nuke) >= 15:
            subprocess.run(
                ["kubectl", "delete", "nodeclaims", "--all", "--ignore-not-found", "--wait=false"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            last_nuke = time.time()
        time.sleep(2)

    remaining = [
        (nc["metadata"]["name"], nc.get("status", {}).get("conditions", []))
        for nc in _kubectl_json(["get", "nodeclaims"]).get("items", [])
    ]
    raise TimeoutError(
        f"Timed out waiting for Karpenter to clean up previous NodeClaims ({len(remaining)} remaining): {remaining}"
    )


def _build_k8s_deployments(namespace: str, suite: WorkloadSuiteSpec, scenario_name: str = "burst") -> List[Dict[str, Any]]:
    docs: List[Dict[str, Any]] = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}}]
    rep_map = suite.scenario_replicas[scenario_name]

    for svc in suite.services:
        replicas = int(rep_map[svc["name"]])
        if replicas <= 0:
            continue
        dep_name = svc["name"].lower().replace("_", "-")
        docs.append(
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": dep_name, "namespace": namespace},
                "spec": {
                    "replicas": replicas,
                    "selector": {"matchLabels": {"app": dep_name}},
                    "template": {
                        "metadata": {"labels": {"app": dep_name, "kubeopt.io/suite": suite.suite_id}},
                        "spec": {
                            "nodeSelector": {"kubeopt.io/workload-tier": "application"},
                            "terminationGracePeriodSeconds": 0,
                            "tolerations": [
                                {
                                    "key": "kubeopt.io/workload-tier",
                                    "operator": "Equal",
                                    "value": "application",
                                    "effect": "NoSchedule",
                                }
                            ],
                            "containers": [
                                {
                                    "name": "workload",
                                    "image": "registry.k8s.io/pause:3.10",
                                    "resources": {
                                        "requests": {
                                            "cpu": f"{svc['cpu_m']}m",
                                            "memory": f"{svc['mem_mib']}Mi",
                                        }
                                    },
                                }
                            ],
                        },
                    },
                },
            }
        )
    return docs


def _wait_for_live_karpenter_stabilize(
    namespace: str,
    expected_pods: int,
    stable_window_s: int = 15,
    timeout_s: int = 240,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Waits until all benchmark pods are Running & scheduled on KWOK nodes,
    and the active NodeClaim set remains unchanged for `stable_window_s` seconds
    (allowing Karpenter's 5s consolidation loop to finish).
    """
    deadline = time.time() + timeout_s
    last_sig = None
    stable_since = None

    while time.time() < deadline:
        pods = _kubectl_json(["get", "pods", "-n", namespace]).get("items", [])
        running = [
            p for p in pods
            if p.get("status", {}).get("phase") == "Running" and p.get("spec", {}).get("nodeName")
        ]
        ncs = _kubectl_json(["get", "nodeclaims"]).get("items", [])
        ready_ncs = [
            nc for nc in ncs
            if any(c.get("type") == "Ready" and c.get("status") == "True" for c in nc.get("status", {}).get("conditions", []))
            and not nc.get("metadata", {}).get("deletionTimestamp")
        ]

        if len(running) == expected_pods and len(ready_ncs) == len(ncs) and len(ncs) > 0:
            sig = tuple(sorted(
                (nc["metadata"]["name"], nc.get("metadata", {}).get("labels", {}).get("node.kubernetes.io/instance-type", "?"))
                for nc in ready_ncs
            ))
            if sig == last_sig:
                if stable_since is not None and (time.time() - stable_since) >= stable_window_s:
                    return ready_ncs, running
            else:
                last_sig = sig
                stable_since = time.time()
        else:
            last_sig = None
            stable_since = None

        time.sleep(2)

    raise TimeoutError(f"Timeout waiting for Karpenter on namespace '{namespace}' ({expected_pods} pods)")


def _measure_live_cluster(
    ready_ncs: List[Dict[str, Any]],
    running_pods: List[Dict[str, Any]],
    catalog_by_type: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Computes live hourly USD cost, fleet composition, Bal, and verifies allocatable parity."""
    nodes_by_name = {
        n["metadata"]["name"]: n
        for n in _kubectl_json(["get", "nodes", "-l", "kubeopt.io/workload-tier=application"]).get("items", [])
    }

    type_counts: Counter = Counter()
    total_cost = 0.0
    node_caps: Dict[str, Tuple[float, float]] = {}
    parity_checks: List[str] = []

    for nc in ready_ncs:
        itype = nc["metadata"]["labels"]["node.kubernetes.io/instance-type"]
        node_name = nc.get("status", {}).get("nodeName", "")
        type_counts[itype] += 1
        total_cost += float(catalog_by_type[itype]["pricing"]["on_demand_hourly_usd"])

        if node_name in nodes_by_name:
            alloc = nodes_by_name[node_name]["status"]["allocatable"]
            live_cpu_m = parse_k8s_cpu_millicores(alloc["cpu"])
            live_mem_mi = parse_k8s_memory_mib(alloc["memory"])
            node_caps[node_name] = (live_cpu_m / 1000.0, live_mem_mi / 1024.0)

            exp = catalog_by_type[itype]["kubernetes_capacity"]["effective_workload_allocatable"]
            parity_checks.append(
                f"{itype}: live={live_cpu_m}m/{live_mem_mi}Mi vs cat={exp['cpu_millicores']}m/{exp['memory_mib']}Mi"
            )

    # Compute exact live Balance (Bal = mean over CPU, RAM of std across active nodes)
    node_loads: Dict[str, List[float]] = {n: [0.0, 0.0] for n in node_caps}
    for pod in running_pods:
        n_name = pod["spec"]["nodeName"]
        if n_name not in node_loads:
            continue
        for c in pod["spec"]["containers"]:
            req = c.get("resources", {}).get("requests", {})
            node_loads[n_name][0] += parse_k8s_cpu_millicores(req.get("cpu", "0m")) / 1000.0
            node_loads[n_name][1] += parse_k8s_memory_mib(req.get("memory", "0Mi")) / 1024.0

    active_utils = []
    for n_name, (cap_c, cap_m) in node_caps.items():
        ld_c, ld_m = node_loads[n_name]
        if ld_c > 0 or ld_m > 0:
            active_utils.append([ld_c / cap_c, ld_m / cap_m])

    live_bal = float(np.array(active_utils).std(axis=0).mean()) if len(active_utils) >= 2 else 0.0
    fleet_desc = ", ".join(f"{cnt}x {itype}" for itype, cnt in sorted(type_counts.items()))

    return {
        "cost_usd_hr": round(total_cost, 5),
        "n_nodes": len(ready_ncs),
        "balance": round(live_bal, 4),
        "fleet": fleet_desc,
        "parity_sample": parity_checks[0] if parity_checks else "n/a",
    }


def _fmt_sol(inst: Instance, sol) -> str:
    comp = sol.composition(inst.k)
    return ", ".join(f"{int(c)}x {inst.types[j].name}" for j, c in enumerate(comp) if int(c) > 0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Live Local Benchmark: Real Karpenter (kind+KWOK) vs KubeOpt")
    parser.add_argument("--catalog", default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument("--manifests-dir", default=str(PROJECT_ROOT / "datasets" / "real_manifests"))
    parser.add_argument("--cni-mode", choices=["prefix_delegation", "standard_secondary_ip"], default="prefix_delegation")
    parser.add_argument("--suites", nargs="*", help="Optional subset of suite IDs (e.g. W4_high_density_pods)")
    parser.add_argument("--iterations", type=int, default=6000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--stable-window-s", type=int, default=15)
    parser.add_argument("--out-dir", default=str(PROJECT_ROOT / "artifacts"))
    args = parser.parse_args()

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    catalog_by_type = {i["instance_type"]: i for i in catalog_doc["instances"]}

    suites = [s for s in get_real_workload_suites(Path(args.manifests_dir)) if s.suite_id != "W5b_flash_sale_hybrid_overflow"]
    suites.append(
        WorkloadSuiteSpec(
            suite_id="W6_bimodal_cpu_ram",
            title="Bimodal Compute + Memory Cluster",
            real_world_situation="Pure-compute transcoders/ML + pure-memory in-memory caches",
            provenance="Curated bimodal production mix",
            services=[
                {"name": "video-transcoder", "cpu_m": 2000, "mem_mib": 1024},
                {"name": "ml-feature-scorer", "cpu_m": 1500, "mem_mib": 1536},
                {"name": "in-memory-index", "cpu_m": 1000, "mem_mib": 10240},
                {"name": "session-cache", "cpu_m": 500, "mem_mib": 6144},
            ],
            scenario_replicas={
                "steady": {"video-transcoder": 6, "ml-feature-scorer": 6, "in-memory-index": 4, "session-cache": 4},
                "variable": {"video-transcoder": 8, "ml-feature-scorer": 8, "in-memory-index": 5, "session-cache": 6},
                "burst": {"video-transcoder": 10, "ml-feature-scorer": 10, "in-memory-index": 6, "session-cache": 8},
            },
            scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
        )
    )
    if args.suites:
        allowed = set(args.suites)
        suites = [s for s in suites if s.suite_id in allowed]

    print(f"=== Live Real-Karpenter (kind + KWOK) vs. KubeOpt Benchmark | cni_mode={args.cni_mode} ===")
    _wait_zero_kwok_nodes()

    rows: List[Dict[str, Any]] = []
    for suite in suites:
        ns = f"bench-{suite.suite_id.lower().replace('_', '-')}"[:50]
        full_inst = build_suite_instance(suite, catalog_doc, cni_mode=args.cni_mode)
        burst_sc = Scenario("burst", full_inst.scenarios[-1].members, full_inst.scenarios[-1].demand, epsilon=0.0)
        inst = Instance(full_inst.types, full_inst.workloads, (burst_sc,), daemonset_overhead=full_inst.daemonset_overhead, bandwidth_active=False, name=f"{suite.suite_id}_{args.cni_mode}")

        print(f"\n>>> [{suite.suite_id}] Deploying {burst_sc.n_pods} pods ({burst_sc.total_demand()[0]:.2f} vCPU, {burst_sc.total_demand()[1]:.2f} GiB) to live kind+KWOK...")
        try:
            _kubectl_apply_yaml(_build_k8s_deployments(ns, suite, "burst"))
            t0 = time.time()
            ready_ncs, running_pods = _wait_for_live_karpenter_stabilize(
                ns, expected_pods=burst_sc.n_pods, stable_window_s=args.stable_window_s
            )
            karp_elapsed = round(time.time() - t0, 1)
            live = _measure_live_cluster(ready_ncs, running_pods, catalog_by_type)
        finally:
            subprocess.run(["kubectl", "delete", "namespace", ns, "--ignore-not-found=true", "--wait=false"], check=False, stdout=subprocess.DEVNULL)
            _wait_zero_kwok_nodes()

        # Run KubeOpt Two-Phase SA & Naive FFD on the exact same Instance
        ffd = kubeopt.run_open_baseline(inst, "first_fit_decreasing_open")
        cfg = kubeopt.SAConfig(iterations=args.iterations, seed=args.seed)
        tp = kubeopt.two_phase_annealing(inst, cfg, eta=0.0, phase2_iterations=max(1500, args.iterations // 3), phase1_runs=2, phase2_runs=2)

        vs_karp_pct = (1.0 - float(tp.evaluation.cost) / live["cost_usd_hr"]) * 100.0 if live["cost_usd_hr"] > 0 else 0.0
        row = {
            "suite_id": suite.suite_id,
            "cni_mode": args.cni_mode,
            "pods": burst_sc.n_pods,
            "cpu_req": round(float(burst_sc.total_demand()[0]), 2),
            "ram_req_gib": round(float(burst_sc.total_demand()[1]), 2),
            "naive_ffd_usd": round(float(ffd.evaluation.cost), 5),
            "live_karpenter_usd": live["cost_usd_hr"],
            "live_karpenter_nodes": live["n_nodes"],
            "live_karpenter_bal": live["balance"],
            "live_karpenter_fleet": live["fleet"],
            "live_karpenter_settle_s": karp_elapsed,
            "kubeopt_usd": round(float(tp.evaluation.cost), 5),
            "kubeopt_nodes": int(tp.evaluation.n_nodes),
            "kubeopt_bal": round(float(tp.evaluation.worst_balance), 4),
            "kubeopt_fleet": _fmt_sol(inst, tp.solution),
            "kubeopt_vs_live_karpenter_pct": round(vs_karp_pct, 2),
            "allocatable_parity": live["parity_sample"],
        }
        rows.append(row)

        print(f"  Parity Check   : {live['parity_sample']}")
        print(f"  Real Karpenter : ${live['cost_usd_hr']:.4f}/hr | Nodes={live['n_nodes']} | Bal={live['balance']:.4f} | {live['fleet']} (settled in {karp_elapsed}s)")
        print(f"  KubeOpt 2-Phase: ${row['kubeopt_usd']:.4f}/hr | Nodes={row['kubeopt_nodes']} | Bal={row['kubeopt_bal']:.4f} | {row['kubeopt_fleet']} ({vs_karp_pct:+.2f}% vs Real Karpenter)")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"live_karpenter_kwok_report_{args.cni_mode}.csv"
    md_path = out_dir / f"live_karpenter_kwok_report_{args.cni_mode}.md"

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    md_lines = [
        f"# Live Upstream Karpenter (kind + KWOK) vs. KubeOpt Benchmark ({args.cni_mode})",
        "",
        "| Suite | Pods | Demand (vCPU / GiB) | Naive FFD ($/hr) | Real Karpenter ($/hr, Bal, Fleet) | KubeOpt 2-Phase ($/hr, Bal, Fleet) | KubeOpt vs. Real Karpenter |",
        "| :--- | :---: | :---: | :---: | :--- | :--- | :---: |",
    ]
    for r in rows:
        md_lines.append(
            f"| `{r['suite_id']}` | {r['pods']} | {r['cpu_req']} / {r['ram_req_gib']} | "
            f"${r['naive_ffd_usd']:.4f} | "
            f"**${r['live_karpenter_usd']:.4f}** (Bal={r['live_karpenter_bal']:.4f}) `{r['live_karpenter_fleet']}` | "
            f"**${r['kubeopt_usd']:.4f}** (Bal={r['kubeopt_bal']:.4f}) `{r['kubeopt_fleet']}` | "
            f"**{r['kubeopt_vs_live_karpenter_pct']:+.2f}%** |"
        )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    print(f"\n[DONE] Saved live benchmark reports:\n  CSV: {csv_path}\n  MD:  {md_path}")


if __name__ == "__main__":
    main()