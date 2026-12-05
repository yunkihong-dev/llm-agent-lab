"""툴 레지스트리 — MCP 서버들의 툴을 모아서 (1) 모델에게 보여 줄 형식으로 바꾸고 (2) 실행한다.

  MCP tools/list 의 툴 {name, description, inputSchema}
      → OpenAI 형식 {"type":"function","function":{"name":"서버__툴","description":...,"parameters":스키마}}
  모델이 낸 tool_call {"name":"서버__툴","arguments":"{...}"}
      → 해당 MCP 서버에 tools/call
"""
import asyncio
import fnmatch
import time

from mcp import Client

SEP = "__"


def _strip_titles(schema):
    # pydantic이 붙이는 "title"은 모델에게 쓸모가 없다. 툴 정의는 매 스텝 프롬프트에 들어가므로 줄인다.
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title" or not isinstance(v, str)}
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


def allowed(name: str, patterns: list[str]) -> bool:
    """테넌트 정책의 패턴("*", "platform__*", 정확한 이름)에 맞는가."""
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


class ToolRegistry:
    def __init__(self, servers: dict, ttl: float = 30.0):
        self.servers = servers          # 이름 → URL (테스트에서는 MCPServer 객체를 그대로 넣어 같은 프로세스에서 연결)
        self.ttl, self._at, self._specs = ttl, 0.0, {}
        self._lock = asyncio.Lock()

    async def specs(self) -> dict[str, dict]:
        """모든 서버의 툴 목록(OpenAI 형식). 잠깐 캐시한다 — 실행마다 tools/list를 부르지 않게.
        서버 하나가 죽어 있어도 나머지 툴로 계속 동작한다."""
        async with self._lock:
            if self._specs and time.monotonic() - self._at < self.ttl:
                return self._specs
            specs, errors = {}, {}
            for server, target in self.servers.items():
                try:
                    async with asyncio.timeout(5):
                        async with Client(target) as c:
                            for t in (await c.list_tools()).tools:
                                specs[f"{server}{SEP}{t.name}"] = {"type": "function", "function": {
                                    "name": f"{server}{SEP}{t.name}", "description": (t.description or "").strip(),
                                    "parameters": _strip_titles(t.input_schema)}}
                except Exception as e:  # noqa: BLE001 — 툴 서버 장애는 에이전트 장애가 아니다
                    errors[server] = repr(e)
            self.errors = errors
            if specs or not self._specs:
                self._specs, self._at = specs, time.monotonic()
            return self._specs

    async def call(self, name: str, args: dict, timeout: float) -> tuple[str, str]:
        """툴 실행. (결과 종류, 모델에게 돌려줄 텍스트)를 돌려준다. 예외를 던지지 않는다:
        툴 실패는 모델이 읽고 다음 행동을 정할 '관찰'이지, 실행 전체를 죽일 이유가 아니다."""
        server, _, tool = name.partition(SEP)
        try:
            async with asyncio.timeout(timeout):
                async with Client(self.servers[server]) as c:
                    r = await c.call_tool(tool, args)
        except TimeoutError:
            return "timeout", f"툴이 {timeout:.0f}초 안에 끝나지 않았습니다."
        except Exception as e:  # noqa: BLE001
            return "error", f"툴 서버 오류: {type(e).__name__}"
        text = "\n".join(getattr(part, "text", "") for part in r.content).strip()
        return ("error" if r.is_error else "ok"), text or "(빈 결과)"
