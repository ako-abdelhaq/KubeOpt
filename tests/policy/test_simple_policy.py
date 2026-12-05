"""
Offline pytest suite for Lean Milestone A5 (simple_policy.py + tools/policy_manager.py).
"""

import json
from pathlib import Path
import subprocess
import sys
import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from kubeopt_policy.simple_policy import build_nodepools, load_fleet_doc, validate_fleet_doc  # noqa: E402


CATALOG_PATH = PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"
VALID_FIXTURE = PROJECT_ROOT / "tests" / "fleet_intent" / "simple_fleet.yaml"
INVALID_FIXTURE = PROJECT_ROOT / "tests" / "fleet_intent" / "invalid_fleet.yaml"


@pytest.fixture()
def catalog() -> dict:
    if CATALOG_PATH.is_file():
        return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return {
        "aws_region": "eu-west-1",
        "instances": [
            {
                "instance_type": "c6i.large",
                "availability": {"available_azs": ["eu-west-1a", "eu-west-1b", "eu-west-1c"]},
                "hardware_capacity": {"vcpu_count": 2},
                "kubernetes_capacity": {
                    "effective_workload_allocatable": {"cpu_millicores": 1805, "memory_mib": 3050}
                },
                "pricing": {"on_demand_hourly_usd": 0.096},
            },
            {
                "instance_type": "m6i.large",
                "availability": {"available_azs": ["eu-west-1a", "eu-west-1b", "eu-west-1c"]},
                "hardware_capacity": {"vcpu_count": 2},
                "kubernetes_capacity": {
                    "effective_workload_allocatable": {"cpu_millicores": 1805, "memory_mib": 7000}
                },
                "pricing": {"on_demand_hourly_usd": 0.107},
            },
            {
                "instance_type": "m6i.xlarge",
                "availability": {"available_azs": ["eu-west-1a", "eu-west-1b"]},
                "hardware_capacity": {"vcpu_count": 4},
                "kubernetes_capacity": {
                    "effective_workload_allocatable": {"cpu_millicores": 3795, "memory_mib": 14800}
                },
                "pricing": {"on_demand_hourly_usd": 0.214},
            },
        ],
    }


def test_valid_fleet_passes_validation_and_cost_guardrails(catalog: dict):
    doc = load_fleet_doc(VALID_FIXTURE)
    ok, errors, summary = validate_fleet_doc(doc, catalog)
    assert ok is True, f"Unexpected errors: {errors}"
    assert summary["total_static_nodes"] == 2
    assert summary["total_static_vcpus"] == 4
    assert summary["estimated_hourly_usd"] <= 0.35


def test_invalid_fleet_is_rejected_with_clear_reasons(catalog: dict):
    doc = load_fleet_doc(INVALID_FIXTURE)
    ok, errors, _ = validate_fleet_doc(doc, catalog)
    assert ok is False
    joined = "\n".join(errors)
    assert "t3.large" in joined
    assert "g5.xlarge" in joined
    assert "max_vcpus" in joined
    assert "max_hourly_usd" in joined


def test_duplicate_static_pool_and_bad_az_rejected(catalog: dict):
    bad_doc = load_fleet_doc(VALID_FIXTURE)
    bad_doc["allowed_azs"] = ["eu-west-1a", "eu-west-1z"]
    bad_doc["static_pools"].append({"instance_type": "c6i.large", "replicas": 1})
    ok, errors, _ = validate_fleet_doc(bad_doc, catalog)
    assert ok is False
    joined = "\n".join(errors)
    assert "Duplicate static instance_type" in joined
    assert "eu-west-1z" in joined


def test_generated_karpenter_v1_static_and_overflow_invariants():
    doc = load_fleet_doc(VALID_FIXTURE)
    pools = build_nodepools(doc)
    by_name = {p["metadata"]["name"]: p for p in pools}

    # Expect 1 Static NodePool per instance type + 1 Dynamic Overflow NodePool
    assert set(by_name.keys()) == {"static-c6i-large", "static-m6i-large", "dynamic-overflow"}

    # Verify Static NodePool Karpenter v1 constraints
    for pool_name, expected_type in [("static-c6i-large", "c6i.large"), ("static-m6i-large", "m6i.large")]:
        p = by_name[pool_name]
        assert p["apiVersion"] == "karpenter.sh/v1"
        assert p["kind"] == "NodePool"
        assert p["spec"]["replicas"] == 1
        assert p["spec"]["limits"] == {"nodes": 2}  # ONLY limits.nodes allowed; +1 drift headroom
        assert "weight" not in p["spec"]
        assert "disruption" not in p["spec"]

        tpl_labels = p["spec"]["template"]["metadata"]["labels"]
        assert tpl_labels["kubeopt.io/workload-tier"] == "application"
        assert tpl_labels["kubeopt.io/capacity-mode"] == "static"

        reqs = {r["key"]: r["values"] for r in p["spec"]["template"]["spec"]["requirements"]}
        assert reqs["node.kubernetes.io/instance-type"] == [expected_type]
        assert reqs["karpenter.sh/capacity-type"] == ["on-demand"]
        assert reqs["kubernetes.io/arch"] == ["amd64"]
        assert reqs["topology.kubernetes.io/zone"] == ["eu-west-1a", "eu-west-1b"]

        nc_ref = p["spec"]["template"]["spec"]["nodeClassRef"]
        assert nc_ref == {"group": "karpenter.k8s.aws", "kind": "EC2NodeClass", "name": "default"}

    # Verify Dynamic Overflow NodePool constraints
    ov = by_name["dynamic-overflow"]
    assert "replicas" not in ov["spec"]
    assert ov["spec"]["disruption"]["consolidationPolicy"] == "WhenEmptyOrUnderutilized"
    assert ov["spec"]["limits"] == {"cpu": "4", "memory": "16Gi"}
    assert ov["spec"]["template"]["metadata"]["labels"]["kubeopt.io/capacity-mode"] == "overflow"


def test_cli_generates_yaml_diffs_blocks_unapproved_apply_and_saves_prev(tmp_path: Path, catalog: dict):
    cat_file = tmp_path / "catalog.json"
    cat_file.write_text(json.dumps(catalog), encoding="utf-8")
    out_file = tmp_path / "nodepools.yaml"

    # 1. Valid CLI generation
    res_ok = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "tools" / "policy_manager.py"),
         "--fleet", str(VALID_FIXTURE), "--catalog", str(cat_file), "--out-file", str(out_file), "--diff"],
        capture_output=True, text=True, check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    assert out_file.is_file()
    docs = list(yaml.safe_load_all(out_file.read_text(encoding="utf-8")))
    assert len(docs) == 3

    # 2. Invalid fixture fails with non-zero exit code
    res_bad = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "tools" / "policy_manager.py"),
         "--fleet", str(INVALID_FIXTURE), "--catalog", str(cat_file), "--out-file", str(out_file)],
        capture_output=True, text=True, check=False,
    )
    assert res_bad.returncode == 1
    assert "INVALID FLEET DOCUMENT" in res_bad.stdout

    # 3. --apply without --approve is blocked
    res_unapproved = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "tools" / "policy_manager.py"),
         "--fleet", str(VALID_FIXTURE), "--catalog", str(cat_file), "--out-file", str(out_file), "--apply"],
        capture_output=True, text=True, check=False,
    )
    assert res_unapproved.returncode == 1
    assert "BLOCKED" in res_unapproved.stdout

    # 4. Updating fleet saves previous YAML as .prev.yaml for rollback
    modified_fleet = tmp_path / "fleet_v2.yaml"
    doc_v2 = load_fleet_doc(VALID_FIXTURE)
    doc_v2["intent_id"] = "fleet-v2"
    doc_v2["static_pools"] = [{"instance_type": "c6i.large", "replicas": 2}]
    modified_fleet.write_text(yaml.safe_dump(doc_v2), encoding="utf-8")

    res_v2 = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "tools" / "policy_manager.py"),
         "--fleet", str(modified_fleet), "--catalog", str(cat_file), "--out-file", str(out_file), "--diff"],
        capture_output=True, text=True, check=False,
    )
    assert res_v2.returncode == 0
    assert (tmp_path / "nodepools.prev.yaml").is_file()
    assert "-  name: static-m6i-large" in res_v2.stdout