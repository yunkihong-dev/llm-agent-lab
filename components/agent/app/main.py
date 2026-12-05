"""에이전트 서비스 — 툴을 쓰는 실행(run)을 서버에서 돌려 준다.

  client ─▶ gateway ─▶ agent ─┬─▶ api ─▶ engine      (스텝마다 모델 호출: 인증·한도·정산은 API가 한다)
                              └─▶ MCP 툴 서버들       (모델이 요청한 툴 실행)

에이전트는 자기 권한이 없다. 사용자의 Authorization 헤더를 그대로 API에 전달해서
"누구인지 · 어떤 모델과 툴을 쓸 수 있는지"를 묻고(/v1/me), 모델 호출도 그 자격증명으로 한다.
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
from opentelemetry.propagate import extract
from prometheus_client import REGISTRY
from prometheus_client.exposition import choose_encoder

from . import telemetry as tel
from .loop import Run
from .tools import ToolRegistry, allowed

POD = os.getenv("HOSTNAME", "local")
DEFAULT_CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "agent.yaml"


def load_config(path=None) -> dict:
    cfg = yaml.safe_load(pathlib.Path(path or os.getenv("AGENT_CONFIG", DEFAULT_CONFIG)).read_text(encoding="utf-8"))
    cfg["api_url"] = os.getenv("API_URL", cfg["api_url"])
    # MCP_SERVERS="platform=http://tools:8002/mcp,other=http://..." 로 배포 환경마다 주소를 바꾼다
    if os.getenv("MCP_SERVERS"):
        cfg["mcp_servers"] = dict(kv.split("=", 1) for kv in os.environ["MCP_SERVERS"].split(","))
    return cfg


def error(status: int, message: str, code: str) -> JSONResponse:
    kind = {401: "authentication_error", 403: "permission_error", 429: "rate_limit_error"}.get(status, "invalid_request_error")
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status_code=status)


def create_app(cfg: dict | None = None, api: httpx.AsyncClient | None = None, registry: ToolRegistry | None = None) -> FastAPI:
    cfg = cfg or load_config()
    api = api or httpx.AsyncClient(base_url=cfg["api_url"], timeout=httpx.Timeout(300, connect=5))
    registry = registry or ToolRegistry(cfg["mcp_servers"])
    tel.setup()
    app = FastAPI(title="llm-agent")
    app.state.registry = registry

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        t0 = time.perf_counter()
        resp = await call_next(request)
        resp.headers["x-request-id"] = request.state.rid
        resp.headers["x-api-time-ms"] = f"{(time.perf_counter() - t0) * 1000:.1f}"
        resp.headers["x-served-by"] = POD
        if tid := getattr(request.state, "trace_id", None):
            resp.headers["x-trace-id"] = tid
        return resp

    @app.get("/livez")
    async def livez():
        return {"ok": True}

    @app.get("/readyz")
    async def readyz():   # 툴 서버가 죽어도 ready다(툴 없이도 답할 수 있다). 무엇이 빠졌는지는 알려 준다
        specs = await registry.specs()
        return {"ok": True, "tools": len(specs), "mcp_errors": getattr(registry, "errors", {})}

    @app.get("/metrics")
    async def metrics(request: Request):
        encode, content_type = choose_encoder(request.headers.get("accept", ""))[:2]
        return Response(encode(REGISTRY), media_type=content_type)

    async def whoami(request: Request):
        """사용자의 자격증명으로 API에 '나는 누구인가'를 묻는다. 실패하면 API의 에러를 그대로 돌려준다."""
        auth = request.headers.get("authorization", "")
        try:
            r = await api.get("/v1/me", headers={"authorization": auth}, timeout=5)
        except httpx.HTTPError:
            return None, error(502, "API에 닿을 수 없습니다", "api_unreachable")
        if r.status_code != 200:
            return None, JSONResponse(r.json(), status_code=r.status_code)
        return (auth, r.json()), None

    @app.get("/v1/agent/tools")
    async def tools(request: Request):
        """이 자격증명으로 에이전트가 쓸 수 있는 툴 목록."""
        who, err = await whoami(request)
        if err:
            return err
        specs = await registry.specs()
        return {"object": "list", "data": [
            {"name": n, "description": s["function"]["description"], "parameters": s["function"]["parameters"]}
            for n, s in sorted(specs.items()) if allowed(n, who[1].get("tools") or [])]}

    @app.post("/v1/agent/runs")
    async def runs(request: Request):
        who, err = await whoami(request)
        if err:
            return err
        auth, me = who
        req = await request.json()
        if not (req.get("input") or req.get("messages")):
            return error(400, "input 또는 messages가 필요합니다", "missing_input")
        if req.get("profile") and req["profile"] not in (cfg.get("profiles") or {}):
            return error(400, f"모르는 profile: {req['profile']!r}. 있는 것: {', '.join(cfg.get('profiles') or {}) or '없음'}", "unknown_profile")
        if req.get("model") not in me["models"]:   # 스트림을 열기 전에 걸러서 깔끔한 403을 준다(API도 스텝마다 다시 확인한다)
            return error(403, f"tenant '{me['tenant']}' may not use model '{req.get('model')}'", "model_not_allowed")
        run = Run(api=api, registry=registry, cfg=cfg, auth=auth, me=me, req=req,
                  parent_ctx=extract(request.headers), rid=request.state.rid)
        request.state.trace_id = run.trace_id

        if not req.get("stream"):
            async for _ in run.events():
                pass
            s = run.summary()
            status = 200 if run.status in ("completed", "max_steps") else (run.error or {}).get("status", 500)
            return JSONResponse(s, status_code=status)

        async def sse():
            # SSE: "event: 종류\ndata: JSON\n\n". 클라이언트는 스텝·툴 호출·글 조각을 일어나는 대로 받는다
            async for ev in run.events():
                yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache", "x-accel-buffering": "no"})

    return app


app = create_app() if os.getenv("AGENT_NO_AUTOAPP") != "1" else None
