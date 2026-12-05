#!/usr/bin/env python3
"""
Safe KubeOpt — Production AWS EKS Runner.

Preflight rules:
  - Valid AWS credentials (sts:GetCallerIdentity) are ALWAYS mandatory, even when `--catalog` is passed.
  - Validates the generated fleet against regional AZ availability and catalog integrity.
  - Emits `catalog_<region>.json`, `fleet_intent.yaml`, `nodepools.yaml` (EC2NodeClass),
    and `workloads_ready.yaml` (only if multi-class affinity is required).
  - Never auto-mutates production; optional `--check-cluster` verifies EKS & EC2NodeClass read-only.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
from typing import List

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

from safe_kubeopt_core import (  # noqa: E402
    run_safe_kubeopt_plan,
    verify_aws_credentials,
    write_plan_artifacts,
    MIN_VCPUS,
)


def _validate_aws_fleet(fleet_intent: dict, catalog_doc: dict) -> List[str]:
    """Verify every static & overflow instance type exists in catalog and requested AZs."""
    errors: List[str] = []
    cat_map = {item["instance_type"]: item for item in catalog_doc.get("instances", [])}
    allowed_azs = list(fleet_intent.get("allowed_azs") or [])
    if not allowed_azs:
        errors.append("allowed_azs must be non-empty")

    for pool in fleet_intent.get("static_pools", []):
        itype = pool["instance_type"]
        if itype not in cat_map:
            errors.append(f"Static instance_type '{itype}' not found in catalog")
            continue
        offered = set(cat_map[itype]["availability"]["available_azs"])
        missing = [az for az in allowed_azs if az not in offered]
        if missing:
            errors.append(f"Static instance_type '{itype}' not offered in AZs {missing}")

    overflow = fleet_intent.get("overflow_pool")
    if overflow:
        for itype in overflow.get("instance_types", []):
            if itype not in cat_map:
                errors.append(f"Overflow instance_type '{itype}' not found in catalog")
    return errors


def _check_eks_cluster_readonly(node_class: str) -> None:
    """Read-only preflight verifying kubectl connectivity and EC2NodeClass existence."""
    subprocess.run(["kubectl", "cluster-info"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["kubectl", "get", "ec2nodeclass", node_class], check=True, stdout=subprocess.DEVNULL)
    print(f"[PREFLIGHT] Verified EKS connectivity and EC2NodeClass/{node_class}.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe KubeOpt — Production AWS EKS Planner")
    parser.add_argument("--manifests", required=True, type=Path, help="Path to K8s manifest file or directory")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional cached regional catalog JSON (AWS creds still mandatory)")
    parser.add_argument("--region", default="eu-west-1", help="Target AWS region (default: eu-west-1)")
    parser.add_argument("--cni-mode", choices=["prefix_delegation", "standard_secondary_ip"], default="prefix_delegation")
    parser.add_argument("--surge-mode", choices=["karpenter-fallback", "static"], default="karpenter-fallback")
    parser.add_argument("--hpa-mode", choices=["min", "max", "ignore"], default="min")
    parser.add_argument("--node-class", default="default", help="Production EC2NodeClass name (default: default)")
    parser.add_argument("--max-vcpus", type=int, default=16)
    parser.add_argument("--min-node-vcpus", type=int, default=MIN_VCPUS, help=f"Minimum vCPUs per static node (default: {MIN_VCPUS})")
    parser.add_argument("--surge-max-cpu", default=None, help="Optional CPU limit on surge fallback pool (default: uncapped)")
    parser.add_argument("--surge-max-memory", default=None, help="Optional memory limit on surge fallback pool (default: uncapped)")
    parser.add_argument("--strict-requests", action="store_true", help="Fail if any container omits CPU/RAM requests+limits")
    parser.add_argument("--ignore-custom-selectors", action="store_true", help="Warn instead of failing on custom nodeSelectors")
    parser.add_argument("--iterations", type=int, default=6000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=PROJECT_ROOT / "out" / "kubeopt-safe-aws")
    parser.add_argument("--check-cluster", action="store_true", help="Read-only check for kubectl & EC2NodeClass")
    args = parser.parse_args()

    ident = verify_aws_credentials()
    print(f"[PREFLIGHT] AWS identity verified: {ident.get('Arn', ident.get('Account', 'ok'))}", flush=True)

    if args.check_cluster:
        _check_eks_cluster_readonly(args.node_class)

    plan = run_safe_kubeopt_plan(
        manifests_path=args.manifests,
        region=args.region,
        cni_mode=args.cni_mode,
        surge_mode=args.surge_mode,
        provider="eks",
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
        require_aws_creds=True,
    )

    errs = _validate_aws_fleet(plan.fleet_intent, plan.catalog_doc)
    if errs:
        print("PRODUCTION VALIDATION FAILED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)

    paths = write_plan_artifacts(plan, args.out)
    v = plan.fleet_intent["scheduler_verification"]

    if plan.warnings:
        print("\n[WARNINGS]")
        for w in plan.warnings:
            print(f"  ! {w}")

    print("\n=== Safe KubeOpt (Production AWS EKS) Plan Ready ===")
    print(f"  Region / CNI   : {plan.region} / {plan.cni_mode} | Surge: {plan.surge_mode} | HPA: {args.hpa_mode}")
    print(f"  Fleet          : {[(p['instance_type'], p['replicas'], p['architecture'], p['resource_class']) for p in plan.fleet_intent['static_pools']]}")
    print(f"  Cost           : ${v['safe_cost_usd_hr']:.4f}/hr (~${v['estimated_monthly_usd']:.2f}/mo) [raw=${v['raw_cost_usd_hr']:.4f}/hr]")
    print(f"  Scheduler Gate : strategy={v['strategy']} | rand={v['rand_success_rate']*100:.0f}% | staggered_pending={v['staggered_pending']} | surge_pending={v['surge_pending']}")
    print(f"  Catalog        : {paths['catalog']}")
    print(f"  Fleet Intent   : {paths['fleet_intent']}")
    print(f"  NodePools      : {paths['nodepools']} ({len(plan.nodepools)} manifests, EC2NodeClass={args.node_class})")
    if paths["workloads_ready"] is not None:
        print(f"  Workloads      : {paths['workloads_ready']} (multi-class soft affinity injected)")
        wk_apply = str(paths["workloads_ready"])
    else:
        print(f"  Workloads      : unchanged (apply your original '{args.manifests}' directly)")
        wk_apply = str(args.manifests)

    intent_id = plan.fleet_intent["intent_id"]
    print("\n--- Production Apply Order (Make-Before-Break) ---")
    print(f"  1. kubectl apply -f {paths['nodepools']}")
    print(f"  2. kubectl wait --for=condition=Ready node -l kubeopt.io/pool=static,kubeopt.io/intent-id={intent_id} --timeout=5m")
    print(f"  3. kubectl apply -f {wk_apply}")


if __name__ == "__main__":
    main()