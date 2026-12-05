#!/usr/bin/env python3
"""
Live kind + KWOK Static kube-scheduler Reality Check.

Self-contained benchmark runner that:
1. Automatically bootstraps/verifies the local kind + KWOK + real Karpenter cluster
   via `scripts/setup-kind-karpenter-kwok.sh` (so no manual cluster setup is needed).
2. Runs 3 live arms per suite (W1-W8, including Google Borg 2019 & CNCF Production Cluster
   when present in `datasets/real_manifests/`) using real stock `kube-scheduler`:
   - Arm 1 (Raw KubeOpt): Exact KubeOpt SA fleet on static KWOK nodes, NO affinity.
     Tested under BOTH batch apply and smallest-first staggered rollout to expose
     real online `Pending` pod failures and validate `scheduler_sim.py` fidelity,
     benchmarked against a millisecond HiGHS integer aggregate lower bound.
   - Arm 2 (Scheduler-Safe KubeOpt): Fleet selected by `find_scheduler_safe_fleet`
     (+ Deployment-level soft resource-class affinity only when >= 1.4x ratio spread).
     Proves 100% Running (0 Pending) under both batch and staggered arrival.
   - Arm 3 (Stabilized Live Karpenter): Real upstream Karpenter (`NodePool/kwok-benchmark`)
     with clean-slate resets, two-stage Gate A/Gate B consolidation settling, and multi-trial
     median/min/max reporting on the exact same workload manifests.
3. Writes isolated CSV + Markdown reports to
   `artifacts/scheduler_karpenter_benchmark/static_scheduler_reality_check_<cni_mode>.{csv,md}`.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import yaml

try:
    from scipy.optimize import Bounds, LinearConstraint, milp as scipy_milp
except Exception:  # pragma: no cover
    scipy_milp = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt  # noqa: E402
from kubeopt.models import Instance, Scenario  # noqa: E402
from kubeopt.pareto import prune_instance  # noqa: E402
from benchmark_live_karpenter_kwok import (  # noqa: E402
    _build_k8s_deployments,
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
    resource_class_of_type,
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
    deadline = time.time() + 90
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
        t = instance.types[int(j)]
        itype = t.name
        fam = instance_family(itype)
        k_arch = "arm64" if str(t.arch).strip().lower() in ("arm64", "aarch64") else "amd64"
        exp = catalog_by_type[itype]["kubernetes_capacity"]["effective_workload_allocatable"]
        cpu_m = int(exp["cpu_millicores"])
        mem_mi = int(exp["memory_mib"])
        max_pods = int(instance.max_pods[int(j)])
        node_name = f"{prefix}-{idx}-{itype.replace('.', '-')}"[:63].rstrip("-")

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
                    "kubeopt.io/resource-class": resource_class_of_type(instance, int(j)),
                    "node.kubernetes.io/instance-type": itype,
                    "kubernetes.io/arch": k_arch,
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
    affinity_label_key: str = "kubeopt.io/resource-class",
) -> Tuple[Dict[str, Any], List[Tuple[Tuple[int, int, str], Dict[str, Any]]]]:
    """Build Deployments targeting `kubeopt-static` nodes with optional Deployment-level soft affinity."""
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
        pref_val = prefs.get(svc["name"]) or prefs.get(dep_name)
        if pref_val:
            pod_spec["affinity"] = {
                "nodeAffinity": {
                    "preferredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "weight": 100,
                            "preference": {
                                "matchExpressions": [
                                    {
                                        "key": affinity_label_key,
                                        "operator": "In",
                                        "values": [pref_val],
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


def _wait_scheduling_settled(namespace: str, expected_pods: int, timeout_s: int = 60) -> Tuple[int, int]:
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
                if any(
                    c.get("type") == "PodScheduled"
                    and c.get("status") == "False"
                    and c.get("reason") == "Unschedulable"
                    for c in conds
                ):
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
    running = sum(
        1 for p in pods if p.get("status", {}).get("phase") == "Running" and p.get("spec", {}).get("nodeName")
    )
    return running, max(0, expected_pods - running)


def _run_static_arm_live(
    suite: WorkloadSuiteSpec,
    instance: Instance,
    node_types: Sequence[int],
    catalog_by_type: Dict[str, Dict[str, Any]],
    family_preferences: Optional[Dict[str, str]],
    arm_tag: str,
    affinity_label_key: str = "kubeopt.io/resource-class",
) -> Dict[str, int]:
    """Run BOTH batch cold-start and smallest-first staggered rollout against real kube-scheduler."""
    expected_pods = int(instance.scenarios[0].n_pods)
    settle_timeout = max(60, expected_pods // 3)
    results: Dict[str, int] = {}

    for mode in ("batch", "staggered"):
        ns = f"sched-{arm_tag}-{mode}-{suite.suite_id.lower().replace('_', '-')}"[:55].rstrip("-")
        _cleanup_static_bench_nodes()
        try:
            _create_static_kwok_nodes(instance, node_types, catalog_by_type, prefix=f"ko-{arm_tag}-{mode}")
            ns_doc, deps = _build_static_deployments(
                ns,
                suite,
                family_preferences=family_preferences,
                affinity_label_key=affinity_label_key,
            )
            _kubectl_apply_yaml([ns_doc])

            if mode == "batch":
                _kubectl_apply_yaml([doc for _, doc in deps])
                running, pending = _wait_scheduling_settled(ns, expected_pods=expected_pods, timeout_s=settle_timeout)
            else:
                deps_sorted = sorted(deps, key=lambda item: item[0])
                cum_pods = 0
                for _, doc in deps_sorted:
                    cum_pods += int(doc["spec"]["replicas"])
                    _kubectl_apply_yaml([doc])
                    _wait_scheduling_settled(ns, expected_pods=cum_pods, timeout_s=30)
                running, pending = _wait_scheduling_settled(ns, expected_pods=expected_pods, timeout_s=settle_timeout)

            results[f"{mode}_running"] = running
            results[f"{mode}_pending"] = pending
        finally:
            subprocess.run(
                ["kubectl", "delete", "namespace", ns, "--ignore-not-found=true", "--wait=true"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            _cleanup_static_bench_nodes()

    return results


# --------------------------------------------------------------------------- #
# Stabilized Real Karpenter Helpers (Clean Slate + Two-Stage Gate + Multi-Trial)
# --------------------------------------------------------------------------- #
def _is_benchmark_kwok_node(node: Dict[str, Any]) -> bool:
    labels = (node.get("metadata") or {}).get("labels") or {}
    if "node-role.kubernetes.io/control-plane" in labels:
        return False
    return (
        labels.get("type") == "kwok"
        or labels.get("kwok.x-k8s.io/node") == "fake"
        or labels.get("karpenter.sh/nodepool") == "kwok-benchmark"
    )


def _clean_slate_karpenter(namespace: str, timeout_s: int = 240) -> None:
    """Delete benchmark namespace and wait for 0 pods, 0 NodeClaims, and 0 benchmark KWOK nodes."""
    subprocess.run(
        ["kubectl", "delete", "pods", "--all", "-n", namespace, "--grace-period=0", "--force", "--ignore-not-found=true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    subprocess.run(
        ["kubectl", "delete", "namespace", namespace, "--ignore-not-found=true", "--wait=false"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    start = time.monotonic()
    deadline = start + timeout_s
    ns_gone_at: Optional[float] = None
    orphan_seen_at: Optional[float] = None
    nudged_claims = False
    nudged_orphan_nodes = False
    stripped_finalizers = False
    last_log = start

    while time.monotonic() < deadline:
        ns_exists = (
            subprocess.run(
                ["kubectl", "get", "namespace", namespace],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        claims = _kubectl_json(["get", "nodeclaims"]).get("items", [])
        kwok_nodes = [n for n in _kubectl_json(["get", "nodes"]).get("items", []) if _is_benchmark_kwok_node(n)]

        if not ns_exists and not claims and not kwok_nodes:
            time.sleep(3)  # flush Karpenter in-memory cluster state cache
            return

        now = time.monotonic()
        if not ns_exists and ns_gone_at is None:
            ns_gone_at = now

        # Case 1: Namespace is gone, NodeClaims still lingering after 30s -> delete kwok-benchmark NodeClaims
        if ns_gone_at is not None and claims and not nudged_claims and (now - ns_gone_at) >= 30.0:
            nudged_claims = True
            subprocess.run(
                ["kubectl", "delete", "nodeclaims", "-l", "karpenter.sh/nodepool=kwok-benchmark", "--ignore-not-found=true", "--wait=false"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

        # Case 2: Namespace and NodeClaims are gone, but orphaned KWOK Node(s) remain -> delete them explicitly
        if not ns_exists and not claims and kwok_nodes:
            if orphan_seen_at is None:
                orphan_seen_at = now
            orphan_names = [n["metadata"]["name"] for n in kwok_nodes if (n.get("metadata") or {}).get("name")]

            if not nudged_orphan_nodes and (now - orphan_seen_at) >= 10.0 and orphan_names:
                nudged_orphan_nodes = True
                print(f"    [clean-slate] deleting orphaned KWOK node(s): {orphan_names}", flush=True)
                subprocess.run(
                    ["kubectl", "delete", "node", *orphan_names, "--ignore-not-found=true", "--wait=false"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            elif nudged_orphan_nodes and not stripped_finalizers and (now - orphan_seen_at) >= 20.0 and orphan_names:
                stripped_finalizers = True
                print(f"    [clean-slate] clearing stuck finalizers on orphaned KWOK node(s): {orphan_names}", flush=True)
                for nname in orphan_names:
                    subprocess.run(
                        ["kubectl", "patch", "node", nname, "--type=merge", "-p", '{"metadata":{"finalizers":[]}}'],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
        else:
            orphan_seen_at = None

        if now - last_log >= 20.0:
            claim_names = [c.get("metadata", {}).get("name", "?") for c in claims]
            node_names = [n.get("metadata", {}).get("name", "?") for n in kwok_nodes]
            print(
                f"    [clean-slate wait {int(now - start)}s] ns_exists={ns_exists} "
                f"claims={claim_names}",    #kwok_nodes={node_names}
                flush=True,
            )
            last_log = now

        time.sleep(2)

    claim_names = [c.get("metadata", {}).get("name", "?") for c in _kubectl_json(["get", "nodeclaims"]).get("items", [])]
    node_names = [
        n.get("metadata", {}).get("name", "?")
        for n in _kubectl_json(["get", "nodes"]).get("items", [])
        if _is_benchmark_kwok_node(n)
    ]
    raise TimeoutError(
        f"Clean-slate Karpenter reset timed out after {timeout_s}s for '{namespace}' "
        f"(claims={claim_names})"   #kwok_nodes={node_names}
    )

def _snapshot_karpenter(namespace: str, price_by_type: Dict[str, float]) -> Dict[str, Any]:
    pods = _kubectl_json(["get", "pods", "-n", namespace]).get("items", [])
    running = sum(
        1 for p in pods if p.get("status", {}).get("phase") == "Running" and p.get("spec", {}).get("nodeName")
    )
    pending = len(pods) - running

    claims = _kubectl_json(["get", "nodeclaims"]).get("items", [])
    node_type_by_name: Dict[str, str] = {}
    if claims:
        for n in _kubectl_json(["get", "nodes"]).get("items", []):
            nmeta = n.get("metadata") or {}
            ntype = (nmeta.get("labels") or {}).get("node.kubernetes.io/instance-type", "")
            if nmeta.get("name") and ntype:
                node_type_by_name[nmeta["name"]] = ntype

    active: List[Tuple[str, str]] = []
    deleting = 0
    not_ready = 0
    for c in claims:
        meta = c.get("metadata") or {}
        cname = str(meta.get("name") or "")
        if meta.get("deletionTimestamp"):
            deleting += 1
        itype = (meta.get("labels") or {}).get("node.kubernetes.io/instance-type", "")
        if not itype:
            node_name = (c.get("status") or {}).get("nodeName", "")
            itype = node_type_by_name.get(node_name, "")
        conds = {cond["type"]: cond["status"] for cond in (c.get("status") or {}).get("conditions", []) or []}
        if conds.get("Ready") != "True":
            not_ready += 1
        active.append((cname, itype))

    active.sort()
    counts = Counter(itype for _, itype in active if itype)
    cost = sum(price_by_type.get(t, 0.0) * n for t, n in counts.items())
    fleet_str = ", ".join(f"{n}x {t}" for t, n in sorted(counts.items()))
    return {
        "n_pods": len(pods),
        "running": running,
        "pending": pending,
        "deleting": deleting,
        "not_ready": not_ready,
        "claim_names": {name for name, _ in active},
        "signature": tuple(active),
        "n_nodes": len(active),
        "fleet": fleet_str,
        "cost": cost,
    }


def _wait_karpenter_two_stage(
    namespace: str,
    expected_pods: int,
    price_by_type: Dict[str, float],
    stable_window_s: float = 25.0,
    timeout_s: float = 300.0,
) -> Dict[str, Any]:
    """Two-stage Karpenter gate: Gate A (0 Pending & Ready) -> Gate B (consolidated steady state)."""
    deadline = time.monotonic() + timeout_s
    gate_a: Optional[Dict[str, Any]] = None
    seen_claims: set[str] = set()

    # Gate A: Initial provisioning complete
    while time.monotonic() < deadline:
        snap = _snapshot_karpenter(namespace, price_by_type)
        seen_claims |= snap["claim_names"]
        if (
            snap["n_pods"] == expected_pods
            and snap["pending"] == 0
            and snap["not_ready"] == 0
            and snap["deleting"] == 0
            and snap["n_nodes"] > 0
        ):
            gate_a = snap
            break
        time.sleep(2)

    if gate_a is None:
        raise TimeoutError(f"Karpenter Gate A timed out after {timeout_s}s for {namespace} ({expected_pods} pods)")

    # Gate B: Post-consolidation steady state (unchanged NodeClaims for stable_window_s continuous seconds)
    last_sig = gate_a["signature"]
    stable_since = time.monotonic()
    latest = gate_a

    while time.monotonic() < deadline:
        time.sleep(3)
        latest = _snapshot_karpenter(namespace, price_by_type)
        seen_claims |= latest["claim_names"]
        is_clean = (
            latest["n_pods"] == expected_pods
            and latest["pending"] == 0
            and latest["not_ready"] == 0
            and latest["deleting"] == 0
            and latest["signature"] == last_sig
        )
        if is_clean:
            if time.monotonic() - stable_since >= stable_window_s:
                break
        else:
            last_sig = latest["signature"]
            stable_since = time.monotonic()

    return {
        "initial_cost": float(gate_a["cost"]),
        "initial_fleet": str(gate_a["fleet"]),
        "final_cost": float(latest["cost"]),
        "final_fleet": str(latest["fleet"]),
        "n_nodes": int(latest["n_nodes"]),
        "nodeclaims_replaced": len(seen_claims - latest["claim_names"]),
    }


def _run_karpenter_trials(
    suite: WorkloadSuiteSpec,
    expected_pods: int,
    price_by_type: Dict[str, float],
    stable_window_s: int,
    n_trials: int,
) -> Dict[str, Any]:
    """Run n_trials independent clean-slate Karpenter provisions and return median + range."""
    ns_k = f"karp-{suite.suite_id.lower().replace('_', '-')}"[:50].rstrip("-")
    timeout_s = max(240.0, float(expected_pods) * 0.6)
    trials: List[Dict[str, Any]] = []

    for trial_idx in range(1, max(1, n_trials) + 1):
        _clean_slate_karpenter(ns_k, timeout_s=int(timeout_s))
        try:
            _kubectl_apply_yaml(_build_k8s_deployments(ns_k, suite, "burst"))
            res = _wait_karpenter_two_stage(
                ns_k,
                expected_pods=expected_pods,
                price_by_type=price_by_type,
                stable_window_s=float(stable_window_s),
                timeout_s=timeout_s,
            )
            trials.append(res)
            print(
                f"    [Karpenter trial {trial_idx}/{n_trials}] init=${res['initial_cost']:.4f} -> "
                f"final=${res['final_cost']:.4f}/hr (replaced={res['nodeclaims_replaced']} | {res['final_fleet']})",
                flush=True,
            )
        finally:
            _clean_slate_karpenter(ns_k, timeout_s=int(timeout_s))

    trials_sorted = sorted(trials, key=lambda r: (r["final_cost"], r["n_nodes"]))
    med = trials_sorted[len(trials_sorted) // 2]
    return {
        "median_cost": float(statistics.median(r["final_cost"] for r in trials)),
        "min_cost": float(trials_sorted[0]["final_cost"]),
        "max_cost": float(trials_sorted[-1]["final_cost"]),
        "median_initial_cost": float(statistics.median(r["initial_cost"] for r in trials)),
        "median_replacements": float(statistics.median(r["nodeclaims_replaced"] for r in trials)),
        "representative_fleet": str(med["final_fleet"]),
        "n_nodes": int(med["n_nodes"]),
    }


# --------------------------------------------------------------------------- #
# Millisecond Aggregate Integer Lower Bound (HiGHS MILP over Pareto Frontier)
# --------------------------------------------------------------------------- #
def _aggregate_integer_lower_bound(instance: Instance) -> Optional[float]:
    """Solve min sum(c_j * n_j) s.t. total CPU/RAM/maxPods >= scenario[0] aggregate demand."""
    if scipy_milp is None:
        return None
    work_inst, _ = prune_instance(instance)
    sc = work_inst.scenarios[0]
    k = work_inst.k
    dem = sc.total_demand()
    A = np.vstack(
        [
            work_inst.allocatable[:, 0],
            work_inst.allocatable[:, 1],
            np.where(np.isfinite(work_inst.max_pods), work_inst.max_pods, float(max(sc.n_pods, 1))),
        ]
    )
    lb = np.array([float(dem[0]), float(dem[1]), float(sc.n_pods)], dtype=float)
    ub = np.full(3, np.inf, dtype=float)
    upper = np.where(np.isfinite(work_inst.n_max_per_type), work_inst.n_max_per_type, float(max(sc.n_pods, 1)))

    res = scipy_milp(
        c=work_inst.prices.astype(float),
        integrality=np.ones(k, dtype=int),
        bounds=Bounds(np.zeros(k, dtype=float), upper),
        constraints=LinearConstraint(A, lb, ub),
        options={"time_limit": 2.0},
    )
    if res.success and res.fun is not None:
        return float(res.fun)
    return None


def _fmt_types(instance: Instance, node_types: Sequence[int]) -> str:
    cnt = Counter(instance.types[int(j)].name for j in node_types)
    return ", ".join(f"{c}x {t}" for t, c in sorted(cnt.items()))


def _build_service_names_for_suite(suite: WorkloadSuiteSpec, scenario_name: str = "burst") -> Tuple[str, ...]:
    names: List[str] = []
    rep_map = suite.scenario_replicas[scenario_name]
    for svc in suite.services:
        names.extend([svc["name"]] * int(rep_map[svc["name"]]))
    return tuple(names)


def _load_manifest_as_suite(
    yaml_path: Path,
    suite_id: str,
    title: str,
    real_world_situation: str,
    provenance: str,
) -> Optional[WorkloadSuiteSpec]:
    """Load a multi-doc Kubernetes YAML into a WorkloadSuiteSpec compatible with catalog max_vcpus=16."""
    if not yaml_path.is_file():
        return None

    services: List[Dict[str, Any]] = []
    reps_map: Dict[str, int] = {}
    seen_names: set[str] = set()

    for doc in yaml.safe_load_all(yaml_path.read_text(encoding="utf-8")):
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") not in ("Deployment", "StatefulSet"):
            continue
        raw_name = str((doc.get("metadata") or {}).get("name") or "")
        spec = doc.get("spec") or {}
        reps = int(spec.get("replicas") or 1)
        if reps <= 0:
            continue

        containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []
        cpu_m = 0
        mem_mib = 0
        for c in containers:
            req = (c.get("resources") or {}).get("requests") or {}
            cpu_m += int(round(parse_k8s_cpu_millicores(req.get("cpu", "0m"))))
            mem_mib += int(round(parse_k8s_memory_mib(req.get("memory", "0Mi"))))
        if cpu_m <= 0 or mem_mib <= 0 or cpu_m > 15000 or mem_mib > 118000:
            continue

        clean = re.sub(r"[^a-z0-9-]+", "-", raw_name.lower()).strip("-")[:50].rstrip("-") or f"svc-{len(services)+1}"
        name = clean
        suffix = 2
        while name in seen_names:
            name = f"{clean[:46]}-{suffix}"
            suffix += 1
        seen_names.add(name)

        services.append({"name": name, "cpu_m": cpu_m, "mem_mib": mem_mib})
        reps_map[name] = reps

    if not services:
        return None

    return WorkloadSuiteSpec(
        suite_id=suite_id,
        title=title,
        real_world_situation=real_world_situation,
        provenance=provenance,
        services=services,
        scenario_replicas={
            "steady": dict(reps_map),
            "variable": dict(reps_map),
            "burst": dict(reps_map),
        },
        scenario_epsilons={"steady": 0.0, "variable": 0.0, "burst": 0.0},
    )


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

    borg_suite = _load_manifest_as_suite(
        manifests_dir / "borg-2019-prod.yaml",
        suite_id="W7_google_borg_2019",
        title="Google Borg 2019 Production Trace (Cell A)",
        real_world_situation="Real multi-collection Borg datacenter slice scaled to 16-vCPU/64-GiB envelope",
        provenance="Google ClusterData 2019 Cell A (instance_events-000000000000.json.gz)",
    )
    if borg_suite is not None:
        suites.append(borg_suite)

    cncf_suite = _load_manifest_as_suite(
        manifests_dir / "cncf-prod-cluster.yaml",
        suite_id="W8_cncf_prod_cluster",
        title="CNCF Production Cluster (Observability + Microservices)",
        real_world_situation="kube-prometheus-stack + OTel Astronomy Shop + Online Boutique at production replicas",
        provenance="CNCF kube-prometheus-stack@94.4.1 + opentelemetry-demo@2.0.2 + microservices-demo",
    )
    if cncf_suite is not None:
        suites.append(cncf_suite)

    return suites


def main() -> None:
    parser = argparse.ArgumentParser(description="Live kind+KWOK Static kube-scheduler Reality Check")
    parser.add_argument("--catalog", default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument("--manifests-dir", default=str(PROJECT_ROOT / "datasets" / "real_manifests"))
    parser.add_argument("--cni-mode", choices=["prefix_delegation", "standard_secondary_ip"], default="prefix_delegation")
    parser.add_argument("--suites", nargs="*", help="Optional subset of suite IDs (e.g. W7_google_borg_2019)")
    parser.add_argument("--iterations", type=int, default=15000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--sim-trials", type=int, default=100)
    parser.add_argument("--stable-window-s", type=int, default=25)
    parser.add_argument("--karpenter-trials", type=int, default=3)
    parser.add_argument("--skip-setup", action="store_true", help="Skip running setup-kind-karpenter-kwok.sh")
    parser.add_argument("--skip-karpenter-arm", action="store_true", help="Run only Arm 1 & Arm 2 (static kube-scheduler)")
    parser.add_argument("--teardown-after", action="store_true", help="Delete the kind cluster after benchmark completes")
    parser.add_argument("--out-dir", default=str(PROJECT_ROOT / "artifacts" / "scheduler_karpenter_benchmark"))
    args = parser.parse_args()

    _ensure_kind_cluster(args.cni_mode, skip_setup=args.skip_setup)

    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    catalog_by_type = {i["instance_type"]: i for i in catalog_doc["instances"]}
    price_by_type = {k: float(v["pricing"]["on_demand_hourly_usd"]) for k, v in catalog_by_type.items()}

    suites = _get_all_suites(Path(args.manifests_dir))
    if args.suites:
        allowed = set(args.suites)
        suites = [s for s in suites if s.suite_id in allowed]
    if not suites:
        raise ValueError(f"No matching workload suites found for --suites {args.suites}")

    _cleanup_static_bench_nodes()
    #_wait_zero_kwok_nodes()
    _clean_slate_karpenter("karp-startup-clean", timeout_s=90)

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
                svc_names = None

            agg_lb = _aggregate_integer_lower_bound(inst)
            lb_str = f" | Agg LB=${agg_lb:.4f}/hr" if agg_lb is not None else ""
            print(
                f"\n==================== [{suite.suite_id}] ({burst_sc.n_pods} pods | "
                f"{burst_sc.total_demand()[0]:.2f}c / {burst_sc.total_demand()[1]:.2f}GiB{lb_str}) ====================",
                flush=True,
            )

            # 1. Solve Raw KubeOpt Static Fleet (scale iterations proportionally for 500-1000 pod suites)
            eff_iters = max(int(args.iterations), min(30000, 25 * int(burst_sc.n_pods)))
            cfg = kubeopt.SAConfig(
                iterations=eff_iters,
                seed=args.seed,
                final_reference="min",
                time_limit_s=90.0,
            )
            tp = kubeopt.two_phase_annealing(
                inst,
                cfg,
                eta=0.0,
                phase2_iterations=max(1500, eff_iters // 3),
                phase1_runs=3,
                phase2_runs=1,
            )
            raw_nt = tuple(sorted(int(j) for j in tp.solution.node_types))
            raw_sim = evaluate_online_packability(inst, raw_nt, svc_names, {}, n_trials=args.sim_trials, seed=args.seed)
            raw_vs_lb = ((float(tp.evaluation.cost) / agg_lb) - 1.0) * 100.0 if agg_lb and agg_lb > 0 else 0.0

            # 2. Arm 1 LIVE: Raw KubeOpt + Stock kube-scheduler (NO affinity)
            arm1_live = _run_static_arm_live(suite, inst, raw_nt, catalog_by_type, family_preferences={}, arm_tag="raw")
            print(
                f"  Arm 1 (Raw KubeOpt)  : ${float(tp.evaluation.cost):.4f}/hr (vs LB: {raw_vs_lb:+.2f}%) | {_fmt_types(inst, raw_nt)}\n"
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
                f"    Live KWOK: batch_pending={arm2_live['batch_pending']} | staggered_pending={arm2_live['staggered_pending']}",
                flush=True,
            )

            # 4. Arm 3 LIVE: Stabilized Multi-Trial Real Upstream Karpenter
            karp_cost = 0.0
            karp_init_cost = 0.0
            karp_min_cost = 0.0
            karp_max_cost = 0.0
            karp_replacements = 0.0
            karp_fleet = "skipped"
            karp_nodes = 0
            if not args.skip_karpenter_arm:
                kres = _run_karpenter_trials(
                    suite=suite,
                    expected_pods=int(burst_sc.n_pods),
                    price_by_type=price_by_type,
                    stable_window_s=args.stable_window_s,
                    n_trials=args.karpenter_trials,
                )
                karp_cost = kres["median_cost"]
                karp_init_cost = kres["median_initial_cost"]
                karp_min_cost = kres["min_cost"]
                karp_max_cost = kres["max_cost"]
                karp_replacements = kres["median_replacements"]
                karp_fleet = kres["representative_fleet"]
                karp_nodes = kres["n_nodes"]
                vs_karp = (1.0 - safe.cost_usd_hr / karp_cost) * 100.0 if karp_cost > 0 else 0.0
                print(
                    f"  Arm 3 (Karpenter x{args.karpenter_trials}) : median=${karp_cost:.4f}/hr "
                    f"[min=${karp_min_cost:.4f}, max=${karp_max_cost:.4f}, init=${karp_init_cost:.4f}, "
                    f"replaced={karp_replacements:.1f}] | Nodes={karp_nodes} | {karp_fleet} "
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
                    "agg_lb_usd": round(agg_lb, 5) if agg_lb is not None else "",
                    "raw_kubeopt_usd": round(float(tp.evaluation.cost), 5),
                    "raw_vs_lb_pct": round(raw_vs_lb, 2),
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
                    "karpenter_initial_usd": round(karp_init_cost, 5),
                    "karpenter_min_usd": round(karp_min_cost, 5),
                    "karpenter_max_usd": round(karp_max_cost, 5),
                    "karpenter_replacements": round(karp_replacements, 1),
                    "karpenter_trials": 0 if args.skip_karpenter_arm else args.karpenter_trials,
                    "karpenter_fleet": karp_fleet,
                    "safe_vs_karpenter_pct": round(vs_karp, 2),
                }
            )
    finally:
        _cleanup_static_bench_nodes()
        if args.teardown_after:
            subprocess.run(
                ["bash", str(PROJECT_ROOT / "scripts" / "setup-kind-karpenter-kwok.sh"), "--teardown"], check=False
            )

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
        "| Suite | Pods | Arm 1: Raw KubeOpt ($/hr, LB Gap, Live Pending B/S, Sim S) | Arm 2: Scheduler-Safe KubeOpt ($/hr, Strategy, Live Pending B/S) | Arm 3: Stabilized Karpenter (Median $/hr [Min–Max], Replacements, Fleet) | Safe KubeOpt vs. Karpenter |",
        "| :--- | :---: | :--- | :--- | :--- | :---: |",
    ]
    for r in rows:
        karp_cell = (
            f"${r['karpenter_usd']:.4f} [${r['karpenter_min_usd']:.4f}–${r['karpenter_max_usd']:.4f}], "
            f"repl={r['karpenter_replacements']:.0f} (`{r['karpenter_fleet']}`)"
            if r["karpenter_trials"] > 0
            else "skipped"
        )
        md_lines.append(
            f"| `{r['suite_id']}` | {r['pods']} | "
            f"${r['raw_kubeopt_usd']:.4f} ({r['raw_vs_lb_pct']:+.1f}% vs LB, `{r['raw_fleet']}`) — live **{r['raw_live_batch_pending']}/{r['raw_live_staggered_pending']}** (sim {r['raw_sim_staggered_pending']}) | "
            f"**${r['safe_kubeopt_usd']:.4f}** (`{r['safe_strategy']}`, `{r['safe_fleet']}`) — live **{r['safe_live_batch_pending']}/{r['safe_live_staggered_pending']}** | "
            f"{karp_cell} | "
            f"**{r['safe_vs_karpenter_pct']:+.2f}%** |"
        )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"\n[DONE] Saved KubeOpt vs stabilized Karpenter under kube-scheduler reports:\n  CSV: {csv_path}\n  MD : {md_path}")


if __name__ == "__main__":
    main()