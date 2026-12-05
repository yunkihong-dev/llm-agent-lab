"""관측(Observability) — 요청 하나에 대해 세 가지 신호를 남긴다.

  메트릭  : "지금 전체가 어떤가" — 숫자의 합/분포. Prometheus가 /metrics를 긁어 간다(pull).
  트레이스: "이 요청은 어디서 시간을 썼나" — span 트리. OTLP로 수집기에 보낸다(push).
  로그    : "그때 무슨 일이 있었나" — 요청당 JSON 한 줄. stdout + OTLP.

셋은 trace_id로 이어진다: 메트릭의 exemplar → 트레이스 → 같은 trace_id의 로그.

OTEL_EXPORTER_OTLP_ENDPOINT가 없으면 아무것도 내보내지 않는다(메트릭과 stdout 로그는 그대로).
"""
import json
import os
import sys
import time

from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import Counter, Gauge, Histogram

SERVICE = "api"
POD = os.getenv("HOSTNAME", "local")
resource = Resource.create({"service.name": SERVICE, "service.instance.id": POD,
                            "service.version": os.getenv("API_VERSION", "dev")})

# ------------------------------------------------------------------ 메트릭
# 레이블 값은 "개수가 정해진 것"만 쓴다(테넌트·허용된 모델·상태). request-id 같은 값을 넣으면
# 시계열이 요청 수만큼 늘어나 Prometheus가 죽는다(cardinality 폭발). 그런 건 트레이스·로그에 둔다.
REQUESTS = Counter("llm_api_requests_total", "chat 요청 수",
                   ["tenant", "model", "status", "reason"])
TOKENS = Counter("llm_api_tokens_total", "정산된 토큰 수", ["tenant", "model", "type"])
INFLIGHT = Gauge("llm_api_inflight_requests", "엔진에 보내 놓고 아직 안 끝난 요청 수", ["model"])
# 히스토그램 버킷은 "보고 싶은 경계"에 촘촘히: SLO가 TTFT 500ms라면 그 근처가 구분돼야 한다.
TTFT = Histogram("llm_api_ttft_seconds", "요청 도착 → 첫 토큰 (스트리밍)", ["model"],
                 buckets=(.025, .05, .1, .2, .3, .5, .75, 1, 1.5, 2, 3, 5, 10, 30))
TPOT = Histogram("llm_api_tpot_seconds", "첫 토큰 이후 토큰 1개당 시간", ["model"],
                 buckets=(.005, .01, .02, .03, .04, .05, .075, .1, .15, .2, .3, .5, 1))
E2E = Histogram("llm_api_e2e_seconds", "요청 도착 → 응답 끝", ["model"],
                buckets=(.25, .5, 1, 2, 3, 5, 8, 13, 20, 30, 60, 120, 300))
OVERHEAD = Histogram("llm_api_overhead_seconds", "엔진을 부르기 전 API가 쓴 시간(인증+한도)",
                     buckets=(.0005, .001, .002, .005, .01, .02, .05, .1, .25, 1))

# ------------------------------------------------------------------ 트레이스
provider = TracerProvider(resource=resource)
tracer = provider.get_tracer("llm-api")
_otel_logger = None


def setup():
    """수집기 주소가 있으면 내보내기를 붙인다. 여러 번 불려도 한 번만."""
    global _otel_logger
    if _otel_logger is not None or not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    # Batch: 요청 처리 경로에서는 메모리 큐에 넣기만 하고, 전송은 뒤에서 모아서 한다(지연에 영향 없음)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(), schedule_delay_millis=1000))
    lp = LoggerProvider(resource=resource)
    lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(), schedule_delay_millis=1000))
    _otel_logger = lp.get_logger("llm-api")


def log(event: str, ctx=None, level: str = "INFO", **fields):
    """요청당 한 줄. stdout(JSON)은 kubectl logs용, OTLP는 Loki용."""
    sc = trace.get_current_span(ctx).get_span_context() if ctx is not None else None
    fields = {k: v for k, v in fields.items() if v is not None}
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() % 1 * 1000):03d}Z",
            "level": level, "service": SERVICE, "event": event}
    if sc and sc.is_valid:
        line["trace_id"] = f"{sc.trace_id:032x}"
    print(json.dumps(line | fields, ensure_ascii=False), file=sys.stdout, flush=True)
    if _otel_logger is not None:
        from opentelemetry.logs import SeverityNumber
        _otel_logger.emit(context=ctx, body=event, attributes=fields, severity_text=level,
                          severity_number=SeverityNumber.ERROR if level == "ERROR" else
                          SeverityNumber.WARN if level == "WARN" else SeverityNumber.INFO)


class ChatRecord:
    """chat 요청 하나의 관측 기록. 어떤 경로로 끝나든 finish()가 정확히 한 번 불린다."""

    def __init__(self, headers, rid: str):
        self.t0 = time.perf_counter()
        self.rid, self.tenant, self.model, self.stream = rid, "-", "-", False
        self.ttft = self.t_engine = None
        self.prompt_tokens = self.completion_tokens = None
        self.inflight = self.done = False
        self._engine_span = None
        # 게이트웨이(Envoy)가 보낸 traceparent 헤더를 이어받는다 → 게이트웨이 span의 자식이 된다
        self.span = tracer.start_span("POST /v1/chat/completions", context=extract(headers),
                                      kind=SpanKind.SERVER, attributes={"request.id": rid})
        self.ctx = trace.set_span_in_context(self.span)
        self.trace_id = f"{self.span.get_span_context().trace_id:032x}"

    def step(self, name: str):
        """인증·한도 같은 내부 단계를 자식 span으로."""
        return tracer.start_as_current_span(name, context=self.ctx)

    def engine_headers(self, headers: dict) -> dict:
        """엔진 호출 span을 열고, 그 span의 traceparent를 엔진으로 가는 헤더에 넣는다."""
        self.t_engine = time.perf_counter()
        OVERHEAD.observe(self.t_engine - self.t0)
        INFLIGHT.labels(self.model).inc()
        self.inflight = True
        self._engine_span = tracer.start_span("engine chat", context=self.ctx, kind=SpanKind.CLIENT,
                                              attributes={"gen_ai.request.model": self.model})
        inject(headers, context=trace.set_span_in_context(self._engine_span))
        return headers

    def first_token(self):
        if self.ttft is None:
            self.ttft = time.perf_counter() - self.t0
            self._engine_span.add_event("first_token")

    def usage(self, u: dict | None):
        if u:
            self.prompt_tokens = u.get("prompt_tokens", self.prompt_tokens)
            self.completion_tokens = u.get("completion_tokens", self.completion_tokens)

    def finish(self, status: int, reason: str = "ok"):
        if self.done:
            return
        self.done = True
        e2e = time.perf_counter() - self.t0
        ok = status == 200 and reason == "ok"
        ex = {"trace_id": self.trace_id}   # exemplar: 이 버킷에 들어간 요청의 예시 → 그래프에서 트레이스로 점프
        tpot = None
        REQUESTS.labels(self.tenant, self.model, str(status), reason).inc()
        if self.inflight:
            INFLIGHT.labels(self.model).dec()
        if ok:
            E2E.labels(self.model).observe(e2e, ex)
            if self.ttft is not None:
                TTFT.labels(self.model).observe(self.ttft, ex)
                if (self.completion_tokens or 0) > 1:
                    tpot = (e2e - self.ttft) / (self.completion_tokens - 1)
                    TPOT.labels(self.model).observe(tpot, ex)
        for kind, n in (("prompt", self.prompt_tokens), ("completion", self.completion_tokens)):
            if n:
                TOKENS.labels(self.tenant, self.model, kind).inc(n)

        ms = lambda s: None if s is None else round(s * 1000, 1)  # noqa: E731
        attrs = {"tenant": self.tenant, "gen_ai.request.model": self.model, "llm.stream": self.stream,
                 "http.response.status_code": status, "llm.reason": reason,
                 "gen_ai.usage.input_tokens": self.prompt_tokens,
                 "gen_ai.usage.output_tokens": self.completion_tokens,
                 "llm.ttft_ms": ms(self.ttft), "llm.tpot_ms": ms(tpot), "llm.e2e_ms": ms(e2e)}
        for s in (self._engine_span, self.span):
            if s is None:
                continue
            s.set_attributes({k: v for k, v in attrs.items() if v is not None})
            if status >= 500 or reason == "aborted":
                s.set_status(Status(StatusCode.ERROR, reason))
            s.end()
        log("chat", self.ctx, "INFO" if status < 500 else "ERROR", rid=self.rid, tenant=self.tenant,
            model=self.model, status=status, reason=reason, stream=self.stream, pod=POD,
            prompt_tokens=self.prompt_tokens, completion_tokens=self.completion_tokens,
            ttft_ms=ms(self.ttft), tpot_ms=ms(tpot), e2e_ms=ms(e2e))
