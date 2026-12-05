# LLM 서빙 플랫폼 — 로드맵

한 단계씩 만들고, 단계마다 **직접 돌려서 확인**한 뒤 다음으로 넘어간다.
GPU가 필요한 단계 전까지는 맥(로컬)에서 진행하고, 엔진은 같은 API를 흉내 내는
mock 엔진으로 대신한다. 나중에 vLLM/SGLang으로 바꿔도 위쪽(API·게이트웨이·벤치)은 그대로 둔다.

## 컴포넌트 분리 원칙

배포 때 "모델만 / 엔진만 / API만 / 게이트웨이 설정만" 바뀔 수 있으므로 의존을 섞지 않는다.

| 컴포넌트 | 폴더 | 무엇이 바뀌나 | 태그 예시 |
|---|---|---|---|
| model | `components/model` | HF repo + **revision sha** + 스토리지 경로 | `model/qwen2.5-7b@a1b2c3d` |
| engine | `components/engine` | vLLM/SGLang 이미지·버전·실행 인자 | `engine/v0.3.0` |
| api | `components/api` | FastAPI 코드(인증·인가·한도·토큰화·툴콜) | `api/v0.5.1` |
| gateway | `components/gateway` | 라우팅·TLS·레이트리밋 설정 | `gateway/v0.2.0` |
| obs | `components/obs` | 관측 스택 이미지·scrape 대상·대시보드 | `obs/v0.1.0` |
| **header** | `platform/` | 위 컴포넌트들의 버전을 묶은 릴리스 매니페스트 | `release/2026.12.05-1` |

## 단계

| # | 주제 | 상태 |
|---|---|---|
| 1 | HTTP · OpenAI 호환 API · 스트리밍(SSE) · **TTFT/TPOT/ITL/E2E 측정** | ✅ |
| 2 | 인증(API Key · JWT/JWKS) · 인가(테넌트별 모델) · 한도(RPM 토큰버킷 · 동시성 · 일일 토큰 예약/정산) | ✅ |
| 3 | 게이트웨이(Envoy) — TLS·리다이렉트·경로 화이트리스트·본문 제한·전체 요청률 제한·타임아웃·request-id·접근 로그 | ✅ |
| 4 | 컨테이너화 + k3s(k3d) — CPU/GPU 노드풀(label·taint), API 2대 + Redis 공유 한도, 무중단 롤링 업데이트 | ✅ |
| 5 | Observability — Prometheus 메트릭, Loki 로그, OpenTelemetry 트레이스(APM), Grafana | ✅ |
| 6 | 툴 콜링 · MCP 서버 연동 · **에이전트 루프**(모델이 툴을 여러 번 부르며 스스로 반복, 최대 스텝·타임아웃·스텝별 트레이스) · **RAG**(임베딩 + 벡터DB, retrieval 컴포넌트 분리) — 같은 질문을 그냥/RAG/툴콜/에이전트로 비교 | |
| 7 | 보안 — 민감정보 토큰화(PII, 툴 인자 포함), 시크릿 관리, NetworkPolicy, 감사 로그(툴 호출 포함) | |
| 8 | 네트워크·권한 — VPC 대신 namespace+NetworkPolicy, IAM 대신 ServiceAccount/RBAC·MinIO 버킷 정책, GPU 노드는 fake-gpu-operator로 `nvidia.com/gpu` 스케줄링·device plugin 흐름 재현 | |
| 9 | 실제 엔진 서빙 — vLLM CPU 백엔드 + 작은 모델(0.5B), HF → MinIO(S3 호환) 업로드 + revision sha 검증 | |
| 10 | 배포 파이프라인 — 태그 기반 CI → GitOps(Argo CD) YAML 생성 → header 릴리스 | |
| 11 | 스케일 아웃 — DP 복제 + prefix-aware 라우팅은 로컬에서 실측, TP/PP/EP·멀티노드(LWS/Ray)는 매니페스트·계산으로 | |

## 순서 변경 (2026-12-05)
에이전트(툴 콜링)를 보안보다 먼저 한다. 5단계의 트레이스가 있어야 에이전트 루프의 LLM 호출·툴 호출이 어디서 시간을 쓰는지 보이고,
툴 콜이 생긴 뒤에 보안을 해야 막을 대상(툴 인자의 PII, 툴 호출 감사)이 구체적이기 때문이다.

## 로컬 전용 원칙 (2026-12-05 결정)
클라우드 없이 맥 한 대(arm64, Docker 8GB)에서 한다.
- 클라우드 리소스 → 로컬 대응물: S3 → **MinIO**, EKS/GKE → **k3d(k3s)** 멀티노드, VPC → **NetworkPolicy**, IAM → **RBAC + 버킷 정책**
- NVIDIA GPU는 없다 → `nvidia.com/gpu` 리소스는 **fake-gpu-operator**로 흉내, 실제 추론은 vLLM **CPU** 백엔드.
  매니페스트는 GPU 클러스터에서도 그대로 쓰이게(노드 셀렉터·리소스 값만 다르게) 짠다.
