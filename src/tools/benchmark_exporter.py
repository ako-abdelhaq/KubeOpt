#!/usr/bin/env python3
"""
KubeOpt Telemetry & Benchmark Exporter (Milestone A3 / A6)
Exports correlated Prometheus range series and cluster metadata to results/<experiment_id>/
"""

import argparse
import csv
import datetime
import json
import os
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

PROMETHEUS_QUERIES = {
    # 1. Application Metrics (via Envoy Gateway & Kubelet)
    "app_rps": 'sum(rate(envoy_http_downstream_rq_total{namespace="envoy-gateway-system"}[1m]))',
    "app_latency_p50_ms": 'histogram_quantile(0.50, sum(rate(envoy_http_downstream_rq_time_bucket{namespace="envoy-gateway-system"}[1m])) by (le))',
    "app_latency_p95_ms": 'histogram_quantile(0.95, sum(rate(envoy_http_downstream_rq_time_bucket{namespace="envoy-gateway-system"}[1m])) by (le))',
    "app_latency_p99_ms": 'histogram_quantile(0.99, sum(rate(envoy_http_downstream_rq_time_bucket{namespace="envoy-gateway-system"}[1m])) by (le))',
    "app_http_5xx_rate_pct": '100 * (sum(rate(envoy_http_downstream_rq_xx{namespace="envoy-gateway-system", envoy_response_code_class="5"}[1m])) / clamp_min(sum(rate(envoy_http_downstream_rq_total{namespace="envoy-gateway-system"}[1m])), 0.001))',
    "app_cpu_cores": 'sum(rate(container_cpu_usage_seconds_total{namespace="production", pod=~"ako-project-dep-.*", container!=""}[1m]))',
    "app_memory_mib": 'sum(container_memory_working_set_bytes{namespace="production", pod=~"ako-project-dep-.*", container!=""}) / 1048576',
    "app_desired_replicas": 'sum(kube_deployment_spec_replicas{namespace="production", deployment="ako-project-dep"})',
    "app_ready_replicas": 'sum(kube_deployment_status_replicas_available{namespace="production", deployment="ako-project-dep"})',
    # 2. Kubernetes & Scheduling Metrics
    "k8s_pending_pods": 'sum(kube_pod_status_phase{namespace="production", phase="Pending"})',
    "k8s_ready_nodes_total": 'sum(kube_node_status_condition{condition="Ready", status="true"})',
    "k8s_nodes_by_pool": 'count(kube_node_labels) by (label_karpenter_sh_nodepool, label_kubeopt_io_capacity_mode, label_node_kubernetes_io_instance_type, label_topology_kubernetes_io_zone)',
    "k8s_node_allocatable_cpu": 'sum(kube_node_status_allocatable{resource="cpu"}) by (node)',
    "k8s_node_allocatable_memory_mib": 'sum(kube_node_status_allocatable{resource="memory"}) by (node) / 1048576',
    # 3. Karpenter Lifecycle & Provisioning Metrics
    "karpenter_nodeclaims_created": 'sum(karpenter_nodeclaims_created_total) by (nodepool)',
    "karpenter_nodeclaims_launched": 'sum(karpenter_nodeclaims_launched_total) by (nodepool)',
    "karpenter_nodeclaims_initialized": 'sum(karpenter_nodeclaims_initialized_total) by (nodepool)',
    "karpenter_nodeclaims_disrupted": 'sum(karpenter_nodeclaims_disrupted_total) by (nodepool)',
    "karpenter_pod_startup_p95_s": 'histogram_quantile(0.95, sum(rate(karpenter_pods_startup_duration_seconds_bucket[5m])) by (le))',
    # 4. Stateful Dependency Metrics (PostgreSQL & NATS)
    "postgres_commits_per_sec": 'sum(rate(pg_stat_database_xact_commit{datname="todos_db"}[1m]))',
    "postgres_active_connections": 'sum(pg_stat_database_numbackends{datname="todos_db"})',
    "nats_in_msgs_per_sec": 'sum(rate(gnatsd_varz_in_msgs[1m]))',
    "nats_out_msgs_per_sec": 'sum(rate(gnatsd_varz_out_msgs[1m]))',
}


def query_prometheus_range(prom_url: str, query: str, start_ts: float, end_ts: float, step: str = "15s") -> dict:
    params = urllib.parse.urlencode({
        "query": query,
        "start": f"{start_ts:.0f}",
        "end": f"{end_ts:.0f}",
        "step": step,
    })
    url = f"{prom_url.rstrip('/')}/api/v1/query_range?{params}"
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def capture_kubectl_snapshot(output_dir: Path) -> None:
    commands = {
        "nodes.json": ["kubectl", "get", "nodes", "-o", "json"],
        "nodepools.json": ["kubectl", "get", "nodepools", "-o", "json"],
        "nodeclaims.json": ["kubectl", "get", "nodeclaims", "-o", "json"],
        "production_pods.json": ["kubectl", "get", "pods", "-n", "production", "-o", "json"],
    }
    for filename, cmd in commands.items():
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
            if res.returncode == 0:
                (output_dir / filename).write_text(res.stdout)
        except Exception as exc:
            print(f"[WARN] Could not capture {filename}: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export correlated Prometheus & K8s telemetry")
    parser.add_argument("--experiment-id", required=True, help="Unique experiment identifier")
    parser.add_argument("--profile", required=True, help="Workload profile name (steady, burst, variable)")
    parser.add_argument("--start-ts", type=float, required=True, help="Start UTC epoch seconds")
    parser.add_argument("--end-ts", type=float, required=True, help="End UTC epoch seconds")
    parser.add_argument("--prom-url", default="http://127.0.0.1:9090", help="Prometheus base URL")
    parser.add_argument("--output-dir", required=True, help="Destination directory for exported artifacts")
    args = parser.parse_args()

    out_path = Path(args.output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    metadata = {
        "experiment_id": args.experiment_id,
        "workload_profile": args.profile,
        "start_timestamp_utc": datetime.datetime.fromtimestamp(args.start_ts, tz=datetime.timezone.utc).isoformat(),
        "end_timestamp_utc": datetime.datetime.fromtimestamp(args.end_ts, tz=datetime.timezone.utc).isoformat(),
        "duration_seconds": round(args.end_ts - args.start_ts, 2),
        "measurement_step": "15s",
    }
    (out_path / "metadata.json").write_text(json.dumps(metadata, indent=2))

    all_metrics = {}
    summary_rows = []

    for metric_name, promql in PROMETHEUS_QUERIES.items():
        try:
            payload = query_prometheus_range(args.prom_url, promql, args.start_ts, args.end_ts)
            result_series = payload.get("data", {}).get("result", [])
            all_metrics[metric_name] = result_series

            # Compute scalar min/avg/max across the first series for quick summary reporting
            values = [
                float(val[1])
                for series in result_series
                for val in series.get("values", [])
                if val[1] not in ("NaN", "+Inf", "-Inf")
            ]
            if values:
                summary_rows.append({
                    "metric": metric_name,
                    "samples": len(values),
                    "min": round(min(values), 4),
                    "avg": round(sum(values) / len(values), 4),
                    "max": round(max(values), 4),
                })
            else:
                summary_rows.append({"metric": metric_name, "samples": 0, "min": 0.0, "avg": 0.0, "max": 0.0})
        except Exception as exc:
            print(f"[WARN] Failed querying {metric_name}: {exc}")

    (out_path / "prometheus_timeseries.json").write_text(json.dumps(all_metrics, indent=2))

    with (out_path / "prometheus_summary.csv").open("w", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=["metric", "samples", "min", "avg", "max"])
        writer.writeheader()
        writer.writerows(summary_rows)

    capture_kubectl_snapshot(out_path)
    print(f"[OK] Exported correlated telemetry bundle to {out_path}")


if __name__ == "__main__":
    main()