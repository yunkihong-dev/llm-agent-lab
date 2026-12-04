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
| **header** | `platform/` | 위 4개의 버전을 묶은 릴리스 매니페스트 | `release/2026.12.05-1` |

## 단계

| # | 주제 | 상태 |
|---|---|---|
| 1 | HTTP · OpenAI 호환 API · 스트리밍(SSE) · **TTFT/TPOT/ITL/E2E 측정** | 진행 중 |
| 2 | 인증(API Key → JWT/OIDC) · 인가(모델별 scope) · 한도(토큰 버킷, 토큰량 quota) | |
| 3 | 게이트웨이(Envoy/Kong 중 택1) — 라우팅·TLS·rate limit 분리 | |
| 4 | 컨테이너화 + k3s(k3d) 로컬 클러스터 — CPU 노드풀 / GPU 노드풀(taint·label) | |
| 5 | Observability — Prometheus 메트릭, Loki 로그, OpenTelemetry 트레이스(APM), Grafana | |
| 6 | 보안 — 민감정보 토큰화(PII), 시크릿 관리, NetworkPolicy, 감사 로그 | |
| 7 | 툴 콜링 · MCP 서버 연동 | |
| 8 | 클라우드 — VPC · IAM(IRSA/Workload Identity) · GPU 노드 · NVIDIA device plugin 확인 | |
| 9 | 실제 엔진 서빙 — vLLM / SGLang, 모델은 HF → 스토리지(S3/GCS) 업로드 + sha 검증 | |
| 10 | 배포 파이프라인 — 태그 기반 CI → GitOps(Argo CD) YAML 생성 → header 릴리스 | |
| 11 | 스케일 아웃 — TP/PP/DP/EP, 멀티노드(Ray/LWS), 수십~수백 GPU | |
