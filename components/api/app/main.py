"""API 서버 (FastAPI) — 클라이언트와 엔진 사이의 계층.

요청 하나가 지나가는 순서:
  request-id 부여 → 인증(누구?) → 인가(이 모델 써도 돼?) → 한도(지금 해도 돼?)
  → 엔진 호출(스트리밍 그대로 중계) → usage로 토큰 정산
"""
import json
import os
import pathlib
import time
import uuid

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .auth import Authenticator
from .errors import ApiError
from .policy import Limiter, estimate_prompt_tokens

DEFAULT_CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "api.yaml"


def load_config(path=None) -> dict:
    path = pathlib.Path(path or os.getenv("API_CONFIG", DEFAULT_CONFIG))
    cfg = yaml.safe_load(path.read_text())
    j = cfg.get("jwt") or {}
    if j.get("jwks_file"):  # 상대경로는 설정 파일 위치 기준
        j["jwks_file"] = str((path.parent / j["jwks_file"]).resolve())
    return cfg


def create_app(cfg: dict | None = None, engine: httpx.AsyncClient | None = None) -> FastAPI:
    cfg = cfg or load_config()
    engine_url = os.getenv("ENGINE_URL", cfg.get("engine_url", "http://127.0.0.1:8001"))
    client = engine or httpx.AsyncClient(base_url=engine_url, timeout=httpx.Timeout(300, connect=5))
    authenticate = Authenticator(cfg)
    limiter = Limiter(cfg)

    app = FastAPI(title="llm-api")
    app.state.limiter = limiter

    @app.exception_handler(ApiError)
    async def api_error(request: Request, e: ApiError):
        return e.response()

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.rid = rid
        t0 = time.perf_counter()
        resp = await call_next(request)
        resp.headers["x-request-id"] = rid
        resp.headers["x-api-time-ms"] = f"{(time.perf_counter() - t0) * 1000:.1f}"
        return resp

    @app.get("/health")
    async def health():  # 인증 없음: k8s probe / 로드밸런서용
        # 엔진마다 health 경로가 달라서(vLLM /health, Ollama 없음) OpenAI 공통 /v1/models로 본다
        try:
            r = await client.get("/v1/models", timeout=2)
            r.raise_for_status()
            return {"api": "ok", "engine": str(client.base_url),
                    "engine_models": [m["id"] for m in r.json().get("data", [])]}
        except (httpx.HTTPError, ValueError) as e:
            return JSONResponse({"api": "ok", "engine": f"down: {e!r}"}, status_code=503)

    @app.get("/v1/models")
    async def models(request: Request):
        who = authenticate(request)
        allowed = limiter.policies[who.tenant].models if who.tenant in limiter.policies else []
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in allowed]}

    @app.get("/v1/usage")
    async def usage(request: Request):
        who = authenticate(request)
        if who.tenant not in limiter.policies:
            raise ApiError(403, f"unknown tenant '{who.tenant}'", "unknown_tenant")
        return limiter.usage(who.tenant) | {"subject": who.subject, "auth": who.method}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        who = authenticate(request)
        body = await request.json()
        model = body.get("model", "")
        max_tokens = int(body.get("max_tokens") or cfg.get("default_max_tokens", 256))
        body["max_tokens"] = max_tokens  # 정산 기준을 명확히: 생략 시 기본값을 박아서 보낸다
        ticket, rl_headers = limiter.admit(who.tenant, model,
                                           estimate_prompt_tokens(body.get("messages", [])),
                                           max_tokens)
        headers = {"x-request-id": request.state.rid, "x-tenant": who.tenant}

        try:
            if not body.get("stream"):
                r = await client.post("/v1/chat/completions", json=body, headers=headers)
                data = r.json()
                ticket.settle((data.get("usage") or {}).get("total_tokens"))
                return JSONResponse(data, status_code=r.status_code, headers=rl_headers)

            # 스트리밍 중에도 usage를 받으려면 요청해야 한다 (vLLM/OpenAI 공통 옵션)
            body["stream_options"] = {"include_usage": True}
            upstream = await client.send(
                client.build_request("POST", "/v1/chat/completions", json=body, headers=headers),
                stream=True)
        except Exception:
            ticket.settle(0)  # 엔진에 닿지도 못했으면 청구하지 않는다
            raise

        async def relay():
            total, buf = None, b""
            try:
                async for part in upstream.aiter_raw():
                    yield part  # 먼저 흘려보내고(지연 0), 복사본으로 usage를 찾는다
                    buf += part
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        if line.startswith(b"data: {") and b'"usage"' in line:
                            u = json.loads(line[6:]).get("usage") or {}
                            total = u.get("total_tokens", total)
            finally:
                ticket.settle(total)
                await upstream.aclose()

        return StreamingResponse(relay(), status_code=upstream.status_code,
                                 media_type="text/event-stream", headers=rl_headers)

    return app


app = create_app() if os.getenv("API_NO_AUTOAPP") != "1" else None
