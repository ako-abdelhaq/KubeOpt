#!/usr/bin/env python3
"""
Refinement: Static Workloads (W1) — Zero-Drift Capacity Parity Auditor (KubeOpt Catalog vs. Live KWOK Karpenter)

Verifies three independent accuracy gates before any benchmark suite runs:
1. Static Catalog Parity (all 63 EC2 types + live ConfigMap byte parity).
2. Live Cluster DaemonSet Isolation Audit (no host DaemonSets leaking onto kwok.x-k8s.io/node=fake nodes).
3. End-to-End Live KWOK Node Probe (c6a.2xlarge by default):
     Asserts live_usable == catalog.effective_workload_allocatable within <=1 mCPU, <=1 MiB, 0 pods.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def parse_cpu_millicores(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if not s:
        return 0
    if s.endswith("n"):
        return int(round(float(s[:-1]) / 1_000_000.0))
    if s.endswith("u"):
        return int(round(float(s[:-1]) / 1_000.0))
    if s.endswith("m"):
        return int(round(float(s[:-1])))
    return int(round(float(s) * 1000.0))


def parse_memory_mib(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).strip()
    if not s:
        return 0.0
    m = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z]*)", s)
    if not m:
        raise ValueError(f"Unrecognized Kubernetes memory quantity: {val!r}")
    num = float(m.group(1))
    unit = m.group(2)
    binary = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4, "Pi": 1024**5, "Ei": 1024**6}
    decimal = {"": 1, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}
    if unit in binary:
        bytes_val = num * binary[unit]
    elif unit in decimal:
        bytes_val = num * decimal[unit]
    else:
        raise ValueError(f"Unrecognized Kubernetes memory unit {unit!r} in {val!r}")
    return bytes_val / (1024.0 ** 2)


def pod_requests_mcpu_mib(pod_spec: Dict[str, Any]) -> Tuple[int, float]:
    """Exact Kubernetes scheduling request math (regular + sidecar inits vs normal inits)."""
    reg_cpu = 0
    reg_mem = 0.0
    for c in pod_spec.get("containers", []) or []:
        req = (c.get("resources") or {}).get("requests") or {}
        reg_cpu += parse_cpu_millicores(req.get("cpu"))
        reg_mem += parse_memory_mib(req.get("memory"))

    max_init_cpu = 0
    max_init_mem = 0.0
    for ic in pod_spec.get("initContainers", []) or []:
        req = (ic.get("resources") or {}).get("requests") or {}
        ic_cpu = parse_cpu_millicores(req.get("cpu"))
        ic_mem = parse_memory_mib(req.get("memory"))
        if ic.get("restartPolicy") == "Always":
            reg_cpu += ic_cpu
            reg_mem += ic_mem
        else:
            max_init_cpu = max(max_init_cpu, ic_cpu)
            max_init_mem = max(max_init_mem, ic_mem)

    return max(reg_cpu, max_init_cpu), max(reg_mem, max_init_mem)


def kubectl(args: List[str], stdin_data: Optional[str] = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kubectl", *args],
        input=stdin_data,
        text=True,
        capture_output=True,
        check=check,
    )


def kubectl_json(args: List[str]) -> Dict[str, Any]:
    res = kubectl([*args, "-o", "json"])
    return json.loads(res.stdout)


def detect_karpenter_ns() -> str:
    res = kubectl(
        ["get", "deploy", "-A", "-l", "app.kubernetes.io/name=karpenter", "-o", "jsonpath={.items[0].metadata.namespace}"],
        check=False,
    )
    return res.stdout.strip()


def _extract_kwok_entry_resources(entry: Dict[str, Any]) -> Tuple[int, float, int, float]:
    res = entry.get("resources") or {}
    cap_cpu = parse_cpu_millicores(res.get("cpu"))
    cap_mem = parse_memory_mib(res.get("memory"))
    cap_pods = int(str(res.get("pods", "0")).strip())

    ov_cpu = 0
    ov_mem = 0.0
    overhead = entry.get("overhead") or {}
    for bucket in ("kubeReserved", "systemReserved", "evictionThreshold"):
        sub = overhead.get(bucket) or entry.get(bucket) or {}
        if isinstance(sub, dict):
            ov_cpu += parse_cpu_millicores(sub.get("cpu"))
            ov_mem += parse_memory_mib(sub.get("memory"))

    offerings = entry.get("offerings") or []
    prices = [float(o["price"]) for o in offerings if "price" in o]
    min_price = min(prices) if prices else float("nan")
    return cap_cpu - ov_cpu, cap_mem - ov_mem, cap_pods, min_price


def audit_static_catalog(
    catalog_path: Path,
    kwok_json_path: Path,
    cni_mode: str,
    check_live_cm: bool = True,
) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    kwok_disk_text = kwok_json_path.read_text(encoding="utf-8")
    kwok_items = json.loads(kwok_disk_text)
    if isinstance(kwok_items, dict) and "instanceTypes" in kwok_items:
        kwok_items = kwok_items["instanceTypes"]

    pod_key = (
        "max_pods_prefix_delegation"
        if cni_mode == "prefix_delegation"
        else "max_pods_standard_secondary_ip"
    )

    cat_by_name: Dict[str, Dict[str, Any]] = {}
    for item in catalog["instances"]:
        k8s = item["kubernetes_capacity"]
        eff = k8s.get("effective_workload_allocatable")
        if eff:
            eff_cpu = int(eff["cpu_millicores"])
            eff_mem = float(eff["memory_mib"])
        else:
            alloc = k8s["node_allocatable"]
            ds = k8s["daemonset_overhead"]
            eff_cpu = int(alloc["cpu_millicores"]) - int(ds["cpu_millicores"])
            eff_mem = float(alloc["memory_mib"]) - float(ds["memory_mib"])
        cat_by_name[item["instance_type"]] = {
            "price": float(item["pricing"]["on_demand_hourly_usd"]),
            "node_cap_cpu_m": int(k8s["node_capacity"]["cpu_millicores"]),
            "node_cap_mem_mib": float(k8s["node_capacity"]["memory_mib"]),
            "alloc_cpu_m": int(k8s["node_allocatable"]["cpu_millicores"]),
            "alloc_mem_mib": float(k8s["node_allocatable"]["memory_mib"]),
            "ds_cpu_m": int(k8s["daemonset_overhead"]["cpu_millicores"]),
            "ds_mem_mib": float(k8s["daemonset_overhead"]["memory_mib"]),
            "eff_cpu_m": eff_cpu,
            "eff_mem_mib": eff_mem,
            "max_pods": int(k8s["pod_capacity"][pod_key]),
        }

    kwok_by_name = {entry["name"]: entry for entry in kwok_items}
    errors: List[str] = []

    missing = sorted(set(cat_by_name) - set(kwok_by_name))
    extra = sorted(set(kwok_by_name) - set(cat_by_name))
    if missing:
        errors.append(f"Missing {len(missing)} catalog types in kwok_instance_types.json: {missing[:5]}")
    if extra:
        errors.append(f"Extra {len(extra)} unexpected types in kwok_instance_types.json: {extra[:5]}")

    for name, c in sorted(cat_by_name.items()):
        if name not in kwok_by_name:
            continue
        k_cpu, k_mem, k_pods, k_price = _extract_kwok_entry_resources(kwok_by_name[name])
        if abs(k_price - c["price"]) > 1e-4:
            errors.append(f"{name}: price drift kwok=${k_price:.5f} vs catalog=${c['price']:.5f}")
        if k_pods != c["max_pods"]:
            errors.append(f"{name}: pod cap drift kwok={k_pods} vs catalog({cni_mode})={c['max_pods']}")
        # Karpenter KWOK provider subtracts a built-in 100m CPU / 10Mi RAM overhead;
        # export_kwok_instance_types.py pre-compensates by (+100m, +10Mi) so live allocatable == eff.
        kwok_eff_cpu = k_cpu - 100
        kwok_eff_mem = k_mem - 10.0
        if abs(kwok_eff_cpu - c["eff_cpu_m"]) > 1:
            errors.append(
                f"{name}: CPU drift (kwok-100m)={kwok_eff_cpu}m vs catalog eff={c['eff_cpu_m']}m"
            )
        if abs(kwok_eff_mem - c["eff_mem_mib"]) > 1.0:
            errors.append(
                f"{name}: RAM drift (kwok-10Mi)={kwok_eff_mem:.1f}Mi vs catalog eff={c['eff_mem_mib']:.1f}Mi"
            )

    if check_live_cm:
        ns = detect_karpenter_ns()
        if not ns:
            errors.append("deployment/karpenter not found in current kubectl context")
        else:
            cm = kubectl_json(["get", "configmap", "kwok-instance-types", "-n", ns])
            live_text = (cm.get("data") or {}).get("instance_types.json", "")
            if live_text.strip() != kwok_disk_text.strip():
                errors.append(
                    f"Live configmap/{ns}/kwok-instance-types differs from {kwok_json_path} "
                    f"(stale ConfigMap mounted in Karpenter)"
                )

    print(f"[Gate 1] Static Catalog vs. KWOK JSON ({cni_mode}, {len(cat_by_name)} EC2 types):")
    if errors:
        for e in errors[:15]:
            print(f"  FAIL: {e}")
        return False, cat_by_name
    print(f"  PASS: All {len(cat_by_name)} EC2 types match catalog prices, effective CPU/RAM, pod limits, and live ConfigMap.")
    return True, cat_by_name


def _excludes_kwok_nodes(pod_spec: Dict[str, Any]) -> bool:
    aff = (pod_spec.get("affinity") or {}).get("nodeAffinity") or {}
    req = aff.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    terms = req.get("nodeSelectorTerms") or []
    if not terms:
        return False
    for term in terms:
        exprs = term.get("matchExpressions") or []
        blocks_live_kwok = any(
            e.get("key") == "kwok.x-k8s.io/node"
            and (e.get("operator") == "DoesNotExist" or (e.get("operator") == "NotIn" and "fake" in (e.get("values") or [])))
            for e in exprs
        )
        blocks_sim_nodepool = any(
            e.get("key") == "kubeopt.io/workload-tier"
            and (e.get("operator") == "DoesNotExist" or (e.get("operator") == "NotIn" and "application" in (e.get("values") or [])))
            for e in exprs
        )
        if not (blocks_live_kwok and blocks_sim_nodepool):
            return False
    return True

def _tolerates_app_taint(pod_spec: Dict[str, Any]) -> bool:
    for tol in pod_spec.get("tolerations") or []:
        op = tol.get("operator", "Equal")
        key = tol.get("key", "")
        val = tol.get("value", "")
        eff = tol.get("effect", "")
        if op == "Exists" and key == "" and eff in ("", "NoSchedule"):
            return True
        if key == "kubeopt.io/workload-tier" and eff in ("", "NoSchedule"):
            if op == "Exists" or val == "application":
                return True
    return False


def audit_cluster_daemonsets() -> bool:
    ds_list = kubectl_json(["get", "daemonsets", "-A"]).get("items", [])
    leaking: List[str] = []
    print(f"[Gate 2] Live Cluster DaemonSet Isolation Audit ({len(ds_list)} DaemonSets):")
    for ds in ds_list:
        ns = ds["metadata"]["namespace"]
        name = ds["metadata"]["name"]
        pod_spec = ds["spec"]["template"]["spec"]
        cpu_m, mem_mib = pod_requests_mcpu_mib(pod_spec)
        excluded = _excludes_kwok_nodes(pod_spec)
        tolerates = _tolerates_app_taint(pod_spec)
        status = "EXCLUDED (safe)" if excluded else ("NO-TOLERATION" if not tolerates else "LEAKS ONTO KWOK!")
        print(f"  - {ns}/{name}: req={cpu_m}m CPU / {mem_mib:.1f}Mi RAM | {status}")
        if (not excluded) and tolerates and (cpu_m > 0 or mem_mib > 0):
            leaking.append(f"{ns}/{name} ({cpu_m}m CPU, {mem_mib:.1f}Mi RAM)")

    if leaking:
        print(f"  FAIL: Host DaemonSets leak onto KWOK nodes and will be double-counted by Karpenter: {leaking}")
        return False
    print("  PASS: Zero non-zero host DaemonSets can schedule onto KWOK nodes.")
    return True


def probe_live_kwok_node(
    cat_by_name: Dict[str, Dict[str, Any]],
    cni_mode: str,
    probe_instance: str = "c6a.2xlarge",
    timeout_s: int = 120,
) -> bool:
    ns = "kwok-parity-probe"
    expected = cat_by_name[probe_instance]
    print(f"[Gate 3] Live KWOK Node Parity Probe (instance={probe_instance}, cni={cni_mode}):")

    probe_manifest = {
        "apiVersion": "v1",
        "kind": "List",
        "items": [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}},
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "parity-probe", "namespace": ns},
                "spec": {
                    "terminationGracePeriodSeconds": 0,
                    "nodeSelector": {
                        "kubeopt.io/workload-tier": "application",
                        "node.kubernetes.io/instance-type": probe_instance,
                    },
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
                            "name": "pause",
                            "image": "registry.k8s.io/pause:3.9",
                            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}},
                        }
                    ],
                },
            },
        ],
    }

    try:
        kubectl(["delete", "ns", ns, "--ignore-not-found", "--wait=true"], check=False)
        kubectl(["apply", "-f", "-"], stdin_data=json.dumps(probe_manifest))

        node_name: Optional[str] = None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            pod = kubectl_json(["get", "pod", "parity-probe", "-n", ns])
            phase = (pod.get("status") or {}).get("phase")
            assigned = (pod.get("spec") or {}).get("nodeName")
            if assigned and phase == "Running":
                node_name = assigned
                break
            time.sleep(2)

        if not node_name:
            raise TimeoutError(f"Probe pod did not reach Running on {probe_instance} within {timeout_s}s")

        # Allow any DaemonSet pods to bind to the new KWOK node before reading
        time.sleep(3)

        node = kubectl_json(["get", "node", node_name])
        cap = (node.get("status") or {}).get("capacity") or {}
        alloc = (node.get("status") or {}).get("allocatable") or {}

        live_cap_cpu = parse_cpu_millicores(cap.get("cpu"))
        live_cap_mem = parse_memory_mib(cap.get("memory"))
        live_cap_pods = int(str(cap.get("pods", "0")).strip())

        live_alloc_cpu = parse_cpu_millicores(alloc.get("cpu"))
        live_alloc_mem = parse_memory_mib(alloc.get("memory"))
        live_alloc_pods = int(str(alloc.get("pods", "0")).strip())

        pods_on_node = kubectl_json(
            ["get", "pods", "-A", "--field-selector", f"spec.nodeName={node_name}"]
        ).get("items", [])

        ds_cpu_live = 0
        ds_mem_live = 0.0
        ds_pod_count = 0
        ds_names: List[str] = []
        for p in pods_on_node:
            p_ns = p["metadata"]["namespace"]
            p_name = p["metadata"]["name"]
            if p_ns == ns and p_name == "parity-probe":
                continue
            rc, rm = pod_requests_mcpu_mib(p.get("spec") or {})
            ds_cpu_live += rc
            ds_mem_live += rm
            ds_pod_count += 1
            ds_names.append(f"{p_ns}/{p_name}({rc}m,{rm:.1f}Mi)")

        live_usable_cpu = live_alloc_cpu - ds_cpu_live
        live_usable_mem = live_alloc_mem - ds_mem_live
        live_usable_pods = live_alloc_pods - ds_pod_count

        delta_cpu = live_usable_cpu - expected["eff_cpu_m"]
        delta_mem = live_usable_mem - expected["eff_mem_mib"]
        delta_pods = live_usable_pods - expected["max_pods"]

        print(f"  Live KWOK Node         : {node_name}")
        print(f"  Node.status.capacity   : {live_cap_cpu} mCPU | {live_cap_mem:.2f} MiB | {live_cap_pods} pods")
        print(f"  Node.status.allocatable: {live_alloc_cpu} mCPU | {live_alloc_mem:.2f} MiB | {live_alloc_pods} pods")
        print(f"  Live DS pods on node   : {ds_pod_count} pods -> {ds_cpu_live} mCPU | {ds_mem_live:.2f} MiB | {ds_names}")
        print(f"  Live Effective Usable  : {live_usable_cpu} mCPU | {live_usable_mem:.2f} MiB | {live_usable_pods} pods")
        print(f"  KubeOpt Catalog Eff.   : {expected['eff_cpu_m']} mCPU | {expected['eff_mem_mib']:.2f} MiB | {expected['max_pods']} pods")
        print(f"  PARITY DELTA (Live-Cat): {delta_cpu:+d} mCPU | {delta_mem:+.2f} MiB | {delta_pods:+d} pods")

        ok = (abs(delta_cpu) <= 1) and (abs(delta_mem) <= 1.0) and (delta_pods == 0)
        if not ok:
            print("  FAIL: Live KWOK usable capacity does NOT match KubeOpt catalog within (<=1 mCPU, <=1 MiB, 0 pods)!")
            return False
        print("  PASS: Exact zero-drift parity confirmed on live KWOK node.")
        return True
    finally:
        kubectl(["delete", "ns", ns, "--ignore-not-found", "--grace-period=0", "--force"], check=False)
        kubectl(["delete", "nodeclaims", "--all", "--ignore-not-found", "--wait=false"], check=False)
        end = time.time() + 60
        while time.time() < end:
            ncs = kubectl_json(["get", "nodeclaims"]).get("items", [])
            nodes = kubectl_json(["get", "nodes", "-l", "kwok.x-k8s.io/node=fake"]).get("items", [])
            if not ncs and not nodes:
                break
            time.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Zero-Drift Parity Auditor: KubeOpt Catalog vs. Live KWOK Karpenter")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--kwok-json", required=True, type=Path)
    parser.add_argument("--cni-mode", required=True, choices=["prefix_delegation", "standard_secondary_ip"])
    parser.add_argument("--probe-instance", default="c6a.2xlarge")
    parser.add_argument("--static-only", action="store_true", help="Skip live cluster DaemonSet & Node probe checks")
    args = parser.parse_args()

    print("========================================================================")
    print(f" Zero-Drift Parity Audit (cni_mode={args.cni_mode})")
    print("========================================================================")

    ok1, cat_by_name = audit_static_catalog(
        args.catalog, args.kwok_json, args.cni_mode, check_live_cm=(not args.static_only)
    )
    if args.static_only:
        sys.exit(0 if ok1 else 1)

    ok2 = audit_cluster_daemonsets()
    ok3 = probe_live_kwok_node(cat_by_name, args.cni_mode, probe_instance=args.probe_instance)

    if ok1 and ok2 and ok3:
        print("=== [PASS] ZERO-DRIFT PARITY CONFIRMED (KubeOpt == Live KWOK Karpenter) ===")
        sys.exit(0)
    print("=== [FAIL] PARITY AUDIT FAILED — FIX OVERHEAD DRIFT BEFORE BENCHMARKING ===", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()