"""인가(AuthZ) + 한도(Limits) — "이 테넌트가 지금 이 요청을 해도 되나".

  인가   : 테넌트가 허용된 모델만 호출 가능            → 403
  RPM    : 분당 요청 수 (토큰 버킷)                    → 429 + Retry-After
  동시성 : 동시에 열려 있는 스트림 수                  → 429
  토큰   : 하루 토큰 사용량 (요청 전 예약 → 끝나고 정산) → 429

상태는 프로세스 메모리에 있다. API를 여러 개 띄우면(4단계 k3s) 각자 따로 세므로
그때 Redis로 옮긴다. 인터페이스(check/admit/settle)는 그대로 둔다.
"""
import math
import time
from dataclasses import dataclass, field

from .errors import ApiError


@dataclass
class TenantPolicy:
    models: list[str]
    rpm: int
    tokens_per_day: int
    max_concurrency: int


@dataclass
class TenantState:
    bucket: float
    bucket_ts: float
    day: str
    tokens_used: int = 0
    tokens_reserved: int = 0
    inflight: int = 0
    meta: dict = field(default_factory=dict)


def estimate_prompt_tokens(messages) -> int:
    # 엔진과 같은 근사(4글자≈1토큰). 정확한 값은 응답의 usage로 정산한다.
    return max(1, sum(len(m.get("content") or "") for m in messages) // 4)


class Ticket:
    """허가된 요청 하나. 끝나면 반드시 settle()로 예약 토큰과 동시성 자리를 돌려준다."""

    def __init__(self, limiter, tenant, reserved):
        self.limiter, self.tenant, self.reserved, self.done = limiter, tenant, reserved, False

    def settle(self, actual_tokens: int | None):
        if self.done:
            return
        self.done = True
        s = self.limiter.state[self.tenant]
        s.inflight -= 1
        s.tokens_reserved -= self.reserved
        # usage를 못 받았으면(클라이언트가 중간에 끊음 등) 예약분을 그대로 청구 — 보수적으로
        s.tokens_used += self.reserved if actual_tokens is None else actual_tokens


class Limiter:
    def __init__(self, cfg: dict, clock=time.time):
        self.policies = {name: TenantPolicy(**p) for name, p in cfg["tenants"].items()}
        self.state: dict[str, TenantState] = {}
        self.clock = clock

    def _state(self, tenant: str) -> TenantState:
        now, day = self.clock(), time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        p = self.policies[tenant]
        s = self.state.setdefault(tenant, TenantState(bucket=p.rpm, bucket_ts=now, day=day))
        if s.day != day:  # UTC 자정에 일일 사용량 리셋
            s.day, s.tokens_used = day, 0
        # 토큰 버킷: 초당 rpm/60개씩 채워지고 최대 rpm개까지 쌓인다(=버스트 허용량)
        s.bucket = min(p.rpm, s.bucket + (now - s.bucket_ts) * p.rpm / 60)
        s.bucket_ts = now
        return s

    def admit(self, tenant: str, model: str, prompt_tokens: int, max_tokens: int) -> tuple[Ticket, dict]:
        p = self.policies.get(tenant)
        if p is None:
            raise ApiError(403, f"unknown tenant '{tenant}'", "unknown_tenant")
        if model not in p.models:
            raise ApiError(403, f"tenant '{tenant}' may not use model '{model}'", "model_not_allowed")

        s = self._state(tenant)
        if s.bucket < 1:
            wait = math.ceil((1 - s.bucket) * 60 / p.rpm)
            raise ApiError(429, f"rate limit: {p.rpm} requests/min", "rate_limit_requests",
                           {"retry-after": str(wait)})
        if s.inflight >= p.max_concurrency:
            raise ApiError(429, f"too many concurrent requests (max {p.max_concurrency})",
                           "rate_limit_concurrency", {"retry-after": "1"})
        need = prompt_tokens + max_tokens
        left = p.tokens_per_day - s.tokens_used - s.tokens_reserved
        if need > left:
            raise ApiError(429, f"daily token quota exceeded ({left} left, request needs up to {need})",
                           "quota_tokens", {"retry-after": str(self._secs_to_midnight())})

        s.bucket -= 1
        s.inflight += 1
        s.tokens_reserved += need
        headers = {
            "x-ratelimit-limit-requests": str(p.rpm),
            "x-ratelimit-remaining-requests": str(int(s.bucket)),
            "x-ratelimit-limit-tokens": str(p.tokens_per_day),
            "x-ratelimit-remaining-tokens": str(left - need),
        }
        return Ticket(self, tenant, need), headers

    def _secs_to_midnight(self) -> int:
        return int(86400 - self.clock() % 86400)

    def usage(self, tenant: str) -> dict:
        p, s = self.policies[tenant], self._state(tenant)
        return {"tenant": tenant, "day": s.day, "tokens_used": s.tokens_used,
                "tokens_reserved": s.tokens_reserved, "tokens_per_day": p.tokens_per_day,
                "inflight": s.inflight, "models": p.models}
