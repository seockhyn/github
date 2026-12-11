@echo off
chcp 65001 >nul
rem 열어 둔 예약용 Chrome(open_chrome.bat)에 스크립트를 연결한다. 로그인은 그 Chrome 에서 직접.
rem   book_attach.bat 날짜 시간 [아이디번호]
rem   예) book_attach.bat 2026-12-27 10:00       -> 첫 번째 아이디 (.env,  포트 9222)
rem       book_attach.bat 2026-12-27 10:10 2     -> 두 번째 아이디 (.env2, 포트 9223)
cd /d %~dp0
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if "%~2"=="" (
  echo 사용법: book_attach.bat 날짜 시간 [아이디번호]
  echo 예^)    book_attach.bat 2026-12-27 10:00
  exit /b 1
)
set N=%~3
if "%N%"=="" set N=1
set /a PORT=9221+%N%
set ENVFILE=.env
if not "%N%"=="1" set ENVFILE=.env%N%
title Thriwe 예약 - 아이디 %N% (%ENVFILE%, %~1 %~2)
where py >nul 2>&1 && (set PY=py) || (set PY=python)
%PY% book.py --attach http://127.0.0.1:%PORT% --play-date %~1 --tee %~2 --env %ENVFILE%
