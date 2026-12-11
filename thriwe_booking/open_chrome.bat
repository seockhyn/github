@echo off
chcp 65001 >nul
rem 예약용 Chrome 열기. 이 Chrome 에서 직접 로그인한 뒤 book.py --attach 로 스크립트를 붙인다.
rem   open_chrome.bat      -> 첫 번째 아이디용 (포트 9222, 프로필 chrome_profile1)
rem   open_chrome.bat 2    -> 두 번째 아이디용 (포트 9223, 프로필 chrome_profile2)
cd /d %~dp0
set N=%1
if "%N%"=="" set N=1
set /a PORT=9221+%N%
start "" chrome --remote-debugging-port=%PORT% --user-data-dir="%~dp0chrome_profile%N%" https://emiratesnbdbenefits.thriwe.com/login
echo Chrome 을 열었습니다 (포트 %PORT%). 로그인한 뒤 아래처럼 실행하세요:
echo   py book.py --attach http://127.0.0.1:%PORT% --play-date YYYY-MM-DD --tee HH:MM
