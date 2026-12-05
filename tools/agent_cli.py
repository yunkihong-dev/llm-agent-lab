"""make agent 용: 에이전트 실행의 SSE 이벤트를 사람이 읽기 좋게 출력한다."""
import json
import sys

DIM, B, R, G, Y, X = "\033[2m", "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[0m"
writing = False
for raw in sys.stdin:
    raw = raw.strip()
    if raw.startswith("{"):          # 스트림이 아니라 에러 JSON이 온 경우
        print(f"{R}{raw}{X}")
        continue
    if not raw.startswith("data: {"):
        continue
    e = json.loads(raw[6:])
    t = e["type"]
    if t != "message.delta" and writing:
        print()
        writing = False
    if t == "run.started":
        print(f"{DIM}run {e['run_id']}  model={e['model']}  최대 {e['max_steps']}스텝  툴 {len(e['tools'])}개: {', '.join(x.split('__')[1] for x in e['tools'])}{X}")
    elif t == "step.started":
        print(f"{B}── 스텝 {e['step']}{X}" + (f" {Y}(스텝 상한: 툴 없이 답하게 함){X}" if e.get("forced_final") else ""))
    elif t == "tool.started":
        a = e["arguments"].replace("\\n", "⏎")
        print(f"   {Y}→ 툴{X} {e['name']}({a[:300]}{'…' if len(a) > 300 else ''})")
    elif t == "tool.finished":
        color = G if e["result"] == "ok" else R
        out = e["output"].replace("\n", " ")
        print(f"   {color}← {e['result']}{X} {DIM}{e['ms']:.0f}ms{X}  {out[:200]}{'…' if len(out) > 200 else ''}")
    elif t == "message.delta":
        if not writing:
            sys.stdout.write("   ")
            writing = True
        sys.stdout.write(e["text"])
        sys.stdout.flush()
    elif t == "message.retracted":
        print(f"   {Y}↑ 답이 아니라 글로 새어 나온 툴 콜 {e['calls']}개 → 툴 콜로 구제{X}")
    elif t == "step.finished":
        print(f"   {DIM}모델 {e['llm_ms']:.0f}ms (TTFT {e['ttft_ms']}ms) · 프롬프트 {e['prompt_tokens']} → 생성 {e['completion_tokens']} 토큰{X}")
    elif t == "run.finished":
        u, err = e["usage"], e.get("error")
        color = G if e["status"] == "completed" else Y if e["status"] == "max_steps" else R
        print(f"{color}{e['status']}{X}  {e['steps']}스텝 · 툴 {e['tool_calls']}회 · {e['e2e_ms'] / 1000:.2f}s · 토큰 {u['prompt_tokens']}+{u['completion_tokens']}"
              + (f"  {R}{err['code']}: {err['message']}{X}" if err else ""))
        print(f"{DIM}trace {e['trace_id']}  (make trace ID={e['trace_id']}){X}")
