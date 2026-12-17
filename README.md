# LiveProbe

Kubernetes에서 일어난 장애를 AI가 조사하고, 사람이 승인하면 복구까지 실행하는 운영 도구입니다.

1. **감지** — Pod 상태, 지표, 로그, Kubernetes 이벤트에서 장애를 찾습니다.
2. **조사** — 관련 증거를 모으고 장애의 난도에 맞는 AI 에이전트 구성을 골라 원인을 분석합니다. 원인마다 근거가 된 증거를 함께 보여줍니다.
3. **조치** — 되돌리기, 재시작, 복제본 수 변경, 메모리 한도 변경 같은 조치를 제안하고, 승인을 받은 뒤 실행합니다.
4. **확인** — 실행한 뒤 실제로 회복됐는지 다시 확인하고 기록을 남깁니다. 해결한 기록은 다음 장애를 분석할 때 참고합니다.

## 준비물

- Kubernetes 1.30 이상 클러스터와 관리자 권한, 여유 메모리 약 3GB
- 기본 StorageClass
- `kubectl`, `docker`, `openssl`
- [Codex CLI](https://github.com/openai/codex)의 ChatGPT 로그인. API 키는 쓰지 않습니다.

로컬 클러스터는 kind, minikube, k3d, Docker Desktop, Rancher Desktop(dockerd)을 바로 쓸 수 있습니다. 그 밖의 클러스터는 이미지를 올릴 레지스트리가 필요합니다.

## 설치

```bash
codex login
```

```bash
cp settings.example.env settings.env
```

`settings.env`에서 `TARGET_NAMESPACES`에 지켜볼 네임스페이스를 적습니다. 나머지 값은 필요할 때만 바꾸면 됩니다.

```bash
./liveprobe.sh install
```

이미지를 만들고 설치한 뒤 준비될 때까지 기다립니다. 설정을 바꿨을 때도 같은 명령을 다시 실행합니다.

## 화면 열기

```bash
./liveprobe.sh open
```

브라우저에서 <http://127.0.0.1:4175/>를 엽니다. 화면은 외부에 공개되지 않고, 클러스터에 접근할 수 있는 사람만 이 명령으로 열 수 있습니다.

## 조치를 허용할 서비스 표시하기

LiveProbe는 `TARGET_NAMESPACES`의 모든 워크로드를 지켜보지만, 조치는 아래 라벨이 있는 Deployment에만 실행합니다. Deployment와 그 Pod 템플릿에 함께 붙입니다.

```yaml
metadata:
  labels:
    liveprobe.io/managed: "true"
    app.kubernetes.io/part-of: shop   # 서비스가 속한 업무 시스템 이름
```

HTTP 오류율과 지연은 Prometheus 지표로 감지합니다. Pod에 `app` 라벨(Deployment와 같은 이름)과 `prometheus.io/scrape`, `prometheus.io/port`, `prometheus.io/path` 주석을 붙이면 수집합니다. 지표 이름은 Spring Boot(Micrometer)의 `http_server_requests_seconds`를 기준으로 합니다. 지표가 없어도 Pod 상태와 로그로 찾는 장애는 그대로 감지합니다.

## 안전 장치

- 기본값은 모든 조치에 사람의 승인을 받는 방식입니다. `ACTION_MODE`나 화면의 설정에서 바꿀 수 있습니다.
- 분석하는 프로그램은 읽기 권한만 갖습니다. 쓰기는 조치 종류별로 나눈 별도 계정이 하고, 승인 정책이 바꿀 수 있는 항목과 범위를 클러스터에서 한 번 더 제한합니다.
- `TARGET_NAMESPACES` 밖의 네임스페이스에는 쓰지 않습니다. 예외는 노드 격리(cordon)와 해제뿐입니다.

## 다른 명령

| 명령 | 하는 일 |
|---|---|
| `./liveprobe.sh status` | 구성 요소의 상태를 봅니다 |
| `./liveprobe.sh login` | `CODEX_AUTH_FILE`의 새 로그인으로 바꿉니다 |
| `./liveprobe.sh uninstall` | LiveProbe와 저장된 기록을 지웁니다 |

## 폴더

| 폴더 | 내용 |
|---|---|
| `liveprobe/` | 감지, 분석, 조치, 기록을 맡는 서버 |
| `dashboard/` | 운영자 화면 |
| `deploy/` | 설치 스크립트가 쓰는 Kubernetes 파일 |

`liveprobe/app/application`과 `liveprobe/application_runner`는 장애 원인이 코드일 때 수정안을 만들고 시험한 뒤 PR을 여는 기능입니다. 서비스 소스와 빌드 방법을 등록하고 실행기를 따로 띄워야 해서 설치 스크립트에는 들어 있지 않습니다. 설치하지 않으면 코드가 원인인 장애는 분석 결과까지만 보여줍니다.
