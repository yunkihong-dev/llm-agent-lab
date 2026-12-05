"""Docker·make 없이 한 번에 띄우기 — 윈도우처럼 `make up`(bash + Docker의 Envoy)을 못 쓰는 곳에서 쓴다.

  python tools/dev.py            mock 엔진 + 툴 서버 + API + 에이전트 + 입구(:8088)를 띄운다. Ctrl+C로 전부 끈다
  python tools/dev.py agent "1234 곱하기 5678은?" [--model qwen2.5:7b] [--steps 3]     에이전트 실행 1회(make agent와 같다)
  python tools/dev.py code ["할 일"] [--model gemma4-12b-64k]     코딩 에이전트 대화창(coder.cmd와 같다). 플랫폼이 꺼져 있으면 띄우고, 끝나면 끈다
                                 에이전트는 이 패키지 밖의 전용 폴더(../coder-workspace)에서 일한다. --dir 폴더 / --here(지금 폴더)

  http://localhost:8088/  ──▶  이 파일의 작은 프록시  ──┬─ /v1/agent/*  ▶ agent :8003
                                                        ├─ /v1/*, /health ▶ api :8000 ──▶ mock :8001 / Ollama :11434
                                                        └─ /             ▶ components/ui/index.html

게이트웨이(Envoy)의 대역이 아니다: TLS·요청률 제한·본문 제한·접근 로그·재시도가 없다(3단계의 내용은 `make up`으로 본다).
여기서 볼 수 있는 것은 API·에이전트·툴·엔진의 동작이다. 로그는 .run/*.log
"""
import argparse
import secrets
import threading
import hashlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUN = ROOT / ".run"
UV = [shutil.which("uv")] if shutil.which("uv") else [sys.executable, "-m", "uv"]
PY = ["run", "--python", "3.12"]          # 이미지(python:3.12)와 같은 버전으로 맞춘다
API, AGENT = "http://127.0.0.1:8000", "http://127.0.0.1:8003"
PORT = int(os.getenv("DEV_PORT", "8088"))   # 8080은 다른 프로그램이 쓰는 일이 흔하다

SERVICES = [  # (이름, 폴더, uvicorn 대상, 포트, 준비 확인 경로)
    ("engine", "components/engine/mock", "server:app", 8001, "/health"),
    ("tools", "components/tools/platform", "server:app", 8002, None),
    ("api", "components/api", "app.main:app", 8000, "/livez"),
    ("agent", "components/agent", "app.main:app", 8003, "/livez"),
]


def wait(url: str, name: str, proc: subprocess.Popen, seconds: int = 180):
    for _ in range(seconds * 2):
        if proc.poll() is not None:
            sys.exit(f"{name}가 시작하다 죽었습니다. 로그: {RUN / (name + '.log')}")
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except Exception:  # noqa: BLE001 — 아직 안 떴다
            time.sleep(0.5)
    sys.exit(f"{name}가 {seconds}초 안에 뜨지 않았습니다. 로그: {RUN / (name + '.log')}")


def busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def up():
    RUN.mkdir(exist_ok=True)
    if taken := [p for p in [s[3] for s in SERVICES] + [PORT] if busy(p)]:
        sys.exit(f"이미 쓰이고 있는 포트: {taken}. 전에 띄운 것이 남아 있으면 끄고, 입구 포트는 DEV_PORT=9000 처럼 바꿀 수 있습니다.")
    # PYTHONUTF8: 윈도우의 기본 인코딩(cp949)으로는 한글·기호가 든 로그를 파일에 쓰다가 죽는다
    env = os.environ | {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    procs = []
    try:
        for name, folder, target, port, ready in SERVICES:
            log = open(RUN / f"{name}.log", "w", encoding="utf-8")
            p = subprocess.Popen(UV + PY + ["uvicorn", target, "--port", str(port), "--log-level", "warning"],
                                 cwd=ROOT / folder, env=env, stdout=log, stderr=subprocess.STDOUT)
            procs.append(p)
            if ready:
                wait(f"http://127.0.0.1:{port}{ready}", name, p)
            else:   # 준비 확인 경로가 없는 서비스(MCP 서버): 포트가 열릴 때까지 기다린다. 뜨다가 죽으면 여기서 알린다
                for _ in range(360):
                    if p.poll() is not None:
                        sys.exit(f"{name}가 시작하다 죽었습니다. 로그: {RUN / (name + '.log')}")
                    if busy(port):
                        break
                    time.sleep(0.5)
            print(f"  {name:7s} :{port}", flush=True)
        log = open(RUN / "proxy.log", "w", encoding="utf-8")
        p = subprocess.Popen(UV + PY + ["--project", str(ROOT / "components/api"), "uvicorn", "dev:proxy", "--app-dir",
                                        str(ROOT / "tools"), "--port", str(PORT), "--log-level", "warning"],
                             cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        procs.append(p)
        wait(f"http://127.0.0.1:{PORT}/health", "proxy", p)
        print(f"UI: http://localhost:{PORT}/   (끄기: Ctrl+C)", flush=True)
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        print("프로세스 하나가 끝났습니다. 로그: .run/*.log")
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            if p.poll() is None and os.name == "nt":   # uv → python 자식까지 같이 끈다
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            elif p.poll() is None:
                p.terminate()
        print("stopped")


def agent(args, body=None):
    """실행 1회를 스트리밍으로 보여 주고, 최종 답을 돌려준다."""
    if body is None:
        body = {"model": args.model, "stream": True, "input": args.q,
                "max_tokens": args.max_tokens or (40 if args.model == "mock-7b" else 400)}
        if args.steps:
            body["max_steps"] = args.steps
        if args.tools:
            body["tools"] = args.tools.split(",")
    answer, agent.touched = "", []     # touched: 이번 실행에서 성공한 툴 호출의 대상(파일·명령). 대화 기록에 요약으로 남긴다
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/agent/runs", data=json.dumps(body).encode(),
                                 headers={"authorization": f"Bearer {args.key}", "content-type": "application/json"})
    cli = subprocess.Popen([sys.executable, "-u", str(ROOT / "tools/agent_cli.py")], stdin=subprocess.PIPE,
                           env=os.environ | {"PYTHONUTF8": "1"})
    done = threading.Event()
    watcher = threading.Thread(target=approval_watch, args=(done,), daemon=True) if APPROVAL["on"] else None
    if watcher:
        watcher.start()
    try:
        with urllib.request.urlopen(req) as r:
            for line in r:
                cli.stdin.write(line)
                cli.stdin.flush()
                if line.startswith(b'data: {"type": "run.finished"'):
                    answer = json.loads(line[6:]).get("answer") or ""
                elif line.startswith(b'data: {"type": "tool.finished"'):
                    e = json.loads(line[6:])
                    a = e["arguments"] if isinstance(e["arguments"], dict) else {}
                    if e["result"] == "ok" and (what := a.get("path") or a.get("command")):
                        agent.touched.append(f"{e['name'].split('__')[-1]} {what}")
    except urllib.error.HTTPError as e:
        cli.stdin.write(e.read() + b"\n")
    finally:
        done.set()
        if watcher:
            watcher.join(timeout=200)      # 질문이 떠 있으면 답을 받을 때까지 기다린다(다음 입력과 섞이지 않게)
    cli.stdin.close()
    cli.wait()
    return answer


def ensure_up():
    """플랫폼이 꺼져 있으면 뒤에서 띄운다. 여기서 띄운 프로세스를 돌려준다(이미 떠 있었으면 None)."""
    if busy(PORT):
        return None
    RUN.mkdir(exist_ok=True)
    print("플랫폼을 띄우는 중…(처음이면 1분쯤)", flush=True)
    log = open(RUN / "dev.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "tools/dev.py")], stdout=log, stderr=subprocess.STDOUT,
                            env=os.environ | {"PYTHONUTF8": "1"}, cwd=ROOT)
    wait(f"http://127.0.0.1:{PORT}/health", "dev", proc, seconds=300)
    return proc


CODE_PORT = 8004
MARK = RUN / "coder-workspace.txt"      # 지금 떠 있는 코딩용 툴 서버가 어느 폴더를 보고 있는가


def workspace_of(args) -> pathlib.Path:
    """에이전트가 파일을 만들고 고칠 폴더. 기본은 이 패키지 "밖"의 전용 폴더다:
    에이전트가 만든 산출물이 플랫폼의 코드(components/…)와 섞이지 않게 한다. 이 패키지를 고치게 하려면 --here."""
    if args.here:
        d = pathlib.Path.cwd()
    else:
        d = pathlib.Path(args.dir or os.getenv("CODER_WORKSPACE") or ROOT.parent / "coder-workspace")
    d = d.resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


# 승인: 에이전트가 허용 목록에 없는 명령을 실행하려 하면 툴 서버가 기다린다. 대화창은 실행 중에 1초마다 들여다보다가
# 대기가 있으면 사람에게 묻고 답을 돌려준다(components/tools/code/server.py의 /approvals).
APPROVAL = {"token": secrets.token_urlsafe(24), "on": False}


def _approvals(method="GET", body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{CODE_PORT}/approvals", method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"x-approval-token": APPROVAL["token"], "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def approval_watch(done: threading.Event):
    while not done.wait(1.0):
        try:
            pending = _approvals()["pending"]
        except Exception:  # noqa: BLE001
            continue
        for item in pending:
            words = item["command"].split()
            rule = " ".join(words[:2] if len(words) > 1 and not words[1].startswith("-") else words[:1])
            print(f"\n\033[33m  에이전트가 허용 목록에 없는 명령을 실행하려 합니다:\033[0m\n    {item['command']}")
            try:
                a = input(f"  실행할까요?  y = 이번만 / a = 앞으로 '{rule} …'은 항상 / n = 거절 > ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                a = "n"
            decision = "always" if a in ("a", "always", "항상") else "once" if a in ("y", "yes", "ㅛ", "네", "예") else "no"
            if decision == "always":
                allow(rule)
            try:
                if not _approvals("POST", {"id": item["id"], "decision": decision})["ok"]:
                    print("  (시간이 지나 반영되지 않았습니다)")
            except Exception:  # noqa: BLE001
                print("  (툴 서버에 전하지 못했습니다)")


def start_code_server(ws: pathlib.Path):
    """코딩용 툴 서버(MCP :8004)를 그 폴더를 보게 띄운다. 대화창이 띄우고 대화창이 끈다(플랫폼의 다른 부품과 달리 폴더에 묶여 있다).
    (프로세스, 실제 작업 폴더)를 돌려준다. 다른 대화창이 이미 띄워 두었으면 (None, 그 창의 폴더)."""
    RUN.mkdir(exist_ok=True)
    if busy(CODE_PORT):
        return None, pathlib.Path(MARK.read_text(encoding="utf-8").strip()) if MARK.exists() else None
    log = open(RUN / "code.log", "w", encoding="utf-8")
    proc = subprocess.Popen(UV + PY + ["uvicorn", "server:app", "--port", str(CODE_PORT), "--log-level", "warning"],
                            cwd=ROOT / "components/tools/code", stdout=log, stderr=subprocess.STDOUT,
                            env=os.environ | {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "WORKSPACE": str(ws),
                                              "APPROVAL_TOKEN": APPROVAL["token"]})
    APPROVAL["on"] = True
    for _ in range(360):
        if proc.poll() is not None:
            sys.exit(f"코딩용 툴 서버가 시작하다 죽었습니다. 로그: {RUN / 'code.log'}")
        if busy(CODE_PORT):
            break
        time.sleep(0.5)
    MARK.write_text(str(ws), encoding="utf-8")
    return proc, ws


def wait_for_code_tools(key: str, seconds: int = 45):
    """에이전트는 툴 목록을 30초쯤 기억한다 → 방금 띄운 툴 서버의 툴이 보일 때까지 기다린다."""
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/agent/tools", headers={"authorization": f"Bearer {key}"})
    for i in range(seconds):
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                if any(t["name"].startswith("code__") for t in json.load(r)["data"]):
                    return
        except Exception:  # noqa: BLE001
            pass
        if i == 3:
            print("툴을 연결하는 중…", flush=True)
        time.sleep(1)
    print("코딩용 툴이 아직 보이지 않습니다. 잠시 뒤 다시 시도하거나 .run/code.log를 확인하세요.")


def stop(proc):
    if proc and proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()


HELP = """  /help          이 도움말          /clear         대화 기록 지우기(새 주제로 넘어갈 때. 저장된 기록도 지운다)
  /model 이름    모델 바꾸기        /exit          끝내기 (Ctrl+C, 빈 줄도 같다)
  /allow         에이전트가 터미널에서 실행해도 되는 명령 보기
  /allow 명령    허용 목록에 추가(예: /allow git add). 그 낱말들로 시작하는 명령이 허용된다. 바로 적용된다
  목록에 없는 명령을 에이전트가 실행하려 하면 그 자리에서 묻는다: y 이번만 / a 항상 / n 거절"""
ALLOW = ROOT / "components/tools/code/commands.allow"     # 지우거나 고치려면 이 파일을 직접 연다


def allow(entry: str):
    rules = [ln.split("#")[0].strip() for ln in ALLOW.read_text(encoding="utf-8").splitlines()] if ALLOW.exists() else []
    rules = [r for r in rules if r]
    entry = " ".join(entry.split())
    if not entry:
        print("허용된 명령(이 낱말들로 시작하면 실행된다):\n  " + "\n  ".join(rules or ["(없음)"]) + f"\n파일: {ALLOW}")
    elif any(c in entry for c in "&|;<>`%"):
        print("셸 기호(& | ; > < ` %)는 넣을 수 없습니다.")
    elif entry in rules:
        print(f"이미 있습니다: {entry}")
    else:
        with open(ALLOW, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{entry}\n")
        print(f"추가했습니다: {entry}")


def code(args):
    """코딩 에이전트 대화창. 같은 에이전트 런타임에 profile=coding(코딩용 툴·프롬프트·한도)으로 요청한다.
    앞의 질문과 답을 messages로 다시 보낸다(에이전트는 상태를 갖지 않는다. 툴 결과는 다음 차례로 넘기지 않는다)."""
    want = workspace_of(args)
    code_proc, ws = start_code_server(want)
    started = ensure_up()
    wait_for_code_tools(args.key)
    if ws != want:
        print(f"다른 대화창이 이미 떠 있어 그 창의 작업 폴더를 같이 씁니다: {ws or '(알 수 없음)'}  (폴더를 바꾸려면 그 창을 먼저 닫으세요)")
    ws = ws or want
    # 대화 기록은 작업 폴더마다 파일로 남긴다 → 창을 닫았다 열어도 이어진다. (.run은 git에도, 에이전트의 툴에도 보이지 않는다)
    store = RUN / "coder" / (hashlib.sha256(str(ws).lower().encode()).hexdigest()[:12] + ".json")
    history = []
    if store.exists() and not args.new:
        try:
            history = json.loads(store.read_text(encoding="utf-8"))
        except ValueError:
            history = []

    def save():
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(history[-60:], ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        if not args.q:
            print(f"\n코딩 에이전트 · 모델 {args.model} · 작업 폴더 {ws}")
            print("시킬 일을 적으세요. 파일을 직접 고칩니다(되돌리려면 git).  /help")
            if history:
                last = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
                print(f"이전 대화 {len(history) // 2}번을 이어갑니다. 마지막 요청: {last[:60]!r}   (새로 시작: /clear)")
        while True:
            try:
                q = args.q or input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not q or q in ("/exit", "/quit"):
                break
            if q == "/help":
                print(HELP)
                continue
            if q == "/clear":
                history.clear()
                save()
                print("대화 기록을 지웠습니다.")
                continue
            if q == "/allow" or q.startswith("/allow "):
                allow(q[6:])
                continue
            if q.startswith("/model"):
                args.model = q.split(maxsplit=1)[1].strip() if " " in q else args.model
                print(f"모델: {args.model}")
                continue
            history.append({"role": "user", "content": q})
            body = {"model": args.model, "stream": True, "profile": "coding", "messages": history[-12:]}
            if args.steps:
                body["max_steps"] = args.steps
            try:
                answer = agent(args, body) or "(답 없음)"
                if agent.touched:       # 다음 차례(그리고 다음에 창을 열었을 때)에 "그때 무엇을 보고 고쳤는지"를 알 수 있게
                    answer += "\n\n[이 차례에 한 일: " + "; ".join(dict.fromkeys(agent.touched))[:800] + "]"
                history.append({"role": "assistant", "content": answer})
                save()
            except KeyboardInterrupt:      # 실행 도중 Ctrl+C: 이번 일만 멈추고 대화창은 남긴다
                history.pop()
                print("\n멈췄습니다.")
            if args.q:
                break
    finally:
        stop(code_proc)
        if code_proc:
            MARK.unlink(missing_ok=True)
        stop(started)


# ------------------------------------------------------------------ 입구(프록시). uvicorn dev:proxy 로 뜬다
def _proxy_app():
    import httpx
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.responses import FileResponse, JSONResponse, StreamingResponse
    from starlette.routing import Route

    client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=3))
    hop = {"host", "content-length", "connection", "transfer-encoding"}

    async def handle(request):
        path = request.url.path
        if path in ("/", "/index.html"):
            return FileResponse(ROOT / "components/ui/index.html", headers={"cache-control": "no-store"})
        if not (path.startswith("/v1/") or path == "/health"):
            return JSONResponse({"error": {"message": "not found", "code": "not_found"}}, status_code=404)
        base = AGENT if path.startswith("/v1/agent/") else API
        req = client.build_request(request.method, base + path, params=request.query_params, content=await request.body(),
                                   headers=[(k, v) for k, v in request.headers.items() if k.lower() not in hop])
        try:
            r = await client.send(req, stream=True)
        except httpx.HTTPError:
            return JSONResponse({"error": {"message": f"{base}에 닿을 수 없습니다", "code": "upstream_unreachable"}}, status_code=503)
        # 받은 조각을 그대로 흘려 보낸다(버퍼링하면 SSE가 한꺼번에 도착해 TTFT를 볼 수 없다)
        return StreamingResponse(r.aiter_raw(), status_code=r.status_code, background=BackgroundTask(r.aclose),
                                 headers={k: v for k, v in r.headers.items() if k.lower() not in hop})

    return Starlette(routes=[Route("/{path:path}", handle, methods=["GET", "POST"])])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("agent", help="에이전트 실행 1회")
    a.add_argument("q")
    a.add_argument("--model", default="mock-7b")
    a.add_argument("--steps", type=int)
    a.add_argument("--tools", help="쉼표로 구분한 툴 이름(platform__calculator,...)")
    a.add_argument("--max-tokens", type=int)
    a.add_argument("--key", default="sk-dev-team-a")
    c = sub.add_parser("code", help="코딩 에이전트(profile=coding)")
    c.add_argument("q", nargs="?")
    c.add_argument("--model", default="gemma4-12b-64k")
    c.add_argument("--steps", type=int)
    c.add_argument("--key", default="sk-dev-coder")
    c.add_argument("--new", action="store_true", help="이전 대화를 잇지 않고 새로 시작")
    c.add_argument("--dir", help="작업 폴더(기본: 이 패키지 옆의 coder-workspace. 환경변수 CODER_WORKSPACE로도 바꾼다)")
    c.add_argument("--here", action="store_true", help="지금 폴더를 작업 폴더로(이 패키지의 코드를 고치게 할 때)")
    args = ap.parse_args()
    {"agent": agent, "code": code}.get(args.cmd, lambda _: up())(args)
else:
    proxy = _proxy_app()
