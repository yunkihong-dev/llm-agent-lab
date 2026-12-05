"""LLM 지연 시간 벤치마크 — TTFT / TPOT / ITL / E2E.

  TTFT : 요청 보낸 뒤 첫 토큰이 도착할 때까지 (prefill + 큐 대기 + 네트워크)
  ITL  : 토큰과 토큰 사이 간격 하나하나 (inter-token latency, 분포로 본다)
  TPOT : 첫 토큰 이후 토큰당 평균 시간 = (E2E - TTFT) / (출력 토큰 수 - 1)
  E2E  : 요청 시작 ~ 마지막 토큰까지 전체

사용:
  uv run python tools/bench/bench.py --url http://127.0.0.1:8000 -n 64 -c 8
"""
import argparse
import asyncio
import json
import statistics
import time

import httpx


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p / 100
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


async def one(client, args, prompt):
    body = {"model": args.model, "stream": True, "max_tokens": args.max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    t0 = time.perf_counter()
    stamps = []
    async with client.stream("POST", "/v1/chat/completions", json=body, headers=args.headers) as r:
        if r.status_code != 200:
            await r.aread()
            return {"error": f"{r.status_code} {r.text[:120]}"}
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                continue  # 끊지 말고 서버가 스트림을 닫을 때까지 읽는다(게이트웨이 로그에 DC로 안 남게)
            choices = json.loads(data).get("choices") or []  # usage 전용 청크는 choices가 빈 배열
            if choices and choices[0].get("delta", {}).get("content"):
                stamps.append(time.perf_counter())
    if not stamps:
        return {"error": "no tokens"}
    e2e = stamps[-1] - t0
    ttft = stamps[0] - t0
    itl = [b - a for a, b in zip(stamps, stamps[1:])]
    tpot = (e2e - ttft) / (len(stamps) - 1) if len(stamps) > 1 else 0.0
    return {"ttft": ttft, "tpot": tpot, "itl": itl, "e2e": e2e, "tokens": len(stamps)}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--model", default="mock-7b")
    ap.add_argument("-n", "--requests", type=int, default=32)
    ap.add_argument("-c", "--concurrency", type=int, default=4)
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--prompt-chars", type=int, default=2000)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--cacert", default=None, help="게이트웨이(HTTPS) 인증서를 서명한 CA 파일")
    args = ap.parse_args()
    args.headers = {"authorization": f"Bearer {args.api_key}"} if args.api_key else {}

    prompt = ("LLM 서빙 성능을 측정합니다. " * 200)[: args.prompt_chars]
    sem = asyncio.Semaphore(args.concurrency)
    limits = httpx.Limits(max_connections=args.concurrency * 2)
    async with httpx.AsyncClient(base_url=args.url, timeout=300, limits=limits,
                                 verify=args.cacert or True) as client:
        async def run():
            async with sem:
                return await one(client, args, prompt)

        t0 = time.perf_counter()
        results = await asyncio.gather(*[run() for _ in range(args.requests)])
        wall = time.perf_counter() - t0

    ok = [r for r in results if "error" not in r]
    errs = [r["error"] for r in results if "error" in r]
    print(f"\nrequests={args.requests} concurrency={args.concurrency} "
          f"max_tokens={args.max_tokens} prompt_chars={args.prompt_chars}")
    print(f"ok={len(ok)} errors={len(errs)}" + (f"  e.g. {errs[0]}" if errs else ""))
    if not ok:
        return
    rows = {
        "TTFT": [r["ttft"] for r in ok],
        "TPOT": [r["tpot"] for r in ok],
        "ITL": [x for r in ok for x in r["itl"]],
        "E2E": [r["e2e"] for r in ok],
    }
    print(f"\n{'metric':<6}{'mean':>10}{'p50':>10}{'p90':>10}{'p99':>10}   (ms)")
    for k, xs in rows.items():
        ms = [x * 1000 for x in xs]
        print(f"{k:<6}{statistics.mean(ms):>10.1f}{pct(ms,50):>10.1f}{pct(ms,90):>10.1f}{pct(ms,99):>10.1f}")
    toks = sum(r["tokens"] for r in ok)
    print(f"\nthroughput: {len(ok)/wall:.2f} req/s, {toks/wall:.1f} output tok/s (wall {wall:.1f}s)")


if __name__ == "__main__":
    asyncio.run(main())
