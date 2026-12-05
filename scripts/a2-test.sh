mkdir -p docs/validation
{
  echo "=== [1] Nodes & Placement Tiers ==="
  kubectl get nodes -L kubeopt.io/node-role,kubeopt.io/workload-tier,karpenter.sh/nodepool,node.kubernetes.io/instance-type

  echo "=== [2] Production Pods & Node Placement ==="
  kubectl get pods -n production -o wide

  echo "=== [3] PersistentVolumes & PersistentVolumeClaims ==="
  kubectl get pv,pvc -n production

  echo "=== [4] Gateway & HTTPRoute Status ==="
  kubectl get gateway ako-todo-gateway -n default
  kubectl get httproute -n production

  echo "=== [5] Database Row Count Before & After Pod Restart ==="
  kubectl exec -n production ako-postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT COUNT(*) FROM todos;"'
  kubectl delete pod ako-postgres-0 -n production
  kubectl rollout status statefulset/ako-postgres -n production --timeout=120s
  kubectl exec -n production ako-postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT COUNT(*) FROM todos;"'

  echo "=== [6] Broadcaster Logs ==="
  kubectl logs -n production -l app=broadcaster --tail=15
} | tee docs/validation/a2-evidence.log