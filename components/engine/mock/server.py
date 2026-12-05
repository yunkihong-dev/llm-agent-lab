"""Mock LLM engine — vLLM/SGLang과 같은 OpenAI 호환 API를 흉내 낸다.

GPU 없이 위쪽 계층(API·게이트웨이·벤치)을 개발하기 위한 가짜 엔진.
실제 엔진의 시간 특성을 단순화해서 재현한다:
  - prefill: 프롬프트 토큰 수에 비례 → TTFT
  - decode : 토큰당 고정 시간 + 동시 요청이 많을수록 느려짐(배칭 부하) → TPOT/ITL

관측: vLLM과 같은 이름의 메트릭(vllm:*)을 /metrics로 내고, 요청마다 queue/prefill/decode span을 남긴다.
나중에 진짜 vLLM으로 바꿔도 대시보드와 PromQL을 그대로 쓰기 위해서다.
"""
import asyncio
import json
import os
import random
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from opentelemetry import trace
from opentelemetry.propagate import extract
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest

MODEL = os.getenv("MOCK_MODEL", "mock-7b")
PREFILL_MS_PER_TOKEN = float(os.getenv("PREFILL_MS_PER_TOKEN", "0.4"))
DECODE_MS = float(os.getenv("DECODE_MS", "25"))          # 1 토큰 생성 시간(동시 1개일 때)
BATCH_PENALTY = float(os.getenv("BATCH_PENALTY", "0.04"))  # 동시 요청 1개 늘 때마다 +4%
MAX_BATCH = int(os.getenv("MAX_BATCH", "32"))             # 동시에 디코딩할 최대 요청 수

# ---- 메트릭: vLLM이 내는 것 중 핵심만, 같은 이름·같은 레이블(model_name)로 ----
L = ["model_name"]
RUNNING = Gauge("vllm:num_requests_running", "지금 디코딩 중인 요청 수(배치 크기)", L)
WAITING = Gauge("vllm:num_requests_waiting", "배치 자리를 기다리는 요청 수(큐)", L)
PROMPT_TOK = Counter("vllm:prompt_tokens", "처리한 프롬프트 토큰", L)
GEN_TOK = Counter("vllm:generation_tokens", "생성한 토큰", L)
FAST = (.001, .005, .01, .02, .04, .06, .08, .1, .25, .5, .75, 1, 2.5, 5, 7.5, 10, 20, 40, 80)
SLOW = (.3, .5, .8, 1, 1.5, 2, 2.5, 5, 10, 15, 20, 30, 40, 50, 60, 120, 240)
ENG_TTFT = Histogram("vllm:time_to_first_token_seconds", "엔진 기준 TTFT(큐 대기 + prefill)", L, buckets=FAST)
ENG_ITL = Histogram("vllm:inter_token_latency_seconds", "토큰 사이 간격", L,
                    buckets=(.01, .025, .05, .075, .1, .15, .2, .3, .4, .5, .75, 1, 2.5))
ENG_E2E = Histogram("vllm:e2e_request_latency_seconds", "엔진 안에서의 전체 시간", L, buckets=SLOW)
ENG_QUEUE = Histogram("vllm:request_queue_time_seconds", "배치 자리 대기 시간", L, buckets=SLOW)
ENG_PREFILL = Histogram("vllm:request_prefill_time_seconds", "prefill(프롬프트 처리) 시간", L, buckets=SLOW)
ENG_DECODE = Histogram("vllm:request_decode_time_seconds", "decode(토큰 생성) 시간", L, buckets=SLOW)

# ---- 트레이스: API가 보낸 traceparent를 이어받아 같은 trace에 엔진 구간을 붙인다 ----
provider = TracerProvider(resource=Resource.create(
    {"service.name": "engine", "service.instance.id": os.getenv("HOSTNAME", "local")}))
tracer = provider.get_tracer("mock-engine")
if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(), schedule_delay_millis=1000))

app = FastAPI(title="mock-engine")
slots = asyncio.Semaphore(MAX_BATCH)
running = 0

WORDS = ("안녕하세요 오늘은 LLM 서빙 플랫폼을 만들어 봅니다 요청은 게이트웨이를 지나 "
         "API 서버에서 인증과 한도를 확인한 뒤 엔진으로 전달됩니다 엔진은 프롬프트를 "
         "한 번에 처리하고 토큰을 하나씩 생성합니다").split()


def count_tokens(messages) -> int:
    # 대충 "글자 4개 ≈ 1토큰". 실제 엔진은 모델의 토크나이저를 쓴다.
    return max(1, sum(len(m.get("content") or "") for m in messages) // 4)


def chunk(rid, created, delta, finish=None):
    return {
        "id": rid, "object": "chat.completion.chunk", "created": created, "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


@app.get("/health")
async def health():
    return {"status": "ok", "running": running}


@app.get("/metrics")
async def metrics():
    # 항상 고전 텍스트 형식으로 준다. OpenMetrics 협상을 하면 이름의 ':'가 '_'로 바뀌어 vLLM과 달라진다.
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "mock"}]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    messages = body.get("messages", [])
    max_tokens = int(body.get("max_tokens") or 64)
    stream = bool(body.get("stream"))
    prompt_tokens = count_tokens(messages)
    rid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())

    # span은 컨텍스트를 직접 넘겨서 만든다(스트리밍 제너레이터는 요청 핸들러가 끝난 뒤에도 돌기 때문)
    root = tracer.start_span("engine /v1/chat/completions", context=extract(req.headers),
                             kind=trace.SpanKind.SERVER,
                             attributes={"gen_ai.request.model": MODEL, "gen_ai.request.max_tokens": max_tokens,
                                         "gen_ai.usage.input_tokens": prompt_tokens})
    ctx = trace.set_span_in_context(root)

    async def generate():
        global running
        t_arrive = time.perf_counter()
        WAITING.labels(MODEL).inc()
        queue_span = tracer.start_span("queue", context=ctx)
        waiting = True
        try:
            async with slots:                  # 배치 자리가 없으면 여기서 대기(큐잉) → TTFT 증가
                WAITING.labels(MODEL).dec()
                waiting = False
                queue_span.end()
                t_start = time.perf_counter()
                ENG_QUEUE.labels(MODEL).observe(t_start - t_arrive)
                running += 1
                RUNNING.labels(MODEL).set(running)
                n, t_first, t_prev = 0, None, None
                try:
                    with tracer.start_span("prefill", context=ctx, attributes={"tokens": prompt_tokens}):
                        await asyncio.sleep(prompt_tokens * PREFILL_MS_PER_TOKEN / 1000)  # prefill
                    PROMPT_TOK.labels(MODEL).inc(prompt_tokens)
                    decode_span = tracer.start_span("decode", context=ctx, attributes={"batch_at_start": running})
                    for i in range(max_tokens):
                        if i:  # 첫 토큰은 prefill 직후 바로 나간다
                            step = DECODE_MS * (1 + BATCH_PENALTY * (running - 1))
                            await asyncio.sleep(step * random.uniform(0.9, 1.1) / 1000)
                        now = time.perf_counter()
                        if t_first is None:
                            t_first = now
                            ENG_TTFT.labels(MODEL).observe(now - t_arrive)
                            ENG_PREFILL.labels(MODEL).observe(now - t_start)
                        else:
                            ENG_ITL.labels(MODEL).observe(now - t_prev)
                        t_prev, n = now, n + 1
                        yield WORDS[i % len(WORDS)] + " "
                finally:
                    running -= 1
                    RUNNING.labels(MODEL).set(running)
                    GEN_TOK.labels(MODEL).inc(n)
                    if t_first is not None:
                        end = time.perf_counter()
                        ENG_DECODE.labels(MODEL).observe(end - t_first)
                        ENG_E2E.labels(MODEL).observe(end - t_arrive)
                        decode_span.set_attribute("tokens", n)
                        decode_span.end()
        finally:
            if waiting:                        # 자리를 기다리다 클라이언트가 떠난 경우
                WAITING.labels(MODEL).dec()
                queue_span.end()
            root.set_attribute("gen_ai.usage.output_tokens", n if not waiting else 0)
            root.end()

    if not stream:
        text = "".join([t async for t in generate()])
        return JSONResponse({
            "id": rid, "object": "chat.completion", "created": created, "model": MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": max_tokens,
                      "total_tokens": prompt_tokens + max_tokens},
        })

    async def sse():
        # SSE 형식: "data: <json>\n\n" 을 반복하고, 마지막에 "data: [DONE]\n\n"
        yield f"data: {json.dumps(chunk(rid, created, {'role': 'assistant'}))}\n\n"
        async for tok in generate():
            yield f"data: {json.dumps(chunk(rid, created, {'content': tok}), ensure_ascii=False)}\n\n"
        final = chunk(rid, created, {}, "length")
        final["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": max_tokens,
                          "total_tokens": prompt_tokens + max_tokens}
        yield f"data: {json.dumps(final)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")
