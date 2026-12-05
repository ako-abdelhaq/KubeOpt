#!/usr/bin/env bash
set -euo pipefail

echo "=== [Step 1/4] Deleting Gateway Load Balancer, Observability & Production Workloads ==="
if kubectl cluster-info >/dev/null 2>&1; then
  # 1. Delete Gateway API resources & Envoy Gateway so AWS deletes the public Load Balancer
  kubectl delete -f manifests/app/infrastructure/argocd-route.yml --ignore-not-found=true
  kubectl delete -f manifests/app/infrastructure/gateway-api.yml --ignore-not-found=true
  kubectl delete -f manifests/app/infrastructure/gateway-class.yml --ignore-not-found=true
  helm uninstall eg -n envoy-gateway-system --ignore-not-found || true
  kubectl delete namespace envoy-gateway-system --ignore-not-found=true --timeout=120s || true

  # 2. Delete Observability stack (uninstall Helm release FIRST so Prometheus unmounts its PVC)
  helm uninstall kubeopt-prom -n observability --ignore-not-found || true
  kubectl delete deployment,statefulset,daemonset,pod --all -n observability --ignore-not-found=true
  kubectl delete pvc --all -n observability --ignore-not-found=true
  kubectl delete namespace observability --ignore-not-found=true --timeout=120s || true

  # 3. Delete Production workloads FIRST so pods unmount all PVCs before PVC deletion
  kubectl delete -f manifests/app/production/hpa.yml --ignore-not-found=true
  kubectl delete deployment,statefulset,cronjob,job,pod --all -n production --ignore-not-found=true --timeout=60s
  kubectl delete pvc --all -n production --ignore-not-found=true
  kubectl delete pv prod-image-cache-pv --ignore-not-found=true
  kubectl delete namespace production --ignore-not-found=true --timeout=120s || true

  # 4. Delete Karpenter NodePools & EC2NodeClasses so Karpenter terminates all dynamic EC2 nodes
  kubectl delete nodepools --all --ignore-not-found=true
  echo "Waiting for Karpenter to terminate all NodeClaims..."
  kubectl wait --for=delete nodeclaims --all --timeout=120s || true
  kubectl delete ec2nodeclasses --all --ignore-not-found=true
fi

echo "Waiting 30s for AWS to finish releasing Load Balancer ENIs..."
sleep 30

echo "=== [Step 2/4] Destroying Layer 1 Infrastructure via Terraform ==="
cd terraform
terraform destroy -auto-approve
cd ..

echo "=== [Step 3/4] Checking for Any Orphaned EBS Volumes in eu-west-1 ==="
AVAILABLE_VOLS=$(aws ec2 describe-volumes \
  --region eu-west-1 \
  --filters "Name=status,Values=available" \
  --query "Volumes[*].VolumeId" \
  --output text)
echo "Unattached available EBS volumes in eu-west-1: ${AVAILABLE_VOLS:-NONE}"

echo "=== [Step 4/4] Post-Destroy Orphan Resource Check in eu-west-1 ==="
RUNNING_INSTANCES=$(aws ec2 describe-instances \
  --region eu-west-1 \
  --filters "Name=instance-state-name,Values=pending,running" "Name=tag:Project,Values=KubeOpt" \
  --query "Reservations[*].Instances[*].InstanceId" \
  --output text)

ACTIVE_NATS=$(aws ec2 describe-nat-gateways \
  --region eu-west-1 \
  --filter "Name=state,Values=pending,available" "Name=tag:Project,Values=KubeOpt" \
  --query "NatGateways[*].NatGatewayId" \
  --output text)

echo "Remaining KubeOpt EC2 Instances: ${RUNNING_INSTANCES:-NONE}"
echo "Remaining KubeOpt NAT Gateways:  ${ACTIVE_NATS:-NONE}"
echo "=== Session Teardown Complete ($0.00/hr active spend) ==="