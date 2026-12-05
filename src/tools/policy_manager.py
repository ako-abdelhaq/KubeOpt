#!/usr/bin/env python3
"""
Lean KubeOpt Karpenter NodePool Generator & Policy CLI (Milestone A5).
"""

import argparse
import difflib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from kubeopt_policy.simple_policy import build_nodepools, load_fleet_doc, validate_fleet_doc  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="KubeOpt Lean Karpenter NodePool Generator")
    parser.add_argument("--fleet", help="Path to declarative fleet YAML/JSON")
    parser.add_argument("--catalog", default=str(PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"))
    parser.add_argument("--out-file", default=str(PROJECT_ROOT / "manifests" / "generated" / "nodepools.yaml"))
    parser.add_argument("--diff", action="store_true", help="Print diff against existing generated file")
    parser.add_argument("--dry-run", action="store_true", help="Validate generated YAML with kubectl --dry-run=server")
    parser.add_argument("--apply", action="store_true", help="Apply generated NodePools to EKS via kubectl")
    parser.add_argument("--rollback", action="store_true", help="Restore previous nodepools.prev.yaml via kubectl")
    parser.add_argument("--approve", action="store_true", help="Required confirmation flag for --apply or --rollback")
    args = parser.parse_args()

    out_path = Path(args.out_file)
    prev_path = out_path.with_suffix(".prev.yaml")

    # Handle simple rollback to previous generated file
    if args.rollback:
        if not prev_path.is_file():
            print(f"ERROR: No previous manifest found at {prev_path}")
            sys.exit(1)
        if not args.approve:
            print("BLOCKED: Rollback requires --approve flag.")
            sys.exit(1)
        cmd = ["kubectl", "apply", "-f", str(prev_path)]
        if args.dry_run:
            cmd.append("--dry-run=server")
        subprocess.run(cmd, check=True)
        print(f"[OK] Rolled back using {prev_path}")
        return

    if not args.fleet:
        parser.error("--fleet is required unless using --rollback")

    fleet_doc = load_fleet_doc(Path(args.fleet))
    catalog_doc = json.loads(Path(args.catalog).read_text(encoding="utf-8"))

    ok, errors, summary = validate_fleet_doc(fleet_doc, catalog_doc)
    if not ok:
        print("INVALID FLEET DOCUMENT:")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)

    pools = build_nodepools(fleet_doc)
    rendered_yaml = yaml.safe_dump_all(pools, sort_keys=False)

    if args.diff:
        old_text = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        diff = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                rendered_yaml.splitlines(keepends=True),
                fromfile=str(out_path) if old_text else "/dev/null",
                tofile="generated_nodepools.yaml",
            )
        )
        print(diff if diff else "[No diff: generated YAML is identical to existing file]")

    # Enforce approval gate before any cluster mutation
    if args.apply and not args.dry_run and not args.approve:
        print("BLOCKED: --apply requires --approve to prevent accidental infrastructure changes.")
        sys.exit(1)

    # Save previous generated manifest for 1-step rollback before overwriting
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.is_file() and out_path.read_text(encoding="utf-8") != rendered_yaml:
        shutil.copy2(out_path, prev_path)

    out_path.write_text(rendered_yaml, encoding="utf-8")
    print(
        f"[OK] Generated {len(pools)} NodePools for '{summary['intent_id']}' -> {out_path}\n"
        f"     Static Nodes: {summary['total_static_nodes']} ({summary['total_static_vcpus']} vCPUs) | "
        f"Allocatable: {summary['total_allocatable_cpu_m']}m CPU, {summary['total_allocatable_memory_mib']} MiB RAM | "
        f"Est. Static Cost: ${summary['estimated_hourly_usd']:.4f}/hr"
    )

    if args.dry_run and not args.apply:
        subprocess.run(["kubectl", "apply", "--dry-run=server", "-f", str(out_path)], check=True)
        print("[OK] Kubernetes server-side dry-run passed.")
    elif args.apply:
        cmd = ["kubectl", "apply", "-f", str(out_path)]
        if args.dry_run:
            cmd.append("--dry-run=server")
        subprocess.run(cmd, check=True)
        print("[OK] NodePools applied to cluster.")


if __name__ == "__main__":
    main()