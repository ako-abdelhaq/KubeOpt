from __future__ import annotations

<<<<<<< HEAD
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "tools"))

import kubeopt
from kubeopt.models import Instance, InstanceType, Scenario, Workload
from scheduler_sim import (
    derive_family_preferences,
=======
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "tools"))

import numpy as np
import kubeopt
from kubeopt.models import Instance, InstanceType, Reservation, Scenario, Workload
from kubeopt.solution import Solution
from scheduler_sim import (
    derive_resource_class_preferences,
>>>>>>> fix/safe-kubeopt
    evaluate_online_packability,
    find_scheduler_safe_fleet,
)

<<<<<<< HEAD

def _w3_like_instance() -> tuple[Instance, tuple[str, ...]]:
    """Constructs the exact tight heterogeneous W3 packing scenario (23.0c / 141.0 GiB)."""
    types = (
        InstanceType("c6a.large", 0.08208, 1.805, 2.98, max_pods=29),
        InstanceType("m6a.large", 0.09630, 1.805, 6.52, max_pods=29),
        InstanceType("m6a.2xlarge", 0.38520, 7.785, 29.63, max_pods=58),
        InstanceType("r6a.2xlarge", 0.50760, 7.785, 60.45, max_pods=58),
        InstanceType("r6a.4xlarge", 1.01520, 15.765, 121.52, max_pods=110),
    )
    ws = (
        tuple(Workload(f"heavy-{i}", 1.0, 8.0) for i in range(10))
        + tuple(Workload(f"med-{i}", 1.0, 6.0) for i in range(4))
        + tuple(Workload(f"mid-{i}", 0.5, 4.0) for i in range(8))
        + tuple(Workload(f"cpu-{i}", 0.5, 0.5) for i in range(10))
    )
    sc = Scenario.from_base_requests("burst", ws, range(len(ws)), 0.0)
    inst = Instance(types=types, workloads=ws, scenarios=(sc,), name="w3_unit")
    svc_names = tuple(["heavy"] * 10 + ["med"] * 4 + ["mid"] * 8 + ["cpu"] * 10)
    return inst, svc_names


def test_raw_tight_w3_fails_under_stock_kube_scheduler():
    inst, svcs = _w3_like_instance()
    # 1x m6a.2xlarge (idx 2) + 1x r6a.4xlarge (idx 4) = $1.4004/hr
    rep = evaluate_online_packability(inst, (2, 4), svcs, family_preferences={}, n_trials=60, seed=0)
    assert rep.success_rate < 0.8
    assert rep.staggered_pending >= 1


def test_family_preferences_empty_for_single_family_and_deployment_scoped_for_multi():
    inst, svcs = _w3_like_instance()
    sol_single = kubeopt.place_all(inst, (3, 4), "ffd")  # r6a.2xl + r6a.4xl
    assert derive_family_preferences(inst, sol_single, svcs) == {}

    sol_multi = kubeopt.place_all(inst, (2, 4), "ffd")   # m6a.2xl + r6a.4xl
    prefs = derive_family_preferences(inst, sol_multi, svcs)
    assert set(prefs.keys()).issubset({"heavy", "med", "mid", "cpu"})
    assert len(prefs) > 0


def test_find_scheduler_safe_fleet_upgrades_brittle_w3_to_100pct_packable():
    inst, svcs = _w3_like_instance()
    # Start from the brittle $1.4004/hr fleet (m6a.2xl + r6a.4xl)
    sol_raw = kubeopt.place_all(inst, (4, 2), "ffd")
    safe = find_scheduler_safe_fleet(
        inst,
        sol_raw,
        service_names=svcs,
        sa_config=kubeopt.SAConfig(iterations=1500, seed=0),
        target_success_rate=1.0,
        require_staggered_zero=True,
        n_trials=60,
        seed=0,
    )
    assert safe.report.success_rate == pytest.approx(1.0)
    assert safe.report.staggered_pending == 0


def test_already_safe_single_node_fleet_pays_zero_penalty():
    types = (
        InstanceType("c6a.2xlarge", 0.32832, 7.785, 14.22, max_pods=58),
        InstanceType("c6a.4xlarge", 0.65664, 15.765, 29.07, max_pods=110),
    )
    ws = tuple(Workload(f"api-{i}", 0.5, 1.0) for i in range(12))
    sc = Scenario.from_base_requests("burst", ws, range(len(ws)), 0.0)
    inst = Instance(types=types, workloads=ws, scenarios=(sc,), name="single_node")
    sol = kubeopt.place_all(inst, (0,), "ffd")
    safe = find_scheduler_safe_fleet(inst, sol, n_trials=40, seed=0)
    assert safe.node_types == (0,)
    assert safe.cost_usd_hr == pytest.approx(0.32832)
    assert safe.report.success_rate == pytest.approx(1.0)
    assert safe.report.staggered_pending == 0
=======
def _exact_tight_solution(inst: Instance) -> Solution:
    """Mathematically verified 0-violation offline packing for (c-xlarge, b-xlarge, b-xlarge)."""
    idx = {t.name: i for i, t in enumerate(inst.types)}
    node_types = np.array([idx["c-xlarge"], idx["b-xlarge"], idx["b-xlarge"]], dtype=np.int64)
    assignment = np.array(
        [0] * 6 + [1] * 2 + [2] * 2   # 10x worker  (2.0c,  1.0G)
        + [1] * 5 + [2] * 5           # 10x scorer  (1.5c,  1.5G)
        + [0] * 1 + [1] * 3 + [2] * 2 #  6x index   (1.0c, 10.0G)
        + [0] * 2 + [1] * 2 + [2] * 4,#  8x cache   (0.5c,  6.0G)
        dtype=np.int64,
    )
    return Solution(node_types=node_types, assignments=(assignment,))





def _make_synthetic_bimodal_instance() -> Instance:
    """Synthetic multi-class catalog + bimodal workload (zero vendor/SKU hardcoding)."""
    types = (
        InstanceType("c-small",  0.08,  2.0,   4.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=1.0), arch="x86_64", family="fam-c", max_pods=110),
        InstanceType("c-xlarge", 0.65, 16.0,  32.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=3.0), arch="x86_64", family="fam-c", max_pods=110),
        InstanceType("b-small",  0.10,  2.0,   8.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=1.4), arch="x86_64", family="fam-b", max_pods=110),
        InstanceType("b-xlarge", 0.77, 16.0,  64.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=4.0), arch="x86_64", family="fam-b", max_pods=110),
        InstanceType("m-xlarge", 1.00, 16.0, 128.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=6.0), arch="x86_64", family="fam-m", max_pods=110),
    )
    workloads = []
    for i in range(10):
        workloads.append(Workload(f"worker-{i}", 2.0, 1.0, arch="x86_64"))
    for i in range(10):
        workloads.append(Workload(f"scorer-{i}", 1.5, 1.5, arch="x86_64"))
    for i in range(6):
        workloads.append(Workload(f"index-{i}", 1.0, 10.0, arch="x86_64"))
    for i in range(8):
        workloads.append(Workload(f"cache-{i}", 0.5, 6.0, arch="x86_64"))

    sc = Scenario.from_base_requests("steady", workloads, list(range(len(workloads))), epsilon=0.0)
    return Instance(types=types, workloads=tuple(workloads), scenarios=(sc,), name="synthetic_bimodal")


def test_brittle_tight_fleet_detected_by_kube_scheduler_sim():
    inst = _make_synthetic_bimodal_instance()
    sol = _exact_tight_solution(inst)
    assert kubeopt.evaluate(inst, sol).violation == 0.0

    rep = evaluate_online_packability(inst, sol.node_types, n_trials=60, seed=42)
    assert rep.success_rate < 1.0
    assert rep.staggered_pending > 0


def test_find_scheduler_safe_fleet_repairs_brittle_fleet_to_100pct_packable():
    inst = _make_synthetic_bimodal_instance()
    tight_sol = _exact_tight_solution(inst)
    assert kubeopt.evaluate(inst, tight_sol).violation == 0.0

    safe = find_scheduler_safe_fleet(
        inst,
        tight_sol,
        sa_config=kubeopt.SAConfig(iterations=1200, seed=7),
        n_trials=60,
        seed=42,
    )
    assert safe.report.success_rate == 1.0
    assert safe.report.staggered_pending == 0

def test_resource_class_preferences_empty_for_single_class_and_set_for_distinct_classes():
    inst = _make_synthetic_bimodal_instance()
    idx = {t.name: i for i, t in enumerate(inst.types)}

    # Single resource class (both balanced) -> empty prefs
    assert derive_resource_class_preferences(inst, (idx["b-small"], idx["b-xlarge"])) == {}

    # Distinct resource classes (compute + memory, >1.4x spread) -> Deployment-scoped prefs
    prefs = derive_resource_class_preferences(inst, (idx["c-xlarge"], idx["m-xlarge"]))
    assert prefs["worker"] == "compute"
    assert prefs["index"] == "memory"

def test_already_safe_single_node_fleet_pays_zero_penalty():
    types = (
        InstanceType("compute-node", 0.30, 8.0, 16.0, 0.0, Reservation(cpu_fixed=0.2, ram_fixed=1.5), arch="x86_64", family="fam-c", max_pods=110),
    )
    workloads = tuple(Workload(f"web-{i}", 0.2, 0.25, arch="x86_64") for i in range(20))
    sc = Scenario.from_base_requests("steady", workloads, list(range(len(workloads))), epsilon=0.0)
    inst = Instance(types=types, workloads=workloads, scenarios=(sc,), name="single_node")

    raw_sol = kubeopt.place_all(inst, (0,), "ffd")
    safe = find_scheduler_safe_fleet(inst, raw_sol, n_trials=40, seed=0)
    assert safe.node_types == (0,)
    assert safe.strategy == "raw+no_aff"
    assert safe.family_preferences == {}
    assert safe.report.success_rate == 1.0
>>>>>>> fix/safe-kubeopt
