"""6단계 테스트: 에이전트 루프. 네트워크 없이 한 프로세스에서
agent → (진짜) API → mock 엔진, agent → (진짜) MCP 툴 서버를 전부 연결한다."""
import asyncio
import importlib
import importlib.util
import json
import os
import pathlib
import sys
import types

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from mcp.server.mcpserver import MCPServer
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY

os.environ.update(AGENT_NO_AUTOAPP="1", API_NO_AUTOAPP="1", DECODE_MS="1", PREFILL_MS_PER_TOKEN="0")
from app import telemetry as tel  # noqa: E402
from app.main import create_app, load_config  # noqa: E402
from app.rescue import rescue_tool_calls  # noqa: E402
from app.tools import ToolRegistry, allowed  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# API 컴포넌트도 패키지 이름이 app이라, 다른 이름(llm_api)으로 불러온다
pkg = types.ModuleType("llm_api")
pkg.__path__ = [str(ROOT / "components/api/app")]
sys.modules["llm_api"] = pkg
api_main = importlib.import_module("llm_api.main")
mock_engine = load("mock_engine", ROOT / "components/engine/mock/server.py")
platform_tools = load("platform_tools", ROOT / "components/tools/platform/server.py")

spans = InMemorySpanExporter()
for p in (tel.provider, importlib.import_module("llm_api.telemetry").provider, mock_engine.provider):
    p.add_span_processor(SimpleSpanProcessor(spans))

A, B = {"authorization": "Bearer sk-dev-team-a"}, {"authorization": "Bearer sk-dev-team-b"}
CALC, TIME = "platform__calculator", "platform__current_time"

# 테스트용 툴 서버: 느린 툴
lab = MCPServer("lab")


@lab.tool()
async def slow(seconds: float = 1) -> str:
    """seconds초 뒤에 끝난다."""
    await asyncio.sleep(seconds)
    return "done"


def make_agent(api_client, **limits):
    cfg = load_config()
    cfg["limits"] |= limits
    cfg["tools"] = ["*"]      # 기본 실행에 보여 줄 툴: 테스트에서는 lab 서버의 툴도 쓴다
    registry = ToolRegistry({"platform": platform_tools.mcp, "lab": lab})
    app = create_app(cfg, api_client, registry)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://agent")


@pytest.fixture
async def agent():
    engine = httpx.AsyncClient(transport=httpx.ASGITransport(mock_engine.app), base_url="http://engine")
    api = api_main.create_app(api_main.load_config(), engine)
    api_client = httpx.AsyncClient(transport=httpx.ASGITransport(api), base_url="http://api")
    async with make_agent(api_client) as c:
        c.api_client = api_client
        yield c


def run(input_, **kw):
    return {"model": "mock-7b", "input": input_, "max_tokens": 8} | kw


async def stream_events(client, headers, body):
    events = []
    async with client.stream("POST", "/v1/agent/runs", headers=headers, json=body | {"stream": True}) as r:
        assert r.status_code == 200, await r.aread()
        async for line in r.aiter_lines():
            if line.startswith("data: {"):
                events.append(json.loads(line[6:]))
    return events


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


# ------------------------------------------------------------------ 기본 흐름
async def test_tool_then_answer(agent):
    """모델이 계산기를 부르고(1스텝), 결과를 받아 답한다(2스텝)."""
    ev = await stream_events(agent, A, run("1234*5678", tools=[CALC]))
    kinds = [e["type"] for e in ev]
    assert kinds[0] == "run.started" and kinds[-1] == "run.finished"
    assert kinds.index("tool.started") < kinds.index("tool.finished") < kinds.index("message.delta")
    tool = next(e for e in ev if e["type"] == "tool.finished")
    assert (tool["name"], tool["result"], tool["output"]) == (CALC, "ok", "7006652")
    assert tool["arguments"] == {"expression": "1234*5678"}     # 스트림으로 잘려 온 인자 조각을 이어 붙인 결과
    done = ev[-1]
    assert (done["status"], done["steps"], done["tool_calls"]) == ("completed", 2, 1)
    assert done["answer"] == "".join(e["text"] for e in ev if e["type"] == "message.delta")
    # 2스텝의 프롬프트에는 1스텝의 대화(툴 호출 + 결과)가 다시 들어간다 → 스텝이 갈수록 프롬프트가 길어진다
    s1, s2 = done["step_details"]
    assert s2["prompt_tokens"] > s1["prompt_tokens"]
    assert done["usage"]["prompt_tokens"] == s1["prompt_tokens"] + s2["prompt_tokens"]


async def test_non_stream_returns_summary_json(agent):
    r = await agent.post("/v1/agent/runs", headers=A, json=run("2+3", tools=[CALC]))
    d = r.json()
    assert r.status_code == 200 and d["status"] == "completed" and d["answer"]
    assert d["step_details"][0]["tool_calls"][0]["name"] == CALC
    assert len(r.headers["x-trace-id"]) == 32 == len(d["trace_id"])


async def test_no_tool_needed_is_one_step(agent):
    d = (await agent.post("/v1/agent/runs", headers=A, json=run("안녕", tools=[CALC], params={"mock_tool_steps": 0}))).json()
    assert (d["status"], d["steps"], d["tool_calls"]) == ("completed", 1, 0)


async def test_parallel_tool_calls_in_one_step(agent):
    d = (await agent.post("/v1/agent/runs", headers=A,
                          json=run("1+1", tools=[CALC, TIME], params={"mock_parallel": 2}))).json()
    assert d["steps"] == 2
    assert [t["name"] for t in d["step_details"][0]["tool_calls"]] == [CALC, TIME]


async def test_serial_tools_runs_one_call_per_step_and_defers_the_rest(agent):
    """한 스텝에 툴 2개를 불러도 첫 번째만 실행한다. 두 번째는 '결과를 보고 다시 불러라'가 툴 결과로 돌아간다."""
    d = (await agent.post("/v1/agent/runs", headers=A,
                          json=run("1+1", tools=[CALC, TIME], serial_tools=True, params={"mock_parallel": 2}))).json()
    first = d["step_details"][0]["tool_calls"]
    assert [(t["name"], t["result"]) for t in first] == [(CALC, "ok"), (TIME, "deferred")]
    assert d["tool_calls"] == 1 and d["status"] == "completed"      # 미뤄진 호출은 실행 횟수에 들지 않는다
    assert metric("llm_agent_tool_calls_total", tool=TIME, result="deferred") >= 1


async def test_profile_picks_tools_limits_and_prompt_defined_by_the_platform(agent):
    """profile=coding: 플랫폼이 정해 둔 툴 범위·한도로 돈다. 요청은 이름으로 고를 뿐이고, 없는 이름은 거절된다."""
    ev = await stream_events(agent, A, run("안녕", profile="coding", params={"mock_tool_steps": 0}))
    assert ev[0]["tools"] == [] and ev[0]["max_steps"] == 40       # 이 테스트의 레지스트리에는 code 서버가 없다 → 보이는 툴 0개
    r = await agent.post("/v1/agent/runs", headers=A, json=run("안녕", profile="root"))
    assert r.status_code == 400 and r.json()["error"]["code"] == "unknown_profile"


# ------------------------------------------------------------------ 멈추는 조건
async def test_max_steps_forces_a_final_answer(agent):
    """모델이 툴만 계속 부르면: 스텝 상한에서 툴을 빼고 답하게 한다. 같은 호출의 반복은 실행하지 않는다."""
    before = metric("llm_agent_tool_calls_total", tool=CALC, result="duplicate")
    d = (await agent.post("/v1/agent/runs", headers=A,
                          json=run("7*6", tools=[CALC], max_steps=4, params={"mock_tool_steps": 99}))).json()
    assert (d["status"], d["steps"]) == ("max_steps", 4)
    assert d["answer"]                                   # 그래도 답은 준다
    assert d["step_details"][-1]["tool_calls"] == []     # 마지막 스텝은 툴 없이
    assert [s["tool_calls"][0]["result"] for s in d["step_details"][:3]] == ["ok", "duplicate", "duplicate"]
    assert metric("llm_agent_tool_calls_total", tool=CALC, result="duplicate") == before + 2


async def test_request_cannot_raise_max_steps_above_platform_limit(agent):
    ev = await stream_events(agent, A, run("1+1", tools=[CALC], max_steps=1000))
    assert ev[0]["max_steps"] == 6


async def test_slow_tool_times_out_and_model_is_told(agent):
    async with make_agent(agent.api_client, tool_timeout_s=0.2) as c:
        d = (await c.post("/v1/agent/runs", headers=A, json=run("기다려", tools=["lab__slow"]))).json()
    call = d["step_details"][0]["tool_calls"][0]
    assert call["result"] == "timeout" and call["ms"] < 1000
    assert d["status"] == "completed"       # 툴 실패는 실행 실패가 아니다: 모델이 결과("시간 초과")를 읽고 답한다


async def test_run_timeout(agent):
    async with make_agent(agent.api_client, run_timeout_s=0.3, tool_timeout_s=5) as c:
        r = await c.post("/v1/agent/runs", headers=A,
                         json=run("기다려", tools=["lab__slow"], params={"mock_tool_steps": 99}))
    assert r.json()["status"] == "timeout" and r.json()["error"]["code"] == "run_timeout"


# ------------------------------------------------------------------ 권한·한도는 사용자의 것
async def test_auth_errors_come_from_the_api(agent):
    assert (await agent.post("/v1/agent/runs", json=run("hi"))).status_code == 401
    r = await agent.post("/v1/agent/runs", headers=A, json=run("hi", model="mock-70b"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "model_not_allowed"


async def test_tenant_sees_only_its_tools(agent):
    names = lambda r: [t["name"] for t in r.json()["data"]]  # noqa: E731
    assert "platform__latency" in names(await agent.get("/v1/agent/tools", headers=A))
    assert names(await agent.get("/v1/agent/tools", headers=B)) == [CALC, TIME]
    ev = await stream_events(agent, B, run("1+1", tools=[CALC, "platform__latency"]))
    assert ev[0]["tools"] == [CALC]         # 요청이 툴을 좁힐 수는 있어도, 정책 밖의 툴을 넣을 수는 없다
    assert allowed("platform__x", ["platform__*"]) and not allowed("other__x", ["platform__*"])


async def test_each_step_spends_the_users_rate_limit(agent):
    """team-b는 분당 5회. 에이전트 실행 1회 = 모델 호출 여러 번 → 6번째 호출에서 한도에 걸린다."""
    r = await agent.post("/v1/agent/runs", headers=B,
                         json=run("3*3", tools=[CALC], params={"mock_tool_steps": 99}))
    d = r.json()
    assert r.status_code == 429 and d["status"] == "error"
    assert d["error"]["code"] == "rate_limit_requests" and d["steps"] == 5


# ------------------------------------------------------------------ 모델이 이상하게 굴 때 (각본대로 답하는 가짜 API)
def scripted_api(turns):
    """turns: 스텝마다 모델이 낼 tool_calls 목록(없으면 글로 답)."""
    app, state = FastAPI(), {"n": 0}

    @app.get("/v1/me")
    async def me():
        return {"tenant": "team-b", "models": ["mock-7b"], "tools": [CALC]}

    @app.post("/v1/chat/completions")
    async def chat(req: Request):
        calls = turns[state["n"]] if state["n"] < len(turns) else None
        state["n"] += 1
        if calls == 429:
            return JSONResponse({"error": {"message": "slow down", "code": "rate_limit_requests"}}, status_code=429)

        async def sse():
            if isinstance(calls, str):      # 글로 답한다(조각내어 스트리밍)
                deltas = [{"content": calls[i:i + 7]} for i in range(0, len(calls), 7)]
            elif not calls:
                deltas = [{"content": "끝"}]
            else:
                deltas = [{"tool_calls": [{"index": i, "id": f"c{i}", "function": {"name": n, "arguments": a}}
                                          for i, (n, a) in enumerate(calls)]}]
            for delta in deltas:
                yield f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': None}]})}\n\n"
            yield f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 2}})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(sse(), media_type="text/event-stream")

    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fake")


async def test_model_cannot_call_tools_outside_policy_or_with_bad_arguments():
    turns = [[("platform__latency", "{}"),          # 정책에 없는 툴
              ("platform__nope", "{}"),             # 없는 툴
              (CALC, '{"expression": "1+'),         # 깨진 JSON
              (CALC, '{"expression": "1/0"}')]]     # 툴이 거절하는 인자
    async with make_agent(scripted_api(turns)) as c:
        d = (await c.post("/v1/agent/runs", headers=A, json=run("x"))).json()
    assert [t["result"] for t in d["step_details"][0]["tool_calls"]] == ["denied", "unknown", "bad_args", "error"]
    assert d["status"] == "completed" and d["answer"] == "끝"


async def test_api_error_mid_run_ends_the_run_with_that_error():
    async with make_agent(scripted_api([[(CALC, '{"expression": "1+1"}')], 429])) as c:
        r = await c.post("/v1/agent/runs", headers=A, json=run("x"))
    assert r.status_code == 429 and r.json()["steps"] == 1 and r.json()["tool_calls"] == 1


# ------------------------------------------------------------------ 글로 새어 나온 툴 콜
LEAKS = [
    '{"name": "platform__calculator", "parameters": {"expression": "6*7"}}',                  # llama3.1
    '<tool_call>\n{"name": "platform__calculator", "arguments": {"expression": "6*7"}}\n</tool_call>',
    '```json\n{"name": "platform__calculator", "arguments": {"expression": "6*7"}}\n```',
    '<|python_tag|>{"name": "platform__calculator", "parameters": {"expression": "6*7"}}',
    '{"type": "function", "function": {"name": "platform__calculator", "arguments": "{\\"expression\\": \\"6*7\\"}"}}',
]


@pytest.mark.parametrize("text", LEAKS)
def test_rescue_recognizes_leaked_formats(text):
    assert [(c["name"], json.loads(c["arguments"])) for c in rescue_tool_calls(text)] == [(CALC, {"expression": "6*7"})]


def test_rescue_handles_several_calls_and_leaves_ordinary_text_alone():
    two = '{"name": "a__x", "parameters": {}}; {"name": "a__y", "parameters": {"n": 1}}'
    assert [c["name"] for c in rescue_tool_calls(two)] == ["a__x", "a__y"]
    arr = '[{"name": "a__x", "arguments": {}}, {"name": "a__y", "arguments": {}}]'
    assert [c["name"] for c in rescue_tool_calls(arr)] == ["a__x", "a__y"]
    for text in ["답은 42입니다.", "",
                 '계산기를 부르겠습니다: {"name": "platform__calculator", "parameters": {"expression": "6*7"}}',   # 문장 + JSON
                 '{"name": "홍길동", "age": 30}',                              # 그냥 데이터
                 '{"name": "홍길동", "parameters": {}, "comment": "x"}',       # 키가 더 있다
                 '{"name": "platform__calculator", "parameters": [1, 2]}',     # 인자가 객체가 아니다
                 '{"name": "platform__calculator", "parameters": {"expression": "6*']:   # 잘린 JSON
        assert rescue_tool_calls(text) == [], text


async def test_tool_call_leaked_as_text_is_executed_not_returned_as_the_answer():
    """모델이 1스텝에서 툴 콜을 글로 냈다 → 답으로 끝내지 않고 툴을 실행한 뒤 2스텝에서 답을 받는다."""
    before = metric("llm_agent_rescued_tool_calls_total", model="mock-7b")
    async with make_agent(scripted_api([LEAKS[0]])) as c:
        ev = await stream_events(c, A, run("6*7"))
    kinds = [e["type"] for e in ev]
    assert kinds.index("message.delta") < kinds.index("message.retracted") < kinds.index("tool.started")
    tool = next(e for e in ev if e["type"] == "tool.finished")
    assert (tool["name"], tool["result"], tool["output"]) == (CALC, "ok", "42")
    done = ev[-1]
    assert (done["status"], done["steps"], done["tool_calls"], done["answer"]) == ("completed", 2, 1, "끝")
    assert done["step_details"][0]["rescued"] == 1
    assert metric("llm_agent_rescued_tool_calls_total", model="mock-7b") == before + 1


async def test_leaked_call_to_a_missing_tool_tells_the_model_what_exists():
    """llama3.1에서 본 실패: 툴 결과를 받은 뒤 없는 툴 이름을 글로 쓴다 → 'unknown'과 쓸 수 있는 툴 목록이 모델에게 돌아간다."""
    turns = [[(CALC, '{"expression": "1+1"}')], '{"name": "get_answer", "parameters": {"x": 1}}']
    async with make_agent(scripted_api(turns)) as c:
        d = (await c.post("/v1/agent/runs", headers=A, json=run("x"))).json()
    assert [t["result"] for s in d["step_details"] for t in s["tool_calls"]] == ["ok", "unknown"]
    assert (d["status"], d["steps"], d["answer"]) == ("completed", 3, "끝")


async def test_json_in_the_forced_final_step_is_kept_as_the_answer():
    """마지막 스텝(툴 없이 답하라고 한 스텝)에서는 구제하지 않는다: 실행할 스텝이 남지 않았다."""
    turns = [[(CALC, '{"expression": "1+1"}')], LEAKS[0]]
    async with make_agent(scripted_api(turns)) as c:
        d = (await c.post("/v1/agent/runs", headers=A, json=run("x", max_steps=2))).json()
    assert (d["status"], d["steps"], d["tool_calls"], d["answer"]) == ("max_steps", 2, 1, LEAKS[0])


# ------------------------------------------------------------------ 관측
async def test_one_trace_covers_agent_api_engine_and_tools(agent):
    spans.clear()
    d = (await agent.post("/v1/agent/runs", headers=A, json=run("9*9", tools=[CALC]))).json()
    got = [s for s in spans.get_finished_spans() if f"{s.context.trace_id:032x}" == d["trace_id"]]
    names = [s.name for s in got]
    assert names.count("llm") == 2 and names.count("POST /v1/chat/completions") == 2 and names.count("decode") == 2
    assert {"POST /v1/agent/runs", "step 1", "step 2", f"tool {CALC}"} <= set(names)
    by = {s.name: s for s in got}
    assert by[f"tool {CALC}"].parent.span_id == by["step 1"].context.span_id
    assert by["POST /v1/agent/runs"].attributes["agent.steps"] == 2
    assert metric("llm_agent_runs_total", tenant="team-a", model="mock-7b", status="completed") >= 1
