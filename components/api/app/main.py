"""API 서버 (FastAPI) — 클라이언트와 엔진 사이의 계층.

요청 하나가 지나가는 순서:
  request-id 부여 → 인증(누구?) → 인가(이 모델 써도 돼?) → 한도(지금 해도 돼?)
  → 엔진 호출(스트리밍 그대로 중계) → usage로 토큰 정산
그 과정을 telemetry.ChatRecord가 메트릭·트레이스·로그로 남긴다.
"""
import json
import os
import pathlib
import time
import uuid

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import REGISTRY
from prometheus_client.exposition import choose_encoder

from . import telemetry
from .auth import Authenticator
from .errors import ApiError
from .policy import RedisLimiter, estimate_prompt_tokens, make_limiter

POD = os.getenv("HOSTNAME", "local")
DEFAULT_CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "api.yaml"


def load_config(path=None) -> dict:
    path = pathlib.Path(path or os.getenv("API_CONFIG", DEFAULT_CONFIG))
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    j = cfg.get("jwt") or {}
    if j.get("jwks_file"):  # 상대경로는 설정 파일 위치 기준
        j["jwks_file"] = str((path.parent / j["jwks_file"]).resolve())
    return cfg


def create_app(cfg: dict | None = None, engine: httpx.AsyncClient | None = None, redis=None) -> FastAPI:
    cfg = cfg or load_config()
    engine_url = os.getenv("ENGINE_URL", cfg.get("engine_url", "http://127.0.0.1:8001"))
    default_client = engine or httpx.AsyncClient(base_url=engine_url, timeout=httpx.Timeout(300, connect=5))
    # 모델 → 엔진. 테스트처럼 engine을 직접 넣어 준 경우에는 전부 그 엔진으로 간다.
    routes: dict[str, httpx.AsyncClient] = {}
    for name, e in ({} if engine else cfg.get("model_engines") or {}).items():
        c = httpx.AsyncClient(base_url=os.getenv(f"ENGINE_URL_{name.upper()}", e["url"]),
                              timeout=httpx.Timeout(300, connect=5))
        routes |= {m: c for m in e.get("models", [])}
    authenticate = Authenticator(cfg)
    # REDIS_URL이 있으면 API 여러 대가 한도를 공유(Redis), 없으면 프로세스 메모리
    limiter = make_limiter(cfg, os.getenv("REDIS_URL", cfg.get("redis_url")), redis)

    telemetry.setup()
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
        resp.headers["x-served-by"] = POD  # 어느 API 파드가 처리했는지 (k8s에서 파드 이름)
        if tid := getattr(request.state, "trace_id", None):
            resp.headers["x-trace-id"] = tid   # 이 값으로 Grafana(Tempo)에서 요청의 전 구간을 찾는다
        return resp

    @app.get("/livez")
    async def livez():  # k8s liveness: 프로세스가 살아 있나. 의존성은 보지 않는다(엔진 장애로 API가 재시작되면 안 됨)
        return {"ok": True}

    @app.get("/readyz")
    async def readyz():  # k8s readiness: 요청을 받아도 되나. 한도 저장소(Redis)가 없으면 받지 않는다
        if isinstance(limiter, RedisLimiter):
            try:
                await limiter.ping()
            except Exception as e:
                return JSONResponse({"ok": False, "redis": repr(e)}, status_code=503)
        return {"ok": True, "limiter": type(limiter).__name__}

    @app.get("/metrics")
    async def metrics(request: Request):
        # Prometheus가 긁어 가는 곳. 게이트웨이 경로 화이트리스트에 없으므로 밖에서는 안 보인다.
        # Accept 헤더에 따라 OpenMetrics 형식으로 주면 exemplar(trace_id)가 함께 나간다.
        encode, content_type = choose_encoder(request.headers.get("accept", ""))[:2]
        return Response(encode(REGISTRY), media_type=content_type)

    @app.get("/health")
    async def health():  # 인증 없음: k8s probe / 로드밸런서용
        # 엔진마다 health 경로가 달라서(vLLM /health, Ollama 없음) OpenAI 공통 /v1/models로 본다
        try:
            r = await default_client.get("/v1/models", timeout=2)
            r.raise_for_status()
            return {"api": "ok", "engine": str(default_client.base_url),
                    "engine_models": [m["id"] for m in r.json().get("data", [])]}
        except (httpx.HTTPError, ValueError) as e:
            return JSONResponse({"api": "ok", "engine": f"down: {e!r}"}, status_code=503)

    @app.get("/v1/models")
    async def models(request: Request):
        who = authenticate(request)
        allowed = limiter.policies[who.tenant].models if who.tenant in limiter.policies else []
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in allowed]}

    @app.get("/v1/me")
    async def me(request: Request):
        # "이 자격증명은 누구이고 무엇을 할 수 있나". 에이전트가 사용자의 자격증명을 그대로 들고 와서 묻는다
        # → 권한의 원천은 API 한 곳. 에이전트는 자기 권한이 없다.
        who = authenticate(request)
        p = limiter.policies.get(who.tenant)
        if p is None:
            raise ApiError(403, f"unknown tenant '{who.tenant}'", "unknown_tenant")
        return {"tenant": who.tenant, "subject": who.subject, "auth": who.method,
                "models": p.models, "tools": p.tools}

    @app.get("/v1/usage")
    async def usage(request: Request):
        who = authenticate(request)
        if who.tenant not in limiter.policies:
            raise ApiError(403, f"unknown tenant '{who.tenant}'", "unknown_tenant")
        return (await limiter.usage(who.tenant)) | {"subject": who.subject, "auth": who.method}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        rec = telemetry.ChatRecord(request.headers, request.state.rid)
        request.state.trace_id = rec.trace_id
        try:
            with rec.step("authenticate"):
                who = authenticate(request)
            rec.tenant = who.tenant
            body = await request.json()
            model = body.get("model", "")
            policy = limiter.policies.get(who.tenant)
            # 메트릭 레이블에는 허용된 모델 이름만 쓴다(아무 문자열이나 넣으면 시계열이 무한히 늘어난다)
            rec.model = model if policy and model in policy.models else "other"
            rec.stream = bool(body.get("stream"))
            max_tokens = int(body.get("max_tokens") or cfg.get("default_max_tokens", 256))
            body["max_tokens"] = max_tokens  # 정산 기준을 명확히: 생략 시 기본값을 박아서 보낸다
            with rec.step("admit"):
                ticket, rl_headers = await limiter.admit(who.tenant, model,
                                                         estimate_prompt_tokens(body.get("messages", []), body.get("tools")),
                                                         max_tokens)
        except ApiError as e:
            rec.finish(e.status, e.code)
            raise
        except Exception:
            rec.finish(500, "internal_error")
            raise
        headers = rec.engine_headers({"x-request-id": request.state.rid, "x-tenant": who.tenant})
        client = routes.get(model, default_client)

        try:
            if not rec.stream:
                r = await client.post("/v1/chat/completions", json=body, headers=headers)
                data = r.json()
                await ticket.settle((data.get("usage") or {}).get("total_tokens"))
                rec.usage(data.get("usage"))
                rec.finish(r.status_code, "ok" if r.status_code == 200 else "engine_error")
                return JSONResponse(data, status_code=r.status_code, headers=rl_headers)

            # 스트리밍 중에도 usage를 받으려면 요청해야 한다 (vLLM/OpenAI 공통 옵션)
            body["stream_options"] = {"include_usage": True}
            upstream = await client.send(
                client.build_request("POST", "/v1/chat/completions", json=body, headers=headers),
                stream=True)
        except Exception:
            await ticket.settle(0)  # 엔진에 닿지도 못했으면 청구하지 않는다
            rec.finish(502, "engine_unreachable")
            raise

        async def relay():
            total, buf, finished = None, b"", False
            try:
                async for part in upstream.aiter_raw():
                    yield part  # 먼저 흘려보내고(지연 0), 복사본으로 usage와 첫 토큰 시각을 찾는다
                    buf += part
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        if not line.startswith(b"data: {"):
                            finished = finished or line.startswith(b"data: [DONE]")
                            continue
                        if rec.ttft is None and (b'"tool_calls"' in line or (
                                b'"content"' in line and b'"content":""' not in line and b'"content": ""' not in line)):
                            rec.first_token()
                        if b'"usage"' in line:
                            u = json.loads(line[6:]).get("usage") or {}
                            total = u.get("total_tokens", total)
                            rec.usage(u)
            finally:
                await ticket.settle(total)
                await upstream.aclose()
                ok = upstream.status_code == 200
                # finished가 아니면 클라이언트가 도중에 끊었거나 엔진이 끊긴 것
                rec.finish(upstream.status_code,
                           ("ok" if finished else "aborted") if ok else "engine_error")

        return StreamingResponse(relay(), status_code=upstream.status_code,
                                 media_type="text/event-stream", headers=rl_headers)

    return app


app = create_app() if os.getenv("API_NO_AUTOAPP") != "1" else None
