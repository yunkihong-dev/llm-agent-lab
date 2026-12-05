"""platform-tools — MCP 서버. 에이전트가 부를 수 있는 "툴"을 제공한다.

MCP(Model Context Protocol)는 툴을 제공하는 쪽과 쓰는 쪽 사이의 표준이다.
  tools/list : "어떤 툴이 있고 인자는 무엇인가"(JSON 스키마) → 에이전트가 이것을 모델에게 그대로 보여 준다
  tools/call : "이 인자로 실행해 줘" → 결과 텍스트
툴 서버는 모델을 모른다. 에이전트는 툴의 구현을 모른다. 그래서 툴만 따로 배포·교체할 수 있다.

여기 있는 툴:
  calculator, current_time            : 모델이 못하는 것(정확한 계산, 지금 시각)
  latency, request_stats, engine_load : 5단계의 메트릭(Prometheus)을 읽는다 → "지금 왜 느려?"에 에이전트가 답할 수 있다
"""
import ast
import datetime
import operator
import os
import zoneinfo

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

PROM_URL = os.getenv("PROM_URL", "http://127.0.0.1:9090")
mcp = MCPServer("platform", instructions="LLM 서빙 플랫폼의 상태를 조회하고 간단한 계산을 한다.")

# ------------------------------------------------------------------ 계산기
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
       ast.USub: operator.neg, ast.UAdd: operator.pos}


def _eval(node):
    # eval()을 쓰지 않는다: 모델이 만든 문자열은 믿을 수 없는 입력이다. 숫자와 사칙연산만 허용한다.
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("지수가 너무 큽니다")
        return OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
        return OPS[type(node.op)](_eval(node.operand))
    raise ValueError("숫자와 + - * / // % ** ( ) 만 쓸 수 있습니다")


@mcp.tool()
def calculator(expression: str) -> str:
    """수식을 정확히 계산한다. 숫자와 + - * / ** ( ) 만 쓴다. 예: expression="1234*5678" 또는 "(3+4)/2"."""
    # ToolError의 메시지는 모델에게 그대로 돌아간다 → 모델이 읽고 인자를 고쳐 다시 부를 수 있게 쓴다.
    # (그 밖의 예외는 "실행 실패"로만 전달되고 내부 내용은 감춰진다.)
    if len(expression) > 200:
        raise ToolError("수식이 너무 깁니다(200자 이하)")
    try:
        return str(_eval(ast.parse(expression.replace("×", "*").replace("÷", "/").replace(",", ""), mode="eval").body))
    except ZeroDivisionError:
        raise ToolError("0으로 나눌 수 없습니다")
    except (ValueError, SyntaxError) as e:
        raise ToolError(f"계산할 수 없는 수식입니다: {e}. 숫자와 연산자만 넣으세요. 예: 1234*5678")


@mcp.tool()
def current_time(timezone: str = "Asia/Seoul") -> str:
    """지금 날짜와 시각을 알려 준다. timezone은 IANA 이름(예: Asia/Seoul, UTC)."""
    try:
        return datetime.datetime.now(zoneinfo.ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M:%S %Z (%A)")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise ToolError(f"모르는 timezone: {timezone!r}. 예: Asia/Seoul, UTC")


# ------------------------------------------------------------------ 플랫폼 상태 (Prometheus)
# 모델에게 PromQL을 쓰게 하지 않는다. 작은 모델은 쿼리를 틀리고, 아무 쿼리나 허용하면 위험하다.
# 대신 "질문 단위"의 좁은 툴을 준다: 인자는 단순하게, 결과는 모델이 읽기 쉬운 문장으로.
async def _prom(query: str) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{PROM_URL}/api/v1/query", params={"query": query})
            r.raise_for_status()
            return r.json()["data"]["result"]
    except httpx.HTTPError:
        raise ToolError("메트릭 저장소(Prometheus)에 닿을 수 없습니다. 관측 스택이 꺼져 있을 수 있습니다.")


def _num(v: str) -> float | None:
    f = float(v)
    return None if f != f else f   # NaN = 그 구간에 데이터 없음


@mcp.tool()
async def latency(metric: str = "ttft", window_minutes: int = 5) -> str:
    """최근 지연 시간의 분위수(p50/p95/p99)를 모델별로 알려 준다.
    metric: "ttft"(첫 토큰까지), "tpot"(토큰 1개당), "e2e"(응답 전체) 중 하나. window_minutes: 최근 몇 분(1~60)."""
    if metric not in ("ttft", "tpot", "e2e"):
        raise ToolError('metric은 "ttft", "tpot", "e2e" 중 하나여야 합니다')
    w = max(1, min(int(window_minutes), 60))
    out = {}
    for q in (0.5, 0.95, 0.99):
        for r in await _prom(f"histogram_quantile({q}, sum by (le, model) (rate(llm_api_{metric}_seconds_bucket[{w}m])))"):
            if (v := _num(r["value"][1])) is not None:
                out.setdefault(r["metric"].get("model", "?"), {})[f"p{int(q * 100)}"] = f"{v * 1000:.0f}ms"
    if not out:
        return f"최근 {w}분 동안 완료된 요청이 없습니다."
    return f"최근 {w}분 {metric.upper()}: " + "; ".join(
        f"{m}: " + ", ".join(f"{k}={v}" for k, v in qs.items()) for m, qs in out.items())


@mcp.tool()
async def request_stats(window_minutes: int = 5) -> str:
    """최근 요청 수를 테넌트·결과별로 알려 준다(성공, 429 한도 초과 등과 그 사유). window_minutes: 최근 몇 분(1~60)."""
    w = max(1, min(int(window_minutes), 60))
    rows = []
    for r in await _prom(f"sum by (tenant, status, reason) (increase(llm_api_requests_total[{w}m]))"):
        n = round(float(r["value"][1]))
        if n > 0:
            m = r["metric"]
            rows.append((n, f"{m.get('tenant')}: {m.get('status')} {m.get('reason')} {n}건"))
    gw = await _prom(f"sum(increase(envoy_http_local_rate_limit_rate_limited_total[{w}m]))")
    gw_n = round(float(gw[0]["value"][1])) if gw else 0
    if not rows and not gw_n:
        return f"최근 {w}분 동안 요청이 없습니다."
    text = f"최근 {w}분 요청: " + "; ".join(t for _, t in sorted(rows, reverse=True)[:12])
    return text + (f". 게이트웨이의 전체 요청률 제한에 걸린 요청 {gw_n}건(API에 닿기 전 거절)." if gw_n else ".")


@mcp.tool()
async def engine_load() -> str:
    """추론 엔진의 현재 부하를 알려 준다: 동시에 생성 중인 요청 수, 자리를 기다리는 요청 수(큐), 최근 5분 큐 대기 시간 p95.
    TTFT가 느릴 때 원인이 엔진 포화인지 확인하는 데 쓴다."""
    async def one(q):
        r = await _prom(q)
        return _num(r[0]["value"][1]) if r else None
    run, wait = await one("sum(vllm:num_requests_running)"), await one("sum(vllm:num_requests_waiting)")
    peak_wait = await one("max_over_time(sum(vllm:num_requests_waiting)[5m:5s])")
    peak_run = await one("max_over_time(sum(vllm:num_requests_running)[5m:5s])")
    qp95 = await one("histogram_quantile(0.95, sum by (le) (rate(vllm:request_queue_time_seconds_bucket[5m])))")
    if run is None:
        return "엔진 메트릭이 없습니다(엔진이 vllm:* 메트릭을 내지 않거나 수집되지 않음)."
    return (f"지금 생성 중 {run:.0f}건, 대기 {wait or 0:.0f}건. 최근 5분 최대 동시 생성 {peak_run or 0:.0f}건, 최대 대기 {peak_wait or 0:.0f}건, "
            f"큐 대기 시간 p95 {'데이터 없음' if qp95 is None else f'{qp95 * 1000:.0f}ms'}. "
            "(대기가 0보다 크면 엔진의 동시 처리 한도에 닿아 요청이 줄을 선 것이다.)")


# stateless: 세션 상태를 서버에 두지 않는다 → 툴 서버를 여러 대로 늘려도 아무 파드나 받을 수 있다
# 내부 서비스(게이트웨이 뒤, 클러스터 안에서만 호출)라 Host 헤더 검사는 끈다. 접근 통제는 8단계의 NetworkPolicy로.
app = mcp.streamable_http_app(stateless_http=True, json_response=True,
                              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
