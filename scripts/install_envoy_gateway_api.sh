# 1. Remove any failed Helm release attempt
helm uninstall eg -n envoy-gateway-system --ignore-not-found

# 2. Remove the standalone Gateway API CRDs that conflicted with Helm
kubectl delete -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.2.0/standard-install.yaml --ignore-not-found=true

# 3. Install Envoy Gateway (installs both Gateway API CRDs and Envoy Gateway CRDs cleanly)
helm upgrade --install eg oci://docker.io/envoyproxy/gateway-helm \
  --version v1.2.4 \
  --namespace envoy-gateway-system \
  --create-namespace \
  --wait
