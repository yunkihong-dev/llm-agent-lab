"""에이전트의 관측. 실행(run) 하나가 trace 하나가 되고, 그 안에 스텝·LLM 호출·툴 호출이 span으로 들어간다.

  POST /v1/agent/runs
  ├─ step 1 ── llm ──▶ (API의 span ──▶ 엔진의 span)
  │         └─ tool platform__latency
  └─ step 2 ── llm ──▶ ...
"""
import json
import os
import sys
import time

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import Counter, Histogram

SERVICE = "agent"
POD = os.getenv("HOSTNAME", "local")
resource = Resource.create({"service.name": SERVICE, "service.instance.id": POD,
                            "service.version": os.getenv("AGENT_VERSION", "dev")})

RUNS = Counter("llm_agent_runs_total", "에이전트 실행 수", ["tenant", "model", "status"])
STEPS = Histogram("llm_agent_steps", "실행 1회의 LLM 호출 횟수", ["model"], buckets=(1, 2, 3, 4, 5, 6, 8, 10, 15, 20))
RUN_SECONDS = Histogram("llm_agent_run_seconds", "실행 1회의 전체 시간", ["model"],
                        buckets=(.5, 1, 2, 3, 5, 8, 13, 20, 30, 60, 120, 300))
RUN_PROMPT_TOKENS = Histogram("llm_agent_run_prompt_tokens", "실행 1회가 쓴 프롬프트 토큰 합(스텝마다 대화 전체를 다시 보낸다)",
                              ["model"], buckets=(100, 250, 500, 1000, 2000, 4000, 8000, 16000, 32000, 64000))
TOOL_CALLS = Counter("llm_agent_tool_calls_total", "툴 호출 수", ["tool", "result"])
RESCUED = Counter("llm_agent_rescued_tool_calls_total", "글(content)로 새어 나온 것을 툴 콜로 구제한 수", ["model"])
TOOL_SECONDS = Histogram("llm_agent_tool_seconds", "툴 1회 호출 시간", ["tool"],
                         buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 15, 30))

provider = TracerProvider(resource=resource)
tracer = provider.get_tracer("llm-agent")
_otel_logger = None


def setup():
    global _otel_logger
    if _otel_logger is not None or not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(), schedule_delay_millis=1000))
    lp = LoggerProvider(resource=resource)
    lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(), schedule_delay_millis=1000))
    _otel_logger = lp.get_logger("llm-agent")


def log(event: str, ctx=None, level: str = "INFO", **fields):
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
                          severity_number=SeverityNumber.ERROR if level == "ERROR" else SeverityNumber.INFO)
