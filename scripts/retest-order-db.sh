#!/usr/bin/env bash
# Gives dev/order its own database pool again, as the October chaos overlay did (ORDER_DB_ENABLED=true, pool 4).
#   scripts/retest-order-db.sh up|down|status
# The pool cases that target order (F3-04, F3-08) cannot be injected without it: order answers "db_unavailable".
# It only adds objects (role and database order_dev on trade-db, Secret dev/order-db, two NetworkPolicies) and the
# ORDER_DB_* settings. `down` removes exactly these. The password goes from the Secret to psql over stdin only.
# Never run it while an evaluation case is active: it rolls out dev/order.
set -euo pipefail
K=(kubectl --context "${KUBE_CONTEXT:-rancher-desktop}")
KEYS=(ORDER_DB_ENABLED ORDER_DB_URL ORDER_DB_USER ORDER_DB_POOL_MAX ORDER_DB_CONNECTION_TIMEOUT_MS)

admin_psql() { "${K[@]}" -n liveprobe-data exec -i trade-db-0 -- psql -v ON_ERROR_STOP=1 -q -U postgres -d postgres; }
password() { "${K[@]}" -n dev get secret order-db -o jsonpath='{.data.password}' | base64 -d; }

policies() { cat <<'Y'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: retest-order-database, namespace: dev}
spec:
  podSelector: {matchLabels: {app: order, liveprobe.io/environment: dev}}
  policyTypes: [Egress]
  egress:
  - to:
    - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: liveprobe-data}}
      podSelector: {matchLabels: {app: trade-db}}
    ports: [{port: 5432, protocol: TCP}]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: retest-order-database-client, namespace: liveprobe-data}
spec:
  podSelector: {matchLabels: {app: trade-db}}
  policyTypes: [Ingress]
  ingress:
  - from:
    - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: dev}}
      podSelector: {matchLabels: {app: order, liveprobe.io/environment: dev}}
    ports: [{port: 5432, protocol: TCP}]
Y
}

status() {
  "${K[@]}" -n dev exec deploy/order -c order -- sh -c \
    'curl -s -o /dev/null -m 8 -w "check %{http_code}\n" "http://127.0.0.1:8080/api/orders/check?item=a"
     curl -s -m 8 http://127.0.0.1:8080/actuator/prometheus | grep "^hikaricp_connections_max" || echo "no pool"'
}

case "${1:-}" in
up)
  "${K[@]}" -n dev get secret order-db >/dev/null 2>&1 ||
    openssl rand -hex 24 | tr -d '\n' | "${K[@]}" -n dev create secret generic order-db --from-file=password=/dev/stdin
  { printf "\\\\set pw '"; password; printf "'\n"; cat <<'SQL'
SELECT 'CREATE ROLE order_dev LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'order_dev') \gexec
ALTER ROLE order_dev WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 8 PASSWORD :'pw';
SELECT 'CREATE DATABASE order_dev OWNER order_dev' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'order_dev') \gexec
REVOKE ALL ON DATABASE order_dev FROM PUBLIC;
SQL
  } | admin_psql
  policies | "${K[@]}" apply -f -
  "${K[@]}" -n dev patch configmap order-config --type merge -p '{"data":{"ORDER_DB_ENABLED":"true",
    "ORDER_DB_URL":"jdbc:postgresql://trade-db.liveprobe-data.svc:5432/order_dev","ORDER_DB_USER":"order_dev",
    "ORDER_DB_POOL_MAX":"4","ORDER_DB_CONNECTION_TIMEOUT_MS":"1000"}}'
  "${K[@]}" -n dev patch deployment order --type strategic -p '{"spec":{"template":{"spec":{"containers":[{"name":"order",
    "env":[{"name":"ORDER_DB_PASSWORD","valueFrom":{"secretKeyRef":{"name":"order-db","key":"password"}}}]}]}}}}'
  "${K[@]}" -n dev rollout status deployment/order --timeout=180s
  status ;;
down)
  # The settings go first: the rollout that removes the password then starts without them.
  "${K[@]}" -n dev patch configmap order-config --type merge \
    -p "{\"data\":{$(printf '"%s":null,' "${KEYS[@]}" | sed 's/,$//')}}"
  "${K[@]}" -n dev patch deployment order --type strategic -p '{"spec":{"template":{"spec":{"containers":[{"name":"order",
    "env":[{"name":"ORDER_DB_PASSWORD","$patch":"delete"}]}]}}}}'
  "${K[@]}" -n dev rollout status deployment/order --timeout=180s
  policies | "${K[@]}" delete --ignore-not-found -f -
  printf 'DROP DATABASE IF EXISTS order_dev WITH (FORCE);\nDROP ROLE IF EXISTS order_dev;\n' | admin_psql
  "${K[@]}" -n dev delete secret order-db --ignore-not-found
  status ;;
status) status ;;
*) echo "usage: $0 up|down|status" >&2; exit 2 ;;
esac
