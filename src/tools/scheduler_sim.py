"""Exact stock Kubernetes default-scheduler simulator & online-packability gate.

Models Kubernetes v1.23+ default-scheduler Filter + Score behavior:
<<<<<<< HEAD
  - Filter: CPU requests, Memory requests, max_pods
  - Score:
      1. NodeResourcesFit (LeastAllocated, weight=1)
      2. NodeResourcesBalancedAllocation (std-dev of CPU/RAM fractions, weight=1)
      3. NodeAffinity (preferredDuringSchedulingIgnoredDuringExecution, weight=2,
         normalized to [0, 100] across feasible candidates)

Zero custom schedulers, zero per-pod bindings: optional affinity hints are strictly
Deployment-level (one preferred instance family per service when the fleet is multi-family).
=======
  - Filter: eligibility (arch/selectors/taints), CPU requests, Memory requests, max_pods
  - Score:
      1. NodeResourcesFit (LeastAllocated, weight=1)
      2. NodeResourcesBalancedAllocation (std-dev of CPU/RAM fractions, weight=1)
      3. PodTopologySpread (default hostname ScheduleAnyway per Deployment, weight=2)
      4. NodeAffinity (preferredDuringSchedulingIgnoredDuringExecution, weight=2,
         normalized to [0, 100] across feasible candidates)
      5. Random tie-breaking among equal top-scoring nodes (matching selectHost)

Key guarantees:
  - Zero hardcoded instance types, families, or cloud vendors.
  - Every candidate fleet is optimized exclusively by KubeOpt core (`two_phase_annealing`).
  - Uniform 5% capacity-margin backoff (CPU, RAM, and max_pods scaled identically).
  - Architecture-aware 3-class resource affinity (`compute`/`balanced`/`memory`) gated at
    >= 1.4x ratio spread strictly over each Deployment's eligible nodes.
  - Optional post-steady rolling-update surge verification (`surge_scenario_indices`).
>>>>>>> fix/safe-kubeopt
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
<<<<<<< HEAD
=======
import math
>>>>>>> fix/safe-kubeopt
import re
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

import kubeopt
<<<<<<< HEAD
from kubeopt.models import FLOAT_TOL, Instance, InstanceType
from kubeopt.solution import Solution


@dataclass(frozen=True)
class PackabilityReport:
    """Monte Carlo + worst-case staggered schedulability result on stock kube-scheduler."""
=======
from kubeopt.models import FLOAT_TOL, Instance, InstanceType, Reservation
from kubeopt.solution import Solution

RESOURCE_CLASSES = frozenset({"compute", "balanced", "memory"})
ALPHA_BACKOFF_SCHEDULE = (0.95, 0.90, 0.85, 0.80)


@dataclass(frozen=True)
class PackabilityReport:
    """Monte Carlo + staggered + optional rolling-surge schedulability on stock kube-scheduler."""
>>>>>>> fix/safe-kubeopt

    n_trials: int
    success_rate: float
    mean_pending: float
    max_pending: int
    staggered_pending: int
    used_family_affinity: bool
    family_preferences: Dict[str, str]
<<<<<<< HEAD
=======
    surge_pending: int = 0
    affinity_label_key: str = "kubeopt.io/resource-class"
>>>>>>> fix/safe-kubeopt


@dataclass(frozen=True)
class SafeFleetResult:
<<<<<<< HEAD
    """Cheapest static fleet verified to pack reliably under stock kube-scheduler."""
=======
    """Cheapest KubeOpt-core static fleet verified to pack reliably under stock kube-scheduler."""
>>>>>>> fix/safe-kubeopt

    node_types: Tuple[int, ...]
    cost_usd_hr: float
    n_nodes: int
    strategy: str
    family_preferences: Dict[str, str]
    report: PackabilityReport


def instance_family(instance_type: str) -> str:
<<<<<<< HEAD
    """Extract EC2 instance family (e.g. 'm6a.2xlarge' -> 'm6a')."""
    return instance_type.split(".", 1)[0].strip().lower()
=======
    """Fallback family prefix parser for cloud-agnostic names (e.g. 'm6a.2xl' -> 'm6a', 'n2-std-8' -> 'n2')."""
    raw = instance_type.strip().lower()
    if "." in raw:
        return raw.split(".", 1)[0]
    if "-" in raw:
        return raw.split("-", 1)[0]
    return raw


def type_family(instance: Instance, type_idx: int) -> str:
    """Prefer explicit `InstanceType.family` metadata; fall back to name prefix if empty."""
    t = instance.types[int(type_idx)]
    fam = str(getattr(t, "family", "") or "").strip().lower()
    return fam if fam else instance_family(t.name)


def resource_class_of_ratio(ram_gib_per_cpu: float) -> str:
    """Map usable allocatable GiB/vCPU ratio to standard 1:2 / 1:4 / 1:8 hardware tiers."""
    if ram_gib_per_cpu < 3.0:
        return "compute"
    if ram_gib_per_cpu <= 6.0:
        return "balanced"
    return "memory"


def resource_class_of_type(instance: Instance, type_idx: int) -> str:
    c = max(float(instance.allocatable[int(type_idx), 0]), 1e-6)
    m = float(instance.allocatable[int(type_idx), 1])
    return resource_class_of_ratio(m / c)
>>>>>>> fix/safe-kubeopt


def infer_service_names(instance: Instance, scenario_idx: int = 0) -> Tuple[str, ...]:
    """Infer Deployment/service name for each pod in scenario `scenario_idx`."""
    sc = instance.scenarios[scenario_idx]
    names: List[str] = []
    for member in sc.members:
        wname = instance.workloads[int(member)].name
<<<<<<< HEAD
        # Strip trailing replica suffix such as '-0', '_3', '#2'
=======
>>>>>>> fix/safe-kubeopt
        base = re.sub(r"[-_#]\d+$", "", wname)
        names.append(base or wname)
    return tuple(names)


<<<<<<< HEAD
def derive_shape_family_preferences(
=======
def derive_resource_class_preferences(
>>>>>>> fix/safe-kubeopt
    instance: Instance,
    node_types: Sequence[int],
    service_names: Optional[Sequence[str]] = None,
    scenario_idx: int = 0,
<<<<<<< HEAD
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
=======
    min_ratio_spread: float = 1.4,
) -> Dict[str, str]:
    """Derive architecture-aware, Deployment-level soft `kubeopt.io/resource-class` preferences.

    Evaluated strictly over each Deployment's ELIGIBLE nodes (respecting x86_64/arm64,
    nodeSelector, and taints). Returns {} for any Deployment whose eligible nodes span
    <= 1 resource class or have max_ratio / min_ratio < `min_ratio_spread`.
    """
    nt = np.asarray(node_types, dtype=np.int64)
    if nt.size <= 1:
        return {}

    sc = instance.scenarios[scenario_idx]
    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    elig = instance.eligibility[sc.members][:, nt]

    svc_rep_row: Dict[str, int] = {}
    for r, sname in enumerate(svcs):
        if sname not in svc_rep_row:
            svc_rep_row[sname] = r

    prefs: Dict[str, str] = {}
    for sname, r in sorted(svc_rep_row.items()):
        class_ratios: Dict[str, List[float]] = defaultdict(list)
        for b, j in enumerate(nt.tolist()):
            if not elig[r, b]:
                continue
            c = max(float(instance.allocatable[j, 0]), 1e-6)
            m = float(instance.allocatable[j, 1])
            ratio = m / c
            class_ratios[resource_class_of_ratio(ratio)].append(ratio)

        if len(class_ratios) <= 1:
            continue
        class_mean = {cls: float(np.mean(vals)) for cls, vals in class_ratios.items()}
        lo_ratio = min(class_mean.values())
        hi_ratio = max(class_mean.values())
        if lo_ratio <= 0.0 or (hi_ratio / lo_ratio) < min_ratio_spread:
            continue

        pod_ratio = float(sc.demand[r, 1]) / max(float(sc.demand[r, 0]), 1e-6)
        best_cls = min(class_mean.items(), key=lambda kv: (abs(kv[1] - pod_ratio), kv[0]))[0]
        prefs[sname] = best_cls

>>>>>>> fix/safe-kubeopt
    return prefs


def derive_family_preferences(
    instance: Instance,
    solution: Solution,
    service_names: Optional[Sequence[str]] = None,
    scenario_idx: int = 0,
) -> Dict[str, str]:
<<<<<<< HEAD
    """Derive Deployment-level soft family preference from KubeOpt's offline placement.

    Returns an empty dict when the fleet uses only a single instance family.
    """
    nt = np.asarray(solution.node_types, dtype=np.int64)
    if nt.size == 0:
        return {}
    families = {instance_family(instance.types[int(j)].name) for j in nt}
=======
    """Backwards-compatible family preference helper (multi-family placement majority)."""
    nt = np.asarray(solution.node_types, dtype=np.int64)
    if nt.size == 0:
        return {}
    families = {type_family(instance, int(j)) for j in nt}
>>>>>>> fix/safe-kubeopt
    if len(families) <= 1:
        return {}

    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    assign = solution.assignments[scenario_idx]
    votes: Dict[str, Counter] = defaultdict(Counter)
    for r, b in enumerate(assign.tolist()):
        if b >= 0:
<<<<<<< HEAD
            fam = instance_family(instance.types[int(nt[b])].name)
=======
            fam = type_family(instance, int(nt[b]))
>>>>>>> fix/safe-kubeopt
            votes[svcs[r]][fam] += 1

    prefs: Dict[str, str] = {}
    for svc, cnt in sorted(votes.items()):
<<<<<<< HEAD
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
=======
        prefs[svc] = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    return prefs


def _node_affinity_tags(instance: Instance, nt: np.ndarray, prefs: Dict[str, str]) -> List[str]:
    """Match against resource-class when prefs use compute/balanced/memory, else type family."""
    if prefs and all(v in RESOURCE_CLASSES for v in prefs.values()):
        return [resource_class_of_type(instance, int(j)) for j in nt.tolist()]
    return [type_family(instance, int(j)) for j in nt.tolist()]


def _prepare_pod_table(
    pod_demands: np.ndarray,
    pod_elig: np.ndarray,
    service_names: Sequence[str],
    node_tags: Sequence[str],
    prefs: Dict[str, str],
    svc_id_map: Dict[str, int],
) -> List[Tuple[float, float, Tuple[bool, ...], Tuple[bool, ...], int]]:
    """Precompute per-pod tuples `(cpu, ram, elig, aff, svc_id)` once across Monte Carlo trials."""
    n_pods = len(service_names)
    n_nodes = len(node_tags)
    no_aff = (False,) * n_nodes
    aff_cache: Dict[str, Tuple[bool, ...]] = {}
    table: List[Tuple[float, float, Tuple[bool, ...], Tuple[bool, ...], int]] = []

    for r in range(n_pods):
        sname = service_names[r]
        sid = svc_id_map.get(sname)
        if sid is None:
            sid = len(svc_id_map)
            svc_id_map[sname] = sid

        pref_tag = prefs.get(sname)
        if pref_tag is None:
            aff_row = no_aff
        else:
            aff_row = aff_cache.get(pref_tag)
            if aff_row is None:
                aff_row = tuple(tag == pref_tag for tag in node_tags)
                aff_cache[pref_tag] = aff_row

        table.append(
            (
                float(pod_demands[r, 0]),
                float(pod_demands[r, 1]),
                tuple(bool(v) for v in pod_elig[r].tolist()),
                aff_row,
                sid,
            )
        )
    return table


def _place_pods_fast(
    cap_c_tol: Sequence[float],
    cap_m_tol: Sequence[float],
    inv_c: Sequence[float],
    inv_m: Sequence[float],
    max_pods: Sequence[int],
    used_c: List[float],
    used_m: List[float],
    cnt: List[int],
    svc_cnt: List[List[int]],
    pod_table: Sequence[Tuple[float, float, Tuple[bool, ...], Tuple[bool, ...], int]],
    pod_order: Sequence[int],
    rng: Optional[np.random.Generator] = None,
) -> int:
    """Exact Kubernetes default-scheduler Filter + Score loop mutating cluster state in place.

    Includes:
      - NodeResourcesFit (LeastAllocated, weight=1)
      - NodeResourcesBalancedAllocation (weight=1)
      - PodTopologySpread (default hostname ScheduleAnyway per Deployment, weight=2)
      - NodeAffinity (preferredDuringSchedulingIgnoredDuringExecution, weight=2)
      - Random tie-breaking (selectHost)
    """
    n_nodes = len(cap_c_tol)
    pending = 0

    for r in pod_order:
        rc, rm, e_row, a_row, sid = pod_table[r]
        sc_row = svc_cnt[sid]

        cands: List[int] = []
        max_sc = -1
        min_sc = 1_000_000_000
        any_aff = False
        for b in range(n_nodes):
            if not e_row[b] or cnt[b] >= max_pods[b]:
                continue
            if used_c[b] + rc > cap_c_tol[b] or used_m[b] + rm > cap_m_tol[b]:
                continue
            cands.append(b)
            v = sc_row[b]
            if v > max_sc:
                max_sc = v
            if v < min_sc:
                min_sc = v
            if a_row[b]:
                any_aff = True

        if not cands:
            pending += 1
            continue

        spread_active = max_sc > min_sc
        best_s = -1
        best_b = cands[0]
        ties: Optional[List[int]] = None

        for b in cands:
            fc = (used_c[b] + rc) * inv_c[b]
            fm = (used_m[b] + rm) * inv_m[b]
            if fc > 1.0:
                fc = 1.0
            if fm > 1.0:
                fm = 1.0
            s = (int((1.0 - fc) * 100.0) + int((1.0 - fm) * 100.0)) // 2
            diff = fc - fm
            if diff < 0.0:
                diff = -diff
            s += int((1.0 - diff * 0.5) * 100.0)
            if spread_active:
                s += 2 * ((max_sc - sc_row[b]) * 100 // max_sc)
            if any_aff and a_row[b]:
                s += 200

            if s > best_s:
                best_s = s
                best_b = b
                ties = None
            elif s == best_s:
                if ties is None:
                    ties = [best_b, b]
                else:
                    ties.append(b)

        if ties is not None and rng is not None:
            best_b = ties[int(rng.integers(0, len(ties)))]

        used_c[best_b] += rc
        used_m[best_b] += rm
        cnt[best_b] += 1
        sc_row[best_b] += 1

    return pending
>>>>>>> fix/safe-kubeopt


def simulate_kube_scheduler_once(
    instance: Instance,
    node_types: Sequence[int],
    pod_order: Sequence[int],
    service_names: Sequence[str],
    family_preferences: Optional[Dict[str, str]] = None,
    scenario_idx: int = 0,
<<<<<<< HEAD
=======
    rng: Optional[np.random.Generator] = None,
>>>>>>> fix/safe-kubeopt
) -> int:
    """Simulate one stock kube-scheduler pass; returns count of unschedulable (Pending) pods."""
    nt = np.asarray(node_types, dtype=np.int64)
    sc = instance.scenarios[scenario_idx]
    if nt.size == 0:
        return int(sc.n_pods)

<<<<<<< HEAD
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
=======
    prefs = family_preferences or {}
    caps_c = instance.allocatable[nt, 0].astype(float)
    caps_m = instance.allocatable[nt, 1].astype(float)
    cap_c_tol = (caps_c + FLOAT_TOL).tolist()
    cap_m_tol = (caps_m + FLOAT_TOL).tolist()
    inv_c = [1.0 / max(c, 1e-9) for c in caps_c.tolist()]
    inv_m = [1.0 / max(m, 1e-9) for m in caps_m.tolist()]
    max_pods = instance.max_pods[nt].tolist()
    node_tags = _node_affinity_tags(instance, nt, prefs)
    svc_id_map: Dict[str, int] = {}
    pod_table = _prepare_pod_table(
        sc.demand, instance.eligibility[sc.members][:, nt], service_names, node_tags, prefs, svc_id_map
    )
    svc_cnt = [[0] * nt.size for _ in range(len(svc_id_map))]
    return _place_pods_fast(
        cap_c_tol,
        cap_m_tol,
        inv_c,
        inv_m,
        max_pods,
        [0.0] * nt.size,
        [0.0] * nt.size,
        [0] * nt.size,
        svc_cnt,
        pod_table,
        pod_order,
        rng=rng,
    )


def _unit_cost_for_class(res_class: str, price: float, alloc_c: float, alloc_m: float) -> float:
    """Scale-invariant effective cost per unit resource for family ranking (zero vendor hardcoding)."""
    if res_class == "compute":
        return price / max(alloc_c, 1e-6)
    if res_class == "memory":
        return price / max(alloc_m, 1e-6)
    return price / math.sqrt(max(alloc_c * alloc_m, 1e-6))


def _data_driven_probe_families(
    instance: Instance,
    eligible_type_indices: Sequence[int],
    raw_nt: Sequence[int],
) -> List[str]:
    """Select single-family candidates purely from catalog prices & geometry.

    Picks:
      1. Every family already present in `raw_nt`.
      2. The single cheapest eligible family per `(resource_class, arch)` bucket.
    Zero hardcoded instance family names.
    """
    best_by_bucket: Dict[Tuple[str, str], Tuple[float, str]] = {}
    for j in eligible_type_indices:
        cls = resource_class_of_type(instance, j)
        arch = str(instance.types[j].arch)
        uc = _unit_cost_for_class(
            cls,
            float(instance.prices[j]),
            float(instance.allocatable[j, 0]),
            float(instance.allocatable[j, 1]),
        )
        key = (cls, arch)
        if key not in best_by_bucket or uc < best_by_bucket[key][0]:
            best_by_bucket[key] = (uc, type_family(instance, j))

    fams = {type_family(instance, int(j)) for j in raw_nt}
    fams.update(fam for _, fam in best_by_bucket.values())
    return sorted(fams)
>>>>>>> fix/safe-kubeopt


def evaluate_online_packability(
    instance: Instance,
    node_types: Sequence[int],
    service_names: Optional[Sequence[str]] = None,
    family_preferences: Optional[Dict[str, str]] = None,
    n_trials: int = 100,
    seed: int = 0,
    scenario_idx: int = 0,
<<<<<<< HEAD
) -> PackabilityReport:
    """Measure random-arrival success rate and worst-case smallest-first staggered Pending pods."""
=======
    surge_scenario_indices: Sequence[int] = (),
) -> PackabilityReport:
    """Measure random-arrival, smallest-first staggered, and optional post-steady surge Pending pods."""
    nt = np.asarray(node_types, dtype=np.int64)
>>>>>>> fix/safe-kubeopt
    sc = instance.scenarios[scenario_idx]
    svcs = infer_service_names(instance, scenario_idx) if service_names is None else tuple(service_names)
    prefs = dict(family_preferences or {})
    rng = np.random.default_rng(seed)

<<<<<<< HEAD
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

=======
    if nt.size == 0:
        return PackabilityReport(
            n_trials=n_trials,
            success_rate=0.0,
            mean_pending=float(sc.n_pods),
            max_pending=int(sc.n_pods),
            staggered_pending=int(sc.n_pods),
            used_family_affinity=bool(prefs),
            family_preferences=prefs,
            surge_pending=int(sc.n_pods) if surge_scenario_indices else 0,
        )

    caps_c = instance.allocatable[nt, 0].astype(float)
    caps_m = instance.allocatable[nt, 1].astype(float)
    cap_c_tol = (caps_c + FLOAT_TOL).tolist()
    cap_m_tol = (caps_m + FLOAT_TOL).tolist()
    inv_c = [1.0 / max(c, 1e-9) for c in caps_c.tolist()]
    inv_m = [1.0 / max(m, 1e-9) for m in caps_m.tolist()]
    max_pods = instance.max_pods[nt].tolist()
    node_tags = _node_affinity_tags(instance, nt, prefs)
    elig_steady = instance.eligibility[sc.members][:, nt]

    svc_id_map: Dict[str, int] = {}
    steady_table = _prepare_pod_table(sc.demand, elig_steady, svcs, node_tags, prefs, svc_id_map)

    steady_member_set = set(int(m) for m in sc.members.tolist())
    surge_tables: List[Tuple[List[Tuple[float, float, Tuple[bool, ...], Tuple[bool, ...], int]], List[int]]] = []
    for s_idx in surge_scenario_indices:
        sc_s = instance.scenarios[int(s_idx)]
        delta_rows = [r for r, m in enumerate(sc_s.members.tolist()) if int(m) not in steady_member_set]
        if not delta_rows:
            continue
        delta_members = sc_s.members[delta_rows]
        delta_svcs = tuple(re.sub(r"[-_#]\d+$", "", instance.workloads[int(m)].name) for m in delta_members.tolist())
        d_table = _prepare_pod_table(
            sc_s.demand[delta_rows],
            instance.eligibility[delta_members][:, nt],
            delta_svcs,
            node_tags,
            prefs,
            svc_id_map,
        )
        surge_tables.append((d_table, list(range(len(delta_svcs)))))

    n_svcs = len(svc_id_map)
    n_nodes = nt.size
    base_idx = np.arange(sc.n_pods, dtype=np.int64)
    pendings: List[int] = []
    worst_surge_pending = 0

    for t in range(n_trials):
        used_c = [0.0] * n_nodes
        used_m = [0.0] * n_nodes
        cnt = [0] * n_nodes
        svc_cnt = [[0] * n_nodes for _ in range(n_svcs)]
        p_steady = _place_pods_fast(
            cap_c_tol, cap_m_tol, inv_c, inv_m, max_pods,
            used_c, used_m, cnt, svc_cnt,
            steady_table, rng.permutation(base_idx).tolist(), rng=rng,
        )
        pendings.append(p_steady)

        if surge_tables and p_steady == 0 and t < min(n_trials, 40):
            for s_table, s_order in surge_tables:
                p_surge = _place_pods_fast(
                    cap_c_tol, cap_m_tol, inv_c, inv_m, max_pods,
                    list(used_c), list(used_m), list(cnt), [list(row) for row in svc_cnt],
                    s_table, s_order, rng=rng,
                )
                if p_surge > worst_surge_pending:
                    worst_surge_pending = p_surge

    # Adversarial smallest-pod-first staggered rollout across 10 random tie-breaking seeds
>>>>>>> fix/safe-kubeopt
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
<<<<<<< HEAD
    staggered_pending = simulate_kube_scheduler_once(
        instance, node_types, staggered_order, svcs, prefs, scenario_idx=scenario_idx
    )

    succ = sum(1 for p in pendings if p == 0)
=======

    staggered_pending = 0
    for s_seed in range(10):
        st_rng = np.random.default_rng(seed + 10_000 + s_seed)
        used_c = [0.0] * n_nodes
        used_m = [0.0] * n_nodes
        cnt = [0] * n_nodes
        svc_cnt = [[0] * n_nodes for _ in range(n_svcs)]
        p_stag = _place_pods_fast(
            cap_c_tol, cap_m_tol, inv_c, inv_m, max_pods,
            used_c, used_m, cnt, svc_cnt,
            steady_table, staggered_order, rng=st_rng,
        )
        if p_stag > staggered_pending:
            staggered_pending = p_stag
        if surge_tables and p_stag == 0:
            for s_table, s_order in surge_tables:
                p_surge = _place_pods_fast(
                    cap_c_tol, cap_m_tol, inv_c, inv_m, max_pods,
                    list(used_c), list(used_m), list(cnt), [list(row) for row in svc_cnt],
                    s_table, s_order, rng=st_rng,
                )
                if p_surge > worst_surge_pending:
                    worst_surge_pending = p_surge

    succ = sum(1 for p in pendings if p == 0)
    label_key = (
        "kubeopt.io/resource-class"
        if (not prefs or all(v in RESOURCE_CLASSES for v in prefs.values()))
        else "kubeopt.io/instance-family"
    )
>>>>>>> fix/safe-kubeopt
    return PackabilityReport(
        n_trials=n_trials,
        success_rate=succ / max(n_trials, 1),
        mean_pending=float(np.mean(pendings)) if pendings else 0.0,
        max_pending=int(max(pendings)) if pendings else 0,
        staggered_pending=int(staggered_pending),
        used_family_affinity=bool(prefs),
        family_preferences=prefs,
<<<<<<< HEAD
=======
        surge_pending=int(worst_surge_pending),
        affinity_label_key=label_key,
>>>>>>> fix/safe-kubeopt
    )


def _fleet_cost(instance: Instance, node_types: Sequence[int]) -> float:
    return float(sum(float(instance.prices[int(j)]) for j in node_types))


def _scaled_instance(instance: Instance, alpha: float) -> Instance:
<<<<<<< HEAD
    scaled_types: List[InstanceType] = []
    for t in instance.types:
=======
    """Uniformly scale every node type's usable CPU, RAM, and max_pods by `alpha`."""
    scaled_types: List[InstanceType] = []
    for j, t in enumerate(instance.types):
>>>>>>> fix/safe-kubeopt
        scaled_types.append(
            InstanceType(
                name=t.name,
                price=t.price,
<<<<<<< HEAD
                cpu=float(t.allocatable_cpu) * alpha,
                ram=float(t.allocatable_ram) * alpha,
                bw_mbps=t.bw_mbps,
                max_pods=t.max_pods,
                max_count=t.max_count,
                arch=t.arch,
=======
                vcpu=float(instance.allocatable[j, 0]) * alpha,
                ram_gib=float(instance.allocatable[j, 1]) * alpha,
                bw_mbps=t.bw_mbps,
                reservation=Reservation(),
                arch=t.arch,
                family=t.family,
                max_pods=max(1, int(math.floor(int(t.max_pods) * alpha))),
                max_count=t.max_count,
>>>>>>> fix/safe-kubeopt
                labels=t.labels,
                taints=t.taints,
            )
        )
    return Instance(
        types=tuple(scaled_types),
        workloads=instance.workloads,
        scenarios=instance.scenarios,
<<<<<<< HEAD
=======
        daemonset_overhead=(0.0, 0.0, 0.0),
>>>>>>> fix/safe-kubeopt
        bandwidth_active=instance.bandwidth_active,
        n_max_total=instance.n_max_total,
        name=f"{instance.name}_alpha{int(round(alpha * 100))}",
    )


<<<<<<< HEAD
def _passes_gate(rep: PackabilityReport, target_success_rate: float, require_staggered_zero: bool) -> bool:
=======
def _passes_gate(
    rep: PackabilityReport,
    target_success_rate: float,
    require_staggered_zero: bool,
    require_surge_zero: bool = True,
) -> bool:
>>>>>>> fix/safe-kubeopt
    if rep.success_rate < target_success_rate - 1e-12:
        return False
    if require_staggered_zero and rep.staggered_pending > 0:
        return False
<<<<<<< HEAD
    return True


=======
    if require_surge_zero and rep.surge_pending > 0:
        return False
    return True


def _pick_best(candidates: Sequence[SafeFleetResult]) -> SafeFleetResult:
    return min(candidates, key=lambda c: (c.cost_usd_hr, c.n_nodes, int(c.report.used_family_affinity)))


>>>>>>> fix/safe-kubeopt
def find_scheduler_safe_fleet(
    instance: Instance,
    base_solution: Solution,
    service_names: Optional[Sequence[str]] = None,
    sa_config: Optional[kubeopt.SAConfig] = None,
    target_success_rate: float = 1.0,
    require_staggered_zero: bool = True,
<<<<<<< HEAD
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
=======
    surge_scenario_indices: Sequence[int] = (),
    n_trials: int = 100,
    seed: int = 0,
) -> SafeFleetResult:
    """Find the cheapest static fleet optimized exclusively by KubeOpt core that passes
    stock kube-scheduler online packability (zero hardcoded families, zero ad-hoc node gluing).

    Search stages (all candidate fleets solved via `kubeopt.two_phase_annealing`):
      1. Zero-penalty check on `base_solution` (`no_aff` and gated `class_aff`).
      2. Uniform 5% capacity-margin KubeOpt core backoff (`alpha` in 0.95, 0.90, 0.85, 0.80),
         stopping at the tightest `alpha` that yields a passing fleet.
      3. Purely data-driven single-family KubeOpt core solves (`alpha=1.0`, plus `alpha=0.90`
         only if `alpha=1.0` fails packability).
    """
    svcs = infer_service_names(instance, 0) if service_names is None else tuple(service_names)
    cfg = sa_config or kubeopt.SAConfig(iterations=3000, seed=42)
    raw_nt = tuple(int(j) for j in base_solution.node_types)
    require_surge = bool(surge_scenario_indices)

    def _eval_candidate(nt: Tuple[int, ...], strategy: str) -> List[SafeFleetResult]:
        out: List[SafeFleetResult] = []
        cost = _fleet_cost(instance, nt)

        rep0 = evaluate_online_packability(
            instance, nt, svcs, {}, n_trials=n_trials, seed=seed, surge_scenario_indices=surge_scenario_indices
        )
        out.append(SafeFleetResult(nt, cost, len(nt), f"{strategy}+no_aff", {}, rep0))

        cls_prefs = derive_resource_class_preferences(instance, nt, svcs)
        if cls_prefs:
            rep1 = evaluate_online_packability(
                instance, nt, svcs, cls_prefs, n_trials=n_trials, seed=seed, surge_scenario_indices=surge_scenario_indices
            )
            out.append(SafeFleetResult(nt, cost, len(nt), f"{strategy}+class_aff", cls_prefs, rep1))
        return out

    # Step 1: Zero-penalty check on raw KubeOpt core solution
    raw_cands = _eval_candidate(raw_nt, "raw")
    passing_raw = [c for c in raw_cands if _passes_gate(c.report, target_success_rate, require_staggered_zero, require_surge)]
    if passing_raw:
        return _pick_best(passing_raw)

    all_candidates: List[SafeFleetResult] = list(raw_cands)
    seen_fleets = {tuple(sorted(raw_nt))}
    passing: List[SafeFleetResult] = []

    def _record(cands: Sequence[SafeFleetResult]) -> bool:
        hit = False
        for c in cands:
            all_candidates.append(c)
            if _passes_gate(c.report, target_success_rate, require_staggered_zero, require_surge):
                passing.append(c)
                hit = True
        return hit

    fast_cfg = replace(cfg, iterations=min(int(cfg.iterations), 4000))
    p2_iters = max(1000, int(fast_cfg.iterations) // 3)

    # Step 2: Uniform 5% capacity-margin KubeOpt core backoff (stops at tightest passing alpha)
    for alpha in ALPHA_BACKOFF_SCHEDULE:
        sc_inst = _scaled_instance(instance, alpha)
        try:
            tp = kubeopt.two_phase_annealing(
                sc_inst, fast_cfg, eta=0.0, phase2_iterations=p2_iters, phase1_runs=2, phase2_runs=1
            )
        except ValueError:
>>>>>>> fix/safe-kubeopt
            continue
        if tp.evaluation.violation > 0.0:
            continue
        cand_nt = tuple(sorted(int(j) for j in tp.solution.node_types))
        if cand_nt in seen_fleets:
            continue
        seen_fleets.add(cand_nt)
<<<<<<< HEAD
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
=======
        if _record(_eval_candidate(cand_nt, f"alpha_{int(round(alpha * 100))}")):
            break

    # Step 3: Purely data-driven single-family KubeOpt core solves (zero hardcoded families)
    sc0_members = instance.scenarios[0].members
    elig_matrix = instance.eligibility[sc0_members]
    eligible_type_indices = [j for j in range(instance.k) if bool(elig_matrix[:, j].any())]

    fam_to_indices: Dict[str, List[int]] = defaultdict(list)
    for j in eligible_type_indices:
        fam_to_indices[type_family(instance, j)].append(j)

    probe_fams = _data_driven_probe_families(instance, eligible_type_indices, raw_nt)
    for fam in probe_fams:
        idxs = fam_to_indices.get(fam, [])
        if not idxs or not bool(elig_matrix[:, idxs].any(axis=1).all()):
            continue
        sub_types = tuple(instance.types[j] for j in idxs)
        sub_inst = Instance(
            types=sub_types,
            workloads=instance.workloads,
            scenarios=instance.scenarios,
            daemonset_overhead=instance.daemonset_overhead,
            bandwidth_active=instance.bandwidth_active,
            n_max_total=instance.n_max_total,
            name=f"{instance.name}_fam_{fam}",
        )
        for fam_alpha in (1.0, 0.90):
            solve_inst = sub_inst if fam_alpha == 1.0 else _scaled_instance(sub_inst, fam_alpha)
            try:
                tp = kubeopt.two_phase_annealing(
                    solve_inst, fast_cfg, eta=0.0, phase2_iterations=p2_iters, phase1_runs=1, phase2_runs=1
                )
            except ValueError:
                continue
            if tp.evaluation.violation > 0.0:
                continue
            cand_nt = tuple(sorted(idxs[int(lj)] for lj in tp.solution.node_types))
            if cand_nt in seen_fleets:
                continue
            seen_fleets.add(cand_nt)
            tag = f"single_{fam}" if fam_alpha == 1.0 else f"single_{fam}_a{int(round(fam_alpha * 100))}"
            if _record(_eval_candidate(cand_nt, tag)):
                break

    if passing:
        return _pick_best(passing)

    return min(
        all_candidates,
        key=lambda c: (
            c.report.surge_pending,
            c.report.staggered_pending,
            -c.report.success_rate,
            c.report.mean_pending,
            c.cost_usd_hr,
        ),
>>>>>>> fix/safe-kubeopt
    )