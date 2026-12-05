from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from kubeopt_dynamic.trace_loader import (
    aggregate_vmtable_rows,
    load_hourly_trace,
    make_causal_split,
    parse_bucket_value,
    save_hourly_trace,
)


def _row(t0: int, t1: int, cat: str, vcpu: str, ram: str) -> str:
    return f"vm,sub,dep,{t0},{t1},50.0,25.0,45.0,{cat},{vcpu},{ram}"


def test_parse_bucket_value_handles_numeric_and_open_ended():
    assert parse_bucket_value("2") == 2.0
    assert parse_bucket_value("0.75") == 0.75
    assert parse_bucket_value(">24") == 24.0
    assert parse_bucket_value(">64") == 64.0
    assert parse_bucket_value(" <=2 ") == 2.0
    with pytest.raises(ValueError):
        parse_bucket_value("")
    with pytest.raises(ValueError):
        parse_bucket_value("-4")


def test_sweep_line_matches_exact_second_by_second_reference():
    n_hours = 6
    rng = np.random.default_rng(7)
    lines = ["vm id,sub,dep,timestamp vm created,timestamp vm deleted,max,avg,p95,cat,cores,ram"]
    ref_vcpu = np.zeros(n_hours * 3600, dtype=np.float64)
    ref_ram = np.zeros(n_hours * 3600, dtype=np.float64)
    ref_inter = np.zeros(n_hours * 3600, dtype=np.float64)

    # Edge cases + 150 random VMs
    cases = [
        (0, n_hours * 3600, "Interactive", "4", "8"),
        (1800, 9000, "Delay-insensitive", ">24", ">64"),
        (100, 1900, "Interactive", "2", "4"),
        (5000, 5000, "Interactive", "8", "16"),  # zero-duration ignored
        (-500, 4000, "Unknown", "1", "2"),       # clipped at 0
        (20000, 99999, "Interactive", "4", "16"),  # clipped at end
    ]
    for _ in range(150):
        a = int(rng.integers(0, n_hours * 3600))
        b = int(rng.integers(a, n_hours * 3600 + 1))
        cat = str(rng.choice(["Interactive", "Delay-insensitive", "Unknown"]))
        vcpu = str(rng.choice(["2", "4", "8", ">24"]))
        ram = str(rng.choice(["4", "8", "16", ">64"]))
        cases.append((a, b, cat, vcpu, ram))

    for t0, t1, cat, vcpu_s, ram_s in cases:
        lines.append(_row(t0, t1, cat, vcpu_s, ram_s))
        s = max(0, t0)
        e = min(n_hours * 3600, t1)
        if e > s:
            vc = parse_bucket_value(vcpu_s)
            rm = parse_bucket_value(ram_s)
            ref_vcpu[s:e] += vc
            ref_ram[s:e] += rm
            if cat == "Interactive":
                ref_inter[s:e] += vc

    trace, count = aggregate_vmtable_rows(lines, n_hours=n_hours)
    assert count == len(cases)
    assert np.allclose(trace.allocated_vcpu, ref_vcpu.reshape(n_hours, 3600).mean(axis=1), atol=1e-11)
    assert np.allclose(trace.allocated_ram_gb, ref_ram.reshape(n_hours, 3600).mean(axis=1), atol=1e-11)
    assert np.allclose(trace.interactive_vcpu, ref_inter.reshape(n_hours, 3600).mean(axis=1), atol=1e-11)


def test_csv_roundtrip_and_zero_leakage_causal_split(tmp_path: Path):
    # 20 days = 480 hours; make Days 1-15 constant 100, Days 16-20 jump to 1000
    lines = []
    for h in range(480):
        val = "100" if h < 360 else "1000"
        lines.append(_row(h * 3600, (h + 1) * 3600, "Interactive", val, val))
    trace, _ = aggregate_vmtable_rows(lines, n_hours=480)

    csv_path = tmp_path / "trace.csv"
    save_hourly_trace(trace, csv_path)
    loaded = load_hourly_trace(csv_path)
    assert np.allclose(loaded.allocated_vcpu, trace.allocated_vcpu)

    split = make_causal_split(loaded, train_days=15, test_days=1, column="allocated_vcpu")
    assert split.train_values.size == 360
    assert split.test_values.size == 24
    # Baseline must use ONLY Days 1-15 (median=100), completely unaffected by Day 16 jump (1000)
    assert split.ref_baseline == pytest.approx(100.0)
    assert np.allclose(split.train_multipliers, 1.0)
    assert np.allclose(split.test_multipliers, 10.0)