"""API 서버 (FastAPI) — 클라이언트와 엔진 사이의 얇은 계층.

1단계: 요청을 엔진으로 그대로 넘기고(스트리밍 포함), 요청 ID와 처리 시간만 붙인다.
2단계부터 여기에 인증 · 인가 · 한도 · 민감정보 토큰화 · 툴콜이 들어온다.
"""
import os
import time
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

ENGINE_URL = os.getenv("ENGINE_URL", "http://127.0.0.1:8001")

app = FastAPI(title="llm-api")
client = httpx.AsyncClient(base_url=ENGINE_URL, timeout=httpx.Timeout(300, connect=5))


@app.middleware("http")
async def request_id(request: Request, call_next):
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    request.state.rid = rid
    t0 = time.perf_counter()
    resp = await call_next(request)
    resp.headers["x-request-id"] = rid
    # 스트리밍 응답은 헤더가 먼저 나가므로, 이 값은 "첫 바이트까지" 시간이다.
    resp.headers["x-api-time-ms"] = f"{(time.perf_counter() - t0) * 1000:.1f}"
    return resp


@app.get("/health")
async def health():
    try:
        r = await client.get("/health", timeout=2)
        return {"api": "ok", "engine": r.json()}
    except httpx.HTTPError as e:
        return JSONResponse({"api": "ok", "engine": f"down: {e!r}"}, status_code=503)


@app.get("/v1/models")
async def models():
    r = await client.get("/v1/models")
    return JSONResponse(r.json(), status_code=r.status_code)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    headers = {"x-request-id": request.state.rid}

    if not body.get("stream"):
        r = await client.post("/v1/chat/completions", json=body, headers=headers)
        return JSONResponse(r.json(), status_code=r.status_code)

    # 스트리밍: 엔진에서 받은 바이트를 버퍼링 없이 바로 흘려보낸다.
    upstream = await client.send(
        client.build_request("POST", "/v1/chat/completions", json=body, headers=headers),
        stream=True,
    )

    async def relay():
        try:
            async for part in upstream.aiter_raw():
                yield part
        finally:
            await upstream.aclose()

    return StreamingResponse(relay(), status_code=upstream.status_code,
                             media_type="text/event-stream")
