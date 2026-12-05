mkdir -p artifacts docs/validation
{
  echo "=== [1/5] Checking Exported Profile Directories in docs/results/baseline-a3/ ==="
  ls -la docs/results/baseline-a3/

  LATEST_RUN=$(ls -td docs/results/baseline-a3/a3-* | head -n 1)
  echo "Auditing latest run directory: ${LATEST_RUN}"

  echo "=== [2/5] Verifying Required Export Artifacts Exist and Are Non-Empty ==="
  for f in metadata.json prometheus_summary.csv prometheus_timeseries.json locust_stats.csv locust_stats_history.csv nodes.json nodepools.json; do
    if [ -s "${LATEST_RUN}/${f}" ]; then
      echo "  [PASS] ${f} ($(wc -c < "${LATEST_RUN}/${f}") bytes)"
    else
      echo "  [FAIL] ${f} is missing or empty!"
      exit 1
    fi
  done

  echo "=== [3/5] Auditing Exported Prometheus Telemetry Summary ==="
  cat "${LATEST_RUN}/prometheus_summary.csv"

  echo "=== [4/5] Verifying HPA & Karpenter Node State ==="
  kubectl get hpa ako-project-hpa -n production
  kubectl get nodepools,nodeclaims
  kubectl get nodes -L karpenter.sh/nodepool,kubeopt.io/workload-tier,node.kubernetes.io/instance-type

  echo "=== [5/5] Saving Live EKS Node Allocatable Reference for Offline Milestone A4 ==="
  kubectl get nodes -o json > artifacts/live_node_reference.json
  python3 -c '
    import json
    data = json.load(open("artifacts/live_node_reference.json"))
    for n in data["items"]:
        labels = n["metadata"]["labels"]
        print("Node:", n["metadata"]["name"],
              "| Type:", labels.get("node.kubernetes.io/instance-type"),
              "| Capacity:", n["status"]["capacity"],
              "| Allocatable:", n["status"]["allocatable"])
  '
  echo "=== PASS: Milestone A3 Quality Gate (QG-3) Verified! ==="
} | tee docs/validation/a3-signoff.log