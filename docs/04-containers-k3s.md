# 4단계 — 컨테이너화 + k3s(k3d) 클러스터

```
맥 :9443 ─▶ k3d LB ─▶ [agent-0 · pool=cpu]  gateway(Envoy) ─▶ api ×2 (headless Svc) ─▶ redis
                                                              │
                      [agent-1 · pool=gpu, taint nvidia.com/gpu] engine (mock)  ◀─────┘
                      [server-0] control plane
```
```bash
make k8s-up               # 클러스터 생성 + 빌드 + 적재 + 배포
make ask K8S=1 Q="..."    # 클러스터로 질문
make k8s-engine ENGINE=ollama   # 엔진을 맥의 Ollama로 (host.k3d.internal:11434)
make k8s-status / make k8s-down
```

## 이미지
- `components/api/Dockerfile`, `components/engine/mock/Dockerfile`: 빌드 단계에서 uv가 `uv.lock`을 그대로 설치하고, 실행 단계에는 venv와 코드만 담는다.
- 컨테이너는 root가 아닌 UID 10001로 돈다. 파일시스템은 읽기 전용이고 권한(capabilities)은 전부 뺐다.
- 태그는 `pyproject.toml`의 버전을 쓴다(`llm-api:0.2.1`). **코드가 바뀌면 버전을 올리고, 같은 태그를 덮어쓰지 않는다.** 그래야 "지금 어느 버전이 떠 있나"를 추적할 수 있다. 10단계 GitOps의 전제다.
- Envoy는 digest로 고정했다(`components/gateway/version.env`).

## 노드풀: label + taint
| 노드 | label | taint | 올라가는 것 |
|---|---|---|---|
| agent-0 | pool=cpu | 없음 | gateway, api, redis |
| agent-1 | pool=gpu | `nvidia.com/gpu=present:NoSchedule` | engine (toleration 있음) |

- **label + nodeSelector**는 "이 파드는 저 노드로 가고 싶다"는 뜻이다.
- **taint + toleration**은 "견딜 수 있는 파드만 이 노드에 온다"는 뜻이다. 비싼 GPU 노드를 엉뚱한 파드가 차지하지 못하게 막는다.
- 확인: toleration이 없는 파드를 GPU 노드로 보내면 `1 node(s) had untolerated taint(s)` 메시지와 함께 Pending에 머문다.

## 한도를 Redis로 (API 2대)
- 메모리에 두면 파드마다 따로 센다. 그러면 5 rpm 팀이 파드 2대에서 10번까지 통과한다.
- Redis로 옮긴 뒤 team-b에게 8번 보냈더니, 파드 2대가 나눠 받았는데도 **합쳐서 5번만 200**이었다.
- 확인과 차감은 **Lua 스크립트 하나로 원자적으로** 처리한다. API 여러 대가 동시에 와도 한도를 넘지 않는다.
- 동시성은 카운터가 아니라 **임대(lease)**로 관리한다. Redis zset에 `요청id → 만료시각`을 넣는다. API 파드가 요청 도중 죽어 반납을 못 해도, 660초 뒤에는 자리가 돌아온다(`test_lease_expires_if_api_dies`).
- 키에는 `{tenant}` 해시태그를 붙인다. 나중에 Redis Cluster로 가도 한 테넌트의 키가 같은 슬롯에 모인다.

## probe
| 경로 | 용도 | 확인하는 것 |
|---|---|---|
| `/livez` | liveness: 죽었으면 재시작 | 프로세스만. **엔진 장애로 API가 재시작되면 안 되므로** 의존성은 보지 않는다 |
| `/readyz` | readiness: 트래픽 받을지 | Redis ping. 한도를 셀 수 없으면 요청을 받지 않는다 |
| `/health` | 사람·게이트웨이용 | 엔진 `/v1/models` |

## 무중단 롤링 업데이트 — 실측으로 고친 과정
부하(동시 8)를 거는 중에 `kubectl rollout restart deploy/api`를 실행했다.

| 시도 | 실패 | 원인 → 조치 |
|---|---|---|
| 1 | 15/120 (503) | 게이트웨이가 DNS로 파드 목록을 5초마다 갱신하는데, 옛 파드는 5초 뒤 바로 문을 닫았다 → preStop 15초, `dns_refresh_rate: 2s` |
| 2 | 5~7/120 | 재시도가 방금 실패한 파드로 다시 갔다 → `previous_hosts` 재시도 조건, `reset-before-request` 재시도, outlier detection |
| 3 | 5/120 | Envoy는 DNS에서 빠진 호스트도 **헬스체크에 실패할 때까지** 계속 쓴다 → `ignore_health_on_host_removal: true` |
| 4 | **0/120** (2회 연속) | |

종료 순서: 엔드포인트에서 빠짐 → preStop 15초(게이트웨이가 알아챌 시간) → SIGTERM → uvicorn이 새 연결을 거절하고 진행 중인 스트림은 최대 600초까지 마저 보냄 → `terminationGracePeriodSeconds: 620`.

## headless Service를 쓴 이유
일반 Service(ClusterIP)는 VIP 하나만 돌려준다. 그러면 Envoy는 API가 1대라고 생각하고, LEAST_REQUEST·재시도·outlier detection이 의미가 없다. `clusterIP: None`이면 DNS가 파드 IP를 모두 돌려주므로 Envoy가 파드 하나하나를 보고 판단한다.
(운영에서는 DNS 대신 Envoy Gateway·Istio 같은 컨트롤 플레인이 EDS로 엔드포인트를 즉시 밀어 준다.)

## 남은 것
- Redis는 영속성 없이 1대다. 재시작하면 오늘 사용량이 0이 된다.
- 게이트웨이는 1대다. 늘리면 요청률 제한을 global rate limit으로 바꿔야 한다.
- API 키 해시가 ConfigMap에 들어 있다 → 6단계(보안)에서 Secret과 외부 시크릿 관리로 옮긴다.

## 부록 — 웹 UI (`components/ui`)
- 정적 파일 하나(`index.html`)로 만들었고, 빌드 단계가 없다. 게이트웨이가 `/`로 제공하고, API(`/v1/*`)와 **같은 주소(origin)**라서 CORS 설정이 필요 없다.
- 로컬에서는 `python -m http.server :8090`이, 클러스터에서는 nginx(unprivileged) 파드가 제공한다. 파일은 ConfigMap으로 넣는다.
- 독립 컴포넌트다. UI만 바뀌면 UI만 다시 배포한다(10단계 원칙과 같다).
- UI의 부하 실험으로 다음 두 가지를 눈으로 볼 수 있다.
  - 동시 48개를 보내면 mock 엔진의 배치 한도(32)를 넘는다. 그래서 일부 요청의 "첫 글자 대기" 구간이 길게 늘어난다.
  - 게이트웨이의 전체 요청률 제한(초당 20, 순간 최대 40)에 걸린 요청은 빨간색으로 표시되고 `429 게이트웨이`로 분류된다.
