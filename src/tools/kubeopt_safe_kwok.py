#!/usr/bin/env python3
"""
Safe KubeOpt — Local kind / k3d + KWOK Runner.

Preflight rules:
  - If `--catalog <path>` is passed: runs 100% offline (ZERO AWS credentials required).
  - If `--catalog` is omitted: verifies AWS credentials and generates the EC2 catalog live.
  - Unless `--no-cluster-setup` is passed: verifies kind + KWOK + Karpenter is running and
    automatically runs `scripts/setup-kind-karpenter-kwok.sh` if missing.
  - With `--apply-and-verify`:
      1. Removes competing `NodePool/kwok-benchmark` if present.
      2. Applies `nodepools.yaml` and WAITS until every static node for this intent is Ready=True.
      3. Applies workloads across all target namespaces.
      4. Verifies BOTH 0 Pending pods AND 0 pods spilled onto `kubeopt.io/pool=surge`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

from safe_kubeopt_core import run_safe_kubeopt_plan, write_plan_artifacts, MIN_VCPUS  # noqa: E402


def _cluster_has_kwok_karpenter() -> bool:
    try:
        subprocess.run(
            ["kubectl", "get", "crd", "kwoknodeclasses.karpenter.kwok.sh"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        out = subprocess.check_output(
            ["kubectl", "get", "deploy", "-A", "-o", "name"], text=True, stderr=subprocess.DEVNULL
        )
        return ("kwok-controller" in out) and ("karpenter" in out)
    except Exception:
        return False


def ensure_kwok_cluster(cni_mode: str, skip_setup: bool = False) -> None:
    if skip_setup:
        return
    setup_script = PROJECT_ROOT / "scripts" / "setup-kind-karpenter-kwok.sh"
    if not setup_script.is_file():
        raise FileNotFoundError(f"Missing KWOK bootstrap script: {setup_script}")
    if _cluster_has_kwok_karpenter():
        print(f"[PREFLIGHT] Existing KWOK + Karpenter cluster detected; reloading '{cni_mode}' catalog...", flush=True)
        subprocess.run(["bash", str(setup_script), "--reload-catalog", cni_mode], check=True)
    else:
        print(f"[PREFLIGHT] KWOK + Karpenter not detected; installing via {setup_script.name}...", flush=True)
        subprocess.run(["bash", str(setup_script), "--cni-mode", cni_mode], check=True)


def _kubectl_json(args: Sequence[str]) -> dict:
    out = subprocess.check_output(["kubectl", *args, "-o", "json"], text=True)
    return json.loads(out)


def _wait_static_nodes_ready(intent_id: str, expected_nodes: int, timeout_s: int = 120) -> None:
    """Wait until all static nodes for `intent_id` reach Ready=True before deploying workloads."""
    selector = f"kubeopt.io/pool=static,kubeopt.io/intent-id={intent_id}"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        nodes = _kubectl_json(["get", "nodes", "-l", selector]).get("items", [])
        ready = sum(
            1
            for n in nodes
            if any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in (n.get("status", {}).get("conditions") or [])
            )
            and not any(
                t.get("key") == "node.kubernetes.io/not-ready"
                for t in (n.get("spec", {}).get("taints") or [])
            )
        )
        if ready >= expected_nodes:
            print(f"[READY] All {ready}/{expected_nodes} static KWOK nodes are Ready ({intent_id}).", flush=True)
            return
        time.sleep(2)
    raise TimeoutError(f"Timed out waiting for {expected_nodes} static nodes ({selector}) to become Ready")


def apply_and_verify_live(
    nodepools_path: Path,
    workloads_path: Path,
    intent_id: str,
    expected_static_nodes: int,
    expected_pods_by_ns: dict[str, int],
    timeout_s: int = 180,
) -> None:
    # 1. Remove competing dynamic benchmark NodePool if present
    subprocess.run(
        ["kubectl", "delete", "nodepool", "kwok-benchmark", "--ignore-not-found=true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    # 2. Apply NodePools and wait for static fleet to be Ready BEFORE applying workloads
    print(f"[APPLY] Applying NodePools ({nodepools_path.name})...", flush=True)
    subprocess.run(["kubectl", "apply", "-f", str(nodepools_path)], check=True)
    _wait_static_nodes_ready(intent_id, expected_static_nodes, timeout_s=min(timeout_s, 120))

    # 3. Ensure non-default namespaces exist and apply workloads
    for ns in sorted(expected_pods_by_ns.keys()):
        if ns != "default":
            subprocess.run(
                ["kubectl", "create", "namespace", ns, "--dry-run=client", "-o", "yaml"],
                check=True,
                stdout=subprocess.PIPE,
            )
            p1 = subprocess.Popen(
                ["kubectl", "create", "namespace", ns, "--dry-run=client", "-o", "yaml"],
                stdout=subprocess.PIPE,
            )
            subprocess.run(["kubectl", "apply", "-f", "-"], stdin=p1.stdout, check=True, stdout=subprocess.DEVNULL)
            p1.wait()

    print(f"[APPLY] Applying Workloads ({workloads_path})...", flush=True)
    subprocess.run(["kubectl", "apply", "-f", str(workloads_path)], check=True)

    # 4. Verify 0 Pending AND 0 pods spilled onto kubeopt.io/pool=surge across ALL namespaces
    total_expected = sum(expected_pods_by_ns.values())
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        surge_nodes = {
            n["metadata"]["name"]
            for n in _kubectl_json(["get", "nodes", "-l", "kubeopt.io/pool=surge"]).get("items", [])
        }
        running_total = 0
        spilled_to_surge = 0
        all_ns_ready = True

        for ns, exp_cnt in expected_pods_by_ns.items():
            pods = _kubectl_json(["get", "pods", "-n", ns]).get("items", [])
            ns_running = 0
            for p in pods:
                phase = p.get("status", {}).get("phase")
                node_name = p.get("spec", {}).get("nodeName")
                if phase == "Running" and node_name:
                    ns_running += 1
                    if node_name in surge_nodes:
                        spilled_to_surge += 1
            running_total += ns_running
            if ns_running < exp_cnt:
                all_ns_ready = False

        if all_ns_ready:
            if spilled_to_surge > 0:
                raise RuntimeError(
                    f"STATIC PACKING FAILURE: {spilled_to_surge}/{running_total} steady pods spilled onto "
                    f"kubeopt-surge-fallback nodes ({sorted(surge_nodes)}). Static fleet did not hold steady load."
                )
            print(
                f"[VERIFIED] Live KWOK cluster: {running_total}/{total_expected} pods Running across "
                f"{len(expected_pods_by_ns)} namespace(s), 0 Pending, 0 spilled to surge.",
                flush=True,
            )
            return
        time.sleep(3)

    raise TimeoutError(
        f"Timed out waiting for {total_expected} pods across namespaces {sorted(expected_pods_by_ns.keys())} to reach Running"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe KubeOpt — Local KWOK Planner & Verifier")
    parser.add_argument("--manifests", required=True, type=Path, help="Path to K8s manifest file or directory")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional EC2 catalog JSON (if omitted, AWS creds are required)")
    parser.add_argument("--region", default="eu-west-1", help="Target AWS region (default: eu-west-1)")
    parser.add_argument("--cni-mode", choices=["prefix_delegation", "standard_secondary_ip"], default="prefix_delegation")
    parser.add_argument("--surge-mode", choices=["karpenter-fallback", "static"], default="karpenter-fallback")
    parser.add_argument("--hpa-mode", choices=["min", "max", "ignore"], default="min")
    parser.add_argument("--node-class", default="default", help="KWOKNodeClass name (default: default)")
    parser.add_argument("--max-vcpus", type=int, default=16)
    parser.add_argument("--min-node-vcpus", type=int, default=MIN_VCPUS, help=f"Minimum vCPUs per static node (default: {MIN_VCPUS})")
    parser.add_argument("--surge-max-cpu", default=None, help="Optional CPU limit on surge fallback pool (default: uncapped)")
    parser.add_argument("--surge-max-memory", default=None, help="Optional memory limit on surge fallback pool (default: uncapped)")
    parser.add_argument("--strict-requests", action="store_true", help="Fail if any container omits CPU/RAM requests+limits")
    parser.add_argument("--ignore-custom-selectors", action="store_true", help="Warn instead of failing on custom nodeSelectors")
    parser.add_argument("--iterations", type=int, default=5000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=PROJECT_ROOT / "out" / "kubeopt-safe-kwok")
    parser.add_argument("--no-cluster-setup", action="store_true", help="Only generate files; do not start/check kind+KWOK")
    parser.add_argument("--apply-and-verify", action="store_true", help="Apply NodePools + workloads and verify 0 Pending & 0 surge spill live")
    args = parser.parse_args()

    plan = run_safe_kubeopt_plan(
        manifests_path=args.manifests,
        region=args.region,
        cni_mode=args.cni_mode,
        surge_mode=args.surge_mode,
        provider="kwok",
        node_class=args.node_class,
        catalog_path=args.catalog,
        max_vcpus=args.max_vcpus,
        min_node_vcpus=args.min_node_vcpus,
        hpa_mode=args.hpa_mode,
        strict_requests=args.strict_requests,
        ignore_custom_selectors=args.ignore_custom_selectors,
        surge_max_cpu=args.surge_max_cpu,
        surge_max_memory=args.surge_max_memory,
        iterations=args.iterations,
        seed=args.seed,
        require_aws_creds=(args.catalog is None),
    )

    ensure_kwok_cluster(args.cni_mode, skip_setup=args.no_cluster_setup)
    paths = write_plan_artifacts(plan, args.out)
    v = plan.fleet_intent["scheduler_verification"]

    if plan.warnings:
        print("\n[WARNINGS]")
        for w in plan.warnings:
            print(f"  ! {w}")

    print("\n=== Safe KubeOpt (Local KWOK) Plan Ready ===")
    print(f"  Fleet          : {[(p['instance_type'], p['replicas'], p['resource_class']) for p in plan.fleet_intent['static_pools']]}")
    print(f"  Cost           : ${v['safe_cost_usd_hr']:.4f}/hr (~${v['estimated_monthly_usd']:.2f}/mo) [raw=${v['raw_cost_usd_hr']:.4f}/hr]")
    print(f"  Scheduler Gate : strategy={v['strategy']} | rand={v['rand_success_rate']*100:.0f}% | staggered_pending={v['staggered_pending']} | surge_pending={v['surge_pending']}")
    print(f"  Catalog        : {paths['catalog']}")
    print(f"  Fleet Intent   : {paths['fleet_intent']}")
    print(f"  NodePools      : {paths['nodepools']} ({len(plan.nodepools)} manifests, KWOKNodeClass={args.node_class})")
    if paths["workloads_ready"] is not None:
        print(f"  Workloads      : {paths['workloads_ready']} (multi-class soft affinity injected)")
    else:
        print(f"  Workloads      : unchanged (apply your original '{args.manifests}' directly)")

    if args.apply_and_verify:
        target_wk = paths["workloads_ready"] or args.manifests
        expected_by_ns: dict[str, int] = {}
        for w in plan.bundle.workloads:
            expected_by_ns[w.namespace] = expected_by_ns.get(w.namespace, 0) + w.replicas
        expected_nodes = sum(int(p["replicas"]) for p in plan.fleet_intent["static_pools"])
        apply_and_verify_live(
            nodepools_path=paths["nodepools"],
            workloads_path=target_wk,
            intent_id=plan.fleet_intent["intent_id"],
            expected_static_nodes=expected_nodes,
            expected_pods_by_ns=expected_by_ns,
        )


if __name__ == "__main__":
    main()