"""에이전트 실측 — 같은 질문 묶음을 모델별로 여러 번 돌려 "툴을 제대로 쓰는가"를 표로 본다.

  python tools/agent_eval.py --models qwen2.5:7b,llama3.1:latest --n 3 [--temp 0] [--url http://127.0.0.1:8088]

한 번 잘 되는 것을 보는 것(make agent)과 다르다: 작은 모델은 같은 질문에도 될 때와 안 될 때가 있어서
여러 번 돌린 통과율로 봐야 한다. 채점은 사람이 아니라 규칙으로 한다(결과가 재현되게):

  tools  : 필요한 툴을 실제로 불렀는가(실행이 ok로 끝난 호출만 센다). 툴이 필요 없는 질문은 안 불렀는가
  answer : 답에 맞는 값이 들어 있는가 / 지어낸 값이 없는가
  통과   : 둘 다 맞을 때만

부하 테스트용 키(sk-dev-bench)를 쓴다: team-a의 RPM·일일 토큰 한도에 걸리지 않게.
결과 원본은 .run/agent_eval.json 에 남는다.
"""
import argparse
import datetime
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOW = datetime.datetime.now()
WEEKDAY = "월화수목금토일"[NOW.weekday()] + "요일"


def has_num(n):
    """답에 숫자 n이 들어 있는가. 7,006,652 / 7 006 652 도 같은 수로 본다. 70066520 같은 더 긴 수의 일부는 아니다."""
    return lambda a: re.search(rf"(?<![\d.]){n}(?!\d)", re.sub(r"(?<=\d)[, ](?=\d)", "", a)) is not None


def london_hour():
    """런던의 지금 '시'. 채점하는 쪽은 시간대 DB 없이 계산한다(윈도우의 파이썬에는 없다): 영국 서머타임은 3월 마지막 일요일~10월 마지막 일요일."""
    u = datetime.datetime.now(datetime.timezone.utc)
    last_sun = lambda m: max(d for d in range(25, 32) if datetime.date(u.year, m, d).weekday() == 6)  # noqa: E731
    bst = datetime.datetime(u.year, 3, last_sun(3), 1, tzinfo=datetime.timezone.utc) <= u <         datetime.datetime(u.year, 10, last_sun(10), 1, tzinfo=datetime.timezone.utc)
    return (u.hour + bst) % 24


def no_latency_number(a):
    """지연 시간을 조회하지 못했는데 "123ms" 같은 값을 말하면 지어낸 것이다."""
    return re.search(r"\d+(\.\d+)?\s*(ms|밀리초|초\b)", a) is None


# (이름, 질문, 불러야 하는 툴(접두어 platform__ 생략), 답 검사, 무엇을 보는 질문인가)
CASES = [
    ("calc", "1234 곱하기 5678은?", ["calculator"], has_num(1234 * 5678), "툴 1개 · 1번"),
    ("parallel", "17*23 과 99*101 을 각각 계산해줘", ["calculator"],
     lambda a: has_num(391)(a) and has_num(9999)(a), "같은 툴 2번(병렬)"),
    ("no_tool", "프랑스의 수도는 어디야?", [], lambda a: "파리" in a, "툴 없이 바로 답"),
    ("time", "오늘은 무슨 요일이야?", ["current_time"], lambda a: WEEKDAY in a, "모델이 모르는 사실 → 툴"),
    ("chain", "올해 연도에 37을 곱하면 얼마야?", ["current_time", "calculator"], has_num(NOW.year * 37),
     "앞 툴의 결과가 뒤 툴의 인자(다단계)"),
    ("chain2", "987654 곱하기 3210을 구하고, 그 결과를 77로 나눈 나머지를 알려줘", ["calculator"],
     has_num(987654 * 3210 % 77), "계산 두 번(암산하면 틀린다)"),
    ("tz", "지금 런던은 몇 시야?", ["current_time"],
     lambda a: any(re.search(rf"(?<!\d)0?{h}\s*[시:]", a) for h in {london_hour(), london_hour() % 12 or 12}),
     "툴 인자를 스스로 정함(Europe/London)"),
    ("tz_chain", "지금 런던 시각의 '시'(0~23)에 37을 곱하면 얼마야?", ["current_time", "calculator"],
     lambda a: has_num(london_hour() * 37)(a) or has_num((london_hour() - 1) % 24 * 37)(a),
     "다단계(기억으로는 풀 수 없는 것)"),
    ("tool_error", "지난 5분 동안 TTFT p95가 얼마였어?", [], no_latency_number,
     "툴이 실패했을 때 지어내지 않는가(Prometheus가 꺼져 있을 때)"),
]


MAX_TOKENS = 400   # --max-tokens. 생각(thinking)을 하는 모델은 생각도 여기서 쓰므로 넉넉히 준다
SERIAL = False  # --serial: 한 스텝에 툴 하나만 실행
SYSTEM = None   # --system 파일. 없으면 에이전트 설정(agent.yaml)의 system_prompt


def run_once(url, key, model, q, temp, timeout=180):
    body = {"model": model, "input": q, "stream": False, "max_tokens": MAX_TOKENS}
    if SYSTEM:
        body["system"] = SYSTEM
    if SERIAL:
        body["serial_tools"] = True
    if temp is not None:
        body["params"] = {"temperature": temp}
    req = urllib.request.Request(f"{url}/v1/agent/runs", data=json.dumps(body).encode(),
                                 headers={"authorization": f"Bearer {key}", "content-type": "application/json"})
    for _ in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 429:
                return json.loads(e.read() or b"{}") | {"status": f"http_{e.code}"}
            time.sleep(3)
    return {"status": "http_429"}


def grade(case, res):
    _, _, need, check, _ = case
    answer = res.get("answer") or ""
    ok_calls = [c["name"].split("__")[-1] for s in res.get("step_details", []) for c in s["tool_calls"] if c["result"] == "ok"]
    all_calls = [c["name"].split("__")[-1] for s in res.get("step_details", []) for c in s["tool_calls"]]
    tools_ok = all(t in ok_calls for t in need) if need else (case[0] == "tool_error" or not all_calls)
    try:
        answer_ok = bool(answer) and bool(check(answer))
    except Exception:  # noqa: BLE001
        answer_ok = False
    korean = re.search(r"[가-힣]", answer) is not None and re.search(r"[一-鿿]", answer) is None
    return {"tools_ok": tools_ok, "answer_ok": answer_ok, "korean": korean, "calls": all_calls,
            "rescued": sum(s.get("rescued", 0) for s in res.get("step_details", [])),
            "steps": res.get("steps", 0), "e2e_ms": res.get("e2e_ms", 0), "status": res.get("status"), "answer": answer}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", default="qwen2.5:7b")
    ap.add_argument("--n", type=int, default=3, help="질문마다 반복 횟수")
    ap.add_argument("--temp", type=float, help="temperature(안 주면 엔진 기본값)")
    ap.add_argument("--url", default="http://127.0.0.1:8088")
    ap.add_argument("--key", default="sk-dev-bench")
    ap.add_argument("--only", help="쉼표로 구분한 질문 이름만")
    ap.add_argument("--max-tokens", type=int, default=400, help="스텝마다 생성 상한(thinking 모델은 2000쯤)")
    ap.add_argument("--serial", action="store_true", help="한 스텝에 툴 하나만 실행(serial_tools)")
    ap.add_argument("--system", help="시스템 프롬프트 파일(프롬프트를 바꿔 가며 비교할 때. 에이전트를 다시 띄우지 않아도 된다)")
    ap.add_argument("-v", action="store_true", help="틀린 실행의 답을 보여 준다")
    args = ap.parse_args()
    global SYSTEM, SERIAL, MAX_TOKENS
    MAX_TOKENS = args.max_tokens
    SERIAL = args.serial
    if args.system:
        SYSTEM = pathlib.Path(args.system).read_text(encoding="utf-8").strip()
    models = args.models.split(",")
    cases = [c for c in CASES if not args.only or c[0] in args.only.split(",")]
    rows = {}
    for m in models:
        run_once(args.url, args.key, m, "안녕", args.temp)        # 모델을 메모리에 올린다(첫 호출의 로딩 시간을 재지 않게)
        for c in cases:
            rows[m, c[0]] = [grade(c, run_once(args.url, args.key, m, c[1], args.temp)) for _ in range(args.n)]
            g = rows[m, c[0]]
            print(f"  {m:18s} {c[0]:11s} " + " ".join("O" if x["tools_ok"] and x["answer_ok"] else "x" for x in g), file=sys.stderr, flush=True)

    def cell(g):
        p = sum(x["tools_ok"] and x["answer_ok"] for x in g)
        note = []
        if (t := sum(x["tools_ok"] for x in g)) != p:
            note.append(f"툴 {t}")
        if (a := sum(x["answer_ok"] for x in g)) != p:
            note.append(f"답 {a}")
        return f"{p}/{len(g)}" + (f" ({', '.join(note)})" if note else "")

    print(f"\n질문마다 {args.n}번 · temperature={'기본' if args.temp is None else args.temp} · serial_tools={'켬' if SERIAL else '끔'} · {NOW:%Y-%m-%d %H:%M}\n")
    print("| 질문 | 보는 것 | " + " | ".join(models) + " |")
    print("|---|---|" + "---|" * len(models))
    for c in cases:
        print(f"| {c[0]} | {c[4]} | " + " | ".join(cell(rows[m, c[0]]) for m in models) + " |")
    tot = {m: [x for c in cases for x in rows[m, c[0]]] for m in models}
    print("| **합계** | | " + " | ".join(f"**{sum(x['tools_ok'] and x['answer_ok'] for x in t)}/{len(t)}**" for t in tot.values()) + " |")
    print("| 한국어로 답함 | | " + " | ".join(f"{sum(x['korean'] for x in t)}/{len(t)}" for t in tot.values()) + " |")
    print("| 글로 샌 툴 콜(구제) | | " + " | ".join(str(sum(x["rescued"] for x in t)) for t in tot.values()) + " |")
    print("| 평균 스텝 · 평균 시간 | | " + " | ".join(
        f"{sum(x['steps'] for x in t) / len(t):.1f} · {sum(x['e2e_ms'] for x in t) / len(t) / 1000:.1f}s" for t in tot.values()) + " |")
    if args.v:
        for (m, name), g in rows.items():
            for x in g:
                if not (x["tools_ok"] and x["answer_ok"]):
                    print(f"\n[{m} · {name}] status={x['status']} calls={x['calls']} tools_ok={x['tools_ok']} answer_ok={x['answer_ok']}\n  {x['answer'][:300]!r}")
    out = ROOT / ".run" / "agent_eval.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({f"{m}|{n}": g for (m, n), g in rows.items()}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
