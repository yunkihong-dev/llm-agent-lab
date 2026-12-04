"""Mock LLM engine — vLLM/SGLang과 같은 OpenAI 호환 API를 흉내 낸다.

GPU 없이 위쪽 계층(API·게이트웨이·벤치)을 개발하기 위한 가짜 엔진.
실제 엔진의 시간 특성을 단순화해서 재현한다:
  - prefill: 프롬프트 토큰 수에 비례 → TTFT
  - decode : 토큰당 고정 시간 + 동시 요청이 많을수록 느려짐(배칭 부하) → TPOT/ITL
"""
import asyncio
import json
import os
import random
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

MODEL = os.getenv("MOCK_MODEL", "mock-7b")
PREFILL_MS_PER_TOKEN = float(os.getenv("PREFILL_MS_PER_TOKEN", "0.4"))
DECODE_MS = float(os.getenv("DECODE_MS", "25"))          # 1 토큰 생성 시간(동시 1개일 때)
BATCH_PENALTY = float(os.getenv("BATCH_PENALTY", "0.04"))  # 동시 요청 1개 늘 때마다 +4%
MAX_BATCH = int(os.getenv("MAX_BATCH", "32"))             # 동시에 디코딩할 최대 요청 수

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

    async def generate():
        global running
        async with slots:                      # 배치 자리가 없으면 여기서 대기(큐잉) → TTFT 증가
            running += 1
            try:
                await asyncio.sleep(prompt_tokens * PREFILL_MS_PER_TOKEN / 1000)  # prefill
                for i in range(max_tokens):
                    if i:  # 첫 토큰은 prefill 직후 바로 나간다
                        step = DECODE_MS * (1 + BATCH_PENALTY * (running - 1))
                        await asyncio.sleep(step * random.uniform(0.9, 1.1) / 1000)
                    yield WORDS[i % len(WORDS)] + " "
            finally:
                running -= 1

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
