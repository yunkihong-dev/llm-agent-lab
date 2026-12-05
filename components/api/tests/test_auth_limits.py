"""2단계 테스트: 인증 / 인가 / 한도. mock 엔진을 네트워크 없이 같은 프로세스에 붙인다."""
import importlib.util
import json
import os
import pathlib
import time

import fakeredis
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

os.environ["API_NO_AUTOAPP"] = "1"
os.environ.update(DECODE_MS="1", PREFILL_MS_PER_TOKEN="0")
from app.main import create_app, load_config  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("mock_engine", ROOT / "components/engine/mock/server.py")
mock_engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mock_engine)

A, B = {"authorization": "Bearer sk-dev-team-a"}, {"authorization": "Bearer sk-dev-team-b"}


def chat(model="mock-7b", max_tokens=8, stream=False, content="hi"):
    return {"model": model, "max_tokens": max_tokens, "stream": stream,
            "messages": [{"role": "user", "content": content}]}


@pytest.fixture
def keypair(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "t1", "alg": "RS256"}
    (tmp_path / "jwks.json").write_text(json.dumps({"keys": [jwk]}))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return pem, tmp_path / "jwks.json"


@pytest.fixture(params=["memory", "redis"])
async def api(keypair, request):
    cfg = load_config()
    cfg["jwt"]["jwks_file"] = str(keypair[1])
    engine = httpx.AsyncClient(transport=httpx.ASGITransport(mock_engine.app), base_url="http://engine")
    redis = fakeredis.FakeAsyncRedis(decode_responses=True) if request.param == "redis" else None
    app = create_app(cfg, engine, redis)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as c:
        c.app = app
        yield c


def token(pem, **over):
    now = int(time.time())
    claims = {"iss": "http://localhost/dev-idp", "aud": "llm-api", "sub": "u1",
              "tenant": "team-a", "iat": now, "exp": now + 60} | over
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": "t1"})


# ---------- 인증 ----------
async def test_no_credential_401(api):
    r = await api.post("/v1/chat/completions", json=chat())
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_credential"


async def test_bad_api_key_401(api):
    r = await api.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer sk-nope"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


async def test_api_key_ok(api):
    r = await api.post("/v1/chat/completions", json=chat(), headers=A)
    assert r.status_code == 200
    assert r.headers["x-ratelimit-limit-requests"] == "60"
    assert r.json()["usage"]["completion_tokens"] == 8


async def test_jwt_ok(api, keypair):
    r = await api.get("/v1/usage", headers={"authorization": f"Bearer {token(keypair[0])}"})
    assert r.status_code == 200 and r.json()["auth"] == "jwt" and r.json()["tenant"] == "team-a"


@pytest.mark.parametrize("over,code", [
    ({"exp": int(time.time()) - 10}, "token_expired"),
    ({"aud": "someone-else"}, "invalid_token"),
    ({"iss": "http://evil"}, "invalid_token"),
])
async def test_jwt_rejected(api, keypair, over, code):
    r = await api.get("/v1/usage", headers={"authorization": f"Bearer {token(keypair[0], **over)}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == code


async def test_jwt_signed_by_other_key(api, keypair):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    r = await api.get("/v1/usage", headers={"authorization": f"Bearer {token(other)}"})
    assert r.status_code == 401


# ---------- 인가 ----------
async def test_model_not_allowed_403(api):
    r = await api.post("/v1/chat/completions", json=chat(model="mock-70b"), headers=A)
    assert r.status_code == 403 and r.json()["error"]["code"] == "model_not_allowed"


async def test_models_list_is_per_tenant(api):
    ids = lambda r: sorted(m["id"] for m in r.json()["data"])
    assert ids(await api.get("/v1/models", headers=A)) == ["gemma3:4b", "gemma4:12b", "kimi-k3:cloud", "llama3.1:latest", "mock-7b", "qwen2.5:14b", "qwen2.5:7b", "qwen3.5:9b"]
    assert ids(await api.get("/v1/models", headers=B)) == ["mock-70b", "mock-7b"]


# ---------- 한도 ----------
async def test_rpm_429_with_retry_after(api):
    codes = [(await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)).status_code
             for _ in range(6)]
    assert codes == [200] * 5 + [429]
    r = await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)
    assert r.json()["error"]["code"] == "rate_limit_requests" and int(r.headers["retry-after"]) >= 1


async def test_token_quota_reserve_then_settle(api):
    # team-b 하루 3000토큰. max_tokens=2000 요청은 예약(프롬프트+2000) 가능, 두 번째는 불가
    r = await api.post("/v1/chat/completions", json=chat(max_tokens=2000), headers=B)
    assert r.status_code == 200
    r = await api.post("/v1/chat/completions", json=chat(max_tokens=2000), headers=B)
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_tokens"
    u = (await api.get("/v1/usage", headers=B)).json()
    assert u["tokens_used"] == 2001 and u["tokens_reserved"] == 0 and u["inflight"] == 0


async def test_streaming_settles_actual_usage(api):
    async with api.stream("POST", "/v1/chat/completions", json=chat(max_tokens=5, stream=True), headers=A) as r:
        lines = [l async for l in r.aiter_lines() if l.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    u = (await api.get("/v1/usage", headers=A)).json()
    assert u["tokens_used"] == 6 and u["tokens_reserved"] == 0 and u["inflight"] == 0


async def test_concurrency_limit(api):
    lim = api.app.state.limiter
    t1, _ = await lim.admit("team-b", "mock-7b", 1, 1)
    t2, _ = await lim.admit("team-b", "mock-7b", 1, 1)
    r = await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limit_concurrency"
    await t1.settle(2); await t2.settle(2)
    assert (await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)).status_code == 200


async def test_two_api_replicas_share_limits(keypair):
    """API 2대가 같은 Redis를 보면 team-b(5 rpm)는 합쳐서 5번만 통과해야 한다."""
    cfg = load_config()
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    engine = httpx.AsyncClient(transport=httpx.ASGITransport(mock_engine.app), base_url="http://engine")
    apps = [create_app(cfg, engine, redis) for _ in range(2)]
    clients = [httpx.AsyncClient(transport=httpx.ASGITransport(a), base_url="http://api") for a in apps]
    codes = [(await clients[i % 2].post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)).status_code
             for i in range(8)]
    assert codes.count(200) == 5 and codes.count(429) == 3


async def test_lease_expires_if_api_dies(keypair):
    """요청 도중 API가 죽어 settle을 못 해도, 임대가 만료되면 동시성 자리가 돌아온다."""
    from app.policy import RedisLimiter
    now = [1_000_000.0]
    lim = RedisLimiter(load_config(), fakeredis.FakeAsyncRedis(decode_responses=True), clock=lambda: now[0])
    await lim.admit("team-b", "mock-7b", 1, 1)
    await lim.admit("team-b", "mock-7b", 1, 1)      # max_concurrency=2 꽉 참, settle 없이 "죽음"
    with pytest.raises(Exception):
        await lim.admit("team-b", "mock-7b", 1, 1)
    now[0] += 700                                    # 임대(660s) 만료 후
    t, _ = await lim.admit("team-b", "mock-7b", 1, 1)
    assert t.reserved == 2


# ------------------------------------------------------------------ 5단계: 관측
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from prometheus_client import REGISTRY  # noqa: E402

from app import telemetry  # noqa: E402

spans_api, spans_engine = InMemorySpanExporter(), InMemorySpanExporter()
telemetry.provider.add_span_processor(SimpleSpanProcessor(spans_api))
mock_engine.provider.add_span_processor(SimpleSpanProcessor(spans_engine))


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


async def test_metrics_count_requests_tokens_and_latency(api):
    ok = dict(tenant="team-a", model="mock-7b", status="200", reason="ok")
    before = metric("llm_api_requests_total", **ok)
    ttft_before = metric("llm_api_ttft_seconds_count", model="mock-7b")
    tok_before = metric("llm_api_tokens_total", tenant="team-a", model="mock-7b", type="completion")
    async with api.stream("POST", "/v1/chat/completions", headers=A, json=chat(stream=True)) as r:
        await r.aread()
    assert metric("llm_api_requests_total", **ok) == before + 1
    assert metric("llm_api_ttft_seconds_count", model="mock-7b") == ttft_before + 1
    assert metric("llm_api_tokens_total", tenant="team-a", model="mock-7b", type="completion") == tok_before + 8
    assert metric("llm_api_inflight_requests", model="mock-7b") == 0
    text = (await api.get("/metrics")).text
    assert "llm_api_ttft_seconds_bucket" in text


async def test_metrics_label_rejections_with_reason_and_bounded_model(api):
    r = await api.post("/v1/chat/completions", headers=A, json=chat(model="x" * 50))
    assert r.status_code == 403
    # 허용되지 않은 모델 이름은 레이블에 그대로 넣지 않는다(cardinality)
    assert metric("llm_api_requests_total", tenant="team-a", model="other", status="403",
                  reason="model_not_allowed") >= 1
    r = await api.post("/v1/chat/completions", json=chat())
    assert r.status_code == 401
    assert metric("llm_api_requests_total", tenant="-", model="-", status="401", reason="missing_credential") >= 1


async def test_one_trace_spans_api_and_engine(api):
    spans_api.clear(), spans_engine.clear()
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"  # 게이트웨이가 보낸 것처럼
    async with api.stream("POST", "/v1/chat/completions", headers=A | {"traceparent": parent},
                          json=chat(stream=True)) as r:
        await r.aread()
        assert r.headers["x-trace-id"] == "0af7651916cd43dd8448eb211c80319c"
    a = {s.name: s for s in spans_api.get_finished_spans()}
    e = {s.name: s for s in spans_engine.get_finished_spans()}
    assert {"POST /v1/chat/completions", "authenticate", "admit", "engine chat"} <= set(a)
    assert {"engine /v1/chat/completions", "queue", "prefill", "decode"} <= set(e)
    tid = int("0af7651916cd43dd8448eb211c80319c", 16)
    assert all(s.context.trace_id == tid for s in [*a.values(), *e.values()])
    # 부모-자식: 게이트웨이 → API 서버 span → 엔진 호출 span → 엔진의 서버 span
    root = a["POST /v1/chat/completions"]
    assert root.parent.span_id == int("b7ad6b7169203331", 16)
    assert a["engine chat"].parent.span_id == root.context.span_id
    assert e["engine /v1/chat/completions"].parent.span_id == a["engine chat"].context.span_id
    assert root.attributes["gen_ai.usage.output_tokens"] == 8 and root.attributes["llm.ttft_ms"] >= 0
    assert [ev.name for ev in a["engine chat"].events] == ["first_token"]


async def test_rejected_request_still_has_a_trace(api):
    spans_api.clear()
    r = await api.post("/v1/chat/completions", headers=A, json=chat(model="nope"))
    assert r.status_code == 403 and len(r.headers["x-trace-id"]) == 32
    root = {s.name: s for s in spans_api.get_finished_spans()}["POST /v1/chat/completions"]
    assert root.attributes["llm.reason"] == "model_not_allowed"


# ------------------------------------------------------------------ 6단계: 툴 콜링
CALC = [{"type": "function", "function": {"name": "calculator", "description": "계산",
         "parameters": {"type": "object", "properties": {"expression": {"type": "string"}},
                        "required": ["expression"]}}}]


async def test_tool_call_passes_through_non_stream(api):
    r = await api.post("/v1/chat/completions", headers=A, json=chat(content="2+3은?") | {"tools": CALC})
    choice = r.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "calculator"
    assert json.loads(call["function"]["arguments"]) == {"expression": "2+3은?"}
    # 툴 결과를 붙여 다시 보내면 글로 답한다
    msgs = [{"role": "user", "content": "2+3은?"}, choice["message"],
            {"role": "tool", "tool_call_id": call["id"], "content": "5"}]
    r = await api.post("/v1/chat/completions", headers=A,
                       json={"model": "mock-7b", "max_tokens": 4, "messages": msgs, "tools": CALC})
    assert r.json()["choices"][0]["finish_reason"] == "length"
    assert r.json()["choices"][0]["message"]["content"]


async def test_tool_call_stream_arguments_arrive_in_pieces_and_count_as_first_token(api):
    before = metric("llm_api_ttft_seconds_count", model="mock-7b")
    name, args, finish = None, "", None
    async with api.stream("POST", "/v1/chat/completions", headers=A,
                          json=chat(stream=True, content="12 곱하기 34를 계산해 줘") | {"tools": CALC}) as r:
        async for line in r.aiter_lines():
            if not line.startswith("data: {"):
                continue
            for ch in json.loads(line[6:])["choices"]:
                for tc in ch["delta"].get("tool_calls", []):
                    name = tc["function"].get("name") or name
                    args += tc["function"].get("arguments", "")
                finish = ch["finish_reason"] or finish
    assert (name, finish) == ("calculator", "tool_calls")
    assert json.loads(args) == {"expression": "12 곱하기 34를 계산해 줘"}   # 조각을 이어 붙여야 JSON이 된다
    assert metric("llm_api_ttft_seconds_count", model="mock-7b") == before + 1


async def test_me_reports_tenant_tools(api):
    assert (await api.get("/v1/me", headers=A)).json()["tools"] == ["*"]
    b = (await api.get("/v1/me", headers=B)).json()
    assert b["tenant"] == "team-b" and "platform__calculator" in b["tools"]
    assert (await api.get("/v1/me")).status_code == 401
