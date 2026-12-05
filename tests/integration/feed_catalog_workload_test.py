"""
Offline Integration Test: A4 Catalog -> src/kubeopt Optimizer -> A5 Karpenter NodePools.
"""

import json
from pathlib import Path
import sys
import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt_integrator  # noqa: E402
from kubeopt_policy.simple_policy import build_nodepools, validate_fleet_doc  # noqa: E402


CATALOG_PATH = PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"


@pytest.fixture(scope="module")
def catalog() -> dict:
    assert CATALOG_PATH.is_file(), f"Missing A4 catalog fixture: {CATALOG_PATH}"
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def test_a4_allocatable_matches_kubeopt_without_double_subtraction(catalog: dict):
    inst = kubeopt_integrator.build_ws_b_instance(
        catalog_doc=catalog,
        steady_app_replicas=4,
        burst_app_replicas=10,
        burst_epsilon=0.30,
    )

    assert inst.bandwidth_active is False
    assert inst.eligibility.all(), "All application workloads must be eligible on application-tier nodes"

    by_name = {i["instance_type"]: i for i in catalog["instances"]}
    for j, t in enumerate(inst.types):
        cat_item = by_name[t.name]
        expected_eff = cat_item["kubernetes_capacity"]["effective_workload_allocatable"]
        assert inst.allocatable[j, 0] == pytest.approx(expected_eff["cpu_millicores"] / 1000.0, abs=1e-6)
        assert inst.allocatable[j, 1] == pytest.approx(expected_eff["memory_mib"] / 1024.0, abs=1e-6)
        assert inst.max_pods[j] == cat_item["kubernetes_capacity"]["pod_capacity"]["effective_max_pods"]
        assert inst.prices[j] == pytest.approx(cat_item["pricing"]["on_demand_hourly_usd"], abs=1e-6)


def test_read_replicas_from_a3_summary(tmp_path: Path):
    csv_file = tmp_path / "prometheus_summary.csv"
    csv_file.write_text(
        "metric,samples,min,avg,max\n"
        "app_rps,16,0.33,20.67,26.68\n"
        "app_desired_replicas,16,5.0,5.8125,8.2\n",
        encoding="utf-8",
    )
    steady_rep, burst_rep = kubeopt_integrator.read_replicas_from_a3_summary(csv_file)
    assert steady_rep == 6
    assert burst_rep == 9


@pytest.mark.parametrize("solver", ["ffd", "sa", "two_phase"])
def test_end_to_end_solvers_to_karpenter_nodepools(tmp_path: Path, catalog: dict, solver: str):
    inst = kubeopt_integrator.build_ws_b_instance(
        catalog_doc=catalog,
        steady_app_replicas=4,
        burst_app_replicas=12,
        burst_epsilon=0.25,
    )

    fleet_doc, metrics = kubeopt_integrator.solve_and_build_fleet_doc(
        inst=inst,
        catalog_doc=catalog,
        solver=solver,
        iterations=1200,
        seed=7,
    )

    assert metrics["violation"] == pytest.approx(0.0, abs=1e-6)
    ok, errors, summary = validate_fleet_doc(fleet_doc, catalog)
    assert ok is True, f"A5 validation failed for solver '{solver}': {errors}"
    assert summary["estimated_hourly_usd"] <= 0.35

    pools = build_nodepools(fleet_doc)
    static_pools = [p for p in pools if "replicas" in p["spec"]]
    overflow_pools = [p for p in pools if p["metadata"]["name"] == "dynamic-overflow"]

    assert len(static_pools) == len(fleet_doc["static_pools"])
    assert len(overflow_pools) == 1
    assert "replicas" not in overflow_pools[0]["spec"]
    assert overflow_pools[0]["spec"]["disruption"]["consolidationPolicy"] == "WhenEmptyOrUnderutilized"

    for sp in static_pools:
        rep = int(sp["spec"]["replicas"])
        assert sp["spec"]["limits"] == {"nodes": rep + 1}
        assert "weight" not in sp["spec"]
        assert "disruption" not in sp["spec"]

    # Confirm YAML round-trip cleanly
    out_yaml = tmp_path / f"nodepools_{solver}.yaml"
    out_yaml.write_text(yaml.safe_dump_all(pools, sort_keys=False), encoding="utf-8")
    parsed = list(yaml.safe_load_all(out_yaml.read_text(encoding="utf-8")))
    assert len(parsed) == len(pools)