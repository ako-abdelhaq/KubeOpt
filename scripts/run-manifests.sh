echo "After applying manifests"

sleep 30

PUBLIC_URL="http://$(kubectl get gateway ako-todo-gateway -n default -o jsonpath='{.status.addresses[0].value}')"
echo "Frontend UI: ${PUBLIC_URL}/"

