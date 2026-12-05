"""
KubeOpt Dynamic — Transition-Aware Wrapper.

Isolated, pure-Python decision layer for make-before-break node transitions over
configurable `t_overlap_minutes` and planning horizon `horizon_hours` (H), with
zero modifications to core `kubeopt` optimization modules.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Dict, Mapping, Optional

__all__ = [
    "TransitionConfig",
    "TransitionDecision",
    "normalize_fleet",
    "fleet_hourly_cost",
    "fleet_added_nodes",
    "fleet_removed_nodes",
    "transition_overlap_cost",
    "amortized_hourly_objective",
    "decide_transition",
    "select_next_static_fleet",
]


@dataclass(frozen=True)
class TransitionConfig:
    """Easy-to-configure parameters for Decision 2 make-before-break gating.

    Parameters
    ----------
    t_overlap_minutes : float
        Physical warm-up + drain overlap duration in minutes (default: 5.0).
    horizon_hours : float
        Planning window duration H in hours over which overlap is amortized (default: 4.0).
    sensitivity_overlap_minutes : float
        Secondary conservative overlap duration reported alongside primary cost (default: 10.0).
    """

    t_overlap_minutes: float = 5.0
    horizon_hours: float = 4.0
    sensitivity_overlap_minutes: float = 10.0

    def __post_init__(self) -> None:
        if self.t_overlap_minutes < 0.0:
            raise ValueError(f"t_overlap_minutes must be >= 0, got {self.t_overlap_minutes}")
        if self.horizon_hours <= 0.0:
            raise ValueError(f"horizon_hours must be > 0, got {self.horizon_hours}")
        if self.sensitivity_overlap_minutes < 0.0:
            raise ValueError(
                f"sensitivity_overlap_minutes must be >= 0, got {self.sensitivity_overlap_minutes}"
            )

    @classmethod
    def from_env(
        cls,
        *,
        t_overlap_minutes: float = 5.0,
        horizon_hours: float = 4.0,
        sensitivity_overlap_minutes: float = 10.0,
    ) -> "TransitionConfig":
        """Create config from environment variables with clean defaults."""
        return cls(
            t_overlap_minutes=float(os.environ.get("KUBEOPT_T_OVERLAP_MINUTES", t_overlap_minutes)),
            horizon_hours=float(os.environ.get("KUBEOPT_HORIZON_HOURS", horizon_hours)),
            sensitivity_overlap_minutes=float(
                os.environ.get(
                    "KUBEOPT_SENSITIVITY_OVERLAP_MINUTES",
                    sensitivity_overlap_minutes,
                )
            ),
        )


@dataclass(frozen=True)
class TransitionDecision:
    """Exact result of one Hold-vs-Reshape evaluation."""

    action: str  # "HOLD" | "RESHAPE_SCALE_UP" | "RESHAPE_CONSOLIDATE"
    current_fleet: Dict[str, int]
    candidate_fleet: Dict[str, int]
    target_fleet: Dict[str, int]
    added_nodes: Dict[str, int]
    removed_nodes: Dict[str, int]
    current_hourly_cost: float
    candidate_hourly_cost: float
    target_hourly_cost: float
    candidate_amortized_hourly_cost: float
    overlap_cost: float
    sensitivity_overlap_cost: float
    amortized_savings_per_hr: float
    horizon_net_savings: float
    t_overlap_minutes: float
    horizon_hours: float
    sensitivity_overlap_minutes: float


def normalize_fleet(fleet: Mapping[str, int]) -> Dict[str, int]:
    """Validate and normalize fleet counts, dropping zero-count entries."""
    normalized: Dict[str, int] = {}
    for inst_type, count in fleet.items():
        if isinstance(count, bool) or not isinstance(count, int):
            raise TypeError(f"Fleet count for {inst_type!r} must be an int, got {type(count).__name__}")
        if count < 0:
            raise ValueError(f"Fleet count for {inst_type!r} must be >= 0, got {count}")
        if count > 0:
            normalized[str(inst_type)] = count
    return normalized


def _validate_prices(fleet: Mapping[str, int], prices: Mapping[str, float]) -> None:
    for inst_type in fleet:
        if inst_type not in prices:
            raise KeyError(f"Missing hourly price for instance type {inst_type!r}")
        price = float(prices[inst_type])
        if price < 0.0:
            raise ValueError(f"Hourly price for {inst_type!r} must be >= 0, got {price}")


def fleet_hourly_cost(fleet: Mapping[str, int], prices: Mapping[str, float]) -> float:
    """Steady-state hourly cost C_hourly(x) = sum_j c_j * x_j."""
    norm = normalize_fleet(fleet)
    _validate_prices(norm, prices)
    return sum(float(prices[t]) * count for t, count in norm.items())


def fleet_added_nodes(
    current_fleet: Mapping[str, int],
    candidate_fleet: Mapping[str, int],
) -> Dict[str, int]:
    """Newly added nodes per type: max(0, x_j - x_j^curr)."""
    curr = normalize_fleet(current_fleet)
    cand = normalize_fleet(candidate_fleet)
    return {
        t: count - curr.get(t, 0)
        for t, count in cand.items()
        if count - curr.get(t, 0) > 0
    }


def fleet_removed_nodes(
    current_fleet: Mapping[str, int],
    candidate_fleet: Mapping[str, int],
) -> Dict[str, int]:
    """Removed/drained nodes per type: max(0, x_j^curr - x_j)."""
    curr = normalize_fleet(current_fleet)
    cand = normalize_fleet(candidate_fleet)
    return {
        t: count - cand.get(t, 0)
        for t, count in curr.items()
        if count - cand.get(t, 0) > 0
    }


def transition_overlap_cost(
    current_fleet: Mapping[str, int],
    candidate_fleet: Mapping[str, int],
    prices: Mapping[str, float],
    t_overlap_minutes: float = 5.0,
) -> float:
    """Make-before-break overlap cost: (t_overlap / 60) * sum_j c_j * max(0, x_j - x_j^curr)."""
    if t_overlap_minutes < 0.0:
        raise ValueError(f"t_overlap_minutes must be >= 0, got {t_overlap_minutes}")
    added = fleet_added_nodes(current_fleet, candidate_fleet)
    _validate_prices(added, prices)
    added_hourly = sum(float(prices[t]) * count for t, count in added.items())
    return (t_overlap_minutes / 60.0) * added_hourly


def _resolve_config(
    config: Optional[TransitionConfig],
    t_overlap_minutes: Optional[float],
    horizon_hours: Optional[float],
    sensitivity_overlap_minutes: Optional[float],
) -> TransitionConfig:
    base = config if config is not None else TransitionConfig()
    if (
        t_overlap_minutes is None
        and horizon_hours is None
        and sensitivity_overlap_minutes is None
    ):
        return base
    return TransitionConfig(
        t_overlap_minutes=base.t_overlap_minutes if t_overlap_minutes is None else t_overlap_minutes,
        horizon_hours=base.horizon_hours if horizon_hours is None else horizon_hours,
        sensitivity_overlap_minutes=(
            base.sensitivity_overlap_minutes
            if sensitivity_overlap_minutes is None
            else sensitivity_overlap_minutes
        ),
    )


def amortized_hourly_objective(
    current_fleet: Mapping[str, int],
    candidate_fleet: Mapping[str, int],
    prices: Mapping[str, float],
    *,
    config: Optional[TransitionConfig] = None,
    t_overlap_minutes: Optional[float] = None,
    horizon_hours: Optional[float] = None,
) -> float:
    """Decision 2 amortized hourly objective: J(x | x^curr) = C_hourly(x) + C_overlap(x, x^curr) / H."""
    cfg = _resolve_config(config, t_overlap_minutes, horizon_hours, None)
    hourly = fleet_hourly_cost(candidate_fleet, prices)
    overlap = transition_overlap_cost(current_fleet, candidate_fleet, prices, cfg.t_overlap_minutes)
    return hourly + (overlap / cfg.horizon_hours)


def decide_transition(
    current_fleet: Mapping[str, int],
    candidate_fleet: Mapping[str, int],
    prices: Mapping[str, float],
    *,
    current_is_feasible: bool,
    config: Optional[TransitionConfig] = None,
    t_overlap_minutes: Optional[float] = None,
    horizon_hours: Optional[float] = None,
    sensitivity_overlap_minutes: Optional[float] = None,
    eps: float = 1e-12,
) -> TransitionDecision:
    """Evaluate Hold vs. Reshape using Decision 2 hysteresis gating.

    1. If `current_fleet` is infeasible for the next window's P75 demand -> RESHAPE_SCALE_UP.
    2. Else if J(candidate | current) < C_hourly(current) - eps -> RESHAPE_CONSOLIDATE.
    3. Else -> HOLD (zero overlap cost, zero node churn).
    """
    cfg = _resolve_config(config, t_overlap_minutes, horizon_hours, sensitivity_overlap_minutes)

    curr = normalize_fleet(current_fleet)
    cand = normalize_fleet(candidate_fleet)
    _validate_prices(curr, prices)
    _validate_prices(cand, prices)

    curr_hourly = fleet_hourly_cost(curr, prices)
    cand_hourly = fleet_hourly_cost(cand, prices)
    added = fleet_added_nodes(curr, cand)
    removed = fleet_removed_nodes(curr, cand)

    cand_overlap = transition_overlap_cost(curr, cand, prices, cfg.t_overlap_minutes)
    cand_sens_overlap = transition_overlap_cost(curr, cand, prices, cfg.sensitivity_overlap_minutes)
    cand_amortized = cand_hourly + (cand_overlap / cfg.horizon_hours)

    if curr == cand:
        if not current_is_feasible:
            raise ValueError("Candidate fleet is identical to an infeasible current fleet")
        return TransitionDecision(
            action="HOLD",
            current_fleet=curr,
            candidate_fleet=cand,
            target_fleet=dict(curr),
            added_nodes={},
            removed_nodes={},
            current_hourly_cost=curr_hourly,
            candidate_hourly_cost=cand_hourly,
            target_hourly_cost=curr_hourly,
            candidate_amortized_hourly_cost=cand_amortized,
            overlap_cost=0.0,
            sensitivity_overlap_cost=0.0,
            amortized_savings_per_hr=0.0,
            horizon_net_savings=0.0,
            t_overlap_minutes=cfg.t_overlap_minutes,
            horizon_hours=cfg.horizon_hours,
            sensitivity_overlap_minutes=cfg.sensitivity_overlap_minutes,
        )

    amortized_savings = curr_hourly - cand_amortized
    if not current_is_feasible:
        return TransitionDecision(
            action="RESHAPE_SCALE_UP",
            current_fleet=curr,
            candidate_fleet=cand,
            target_fleet=dict(cand),
            added_nodes=added,
            removed_nodes=removed,
            current_hourly_cost=curr_hourly,
            candidate_hourly_cost=cand_hourly,
            target_hourly_cost=cand_hourly,
            candidate_amortized_hourly_cost=cand_amortized,
            overlap_cost=cand_overlap,
            sensitivity_overlap_cost=cand_sens_overlap,
            amortized_savings_per_hr=amortized_savings,
            horizon_net_savings=amortized_savings * cfg.horizon_hours,
            t_overlap_minutes=cfg.t_overlap_minutes,
            horizon_hours=cfg.horizon_hours,
            sensitivity_overlap_minutes=cfg.sensitivity_overlap_minutes,
        )

    if amortized_savings > eps:
        return TransitionDecision(
            action="RESHAPE_CONSOLIDATE",
            current_fleet=curr,
            candidate_fleet=cand,
            target_fleet=dict(cand),
            added_nodes=added,
            removed_nodes=removed,
            current_hourly_cost=curr_hourly,
            candidate_hourly_cost=cand_hourly,
            target_hourly_cost=cand_hourly,
            candidate_amortized_hourly_cost=cand_amortized,
            overlap_cost=cand_overlap,
            sensitivity_overlap_cost=cand_sens_overlap,
            amortized_savings_per_hr=amortized_savings,
            horizon_net_savings=amortized_savings * cfg.horizon_hours,
            t_overlap_minutes=cfg.t_overlap_minutes,
            horizon_hours=cfg.horizon_hours,
            sensitivity_overlap_minutes=cfg.sensitivity_overlap_minutes,
        )

    return TransitionDecision(
        action="HOLD",
        current_fleet=curr,
        candidate_fleet=cand,
        target_fleet=dict(curr),
        added_nodes={},
        removed_nodes={},
        current_hourly_cost=curr_hourly,
        candidate_hourly_cost=cand_hourly,
        target_hourly_cost=curr_hourly,
        candidate_amortized_hourly_cost=cand_amortized,
        overlap_cost=0.0,
        sensitivity_overlap_cost=0.0,
        amortized_savings_per_hr=0.0,
        horizon_net_savings=0.0,
        t_overlap_minutes=cfg.t_overlap_minutes,
        horizon_hours=cfg.horizon_hours,
        sensitivity_overlap_minutes=cfg.sensitivity_overlap_minutes,
    )


def select_next_static_fleet(
    current_fleet: Mapping[str, int],
    prices: Mapping[str, float],
    *,
    is_feasible_fn: Callable[[Dict[str, int]], bool],
    solve_fn: Callable[[], Mapping[str, int]],
    config: Optional[TransitionConfig] = None,
    t_overlap_minutes: Optional[float] = None,
    horizon_hours: Optional[float] = None,
    sensitivity_overlap_minutes: Optional[float] = None,
) -> TransitionDecision:
    """High-level isolated wrapper injecting feasibility & solver callbacks."""
    curr = normalize_fleet(current_fleet)
    current_feasible = bool(is_feasible_fn(curr))
    candidate = normalize_fleet(solve_fn())
    return decide_transition(
        curr,
        candidate,
        prices,
        current_is_feasible=current_feasible,
        config=config,
        t_overlap_minutes=t_overlap_minutes,
        horizon_hours=horizon_hours,
        sensitivity_overlap_minutes=sensitivity_overlap_minutes,
    )