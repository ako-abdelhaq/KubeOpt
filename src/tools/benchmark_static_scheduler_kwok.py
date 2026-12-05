#!/usr/bin/env python3
"""
Live kind + KWOK Static kube-scheduler Reality Check.

Self-contained benchmark runner that:
<<<<<<< HEAD
  1. Automatically bootstraps/verifies the local kind + KWOK + real Karpenter cluster
     via `scripts/setup-kind-karpenter-kwok.sh` (so no manual cluster setup is needed).
  2. Runs 3 live arms per suite (W1-W6) using real stock `kube-scheduler`:
       - Arm 1 (Raw KubeOpt): Exact KubeOpt SA fleet on static KWOK nodes, NO affinity.
         Tested under BOTH batch apply and smallest-first staggered rollout to expose
         real online `Pending` pod failures and validate `scheduler_sim.py` fidelity.
       - Arm 2 (Scheduler-Safe KubeOpt): Fleet selected by `find_scheduler_safe_fleet`
         (+ Deployment-level soft family affinity only when multi-family). Proves
         100% Running (0 Pending) under both batch and staggered arrival.
       - Arm 3 (Live Karpenter): Real upstream Karpenter (`NodePool/kwok-benchmark`)
         on the exact same workload manifests for apples-to-apples USD cost comparison.
  3. Writes isolated CSV + Markdown reports to `artifacts/prod/static_scheduler_reality_check_<cni_mode>.{csv,md}`
     without touching Milestone 1 reports.
=======
1. Automatically bootstraps/verifies the local kind + KWOK + real Karpenter cluster
   via `scripts/setup-kind-karpenter-kwok.sh` (so no manual cluster setup is needed).
2. Runs 3 live arms per suite (W1-W6) using real stock `kube-scheduler`:
   - Arm 1 (Raw KubeOpt): Exact KubeOpt SA fleet on static KWOK nodes, NO affinity.
     Tested under BOTH batch apply and smallest-first staggered rollout to expose
     real online `Pending` pod failures and validate `scheduler_sim.py` fidelity.
   - Arm 2 (Scheduler-Safe KubeOpt): Fleet selected by `find_scheduler_safe_fleet`
     (+ Deployment-level soft resource-class affinity only when >= 1.4x ratio spread).
     Proves 100% Running (0 Pending) under both batch and staggered arrival.
   - Arm 3 (Live Karpenter): Real upstream Karpenter (`NodePool/kwok-benchmark`)
     on the exact same workload manifests for apples-to-apples USD cost comparison.
3. Writes isolated CSV + Markdown reports to
   `artifacts/scheduler_karpenter_benchmark/static_scheduler_reality_check_<cni_mode>.{csv,md}`
   without touching Milestone 1 reports.
>>>>>>> fix/safe-kubeopt
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt  # noqa: E402
from kubeopt.models import Instance, Scenario  # noqa: E402
from benchmark_live_karpenter_kwok import (  # noqa: E402
    _build_k8s_deployments,
    _measure_live_cluster,
    _wait_for_live_karpenter_stabilize,
    _wait_zero_kwok_nodes,
)
from real_workloads import (  # noqa: E402
    WorkloadSuiteSpec,
    build_suite_instance,
    get_real_workload_suites,
    parse_k8s_cpu_millicores,
    parse_k8s_memory_mib,
)
from scheduler_sim import (  # noqa: E402
    evaluate_online_packability,
    find_scheduler_safe_fleet,
    instance_family,
<<<<<<< HEAD
=======
    resource_class_of_type,
>>>>>>> fix/safe-kubeopt
)


def _kubectl_json(args: List[str]) -> Dict[str, Any]:
    out = subprocess.check_output(["kubectl", *args, "-o", "json"], text=True)
    return json.loads(out)


def _kubectl_apply_yaml(docs: List[Dict[str, Any]]) -> None:
    payload = yaml.safe_dump_all(docs, sort_keys=False)
    subprocess.run(["kubectl", "apply", "-f", "-"], input=payload, text=True, check=True, stdout=subprocess.DEVNULL)


def _ensure_kind_cluster(cni_mode: str, skip_setup: bool = False) -> None:
    """Automatically run scripts/setup-kind-karpenter-kwok.sh so the test script is self-contained."""
    if skip_setup:
        return
    setup_script = PROJECT_ROOT / "scripts" / "setup-kind-karpenter-kwok.sh"
    if not setup_script.exists():
        raise FileNotFoundError(f"Missing cluster setup script: {setup_script}")
    print(f"=== Ensuring kind + KWOK + Karpenter cluster is ready (cni_mode={cni_mode}) ===", flush=True)
    subprocess.run(["bash", str(setup_script), "--cni-mode", cni_mode], check=True)


def _cleanup_static_bench_nodes() -> None:
    subprocess.run(
        ["kubectl", "delete", "nodes", "-l", "kubeopt.io/static-bench=true", "--ignore-not-found=true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        nodes = _kubectl_json(["get", "nodes", "-l", "kubeopt.io/static-bench=true"]).get("items", [])
        if not nodes:
            return
        time.sleep(1)


def _detect_kwok_partition_label() -> Tuple[str, str]:
    """Read --manage-nodes-with-label-selector from kwok-controller (fallback: kwok-partition=a)."""
    try:
        out = subprocess.check_output(
            ["kubectl", "get", "deploy", "kwok-controller-a", "-n", "kube-system", "-o", "json"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        dep = json.loads(out)
        args = dep["spec"]["template"]["spec"]["containers"][0].get("args", []) or []
        for arg in args:
            if arg.startswith("--manage-nodes-with-label-selector="):
                kv = arg.split("=", 1)[1].strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    return k.strip(), v.strip()
    except Exception:
        pass
    return "kwok-partition", "a"


def _create_static_kwok_nodes(
    instance: Instance,
    node_types: Sequence[int],
    catalog_by_type: Dict[str, Dict[str, Any]],
    prefix: str,
) -> List[str]:
    """Create KWOK-managed static Nodes with exact catalog allocatable CPU/RAM/pods."""
    part_key, part_val = _detect_kwok_partition_label()
    created_names: List[str] = []

    for idx, j in enumerate(node_types):
<<<<<<< HEAD
        itype = instance.types[int(j)].name
        fam = instance_family(itype)
=======
        t = instance.types[int(j)]
        itype = t.name
        fam = instance_family(itype)
        k_arch = "arm64" if str(t.arch).strip().lower() in ("arm64", "aarch64") else "amd64"
>>>>>>> fix/safe-kubeopt
        exp = catalog_by_type[itype]["kubernetes_capacity"]["effective_workload_allocatable"]
        cpu_m = int(exp["cpu_millicores"])
        mem_mi = int(exp["memory_mib"])
        max_pods = int(instance.max_pods[int(j)])
        node_name = f"{prefix}-{idx}-{itype.replace('.', '-')}"[:63]

        node_manifest = {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {
                "name": node_name,
                "annotations": {
                    "kwok.x-k8s.io/node": "fake",
                    "node.alpha.kubernetes.io/ttl": "0",
                },
                "labels": {
                    "type": "kwok",
                    "kwok.x-k8s.io/node": "fake",
                    part_key: part_val,
                    "kubeopt.io/workload-tier": "kubeopt-static",
                    "kubeopt.io/static-bench": "true",
                    "kubeopt.io/instance-family": fam,
<<<<<<< HEAD
                    "node.kubernetes.io/instance-type": itype,
                    "kubernetes.io/arch": "amd64",
=======
                    "kubeopt.io/resource-class": resource_class_of_type(instance, int(j)),
                    "node.kubernetes.io/instance-type": itype,
                    "kubernetes.io/arch": k_arch,
>>>>>>> fix/safe-kubeopt
                    "kubernetes.io/os": "linux",
                    "kubernetes.io/hostname": node_name,
                },
            },
            "spec": {
                "taints": [
                    {
                        "key": "kubeopt.io/workload-tier",
                        "value": "kubeopt-static",
                        "effect": "NoSchedule",
                    }
                ]
            },
        }
        _kubectl_apply_yaml([node_manifest])

        # 1. Wait for kwok-controller's `node-initialize` Stage to set Ready=True and clear not-ready taint
        deadline = time.time() + 25
        while time.time() < deadline:
            live = _kubectl_json(["get", "node", node_name])
            conds = live.get("status", {}).get("conditions", []) or []
            is_ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
            taints = live.get("spec", {}).get("taints", []) or []
            has_not_ready = any(t.get("key") == "node.kubernetes.io/not-ready" for t in taints)
            if is_ready and not has_not_ready:
                break
            time.sleep(0.5)
        else:
            raise TimeoutError(f"KWOK node {node_name} did not become Ready (label {part_key}={part_val})")

        # 2. Patch exact catalog capacity/allocatable AFTER node-initialize finishes
        #    (`node-heartbeat-with-lease` keeps Ready=True without overwriting allocatable/capacity)
        status_patch = {
            "status": {
                "capacity": {
                    "cpu": f"{cpu_m}m",
                    "memory": f"{mem_mi}Mi",
                    "pods": str(max_pods),
                },
                "allocatable": {
                    "cpu": f"{cpu_m}m",
                    "memory": f"{mem_mi}Mi",
                    "pods": str(max_pods),
                },
            }
        }
        subprocess.run(
            [
                "kubectl",
                "patch",
                "node",
                node_name,
                "--subresource=status",
                "--type=merge",
                "--patch",
                json.dumps(status_patch),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        # 3. Verify zero-drift allocatable parity
        live_node = _kubectl_json(["get", "node", node_name])
        alloc = live_node.get("status", {}).get("allocatable", {})
        live_c = parse_k8s_cpu_millicores(alloc.get("cpu", "0m"))
        live_m = int(round(parse_k8s_memory_mib(alloc.get("memory", "0Mi"))))
        live_p = int(alloc.get("pods", "0"))
        if abs(live_c - cpu_m) > 1 or abs(live_m - mem_mi) > 1 or live_p != max_pods:
            raise RuntimeError(
                f"Static KWOK node parity mismatch on {node_name}: "
                f"live=({live_c}m, {live_m}Mi, {live_p}p) vs expected=({cpu_m}m, {mem_mi}Mi, {max_pods}p)"
            )
        created_names.append(node_name)

    return created_names


def _build_static_deployments(
    namespace: str,
    suite: WorkloadSuiteSpec,
    family_preferences: Optional[Dict[str, str]] = None,
    scenario_name: str = "burst",
<<<<<<< HEAD
) -> Tuple[Dict[str, Any], List[Tuple[Tuple[int, int, str], Dict[str, Any]]]]:
    """Build Deployments targeting `kubeopt-static` nodes with optional Deployment-level soft family affinity."""
=======
    affinity_label_key: str = "kubeopt.io/resource-class",
) -> Tuple[Dict[str, Any], List[Tuple[Tuple[int, int, str], Dict[str, Any]]]]:
    """Build Deployments targeting `kubeopt-static` nodes with optional Deployment-level soft affinity."""
>>>>>>> fix/safe-kubeopt
    ns_doc = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}}
    rep_map = suite.scenario_replicas[scenario_name]
    prefs = family_preferences or {}
    deps: List[Tuple[Tuple[int, int, str], Dict[str, Any]]] = []

    for svc in suite.services:
        replicas = int(rep_map[svc["name"]])
        if replicas <= 0:
            continue
        dep_name = svc["name"].lower().replace("_", "-")
        pod_spec: Dict[str, Any] = {
            "nodeSelector": {"kubeopt.io/workload-tier": "kubeopt-static"},
            "terminationGracePeriodSeconds": 0,
            "tolerations": [
                {
                    "key": "kubeopt.io/workload-tier",
                    "operator": "Equal",
                    "value": "kubeopt-static",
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
        }
<<<<<<< HEAD
        pref_fam = prefs.get(svc["name"]) or prefs.get(dep_name)
        if pref_fam:
=======
        pref_val = prefs.get(svc["name"]) or prefs.get(dep_name)
        if pref_val:
>>>>>>> fix/safe-kubeopt
            pod_spec["affinity"] = {
                "nodeAffinity": {
                    "preferredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "weight": 100,
                            "preference": {
                                "matchExpressions": [
                                    {
<<<<<<< HEAD
                                        "key": "kubeopt.io/instance-family",
                                        "operator": "In",
                                        "values": [pref_fam],
=======
                                        "key": affinity_label_key,
                                        "operator": "In",
                                        "values": [pref_val],
>>>>>>> fix/safe-kubeopt
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        dep_doc = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": dep_name, "namespace": namespace},
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": dep_name}},
                "template": {
                    "metadata": {"labels": {"app": dep_name, "kubeopt.io/suite": suite.suite_id}},
                    "spec": pod_spec,
                },
            },
        }
        deps.append(((int(svc["cpu_m"]), int(svc["mem_mib"]), dep_name), dep_doc))

    return ns_doc, deps


def _wait_scheduling_settled(namespace: str, expected_pods: int, timeout_s: int = 45) -> Tuple[int, int]:
    """Wait until every pod is either Running (scheduled) or explicitly Unschedulable (Pending)."""
    deadline = time.time() + timeout_s
    last_counts = (0, expected_pods)
    stable_ticks = 0
    while time.time() < deadline:
        pods = _kubectl_json(["get", "pods", "-n", namespace]).get("items", [])
        if len(pods) < expected_pods:
            time.sleep(1)
            continue
        running = 0
        unschedulable = 0
        for p in pods:
            phase = p.get("status", {}).get("phase")
            if phase == "Running" and p.get("spec", {}).get("nodeName"):
                running += 1
            else:
                conds = p.get("status", {}).get("conditions", []) or []
<<<<<<< HEAD
                if any(c.get("type") == "PodScheduled" and c.get("status") == "False" and c.get("reason") == "Unschedulable" for c in conds):
=======
                if any(
                    c.get("type") == "PodScheduled"
                    and c.get("status") == "False"
                    and c.get("reason") == "Unschedulable"
                    for c in conds
                ):
>>>>>>> fix/safe-kubeopt
                    unschedulable += 1

        if running == expected_pods:
            return running, 0
        if running + unschedulable >= expected_pods:
            cur = (running, expected_pods - running)
            if cur == last_counts:
                stable_ticks += 1
                if stable_ticks >= 3:
                    return cur
            else:
                last_counts = cur
                stable_ticks = 0
        time.sleep(1)

    pods = _kubectl_json(["get", "pods", "-n", namespace]).get("items", [])
<<<<<<< HEAD
    running = sum(1 for p in pods if p.get("status", {}).get("phase") == "Running" and p.get("spec", {}).get("nodeName"))
=======
    running = sum(
        1 for p in pods if p.get("status", {}).get("phase") == "Running" and p.get("spec", {}).get("nodeName")
    )
>>>>>>> fix/safe-kubeopt
    return running, max(0, expected_pods - running)


def _run_static_arm_live(
    suite: WorkloadSuiteSpec,
    instance: Instance,
    node_types: Sequence[int],
    catalog_by_type: Dict[str, Dict[str, Any]],
    family_preferences: Optional[Dict[str, str]],
    arm_tag: str,
<<<<<<< HEAD
=======
    affinity_label_key: str = "kubeopt.io/resource-class",
>>>>>>> fix/safe-kubeopt
) -> Dict[str, int]:
    """Run BOTH batch cold-start and smallest-first staggered rollout against real kube-scheduler."""
    expected_pods = int(instance.scenarios[0].n_pods)
    results: Dict[str, int] = {}

    for mode in ("batch", "staggered"):
        ns = f"sched-{arm_tag}-{mode}-{suite.suite_id.lower().replace('_', '-')}"[:55]
        _cleanup_static_bench_nodes()
        try:
            _create_static_kwok_nodes(instance, node_types, catalog_by_type, prefix=f"ko-{arm_tag}-{mode}")
<<<<<<< HEAD
            ns_doc, deps = _build_static_deployments(ns, suite, family_preferences=family_preferences)
=======
            ns_doc, deps = _build_static_deployments(
                ns,
                suite,
                family_preferences=family_preferences,
                affinity_label_key=affinity_label_key,
            )
>>>>>>> fix/safe-kubeopt
            _kubectl_apply_yaml([ns_doc])

            if mode == "batch":
                _kubectl_apply_yaml([doc for _, doc in deps])
                running, pending = _wait_scheduling_settled(ns, expected_pods=expected_pods)
            else:
                # Apply Deployments one-by-one smallest-pod-first so kube-scheduler commits small pods early
                deps_sorted = sorted(deps, key=lambda item: item[0])
                cum_pods = 0
                for _, doc in deps_sorted:
                    cum_pods += int(doc["spec"]["replicas"])
                    _kubectl_apply_yaml([doc])
                    _wait_scheduling_settled(ns, expected_pods=cum_pods, timeout_s=20)
                running, pending = _wait_scheduling_settled(ns, expected_pods=expected_pods)

            results[f"{mode}_running"] = running
            results[f"{mode}_pending"] = pending
        finally:
<<<<<<< HEAD
            subprocess.run(["kubectl", "delete", "namespace", ns, "--ignore-not-found=true", "--wait=true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
=======
            subprocess.run(
                ["kubectl", "delete", "namespace", ns, "--ignore-not-found=true", "--wait=true"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
>>>>>>> fix/safe-kubeopt
            _cleanup_static_bench_nodes()

    return results


def _fmt_types(instance: Instance, node_types: Sequence[int]) -> str:
    cnt = Counter(instance.types[int(j)].name for j in node_types)
    return ", ".join(f"{c}x {t}" for t, c in sorted(cnt.items()))


def _build_service_names_for_suite(suite: WorkloadSuiteSpec, scenario_name: str = "burst") -> Tuple[str, ...]:
    names: List[str] = []
    rep_map = suite.scenario_replicas[scenario_name]
    for svc in suite.services:
        names.extend([svc["name"]] * int(rep_map[svc["name"]]))
    return tuple(names)


def _get_all_suites(manifests_dir: Path) -> List[WorkloadSuiteSpec]:
    suites = [s for s in get_real_workload_suites(manifests_dir) if s.suite_id != "W5b_flash_sale_hybrid_overflow"]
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
    return suites


def main() -> None:
    parser = argparse.ArgumentParser(description="Milestone 2.5: Live kind+KWOK Static kube-scheduler Reality Check")
    parser.add_argument("--catalog", default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument("--manifests-dir", default=str(PROJECT_ROOT / "datasets" / "real_manifests"))
    parser.add_argument("--cni-mode", choices=["prefix_delegation", "standard_secondary_ip"], default="prefix_delegation")
    parser.add_argument("--suites", nargs="*", help="Optional subset of suite IDs (e.g. W3_memory_data_tier)")
    parser.add_argument("--iterations", type=int, default=6000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--sim-trials", type=int, default=100)
    parser.add_argument("--stable-window-s", type=int, default=15)
    parser.add_argument("--skip-setup", action="store_true", help="Skip running setup-kind-karpenter-kwok.sh")
    parser.add_argument("--skip-karpenter-arm", action="store_true", help="Run only Arm 1 & Arm 2 (static kube-scheduler)")
    parser.add_argument("--teardown-after", action="store_true", help="Delete the kind cluster after benchmark completes")
    parser.add_argument("--out-dir", default=str(PROJECT_ROOT / "artifacts" / "scheduler_karpenter_benchmark"))
    args = parser.parse_args()

    _ensure_kind_cluster(args.cni_mode, skip_setup=args.skip_setup)

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    catalog_by_type = {i["instance_type"]: i for i in catalog_doc["instances"]}
    suites = _get_all_suites(Path(args.manifests_dir))
    if args.suites:
        allowed = set(args.suites)
        suites = [s for s in suites if s.suite_id in allowed]
<<<<<<< HEAD
=======
    if not suites:
        raise ValueError(f"No matching workload suites found for --suites {args.suites}")
>>>>>>> fix/safe-kubeopt

    _cleanup_static_bench_nodes()
    _wait_zero_kwok_nodes()

    rows: List[Dict[str, Any]] = []
    try:
        for suite in suites:
            full_inst = build_suite_instance(suite, catalog_doc, cni_mode=args.cni_mode)
            burst_sc = Scenario("burst", full_inst.scenarios[-1].members, full_inst.scenarios[-1].demand, epsilon=0.0)
            inst = Instance(
                full_inst.types,
                full_inst.workloads,
                (burst_sc,),
                daemonset_overhead=full_inst.daemonset_overhead,
                bandwidth_active=False,
                name=f"{suite.suite_id}_{args.cni_mode}",
            )
            svc_names = _build_service_names_for_suite(suite, "burst")
            if len(svc_names) != burst_sc.n_pods:
                svc_names = None  # fallback to workload name inference

            print(
                f"\n==================== [{suite.suite_id}] ({burst_sc.n_pods} pods | "
                f"{burst_sc.total_demand()[0]:.2f}c / {burst_sc.total_demand()[1]:.2f}GiB) ====================",
                flush=True,
            )

            # 1. Solve Raw KubeOpt Static Fleet (core annealing untouched)
            cfg = kubeopt.SAConfig(iterations=args.iterations, seed=args.seed)
            tp = kubeopt.two_phase_annealing(
                inst, cfg, eta=0.0, phase2_iterations=max(1500, args.iterations // 3), phase1_runs=2, phase2_runs=2
            )
            raw_nt = tuple(int(j) for j in tp.solution.node_types)
            raw_sim = evaluate_online_packability(inst, raw_nt, svc_names, {}, n_trials=args.sim_trials, seed=args.seed)

            # 2. Arm 1 LIVE: Raw KubeOpt + Stock kube-scheduler (NO affinity)
            arm1_live = _run_static_arm_live(suite, inst, raw_nt, catalog_by_type, family_preferences={}, arm_tag="raw")
            print(
                f"  Arm 1 (Raw KubeOpt)  : ${float(tp.evaluation.cost):.4f}/hr | {_fmt_types(inst, raw_nt)}\n"
                f"    Sim Pred : rand_succ={raw_sim.success_rate*100:.0f}% | staggered_pending={raw_sim.staggered_pending}\n"
                f"    Live KWOK: batch_pending={arm1_live['batch_pending']} | staggered_pending={arm1_live['staggered_pending']}",
                flush=True,
            )

            # 3. Find Scheduler-Safe KubeOpt Fleet + Arm 2 LIVE
            safe = find_scheduler_safe_fleet(
                inst,
                tp.solution,
                service_names=svc_names,
                sa_config=cfg,
                target_success_rate=1.0,
                require_staggered_zero=True,
                n_trials=args.sim_trials,
                seed=args.seed,
            )
            arm2_live = _run_static_arm_live(
<<<<<<< HEAD
                suite, inst, safe.node_types, catalog_by_type, family_preferences=safe.family_preferences, arm_tag="safe"
            )
            print(
                f"  Arm 2 (Safe KubeOpt) : ${safe.cost_usd_hr:.4f}/hr [{safe.strategy}] | {_fmt_types(inst, safe.node_types)}\n"
                f"    Sim Pred : rand_succ={safe.report.success_rate*100:.0f}% | staggered_pending={safe.report.staggered_pending} | fam_aff={safe.report.used_family_affinity}\n"
=======
                suite,
                inst,
                safe.node_types,
                catalog_by_type,
                family_preferences=safe.family_preferences,
                arm_tag="safe",
                affinity_label_key=safe.report.affinity_label_key,
            )
            print(
                f"  Arm 2 (Safe KubeOpt) : ${safe.cost_usd_hr:.4f}/hr [{safe.strategy}] | {_fmt_types(inst, safe.node_types)}\n"
                f"    Sim Pred : rand_succ={safe.report.success_rate*100:.0f}% | staggered_pending={safe.report.staggered_pending} | "
                f"aff={safe.report.used_family_affinity} ({safe.report.affinity_label_key})\n"
>>>>>>> fix/safe-kubeopt
                f"    Live KWOK: batch_pending={arm2_live['batch_pending']} | staggered_pending={arm2_live['staggered_pending']}",
                flush=True,
            )

            # 4. Arm 3 LIVE: Real Upstream Karpenter
            karp_cost = 0.0
            karp_fleet = "skipped"
            karp_nodes = 0
            if not args.skip_karpenter_arm:
                ns_k = f"karp-{suite.suite_id.lower().replace('_', '-')}"[:50]
                try:
                    _kubectl_apply_yaml(_build_k8s_deployments(ns_k, suite, "burst"))
                    ready_ncs, running_pods = _wait_for_live_karpenter_stabilize(
                        ns_k, expected_pods=burst_sc.n_pods, stable_window_s=args.stable_window_s
                    )
                    live = _measure_live_cluster(ready_ncs, running_pods, catalog_by_type)
                    karp_cost = float(live["cost_usd_hr"])
                    karp_fleet = str(live["fleet"])
                    karp_nodes = int(live["n_nodes"])
                finally:
<<<<<<< HEAD
                    subprocess.run(["kubectl", "delete", "namespace", ns_k, "--ignore-not-found=true", "--wait=false"], stdout=subprocess.DEVNULL, check=False)
=======
                    subprocess.run(
                        ["kubectl", "delete", "namespace", ns_k, "--ignore-not-found=true", "--wait=false"],
                        stdout=subprocess.DEVNULL,
                        check=False,
                    )
>>>>>>> fix/safe-kubeopt
                    _wait_zero_kwok_nodes()
                vs_karp = (1.0 - safe.cost_usd_hr / karp_cost) * 100.0 if karp_cost > 0 else 0.0
                print(
                    f"  Arm 3 (Karpenter)    : ${karp_cost:.4f}/hr | Nodes={karp_nodes} | {karp_fleet} "
                    f"(Safe KubeOpt vs Karpenter: {vs_karp:+.2f}%)",
                    flush=True,
                )
            else:
                vs_karp = 0.0

            rows.append(
                {
                    "suite_id": suite.suite_id,
                    "cni_mode": args.cni_mode,
                    "pods": burst_sc.n_pods,
                    "raw_kubeopt_usd": round(float(tp.evaluation.cost), 5),
                    "raw_fleet": _fmt_types(inst, raw_nt),
                    "raw_sim_rand_succ_pct": round(raw_sim.success_rate * 100.0, 1),
                    "raw_sim_staggered_pending": raw_sim.staggered_pending,
                    "raw_live_batch_pending": arm1_live["batch_pending"],
                    "raw_live_staggered_pending": arm1_live["staggered_pending"],
                    "safe_kubeopt_usd": round(safe.cost_usd_hr, 5),
                    "safe_strategy": safe.strategy,
                    "safe_fleet": _fmt_types(inst, safe.node_types),
                    "safe_sim_rand_succ_pct": round(safe.report.success_rate * 100.0, 1),
                    "safe_live_batch_pending": arm2_live["batch_pending"],
                    "safe_live_staggered_pending": arm2_live["staggered_pending"],
                    "karpenter_usd": round(karp_cost, 5),
                    "karpenter_fleet": karp_fleet,
                    "safe_vs_karpenter_pct": round(vs_karp, 2),
                }
            )
    finally:
        _cleanup_static_bench_nodes()
        if args.teardown_after:
<<<<<<< HEAD
            subprocess.run(["bash", str(PROJECT_ROOT / "scripts" / "setup-kind-karpenter-kwok.sh"), "--teardown"], check=False)
=======
            subprocess.run(
                ["bash", str(PROJECT_ROOT / "scripts" / "setup-kind-karpenter-kwok.sh"), "--teardown"], check=False
            )
>>>>>>> fix/safe-kubeopt

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"static_scheduler_reality_check_{args.cni_mode}.csv"
    md_path = out_dir / f"static_scheduler_reality_check_{args.cni_mode}.md"

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    md_lines = [
        f"# Live kind + KWOK Static `kube-scheduler` Reality Check ({args.cni_mode})",
        "",
        "| Suite | Pods | Arm 1: Raw KubeOpt ($/hr, Live Pending B/S, Sim S) | Arm 2: Scheduler-Safe KubeOpt ($/hr, Strategy, Live Pending B/S) | Arm 3: Real Karpenter ($/hr, Fleet) | Safe KubeOpt vs. Karpenter |",
        "| :--- | :---: | :--- | :--- | :--- | :---: |",
    ]
    for r in rows:
        md_lines.append(
            f"| `{r['suite_id']}` | {r['pods']} | "
            f"${r['raw_kubeopt_usd']:.4f} (`{r['raw_fleet']}`) — live **{r['raw_live_batch_pending']}/{r['raw_live_staggered_pending']}** (sim {r['raw_sim_staggered_pending']}) | "
            f"**${r['safe_kubeopt_usd']:.4f}** (`{r['safe_strategy']}`, `{r['safe_fleet']}`) — live **{r['safe_live_batch_pending']}/{r['safe_live_staggered_pending']}** | "
            f"${r['karpenter_usd']:.4f} (`{r['karpenter_fleet']}`) | "
            f"**{r['safe_vs_karpenter_pct']:+.2f}%** |"
        )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
<<<<<<< HEAD
    print(f"\n[DONE] Saved Milestone 2.5 reports:\n  CSV: {csv_path}\n  MD : {md_path}")
=======
    print(f"\n[DONE] Saved KubeOpt vs raw Karpenter under kube-scheduler reports:\n  CSV: {csv_path}\n  MD : {md_path}")
>>>>>>> fix/safe-kubeopt


if __name__ == "__main__":
    main()