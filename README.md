# llm-platform

LLM 서빙 플랫폼을 처음부터 단계별로 만드는 학습 프로젝트. 전체 계획은 [ROADMAP.md](ROADMAP.md).

```
client ──HTTP/SSE──▶ api (FastAPI :8000) ──▶ engine (mock :8001 → 나중에 vLLM/SGLang)
                         ▲
tools/bench ─────────────┘  TTFT · TPOT · ITL · E2E 측정
```

## 웹 UI
`make up` 또는 `make k8s-up` 다음 브라우저에서 엽니다. `make ui`를 쓰면 바로 열립니다. 클러스터는 `make ui K8S=1`입니다.
- 로컬: https://localhost:8443/ · 클러스터: https://localhost:9443/
- 로컬 개발용 인증서라 처음에는 "안전하지 않음" 경고가 뜹니다. **고급 → localhost(으)로 이동**을 누르거나, `make trust-ca`로 맥 키체인에 CA를 한 번 등록하면 됩니다.
- **대화** 탭: 팀(API 키)과 모델을 골라 대화합니다. 답변마다 TTFT·TPOT·E2E·토큰 수·처리한 파드·request-id가 표시됩니다.
- **부하 실험** 탭: 동시 요청 수(C)와 전체 요청 수(N)를 정해 보내면 p50/p90/p99와 처리량이 나옵니다. 요청마다 "첫 글자 대기 / 생성" 구간이 타임라인으로 그려집니다.

## 관측 (5단계)
`make obs-up` 다음 `make up`을 하면 메트릭·트레이스·로그가 Grafana(http://localhost:3000)에 모입니다. 클러스터는 `make k8s-up`에 포함되어 있고 http://localhost:3001 입니다.
- `make obs`: 대시보드 "LLM 서빙" (TTFT/TPOT/E2E, 테넌트별 요청·토큰, 429 사유, 엔진 대기열, 요청 로그)
- 대화 탭의 답변마다 붙는 **트레이스 ↗** 칩: 그 요청이 게이트웨이·API·엔진에서 쓴 시간
- 설명과 실측은 [docs/05-observability.md](docs/05-observability.md)

## 실행
```bash
make up                      # (켜져 있으면 껐다가 다시 켬) 가짜 엔진(mock): 답은 항상 같음, 속도·인프라 실험용
make up ENGINE=ollama        # 진짜 모델(Ollama gemma3:4b): 실제 답변 (Ollama 앱이 켜져 있어야 함)

make ask Q="하늘은 왜 파래?"                 # 켜져 있는 엔진을 자동으로 사용
make ask MODEL=llama3.1:latest Q="..."   # 다른 모델 (api.yaml 허용 목록에 추가 필요)

make bench C=16 N=64         # 속도 측정 (켜져 있는 엔진으로)
make token T=team-a          # JWT 발급
make test                    # API 테스트
make obs-up / obs-down     # 관측 스택 (켠 뒤 make up을 다시)
make down
```
