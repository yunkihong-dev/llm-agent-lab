# llm-platform

LLM 서빙 플랫폼을 처음부터 단계별로 만드는 학습 프로젝트. 전체 계획은 [ROADMAP.md](ROADMAP.md).

```
client ──HTTP/SSE──▶ api (FastAPI :8000) ──▶ engine (mock :8001 → 나중에 vLLM/SGLang)
                         ▲
tools/bench ─────────────┘  TTFT · TPOT · ITL · E2E 측정
```

## 실행
```bash
make up                      # 가짜 엔진(mock): 답은 항상 같음, 속도·인프라 실험용
make up ENGINE=ollama        # 진짜 모델(Ollama gemma3:4b): 실제 답변 (Ollama 앱이 켜져 있어야 함)

make ask Q="하늘은 왜 파래?"                 # mock일 때
make ask ENGINE=ollama Q="하늘은 왜 파래?"   # ollama일 때 (up과 같은 ENGINE을 붙인다)
make ask ENGINE=ollama MODEL=llama3.1:latest Q="..."   # 다른 모델 (api.yaml 허용 목록에 추가 필요)

make bench C=16 N=64         # 속도 측정 (ENGINE=ollama 붙이면 진짜 모델로)
make token T=team-a          # JWT 발급
make test                    # API 테스트
make down
```
