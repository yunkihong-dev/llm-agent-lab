"""로컬 개발용 인증 도구 — Keycloak 같은 IdP 없이 인증 흐름을 실험한다.

  keygen                       RSA 키쌍 + JWKS 파일 생성 (IdP의 서명 키 역할)
  mint --tenant team-a         RS256 JWT 발급 (IdP가 주는 access token 역할)
  apikey --tenant team-a       API 키 생성 → 키 원문은 사용자에게, sha256만 설정 파일에

실제 운영에서는 keygen/mint를 Keycloak 등이 하고, API는 JWKS URL만 바라본다.
"""
import argparse
import hashlib
import json
import pathlib
import secrets
import time

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

ROOT = pathlib.Path(__file__).resolve().parents[2]
DIR = ROOT / ".run" / "devauth"
PRIV, JWKS = DIR / "private.pem", DIR / "jwks.json"
ISSUER, AUDIENCE, KID = "http://localhost/dev-idp", "llm-api", "dev-1"


def keygen(_):
    DIR.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    PRIV.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid=KID, use="sig", alg="RS256")
    JWKS.write_text(json.dumps({"keys": [jwk]}, indent=2))
    print(f"wrote {PRIV}\nwrote {JWKS}")


def mint(a):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": a.sub, "tenant": a.tenant,
              "iat": now, "exp": now + a.ttl}
    print(jwt.encode(claims, PRIV.read_bytes(), algorithm="RS256", headers={"kid": KID}))


def apikey(a):
    key = "sk-" + secrets.token_urlsafe(32)
    print(f"key   : {key}   ← 사용자에게 한 번만 보여 준다")
    print(f"config: - {{id: {a.id}, tenant: {a.tenant}, "
          f"sha256: {hashlib.sha256(key.encode()).hexdigest()}}}")


ap = argparse.ArgumentParser()
sub = ap.add_subparsers(required=True)
sub.add_parser("keygen").set_defaults(fn=keygen)
m = sub.add_parser("mint")
m.add_argument("--tenant", required=True)
m.add_argument("--sub", default="dev-user")
m.add_argument("--ttl", type=int, default=3600)
m.set_defaults(fn=mint)
k = sub.add_parser("apikey")
k.add_argument("--tenant", required=True)
k.add_argument("--id", default="key-" + secrets.token_hex(3))
k.set_defaults(fn=apikey)
args = ap.parse_args()
args.fn(args)
