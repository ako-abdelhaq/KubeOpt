#!/usr/bin/env bash
set -euo pipefail

EVIDENCE_FILE="docs/validation/a1-evidence.log"
mkdir -p docs/validation
exec > >(tee "${EVIDENCE_FILE}") 2>&1

echo "=== Milestone A1 Verification Started at $(date -u +"%Y-%m-%dT%H:%M:%SZ") ==="

echo "--- [1/6] Configuring kubeconfig ---"
aws eks update-kubeconfig --region eu-west-1 --name kubeopt-eks
echo 


echo "--- [2/6] Verifying EKS Add-ons & System MNG Nodes ---"
aws eks list-addons --cluster-name kubeopt-eks --region eu-west-1
kubectl get nodes -L kubeopt.io/node-role,kubeopt.io/workload-tier,node.kubernetes.io/instance-type
echo


echo "--- [3/6] Verifying VPC CNI Prefix Delegation (Expected maxPods = 110) ---"
kubectl get nodes -o custom-columns="NAME:.metadata.name,MAX_PODS:.status.allocatable.pods,ZONE:.metadata.labels.topology\.kubernetes\.io/zone"
echo 


echo "--- [4/6] Verifying Karpenter v1.14.3 Controller Pods on System MNG ---"
kubectl get pods -n kube-system -l app.kubernetes.io/name=karpenter -o wide
echo


echo "--- [5/6] Applying Layer 2 EC2NodeClass & Smoke-Test NodePool ---"
kubectl apply -f manifests/base/default-ec2nodeclass.yml
sleep 5
kubectl get ec2nodeclass default -o yaml
echo


kubectl apply -f manifests/test/smoke-nodepool.yml
kubectl apply -f manifests/test/smoke-inflate-deploy.yml

echo
echo "Waiting for smoke-inflate pod to be scheduled and Ready on a Karpenter node (up to 120s)..."
kubectl wait --for=condition=Available deployment/smoke-inflate --timeout=120s
echo

echo "--- Captured Karpenter NodeClaim & Node State ---"
kubectl get nodeclaims,nodes -L karpenter.sh/nodepool,kubeopt.io/capacity-mode,node.kubernetes.io/instance-type
kubectl get pods -l app=smoke-inflate -o wide
echo

echo "--- [6/6] Verifying Scale-In Consolidation ---"
kubectl delete -f manifests/test/smoke-inflate-deploy.yml
echo "Waiting 45s for Karpenter to consolidate and terminate the empty smoke-test node..."
sleep 45
kubectl get nodeclaims
echo

echo "=== Milestone A1 Verification Complete! Evidence saved to ${EVIDENCE_FILE} ==="