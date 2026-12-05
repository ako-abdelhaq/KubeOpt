"""Isolated dynamic scaling extension for KubeOpt."""

from .transition import (
    TransitionConfig,
    TransitionDecision,
    amortized_hourly_objective,
    decide_transition,
    fleet_added_nodes,
    fleet_hourly_cost,
    fleet_removed_nodes,
    normalize_fleet,
    select_next_static_fleet,
    transition_overlap_cost,
)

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