"""글로 새어 나온 툴 콜 구제.

툴 콜은 원래 응답의 tool_calls 필드로 온다. 그런데 작은 모델이나 엔진의 파서가 놓치면
같은 내용이 content(글)로 나온다:

  {"name": "platform__calculator", "parameters": {"expression": "1+1"}}       ← llama3.1
  <tool_call>{"name": "...", "arguments": {...}}</tool_call>                   ← hermes/qwen 계열
  ```json\n{"name": ...}\n```  ·  <|python_tag|>{...}  ·  [{...}, {...}]  ·  {...}; {...}

그대로 두면 루프는 "tool_calls가 없으니 이게 최종 답"이라고 보고 JSON을 사용자에게 답으로 내놓는다.
여기서는 글 **전체**가 툴 콜 모양일 때만 툴 콜로 바꾼다. 문장 속에 JSON이 섞인 글은 건드리지 않는다
(답의 일부일 수 있다). 툴 이름이 실제로 있는지는 여기서 따지지 않는다: 없는 이름이면 실행 단계에서
"그런 툴은 없다, 쓸 수 있는 툴은 …"이 모델에게 돌아가고, 그게 JSON을 답으로 내보내는 것보다 낫다.
"""
import json
import re

_WRAPPERS = (
    re.compile(r"^```(?:json|tool_call|tool_code)?\s*(.*?)\s*```$", re.S),
    re.compile(r"^<tool_call>\s*(.*?)\s*(?:</tool_call>)?$", re.S),
    re.compile(r"^<\|python_tag\|>\s*(.*?)\s*(?:<\|eom_id\|>|<\|eot_id\|>)?$", re.S),
)
_ARG_KEYS = ("arguments", "parameters", "args")
MAX_CHARS = 4000     # 이보다 긴 글은 답으로 본다(파싱 비용도 막는다)


def _objects(s: str):
    """JSON 값이 연달아 있는 글 → 값들. 사이에는 공백·쉼표·세미콜론·태그만 허용. 그 밖의 글자가 있으면 None."""
    dec, out, i = json.JSONDecoder(), [], 0
    while i < len(s):
        m = re.match(r"(?:\s|[;,]|</?tool_call>)+", s[i:])
        if m:
            i += m.end()
            continue
        try:
            val, end = dec.raw_decode(s, i)
        except ValueError:
            return None
        out.append(val)
        i = end
    return out


def _as_call(obj):
    """{"name": str, "arguments"|"parameters": dict}  또는  {"type":"function","function":{...}}  → (이름, 인자 dict)"""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("function"), dict):
        obj = obj["function"]
    name = obj.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    key = next((k for k in _ARG_KEYS if k in obj), None)
    if key is None or set(obj) - {"name", key, "type", "id"}:
        return None                                   # 다른 키가 더 있으면 툴 콜이 아니라 그냥 데이터다
    args = obj[key]
    if isinstance(args, str):                         # 인자를 JSON 문자열로 한 번 더 감싼 경우
        try:
            args = json.loads(args or "{}")
        except ValueError:
            return None
    if args is None:
        args = {}
    return (name.strip(), args) if isinstance(args, dict) else None


def rescue_tool_calls(text: str) -> list[dict]:
    """글 전체가 툴 콜이면 [{"id", "name", "arguments"(JSON 문자열)}], 아니면 []."""
    s = (text or "").strip()
    if not s or len(s) > MAX_CHARS or '"name"' not in s:
        return []
    for pat in _WRAPPERS:
        if m := pat.match(s):
            s = m.group(1).strip()
    vals = _objects(s)
    if not vals:
        return []
    if len(vals) == 1 and isinstance(vals[0], list):  # [{...}, {...}]
        vals = vals[0]
    calls = [_as_call(v) for v in vals]
    if not calls or any(c is None for c in calls):
        return []
    return [{"id": f"rescued_{i}", "name": n, "arguments": json.dumps(a, ensure_ascii=False)}
            for i, (n, a) in enumerate(calls)]
