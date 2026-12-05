# 5단계 — Observability (메트릭 · 트레이스 · 로그)

요청이 느리거나 실패했을 때 **어디서, 왜** 그랬는지를 밖에서 알아내기 위한 단계다.
4단계까지는 클라이언트(bench·UI)가 잰 TTFT만 있었고, 그 시간이 게이트웨이·API·엔진 중 어디서 쓰였는지는 알 수 없었다.

```
gateway(Envoy) ──┐ 트레이스·접근 로그 (OTLP gRPC :4317)
api            ──┼ 트레이스·로그 (OTLP HTTP :4318) ──▶ OTel Collector ─┬▶ Tempo       (트레이스)
engine         ──┘                                        ▲            ├▶ Loki        (로그)
                                                          │            └▶ Prometheus  (메트릭)
   api·engine의 /metrics, Envoy의 /stats/prometheus ◀─────┘ 5초마다 긁어 옴(pull)          ▲
                                                                              Grafana ─────┘ 셋을 한 화면에서
```
```bash
make obs-up && make up     # 로컬: 관측 스택을 켠 뒤 플랫폼을 (다시) 켠다. Grafana http://localhost:3000
make k8s-up                # 클러스터: 관측 스택 포함. Grafana http://localhost:3001
make obs [K8S=1]           # 대시보드 "LLM 서빙" 열기
make trace ID=<x-trace-id> # 응답 헤더의 trace id로 그 요청의 트레이스 열기
```
웹 UI의 답변마다 **트레이스 ↗** 칩이 붙는다. 누르면 그 요청의 구간별 시간이 열린다.

## 세 신호는 서로 다른 질문에 답한다
| 신호 | 질문 | 비용 | 여기서 남기는 것 |
|---|---|---|---|
| 메트릭 | 지금 **전체**가 어떤가 | 요청 수와 무관하게 일정(숫자만 더함) | TTFT/TPOT/E2E 분포, 요청·토큰 수(테넌트별), 429 사유, 엔진 대기열 |
| 트레이스 | **이 요청**은 어디서 시간을 썼나 | 요청마다 span 9개 | 게이트웨이 → 인증 → 한도 → 엔진 호출 → 큐 대기 → prefill → decode |
| 로그 | 그때 **무슨 일**이 있었나 | 요청마다 한 줄 | 테넌트·모델·상태·사유·토큰·지연 (요청당 JSON 한 줄) |

셋은 `trace_id`로 이어진다. 그래프의 점(exemplar) → 그 요청의 트레이스 → 같은 trace_id의 로그.

## 메트릭 — `/metrics`를 Prometheus가 긁어 간다
- API: `llm_api_requests_total{tenant,model,status,reason}`, `llm_api_tokens_total{tenant,model,type}`,
  `llm_api_ttft_seconds` · `llm_api_tpot_seconds` · `llm_api_e2e_seconds`(히스토그램), `llm_api_inflight_requests`, `llm_api_overhead_seconds`(엔진을 부르기 전 API가 쓴 시간).
- 엔진(mock): **vLLM과 같은 이름**으로 낸다 — `vllm:num_requests_running` · `vllm:num_requests_waiting` · `vllm:time_to_first_token_seconds` · `vllm:request_queue_time_seconds` · `vllm:request_prefill_time_seconds` 등. 9단계에서 진짜 vLLM으로 바꿔도 대시보드와 PromQL이 그대로 돈다.
- 게이트웨이: Envoy admin의 `/stats/prometheus`. 통계가 수천 개라 쓰는 것만 남긴다(`metric_relabel_configs`).
- `/metrics`는 게이트웨이 경로 화이트리스트에 없다 → 밖에서는 404. 클러스터 안에서만 보인다.

**레이블에는 개수가 정해진 값만 쓴다.** 시계열 개수 = 레이블 값 조합의 수다. request-id나 사용자가 보낸 모델 이름을 그대로 넣으면 요청 수만큼 시계열이 생겨 Prometheus가 죽는다(cardinality 폭발). 그래서 허용되지 않은 모델은 `model="other"`로 뭉치고, request-id·trace-id는 트레이스와 로그에만 둔다(`test_metrics_label_rejections_with_reason_and_bounded_model`).

**평균이 아니라 분위수(p95)를 본다.** 아래 실험에서 TTFT 평균은 1.15초지만 p50은 0.25초, p90은 4.76초다. 평균은 "대부분 빠르고 일부가 아주 느리다"를 가린다. 히스토그램은 버킷별 개수만 세므로 파드 여러 대의 값을 합쳐서 분위수를 낼 수 있다.
```promql
histogram_quantile(0.95, sum by (le, model) (rate(llm_api_ttft_seconds_bucket[1m])))   # TTFT p95
sum by (tenant) (rate(llm_api_tokens_total[1m]))                                        # 테넌트별 토큰/초
sum(rate(llm_api_requests_total{status="429"}[1m])) / sum(rate(llm_api_requests_total[1m]))   # 429 비율
```

## 트레이스 — 한 요청이 지나간 구간
- 시작은 게이트웨이다. Envoy가 trace를 만들고 `traceparent` 헤더(W3C 표준)를 API로 넘긴다. API는 그것을 이어받아 자기 span을 만들고, 엔진을 부를 때 다시 `traceparent`를 넣는다. 세 컴포넌트가 서로를 몰라도 헤더 하나로 한 trace가 된다(`test_one_trace_spans_api_and_engine`).
- API는 자동 계측 라이브러리 대신 span을 직접 만든다(`app/telemetry.py`의 `ChatRecord`). 스트리밍 응답은 핸들러가 끝난 뒤에도 계속 흐르기 때문에, span을 언제 닫는지 직접 정해야 TTFT·토큰 수를 span에 적을 수 있다.
- 내보내기는 배치로 한다. 요청 경로에서는 메모리 큐에 넣기만 하고 전송은 뒤에서 모아서 한다. 수집기가 죽어도 요청은 영향을 받지 않는다.
- 응답 헤더 `x-trace-id`로 클라이언트도 trace id를 안다. 거절된 요청(401/403/429)도 trace가 남는다.

## 로그 — 요청당 한 줄
```json
{"ts":"…","level":"INFO","service":"api","event":"chat","trace_id":"1e32…","rid":"a7a8…","tenant":"team-a",
 "model":"mock-7b","status":200,"reason":"ok","stream":true,"pod":"local","prompt_tokens":1,"completion_tokens":10,
 "ttft_ms":2.6,"tpot_ms":25.8,"e2e_ms":235.2}
```
- stdout(JSON)과 OTLP 두 곳으로 나간다. stdout은 `kubectl logs`용, OTLP는 Loki용이다.
- **프롬프트와 응답 본문, Authorization 헤더는 남기지 않는다.** 로그는 여러 사람이 보는 곳이다.
- Loki는 본문을 색인하지 않고 레이블(`service_name`)만 색인한다. 나머지 필드는 조회할 때 거른다: `{service_name="api"} | status="429"`.

## 실측 — "TTFT가 느리다"의 원인을 찾아가기
mock 엔진의 배치 한도는 32다. 동시 40개를 보냈다(`make bench C=40 N=120 MAX=80`).

| | mean | p50 | p90 | p99 |
|---|---|---|---|---|
| TTFT (ms) | 1154 | 251 | 4757 | 4897 |
| TPOT (ms) | 54.8 | 56.3 | 57.0 | 57.2 |

1. **메트릭**: TTFT p95가 4.26초로 뛰었다. 같은 시각 `vllm:num_requests_running`은 32(한도)에 붙었고 `vllm:num_requests_waiting`은 16까지 쌓였다. `vllm:request_queue_time_seconds` p95도 4.26초다 → 느린 TTFT는 거의 전부 큐 대기다.
2. **트레이스**: 느린 요청 하나를 찾는다. Tempo에서 `{name="queue" && duration>300ms}`.
   ```
       0.0ms  gateway  ingress                      9146.8ms
       9.4ms  api      POST /v1/chat/completions    9137.7ms
       9.4ms  api      authenticate                    0.0ms
      11.0ms  api      admit                           0.0ms
      11.0ms  api      engine chat                  9136.1ms
      12.5ms  engine   engine /v1/chat/completions  9133.6ms
      12.6ms  engine   queue                        4485.5ms   ← 배치 자리가 날 때까지 기다림
    4498.3ms  engine   prefill                       200.6ms
    4698.9ms  engine   decode                       4447.2ms
   ```
   게이트웨이와 API는 12ms밖에 안 썼다. 고칠 곳은 엔진 용량이다(11단계의 복제·라우팅).
3. **로그**: 같은 trace_id로 Loki를 보면 게이트웨이 접근 로그와 API 로그가 한 줄씩 나온다. 어느 테넌트·파드였는지 확인한다.

같은 실험을 동시 48개로 하면 다른 그림이 나온다. 게이트웨이의 전체 요청률 제한(초당 20, 순간 40)에 먼저 걸려 240개 중 186개가 `429 local_rate_limited`였다. 이 요청들은 API에 닿지 않으므로 API 메트릭에는 없고 게이트웨이 메트릭(`envoy_http_local_rate_limit_rate_limited_total`)에만 보인다. **어느 층에서 거절됐는지는 층마다 메트릭이 있어야 구분된다.**

클러스터(Redis 한도)에서의 한 요청: `authenticate` 0.3ms, `admit` 3.9ms(Redis Lua 왕복), 엔진 호출까지 API가 쓴 시간 약 5ms. API 2대가 각각 긁히고(`up{job="api"}` 2개), span에는 처리한 파드 이름이 붙는다.

## 컴포넌트: `components/obs`
- `version.env`: 관측 스택 이미지(`grafana/otel-lgtm`)를 digest로 고정.
- `otelcol/scrape-local.yaml` · `scrape-k8s.yaml`: 수집기 설정에 덧붙이는 scrape 대상. k8s에서는 headless Service의 DNS(`dns_sd_configs`)로 파드를 전부 찾는다. RBAC이 필요 없다.
- `grafana/dashboards/llm-serving.json`: 대시보드도 코드로 관리한다. 시작할 때 읽어 들인다.

## 남은 것
- 올인원 이미지 1대이고 데이터를 디스크에 남기지 않는다. 재시작하면 사라진다. 운영에서는 Prometheus·Loki·Tempo를 따로 띄우고 객체 저장소(9단계의 MinIO)에 두며 보존 기간을 정한다.
- 트레이스를 100% 기록한다. 운영에서는 1~10%만 남기거나, 수집기에서 오류·느린 요청 위주로 고른다(tail sampling).
- 로그를 앱이 직접 OTLP로 보낸다. 운영에서는 보통 노드의 에이전트(Alloy 등)가 파드 stdout을 모은다. 앱이 죽기 직전의 로그까지 남기 때문이다.
- Grafana가 로그인 없이 Admin이다. 알림(SLO 위반 시 통지)도 없다 → 7단계(보안)에서 접근 제한, 알림 규칙은 그때 함께.
- 관측 스택이 서빙과 같은 namespace(`llm`)에 있다 → 8단계에서 namespace와 NetworkPolicy로 분리.
