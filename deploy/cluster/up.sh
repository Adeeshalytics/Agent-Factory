#!/bin/sh
# Starts the local cluster with the services of the demo, and writes cluster.yaml for kubectl, Helm
# and forge. Can be run again after a change. To remove everything:
#   docker compose -f deploy/cluster/compose.yaml down
set -eu
cd "$(dirname "$0")/../.."
compose() { docker compose -f deploy/cluster/compose.yaml "$@"; }

compose up --detach --wait
compose --profile images build --quiet
compose --profile images push --quiet postgres redis keycloak mock-bank bank-tools sanctions-list
compose exec -T cluster kubectl config view --raw | sed 's/: default$/: agent-factory/' > cluster.yaml
chmod 600 cluster.yaml
export KUBECONFIG=cluster.yaml

kubectl --context=agent-factory apply -f - <<'END'
apiVersion: v1
kind: Namespace
metadata:
  name: agents
  labels:
    pod-security.kubernetes.io/enforce: restricted
END
helm --kube-context=agent-factory --namespace=agents upgrade --install demo deploy/helm/demo \
  --set-file realm=services/keycloak/realm.json --wait --timeout=300s
