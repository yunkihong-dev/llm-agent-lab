# 1단계 — HTTP, OpenAI 호환 API, 스트리밍, 지연 지표

## 요청 한 번의 생김새
```
POST /v1/chat/completions HTTP/1.1
content-type: application/json

{"model":"mock-7b","stream":true,"max_tokens":64,"messages":[{"role":"user","content":"..."}]}
```
- **OpenAI 호환 형식**을 쓰는 이유: vLLM, SGLang, TGI 모두 이 형식을 지원한다. 엔진을 바꿔도 클라이언트와 API 계층을 고칠 필요가 없다.
- `stream: true`이면 응답이 **SSE**(Server-Sent Events)로 온다. `content-type: text/event-stream`, `transfer-encoding: chunked`이고, `data: {json}\n\n` 줄이 토큰마다 하나씩 오다가 `data: [DONE]`으로 끝난다.
- API 계층이 응답을 **버퍼링하면 스트리밍이 깨진다.** 그러면 TTFT가 E2E와 같아진다. 그래서 `aiter_raw()`로 받은 바이트를 바로 흘려보낸다. 나중에 nginx나 게이트웨이를 붙일 때도 `proxy_buffering off` 같은 설정을 반드시 확인해야 한다.

## 지표
| 지표 | 정의 | 주로 무엇이 결정하나 |
|---|---|---|
| TTFT | 요청 → 첫 토큰 | 큐 대기 + prefill(프롬프트 길이) |
| ITL | 토큰 사이 간격 하나하나 | decode 한 스텝(배치 크기, 메모리 대역폭) |
| TPOT | (E2E − TTFT) / (출력 토큰 − 1) | ITL의 요청별 평균 |
| E2E | 요청 → 마지막 토큰 | TTFT + TPOT × 출력 길이 |

## mock 엔진으로 측정한 값 (프롬프트 2000자, 출력 64토큰, MAX_BATCH=32)
| 동시 요청 | TTFT p50 | TPOT p50 | E2E p50 | 처리량(tok/s) |
|---|---|---|---|---|
| 1  | 208ms  | 26ms | 1.85s | 35  |
| 16 | 207ms  | 40ms | 2.76s | 369 |
| 64 | **3961ms** | 57ms | 7.52s | 540 |

이 표에서 읽어야 할 것:
1. **동시 요청을 늘리면 처리량은 오르지만 TPOT이 나빠진다.** 배치가 커질수록 한 스텝이 느려지기 때문이다. 실제 GPU에서도 같은 모양이 나온다.
2. **배치 한도(32)를 넘기면 TTFT가 폭증한다.** 남은 요청은 큐에서 기다린다. 실제로는 vLLM의 `--max-num-seqs`, KV 캐시 여유 공간이 이 한도를 정한다.
3. 그래서 SLO는 보통 "TTFT p90 < X ms, TPOT p90 < Y ms를 지키는 선에서 최대 처리량"으로 잡는다.
