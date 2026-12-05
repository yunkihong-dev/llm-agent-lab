"""2단계 테스트: 인증 / 인가 / 한도. mock 엔진을 네트워크 없이 같은 프로세스에 붙인다."""
import importlib.util
import json
import os
import pathlib
import time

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


@pytest.fixture
async def api(keypair):
    cfg = load_config()
    cfg["jwt"]["jwks_file"] = str(keypair[1])
    engine = httpx.AsyncClient(transport=httpx.ASGITransport(mock_engine.app), base_url="http://engine")
    app = create_app(cfg, engine)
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
    assert ids(await api.get("/v1/models", headers=A)) == ["gemma3:4b", "mock-7b"]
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
    t1, _ = lim.admit("team-b", "mock-7b", 1, 1)
    t2, _ = lim.admit("team-b", "mock-7b", 1, 1)
    r = await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limit_concurrency"
    t1.settle(2); t2.settle(2)
    assert (await api.post("/v1/chat/completions", json=chat(max_tokens=1), headers=B)).status_code == 200
