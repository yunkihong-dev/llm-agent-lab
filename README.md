# llm-platform

LLM 서빙 플랫폼을 처음부터 단계별로 만드는 학습 프로젝트. 전체 계획은 [ROADMAP.md](ROADMAP.md).

```
client ──HTTP/SSE──▶ api (FastAPI :8000) ──▶ engine (mock :8001 → 나중에 vLLM/SGLang)
                         ▲
tools/bench ─────────────┘  TTFT · TPOT · ITL · E2E 측정
```

## 실행
```bash
make up                # 엔진 + API 실행
make bench C=16 N=64   # 동시 16개로 64개 요청
make down
```
