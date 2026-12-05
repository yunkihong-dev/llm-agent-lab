"""코딩용 툴: 작업 폴더 밖·시크릿은 거절하고, 고치기는 한 곳만 가리킬 때만 한다."""
import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import server  # noqa: E402
from server import ToolError  # noqa: E402


@pytest.fixture
def ws(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("add = 1", encoding="utf-8")
    monkeypatch.setattr(server, "ROOT", tmp_path.resolve())
    allow = tmp_path / "commands.allow"
    allow.write_text("# 주석\ngit status\npython   # 스크립트 실행\n", encoding="utf-8")
    monkeypatch.setattr(server, "ALLOW_FILE", allow.resolve())
    return tmp_path


def test_find_then_read_a_part(ws):
    assert server.list_files(pattern="*.py") == "app/main.py"            # .venv는 보이지 않는다
    assert server.search("def sub") == "app/main.py:5: def sub(a, b):"
    out = server.read_file("app/main.py", start_line=5, max_lines=2)
    assert "5-6줄 / 전체 6줄" in out and "    5  def sub(a, b):" in out and "def add" not in out


@pytest.mark.parametrize("path", ["../outside.txt", "app/../../outside.txt", "C:/Windows/win.ini", ".env", ".venv/x.py", ".git/config"])
def test_paths_outside_the_workspace_and_secrets_are_refused(ws, path):
    with pytest.raises(ToolError):
        server.read_file(path)
    with pytest.raises(ToolError):
        server.write_file(path, "x")


def test_edit_needs_exactly_one_match(ws):
    with pytest.raises(ToolError, match="2번"):
        server.edit_file("app/main.py", "return a", "return b")
    with pytest.raises(ToolError, match="없습니다"):
        server.edit_file("app/main.py", "return a * b", "x")
    assert "고쳤습니다" in server.edit_file("app/main.py", "    return a - b", "    return b - a")
    assert "return b - a" in (ws / "app" / "main.py").read_text(encoding="utf-8")


def test_write_does_not_overwrite(ws):
    assert "만들었습니다" in server.write_file("app/new/util.py", "X = 1\n")
    with pytest.raises(ToolError, match="이미 있는"):
        server.write_file("app/main.py", "")


async def test_run_tests_only_where_tests_exist(ws):
    with pytest.raises(ToolError, match="tests 폴더가 없습니다"):
        await server.run_tests("app")
    with pytest.raises(ToolError, match="keyword"):
        (ws / "app" / "tests").mkdir()
        await server.run_tests("app", keyword="x; rm -rf /")


@pytest.mark.parametrize("cmd", ["git status", "git status -s", "GIT.exe status", "python -c \"print(1)\""])
def test_commands_that_start_with_an_allowed_entry_pass(ws, cmd):
    assert server.check_command(cmd)


@pytest.mark.parametrize("cmd", [
    "git push", "git", "rm -rf .", "gitx status",             # 목록에 없다
    "git status && rm -rf .", "git status | more", "python x.py > out.txt", "git status; whoami", "echo %PATH%",   # 셸 기호
    "C:/Windows/System32/cmd.exe /c dir", "./python x.py",   # 경로로 다른 프로그램을 가리킴
])
def test_other_commands_are_refused_with_a_reason(ws, cmd):
    with pytest.raises(ToolError):
        server.check_command(cmd)


def test_the_agent_cannot_read_or_change_its_own_allowlist(ws):
    for call in (lambda: server.read_file("commands.allow"), lambda: server.edit_file("commands.allow", "git status", "rm"),
                 lambda: server.write_file("commands.allow", "rm")):
        with pytest.raises(ToolError, match="사람이 관리"):
            call()
    assert "commands.allow" not in server.list_files()
    assert "찾지 못했습니다" in server.search("git status")


async def test_run_command_returns_exit_code_and_output(ws):
    out = await server.run_command('python -c "print(6*7)"')
    assert out.splitlines() == ["exit 0", "42"]
    (ws / "commands.allow").write_text("git status\n", encoding="utf-8")       # 목록을 고치면 바로 적용된다
    with pytest.raises(ToolError, match="허용되지 않은"):
        await server.run_command('python -c "print(1)"')


def test_delete_moves_to_trash_and_keeps_the_same_fences(ws):
    (ws / "app" / "old").mkdir()
    (ws / "app" / "old" / "a.py").write_text("A = 1", encoding="utf-8")
    assert "파일 1개" in server.delete_path("app/old")
    assert not (ws / "app" / "old").exists() and "old" not in server.list_files()
    assert [f.name for f in (ws / ".run" / "trash").rglob("a.py")] == ["a.py"]        # 사람은 여기서 되살릴 수 있다
    for path in (".", "../outside", ".git", ".env", "commands.allow", ".run/trash", "app/nope.py"):
        with pytest.raises(ToolError):
            server.delete_path(path)
    assert (ws / "app" / "main.py").exists()


def test_delete_refuses_a_folder_with_too_many_files(ws, monkeypatch):
    monkeypatch.setattr(server, "MAX_DELETE", 2)
    for i in range(3):
        (ws / "app" / f"f{i}.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ToolError, match="나눠"):
        server.delete_path("app")
    assert (ws / "app" / "main.py").exists()


async def test_a_server_can_be_started_checked_and_stopped(ws):
    """끝나지 않는 명령: 뒤에서 띄우고(id) → HTTP로 확인 → 출력 보기 → 끄기."""
    (ws / "site").mkdir()
    (ws / "site" / "hello.txt").write_text("hi there", encoding="utf-8")
    out = await server.start_process("python -m http.server 9731 --bind 127.0.0.1", cwd="site")
    pid = out.split(":")[0]
    try:
        assert "실행 중" in out
        assert (await server.http_request("http://127.0.0.1:9731/hello.txt")).splitlines() == ["HTTP 200", "hi there"]
        assert (await server.http_request("http://localhost:9731/none")).startswith("HTTP 404")
        assert "실행 중" in server.process_output(pid) and pid in server.process_output()
    finally:
        assert "껐습니다" in server.stop_process(pid)
    assert "끝남" in server.process_output(pid)
    with pytest.raises(ToolError, match="연결하지 못했습니다"):
        await server.http_request("http://127.0.0.1:9731/hello.txt")


async def test_background_commands_obey_the_same_allowlist_and_crashes_are_reported(ws):
    with pytest.raises(ToolError, match="허용되지 않은"):
        await server.start_process("node server.js")
    out = await server.start_process('python -c "raise SystemExit(3)"')
    assert "시작하자마자 끝났습니다(exit 3)" in out


@pytest.mark.parametrize("url", ["http://example.com/", "https://localhost:9000/", "http://127.0.0.1.evil.com/", "http://10.0.0.1/", "file:///c:/x"])
async def test_http_request_only_reaches_this_machine(ws, url):
    with pytest.raises(ToolError, match="localhost"):
        await server.http_request(url)


async def _answer_when_asked(decision):
    """대화창 흉내: 승인 대기가 생기면 그 결정을 넣는다."""
    for _ in range(100):
        if waiting := [k for k, v in server.PENDING.items() if not v["decision"]]:
            assert server.decide(waiting[0], decision)
            return server.PENDING[waiting[0]]["command"]
        await asyncio.sleep(0.02)
    raise AssertionError("승인 대기가 생기지 않았다")


async def test_a_command_outside_the_list_waits_for_the_user_and_runs_once_approved(ws, monkeypatch):
    monkeypatch.setattr(server, "LAST_POLL", time.monotonic())           # 대화창이 들여다보고 있다
    (ws / "commands.allow").write_text("git status\n", encoding="utf-8")
    run = asyncio.create_task(server.run_command('python -c "print(6*7)"'))
    assert await _answer_when_asked("once") == 'python -c "print(6*7)"'
    assert (await run).splitlines() == ["exit 0", "42"]
    run = asyncio.create_task(server.run_command('python -c "print(1)"'))     # 한 번 승인은 그 한 번뿐이다
    await _answer_when_asked("no")
    with pytest.raises(ToolError, match="거절"):
        await run


async def test_without_a_chat_window_or_for_shell_tricks_nobody_is_asked(ws, monkeypatch):
    before = len(server.PENDING)
    with pytest.raises(ToolError, match="허용되지 않은"):                 # 들여다보는 대화창이 없다 → 바로 거절
        await server.run_command("node -v")
    monkeypatch.setattr(server, "LAST_POLL", time.monotonic())
    with pytest.raises(ToolError, match="셸 기호"):                       # 승인 대상이 아니다
        await server.run_command("git status && node -v")
    assert len(server.PENDING) == before


async def test_the_agent_cannot_reach_the_approval_door(ws, monkeypatch):
    monkeypatch.setenv("APPROVAL_TOKEN", "secret")
    assert "APPROVAL_TOKEN" not in server.child_env()
    with pytest.raises(ToolError, match="플랫폼이 쓰는 포트"):
        await server.http_request("http://127.0.0.1:8004/approvals")
