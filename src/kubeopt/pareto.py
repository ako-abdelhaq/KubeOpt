"""Lossless, arch- and eligibility-aware Pareto-dominance pruning for KubeOpt core."""
from __future__ import annotations

from typing import Optional, Sequence, Tuple

import numpy as np

from .models import Instance
from .solution import Solution


def pareto_kept_indices(
    instance: Instance,
    protect_types: Optional[Sequence[int]] = None,
) -> np.ndarray:
    """Return sorted original type indices forming the lossless Pareto frontier.

    Type `a` strictly dominates type `b` iff:
      - `b` is not protected (not in `x0` and not in `protect_types`),
      - `a` has unbounded quota (`max_count is None`),
      - `a` is eligible for every workload `b` is eligible for
        (same arch, superset of labels, subset of taints, >= gpus),
      - `a` has >= allocatable capacity on every active dimension and >= max_pods,
      - `a` has <= price, with at least one strict advantage (or `a < b` tie-break for exact clones).

    Because this relation is a strict partial order (acyclic), checking all pairs
    eliminates every dominated SKU in O(k^2) without ever losing the global optimum.
    """
    k = instance.k
    act = list(instance.active_dims)
    alloc = instance.allocatable[:, act]
    prices = instance.prices
    max_pods = instance.max_pods
    types = instance.types

    protected = np.zeros(k, dtype=bool)
    if instance.x0 is not None:
        protected |= instance.x0 > 0
    if protect_types is not None:
        for idx in protect_types:
            protected[int(idx)] = True

    kept = np.ones(k, dtype=bool)
    for b in range(k):
        if protected[b]:
            continue
        tb = types[b]
        for a in range(k):
            if a == b:
                continue
            ta = types[a]
            if ta.max_count is not None:
                continue
            if ta.arch != tb.arch or ta.gpus < tb.gpus:
                continue
            if not (tb.labels <= ta.labels and ta.taints <= tb.taints):
                continue
            if prices[a] > prices[b] or max_pods[a] < max_pods[b]:
                continue
            if np.any(alloc[a] < alloc[b]):
                continue

            strictly_better = (
                prices[a] < prices[b]
                or np.any(alloc[a] > alloc[b])
                or max_pods[a] > max_pods[b]
                or ta.gpus > tb.gpus
                or len(ta.labels) > len(tb.labels)
                or len(ta.taints) < len(tb.taints)
                or tb.max_count is not None
                or a < b
            )
            if strictly_better:
                kept[b] = False
                break

    return np.flatnonzero(kept)


def prune_instance(
    instance: Instance,
    protect_types: Optional[Sequence[int]] = None,
) -> Tuple[Instance, np.ndarray]:
    """Return `(pruned_instance, kept_idx)` preserving exact original instance if nothing is pruned."""
    kept_idx = pareto_kept_indices(instance, protect_types=protect_types)
    if kept_idx.size == instance.k:
        return instance, kept_idx

    pruned_x0 = None if instance.x0 is None else instance.x0[kept_idx]
    pruned = Instance(
        types=tuple(instance.types[int(i)] for i in kept_idx),
        workloads=instance.workloads,
        scenarios=instance.scenarios,
        daemonset_overhead=instance.daemonset_overhead,
        bandwidth_active=instance.bandwidth_active,
        n_max_total=instance.n_max_total,
        x0=pruned_x0,
        name=instance.name,
        provenance=instance.provenance,
    )
    return pruned, kept_idx


def project_solution(solution: Solution, kept_idx: np.ndarray, orig_k: int) -> Solution:
    """Map `solution.node_types` from original `Instance` indices into `pruned_instance` space."""
    if kept_idx.size == orig_k:
        return solution
    inv = np.full(orig_k, -1, dtype=np.int64)
    inv[kept_idx] = np.arange(kept_idx.size, dtype=np.int64)
    pruned_nt = inv[np.asarray(solution.node_types, dtype=np.int64)]
    if np.any(pruned_nt < 0):
        raise ValueError("Solution references a pruned type index; include it in protect_types.")
    return Solution(pruned_nt, solution.assignments)


def remap_solution(solution: Solution, kept_idx: np.ndarray, orig_k: int) -> Solution:
    """Map `solution.node_types` from `pruned_instance` space back to original `Instance` indices."""
    if kept_idx.size == orig_k:
        return solution
    orig_nt = kept_idx[np.asarray(solution.node_types, dtype=np.int64)]
    return Solution(orig_nt, solution.assignments)