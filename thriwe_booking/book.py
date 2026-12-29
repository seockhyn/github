"""Thriwe (Emirates NBD) 골프 자동 예약 스크립트.

아부다비(Asia/Dubai) 자정에 열리는 2주 뒤 골프 예약을 자동으로 진행한다.
사이트의 실제 화면 요소(selector)는 config.toml 의 steps 로 정의한다.

사용법:
    python book.py --config config.toml --dry-run   # 결제 직전까지만 진행
    python book.py --config config.toml             # 실제 예약
    python book.py --config config.toml --now       # 자정 대기 없이 즉시 실행(테스트)
"""
import argparse
import datetime as dt
import email.utils
import os
import re
import sys
import time
import tomllib
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
# 아이디(설정 파일)별 구분자: --env .env -> '' , --env .env2 -> '_env2'
# 잠금/완료 표시/스크린샷 이름에 붙여 여러 아이디를 동시에 돌릴 수 있게 한다
ACCOUNT_SUFFIX = ''

# 작업 스케줄러 등으로 출력을 파일로 보내면 Windows 기본 인코딩(cp1252 등)에서 한글 로그가 깨지며 중단됨 -> UTF-8 고정
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

# 로그에 값을 그대로 찍으면 안 되는 변수
SENSITIVE_VARS = {'password', 'card_number', 'card_expiry', 'card_cvv', 'card_name',
                  'card_middle', 'card_exp_month', 'card_exp_year'}
ENV_VARS = {
    'email': 'THRIWE_EMAIL',
    'password': 'THRIWE_PASSWORD',
    'card_number': 'CARD_NUMBER',
    'card_expiry': 'CARD_EXPIRY',
    'card_cvv': 'CARD_CVV',
    'card_name': 'CARD_NAME',
}


class NoRetryError(RuntimeError):
    """다시 시도해도 소용없거나 위험한 오류 (예: 이미 진행 중인 예약)"""


def log(msg):
    print(f'[{dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]}] {msg}', flush=True)


def acquire_single_instance_lock(path):
    """같은 PC 에서 두 개가 동시에 돌며 중복 예약하는 것을 막는다 (프로세스가 끝나면 자동 해제)."""
    handle = open(path, 'a+')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def alert_sound():
    """사람이 봐야 할 때 경고음 (Windows 는 삐 소리 3번, 그 외는 터미널 벨)."""
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1500, 400)
            time.sleep(0.15)
    except (ImportError, RuntimeError):
        print('\a', end='', flush=True)


def load_dotenv(path):
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def server_clock_offset(url):
    """사이트 응답의 Date 헤더로 (서버시간 - 로컬시간) 초 단위 오차를 구한다."""
    try:
        req = urllib.request.Request(url, method='HEAD')
        start = time.time()
        with urllib.request.urlopen(req, timeout=10) as res:
            header = res.headers.get('Date')
        end = time.time()
        if not header:
            return 0.0
        server = email.utils.parsedate_to_datetime(header).timestamp()
        # Date 헤더는 초 단위로 버림되므로 0.5초 보정
        return server + 0.5 - (start + end) / 2
    except Exception as e:  # noqa: BLE001 - 오차 측정 실패 시 로컬 시간 사용
        log(f'서버 시간 확인 실패, 로컬 시간을 사용합니다: {e}')
        return 0.0


def next_open_time(schedule_cfg, now=None):
    tz = ZoneInfo(schedule_cfg.get('timezone', 'Asia/Dubai'))
    now = now or dt.datetime.now(tz)
    hh, mm, ss = (int(x) for x in schedule_cfg.get('open_time', '00:00:00').split(':'))
    target = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    # 오픈 직후 몇 분 안에 실행했다면 다음 날이 아니라 방금 열린 회차를 노린다
    grace = dt.timedelta(minutes=float(schedule_cfg.get('late_grace_minutes', 10)))
    if target + grace <= now:
        target += dt.timedelta(days=1)
    return target


def build_vars(cfg, open_at):
    sched = cfg['schedule']
    play_date = open_at.date() + dt.timedelta(days=int(sched.get('days_ahead', 14)))
    variables = {key: os.environ.get(env, '') for key, env in ENV_VARS.items()}
    # 결제 화면: 카드번호 앞 6자리/뒤 4자리는 미리 채워져 있어 가운데만 입력, 유효기간은 MM / YY 칸이 따로 있음
    digits = re.sub(r'\D', '', variables['card_number'])
    variables['card_middle'] = digits[6:-4] if len(digits) > 10 else ''
    exp = re.findall(r'\d+', variables['card_expiry'])
    variables['card_exp_month'] = exp[0].zfill(2) if exp else ''
    variables['card_exp_year'] = exp[1][-2:] if len(exp) > 1 else ''
    variables['play_date'] = play_date.strftime(sched.get('date_format', '%Y-%m-%d'))
    variables['play_day'] = str(play_date.day)
    # 달력(react-datepicker)의 날짜 이름 형식: "Thursday, October 22nd, 2026"
    variables['play_month_abbr'] = play_date.strftime('%b')   # 달력 월 선택 상자: Nov, Dec ...
    variables['play_year'] = str(play_date.year)
    variables['play_date_label'] = (f'{play_date:%A}, {play_date:%B} {ordinal(play_date.day)}, '
                                    f'{play_date.year}')
    variables.update({k: str(v) for k, v in cfg.get('vars', {}).items()})
    return variables


def parse_tee(text):
    """'07:30', '14:10', '8:10AM' -> tee_hour/tee_minute/tee_ampm (12시간제, 두 자리)"""
    m = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])?\s*', text)
    if not m:
        sys.exit(f'--tee 형식이 잘못됐습니다: {text} (예: 07:30, 14:10, 8:10AM)')
    hour, minute, ampm = int(m.group(1)), m.group(2), m.group(3)
    if ampm:
        ampm = ampm.upper()
    else:
        if hour > 23:
            sys.exit(f'--tee 시간이 잘못됐습니다: {text}')
        ampm = 'PM' if hour >= 12 else 'AM'
        hour = hour % 12 or 12
    if not 1 <= hour <= 12:
        sys.exit(f'--tee 시간이 잘못됐습니다: {text}')
    return {'tee_hour': f'{hour:02d}', 'tee_minute': minute, 'tee_ampm': ampm}


def ordinal(n):
    suffix = 'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


def render(value, variables):
    if value is None:
        return None
    return str(value).format(**variables)


def describe(step, variables):
    text = step['action']
    if 'selector' in step:
        text += f' {render(step["selector"], variables)}'
    if 'selectors' in step:
        text += f' {[render(s, variables) for s in step["selectors"]]}'
    if 'value' in step:
        hidden = any('{' + k + '}' in str(step['value']) for k in SENSITIVE_VARS)
        text += ' = ****' if hidden else f' = {render(step["value"], variables)}'
    return text


class Runner:
    def __init__(self, page, cfg, variables, open_at, clock_offset, dry_run, shot_dir, manual_login=False):
        self.page = page
        self.manual_login = manual_login
        self.cfg = cfg
        self.vars = variables
        self.open_at = open_at
        self.clock_offset = clock_offset
        self.dry_run = dry_run
        self.shot_dir = shot_dir
        self.timeout_ms = int(cfg.get('browser', {}).get('timeout_ms', 15000))
        # commit=true 단계(결제 진행)를 지나면 처음부터 다시 시도하지 않음 (중복 결제 방지)
        self.committed = False

    def screenshot(self, name):
        path = self.shot_dir / f'{dt.datetime.now():%Y%m%d_%H%M%S}{ACCOUNT_SUFFIX}_{name}.png'
        try:
            self.page.screenshot(path=str(path), full_page=True)
            log(f'스크린샷 저장: {path}')
        except PlaywrightError as e:
            log(f'스크린샷 실패: {e}')

    # ----- 반자동(--manual-login): 사람이 직접 로그인 -----
    GOLF_ACCESS = 'role=heading[name="Golf Access"]'
    LOGIN_BOX = 'role=textbox[name=/Enter your registered email/i]'

    def site_url(self, path):
        return self.cfg['site']['base_url'].rstrip('/') + path

    def logged_in(self, timeout_ms=20000):
        try:
            self.page.locator(self.GOLF_ACCESS).first.wait_for(timeout=timeout_ms)
            return True
        except PlaywrightError:
            return False

    def wait_for_manual_login(self, expired=False):
        """이미 로그인돼 있으면 그대로, 아니면 로그인 화면을 열고 사람이 로그인할 때까지 기다린다.
        기다리던 중 풀렸거나(expired) 오픈이 30분 안으로 다가오면 로그인할 때까지 10초마다 경고음을 낸다.
        오픈 후 10분이 지나면 중단한다 (한참 뒤에 로그인했을 때 뜻밖의 예약/결제가 되지 않게)."""
        self.page.goto(self.site_url('/dashboard'), wait_until='domcontentloaded')
        if self.logged_in(8000):
            log('로그인 상태 확인')
            return
        # 사이트가 이미 로그인 화면으로 보냈으면 그대로 둔다 (입력 중인 내용이 지워지지 않게)
        if not self.page.locator(self.LOGIN_BOX).first.is_visible():
            self.page.goto(self.site_url('/login'), wait_until='domcontentloaded')
        log('>>> 열린 브라우저에서 직접 로그인하세요. 메인 화면(Golf Access)이 보이면 자동으로 이어서 진행합니다.')
        while True:
            remaining = self.open_at.timestamp() - (time.time() + self.clock_offset)
            if remaining < -600:
                raise NoRetryError('로그인되지 않은 채 오픈 시각에서 10분이 지나 중단합니다. 필요하면 직접 예약하세요.')
            if expired or remaining < 1800:
                alert_sound()
            try:
                self.page.locator(self.GOLF_ACCESS).first.wait_for(timeout=10000)
                break
            except PlaywrightTimeout:
                continue
        log('로그인 확인')

    def keepalive(self):
        """대기 중 로그인이 유지되는지 확인 (새로고침). 끊겼으면 다시 로그인을 기다린다."""
        self.page.reload(wait_until='domcontentloaded')
        if self.logged_in():
            log('로그인 유지 확인')
            return
        log('!!! 로그인이 풀렸습니다. 다시 로그인해 주세요. (로그인할 때까지 경고음이 울립니다)')
        self.page.bring_to_front()
        self.wait_for_manual_login(expired=True)

    def wait_until_open(self, step):
        early = float(step.get('early_seconds', 0))
        target = self.open_at.timestamp() - early
        log(f'예약 오픈 대기: {self.open_at.isoformat()} (서버 오차 {self.clock_offset:+.2f}s)')
        keepalive_sec = float(self.cfg.get('browser', {}).get('keepalive_minutes', 10)) * 60
        keepalive_stop = float(self.cfg.get('browser', {}).get('keepalive_stop_seconds', 180))
        next_keepalive = time.time() + keepalive_sec
        if self.manual_login and target - time.time() > 90 * 60:
            log('주의: 로그인은 약 2시간 뒤 풀린 적이 있습니다. 오픈 전에 풀리면 경고음이 울리니 다시 로그인해 주세요.')
        while True:
            remaining = target - (time.time() + self.clock_offset)
            if remaining <= 0:
                break
            # 반자동: 오픈 3분 전까지는 주기적으로 로그인 유지 확인
            if self.manual_login and time.time() >= next_keepalive and remaining > keepalive_stop:
                self.keepalive()
                next_keepalive = time.time() + keepalive_sec
                continue
            if remaining > 30:
                # 대기 중 세션이 끊기지 않도록 주기적으로 페이지를 깨운다
                chunk = min(remaining - 30, 60)
                if self.manual_login:
                    chunk = min(chunk, max(1, next_keepalive - time.time()))
                self.page.wait_for_timeout(chunk * 1000)
            else:
                time.sleep(min(remaining, 0.05))
        log('오픈 시각 도달')

    def wait_next_page(self, step, target):
        """클릭 후 until 요소가 보일 때까지 기다린다.
        same_page 요소가 아직 보이면(클릭이 무시돼 화면이 그대로면) 다시 클릭한다.
        화면이 이미 바뀌는 중이면 다시 누르지 않는다 (Next 는 화면마다 이름이 같아 화면을 건너뛸 수 있음)."""
        # until 은 하나 또는 목록 (목록이면 그중 하나라도 보이면 다음 화면으로 판단)
        targets = step['until'] if isinstance(step['until'], list) else [step['until']]
        until = self.page.locator(render(targets[0], self.vars))
        for other in targets[1:]:
            until = until.or_(self.page.locator(render(other, self.vars)))
        until = until.first
        same_page = render(step.get('same_page'), self.vars)
        deadline = time.time() + int(step.get('until_timeout_ms', 15000)) / 1000
        fail_if = render(step.get('fail_if'), self.vars)
        while True:
            try:
                until.wait_for(timeout=2000)
                return
            except PlaywrightError:
                # fail_if: 사이트 오류 문구가 보이면 다시 누르지 않고 바로 중단
                if fail_if and self.page.locator(fail_if).first.is_visible():
                    raise NoRetryError(f'사이트 오류: {self.page.locator(fail_if).first.inner_text().strip()}')
                if time.time() > deadline:
                    raise
                # 버튼이 비활성화(처리 중)거나 로딩 화면이 가리고 있으면 다시 누르지 않고 계속 기다림
                try:
                    stuck = (same_page and self.page.locator(same_page).first.is_visible()
                             and target.is_visible() and target.is_enabled())
                except PlaywrightError:
                    stuck = False  # 페이지 이동 중
                if stuck:
                    log('  화면이 넘어가지 않아 다시 클릭')
                    try:
                        target.click(timeout=2000)
                    except PlaywrightError:
                        pass

    def do(self, step, timeout_ms=None):
        action = step['action']
        timeout = timeout_ms or step.get('timeout_ms') or self.timeout_ms
        page = self.page
        selector = render(step.get('selector'), self.vars)
        value = render(step.get('value'), self.vars)

        if action == 'goto':
            page.goto(render(step['url'], self.vars), wait_until=step.get('wait_until', 'domcontentloaded'))
        elif action == 'reload':
            page.reload(wait_until=step.get('wait_until', 'domcontentloaded'))
        elif action == 'fill':
            loc = page.locator(selector).first
            loc.fill(value, timeout=timeout)
            if step.get('press'):
                loc.press(step['press'])
            # 페이지가 다시 그려지며 입력값이 지워지는 경우가 있어 확인 후 재시도
            if step.get('verify', True):
                page.wait_for_timeout(int(step.get('verify_after_ms', 300)))
            if step.get('verify', True) and loc.input_value(timeout=timeout) != value:
                raise PlaywrightError('입력값이 유지되지 않았습니다')
        elif action == 'type':
            page.locator(selector).first.press_sequentially(value, delay=int(step.get('delay_ms', 30)),
                                                           timeout=timeout)
        elif action == 'click':
            target = page.locator(selector).first
            target.click(timeout=timeout, force=bool(step.get('force')))
            if step.get('until'):
                self.wait_next_page(step, target)
        elif action == 'select':
            page.locator(selector).first.select_option(value, timeout=timeout)
        elif action == 'check':
            # force: 디자인용 라벨이 덮고 있어도 체크 (이미 체크돼 있으면 아무것도 안 함)
            page.locator(selector).first.check(timeout=timeout, force=bool(step.get('force')))
        elif action == 'press':
            page.keyboard.press(value)
        elif action == 'wait_for':
            page.locator(selector).first.wait_for(state=step.get('state', 'visible'), timeout=timeout)
        elif action == 'click_first_available':
            # 선호 순서대로 나열한 후보 중 화면에 있는 첫 번째를 클릭 (예: 티타임)
            for candidate in step['selectors']:
                loc = page.locator(render(candidate, self.vars)).first
                if loc.count() and loc.is_visible() and loc.is_enabled():
                    loc.click(timeout=timeout)
                    log(f'  선택됨: {render(candidate, self.vars)}')
                    return
            raise PlaywrightError('선택 가능한 후보가 없습니다')
        elif action == 'assert_checked':
            # 후보 중 하나라도 체크돼 있으면 통과 (예: 원하는 골프장이 실제로 선택됐는지 확인)
            for candidate in step['selectors']:
                loc = page.locator(render(candidate, self.vars)).first
                if loc.count() and loc.is_checked():
                    return
            raise PlaywrightError('선택이 확인되지 않았습니다')
        elif action == 'wait_until_open':
            self.wait_until_open(step)
        elif action == 'pause':
            # 3D Secure OTP 등 사람이 직접 처리해야 하는 단계
            log(f'  수동 처리 대기: {step.get("message", "")}')
            if selector:
                page.locator(selector).first.wait_for(timeout=int(step.get('timeout_ms', 300000)))
            else:
                page.wait_for_timeout(int(step.get('timeout_ms', 60000)))
        elif action == 'screenshot':
            self.screenshot(step.get('name', 'step'))
        elif action == 'sleep':
            page.wait_for_timeout(int(step.get('ms', 500)))
        else:
            raise ValueError(f'알 수 없는 action: {action}')

    def run_step(self, idx, step):
        label = f'[{idx}] {describe(step, self.vars)}'
        # only_if_missing: 해당 요소가 이미 화면에 있으면 이 단계는 건너뜀 (예: 다음 달 버튼)
        if step.get('only_if_missing'):
            if self.page.locator(render(step['only_if_missing'], self.vars)).count():
                log(f'{label}  -> 이미 있음, 건너뜀')
                return True
        # skip_if_empty: 값이 비어 있으면 건너뜀 (예: CVV 를 .env 에 저장하지 않은 경우 직접 입력)
        if 'skip_if_empty' in step and not render(step['skip_if_empty'], self.vars):
            log(f'{label}  -> 값이 없어 건너뜀')
            return True
        # unless_checked: 후보 중 하나가 이미 체크돼 있으면 건너뜀 (불필요한 대기 방지)
        for candidate in step.get('unless_checked', []):
            loc = self.page.locator(render(candidate, self.vars)).first
            if loc.count() and loc.is_checked():
                log(f'{label}  -> 이미 선택됨, 건너뜀')
                return True
        if step.get('final') and self.dry_run:
            log(f'{label}  -> dry-run 이라 실행하지 않음')
            # 누르지는 않되, 실제 실행 때 누를 대상이 화면에서 찾아지는지 확인
            if step.get('selector'):
                try:
                    self.page.locator(render(step['selector'], self.vars)).first.wait_for(timeout=5000)
                    log('  확인: 실제 실행 때 누를 버튼을 찾았습니다')
                except PlaywrightError:
                    log('  경고: 실제 실행 때 누를 버튼을 찾지 못했습니다 (selector 확인 필요)')
            return False
        retry_seconds = float(step.get('retry_seconds', 0))
        deadline = time.time() + retry_seconds
        # 재시도 단계는 한 번 시도할 때 오래 기다리지 않는다
        attempt_timeout = int(step.get('attempt_timeout_ms', 1500)) if retry_seconds else None
        if step.get('optional') and not retry_seconds:
            attempt_timeout = int(step.get('attempt_timeout_ms', 3000))
        log(label)
        if step.get('commit') or step.get('final'):
            self.committed = True  # 누르는 순간부터는 결과와 상관없이 다시 시도하지 않음
        while True:
            try:
                self.do(step, attempt_timeout)
                return True
            except PlaywrightError as e:
                if time.time() < deadline:
                    if step.get('reload_on_retry'):
                        self.page.reload(wait_until='domcontentloaded')
                    else:
                        self.page.wait_for_timeout(int(step.get('retry_interval_ms', 300)))
                    continue
                if step.get('optional'):
                    log(f'  (optional) 건너뜀: {e.message.splitlines()[0]}')
                    return True
                raise

    def run(self, steps):
        if self.manual_login:
            self.wait_for_manual_login()
        for idx, step in enumerate(steps, 1):
            if self.manual_login and step.get('login'):
                continue
            if self.run_step(idx, step) is False:
                self.dry_run_cleanup()
                return False
        return True

    def dry_run_cleanup(self):
        """dry-run 으로 멈추거나 실패한 뒤 정리 (예: 결제 취소 -> 'booking in progress' 로 10분 막히는 것 방지)"""
        if not self.dry_run:
            return
        # 취소 시 브라우저 확인 창(confirm)이 뜨면 '확인' (기본값은 '취소'라 결제 취소가 안 됨)
        self.page.once('dialog', lambda dialog: dialog.accept())
        for idx, cleanup in enumerate(self.cfg.get('dry_run_cleanup', []), 1):
            try:
                self.run_step(f'정리 {idx}', cleanup)
            except Exception as e:  # noqa: BLE001 - 정리 실패는 원래 결과에 영향 주지 않음
                log(f'  정리 실패: {e}')


def add_dismiss_handlers(page, popups, variables):
    """언제 뜰지 모르는 안내 팝업이 클릭을 가로막으면 자동으로 닫는다."""
    def make_handler(name):
        def handler(locator):
            log(f'  팝업 닫기: {name}')
            locator.first.click()
        return handler

    for popup in popups:
        target = render(popup['selector'], variables)
        page.add_locator_handler(page.locator(target), make_handler(popup.get('name', target)))


def mark_done(ok, args, done_marker):
    """예약 성공을 기록해, 재부팅 등으로 다시 실행돼도 같은 날짜를 또 예약하지 않게 한다."""
    if ok and not args.dry_run and done_marker:
        done_marker.write_text(dt.datetime.now().isoformat(), encoding='utf-8')
        log(f'예약 완료 기록: {done_marker.name}')


def main():
    parser = argparse.ArgumentParser(description='Thriwe 골프 자동 예약')
    parser.add_argument('--config', default=str(BASE_DIR / 'config.toml'))
    parser.add_argument('--env', default=str(BASE_DIR / '.env'))
    parser.add_argument('--dry-run', action='store_true', help='final=true 단계(결제 확정)는 실행하지 않음')
    parser.add_argument('--now', action='store_true', help='오픈 시각을 기다리지 않고 바로 진행(테스트용)')
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--tee', help='티타임 지정. 예) 07:30, 14:10, 8:10AM (config 의 tee_* 값 대신 사용)')
    parser.add_argument('--days-ahead', type=int, help='오픈 날짜 기준 며칠 뒤를 예약할지 (config 값 대신 사용)')
    parser.add_argument('--course', help='골프장 이름 일부. 예) "Sharjah Golf & Shooting Club" (config 의 course 대신 사용)')
    parser.add_argument('--start-at', help='이 시각(아부다비)까지 기다렸다가 브라우저를 열고 시작. 예) 23:55 '
                                           '(작업 스케줄러 없이 자기 전에 미리 실행해 둘 때)')
    parser.add_argument('--open-at', help='오픈 시각을 임의로 지정해 대기까지 테스트. 예) 13:30 (아부다비 시간)')
    parser.add_argument('--retries', type=int, help='실패 시 로그인부터 다시 시도할 횟수 (결제 진행 전 실패만, 기본 2)')
    parser.add_argument('--play-date', help='예약할 골프 날짜. 예) 2026-10-28 -> 오픈일(15일 전) 자정 5분 전까지 기다렸다가 예약 '
                                            '(여행 중 등 미리 걸어 둘 때)')
    parser.add_argument('--attach', nargs='?', const='http://127.0.0.1:9222', metavar='URL',
                        help='사용자가 직접 연 일반 Chrome(원격 디버깅 포트 9222)에 접속해 로그인 이후 단계를 자동 진행. '
                             '로그인은 그 Chrome 에서 사람이 하며, 반자동(--manual-login)을 함께 켠 것으로 동작')
    parser.add_argument('--manual-login', action='store_true',
                        help='반자동: 브라우저를 열어 두고 사람이 직접 로그인하면, 나머지(자정 대기~결제)를 자동 진행')
    parser.add_argument('--region', help='골프장 화면에서 먼저 고를 지역 라디오. 예) Sharjah (기본 지역이면 생략)')
    args = parser.parse_args()

    global ACCOUNT_SUFFIX
    env_name = Path(args.env).name
    if env_name != '.env':
        ACCOUNT_SUFFIX = '_' + (re.sub(r'[^0-9A-Za-z]+', '_', env_name).strip('_') or 'account')
    if args.attach:
        args.manual_login = True  # 로그인은 항상 사람이 함
    load_dotenv(Path(args.env))
    with open(args.config, 'rb') as f:
        cfg = tomllib.load(f)

    sched = cfg['schedule']
    tz = ZoneInfo(sched.get('timezone', 'Asia/Dubai'))
    if args.open_at:
        if not re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', args.open_at):
            sys.exit(f'--open-at 형식이 잘못됐습니다: {args.open_at} (예: 13:30)')
        sched['open_time'] = args.open_at if args.open_at.count(':') == 2 else args.open_at + ':00'
        sched['late_grace_minutes'] = 0
    if args.days_ahead is not None:
        sched['days_ahead'] = args.days_ahead
    open_at = dt.datetime.now(tz) if args.now else next_open_time(sched)
    done_marker = None
    if args.play_date:
        # 골프 날짜로부터 오픈 시각 역산: (골프 날짜 - days_ahead) 의 open_time
        try:
            play_date = dt.date.fromisoformat(args.play_date)
        except ValueError:
            sys.exit(f'--play-date 형식이 잘못됐습니다: {args.play_date} (예: 2026-10-28)')
        hh, mm, ss = (int(x) for x in sched.get('open_time', '00:00:00').split(':'))
        open_date = play_date - dt.timedelta(days=int(sched.get('days_ahead', 14)))
        open_at = dt.datetime(open_date.year, open_date.month, open_date.day, hh, mm, ss, tzinfo=tz)
        if dt.datetime.now(tz) > open_at + dt.timedelta(minutes=10):
            sys.exit(f'오픈 시각({open_at:%Y-%m-%d %H:%M})이 이미 지났습니다. 날짜를 확인하세요.')
        done_marker = BASE_DIR / f'booked_{play_date.isoformat()}{ACCOUNT_SUFFIX}.done'
        if done_marker.exists() and not args.dry_run:
            sys.exit(f'{play_date} 예약은 이미 완료됐습니다 ({done_marker.name}). 다시 하려면 이 파일을 지우세요.')
    if args.tee:
        cfg.setdefault('vars', {}).update(parse_tee(args.tee))
    if args.course:
        cfg.setdefault('vars', {})['course'] = args.course
    if args.region is not None:
        cfg.setdefault('vars', {})['region'] = args.region
    cfg.setdefault('vars', {}).setdefault('region', '')
    variables = build_vars(cfg, open_at)

    missing = [ENV_VARS[k] for k in ('email', 'password') if not variables[k]]
    if missing and not args.manual_login:
        sys.exit(f'환경변수가 없습니다: {", ".join(missing)} (.env 파일 확인)')

    offset = 0.0 if args.now else server_clock_offset(cfg['site']['base_url'])
    tee = f'{variables.get("tee_hour", "?")}:{variables.get("tee_minute", "?")} {variables.get("tee_ampm", "")}'
    region = f'{variables["region"]} / ' if variables.get('region') else ''
    log(f'아이디 설정: {env_name} / 오픈 시각 {open_at.isoformat()} / {region}골프장 {variables.get("course", "?")} / 예약 날짜 {variables["play_date"]} '
        f'/ 티타임 {tee} / dry-run={args.dry_run}')

    lock = acquire_single_instance_lock(BASE_DIR / f'book{ACCOUNT_SUFFIX}.lock')
    if lock is None:
        sys.exit(f'이미 다른 창에서 같은 아이디({env_name})로 예약 스크립트가 실행 중입니다 (중복 예약 방지로 종료)')

    start = None
    if args.play_date and not args.start_at and not args.manual_login:
        start = open_at - dt.timedelta(minutes=int(sched.get('start_before_minutes', 5)))
    elif args.start_at:
        if not re.fullmatch(r'\d{1,2}:\d{2}', args.start_at):
            sys.exit(f'--start-at 형식이 잘못됐습니다: {args.start_at} (예: 23:55)')
        hh, mm = (int(x) for x in args.start_at.split(':'))
        now = dt.datetime.now(tz)
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start < now - dt.timedelta(minutes=1):
            start += dt.timedelta(days=1)
        if start > open_at:
            sys.exit(f'--start-at({start:%H:%M})이 오픈 시각({open_at:%m-%d %H:%M})보다 늦습니다')
    if start and start > dt.datetime.now(tz):
        log(f'{start:%Y-%m-%d %H:%M} (아부다비) 까지 기다렸다가 시작합니다 (이 창을 닫지 마세요)')
        while (remaining := start.timestamp() - time.time()) > 0:
            time.sleep(min(remaining, 30))
        log('시작')
        if not args.now:
            # 오래 기다린 뒤에는 PC 시계가 틀어졌을 수 있어 서버 시간 오차를 다시 잰다
            offset = server_clock_offset(cfg['site']['base_url'])
            log(f'서버 시간 오차 다시 측정: {offset:+.2f}s')

    shot_dir = BASE_DIR / 'screenshots'
    shot_dir.mkdir(exist_ok=True)
    state_file = BASE_DIR / 'auth_state.json'
    browser_cfg = cfg.get('browser', {})

    retries = args.retries if args.retries is not None else int(browser_cfg.get('retries', 2))

    with sync_playwright() as p:
        if args.attach:
            try:
                browser = p.chromium.connect_over_cdp(args.attach)
            except PlaywrightError as e:
                sys.exit(f'열어 둔 Chrome({args.attach})에 접속하지 못했습니다. open_chrome.bat 으로 먼저 Chrome 을 열어 로그인한 뒤 '
                         f'다시 실행하세요.\n{e.message.splitlines()[0]}')
            log(f'열어 둔 Chrome 에 접속했습니다: {args.attach}')
        else:
            browser = p.chromium.launch(headless=args.headless or browser_cfg.get('headless', False),
                                        channel=browser_cfg.get('channel') or None)
        context = None
        for attempt in range(retries + 1):
            if attempt:
                log(f'===== 처음부터 다시 시도 ({attempt}/{retries}) =====')
            # 시도마다 새 브라우저 세션 (세션 만료/화면 꼬임 등에서 깨끗하게 다시 시작).
            # 반자동은 사람이 한 로그인을 유지해야 하므로 세션을 계속 쓰고 새 탭만 연다.
            if args.attach:
                # 사용자가 연 Chrome 의 기본 창(로그인된 세션)을 그대로 쓴다
                context = browser.contexts[0] if browser.contexts else browser.new_context()
            elif context is None or not args.manual_login:
                context = browser.new_context(
                    storage_state=str(state_file) if state_file.exists() and browser_cfg.get('reuse_login') else None,
                    timezone_id=sched.get('timezone', 'Asia/Dubai'),
                    viewport={'width': 1366, 'height': 900},
                )
            page = context.new_page()
            add_dismiss_handlers(page, cfg.get('dismiss', []), variables)
            runner = Runner(page, cfg, variables, open_at, offset, args.dry_run, shot_dir, args.manual_login)
            ok, failed, retry = False, False, False
            try:
                ok = runner.run(cfg['steps'])
                if not args.attach:
                    context.storage_state(path=str(state_file))
                log('완료' if ok else 'dry-run 종료 (결제 확정 직전에서 멈춤)')
            except Exception as e:  # noqa: BLE001 - 실패 원인을 스크린샷으로 남긴다
                failed = True
                log(f'실패: {e}')
                runner.screenshot('error')
                runner.dry_run_cleanup()
                retry = (attempt < retries and not runner.committed and not isinstance(e, NoRetryError))
                if not retry and runner.committed:
                    log('결제 단계 이후의 실패라 다시 시도하지 않습니다 (예약/결제 상태를 직접 확인하세요)')
            if retry:
                try:
                    (page if args.manual_login else context).close()
                except PlaywrightError:
                    pass
                continue
            runner.screenshot('final')
            mark_done(ok, args, done_marker)
            try:
                if browser_cfg.get('keep_open_seconds') and not args.attach:
                    page.wait_for_timeout(int(browser_cfg['keep_open_seconds']) * 1000)
                if not args.attach:
                    browser.close()   # 사용자가 연 Chrome 은 닫지 않고 그대로 둔다
            except PlaywrightError:
                pass  # 열어 둔 브라우저를 사용자가 먼저 닫은 경우
            break
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
