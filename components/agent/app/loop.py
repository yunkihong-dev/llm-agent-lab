"""에이전트 루프 — 모델이 "답"을 낼 때까지 [모델 호출 → 툴 실행 → 결과를 대화에 붙임]을 반복한다.

  messages = [system, user]
  반복:
    모델 호출(messages, tools)          ← 모델은 글로 답하거나, "이 툴을 이 인자로 불러 달라"(tool_calls)고 한다
    tool_calls가 없으면 → 그 글이 최종 답. 끝.
    있으면 → 툴을 실행하고, assistant(tool_calls) + tool(결과) 메시지를 messages에 붙이고 다시.

모델은 툴을 직접 실행하지 못한다. "부르고 싶다"는 JSON을 낼 뿐이고, 실제 실행·권한 확인·시간 제한은 전부 여기(플랫폼)의 일이다.
멈추는 조건도 여기서 강제한다: 스텝 수 상한, 전체 시간 상한, 툴 1회 시간 상한, 같은 호출 반복 차단.
"""
import asyncio
import json
import time
import uuid

import httpx
from opentelemetry import trace
from opentelemetry.propagate import inject
from opentelemetry.trace import SpanKind, Status, StatusCode

from . import telemetry as tel
from .rescue import rescue_tool_calls
from .tools import ToolRegistry, allowed

DEFERRED = ("실행하지 않았습니다. 이 스텝에서는 툴을 {n}개까지만 실행합니다. 앞에서 실행된 툴의 결과를 확인한 뒤, "
            "아직 필요하면 그 결과의 실제 값을 인자에 넣어 다시 호출하세요.")
FINAL_NUDGE = "더 이상 툴을 쓸 수 없다. 지금까지의 툴 결과만으로 사용자에게 최종 답을 하라."


class Run:
    """실행 1회의 상태. events()가 진행 상황을 하나씩 내보낸다(스트리밍이면 그대로 SSE, 아니면 모아서 JSON)."""

    def __init__(self, *, api: httpx.AsyncClient, registry: ToolRegistry, cfg: dict, auth: str, me: dict,
                 req: dict, parent_ctx=None, rid: str = ""):
        self.api, self.registry, self.cfg, self.auth, self.me, self.req = api, registry, cfg, auth, me, req
        # 프로필: 용도별로 플랫폼이 정해 둔 묶음(시스템 프롬프트 · 한도 · 보이는 툴). 요청은 이름으로 고를 뿐, 값을 올릴 수는 없다.
        self.profile = (cfg.get("profiles") or {}).get(req.get("profile") or "", {})
        lim = self.lim = cfg["limits"] | (self.profile.get("limits") or {})
        self.max_steps = max(1, min(int(req.get("max_steps") or lim["max_steps"]), lim["max_steps"]))
        self.deadline = time.monotonic() + lim["run_timeout_s"]
        self.run_id, self.rid = f"run_{uuid.uuid4().hex[:16]}", rid
        self.model, self.tenant = req.get("model", ""), me["tenant"]
        self.t0 = time.perf_counter()
        self.steps, self.status, self.answer, self.error = [], "error", "", None
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0}
        self.tool_calls = 0
        self.span = tel.tracer.start_span("POST /v1/agent/runs", context=parent_ctx, kind=SpanKind.SERVER,
                                          attributes={"agent.run_id": self.run_id, "tenant": self.tenant,
                                                      "gen_ai.request.model": self.model})
        self.ctx = trace.set_span_in_context(self.span)
        self.trace_id = f"{self.span.get_span_context().trace_id:032x}"
        self._done = False

    # ------------------------------------------------------------------ 한 스텝의 모델 호출
    async def _llm(self, messages, tools, step_ctx):
        """API의 /v1/chat/completions를 스트리밍으로 부른다. 글 조각은 바로 내보내고, 툴 콜 조각은 index별로 이어 붙인다.
        제너레이터: ("delta", 글조각)들을 내다가 마지막에 ("done", 결과)를 한 번 낸다."""
        body = {"model": self.model, "messages": messages, "stream": True,
                "max_tokens": int(self.req.get("max_tokens") or self.profile.get("default_max_tokens")
                                  or self.cfg.get("default_max_tokens", 512))}
        body |= self.req.get("params") or {}     # temperature 등 엔진에 그대로 넘길 값
        if tools:
            body["tools"] = tools
        span = tel.tracer.start_span("llm", context=step_ctx, kind=SpanKind.CLIENT,
                                     attributes={"gen_ai.request.model": self.model, "llm.messages": len(messages)})
        # 사용자의 자격증명을 그대로 전달한다 → 이 호출도 사용자의 RPM·토큰 한도에서 차감된다.
        headers = {"authorization": self.auth, "x-agent-run": self.run_id}
        inject(headers, context=trace.set_span_in_context(span))
        t0, ttft = time.perf_counter(), None
        text, calls, usage, finish = "", {}, {}, None
        try:
            remaining = max(1.0, self.deadline - time.monotonic())
            async with self.api.stream("POST", "/v1/chat/completions", json=body, headers=headers,
                                       timeout=httpx.Timeout(remaining, connect=5)) as r:
                if r.status_code != 200:
                    err = (json.loads(await r.aread()) or {}).get("error") or {}
                    span.set_status(Status(StatusCode.ERROR, err.get("code", str(r.status_code))))
                    yield "done", {"error": {"status": r.status_code, "code": err.get("code", "upstream_error"),
                                             "message": err.get("message", "LLM 호출 실패")}}
                    return
                async for line in r.aiter_lines():
                    if not line.startswith("data: {"):
                        continue
                    d = json.loads(line[6:])
                    usage = d.get("usage") or usage
                    for ch in d.get("choices") or []:
                        finish = ch.get("finish_reason") or finish
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            ttft = ttft or time.perf_counter() - t0
                            text += delta["content"]
                            yield "delta", delta["content"]
                        for tc in delta.get("tool_calls") or []:
                            ttft = ttft or time.perf_counter() - t0
                            c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                            fn = tc.get("function") or {}
                            c["id"] = tc.get("id") or c["id"]
                            c["name"] = fn.get("name") or c["name"]
                            c["arguments"] += fn.get("arguments") or ""
        except (httpx.TimeoutException, TimeoutError):
            span.set_status(Status(StatusCode.ERROR, "timeout"))
            yield "done", {"error": {"status": 504, "code": "run_timeout", "message": "LLM 호출이 시간 안에 끝나지 않았습니다"}}
            return
        except httpx.HTTPError as e:
            span.set_status(Status(StatusCode.ERROR, type(e).__name__))
            yield "done", {"error": {"status": 502, "code": "api_unreachable", "message": f"API에 닿을 수 없습니다: {type(e).__name__}"}}
            return
        finally:
            span.set_attributes({"gen_ai.usage.input_tokens": usage.get("prompt_tokens", 0),
                                 "gen_ai.usage.output_tokens": usage.get("completion_tokens", 0),
                                 "llm.tool_calls": len(calls)})
            span.end()
        yield "done", {"text": text, "calls": [calls[i] for i in sorted(calls)], "usage": usage, "finish": finish,
                       "ttft_ms": None if ttft is None else round(ttft * 1000, 1),
                       "ms": round((time.perf_counter() - t0) * 1000, 1)}

    # ------------------------------------------------------------------ 툴 1회 실행
    async def _tool(self, call, specs, patterns, seen, step_ctx):
        """권한·인자를 확인하고 실행한다. 어떤 경우에도 모델에게 돌려줄 문자열을 만든다."""
        name, lim = call["name"], self.lim
        label = name if name in specs else "unknown"   # 메트릭 레이블은 등록된 툴 이름만
        span = tel.tracer.start_span(f"tool {label}", context=step_ctx, kind=SpanKind.CLIENT,
                                     attributes={"tool.name": name, "tool.args_chars": len(call["arguments"])})
        t0, args = time.perf_counter(), None
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            result, out = "bad_args", "인자가 올바른 JSON 객체가 아닙니다. 스키마에 맞는 JSON으로 다시 호출하세요."
        else:
            key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if name not in specs:
                result, out = "unknown", f"'{name}'이라는 툴은 없습니다. 쓸 수 있는 툴: {', '.join(sorted(specs)) or '없음'}"
            elif not allowed(name, patterns):
                # 모델이 무엇을 내놓든, 테넌트에 허용되지 않은 툴은 실행하지 않는다
                result, out = "denied", f"이 테넌트는 '{name}' 툴을 쓸 권한이 없습니다."
            elif key in seen and not lim.get("allow_repeat_calls"):
                # (코딩처럼 상태가 바뀌는 작업은 같은 호출을 다시 해야 한다: 고친 뒤 같은 파일을 다시 읽기, 테스트 다시 돌리기)
                result, out = "duplicate", f"같은 인자로 이미 호출했습니다. 그때의 결과: {seen[key]}"
            else:
                timeout = min(lim["tool_timeout_s"], max(0.1, self.deadline - time.monotonic()))
                result, out = await self.registry.call(name, args, timeout)
                if len(out) > lim["max_tool_output_chars"]:
                    out = out[:lim["max_tool_output_chars"]] + "\n…(결과가 길어 잘림)"
                if result == "ok":
                    seen[key] = out
        ms = round((time.perf_counter() - t0) * 1000, 1)
        tel.TOOL_CALLS.labels(label, result).inc()
        tel.TOOL_SECONDS.labels(label).observe(ms / 1000)
        span.set_attributes({"tool.result": result, "tool.output_chars": len(out)})
        if result != "ok":
            span.set_status(Status(StatusCode.ERROR, result))
        span.end()
        # 감사 로그: 누가(테넌트) 어떤 툴을 불렀고 결과가 무엇이었나. 인자·결과 본문은 남기지 않고 크기만(7단계에서 정책화)
        tel.log("agent.tool", step_ctx, "INFO" if result == "ok" else "WARN", run_id=self.run_id, tenant=self.tenant,
                tool=name, result=result, ms=ms, args_chars=len(call["arguments"]), output_chars=len(out))
        self.tool_calls += 1
        return {"id": call["id"], "name": name, "arguments": args if args is not None else call["arguments"],
                "result": result, "ms": ms, "output": out}

    def _deferred(self, call, specs, cap, step_ctx):
        """스텝당 상한을 넘은 툴 콜: 실행하지 않고, 왜 안 했는지를 툴 결과 자리에 넣어 모델에게 돌려준다."""
        name = call["name"]
        try:
            args = json.loads(call["arguments"] or "{}")
        except ValueError:
            args = call["arguments"]
        tel.TOOL_CALLS.labels(name if name in specs else "unknown", "deferred").inc()
        tel.log("agent.tool", step_ctx, "INFO", run_id=self.run_id, tenant=self.tenant, tool=name, result="deferred",
                ms=0, args_chars=len(call["arguments"]), output_chars=0)
        return {"id": call["id"], "name": name, "arguments": args, "result": "deferred", "ms": 0.0,
                "output": DEFERRED.format(n=cap)}

    # ------------------------------------------------------------------ 루프
    async def events(self):
        try:
            async for ev in self._loop():
                yield ev
        except asyncio.CancelledError:      # 클라이언트가 도중에 끊음
            self.status = "cancelled"
            raise
        finally:
            self._finish()

    async def _loop(self):
        req, lim = self.req, self.lim
        specs = await self.registry.specs()
        patterns = self.me.get("tools") or []
        scope = self.profile.get("tools") or self.cfg.get("tools") or ["*"]   # 이 용도에 보여 줄 툴(테넌트 권한과 교집합)
        visible = {n: s for n, s in specs.items() if allowed(n, patterns) and allowed(n, scope)
                   and (not req.get("tools") or n in req["tools"])}   # 요청이 툴을 더 좁힐 수는 있어도 넓힐 수는 없다
        messages = [{"role": "system", "content": req.get("system") or self.profile.get("system_prompt") or self.cfg["system_prompt"]}]
        messages += req.get("messages") or [{"role": "user", "content": req.get("input", "")}]
        seen: dict = {}
        yield {"type": "run.started", "run_id": self.run_id, "trace_id": self.trace_id, "model": self.model,
               "tools": sorted(visible), "max_steps": self.max_steps}

        for step in range(1, self.max_steps + 1):
            if time.monotonic() >= self.deadline:
                self.status, self.error = "timeout", {"code": "run_timeout", "message": f"{lim['run_timeout_s']}초 안에 끝나지 않았습니다"}
                break
            forced = step == self.max_steps and step > 1 and bool(visible)   # 마지막 스텝: 툴 없이 답하게 한다
            step_span = tel.tracer.start_span(f"step {step}", context=self.ctx, attributes={"agent.step": step})
            step_ctx = trace.set_span_in_context(step_span)
            yield {"type": "step.started", "step": step, "forced_final": forced}
            sent = messages + [{"role": "user", "content": FINAL_NUDGE}] if forced else messages
            out = None
            async for kind, val in self._llm(sent, None if forced else list(visible.values()), step_ctx):
                if kind == "delta":
                    yield {"type": "message.delta", "step": step, "text": val}
                else:
                    out = val
            if "error" in out:
                step_span.set_status(Status(StatusCode.ERROR, out["error"]["code"]))
                step_span.end()
                self.status = "timeout" if out["error"]["code"] == "run_timeout" else "error"
                self.error = out["error"]
                break
            u = out["usage"]
            self.usage["prompt_tokens"] += u.get("prompt_tokens", 0)
            self.usage["completion_tokens"] += u.get("completion_tokens", 0)
            record = {"step": step, "llm_ms": out["ms"], "ttft_ms": out["ttft_ms"],
                      "prompt_tokens": u.get("prompt_tokens", 0), "completion_tokens": u.get("completion_tokens", 0),
                      "tool_calls": []}
            self.steps.append(record)

            if not out["calls"] and not forced and visible and (rescued := rescue_tool_calls(out["text"])):
                # 모델이 툴 콜을 tool_calls가 아니라 글(JSON)로 냈다 → 답이 아니라 툴 콜로 취급한다(rescue.py).
                # 그 글은 이미 message.delta로 흘러갔으니, 클라이언트에게 "방금 글은 답이 아니었다"고 알린다.
                out["calls"], out["text"] = rescued, ""
                record["rescued"] = len(rescued)
                tel.RESCUED.labels(self._label()).inc(len(rescued))
                step_span.set_attribute("agent.rescued_tool_calls", len(rescued))
                tel.log("agent.rescue", step_ctx, "WARN", run_id=self.run_id, tenant=self.tenant, step=step,
                        calls=len(rescued))
                yield {"type": "message.retracted", "step": step, "reason": "tool_call_in_text", "calls": len(rescued)}

            if not out["calls"]:
                self.answer = out["text"]
                self.status = "max_steps" if forced else "completed"
                step_span.end()
                yield {"type": "step.finished", **record}
                break

            # 모델이 툴을 불러 달라고 했다. 대화에 "assistant가 이렇게 불렀다"를 남기고 실행한다.
            messages.append({"role": "assistant", "content": out["text"] or None, "tool_calls": [
                {"id": c["id"] or f"call_{i}", "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                for i, c in enumerate(out["calls"])]})
            for i, c in enumerate(out["calls"]):
                c["id"] = c["id"] or f"call_{i}"
                yield {"type": "tool.started", "step": step, "id": c["id"], "name": c["name"], "arguments": c["arguments"]}
            sem = asyncio.Semaphore(lim["max_parallel_tools"])
            # 한 스텝에 실행할 툴 수 상한(0 = 제한 없음). 작은 모델은 "앞 툴의 결과가 있어야 정할 수 있는 인자"를
            # 지어 넣어서 두 툴을 한꺼번에 부른다(예: current_time과 calculator("2023*37")를 같이).
            # 상한을 1로 두면 첫 툴만 실행하고 나머지는 "결과를 보고 다시 불러라"로 돌려보낸다 → 실제 값으로 다시 부르게 된다.
            # 대가: 서로 무관한 툴들도 한 스텝에 하나씩이라 스텝(=LLM 호출)이 늘어난다. 요청은 좁힐 수만 있다(serial_tools).
            cap = 1 if req.get("serial_tools") else int(lim.get("max_tool_calls_per_step") or 0)

            async def guarded(i, c):
                if cap and i >= cap:
                    return self._deferred(c, specs, cap, step_ctx)
                async with sem:
                    return await self._tool(c, specs, patterns, seen, step_ctx)
            results = await asyncio.gather(*(guarded(i, c) for i, c in enumerate(out["calls"])))   # 한 스텝의 툴들은 동시에
            for res in results:
                # 툴 결과는 role=tool 메시지로 돌려준다. tool_call_id로 어느 호출의 결과인지 짝을 맞춘다.
                messages.append({"role": "tool", "tool_call_id": res["id"], "content": res["output"]})
                record["tool_calls"].append({k: res[k] for k in ("name", "arguments", "result", "ms")})
                yield {"type": "tool.finished", "step": step, **res}
            step_span.end()
            yield {"type": "step.finished", **record}
        else:
            # max_steps가 1이거나 툴이 없는데도 답이 안 나온 드문 경우
            self.status = "max_steps"

        yield {"type": "run.finished", **self.summary()}

    def summary(self) -> dict:
        return {"run_id": self.run_id, "trace_id": self.trace_id, "status": self.status, "answer": self.answer,
                "error": self.error, "steps": len(self.steps), "tool_calls": self.tool_calls,
                "usage": self.usage | {"total_tokens": sum(self.usage.values())},
                "e2e_ms": round((time.perf_counter() - self.t0) * 1000, 1), "step_details": self.steps}

    def _label(self) -> str:
        return self.model if self.model in (self.me.get("models") or []) else "other"   # 메트릭 레이블은 허용된 모델 이름만

    def _finish(self):
        if self._done:
            return
        self._done = True
        e2e = time.perf_counter() - self.t0
        label = self._label()
        tel.RUNS.labels(self.tenant, label, self.status).inc()
        if self.steps:
            tel.STEPS.labels(label).observe(len(self.steps))
            tel.RUN_PROMPT_TOKENS.labels(label).observe(self.usage["prompt_tokens"])
        if self.status in ("completed", "max_steps"):
            tel.RUN_SECONDS.labels(label).observe(e2e, {"trace_id": self.trace_id})
        self.span.set_attributes({"agent.status": self.status, "agent.steps": len(self.steps),
                                  "agent.tool_calls": self.tool_calls,
                                  "gen_ai.usage.input_tokens": self.usage["prompt_tokens"],
                                  "gen_ai.usage.output_tokens": self.usage["completion_tokens"]})
        if self.status in ("error", "timeout"):
            self.span.set_status(Status(StatusCode.ERROR, (self.error or {}).get("code", self.status)))
        self.span.end()
        tel.log("agent.run", self.ctx, "INFO" if self.status in ("completed", "max_steps", "cancelled") else "ERROR",
                rid=self.rid, run_id=self.run_id, tenant=self.tenant, model=label, status=self.status,
                error=(self.error or {}).get("code"), steps=len(self.steps), tool_calls=self.tool_calls,
                prompt_tokens=self.usage["prompt_tokens"], completion_tokens=self.usage["completion_tokens"],
                e2e_ms=round(e2e * 1000, 1), pod=tel.POD)
