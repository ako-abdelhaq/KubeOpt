#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/5] Ensuring metrics-server is installed with 15s resolution ==="
aws eks create-addon \
  --cluster-name kubeopt-eks \
  --addon-name metrics-server \
  --region eu-west-1 \
  --resolve-conflicts OVERWRITE >/dev/null 2>&1 || true

# Patch metrics-server for 15s scrape resolution so HPA reacts quickly
kubectl patch deployment metrics-server -n kube-system \
  --type='json' \
  -p='[{"op": "add", "path": "/spec/template/spec/containers/0/args/-", "value": "--metric-resolution=15s"}]' 2>/dev/null || true

echo
echo "=== [2/5] Enabling NATS HTTP Monitoring Port (:8222) on nats-dep & my-nats ==="
kubectl patch deployment nats-dep -n production --type='strategic' -p '{
  "spec": {
    "template": {
      "spec": {
        "containers": [{
          "name": "nats",
          "args": ["-m", "8222"],
          "ports": [
            {"containerPort": 4222, "name": "client"},
            {"containerPort": 8222, "name": "monitoring"}
          ]
        }]
      }
    }
  }
}'

kubectl patch service my-nats -n production --type='merge' -p '{
  "spec": {
    "ports": [
      {"name": "client", "port": 4222, "targetPort": 4222},
      {"name": "monitoring", "port": 8222, "targetPort": 8222}
    ]
  }
}'

echo
echo "=== [3/5] Installing kube-prometheus-stack on system-stateful-mng ==="
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

helm upgrade --install kubeopt-prom prometheus-community/kube-prometheus-stack \
  --namespace observability \
  --create-namespace \
  --values manifests/observability/helm-values-prometheus.yml \
  --wait
echo

echo "=== [4/5] Applying Exporters, PodMonitors, ServiceMonitors & Grafana Dashboard ==="
kubectl apply -f manifests/observability/exporters-and-monitors.yml
kubectl apply -f manifests/observability/dashboards/dashboard-configmap.yml

echo
echo "=== [5/5] Applying HorizontalPodAutoscaler (ako-project-hpa) ==="
kubectl apply -f manifests/app/production/hpa.yml

echo "Waiting for Exporters and HPA to initialize..."
kubectl rollout status deployment/postgres-exporter -n production --timeout=90s
kubectl rollout status deployment/nats-exporter -n production --timeout=90s
kubectl get hpa -n production

echo
echo "=== Observability Stack & HPA Ready! ==="
echo "To view Grafana in your browser, run:"
echo "  kubectl port-forward -n observability svc/kubeopt-prom-grafana 30001:80"
echo "  Login: admin / kubeopt-admin-password"