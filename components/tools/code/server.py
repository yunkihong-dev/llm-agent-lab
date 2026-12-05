"""코딩용 MCP 툴 서버 — 에이전트가 저장소의 코드를 "필요할 때 필요한 만큼" 보고 고치게 한다.

모델은 저장소를 통째로 읽지 않는다(컨텍스트에 안 들어간다). 사람처럼 찾고 → 일부만 읽고 → 고치고 → 테스트한다:

  list_files  어떤 파일이 있나           search      이 이름·문자열이 어디에 있나
  read_file   그 파일의 이 줄들          edit_file   이 부분을 이렇게 바꿔라      write_file  새 파일
  run_tests   고친 뒤 테스트             run_command 허용 목록에 있는 터미널 명령
  delete_path 파일·폴더 지우기(휴지통으로 옮긴다)
  start_process / process_output / stop_process   서버처럼 끝나지 않는 명령을 뒤에서 돌린다(허용 목록은 같다)
  http_request  내 컴퓨터(localhost)에 띄운 서버가 응답하는지 확인

지키는 선(모델이 낸 인자는 믿을 수 없는 입력이다):
  - 작업 폴더(WORKSPACE) 밖은 읽지도 쓰지도 않는다. ../ 나 절대 경로, 밖을 가리키는 심볼릭 링크는 거절
  - .git · .venv · 시크릿처럼 보이는 파일(.env, *.pem, *.key)은 건드리지 않는다
  - 터미널 명령은 사람이 적어 둔 허용 목록(commands.allow)으로 시작하는 것만 바로 실행한다. 목록에 없는 명령은
    대화창이 열려 있으면 사람에게 "실행할까요?"를 묻고 기다린다(승인). 대화창이 없으면 거절한다. 셸을 거치지 않는다
    (그래서 && | > 로 다른 명령을 이어 붙일 수 없다). 에이전트는 그 목록을 읽지도 고치지도 못한다
  - 결과는 잘라서 돌려준다(툴 결과는 다음 스텝의 프롬프트가 된다 → 토큰)

이 서버는 로컬 개발용이다(내 저장소를 고친다). 클러스터에는 배포하지 않는다.
"""
import asyncio
import fnmatch
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import urllib.error
import urllib.request
import time

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

ROOT = pathlib.Path(os.getenv("WORKSPACE") or pathlib.Path(__file__).resolve().parents[3]).resolve()
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".run", ".mypy_cache", ".ruff_cache"}
SECRET = ("*.pem", "*.key", ".env", ".env.*", "*.p12", "id_rsa*", "credentials*")
MAX_FILE = 400_000          # 이보다 큰 파일은 읽지 않는다(생성물·데이터일 가능성이 높다)
MAX_DELETE = 300            # 한 번에 지울 수 있는 파일 수(폴더를 통째로 잘못 지우는 것을 막는다)
TEST_CMD = ["uv", "run", "--python", "3.12", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"]

ALLOW_FILE = pathlib.Path(os.getenv("COMMANDS_ALLOW") or pathlib.Path(__file__).with_name("commands.allow")).resolve()
SHELL_CHARS = set("&|;<>`\n\r") | {"$(", "%"}     # 셸을 거치지 않으므로 뜻이 없지만, 모델이 기대한 대로 되지 않으니 미리 알려 준다

mcp = MCPServer("code", instructions="저장소의 파일을 찾고, 읽고, 고치고, 테스트를 돌린다.")


def _resolve(path: str, must_exist: bool = True) -> pathlib.Path:
    """모델이 준 경로 → 작업 폴더 안의 실제 경로. 밖으로 나가면 거절한다."""
    p = (ROOT / (path or ".").replace("\\", "/").lstrip("/")).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise ToolError(f"작업 폴더 밖의 경로입니다: {path!r}. 저장소 기준 상대 경로를 쓰세요(예: components/agent/app/loop.py).")
    if p == ALLOW_FILE:
        raise ToolError("허용 목록은 사람이 관리합니다. 에이전트는 읽거나 고칠 수 없습니다.")
    rel = p.relative_to(ROOT)
    if SKIP_DIRS & set(rel.parts) or any(fnmatch.fnmatch(p.name, s) for s in SECRET):
        raise ToolError(f"이 경로는 다루지 않습니다: {rel.as_posix()}")
    if must_exist and not p.exists():
        raise ToolError(f"없는 경로입니다: {rel.as_posix()}. list_files로 실제 경로를 확인하세요.")
    return p


def _walk(base: pathlib.Path):
    for d, dirs, files in os.walk(base):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for f in sorted(files):
            if not any(fnmatch.fnmatch(f, s) for s in SECRET) and pathlib.Path(d, f).resolve() != ALLOW_FILE:
                yield pathlib.Path(d) / f


def _text(p: pathlib.Path) -> str:
    if p.stat().st_size > MAX_FILE:
        raise ToolError(f"파일이 너무 큽니다({p.stat().st_size:,} bytes). search로 필요한 부분을 찾으세요.")
    raw = p.read_bytes()
    if b"\0" in raw[:4000]:
        raise ToolError("텍스트 파일이 아닙니다.")
    return raw.decode("utf-8", errors="replace")


@mcp.tool()
def list_files(path: str = ".", pattern: str = "*") -> str:
    """폴더 아래의 파일 경로를 나열한다(하위 폴더 포함). path: 저장소 기준 폴더. pattern: 파일 이름 패턴(예: "*.py", "test_*.py")."""
    base = _resolve(path)
    if base.is_file():
        return base.relative_to(ROOT).as_posix()
    out = [f.relative_to(ROOT).as_posix() for f in _walk(base) if fnmatch.fnmatch(f.name, pattern)]
    if not out:
        return f"{path} 아래에 {pattern}에 맞는 파일이 없습니다."
    return "\n".join(out[:200]) + (f"\n…(모두 {len(out)}개 중 200개. path나 pattern을 좁히세요)" if len(out) > 200 else "")


@mcp.tool()
def search(query: str, path: str = ".", pattern: str = "*", regex: bool = False) -> str:
    """파일 내용에서 문자열을 찾아 "경로:줄번호: 그 줄"로 돌려준다. 함수·변수 이름이 어디서 정의되고 쓰이는지 찾을 때 쓴다.
    query: 찾을 문자열(regex=true면 정규식). path: 찾을 폴더나 파일. pattern: 파일 이름 패턴(예: "*.py")."""
    if not query:
        raise ToolError("query가 비어 있습니다.")
    try:
        rx = re.compile(query if regex else re.escape(query))
    except re.error as e:
        raise ToolError(f"정규식이 올바르지 않습니다: {e}")
    base, hits = _resolve(path), []
    for f in ([base] if base.is_file() else _walk(base)):
        if not fnmatch.fnmatch(f.name, pattern) or f.stat().st_size > MAX_FILE:
            continue
        try:
            raw = f.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:4000]:
            continue
        for i, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if rx.search(line):
                hits.append(f"{f.relative_to(ROOT).as_posix()}:{i}: {line.strip()[:200]}")
                if len(hits) >= 60:
                    return "\n".join(hits) + "\n…(60개에서 멈춤. query나 path를 좁히세요)"
    return "\n".join(hits) if hits else f"'{query}'를 찾지 못했습니다({path}, {pattern})."


@mcp.tool()
def read_file(path: str, start_line: int = 1, max_lines: int = 200) -> str:
    """파일의 일부를 줄 번호와 함께 읽는다. 긴 파일은 start_line을 바꿔 가며 나눠 읽는다.
    path: 저장소 기준 경로. start_line: 시작 줄(1부터). max_lines: 읽을 줄 수(최대 400)."""
    p = _resolve(path)
    if p.is_dir():
        raise ToolError(f"폴더입니다: {path}. list_files를 쓰세요.")
    lines = _text(p).splitlines()
    a = max(1, int(start_line))
    b = min(len(lines), a + max(1, min(int(max_lines), 400)) - 1)
    if a > len(lines):
        return f"(파일은 {len(lines)}줄입니다. start_line={a}에는 내용이 없습니다)"
    body = "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(a, b + 1))
    return f"{p.relative_to(ROOT).as_posix()}  {a}-{b}줄 / 전체 {len(lines)}줄\n{body}" + (
        f"\n…(이어서 읽으려면 start_line={b + 1})" if b < len(lines) else "")


@mcp.tool()
def edit_file(path: str, old_text: str, new_text: str) -> str:
    """파일에서 old_text를 new_text로 바꾼다. old_text는 파일에 정확히 한 번만 나와야 한다(공백·들여쓰기 포함).
    먼저 read_file로 고칠 부분을 읽고, 그 글자 그대로를 old_text에 넣는다. 줄 번호는 넣지 않는다."""
    p = _resolve(path)
    text = _text(p)
    n = text.count(old_text) if old_text else 0
    if n == 0:
        raise ToolError("old_text가 파일에 없습니다. read_file로 그 부분을 다시 읽고, 공백과 들여쓰기까지 그대로 넣으세요(줄 번호는 빼고).")
    if n > 1:
        raise ToolError(f"old_text가 {n}번 나옵니다. 앞뒤 줄을 더 넣어 한 곳만 가리키게 하세요.")
    p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8", newline="")
    line = text[:text.index(old_text)].count("\n") + 1
    return f"고쳤습니다: {p.relative_to(ROOT).as_posix()} {line}번째 줄부터 ({len(old_text.splitlines())}줄 → {len(new_text.splitlines())}줄)"


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """새 파일을 만든다. 이미 있는 파일은 덮어쓰지 않는다(있는 파일은 edit_file로 고친다)."""
    p = _resolve(path, must_exist=False)
    if p.exists():
        raise ToolError(f"이미 있는 파일입니다: {path}. 고치려면 edit_file을 쓰세요.")
    if len(content) > MAX_FILE:
        raise ToolError("내용이 너무 깁니다.")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return f"만들었습니다: {p.relative_to(ROOT).as_posix()} ({len(content.splitlines())}줄)"


@mcp.tool()
def delete_path(path: str) -> str:
    """파일이나 폴더(안의 것 전부)를 지운다. 저장소 기준 경로 하나. 지운 뒤에는 list_files로 정말 없어졌는지 확인할 수 있다."""
    p = _resolve(path)
    if p == ROOT:
        raise ToolError("작업 폴더 자체는 지울 수 없습니다.")
    rel = p.relative_to(ROOT)
    files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
    if len(files) > MAX_DELETE:
        raise ToolError(f"파일이 {len(files)}개 들어 있습니다. 한 번에 {MAX_DELETE}개까지만 지웁니다. 더 작은 폴더로 나눠 지우세요.")
    # 정말 지우지 않고 휴지통(.run/trash)으로 옮긴다: git에 아직 안 올린 파일은 지우면 되살릴 방법이 없다.
    # .run은 에이전트의 툴에 보이지 않으므로 에이전트에게는 지워진 것과 같다. 사람은 거기서 꺼내 오면 된다.
    dest = ROOT / ".run" / "trash" / time.strftime("%Y%m%d-%H%M%S") / rel
    n = 1
    while dest.exists():
        n += 1
        dest = dest.with_name(f"{dest.name}.{n}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(dest))
    return f"지웠습니다: {rel.as_posix()} (파일 {len(files)}개)"


@mcp.tool()
async def run_tests(path: str, keyword: str = "") -> str:
    """테스트(pytest)를 돌리고 결과의 끝부분을 돌려준다. 코드를 고친 뒤 반드시 돌려서 확인한다.
    path: tests 폴더가 있는 컴포넌트 폴더(예: components/agent). keyword: 이름에 이 글자가 든 테스트만(-k)."""
    base = _resolve(path)
    if not (base / "tests").is_dir():
        have = sorted(d.parent.relative_to(ROOT).as_posix() for d in ROOT.glob("components/**/tests")
                      if not SKIP_DIRS & set(d.relative_to(ROOT).parts))
        raise ToolError(f"{path}에는 tests 폴더가 없습니다. 테스트가 있는 곳: {', '.join(have) or '없음'}")
    if keyword and not re.fullmatch(r"[\w\- ]{1,80}", keyword):
        raise ToolError("keyword에는 글자·숫자·밑줄·공백만 쓸 수 있습니다.")
    if not shutil.which(TEST_CMD[0]):
        raise ToolError("uv가 설치되어 있지 않아 테스트를 돌릴 수 없습니다.")
    proc = await asyncio.create_subprocess_exec(
        *TEST_CMD, *(["-k", keyword] if keyword else []), cwd=base, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=child_env())
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=float(os.getenv("TEST_TIMEOUT_S", "170")))
    except asyncio.TimeoutError:
        proc.kill()
        raise ToolError("테스트가 시간 안에 끝나지 않았습니다. keyword로 범위를 좁혀 다시 돌리세요.")
    text = out.decode("utf-8", errors="replace").strip()
    verdict = "통과" if proc.returncode == 0 else f"실패(exit {proc.returncode})"
    return f"{verdict}\n" + ("…\n" + text[-3500:] if len(text) > 3500 else text)


class NotAllowed(ToolError):
    """문법은 멀쩡하지만 허용 목록에 없는 명령. 사람이 승인하면 실행할 수 있다(셸 기호 같은 거절은 승인 대상이 아니다)."""

    def __init__(self, argv: list[str], message: str):
        super().__init__(message)
        self.argv = argv


def allowed_commands() -> list[list[str]]:
    """허용 목록. 호출할 때마다 읽는다 → 파일을 고치면 바로 적용된다."""
    try:
        lines = ALLOW_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [ln.split() for ln in (x.split("#")[0].strip() for x in lines) if ln]


def _program(token: str) -> str:
    """git, git.exe, C:\\...\\git.EXE → git  (경로나 확장자를 바꿔서 목록을 피하지 못하게 이름만 본다)"""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.rsplit(".", 1)[0] if name.endswith((".exe", ".cmd", ".bat", ".com")) else name


def check_command(command: str) -> list[str]:
    """명령 문자열 → 실행할 인자 목록. 허용되지 않으면 ToolError(모델이 읽고 다른 방법을 찾게 이유를 적는다)."""
    if any(c in command for c in SHELL_CHARS):
        raise ToolError("셸 기호(& | ; > < ` $( %)와 줄바꿈은 쓸 수 없습니다. 명령을 하나씩 따로 실행하세요. 파일로 저장하려면 write_file을 쓰세요.")
    try:
        args = [a[1:-1] if len(a) > 1 and a[0] == a[-1] and a[0] in "\"'" else a for a in shlex.split(command, posix=False)]
    except ValueError as e:
        raise ToolError(f"명령을 해석할 수 없습니다(따옴표 확인): {e}")
    if not args:
        raise ToolError("command가 비어 있습니다.")
    if "/" in args[0] or "\\" in args[0]:
        raise ToolError("프로그램은 경로 없이 이름만 쓰세요(예: python, git).")
    allow = allowed_commands()
    words = [_program(args[0])] + args[1:]
    if not any(words[:len(rule)] == [_program(rule[0])] + rule[1:] for rule in allow):
        raise NotAllowed(args, "허용되지 않은 명령입니다. 허용된 시작 부분: " + (", ".join(" ".join(r) for r in allow) or "(없음)")
                        + ". 지금은 승인을 물어볼 대화창이 없습니다. 사용자에게 이 명령이 필요하다고 알려 주세요.")
    return args


# ------------------------------------------------------------------ 승인: 목록에 없는 명령은 사람에게 묻는다
# 에이전트의 실행은 HTTP 요청 하나로 흐르고 있고, 이 툴 서버는 사람과 직접 말할 길이 없다. 그래서:
#   툴은 "승인 대기"를 만들어 놓고 기다린다 → 대화창이 /approvals를 1초마다 들여다보다가 대기가 있으면 사람에게 묻고
#   → 답을 POST한다 → 기다리던 툴이 이어서 실행하거나 거절한다.
# 대화창이 들여다보고 있지 않으면(웹 화면 등) 기다리지 않고 바로 거절한다.
# 승인은 사람만 할 수 있어야 한다: /approvals는 대화창이 만든 토큰이 있어야 하고, 그 토큰은 에이전트가 띄우는 프로세스의
# 환경변수에서 뺀다. http_request 툴은 플랫폼 포트(이 서버 포함)로는 보내지 않는다.
APPROVAL_TOKEN = os.getenv("APPROVAL_TOKEN", "")
APPROVAL_WAIT_S = 150
PENDING: dict[str, dict] = {}
LAST_POLL = 0.0


def child_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "APPROVAL_TOKEN"}
    return env | {"PYTHONUTF8": "1"} | extra


def decide(request_id: str, decision: str) -> bool:
    item = PENDING.get(request_id)
    if not item or item["decision"]:
        return False
    item["decision"] = decision
    item["event"].set()
    return True


async def permit(command: str) -> list[str]:
    """허용 목록에 있으면 바로, 없으면 사람의 승인을 받아 실행할 인자 목록을 돌려준다."""
    try:
        return check_command(command)
    except NotAllowed as e:
        if time.monotonic() - LAST_POLL > 6:
            raise                                   # 들여다보는 대화창이 없다 → 물어볼 사람이 없다
        rid = f"a{len(PENDING) + 1}"
        PENDING[rid] = item = {"command": command, "event": asyncio.Event(), "decision": ""}
        try:
            await asyncio.wait_for(item["event"].wait(), timeout=APPROVAL_WAIT_S)
        except asyncio.TimeoutError:
            item["decision"] = "timeout"
            raise ToolError("사용자가 시간 안에 승인하지 않아 실행하지 않았습니다. 이 명령 없이 할 수 있는 일을 하고, 못 한 것은 그렇다고 말하세요.")
        if item["decision"] not in ("once", "always"):
            raise ToolError("사용자가 이 명령의 실행을 거절했습니다. 다시 시도하지 말고, 다른 방법이 없으면 못 했다고 말하세요.")
        return e.argv


@mcp.tool()
async def run_command(command: str, cwd: str = ".", timeout_s: int = 60) -> str:
    """터미널 명령 하나를 실행하고 출력의 끝부분을 돌려준다. 허용 목록에 없는 명령은 사용자에게 승인을 물은 뒤 실행된다
    (필요한 명령이면 그냥 호출한다. 사용자가 거절하면 거절됐다고 돌아온다).
    command: 예 "git status", "python tools/agent_eval.py --help". 셸 기호(&& | >)는 쓸 수 없다. cwd: 실행할 폴더(저장소 기준)."""
    args = await permit(command)
    base = _resolve(cwd)
    if not base.is_dir():
        raise ToolError(f"cwd가 폴더가 아닙니다: {cwd}")
    exe = shutil.which(args[0])
    if not exe:
        raise ToolError(f"'{args[0]}' 프로그램이 설치되어 있지 않습니다.")
    proc = await asyncio.create_subprocess_exec(exe, *args[1:], cwd=base, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                env=child_env(GIT_PAGER="cat", PAGER="cat"))
    limit = max(1, min(int(timeout_s), 150))
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=limit)
    except asyncio.TimeoutError:
        proc.kill()
        raise ToolError(f"{limit}초 안에 끝나지 않아 멈췄습니다. 입력을 기다리는 명령이거나 오래 걸리는 명령입니다.")
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError:
        text = out.decode("cp949", errors="replace")      # 윈도우 기본 프로그램의 출력
    text = text.strip() or "(출력 없음)"
    return f"exit {proc.returncode}\n" + ("…\n" + text[-6000:] if len(text) > 6000 else text)


# ------------------------------------------------------------------ 뒤에서 도는 프로세스(서버 실행)
# run_command는 끝날 때까지 기다린다 → 서버처럼 끝나지 않는 명령은 시간 초과로 죽는다.
# 그런 명령은 뒤에서 띄우고(id를 돌려줌), 출력은 파일로 받아 두었다가 필요할 때 끝부분만 읽는다.
# 이 툴 서버가 꺼지면(대화창을 닫으면) 여기서 띄운 프로세스도 같이 꺼진다.
PROCS: dict[str, dict] = {}
MAX_PROCS = 5
RESERVED_PORTS = "8000~8004, 8088, 11434"       # 플랫폼과 Ollama가 쓰는 포트


def _tail(path: pathlib.Path, chars: int = 4000) -> str:
    try:
        raw = path.read_bytes()[-chars * 3:]
    except OSError:
        return "(출력 없음)"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp949", errors="replace")
    return text[-chars:].strip() or "(아직 출력 없음)"


def _state(p: dict) -> str:
    code = p["proc"].poll()
    return "실행 중" if code is None else f"끝남(exit {code})"


def _kill(proc: subprocess.Popen):
    if proc.poll() is None:
        if os.name == "nt":       # uv → python처럼 자식을 띄우는 명령이 많다: 자식까지 같이 끈다
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@mcp.tool()
async def start_process(command: str, cwd: str = ".") -> str:
    """서버처럼 끝나지 않고 계속 도는 명령을 뒤에서 실행한다(예: "python main.py", "uv run uvicorn main:app --port 9000").
    허용 목록에 없는 명령은 사용자에게 승인을 물은 뒤 실행된다. 포트는 9000번대를 쓴다(8000~8004, 8088, 11434는 이미 쓰이고 있다).
    결과로 id를 준다. 그 id로 process_output(출력 보기), stop_process(끄기)를 부른다. 띄운 뒤 http_request로 응답을 확인한다."""
    args = await permit(command)
    base = _resolve(cwd)
    if not base.is_dir():
        raise ToolError(f"cwd가 폴더가 아닙니다: {cwd}")
    exe = shutil.which(args[0])
    if not exe:
        raise ToolError(f"'{args[0]}' 프로그램이 설치되어 있지 않습니다.")
    running = [k for k, v in PROCS.items() if v["proc"].poll() is None]
    if len(running) >= MAX_PROCS:
        raise ToolError(f"이미 {len(running)}개가 돌고 있습니다({', '.join(running)}). stop_process로 안 쓰는 것을 먼저 끄세요.")
    pid = f"p{len(PROCS) + 1}"
    log = ROOT / ".run" / "proc" / f"{pid}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([exe, *args[1:]], cwd=base, stdin=subprocess.DEVNULL, stdout=open(log, "wb"), stderr=subprocess.STDOUT,
                            env=child_env(PYTHONUNBUFFERED="1"))
    PROCS[pid] = {"proc": proc, "command": command, "log": log}
    await asyncio.sleep(3)          # 바로 죽는 경우(오타, 포트 충돌, import 오류)를 여기서 알려 준다
    if proc.poll() is not None:
        return f"{pid}: 시작하자마자 끝났습니다(exit {proc.returncode}). 출력:\n{_tail(log)}"
    return f"{pid}: 실행 중입니다. 지금까지의 출력:\n{_tail(log, 1500)}"


@mcp.tool()
def process_output(id: str = "") -> str:
    """뒤에서 돌린 프로세스의 상태와 출력의 끝부분을 본다. id를 비우면 띄운 것들의 목록을 준다."""
    if not id:
        return "\n".join(f"{k}: {_state(v)}  {v['command']}" for k, v in PROCS.items()) or "띄운 프로세스가 없습니다."
    if id not in PROCS:
        raise ToolError(f"그런 id는 없습니다: {id}. 있는 것: {', '.join(PROCS) or '없음'}")
    p = PROCS[id]
    return f"{id}: {_state(p)}  {p['command']}\n{_tail(p['log'])}"


@mcp.tool()
def stop_process(id: str) -> str:
    """뒤에서 돌린 프로세스를 끈다. 코드를 고친 뒤 서버를 다시 띄우려면 먼저 끈다."""
    if id not in PROCS:
        raise ToolError(f"그런 id는 없습니다: {id}. 있는 것: {', '.join(PROCS) or '없음'}")
    p = PROCS[id]
    was = _state(p)
    _kill(p["proc"])
    return f"{id}: 껐습니다(끄기 전: {was}). 마지막 출력:\n{_tail(p['log'], 1500)}"


@mcp.tool()
async def http_request(url: str, method: str = "GET", body: str = "", content_type: str = "application/json") -> str:
    """내 컴퓨터에 띄운 서버에 HTTP 요청을 보내 상태 코드와 응답의 앞부분을 본다. 서버를 띄운 뒤 정말 동작하는지 확인할 때 쓴다.
    url은 http://localhost:포트/경로 또는 http://127.0.0.1:포트/경로 만 된다(바깥 주소는 안 된다)."""
    m = re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d{1,5})?(/[^\s]*)?", url.strip())
    if not m:
        raise ToolError("url은 http://localhost:포트/경로 형태만 됩니다(내 컴퓨터의 서버 확인용).")
    port = int((m.group(2) or ":80")[1:])
    if port in (8000, 8001, 8002, 8003, 8004, 8088, 11434):
        raise ToolError(f"{port}번은 플랫폼이 쓰는 포트입니다. 직접 띄운 서버(9000번대)에만 보낼 수 있습니다.")
    if method.upper() not in ("GET", "POST", "PUT", "DELETE", "PATCH"):
        raise ToolError("method는 GET, POST, PUT, DELETE, PATCH 중 하나여야 합니다.")
    req = urllib.request.Request(url.strip(), method=method.upper(), data=body.encode("utf-8") if body else None,
                                 headers={"content-type": content_type} if body else {})

    def send():
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(6000)
        except urllib.error.HTTPError as e:
            return e.code, e.read(6000)

    try:
        status, raw = await asyncio.to_thread(send)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"연결하지 못했습니다: {type(e).__name__}. 서버가 떠 있는지 process_output으로 확인하세요(포트도 확인).")
    text = raw.decode("utf-8", errors="replace")
    return f"HTTP {status}\n{text[:3000]}" + ("…(잘림)" if len(text) > 3000 else "")


app = mcp.streamable_http_app(stateless_http=True, json_response=True,
                              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


# 대화창이 쓰는 승인 통로(MCP 툴이 아니다 → 모델에게 보이지 않는다)
async def approvals(request):
    from starlette.responses import JSONResponse
    global LAST_POLL
    if not APPROVAL_TOKEN or request.headers.get("x-approval-token") != APPROVAL_TOKEN:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if request.method == "GET":
        LAST_POLL = time.monotonic()
        return JSONResponse({"pending": [{"id": k, "command": v["command"]} for k, v in PENDING.items() if not v["decision"]]})
    body = await request.json()
    return JSONResponse({"ok": decide(str(body.get("id")), str(body.get("decision")))})


app.add_route("/approvals", approvals, methods=["GET", "POST"])
