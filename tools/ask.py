"""SSE 스트림을 받아 글자만 이어서 출력한다 (make ask 용). 표준 라이브러리만 사용."""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if line.startswith("data: {"):
        d = json.loads(line[6:])
        for c in d.get("choices", []):
            print(c["delta"].get("content") or "", end="", flush=True)
    elif line.startswith("{"):          # 스트림이 아닌 에러 응답(401/403/429)
        print(line)
print()
