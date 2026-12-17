#!/usr/bin/env bash
# LiveProbe 설치 도구. 사용법: ./liveprobe.sh help
set -euo pipefail
cd "$(dirname "$0")"

SYSTEM=liveprobe-system
OBSERVABILITY=liveprobe-observability
INSTALLER_LABEL=liveprobe-installer

say() { printf '\n▸ %s\n' "$*"; }
die() { printf '\n오류: %s\n' "$*" >&2; exit 1; }
k() { kubectl --context "$KUBE_CONTEXT" "$@"; }

usage() {
  cat <<'TEXT'
사용법: ./liveprobe.sh <명령>

  install     settings.env로 설치한다. 설정이나 코드를 바꾼 뒤 다시 실행하면 갱신한다.
  open        화면을 연다. 끝내려면 Ctrl+C를 누른다.
  status      구성 요소의 상태를 본다.
  login       CODEX_AUTH_FILE의 새 로그인으로 바꾼다.
  uninstall   LiveProbe와 저장된 기록을 지운다. 지켜보던 서비스는 건드리지 않는다.
TEXT
}

need() { command -v "$1" >/dev/null 2>&1 || die "$1 명령이 필요하다."; }

number() { [[ "$2" =~ ^[1-9][0-9]{0,5}$ ]] || die "$1 값은 1 이상의 정수여야 한다: $2"; }

load_settings() {
  [ -f settings.env ] || die "settings.env가 없다. 먼저 'cp settings.example.env settings.env'로 만들고 값을 채운다."
  TARGET_NAMESPACES="" CODEX_AUTH_FILE="" KUBE_CONTEXT="" ACTION_MODE="" REPLICAS_MAX="" MEMORY_MIN_MI=""
  MEMORY_MAX_MI="" DEPENDENCIES="" PORT="" STORAGE_CLASS="" NETWORK_POLICIES="" IMAGE_REGISTRY=""
  # shellcheck disable=SC1091
  . ./settings.env
  : "${CODEX_AUTH_FILE:=$HOME/.codex/auth.json}" "${ACTION_MODE:=approval}" "${REPLICAS_MAX:=5}"
  : "${MEMORY_MIN_MI:=64}" "${MEMORY_MAX_MI:=2048}" "${PORT:=4175}"
  need kubectl
  [ -n "$KUBE_CONTEXT" ] || KUBE_CONTEXT=$(kubectl config current-context 2>/dev/null) || die "kubectl 컨텍스트가 없다."

  if [ -z "$NETWORK_POLICIES" ]; then
    case "$KUBE_CONTEXT" in kind-*) NETWORK_POLICIES=off ;; *) NETWORK_POLICIES=on ;; esac
  fi
  case "$NETWORK_POLICIES" in on|off) ;; *) die "NETWORK_POLICIES는 on 또는 off다." ;; esac

  local name pair from to list
  local dns='^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$'
  NAMESPACES=()
  for name in ${TARGET_NAMESPACES//,/ }; do
    [[ "$name" =~ $dns ]] || die "네임스페이스 이름이 올바르지 않다: $name"
    [ "$name" != "$SYSTEM" ] && [ "$name" != "$OBSERVABILITY" ] || die "LiveProbe 자신의 네임스페이스는 지켜볼 수 없다: $name"
    case " ${NAMESPACES[*]-} " in *" $name "*) ;; *) NAMESPACES+=("$name") ;; esac
  done
  [ "${#NAMESPACES[@]}" -gt 0 ] || die "TARGET_NAMESPACES를 채운다."
  NAMESPACES_CSV=$(IFS=,; echo "${NAMESPACES[*]}")
  NAMESPACES_REGEX=$(IFS='|'; echo "${NAMESPACES[*]}")
  NAMESPACES_CEL="'${NAMESPACES_CSV//,/\', \'}'"
  NAMESPACES_YAML="\"${NAMESPACES_CSV//,/\", \"}\""

  DEPENDENCIES_YAML=""
  for pair in $DEPENDENCIES; do
    from=${pair%%=*} list=""
    [ "$from" != "$pair" ] && [[ "$from" =~ $dns ]] || die "DEPENDENCIES 형식이 올바르지 않다: $pair"
    to=${pair#*=}
    for name in ${to//,/ }; do
      [[ "$name" =~ $dns ]] || die "DEPENDENCIES 형식이 올바르지 않다: $pair"
      list="$list${list:+, }\"$name\""
    done
    DEPENDENCIES_YAML="$DEPENDENCIES_YAML${DEPENDENCIES_YAML:+, }\"$from\": [$list]"
  done
  DEPENDENCIES_YAML="{$DEPENDENCIES_YAML}"

  case "$ACTION_MODE" in approval|auto|suggest_only) ;; *) die "ACTION_MODE는 approval, auto, suggest_only 중 하나다." ;; esac
  number REPLICAS_MAX "$REPLICAS_MAX"; number MEMORY_MIN_MI "$MEMORY_MIN_MI"; number MEMORY_MAX_MI "$MEMORY_MAX_MI"; number PORT "$PORT"
  [ "$MEMORY_MIN_MI" -ge 16 ] && [ "$MEMORY_MIN_MI" -le "$MEMORY_MAX_MI" ] || die "MEMORY_MIN_MI는 16 이상이고 MEMORY_MAX_MI보다 크지 않아야 한다."
  [ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || die "PORT는 1024~65535 사이여야 한다."
  [[ "$STORAGE_CLASS" =~ ^[a-z0-9.-]*$ ]] || die "STORAGE_CLASS가 올바르지 않다."
  [[ "$IMAGE_REGISTRY" =~ ^[a-zA-Z0-9./:_-]*$ ]] || die "IMAGE_REGISTRY가 올바르지 않다."
}

check_cluster() {
  k version >/dev/null 2>&1 || die "클러스터에 연결할 수 없다(컨텍스트: $KUBE_CONTEXT)."
  k api-resources --api-group=admissionregistration.k8s.io -o name | grep -q '^validatingadmissionpolicies' \
    || die "Kubernetes 1.30 이상이 필요하다(ValidatingAdmissionPolicy)."
  local name owner
  owner=$(k get namespace "$SYSTEM" --ignore-not-found -o jsonpath='{.metadata.name}/{.metadata.labels.app\.kubernetes\.io/managed-by}')
  [ -z "$owner" ] || [ "$owner" = "$SYSTEM/$INSTALLER_LABEL" ] \
    || die "이 클러스터에는 다른 방법으로 설치한 LiveProbe($SYSTEM)가 있다. 덮어쓰지 않는다."
  for name in "${NAMESPACES[@]}"; do
    k get namespace "$name" >/dev/null 2>&1 || die "네임스페이스가 없다: $name"
  done
  if [ -z "$STORAGE_CLASS" ]; then
    k get storageclass -o jsonpath='{.items[*].metadata.annotations.storageclass\.kubernetes\.io/is-default-class}' | grep -q true \
      || die "기본 StorageClass가 없다. STORAGE_CLASS를 채운다."
  fi
  APISERVER_PORT=$(k get endpoints kubernetes -n default -o jsonpath='{.subsets[0].ports[0].port}' 2>/dev/null)
  [[ "$APISERVER_PORT" =~ ^[0-9]+$ ]] || die "Kubernetes API 서버 주소를 읽지 못했다."
  APISERVER_PEERS=""
  # Cilium은 노드와 API 서버를 IP 대역으로 고르지 못하므로 포트로만 제한한다.
  if ! k get daemonset cilium -n kube-system >/dev/null 2>&1; then
    local ip
    for ip in $(k get endpoints kubernetes -n default -o jsonpath='{.subsets[*].addresses[*].ip}' 2>/dev/null) \
              $(k get service kubernetes -n default -o jsonpath='{.spec.clusterIP}'); do
      case "$ip" in *:*) ip="$ip/128" ;; *) ip="$ip/32" ;; esac
      APISERVER_PEERS="$APISERVER_PEERS${APISERVER_PEERS:+, }{ipBlock: {cidr: \"$ip\"}}"
    done
    APISERVER_PEERS="to: [$APISERVER_PEERS], "
  fi
  HUBBLE_RELAY=""
  if k get service hubble-relay -n kube-system >/dev/null 2>&1; then
    HUBBLE_RELAY=hubble-relay.kube-system.svc.cluster.local:80
  fi
}

# 이미지 ID로 태그를 붙여서, 코드가 바뀌면 다시 설치할 때 새 이미지로 교체된다.
build_image() { # <이름> <폴더>
  local arch id ref
  arch=$(k get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}')
  docker build --platform "linux/$arch" -t "liveprobe/$1:latest" "$2" >&2 || die "이미지를 만들지 못했다: $1"
  id=$(docker image inspect -f '{{.Id}}' "liveprobe/$1:latest"); id=${id#sha256:}
  ref="${IMAGE_REGISTRY:-liveprobe}/$1:${id:0:12}"
  docker tag "liveprobe/$1:latest" "$ref"
  if [ -n "$IMAGE_REGISTRY" ]; then
    docker push "$ref" >&2 || die "이미지를 올리지 못했다: $ref"
  else
    case "$KUBE_CONTEXT" in
      kind-*) need kind; kind load docker-image "$ref" --name "${KUBE_CONTEXT#kind-}" >&2 ;;
      k3d-*) need k3d; k3d image import "$ref" -c "${KUBE_CONTEXT#k3d-}" >&2 ;;
      minikube) need minikube; minikube image load "$ref" >&2 ;;
      docker-desktop|rancher-desktop) ;;
      *) die "이 클러스터는 로컬 이미지를 바로 쓰지 못한다. IMAGE_REGISTRY를 채운다." ;;
    esac
  fi
  echo "$ref"
}

has_secret() { k get secret "$2" -n "$1" >/dev/null 2>&1; }
secret_value() { k get secret "$2" -n "$1" -o jsonpath="{.data.${3//./\\.}}" | openssl base64 -d -A; }

create_secrets() { # 값은 화면과 명령줄에 나오지 않도록 임시 파일로만 넘긴다.
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT; chmod 700 "$TMP"
  umask 077
  has_secret $SYSTEM postgres-credentials || {
    openssl rand -hex 24 | tr -d '\n' >"$TMP/password"
    k create secret generic postgres-credentials -n $SYSTEM --from-file=password="$TMP/password"; }
  has_secret $SYSTEM liveprobe-webhook || {
    openssl rand -hex 32 | tr -d '\n' >"$TMP/token"
    k create secret generic liveprobe-webhook -n $SYSTEM --from-file=token="$TMP/token"; }
  has_secret $OBSERVABILITY alertmanager-webhook || {
    secret_value $SYSTEM liveprobe-webhook token >"$TMP/token"
    k create secret generic alertmanager-webhook -n $OBSERVABILITY --from-file=token="$TMP/token"; }
  has_secret $SYSTEM rollback-action-grant || {
    openssl rand -hex 32 | tr -d '\n' >"$TMP/key"
    k create secret generic rollback-action-grant -n $SYSTEM --from-file=key="$TMP/key"; }
  has_secret $SYSTEM liveprobe-operator-gateway || {
    openssl rand -hex 32 | tr -d '\n' >"$TMP/read"; openssl rand -hex 32 | tr -d '\n' >"$TMP/operator"
    k create secret generic liveprobe-operator-gateway -n $SYSTEM --from-file=read="$TMP/read" --from-file=operator="$TMP/operator"; }
  has_secret $SYSTEM liveprobe-llm || create_login
  if ! has_secret $SYSTEM rollback-admission-tls; then
    local host=rollback-controller.$SYSTEM.svc
    printf '%s\n' '[req]' 'distinguished_name=dn' 'prompt=no' '[dn]' 'CN=liveprobe-rollback-ca' '[ca]' \
      'basicConstraints=critical,CA:TRUE' 'keyUsage=critical,keyCertSign,cRLSign' 'subjectKeyIdentifier=hash' \
      '[leaf]' 'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature,keyEncipherment' \
      'extendedKeyUsage=serverAuth' 'authorityKeyIdentifier=keyid' "subjectAltName=DNS:$host" >"$TMP/tls.cnf"
    { openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 -config "$TMP/tls.cnf" -extensions ca \
        -keyout "$TMP/ca.key" -out "$TMP/ca.crt"
      openssl req -new -newkey rsa:2048 -nodes -sha256 -config "$TMP/tls.cnf" -subj "/CN=$host" \
        -keyout "$TMP/tls.key" -out "$TMP/tls.csr"
      openssl x509 -req -sha256 -days 3650 -in "$TMP/tls.csr" -CA "$TMP/ca.crt" -CAkey "$TMP/ca.key" -CAcreateserial \
        -extfile "$TMP/tls.cnf" -extensions leaf -out "$TMP/tls.crt"; } 2>"$TMP/openssl.log" || die "인증서를 만들지 못했다."
    k create configmap rollback-ca -n $SYSTEM --from-file=ca.crt="$TMP/ca.crt" --dry-run=client -o yaml | k apply -f -
    k create secret tls rollback-admission-tls -n $SYSTEM --cert="$TMP/tls.crt" --key="$TMP/tls.key"
  fi
  ROLLBACK_CA_BUNDLE=$(k get configmap rollback-ca -n $SYSTEM -o jsonpath='{.data.ca\.crt}' | openssl base64 -A)
}

check_login() {
  [ -s "$CODEX_AUTH_FILE" ] || die "Codex 로그인 파일이 없다: $CODEX_AUTH_FILE ('codex login'으로 만든다)"
}

create_login() { k create secret generic liveprobe-llm -n $SYSTEM --from-file=auth.json="$CODEX_AUTH_FILE"; }

render() { # <파일> [네임스페이스]
  local storage='#STORAGE_CLASS#'
  [ -z "$STORAGE_CLASS" ] || storage="storageClassName: $STORAGE_CLASS"
  sed -e "s~\${NAMESPACE}~${2:-}~g" \
      -e "s~\${NAMESPACES_CSV}~$NAMESPACES_CSV~g" \
      -e "s~\${NAMESPACES_YAML}~$NAMESPACES_YAML~g" \
      -e "s~\${NAMESPACES_CEL}~$NAMESPACES_CEL~g" \
      -e "s~\${NAMESPACE_REGEX}~$NAMESPACES_REGEX~g" \
      -e "s~\${DEPENDENCIES_YAML}~$DEPENDENCIES_YAML~g" \
      -e "s~\${ACTION_MODE}~$ACTION_MODE~g" \
      -e "s~\${REPLICAS_MAX}~$REPLICAS_MAX~g" \
      -e "s~\${MEMORY_MIN_MI}~$MEMORY_MIN_MI~g" \
      -e "s~\${MEMORY_MAX_MI}~$MEMORY_MAX_MI~g" \
      -e "s~\${PORT}~$PORT~g" \
      -e "s~\${HUBBLE_RELAY}~${HUBBLE_RELAY:-}~g" \
      -e "s~\${APISERVER_PEERS}~${APISERVER_PEERS:-}~g" \
      -e "s~\${APISERVER_PORT}~${APISERVER_PORT:-443}~g" \
      -e "s~\${ROLLBACK_CA_BUNDLE}~${ROLLBACK_CA_BUNDLE:-}~g" \
      -e "s~\${API_IMAGE}~${API_IMAGE:-liveprobe/liveprobe:latest}~g" \
      -e "s~\${DASHBOARD_IMAGE}~${DASHBOARD_IMAGE:-liveprobe/dashboard:latest}~g" \
      -e "s~\${CONFIG_SHA}~${CONFIG_SHA:-}~g" \
      -e "s~#STORAGE_CLASS#~$storage~g" "$1"
}

wait_ready() {
  local item
  for item in "$OBSERVABILITY deployment/kube-state-metrics" "$OBSERVABILITY deployment/prometheus" \
              "$OBSERVABILITY deployment/alertmanager" "$OBSERVABILITY deployment/loki" "$OBSERVABILITY deployment/alloy" \
              "$SYSTEM deployment/rollback-controller" "$SYSTEM deployment/liveprobe-api" "$SYSTEM deployment/dashboard"; do
    k rollout status -n "${item%% *}" "${item#* }" --timeout=10m \
      || die "준비되지 않았다: ${item#* }. 'kubectl --context $KUBE_CONTEXT describe pod -n ${item%% *}'로 이유를 본다."
  done
}

install() {
  load_settings
  need docker; need openssl
  say "클러스터 확인: $KUBE_CONTEXT (지켜볼 네임스페이스: $NAMESPACES_CSV)"
  check_cluster
  has_secret $SYSTEM liveprobe-llm || check_login
  docker info >/dev/null 2>&1 || die "Docker가 실행 중이 아니다."

  say "이미지 만들기 (처음에는 10분쯤 걸릴 수 있다)"
  API_IMAGE=$(build_image liveprobe liveprobe)
  DASHBOARD_IMAGE=$(build_image dashboard dashboard)

  say "설치하기"
  k apply -f deploy/00-namespaces.yaml
  create_secrets
  CONFIG_SHA=""
  CONFIG_SHA=$( (render deploy/20-observability.yaml; render deploy/30-liveprobe.yaml) | openssl dgst -sha256 | sed 's/.* //' | cut -c1-16)
  local name
  if [ "$NETWORK_POLICIES" = on ]; then
    render deploy/60-network-policies.yaml | k apply -f -
  else
    render deploy/60-network-policies.yaml | k delete --ignore-not-found -f -
  fi
  for name in 10-postgres 20-observability 40-actions; do render "deploy/$name.yaml" | k apply -f -; done
  for name in "${NAMESPACES[@]}"; do render deploy/target-namespace.yaml "$name" | k apply -f -; done
  # 서버는 시작할 때 저장소를 준비하므로 데이터베이스가 먼저 떠 있어야 한다.
  k rollout status -n $SYSTEM statefulset/postgres --timeout=10m || die "데이터베이스가 준비되지 않았다."
  for name in 30-liveprobe 50-dashboard; do render "deploy/$name.yaml" | k apply -f -; done

  say "준비될 때까지 기다리기"
  wait_ready
  say "설치가 끝났다. './liveprobe.sh open'으로 화면을 연다."
}

open_screen() {
  load_settings
  printf '\n화면 주소: http://127.0.0.1:%s/  (끝내려면 Ctrl+C)\n\n' "$PORT"
  k port-forward -n $SYSTEM deployment/dashboard "$PORT:$PORT" --address 127.0.0.1
}

status() {
  load_settings
  k get pods -n $SYSTEM; echo; k get pods -n $OBSERVABILITY
}

login() {
  load_settings; check_login
  k delete secret liveprobe-llm -n $SYSTEM --ignore-not-found
  create_login
  k rollout restart deployment/liveprobe-api -n $SYSTEM
  k rollout status deployment/liveprobe-api -n $SYSTEM --timeout=10m
}

uninstall() {
  load_settings; check_cluster
  local answer name
  printf '%s에서 LiveProbe와 저장된 사건 기록을 모두 지운다. 되돌릴 수 없다.\n계속하려면 delete를 입력한다: ' "$KUBE_CONTEXT"
  read -r answer; [ "$answer" = delete ] || die "취소했다."
  # 관문부터 지워야 남은 webhook이 다른 배포를 막지 않는다.
  for name in "${NAMESPACES[@]}"; do render deploy/target-namespace.yaml "$name" | k delete --ignore-not-found -f -; done
  for name in 40-actions 50-dashboard 30-liveprobe 20-observability; do render "deploy/$name.yaml" | k delete --ignore-not-found -f -; done
  k delete --ignore-not-found -f deploy/00-namespaces.yaml
  say "지웠다."
}

case "${1:-help}" in
  install) install ;;
  open) open_screen ;;
  status) status ;;
  login) login ;;
  uninstall) uninstall ;;
  help|-h|--help) usage ;;
  *) usage; exit 1 ;;
esac
