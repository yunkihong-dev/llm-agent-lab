"""인증(AuthN) — "누구냐"만 판단한다. 결과는 Principal(테넌트 + 주체).

두 가지 자격증명을 받는다 (둘 다 `Authorization: Bearer <...>`):
  - API 키 `sk-...`   : 서버 간 호출용. 원문은 저장하지 않고 sha256만 비교한다.
  - JWT (RS256)       : 사람/앱 로그인용. IdP(Keycloak 등)의 JWKS 공개키로 서명을 검증한다.

권한(어떤 모델을 쓸 수 있나)·한도는 여기서 보지 않는다 → policy.py
"""
import hashlib
import hmac
import json
import pathlib
from dataclasses import dataclass

import jwt
from fastapi import Request

from .errors import ApiError


@dataclass(frozen=True)
class Principal:
    tenant: str
    subject: str   # API 키 id 또는 JWT sub
    method: str    # "api_key" | "jwt"


class Authenticator:
    def __init__(self, cfg: dict):
        self.keys = {k["sha256"]: k for k in cfg.get("api_keys", [])}
        j = cfg.get("jwt") or {}
        self.issuer, self.audience = j.get("issuer"), j.get("audience")
        self.tenant_claim = j.get("tenant_claim", "tenant")
        self.jwks_client = jwt.PyJWKClient(j["jwks_url"]) if j.get("jwks_url") else None
        self.jwks_file = pathlib.Path(j["jwks_file"]) if j.get("jwks_file") else None

    def _signing_key(self, token: str):
        if self.jwks_client:  # 운영: IdP의 /.well-known/... JWKS를 가져와 캐시
            return self.jwks_client.get_signing_key_from_jwt(token).key
        if self.jwks_file and self.jwks_file.exists():  # 로컬: 파일
            kid = jwt.get_unverified_header(token).get("kid")
            for k in json.loads(self.jwks_file.read_text())["keys"]:
                if k.get("kid") == kid:
                    return jwt.PyJWK(k).key
        raise ApiError(401, "unknown signing key", "invalid_token")

    def __call__(self, request: Request) -> Principal:
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            raise ApiError(401, "missing bearer credential", "missing_credential")
        cred = h[7:].strip()

        if cred.startswith("sk-"):
            digest = hashlib.sha256(cred.encode()).hexdigest()
            # 해시 비교도 상수 시간으로 (타이밍 공격 습관 들이기)
            for stored, k in self.keys.items():
                if hmac.compare_digest(stored, digest):
                    return Principal(k["tenant"], k["id"], "api_key")
            raise ApiError(401, "invalid api key", "invalid_api_key")

        try:
            claims = jwt.decode(cred, self._signing_key(cred), algorithms=["RS256"],
                                audience=self.audience, issuer=self.issuer,
                                options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.ExpiredSignatureError:
            raise ApiError(401, "token expired", "token_expired")
        except jwt.PyJWTError as e:
            raise ApiError(401, f"invalid token: {e}", "invalid_token")
        tenant = claims.get(self.tenant_claim)
        if not tenant:
            raise ApiError(403, f"token has no '{self.tenant_claim}' claim", "no_tenant")
        return Principal(tenant, claims["sub"], "jwt")
