"""인가(AuthZ) + 한도(Limits) — "이 테넌트가 지금 이 요청을 해도 되나".

  인가   : 테넌트가 허용된 모델만 호출 가능            → 403
  RPM    : 분당 요청 수 (토큰 버킷)                    → 429 + Retry-After
  동시성 : 동시에 열려 있는 스트림 수                  → 429
  토큰   : 하루 토큰 사용량 (요청 전 예약 → 끝나고 정산) → 429

저장소 두 가지, 같은 인터페이스(admit → Ticket.settle, usage):
  MemoryLimiter : 프로세스 메모리. API 1개일 때·테스트용
  RedisLimiter  : API가 여러 개(k8s replicas)여도 한도를 함께 센다. Lua 스크립트로 원자적 처리
"""
import math
import time
import uuid
import json
from dataclasses import dataclass, field

from .errors import ApiError

LEASE_SECONDS = 660   # 동시성 자리 임대 시간 — 게이트웨이 최대 응답 시간(600s)보다 길게
DAY_TTL = 2 * 86400


@dataclass
class TenantPolicy:
    models: list[str]
    rpm: int
    tokens_per_day: int
    max_concurrency: int
    tools: list[str] = field(default_factory=list)   # 에이전트가 이 테넌트 대신 부를 수 있는 툴. "*"는 전부


def estimate_prompt_tokens(messages, tools=None) -> int:
    # 엔진과 같은 근사(4글자≈1토큰). 정확한 값은 응답의 usage로 정산한다.
    # 툴 정의와 지난 툴 호출(인자)도 프롬프트다 — 에이전트는 스텝마다 이것들을 전부 다시 보낸다.
    chars = sum(len(m.get("content") or "") + (len(json.dumps(m["tool_calls"])) if m.get("tool_calls") else 0)
                for m in messages)
    return max(1, (chars + (len(json.dumps(tools)) if tools else 0)) // 4)


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def secs_to_midnight(ts: float) -> int:
    return int(86400 - ts % 86400)


class Ticket:
    """허가된 요청 하나. 끝나면 반드시 settle()로 예약 토큰과 동시성 자리를 돌려준다."""

    def __init__(self, release, reserved: int):
        self._release, self.reserved, self.done = release, reserved, False

    async def settle(self, actual_tokens: int | None):
        if self.done:
            return
        self.done = True
        # usage를 못 받았으면(클라이언트가 중간에 끊음 등) 예약분을 그대로 청구 — 보수적으로
        await self._release(self.reserved if actual_tokens is None else actual_tokens)


class BaseLimiter:
    def __init__(self, cfg: dict, clock=time.time):
        self.policies = {name: TenantPolicy(**p) for name, p in cfg["tenants"].items()}
        self.clock = clock

    def authorize(self, tenant: str, model: str) -> TenantPolicy:
        p = self.policies.get(tenant)
        if p is None:
            raise ApiError(403, f"unknown tenant '{tenant}'", "unknown_tenant")
        if model not in p.models:
            raise ApiError(403, f"tenant '{tenant}' may not use model '{model}'", "model_not_allowed")
        return p

    def _deny(self, code: int, p: TenantPolicy, retry: int, left: int, need: int, now: float):
        if code == 1:
            raise ApiError(429, f"rate limit: {p.rpm} requests/min", "rate_limit_requests",
                           {"retry-after": str(retry)})
        if code == 2:
            raise ApiError(429, f"too many concurrent requests (max {p.max_concurrency})",
                           "rate_limit_concurrency", {"retry-after": "1"})
        raise ApiError(429, f"daily token quota exceeded ({left} left, request needs up to {need})",
                       "quota_tokens", {"retry-after": str(secs_to_midnight(now))})

    @staticmethod
    def _headers(p: TenantPolicy, remaining_req: int, remaining_tok: int) -> dict:
        return {"x-ratelimit-limit-requests": str(p.rpm),
                "x-ratelimit-remaining-requests": str(remaining_req),
                "x-ratelimit-limit-tokens": str(p.tokens_per_day),
                "x-ratelimit-remaining-tokens": str(remaining_tok)}


# ------------------------------------------------------------------ memory
class MemoryLimiter(BaseLimiter):
    def __init__(self, cfg, clock=time.time):
        super().__init__(cfg, clock)
        self.s: dict[str, dict] = {}

    def _state(self, tenant):
        now, p = self.clock(), self.policies[tenant]
        s = self.s.setdefault(tenant, {"bucket": p.rpm, "ts": now, "day": utc_day(now),
                                       "used": 0, "reserved": 0, "inflight": 0})
        if s["day"] != utc_day(now):
            s["day"], s["used"] = utc_day(now), 0
        s["bucket"] = min(p.rpm, s["bucket"] + (now - s["ts"]) * p.rpm / 60)
        s["ts"] = now
        return s

    async def admit(self, tenant, model, prompt_tokens, max_tokens):
        p = self.authorize(tenant, model)
        s, now, need = self._state(tenant), self.clock(), prompt_tokens + max_tokens
        left = p.tokens_per_day - s["used"] - s["reserved"]
        if s["bucket"] < 1:
            self._deny(1, p, math.ceil((1 - s["bucket"]) * 60 / p.rpm), left, need, now)
        if s["inflight"] >= p.max_concurrency:
            self._deny(2, p, 1, left, need, now)
        if need > left:
            self._deny(3, p, 0, left, need, now)
        s["bucket"] -= 1
        s["inflight"] += 1
        s["reserved"] += need

        async def release(actual):
            s["inflight"] -= 1
            s["reserved"] -= need
            s["used"] += actual

        return Ticket(release, need), self._headers(p, int(s["bucket"]), left - need)

    async def usage(self, tenant):
        p, s = self.policies[tenant], self._state(tenant)
        return {"tenant": tenant, "day": s["day"], "tokens_used": s["used"],
                "tokens_reserved": s["reserved"], "tokens_per_day": p.tokens_per_day,
                "inflight": s["inflight"], "models": p.models}


# ------------------------------------------------------------------ redis
# 확인과 차감을 한 번에(원자적으로) 해야 API 여러 대가 동시에 와도 한도를 넘지 않는다.
#   KEYS: bucket(hash) inflight(zset: 요청id→임대만료) used(int) reserved(int)
#   동시성은 카운터가 아니라 "임대(lease)"다: API 파드가 요청 도중 죽어도 만료되면 자리가 돌아온다.
ADMIT_LUA = """
local now, rpm, maxc = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local tpd, need, rid, lease = tonumber(ARGV[4]), tonumber(ARGV[5]), ARGV[6], tonumber(ARGV[7])
local b = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = math.min(rpm, (tonumber(b[1]) or rpm) + (now - (tonumber(b[2]) or now)) * rpm / 60)
local used = tonumber(redis.call('GET', KEYS[3]) or '0')
local res = tonumber(redis.call('GET', KEYS[4]) or '0')
local left = tpd - used - res
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], 300)
if tokens < 1 then return {1, math.ceil((1 - tokens) * 60 / rpm), left} end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[2]) >= maxc then return {2, 1, left} end
if need > left then return {3, 0, left} end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens - 1))
redis.call('ZADD', KEYS[2], now + lease, rid)
redis.call('EXPIRE', KEYS[2], lease + 60)
redis.call('INCRBY', KEYS[4], need)
redis.call('EXPIRE', KEYS[4], tonumber(ARGV[8]))
return {0, math.floor(tokens - 1), left - need}
"""
SETTLE_LUA = """
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('DECRBY', KEYS[3], tonumber(ARGV[2]))
redis.call('INCRBY', KEYS[2], tonumber(ARGV[3]))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
return 1
"""


class RedisLimiter(BaseLimiter):
    def __init__(self, cfg, redis, clock=time.time):
        super().__init__(cfg, clock)
        self.r = redis
        self._admit = redis.register_script(ADMIT_LUA)
        self._settle = redis.register_script(SETTLE_LUA)

    @staticmethod
    def _keys(tenant, day):
        # {tenant} 해시태그: Redis Cluster에서도 한 테넌트의 키가 같은 슬롯에 모이게
        t = "{" + tenant + "}"
        return [f"rl:{t}:bucket", f"rl:{t}:inflight", f"q:{t}:{day}:used", f"q:{t}:{day}:reserved"]

    async def admit(self, tenant, model, prompt_tokens, max_tokens):
        p = self.authorize(tenant, model)
        now, need, rid = self.clock(), prompt_tokens + max_tokens, uuid.uuid4().hex
        day = utc_day(now)
        k = self._keys(tenant, day)
        code, a, b = await self._admit(keys=k, args=[now, p.rpm, p.max_concurrency, p.tokens_per_day,
                                                     need, rid, LEASE_SECONDS, DAY_TTL])
        if code:
            self._deny(code, p, a, b, need, now)

        async def release(actual):
            # 예약한 날의 키로 정산한다(자정을 넘겨 끝난 요청도 맞게)
            await self._settle(keys=[k[1], k[2], k[3]], args=[rid, need, actual, DAY_TTL])

        return Ticket(release, need), self._headers(p, a, b)

    async def usage(self, tenant):
        p, now = self.policies[tenant], self.clock()
        day = utc_day(now)
        _, infl, used, res = self._keys(tenant, day)
        async with self.r.pipeline(transaction=False) as pipe:
            pipe.get(used).get(res).zcount(infl, now, "+inf")
            u, r, n = await pipe.execute()
        return {"tenant": tenant, "day": day, "tokens_used": int(u or 0),
                "tokens_reserved": int(r or 0), "tokens_per_day": p.tokens_per_day,
                "inflight": int(n), "models": p.models}

    async def ping(self) -> bool:
        return bool(await self.r.ping())


def make_limiter(cfg: dict, redis_url: str | None = None, redis=None):
    if redis is not None:
        return RedisLimiter(cfg, redis)
    if redis_url:
        import redis.asyncio as aioredis
        return RedisLimiter(cfg, aioredis.from_url(redis_url, decode_responses=True))
    return MemoryLimiter(cfg)
