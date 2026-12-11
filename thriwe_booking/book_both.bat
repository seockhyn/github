@echo off
chcp 65001 >nul
rem 두 아이디를 각각 새 cmd 창에서 예약 스크립트에 연결한다.
rem 먼저 open_chrome.bat / open_chrome.bat 2 로 Chrome 두 개를 열고 각각 직접 로그인해 두세요.
rem   book_both.bat 날짜 시간1 [시간2]
rem   예) book_both.bat 2026-12-27 10:00          -> 두 아이디 모두 10:00
rem       book_both.bat 2026-12-27 10:00 10:10    -> 첫 번째 10:00, 두 번째 10:10
cd /d %~dp0
if "%~2"=="" (
  echo 사용법: book_both.bat 날짜 시간1 [시간2]
  echo 예^)    book_both.bat 2026-12-27 10:00 10:10
  exit /b 1
)
set TEE2=%~3
if "%TEE2%"=="" set TEE2=%~2
start "Thriwe 예약 - 아이디 1" cmd /k "%~dp0book_attach.bat" %~1 %~2 1
start "Thriwe 예약 - 아이디 2" cmd /k "%~dp0book_attach.bat" %~1 %TEE2% 2
echo 두 창에서 예약 스크립트를 시작했습니다. 각 창의 첫 줄에서 아이디/날짜/시간을 확인하세요.
