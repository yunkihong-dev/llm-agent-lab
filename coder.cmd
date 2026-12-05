@echo off
rem 코딩 에이전트 대화창. 에이전트는 이 패키지 옆의 coder-workspace 폴더에서 일한다.
rem   coder            대화창
rem   coder --here     지금 폴더에서 일하게(이 패키지를 고치게 할 때)
rem   coder --dir D:\work\x
set PYTHONUTF8=1
python "%~dp0tools\dev.py" code %*
