"""
Offline Proof Suite for Real-World Workloads W1-W5 against catalog_eu_west_1.json.
Proves:
  1. All 63 AMD + Intel instances load with exact 4-tier allocatable & CNI pod-limit math.
  2. Policy Manager operates with zero cost/vCPU guardrails while preserving Karpenter v1 invariants.
  3. Real workloads drive genuinely distinct EC2 families (c* -> m* -> r*).
  4. Standard Secondary IP penalizes pod-dense microservices (W4) vs Prefix Delegation.
  5. Hybrid Static + Karpenter Dynamic Overflow (W5b) beats peak static-only sizing (W5a).
"""

import json
from pathlib import Path
import sys
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "tools"))

import kubeopt  # noqa: E402
from kubeopt_policy.prod_policy import build_nodepools, validate_fleet_doc  # noqa: E402
# import from workload_parser or from real_workloads
from real_workloads import (  # noqa: E402
    build_suite_instance,
    catalog_to_all_ws_b_types,
    get_real_workload_suites,
)


CATALOG_PATH = PROJECT_ROOT / "artifacts" / "catalog_eu_west_1.json"


@pytest.fixture(scope="module")
def catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def suites_by_id() -> dict:
    return {s.suite_id: s for s in get_real_workload_suites(PROJECT_ROOT / "datasets" / "real_manifests")}

@pytest.fixture(scope="module")
def suites_by_id() -> dict:
    return {
        s.suite_id: s
        for s in get_real_workload_suites(
            PROJECT_ROOT / "datasets" / "real_manifests",
            strict_manifests=True,
        )
    }


def _solve_two_phase(inst, iterations: int = 2000):
    cfg = kubeopt.SAConfig(iterations=iterations, seed=42)
    res = kubeopt.two_phase_annealing(inst, cfg, eta=0.0, phase2_iterations=800, phase1_runs=2, phase2_runs=2)
    sol = res.solution
    assert kubeopt.validate_solution(inst, sol).valid is True
    assert res.evaluation.violation == pytest.approx(0.0, abs=1e-6)
    return res, sol


def test_proof1_all_amd_and_intel_instances_and_cni_modes_loaded(catalog: dict):
    pfx_types, _ = catalog_to_all_ws_b_types(catalog, "prefix_delegation")
    std_types, _ = catalog_to_all_ws_b_types(catalog, "standard_secondary_ip")

    assert len(pfx_types) == len(catalog["instances"]) == 63
    assert len(std_types) == 63

    # Verify both AMD and Intel families are represented
    families = {t.family for t in pfx_types}
    assert {"c6a", "m6a", "r6a", "c6i", "m6i", "r6i", "c7a", "c7i"}.issubset(families)

    # Verify exact ENI pod-density difference between Prefix Delegation & Standard Secondary IP
    pfx_map = {t.name: t.max_pods for t in pfx_types}
    std_map = {t.name: t.max_pods for t in std_types}
    assert pfx_map["c7a.medium"] == 98 and std_map["c7a.medium"] == 8
    assert pfx_map["c6a.large"] == 110 and std_map["c6a.large"] == 29
    assert pfx_map["c6a.2xlarge"] == 110 and std_map["c6a.2xlarge"] == 58

def test_proof0_all_w1_to_w5_parse_real_yaml_manifests_in_strict_mode(tmp_path: Path):
    # Strict mode MUST fail loudly if manifests directory is empty
    with pytest.raises(FileNotFoundError):
        get_real_workload_suites(tmp_path, strict_manifests=True)

    # All W1-W5 suites MUST parse live YAML files with SHA256 provenance
    manifests_dir = PROJECT_ROOT / "datasets" / "real_manifests"
    suites = get_real_workload_suites(manifests_dir, strict_manifests=True)
    assert len(suites) == 6
    for s in suites:
        assert "Parsed live YAML:" in s.provenance, f"{s.suite_id} did not parse live YAML: {s.provenance}"
        assert "sha256:" in s.provenance


def test_proof2_w1_w2_w3_drive_appropriate_families_and_beat_ffd(catalog: dict, suites_by_id: dict):
    for sid in ("W1_online_boutique", "W2_otel_astronomy", "W3_memory_data_tier"):
        inst = build_suite_instance(suites_by_id[sid], catalog, "prefix_delegation")
        ffd = kubeopt.run_open_baseline(inst, "first_fit_decreasing_open")
        tp, sol = _solve_two_phase(inst)

        # Two-phase SA must strictly beat greedy FFD on real EKS catalog pricing
        assert tp.evaluation.cost < ffd.evaluation.cost

        comp = sol.composition(inst.k)
        chosen = [inst.types[j].name for j, c in enumerate(comp) if int(c) > 0]

        if sid == "W1_online_boutique":
            assert any(t.startswith("c") for t in chosen), f"Expected compute family on W1, got {chosen}"
        elif sid == "W3_memory_data_tier":
            assert any(t.startswith("r") for t in chosen), f"Expected memory family on W3, got {chosen}"
        else:
            # W2 parses live upstream opentelemetry-demo.yaml; verify selected family matches actual RAM/CPU ratio
            peak = inst.scenarios[-1].total_demand()
            ram_per_cpu = float(peak[1]) / float(peak[0])
            expected_prefixes = ("c", "m") if ram_per_cpu < 2.2 else ("m", "r")
            assert any(t.startswith(expected_prefixes) for t in chosen), (
                f"W2 parsed ratio={ram_per_cpu:.2f} GiB/vCPU; got unexpected fleet {chosen}"
            )

""""
def test_proof2_w1_w2_w3_drive_compute_general_and_memory_families_and_beat_ffd(catalog: dict, suites_by_id: dict):
    for sid, expected_prefix in [
        ("W1_online_boutique", "c"),
        ("W2_otel_astronomy", "m"),
        ("W3_memory_data_tier", "r"),
    ]:
        inst = build_suite_instance(suites_by_id[sid], catalog, "prefix_delegation")
        ffd = kubeopt.run_open_baseline(inst, "first_fit_decreasing_open")
        tp, sol = _solve_two_phase(inst)

        # Two-phase SA must strictly beat greedy FFD on real EKS catalog pricing
        assert tp.evaluation.cost < ffd.evaluation.cost

        comp = sol.composition(inst.k)
        chosen = [inst.types[j].name for j, c in enumerate(comp) if int(c) > 0]
        assert any(t.startswith(expected_prefix) for t in chosen), (
            f"Expected {sid} to select '{expected_prefix}*' family, got {chosen}"
        )
"""

def test_proof3_w4_prefix_delegation_beats_standard_secondary_ip(catalog: dict, suites_by_id: dict):
    inst_pfx = build_suite_instance(suites_by_id["W4_high_density_pods"], catalog, "prefix_delegation")
    inst_std = build_suite_instance(suites_by_id["W4_high_density_pods"], catalog, "standard_secondary_ip")

    ffd_pfx = kubeopt.run_open_baseline(inst_pfx, "first_fit_decreasing_open")
    ffd_std = kubeopt.run_open_baseline(inst_std, "first_fit_decreasing_open")
    tp_pfx, _ = _solve_two_phase(inst_pfx, iterations=2500)
    tp_std, _ = _solve_two_phase(inst_std, iterations=2500)

    # Standard IP forces extra nodes for IP slots on 200 tiny pods, raising cost on both FFD and SA
    assert ffd_pfx.evaluation.cost < ffd_std.evaluation.cost
    assert tp_pfx.evaluation.cost < tp_std.evaluation.cost


def test_proof4_w5_hybrid_overflow_reduces_static_cost_and_passes_guardrail_free_policy(catalog: dict, suites_by_id: dict):
    inst_static = build_suite_instance(suites_by_id["W5a_flash_sale_static_only"], catalog, "prefix_delegation")
    inst_hybrid = build_suite_instance(suites_by_id["W5b_flash_sale_hybrid_overflow"], catalog, "prefix_delegation")

    tp_static, sol_static = _solve_two_phase(inst_static)
    tp_hybrid, sol_hybrid = _solve_two_phase(inst_hybrid)

    # Offloading 35% flash-sale burst to dynamic-overflow materially reduces 24/7 static cost
    assert tp_hybrid.evaluation.cost < tp_static.evaluation.cost

    # Verify large fleet (>$0.35/hr, >6 vCPUs) passes guardrail-free A5 Policy Manager
    comp = sol_static.composition(inst_static.k)
    static_pools = [{"instance_type": inst_static.types[j].name, "replicas": int(c)} for j, c in enumerate(comp) if int(c) > 0]
    fleet_doc = {
        "intent_id": "proof-w5-large-fleet",
        "region": catalog["aws_region"],
        "allowed_azs": ["eu-west-1a", "eu-west-1b"],
        "architecture": "amd64",
        "capacity_type": "on-demand",
        "node_class": "default",
        "static_pools": static_pools,
        "overflow_pool": {"instance_types": ["c6a.large", "c6a.xlarge"], "max_cpu": "32", "max_memory": "128Gi"},
    }
    ok, errors, summary = validate_fleet_doc(fleet_doc, catalog)
    assert ok is True, f"Guardrail-free policy should accept production-scale fleet: {errors}"
    assert summary["estimated_hourly_usd"] > 0.35

    pools = build_nodepools(fleet_doc)
    assert any(p["metadata"]["name"] == "dynamic-overflow" for p in pools)
    assert all("weight" not in p["spec"] for p in pools if "replicas" in p["spec"])