"""Azure Public Dataset V2 (2019) vmtable trace ingestion and causal splitting.

Reads the 30-day (720-hour) `vmtable.csv.gz` archive (11 columns per schema.csv)
and computes exact time-weighted hourly active allocated resources via an O(1)-per-VM
sweep-line difference array:
    - allocated_vcpu
    - allocated_ram_gb
    - active_vms
    - interactive_vcpu
    - delay_insensitive_vcpu

Caches the compact 720-row hourly CSV locally (~40 KB) for deterministic offline runs.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import math
import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Tuple

import numpy as np

AZURE_V2_VMTABLE_URL = (
    "https://github.com/Azure/AzurePublicDataset/releases/download/"
    "dataset-v2/trace_data_vmtable_vmtable.csv.gz"
)
DEFAULT_HOURS_30D = 720
SECONDS_PER_HOUR = 3600

CSV_COLUMNS = (
    "hour",
    "allocated_vcpu",
    "allocated_ram_gb",
    "active_vms",
    "interactive_vcpu",
    "delay_insensitive_vcpu",
)


@dataclass(frozen=True)
class HourlyTrace:
    """Gap-free, monotonically indexed hourly resource demand trace."""

    hours: np.ndarray                   # shape (T,), int64: 0, 1, ..., T-1
    allocated_vcpu: np.ndarray          # shape (T,), float64
    allocated_ram_gb: np.ndarray        # shape (T,), float64
    active_vms: np.ndarray              # shape (T,), float64
    interactive_vcpu: np.ndarray        # shape (T,), float64
    delay_insensitive_vcpu: np.ndarray  # shape (T,), float64

    @property
    def n_hours(self) -> int:
        return int(self.hours.size)

    def series(self, column: str = "allocated_vcpu") -> np.ndarray:
        valid = {
            "allocated_vcpu": self.allocated_vcpu,
            "allocated_ram_gb": self.allocated_ram_gb,
            "active_vms": self.active_vms,
            "interactive_vcpu": self.interactive_vcpu,
            "delay_insensitive_vcpu": self.delay_insensitive_vcpu,
        }
        if column not in valid:
            raise ValueError(f"Unknown trace column {column!r}; expected one of {tuple(valid)}")
        return valid[column].copy()


@dataclass(frozen=True)
class CausalSplit:
    """Strictly causal train/test split with training-only normalization baseline."""

    column: str
    train_hours: np.ndarray
    train_values: np.ndarray
    test_hours: np.ndarray
    test_values: np.ndarray
    ref_baseline: float                 # median(train_values), strictly zero-leakage
    train_multipliers: np.ndarray       # train_values / ref_baseline
    test_multipliers: np.ndarray        # test_values / ref_baseline


def parse_bucket_value(raw: str) -> float:
    """Parse Azure V2 core/RAM bucket strings (e.g., '2', '8', '0.75', '>24', '>64').

    For open-ended upper buckets ('>24', '>64'), uses the conservative lower bound
    (24.0, 64.0) deterministically.
    """
    token = raw.strip()
    if not token:
        raise ValueError("Empty bucket token")
    cleaned = token.lstrip("><= ")
    val = float(cleaned)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"Invalid bucket value: {raw!r}")
    return val


def _add_interval(
    diff: np.ndarray,
    partial: np.ndarray,
    t_start: int,
    t_end: int,
    val: float,
    max_sec: int,
) -> None:
    s = 0 if t_start < 0 else t_start
    e = max_sec if t_end > max_sec else t_end
    if e <= s or val == 0.0:
        return
    h0 = s // SECONDS_PER_HOUR
    h1 = (e - 1) // SECONDS_PER_HOUR
    if h0 == h1:
        partial[h0] += val * ((e - s) / SECONDS_PER_HOUR)
    else:
        partial[h0] += val * ((((h0 + 1) * SECONDS_PER_HOUR) - s) / SECONDS_PER_HOUR)
        partial[h1] += val * ((e - (h1 * SECONDS_PER_HOUR)) / SECONDS_PER_HOUR)
        if h0 + 1 < h1:
            diff[h0 + 1] += val
            diff[h1] -= val


def aggregate_vmtable_rows(
    lines: Iterable[str],
    n_hours: int = DEFAULT_HOURS_30D,
    progress_every: int = 0,
) -> Tuple[HourlyTrace, int]:
    """Compute exact time-weighted hourly capacity from raw vmtable CSV lines.

    Returns (HourlyTrace, processed_vm_rows).
    """
    if n_hours < 1:
        raise ValueError("n_hours must be >= 1")
    max_sec = n_hours * SECONDS_PER_HOUR

    d_vcpu = np.zeros(n_hours + 1, dtype=np.float64)
    p_vcpu = np.zeros(n_hours, dtype=np.float64)

    d_ram = np.zeros(n_hours + 1, dtype=np.float64)
    p_ram = np.zeros(n_hours, dtype=np.float64)

    d_vms = np.zeros(n_hours + 1, dtype=np.float64)
    p_vms = np.zeros(n_hours, dtype=np.float64)

    d_inter = np.zeros(n_hours + 1, dtype=np.float64)
    p_inter = np.zeros(n_hours, dtype=np.float64)

    d_delay = np.zeros(n_hours + 1, dtype=np.float64)
    p_delay = np.zeros(n_hours, dtype=np.float64)

    reader = csv.reader(lines)
    rows_processed = 0
    for row in reader:
        if len(row) < 11:
            continue
        try:
            t_created = int(row[3])
            t_deleted = int(row[4])
            vcpu = parse_bucket_value(row[9])
            ram_gb = parse_bucket_value(row[10])
        except ValueError:
            # Skip header row if present
            if rows_processed == 0:
                continue
            raise

        rows_processed += 1
        if progress_every > 0 and rows_processed % progress_every == 0:
            print(f"  parsed {rows_processed:,} VM records...", flush=True)

        if t_deleted <= t_created:
            continue

        _add_interval(d_vcpu, p_vcpu, t_created, t_deleted, vcpu, max_sec)
        _add_interval(d_ram, p_ram, t_created, t_deleted, ram_gb, max_sec)
        _add_interval(d_vms, p_vms, t_created, t_deleted, 1.0, max_sec)

        cat = row[8].strip().lower()
        if "interactive" in cat:
            _add_interval(d_inter, p_inter, t_created, t_deleted, vcpu, max_sec)
        elif "delay" in cat:
            _add_interval(d_delay, p_delay, t_created, t_deleted, vcpu, max_sec)

    trace = HourlyTrace(
        hours=np.arange(n_hours, dtype=np.int64),
        allocated_vcpu=np.cumsum(d_vcpu[:n_hours]) + p_vcpu,
        allocated_ram_gb=np.cumsum(d_ram[:n_hours]) + p_ram,
        active_vms=np.cumsum(d_vms[:n_hours]) + p_vms,
        interactive_vcpu=np.cumsum(d_inter[:n_hours]) + p_inter,
        delay_insensitive_vcpu=np.cumsum(d_delay[:n_hours]) + p_delay,
    )
    validate_hourly_trace(trace)
    return trace, rows_processed


def validate_hourly_trace(trace: HourlyTrace) -> None:
    """Enforce monotonic hourly index, finite non-negative values, and zero gaps."""
    n = trace.n_hours
    if n < 1:
        raise ValueError("Trace cannot be empty")
    expected_hours = np.arange(n, dtype=np.int64)
    if not np.array_equal(trace.hours, expected_hours):
        raise ValueError("Trace hours must be contiguous 0..T-1")
    for name in CSV_COLUMNS[1:]:
        arr = getattr(trace, name)
        if arr.shape != (n,):
            raise ValueError(f"Column {name!r} length mismatch: {arr.shape} vs ({n},)")
        if not np.all(np.isfinite(arr)):
            raise ValueError(f"Column {name!r} contains NaN or Inf")
        if np.any(arr < -1e-9):
            raise ValueError(f"Column {name!r} contains negative values")


def save_hourly_trace(trace: HourlyTrace, path: Path) -> None:
    validate_hourly_trace(trace)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for i in range(trace.n_hours):
            writer.writerow(
                [
                    int(trace.hours[i]),
                    f"{trace.allocated_vcpu[i]:.6f}",
                    f"{trace.allocated_ram_gb[i]:.6f}",
                    f"{trace.active_vms[i]:.6f}",
                    f"{trace.interactive_vcpu[i]:.6f}",
                    f"{trace.delay_insensitive_vcpu[i]:.6f}",
                ]
            )
    os.replace(tmp_path, path)


def load_hourly_trace(path: Path) -> HourlyTrace:
    hours, vcpu, ram, vms, inter, delay = [], [], [], [], [], []
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or tuple(reader.fieldnames) != CSV_COLUMNS:
            raise ValueError(f"Unexpected CSV header in {path}: {reader.fieldnames}")
        for row in reader:
            hours.append(int(row["hour"]))
            vcpu.append(float(row["allocated_vcpu"]))
            ram.append(float(row["allocated_ram_gb"]))
            vms.append(float(row["active_vms"]))
            inter.append(float(row["interactive_vcpu"]))
            delay.append(float(row["delay_insensitive_vcpu"]))
    trace = HourlyTrace(
        hours=np.asarray(hours, dtype=np.int64),
        allocated_vcpu=np.asarray(vcpu, dtype=np.float64),
        allocated_ram_gb=np.asarray(ram, dtype=np.float64),
        active_vms=np.asarray(vms, dtype=np.float64),
        interactive_vcpu=np.asarray(inter, dtype=np.float64),
        delay_insensitive_vcpu=np.asarray(delay, dtype=np.float64),
    )
    validate_hourly_trace(trace)
    return trace


def ensure_azure_v2_hourly_trace(
    cache_csv: Path = Path("artifacts/traces/azure_v2_hourly_30d.csv"),
    raw_gz_path: Path = Path("artifacts/traces/raw/vmtable.csv.gz"),
    keep_raw: bool = False,
    url: str = AZURE_V2_VMTABLE_URL,
    n_hours: int = DEFAULT_HOURS_30D,
) -> HourlyTrace:
    """Return cached 30-day hourly trace, downloading and parsing vmtable.csv.gz once if absent."""
    if cache_csv.exists():
        return load_hourly_trace(cache_csv)

    raw_gz_path.parent.mkdir(parents=True, exist_ok=True)
    downloaded_now = False
    if not raw_gz_path.exists():
        part_path = raw_gz_path.with_suffix(raw_gz_path.suffix + ".part")
        print(f"Downloading Azure V2 vmtable (~417 MB) -> {raw_gz_path} ...", flush=True)
        with urllib.request.urlopen(url) as resp, part_path.open("wb") as out:
            total = int(resp.headers.get("Content-Length", "0") or 0)
            read_bytes = 0
            next_report = 50 * 1024 * 1024
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                read_bytes += len(chunk)
                if read_bytes >= next_report:
                    pct = f" ({read_bytes * 100.0 / total:.1f}%)" if total > 0 else ""
                    print(f"  downloaded {read_bytes / (1024 * 1024):.0f} MB{pct}", flush=True)
                    next_report += 50 * 1024 * 1024
        os.replace(part_path, raw_gz_path)
        downloaded_now = True

    print(f"Aggregating {raw_gz_path} into {n_hours} exact hourly buckets...", flush=True)
    with gzip.open(raw_gz_path, "rt", encoding="utf-8", errors="replace") as gz:
        trace, n_rows = aggregate_vmtable_rows(gz, n_hours=n_hours, progress_every=500_000)
    save_hourly_trace(trace, cache_csv)
    print(f"Saved {n_hours}-hour trace ({n_rows:,} VMs processed) -> {cache_csv}", flush=True)

    if downloaded_now and not keep_raw:
        raw_gz_path.unlink(missing_ok=True)
        print(f"Removed temporary raw archive {raw_gz_path} (use --keep-raw to retain).", flush=True)

    return trace


def make_causal_split(
    trace: HourlyTrace,
    train_days: int = 15,
    test_days: int = 1,
    start_day: int = 0,
    column: str = "allocated_vcpu",
) -> CausalSplit:
    """Slice a strictly causal train/test window and normalize using training median only."""
    if train_days < 1 or test_days < 1 or start_day < 0:
        raise ValueError("train_days >= 1, test_days >= 1, start_day >= 0 required")
    t0 = start_day * 24
    t_split = t0 + train_days * 24
    t_end = t_split + test_days * 24
    if t_end > trace.n_hours:
        raise ValueError(
            f"Requested window [{t0}, {t_end}) exceeds trace length ({trace.n_hours} hours)"
        )

    vals = trace.series(column)
    train_vals = vals[t0:t_split]
    test_vals = vals[t_split:t_end]
    ref = float(np.median(train_vals))
    if ref <= 0.0:
        raise ValueError(f"Training median for {column!r} must be > 0, got {ref}")

    return CausalSplit(
        column=column,
        train_hours=trace.hours[t0:t_split].copy(),
        train_values=train_vals.copy(),
        test_hours=trace.hours[t_split:t_end].copy(),
        test_values=test_vals.copy(),
        ref_baseline=ref,
        train_multipliers=train_vals / ref,
        test_multipliers=test_vals / ref,
    )


def _main() -> None:
    parser = argparse.ArgumentParser(description="Build/inspect Azure V2 30-day hourly trace cache.")
    parser.add_argument("--cache", type=Path, default=Path("artifacts/traces/azure_v2_hourly_30d.csv"))
    parser.add_argument("--keep-raw", action="store_true", help="Keep raw 417 MB vmtable.csv.gz after parsing.")
    args = parser.parse_args()

    trace = ensure_azure_v2_hourly_trace(cache_csv=args.cache, keep_raw=args.keep_raw)
    print("\n=== Azure V2 30-Day Hourly Trace Summary ===")
    print(f"Hours: {trace.n_hours} ({trace.n_hours // 24} days)")
    for col in CSV_COLUMNS[1:]:
        s = trace.series(col)
        print(
            f"  {col:24s} | min={s.min():12,.1f} | med={np.median(s):12,.1f} "
            f"| max={s.max():12,.1f} | peak/min={s.max() / max(s.min(), 1e-9):.2f}x"
        )
    split = make_causal_split(trace, train_days=15, test_days=1, column="allocated_vcpu")
    print(
        f"\nDefault split (Days 1-15 train, Day 16 test) | ref_median={split.ref_baseline:,.1f} vCPU "
        f"| train_m=[{split.train_multipliers.min():.3f}, {split.train_multipliers.max():.3f}] "
        f"| test_m=[{split.test_multipliers.min():.3f}, {split.test_multipliers.max():.3f}]"
    )


if __name__ == "__main__":
    _main()