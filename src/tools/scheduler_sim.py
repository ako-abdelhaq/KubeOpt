"""Exact stock Kubernetes default-scheduler simulator & online-packability gate.

Models Kubernetes v1.23+ default-scheduler Filter + Score behavior:
  - Filter: CPU requests, Memory requests, max_pods
  - Score:
      1. NodeResourcesFit (LeastAllocated, weight=1)
      2. NodeResourcesBalancedAllocation (std-dev of CPU/RAM fractions, weight=1)
      3. NodeAffinity (preferredDuringSchedulingIgnoredDuringExecution, weight=2,
         normalized to [0, 100] across feasible candidates)

Zero custom schedulers, zero per-pod bindings: optional affinity hints are strictly
Deployment-level (one preferred instance family per service when the fleet is multi-family).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import re
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

import kubeopt
from kubeopt.models import FLOAT_TOL, Instance, InstanceType
from kubeopt.solution import Solution


@dataclass(frozen=True)
class PackabilityReport:
    """Monte Carlo + worst-case staggered schedulability result on stock kube-scheduler."""

    n_trials: int
    success_rate: float
    mean_pending: float
    max_pending: int
    staggered_pending: int
    used_family_affinity: bool
    family_preferences: Dict[str, str]


@dataclass(frozen=True)
class SafeFleetResult:
    """Cheapest static fleet verified to pack reliably under stock kube-scheduler."""

    node_types: Tuple[int, ...]
    cost_usd_hr: float
    n_nodes: int
    strategy: str
    family_preferences: Dict[str, str]
    report: PackabilityReport


def instance_family(instance_type: str) -> str:
    """Extract EC2 instance family (e.g. 'm6a.2xlarge' -> 'm6a')."""
    return instance_type.split(".", 1)[0].strip().lower()


def infer_service_names(instance: Instance, scenario_idx: int = 0) -> Tuple[str, ...]:
    """Infer Deployment/service name for each pod in scenario `scenario_idx`."""
    sc = instance.scenarios[scenario_idx]
    names: List[str] = []
    for member in sc.members:
        wname = instance.workloads[int(member)].name
        # Strip trailing replica suffix such as '-0', '_3', '#2'
        base = re.sub(r"[-_#]\d+$", "", wname)
        names.append(base or wname)
    return tuple(names)


def derive_shape_family_preferences(
    instance: Instance,
    node_types: Sequence[int],
    service_names: Optional[Sequence[str]] = None,
    scenario_idx: int = 0,
) -> Dict[str, str]:
    """Match each Deployment's RAM/CPU ratio to the closest node family present in `node_types`."""
    nt = np.asarray(node_types, dtype=np.int64)
    if nt.size == 0:
        return {}
    fam_ratios: Dict[str, List[float]] = defaultdict(list)
    for j in nt.tolist():
        fam = instance_family(instance.types[j].name)
        c = max(float(instance.allocatable[j, 0]), 1e-6)
        m = float(instance.allocatable[j, 1])
        fam_ratios[fam].append(m / c)
    if len(fam_ratios) <= 1:
        return {}
    fam_mean_ratio = {f: float(np.mean(vals)) for f, vals in fam_ratios.items()}

    sc = instance.scenarios[scenario_idx]
    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    svc_ratios: Dict[str, Tuple[float, float]] = {}
    for r, sname in enumerate(svcs):
        if sname not in svc_ratios:
            svc_ratios[sname] = (float(sc.demand[r, 0]), float(sc.demand[r, 1]))

    prefs: Dict[str, str] = {}
    for sname, (rc, rm) in sorted(svc_ratios.items()):
        pod_ratio = rm / max(rc, 1e-6)
        best_fam = min(fam_mean_ratio.items(), key=lambda kv: (abs(kv[1] - pod_ratio), kv[0]))[0]
        prefs[sname] = best_fam
    return prefs


def derive_family_preferences(
    instance: Instance,
    solution: Solution,
    service_names: Optional[Sequence[str]] = None,
    scenario_idx: int = 0,
) -> Dict[str, str]:
    """Derive Deployment-level soft family preference from KubeOpt's offline placement.

    Returns an empty dict when the fleet uses only a single instance family.
    """
    nt = np.asarray(solution.node_types, dtype=np.int64)
    if nt.size == 0:
        return {}
    families = {instance_family(instance.types[int(j)].name) for j in nt}
    if len(families) <= 1:
        return {}

    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    assign = solution.assignments[scenario_idx]
    votes: Dict[str, Counter] = defaultdict(Counter)
    for r, b in enumerate(assign.tolist()):
        if b >= 0:
            fam = instance_family(instance.types[int(nt[b])].name)
            votes[svcs[r]][fam] += 1

    prefs: Dict[str, str] = {}
    for svc, cnt in sorted(votes.items()):
        best_fam = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        prefs[svc] = best_fam
    return prefs


def _k8s_least_allocated(used_c: float, used_m: float, req_c: float, req_m: float, cap_c: float, cap_m: float) -> int:
    c_score = int(max(0.0, (cap_c - (used_c + req_c)) * 100.0 / cap_c))
    m_score = int(max(0.0, (cap_m - (used_m + req_m)) * 100.0 / cap_m))
    return (c_score + m_score) // 2


def _k8s_balanced_allocation(used_c: float, used_m: float, req_c: float, req_m: float, cap_c: float, cap_m: float) -> int:
    fc = min(1.0, (used_c + req_c) / cap_c)
    fm = min(1.0, (used_m + req_m) / cap_m)
    std = abs(fc - fm) * 0.5
    return int((1.0 - std) * 100.0)


def simulate_kube_scheduler_once(
    instance: Instance,
    node_types: Sequence[int],
    pod_order: Sequence[int],
    service_names: Sequence[str],
    family_preferences: Optional[Dict[str, str]] = None,
    scenario_idx: int = 0,
) -> int:
    """Simulate one stock kube-scheduler pass; returns count of unschedulable (Pending) pods."""
    nt = np.asarray(node_types, dtype=np.int64)
    sc = instance.scenarios[scenario_idx]
    if nt.size == 0:
        return int(sc.n_pods)

    caps_c = instance.allocatable[nt, 0].astype(float)
    caps_m = instance.allocatable[nt, 1].astype(float)
    max_pods = instance.max_pods[nt]
    fams = [instance_family(instance.types[int(j)].name) for j in nt]
    elig = instance.eligibility[sc.members][:, nt]

    used_c = np.zeros(nt.size, dtype=np.float64)
    used_m = np.zeros(nt.size, dtype=np.float64)
    cnt = np.zeros(nt.size, dtype=np.int64)
    prefs = family_preferences or {}

    pending = 0
    for r in pod_order:
        rc = float(sc.demand[r, 0])
        rm = float(sc.demand[r, 1])

        cands: List[int] = []
        for b in range(nt.size):
            if (
                elig[r, b]
                and cnt[b] < max_pods[b]
                and used_c[b] + rc <= caps_c[b] + FLOAT_TOL
                and used_m[b] + rm <= caps_m[b] + FLOAT_TOL
            ):
                cands.append(b)

        if not cands:
            pending += 1
            continue

        pref_fam = prefs.get(service_names[r])
        aff_raw = [100 if (pref_fam is not None and fams[b] == pref_fam) else 0 for b in cands]
        max_aff = max(aff_raw)

        best_b = cands[0]
        best_score = -1
        for idx, b in enumerate(cands):
            s_fit = _k8s_least_allocated(used_c[b], used_m[b], rc, rm, caps_c[b], caps_m[b])
            s_bal = _k8s_balanced_allocation(used_c[b], used_m[b], rc, rm, caps_c[b], caps_m[b])
            s_aff = (aff_raw[idx] * 100 // max_aff) if max_aff > 0 else 0
            score = s_fit + s_bal + 2 * s_aff
            if score > best_score:
                best_score = score
                best_b = b

        used_c[best_b] += rc
        used_m[best_b] += rm
        cnt[best_b] += 1

    return pending


def evaluate_online_packability(
    instance: Instance,
    node_types: Sequence[int],
    service_names: Optional[Sequence[str]] = None,
    family_preferences: Optional[Dict[str, str]] = None,
    n_trials: int = 100,
    seed: int = 0,
    scenario_idx: int = 0,
) -> PackabilityReport:
    """Measure random-arrival success rate and worst-case smallest-first staggered Pending pods."""
    sc = instance.scenarios[scenario_idx]
    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    prefs = dict(family_preferences or {})
    rng = np.random.default_rng(seed)

    base_idx = np.arange(sc.n_pods, dtype=np.int64)
    pendings = [
        simulate_kube_scheduler_once(
            instance,
            node_types,
            rng.permutation(base_idx).tolist(),
            svcs,
            prefs,
            scenario_idx=scenario_idx,
        )
        for _ in range(n_trials)
    ]

    svc_to_pods: Dict[str, List[int]] = defaultdict(list)
    for r, sname in enumerate(svcs):
        svc_to_pods[sname].append(r)
    svc_order = sorted(
        svc_to_pods.keys(),
        key=lambda s: (
            float(sc.demand[svc_to_pods[s][0], 0]),
            float(sc.demand[svc_to_pods[s][0], 1]),
            s,
        ),
    )
    staggered_order = [r for s in svc_order for r in svc_to_pods[s]]
    staggered_pending = simulate_kube_scheduler_once(
        instance, node_types, staggered_order, svcs, prefs, scenario_idx=scenario_idx
    )

    succ = sum(1 for p in pendings if p == 0)
    return PackabilityReport(
        n_trials=n_trials,
        success_rate=succ / max(n_trials, 1),
        mean_pending=float(np.mean(pendings)) if pendings else 0.0,
        max_pending=int(max(pendings)) if pendings else 0,
        staggered_pending=int(staggered_pending),
        used_family_affinity=bool(prefs),
        family_preferences=prefs,
    )


def _fleet_cost(instance: Instance, node_types: Sequence[int]) -> float:
    return float(sum(float(instance.prices[int(j)]) for j in node_types))


def _scaled_instance(instance: Instance, alpha: float) -> Instance:
    scaled_types: List[InstanceType] = []
    for t in instance.types:
        scaled_types.append(
            InstanceType(
                name=t.name,
                price=t.price,
                cpu=float(t.allocatable_cpu) * alpha,
                ram=float(t.allocatable_ram) * alpha,
                bw_mbps=t.bw_mbps,
                max_pods=t.max_pods,
                max_count=t.max_count,
                arch=t.arch,
                labels=t.labels,
                taints=t.taints,
            )
        )
    return Instance(
        types=tuple(scaled_types),
        workloads=instance.workloads,
        scenarios=instance.scenarios,
        bandwidth_active=instance.bandwidth_active,
        n_max_total=instance.n_max_total,
        name=f"{instance.name}_alpha{int(round(alpha * 100))}",
    )


def _passes_gate(rep: PackabilityReport, target_success_rate: float, require_staggered_zero: bool) -> bool:
    if rep.success_rate < target_success_rate - 1e-12:
        return False
    if require_staggered_zero and rep.staggered_pending > 0:
        return False
    return True


def find_scheduler_safe_fleet(
    instance: Instance,
    base_solution: Solution,
    service_names: Optional[Sequence[str]] = None,
    sa_config: Optional[kubeopt.SAConfig] = None,
    target_success_rate: float = 1.0,
    require_staggered_zero: bool = True,
    n_trials: int = 100,
    seed: int = 0,
) -> SafeFleetResult:
    """Find the cheapest static fleet that passes stock kube-scheduler online packability."""
    svcs = infer_service_names(instance, 0) if service_names is None else tuple(service_names)
    cfg = sa_config or kubeopt.SAConfig(iterations=3000, seed=42)
    raw_nt = tuple(int(j) for j in base_solution.node_types)

    def _eval_candidate(
        nt: Tuple[int, ...],
        sol: Optional[Solution],
        strategy: str,
    ) -> List[SafeFleetResult]:
        out: List[SafeFleetResult] = []
        cost = _fleet_cost(instance, nt)

        # 1. Zero-affinity baseline
        rep0 = evaluate_online_packability(instance, nt, svcs, {}, n_trials=n_trials, seed=seed)
        out.append(SafeFleetResult(nt, cost, len(nt), f"{strategy}+no_aff", {}, rep0))

        # 2. If multi-family, test both shape-matched AND placement-derived Deployment-level soft affinity
        fams = {instance_family(instance.types[j].name) for j in nt}
        if len(fams) > 1:
            tried_prefs: List[Dict[str, str]] = []
            shape_prefs = derive_shape_family_preferences(instance, nt, svcs)
            if shape_prefs:
                tried_prefs.append(shape_prefs)
            if sol is not None:
                sol_prefs = derive_family_preferences(instance, sol, svcs)
                if sol_prefs and sol_prefs not in tried_prefs:
                    tried_prefs.append(sol_prefs)
            for p_idx, prefs in enumerate(tried_prefs):
                rep = evaluate_online_packability(instance, nt, svcs, prefs, n_trials=n_trials, seed=seed)
                tag = "shape_aff" if p_idx == 0 else "fam_aff"
                out.append(SafeFleetResult(nt, cost, len(nt), f"{strategy}+{tag}", prefs, rep))
        return out

    # Step 1: Zero-penalty check on raw KubeOpt solution
    raw_cands = _eval_candidate(raw_nt, base_solution, "raw")
    passing_raw = [c for c in raw_cands if _passes_gate(c.report, target_success_rate, require_staggered_zero)]
    if passing_raw:
        return min(passing_raw, key=lambda c: (c.cost_usd_hr, c.n_nodes, int(c.report.used_family_affinity)))

    all_candidates: List[SafeFleetResult] = list(raw_cands)
    seen_fleets = {tuple(sorted(raw_nt))}

    # Step 2a: Family-diverse 1-node additive parity repair (cheapest 2 types per family)
    fam_to_indices: Dict[str, List[int]] = defaultdict(list)
    for j, t in enumerate(instance.types):
        fam_to_indices[instance_family(t.name)].append(j)
    repair_types: List[int] = []
    for fam, idxs in sorted(fam_to_indices.items()):
        idxs_sorted = sorted(idxs, key=lambda j: float(instance.prices[j]))
        repair_types.extend(idxs_sorted[:2])
    repair_types = sorted(set(repair_types), key=lambda j: float(instance.prices[j]))[:18]

    for j_add in repair_types:
        cand_nt = tuple(sorted(raw_nt + (int(j_add),)))
        if cand_nt in seen_fleets:
            continue
        seen_fleets.add(cand_nt)
        sol_add = kubeopt.place_all(instance, cand_nt, "ffd")
        all_candidates.extend(_eval_candidate(cand_nt, sol_add, "parity_add"))

    # Step 2b: Capacity-scaled KubeOpt re-solves
    fast_cfg = replace(cfg, iterations=min(int(cfg.iterations), 4000))
    for alpha in (0.95, 0.92, 0.88):
        try:
            sc_inst = _scaled_instance(instance, alpha)
            tp = kubeopt.two_phase_annealing(sc_inst, fast_cfg, eta=0.0, phase2_iterations=1200, phase1_runs=2, phase2_runs=1)
        except Exception:
            continue
        if tp.evaluation.violation > 0.0:
            continue
        cand_nt = tuple(sorted(int(j) for j in tp.solution.node_types))
        if cand_nt in seen_fleets:
            continue
        seen_fleets.add(cand_nt)
        all_candidates.extend(_eval_candidate(cand_nt, tp.solution, f"alpha_{int(alpha * 100)}"))

    # Step 2c: Single-family KubeOpt candidates (zero affinity needed on stock EKS)
    probe_fams = sorted(
        {instance_family(instance.types[j].name) for j in raw_nt}
        | ({f for f in ("c6a", "m6a", "r6a") if f in fam_to_indices})
    )
    for fam in probe_fams:
        idxs = fam_to_indices.get(fam, [])
        if not idxs:
            continue
        sub_types = tuple(instance.types[j] for j in idxs)
        try:
            sub_inst = Instance(
                types=sub_types,
                workloads=instance.workloads,
                scenarios=instance.scenarios,
                daemonset_overhead=instance.daemonset_overhead,
                bandwidth_active=instance.bandwidth_active,
                n_max_total=instance.n_max_total,
                name=f"{instance.name}_fam_{fam}",
            )
            tp = kubeopt.two_phase_annealing(sub_inst, fast_cfg, eta=0.0, phase2_iterations=1200, phase1_runs=1, phase2_runs=1)
        except Exception:
            continue
        if tp.evaluation.violation > 0.0:
            continue
        cand_nt = tuple(sorted(idxs[int(lj)] for lj in tp.solution.node_types))
        if cand_nt in seen_fleets:
            continue
        seen_fleets.add(cand_nt)
        all_candidates.extend(_eval_candidate(cand_nt, None, f"single_{fam}"))

    passing = [c for c in all_candidates if _passes_gate(c.report, target_success_rate, require_staggered_zero)]
    if passing:
        return min(passing, key=lambda c: (c.cost_usd_hr, c.n_nodes, int(c.report.used_family_affinity)))

    return min(
        all_candidates,
        key=lambda c: (c.report.staggered_pending, -c.report.success_rate, c.report.mean_pending, c.cost_usd_hr),
    )