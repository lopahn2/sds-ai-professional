#!/usr/bin/env bash
# closing-88: 자동 조치 신원이 실제로 조치할 수 있는지 서버 모의 실행(--dry-run=server)으로 확인한다. 클러스터는 바꾸지 않는다.
# 2026-11-18부터 한 달 동안 정책이 재시작·증설·메모리·Pod 교체를 모두 거부했는데 드러나지 않았다. 배포 때마다 이 검사를 통과해야 한다.
# 사용: scripts/check-action-permissions.sh [네임스페이스] [서비스...]
set -uo pipefail
NS="${1:-dev}"; shift || true
TARGETS=("$@"); [ ${#TARGETS[@]} -gt 0 ] || TARGETS=(inventory order)
AS="--as=system:serviceaccount:liveprobe-system:safe-action-executor"
failed=0
report() { # 이름, 종료 코드, 출력
  if [ "$2" -eq 0 ]; then echo "통과  $1"; else echo "거부  $1: $(tr '\n' ' ' <<<"$3" | cut -c1-300)"; failed=1; fi
}
for name in "${TARGETS[@]}"; do
  memory=$(kubectl -n "$NS" get deploy "$name" -o jsonpath='{.spec.template.spec.containers[0].resources.limits.memory}') || { failed=1; continue; }
  [ -n "$memory" ] || { echo "거부  $name 메모리 한도: 설정된 한도가 없어 바꿀 수 없음"; failed=1; continue; }
  next=640Mi; [ "$memory" = "640Mi" ] && next=512Mi
  stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  out=$(kubectl -n "$NS" patch deploy "$name" $AS --dry-run=server --type=merge -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"kubectl.kubernetes.io/restartedAt\":\"$stamp\"}}}}}" 2>&1); report "$name 재시작" $? "$out"
  out=$(kubectl -n "$NS" patch deploy "$name" $AS --dry-run=server --type=merge -p '{"spec":{"replicas":2}}' 2>&1); report "$name 증설" $? "$out"
  out=$(kubectl -n "$NS" patch deploy "$name" $AS --dry-run=server --type=json -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/resources/limits/memory\",\"value\":\"$next\"}]" 2>&1); report "$name 메모리 한도" $? "$out"
  pod=$(kubectl -n "$NS" get pods -l "app=$name" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
  if [ -n "$pod" ]; then out=$(kubectl -n "$NS" delete pod "$pod" $AS --dry-run=server --wait=false 2>&1); report "$name Pod 교체" $? "$out"; fi
  image=$(kubectl -n "$NS" get deploy "$name" -o jsonpath='{.spec.template.spec.containers[0].image}')
  policy=$(kubectl -n liveprobe-system get deploy rollback-controller -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="ROLLBACK_APPROVED_IMAGES")].valueFrom.configMapKeyRef.name}')
  if kubectl -n liveprobe-system get cm "$policy" -o jsonpath='{.data.ROLLBACK_APPROVED_IMAGES}' | grep -qF "$image"; then
    echo "통과  $name 되돌리기 이미지 승인"; else echo "거부  $name 되돌리기 이미지 승인: 현재 이미지가 승인 목록에 없음"; failed=1; fi
done
exit $failed
