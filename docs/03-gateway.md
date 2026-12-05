# 3단계 — 게이트웨이 (Envoy)

```
client ──HTTPS :8443──▶ Envoy (docker) ──HTTP──▶ API :8000 ──▶ engine
          :8080 ─301─▶ https
```
코드: `components/gateway/envoy/envoy.yaml`. 이미지는 `components/gateway/version.env`에 digest로 고정했다.

## 게이트웨이와 API의 역할 분담
| 게이트웨이 (테넌트를 모름, 싸고 빠른 거름망) | API (요청 내용을 봐야 함) |
|---|---|
| TLS 종료, HTTP→HTTPS | 인증 (API 키 / JWT) |
| 경로 화이트리스트 (`/v1/*`, `/health` 외에는 404) | 인가 (테넌트별 모델) |
| 본문 1MB 제한 → 413 | 테넌트별 RPM · 동시성 → 429 |
| **전체** 요청률 제한 (초당 20, 버스트 40) → 429 | **토큰** quota (예약/정산) → 429 |
| 타임아웃 · 서킷브레이커 · 연결 실패 시에만 재시도 | |
| request-id 발급 · JSON 접근 로그 | |

- 429 두 종류는 헤더로 구분한다. 게이트웨이가 낸 429에는 `x-ratelimit-source: gateway`가 붙고 본문이 `local_rate_limited`다. API가 낸 429는 OpenAI 형식의 JSON 에러다.
- 게이트웨이의 요청률 제한은 **API가 넘어지지 않게 하는 방파제**다. 공정성(팀별 몫)은 API가 맡는다.
- 원칙: 테넌트별 한도나 토큰 수를 게이트웨이에서 계산하려 하지 않는다. 응답 본문의 usage를 봐야 알 수 있기 때문이다.

## LLM이라서 특히 신경 쓴 설정
| 설정 | 값 | 이유 |
|---|---|---|
| route `timeout` | 600s | 긴 답변 스트림이 중간에 잘리지 않게 |
| route `idle_timeout` | 60s | 스트림 도중 60초 동안 토큰이 없으면 엔진이 멈춘 것으로 보고 끊는다 |
| `retry_on` | connect-failure만 | 생성 도중에 재시도하면 같은 요청이 **두 번 생성·과금**된다 |
| 버퍼링 | 요청 본문만 (응답은 안 함) | 응답까지 버퍼링하면 스트리밍이 깨져 TTFT가 E2E와 같아진다 |
| `preserve_external_request_id` | false | 클라이언트가 보낸 id를 믿지 않는다. 게이트웨이가 발급한 id를 API·엔진까지 그대로 쓴다 |
| `request_headers_to_remove` | x-tenant 등 | 내부용 헤더를 밖에서 위조하지 못하게 한다 |

## 측정 (mock 엔진, 동시 16, 64요청)
| | TTFT p50 | TTFT p90 | TPOT p50 |
|---|---|---|---|
| API 직접 | 207.2ms | 215.1ms | 40.5ms |
| 게이트웨이 경유 (TLS) | 213.3ms | 244.0ms | 40.4ms |

- 게이트웨이를 거치면 TTFT가 6ms 늘고, p90은 29ms 늘었다. p90이 더 늘어난 건 연결마다 처음 한 번 하는 TLS 핸드셰이크 때문이다. TPOT(토큰 사이 간격)은 변하지 않았다. 스트림이 버퍼링 없이 흐른다는 뜻이다.

## 확인 명령
```bash
make up                 # 엔진 + API + 게이트웨이
make ask Q="..."        # 기본이 게이트웨이(HTTPS) 경유. DIRECT=1이면 API에 직접
make gw-logs            # 접근 로그(JSON)
make gw-stats           # 상태 확인, 2xx/4xx/5xx, 요청률 제한 카운터
```

## 남은 구멍 → 다음 단계
- 지금은 API(:8000)에도 **직접 접근할 수 있다**. 게이트웨이를 건너뛸 수 있다는 뜻이다. 4단계(k3s)에서는 API를 클러스터 내부 Service로만 두고, 8단계에서 NetworkPolicy로 "게이트웨이에서 온 요청만 허용"을 강제한다.
- 요청률 제한이 게이트웨이 1대 기준이다. 여러 대로 늘리면 Envoy의 global rate limit 서비스(+Redis)로 바꿔야 한다.
- 로컬 CA 인증서를 쓴다(`components/gateway/mkcert.sh`). 클러스터에서는 cert-manager로 바꾼다.
