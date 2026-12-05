"""Unit tests for transition-aware Decision 2 gating."""
from __future__ import annotations

import pytest

from kubeopt_dynamic.transition import (
    TransitionConfig,
    amortized_hourly_objective,
    decide_transition,
    fleet_added_nodes,
    fleet_hourly_cost,
    fleet_removed_nodes,
    select_next_static_fleet,
    transition_overlap_cost,
)

# Real eu-west-1 On-Demand hourly USD prices from catalog_eu_west_1.json
PRICES = {
    "c7a.medium": 0.05506,
    "c6a.large": 0.08208,
    "c6a.xlarge": 0.16416,
    "c6a.2xlarge": 0.32832,
    "c6a.4xlarge": 0.65664,
    "m6a.xlarge": 0.19260,
    "m6a.4xlarge": 0.77040,
    "r6a.large": 0.12690,
    "r6a.xlarge": 0.25380,
    "r6a.2xlarge": 0.50760,
    "r6a.4xlarge": 1.01520,
}


def test_zero_overlap_when_fleet_unchanged() -> None:
    fleet = {"r6a.large": 1, "m6a.4xlarge": 1}
    assert transition_overlap_cost(fleet, fleet, PRICES, t_overlap_minutes=5.0) == 0.0

    decision = decide_transition(
        fleet,
        {"r6a.large": 1, "m6a.4xlarge": 1, "c6a.large": 0},
        PRICES,
        current_is_feasible=True,
        t_overlap_minutes=5.0,
        horizon_hours=4.0,
    )
    assert decision.action == "HOLD"
    assert decision.overlap_cost == 0.0
    assert decision.sensitivity_overlap_cost == 0.0
    assert decision.added_nodes == {}
    assert decision.removed_nodes == {}


def test_partial_reuse_bills_overlap_only_on_newly_added_nodes() -> None:
    # Keep 1x m6a.4xlarge, add 1x m6a.4xlarge + 1x c7a.medium, drain 1x r6a.large
    curr = {"r6a.large": 1, "m6a.4xlarge": 1}
    cand = {"m6a.4xlarge": 2, "c7a.medium": 1}

    assert fleet_added_nodes(curr, cand) == {"m6a.4xlarge": 1, "c7a.medium": 1}
    assert fleet_removed_nodes(curr, cand) == {"r6a.large": 1}

    expected_5m = (5.0 / 60.0) * (PRICES["m6a.4xlarge"] + PRICES["c7a.medium"])
    expected_10m = (10.0 / 60.0) * (PRICES["m6a.4xlarge"] + PRICES["c7a.medium"])

    assert transition_overlap_cost(curr, cand, PRICES, t_overlap_minutes=5.0) == pytest.approx(expected_5m, abs=1e-12)
    assert transition_overlap_cost(curr, cand, PRICES, t_overlap_minutes=10.0) == pytest.approx(expected_10m, abs=1e-12)


def test_micro_dip_is_held_when_overlap_exceeds_horizon_savings() -> None:
    # 1x r6a.2xlarge ($0.5076/hr) -> 1x m6a.xlarge + 1x r6a.xlarge ($0.4464/hr)
    # saves $0.0612/hr, but spinning up both replacement nodes costs (5/60) * $0.4464 = $0.0372.
    # Over a 0.5h window, savings ($0.0306) < overlap ($0.0372) -> MUST HOLD.
    curr = {"r6a.2xlarge": 1}
    cand = {"m6a.xlarge": 1, "r6a.xlarge": 1}

    j_cand = amortized_hourly_objective(
        curr, cand, PRICES, t_overlap_minutes=5.0, horizon_hours=0.5
    )
    assert j_cand > fleet_hourly_cost(curr, PRICES)

    decision = decide_transition(
        curr,
        cand,
        PRICES,
        current_is_feasible=True,
        t_overlap_minutes=5.0,
        horizon_hours=0.5,
    )
    assert decision.action == "HOLD"
    assert decision.target_fleet == curr
    assert decision.overlap_cost == 0.0
    assert decision.added_nodes == {}
    assert decision.removed_nodes == {}


def test_sustained_overnight_drop_triggers_n_to_m_consolidation() -> None:
    # Same N->M consolidation over H=4h: savings ($0.2448) >> overlap ($0.0372) -> CONSOLIDATE.
    curr = {"r6a.2xlarge": 1}
    cand = {"m6a.xlarge": 1, "r6a.xlarge": 1}

    decision = decide_transition(
        curr,
        cand,
        PRICES,
        current_is_feasible=True,
        t_overlap_minutes=5.0,
        horizon_hours=4.0,
    )
    expected_overlap_5m = (5.0 / 60.0) * (PRICES["m6a.xlarge"] + PRICES["r6a.xlarge"])
    expected_net = (PRICES["r6a.2xlarge"] - (PRICES["m6a.xlarge"] + PRICES["r6a.xlarge"])) * 4.0 - expected_overlap_5m

    assert decision.action == "RESHAPE_CONSOLIDATE"
    assert decision.target_fleet == cand
    assert decision.added_nodes == cand
    assert decision.removed_nodes == curr
    assert decision.overlap_cost == pytest.approx(expected_overlap_5m, abs=1e-12)
    assert decision.sensitivity_overlap_cost == pytest.approx(2.0 * expected_overlap_5m, abs=1e-12)
    assert decision.horizon_net_savings == pytest.approx(expected_net, abs=1e-12)


def test_infeasible_current_fleet_always_scales_up_regardless_of_overlap() -> None:
    curr = {"m6a.xlarge": 1, "r6a.xlarge": 1}
    cand = {"r6a.large": 1, "m6a.4xlarge": 1}

    decision = decide_transition(
        curr,
        cand,
        PRICES,
        current_is_feasible=False,
        t_overlap_minutes=5.0,
        horizon_hours=4.0,
    )
    expected_overlap = (5.0 / 60.0) * (PRICES["r6a.large"] + PRICES["m6a.4xlarge"])

    assert decision.action == "RESHAPE_SCALE_UP"
    assert decision.target_fleet == cand
    assert decision.overlap_cost == pytest.approx(expected_overlap, abs=1e-12)
    assert decision.sensitivity_overlap_cost == pytest.approx(2.0 * expected_overlap, abs=1e-12)


def test_sensitivity_overlap_is_exact_linear_multiple() -> None:
    curr = {"m6a.4xlarge": 1}
    cand = {"m6a.4xlarge": 2, "c6a.4xlarge": 1}
    cfg = TransitionConfig(t_overlap_minutes=5.0, horizon_hours=4.0, sensitivity_overlap_minutes=10.0)

    decision = decide_transition(curr, cand, PRICES, current_is_feasible=False, config=cfg)
    assert decision.sensitivity_overlap_cost == pytest.approx(2.0 * decision.overlap_cost, abs=1e-12)


def test_config_from_env_and_direct_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBEOPT_T_OVERLAP_MINUTES", "7.5")
    monkeypatch.setenv("KUBEOPT_HORIZON_HOURS", "6.0")
    monkeypatch.setenv("KUBEOPT_SENSITIVITY_OVERLAP_MINUTES", "15.0")

    cfg = TransitionConfig.from_env()
    assert cfg.t_overlap_minutes == 7.5
    assert cfg.horizon_hours == 6.0
    assert cfg.sensitivity_overlap_minutes == 15.0

    # Keyword override replaces only the explicitly passed parameter
    decision = decide_transition(
        {"r6a.2xlarge": 1},
        {"m6a.xlarge": 1, "r6a.xlarge": 1},
        PRICES,
        current_is_feasible=True,
        config=cfg,
        t_overlap_minutes=3.0,
    )
    assert decision.t_overlap_minutes == 3.0
    assert decision.horizon_hours == 6.0
    assert decision.sensitivity_overlap_minutes == 15.0


def test_select_next_static_fleet_callback_integration() -> None:
    called = {"feasible": 0, "solve": 0}

    def fake_feasible(fleet: dict[str, int]) -> bool:
        called["feasible"] += 1
        return fleet == {"r6a.2xlarge": 1}

    def fake_solve() -> dict[str, int]:
        called["solve"] += 1
        return {"m6a.xlarge": 1, "r6a.xlarge": 1}

    decision = select_next_static_fleet(
        {"r6a.2xlarge": 1},
        PRICES,
        is_feasible_fn=fake_feasible,
        solve_fn=fake_solve,
        t_overlap_minutes=5.0,
        horizon_hours=4.0,
    )
    assert called == {"feasible": 1, "solve": 1}
    assert decision.action == "RESHAPE_CONSOLIDATE"
    assert decision.target_fleet == {"m6a.xlarge": 1, "r6a.xlarge": 1}


def test_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        TransitionConfig(t_overlap_minutes=-1.0)
    with pytest.raises(ValueError):
        TransitionConfig(horizon_hours=0.0)
    with pytest.raises(ValueError):
        fleet_hourly_cost({"c6a.large": -1}, PRICES)
    with pytest.raises(TypeError):
        fleet_hourly_cost({"c6a.large": True}, PRICES)  # type: ignore[dict-item]
    with pytest.raises(KeyError):
        fleet_hourly_cost({"unknown.xlarge": 1}, PRICES)
    with pytest.raises(ValueError):
        decide_transition({"c6a.large": 1}, {"c6a.large": 1}, PRICES, current_is_feasible=False)