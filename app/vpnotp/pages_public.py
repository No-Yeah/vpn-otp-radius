"""로그인 전 화면: 관리자 로그인, 최초 관리자 등록, 관리자 초대 등록, 사용자 비밀번호 변경·초기화, 차단."""
import secrets
import time

from . import accounts, adminsvc, config, mailer, radclient, store, totp, util
from .errors import AppError
from .ui import HELP_BTN, field, h, inp, note, solo
from .util import e
from .web import SECURE, Resp, redirect, route, safe_next

_enroll = {}      # 등록 중인 OTP 시크릿 (브라우저 쿠키 → (시크릿, 만료))
_pwdone = {}      # 비밀번호를 바꾼 직후 로그인 테스트 허용 (쿠키 → (계정, 만료))


def _enroll_secret(ctx, key):
    tok = ctx.cookie("ven")
    v = _enroll.get(tok)
    if v and v[1] > time.time() and v[2] == key:
        return v[0]
    tok = secrets.token_urlsafe(18)
    sec = totp.new_secret()
    _enroll[tok] = (sec, time.time() + 1800, key)
    ctx.set_cookies.append("ven=%s; Path=/; HttpOnly%s; SameSite=Strict; Max-Age=1800" % (tok, SECURE))
    for k in [k for k, v in _enroll.items() if v[1] < time.time()]:
        _enroll.pop(k, None)
    return sec


def _enroll_box(secret, account):
    issuer = store.setting("issuer")
    uri = totp.uri(secret, account, issuer + " 관리")
    svg = mailer.qr_svg(uri)
    key = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return ('<h2%s>OTP 등록</h2><div class="enroll"><div class="qr">%s</div><div><p>휴대폰의 시간 기반(TOTP) OTP 앱으로 QR 을 찍거나, '
            '키를 직접 넣으세요 (시간 기반).</p><p class="key">키 <code>%s</code></p><p class="muted small">계정: %s</p></div></div>') % (
        h("h2_otp_enroll", "OTP 등록"), svg or '<p class="muted">QR 을 만들지 못했습니다(qrencode 없음). 키를 직접 넣으세요.</p>', e(key), e(account))


def denied_page(ctx):
    inner = ('<section class="panel token"><h1>접속 차단%s</h1><p%s>접속한 IP(<b>%s</b>)는 허용 대역이 아니라 화면을 열지 않았습니다. 이 시도는 기록에 남습니다.</p>'
             '<p class="muted">사내망(관리 화면은 관리부서 대역)에서 다시 열거나, 관리자에게 허용 IP 추가를 요청하세요.</p></section>') % (HELP_BTN, h("page_denied", "안내"), e(ctx.ip))
    return solo("접속 차단", inner, "page_denied")


def error_page(msg):
    return solo("오류", note("bad", "화면을 만드는 중 오류가 났습니다", msg, "다시 시도하고, 계속되면 서버에서 journalctl -u vpn-otp-web 를 확인하세요"), "")


def _closed(why_):
    inner = ('<section class="panel token"><h1>쓸 수 없는 링크%s</h1><p%s>%s</p><p class="muted">관리부서에 새 링크(메일 재발송)를 요청하세요.</p></section>') % (
        HELP_BTN, h("page_link_closed", "안내"), e(why_))
    return Resp(solo("쓸 수 없는 링크", inner, "page_link_closed"), 410)


# ---- 관리자 로그인 ---------------------------------------------------------------
@route("GET", r"/admin/login", "login")
def login_page(ctx):
    if not adminsvc.any_admin():
        return redirect("/setup")
    nxt = safe_next(ctx.arg("next"))
    inner = ('<section class="panel token"><h1>관리자 로그인%s</h1>'
             '<ol class="gate"><li class="gate-done"%s><span class="gate-n">1</span><p><strong>접속 IP 확인</strong> %s 허용 대역</p></li>'
             '<li class="gate-now"%s><span class="gate-n">2</span><p><strong>계정 확인</strong> 비밀번호 + OTP</p></li></ol>'
             '<form method="post" action="/admin/login" class="stack">%s<input type="hidden" name="next" value="%s">%s%s%s'
             '<button class="btn" type="submit"%s>로그인</button></form></section>') % (
        HELP_BTN, h("gate_ip", "절차"), e(ctx.ip), h("gate_auth", "절차"), ctx.csrf_input(), e(nxt),
        field("관리자 계정", inp("username", autocomplete="username", required="required", autofocus="autofocus"), "f_adm_user", "입력"),
        field("비밀번호", inp("password", typ="password", autocomplete="current-password", required="required"), "f_adm_pw", "입력"),
        field("OTP 6자리", inp("otp", inputmode="numeric", pattern="[0-9]{6}", maxlength="6", autocomplete="one-time-code", required="required", class_="lcd"), "f_adm_otp", "입력"),
        h("btn_login", "실행"))
    return solo("관리자 로그인", inner, "page_login", ctx)


@route("POST", r"/admin/login", "login")
def login_post(ctx):
    try:
        sid = adminsvc.login(ctx.arg("username").strip(), ctx.arg("password"), ctx.arg("otp"), ctx.ip, ctx.ua)
    except AppError as exc:
        return redirect("/admin/login", {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    from . import services
    r = adminsvc.session(sid, touch=False)
    services.apply_approved_on_login(r["admin_id"], r["sid_hash"])
    resp = redirect(safe_next(ctx.arg("next")))
    resp.headers.append(("Set-Cookie", "vs=%s; Path=/; HttpOnly%s; SameSite=Strict" % (sid, SECURE)))
    return resp


# ---- 최초 관리자 등록 ---------------------------------------------------------------
@route("GET", r"/setup", "setup")
def setup_page(ctx):
    if adminsvc.any_admin():
        return redirect("/admin/login")
    secret = _enroll_secret(ctx, "setup")
    inner = ('<section class="panel token token-wide"><h1>최초 웹 관리자 등록%s</h1>'
             '<p class="muted"%s>접속 IP %s 는 관리 화면 허용 대역입니다. 이 관리자는 관리 웹 전용이며 VPN 계정이 아닙니다.</p>'
             '<form method="post" action="/setup" class="stack">%s%s<div class="row2">%s%s</div>%s<div class="row2">%s%s</div>%s%s'
             '<button class="btn" type="submit"%s>등록하고 로그인 화면으로</button></form></section>') % (
        HELP_BTN, h("gate_ip", "절차"), e(ctx.ip), ctx.csrf_input(),
        field("설치 코드", inp("code", required="required", autocomplete="off", class_="lcd", placeholder="설치 마지막에 보인 코드"), "f_setup_code", "1. 설치 확인"),
        field("관리자 계정", inp("username", required="required", placeholder="예: admin.park"), "f_setup_user", "2. 관리자 정보"),
        field("이름", inp("name", required="required"), "f_setup_name", "2. 관리자 정보"),
        field("메일", inp("email", typ="email", required="required"), "f_setup_mail", "2. 관리자 정보"),
        field("비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), "f_setup_pw", "2. 관리자 정보"),
        field("비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")),
        _enroll_box(secret, "관리자"),
        field("앱의 OTP 6자리", inp("otp", inputmode="numeric", maxlength="6", required="required", class_="lcd"), "f_enroll_otp", "3. OTP 등록"),
        h("btn_setup", "3. OTP 등록"))
    return solo("최초 관리자 등록", inner, "page_setup", ctx)


@route("POST", r"/setup", "setup")
def setup_post(ctx):
    secret = _enroll_secret(ctx, "setup")
    try:
        adminsvc.create_first(ctx.arg("code"), ctx.arg("username").strip(), ctx.arg("name").strip(), ctx.arg("email").strip(),
                              ctx.arg("password"), ctx.arg("password2"), secret, ctx.arg("otp"), ctx.ip)
    except AppError as exc:
        return redirect("/setup", {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    _enroll.pop(ctx.cookie("ven"), None)
    return redirect("/admin/login", {"kind": "ok", "title": "최초 관리자를 등록했습니다", "cause": "", "fix": "방금 만든 계정, 비밀번호, OTP 로 로그인하세요"})


# ---- 관리자 초대·재등록 링크 -----------------------------------------------------------
@route("GET", r"/invite/([A-Za-z0-9_-]{20,80})", "setup")
def invite_page(ctx, tok):
    a, link = adminsvc.link_admin(tok)
    if not a:
        return _closed("이미 썼거나 기간(24시간)이 지난 관리자 등록 링크입니다.")
    secret = _enroll_secret(ctx, "inv:" + tok[:12])
    inner = ('<section class="panel token token-wide"><h1>웹 관리자 %s%s</h1><p class="muted">계정 <b>%s</b> (%s, %s). 비밀번호를 정하고 OTP 를 등록하세요.</p>'
             '<form method="post" action="/invite/%s" class="stack">%s<div class="row2">%s%s</div>%s%s<button class="btn" type="submit"%s>등록 완료</button></form></section>') % (
        "등록" if link["kind"] == "invite" else "재등록", HELP_BTN, e(a["username"]), e(a["name"]), e(adminsvc.ROLES.get(a["role"])), e(tok), ctx.csrf_input(),
        field("비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), "f_setup_pw", "1. 비밀번호"),
        field("비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")),
        _enroll_box(secret, a["username"]),
        field("앱의 OTP 6자리", inp("otp", inputmode="numeric", maxlength="6", required="required", class_="lcd"), "f_enroll_otp", "2. OTP 등록"),
        h("btn_invite_ok", "2. OTP 등록"))
    return solo("관리자 등록", inner, "page_invite", ctx)


@route("POST", r"/invite/([A-Za-z0-9_-]{20,80})", "setup")
def invite_post(ctx, tok):
    secret = _enroll_secret(ctx, "inv:" + tok[:12])
    try:
        adminsvc.complete_link(tok, ctx.arg("password"), ctx.arg("password2"), secret, ctx.arg("otp"), ctx.ip)
    except AppError as exc:
        return redirect("/invite/" + tok, {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    _enroll.pop(ctx.cookie("ven"), None)
    return redirect("/admin/login", {"kind": "ok", "title": "관리자 등록을 마쳤습니다", "cause": "", "fix": "로그인하세요"})


# ---- 사용자: 비밀번호 변경(메일 링크) ------------------------------------------------------
RULE_TXT = "2종류 이상 문자면 10자 이상, 3종류 이상이면 8자 이상. 계정 이름·초기 비밀번호는 쓸 수 없습니다."


@route("GET", r"/password/([A-Za-z0-9_-]{20,80})", "public")
def pw_page(ctx, tok):
    link, why_ = accounts.get_link(tok, ("setup", "change"))
    if not link:
        return _closed(why_ + ".")
    a = accounts.get(link["username"])
    inner = ('<section class="panel token"><h1>VPN 비밀번호 변경%s</h1><p class="muted">계정 <b>%s</b>. 현재 비밀번호와 OTP 로 본인을 확인한 뒤 새 비밀번호를 정합니다. '
             '이 링크는 한 번만 쓸 수 있습니다 (%s 까지).</p>'
             '<form method="post" action="/password/%s" class="stack">%s%s%s%s%s<button class="btn" type="submit"%s>비밀번호 바꾸기</button></form></section>') % (
        HELP_BTN, e(a["username"] if a else link["username"]), e(util.short_ts(link["expires"])), e(tok), ctx.csrf_input(),
        field("현재 비밀번호 (처음이면 안내받은 초기 비밀번호)", inp("current", typ="password", required="required", autocomplete="current-password"), "f_cur_pw", "1. 본인 확인"),
        field("OTP 6자리 (OTP 임시 중지 중이면 비움)", inp("otp", inputmode="numeric", maxlength="6", class_="lcd", autocomplete="one-time-code"), "f_user_otp", "1. 본인 확인"),
        field("새 비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), "f_user_newpw", "2. 새 비밀번호", hint=RULE_TXT),
        field("새 비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")),
        h("btn_pw_submit", "2. 새 비밀번호"))
    return solo("VPN 비밀번호 변경", inner, "page_pw", ctx)


def _set_done(ctx, username):
    tok = secrets.token_urlsafe(18)
    _pwdone[tok] = (username, time.time() + 600)
    for k in [k for k, v in _pwdone.items() if v[1] < time.time()]:
        _pwdone.pop(k, None)
    r = redirect("/password-done")
    r.headers.append(("Set-Cookie", "vpd=%s; Path=/; HttpOnly%s; SameSite=Strict; Max-Age=600" % (tok, SECURE)))
    return r


@route("POST", r"/password/([A-Za-z0-9_-]{20,80})", "public")
def pw_post(ctx, tok):
    try:
        a = accounts.use_change_link(tok, ctx.arg("current"), ctx.arg("otp"), ctx.arg("password"), ctx.arg("password2"), ctx.ip)
    except AppError as exc:
        return redirect("/password/" + tok, {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    return _set_done(ctx, a["username"])


@route("GET", r"/reset/([A-Za-z0-9_-]{20,80})", "public")
def reset_page(ctx, tok):
    link, why_ = accounts.get_link(tok, ("reset",))
    if not link:
        return _closed(why_ + ".")
    acc = accounts.get(link["username"])
    st = accounts.pw_state(acc)[0] if acc else "off"
    why_line = ("비밀번호 사용 기간이 지나 지금은 VPN 에 접속할 수 없습니다. 새 비밀번호를 정하면 바로 풀립니다." if acc and (acc["pw_expired"] or st == "expired")
                else "1회용 비밀번호 초기화 링크입니다.")
    inner = ('<section class="panel token"><h1>VPN 비밀번호 초기화%s</h1><p class="muted">계정 <b>%s</b>. %s '
             '현재 비밀번호 없이 휴대폰 OTP 로 본인을 확인합니다. 요청하거나 안내받은 적이 없으면 쓰지 말고 관리부서에 알리세요.</p>'
             '<form method="post" action="/reset/%s" class="stack">%s%s%s%s<button class="btn" type="submit"%s>비밀번호 새로 정하기</button></form></section>') % (
        HELP_BTN, e(link["username"]), e(why_line), e(tok), ctx.csrf_input(),
        field("OTP 6자리 (5번 틀리면 링크가 막힘)", inp("otp", inputmode="numeric", maxlength="6", required="required", class_="lcd", autocomplete="one-time-code"), "f_user_otp", "1. 본인 확인"),
        field("새 비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), "f_user_newpw", "2. 새 비밀번호", hint=RULE_TXT),
        field("새 비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")),
        h("btn_reset_submit", "2. 새 비밀번호"))
    return solo("VPN 비밀번호 초기화", inner, "page_reset", ctx)


@route("POST", r"/reset/([A-Za-z0-9_-]{20,80})", "public")
def reset_post(ctx, tok):
    try:
        a = accounts.use_reset_link(tok, ctx.arg("otp"), ctx.arg("password"), ctx.arg("password2"), ctx.ip)
    except AppError as exc:
        return redirect("/reset/" + tok, {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    return _set_done(ctx, a["username"])


@route("GET", r"/password-done", "public")
def done_page(ctx):
    v = _pwdone.get(ctx.cookie("vpd"))
    if not v or v[1] < time.time():
        return _closed("비밀번호 변경 완료 화면은 바꾼 뒤 10분 동안만 열립니다.")
    inner = ('<section class="panel token"><h1%s>비밀번호를 바꿨습니다%s</h1><p>새 비밀번호가 서버에 적용됐고, 링크는 이제 쓸 수 없습니다. '
             'VPN 에 접속할 때 비밀번호 칸에 <b>새 비밀번호 바로 뒤에 OTP 6자리</b>를 붙여 넣으세요.</p>'
             '<h2%s>로그인 테스트 (선택)</h2><p class="muted">VPN 장비와 같은 경로로 지금 로그인이 되는지 확인합니다.</p>'
             '<form method="post" action="/password-done" class="stack">%s%s%s<button class="btn" type="submit"%s>로그인 테스트</button></form></section>') % (
        h("page_pwdone", "안내"), HELP_BTN, h("h2_pw_test", "로그인 테스트"), ctx.csrf_input(),
        field("새 비밀번호", inp("password", typ="password", required="required"), "f_test_pw", "로그인 테스트"),
        field("OTP 6자리 (방금 쓴 숫자는 바뀐 뒤에)", inp("otp", inputmode="numeric", maxlength="6", class_="lcd"), "f_user_otp", "로그인 테스트"),
        h("btn_pw_test", "로그인 테스트"))
    return solo("비밀번호 변경 완료", inner, "page_pwdone", ctx)


@route("POST", r"/password-done", "public")
def done_post(ctx):
    v = _pwdone.get(ctx.cookie("vpd"))
    if not v or v[1] < time.time():
        return _closed("비밀번호 변경 완료 화면은 바꾼 뒤 10분 동안만 열립니다.")
    u = v[0]
    r = radclient.authenticate(u, ctx.arg("password") + ctx.arg("otp").strip(), accounts.local_secret(), host=config.RADIUS_HOST,
                               port=config.RADIUS_PORT, source=config.RADIUS_SOURCE, calling="user-test")
    store.log("web", "로그인 테스트(본인)", actor=u, ip=ctx.ip, target=u, result="ok" if r["result"] == "accept" else "fail")
    if r["result"] == "accept":
        return redirect("/password-done", {"kind": "ok", "title": "로그인 성공", "cause": "", "fix": "VPN 에 같은 방법(새 비밀번호 + OTP)으로 접속하세요"})
    return redirect("/password-done", {"kind": "bad", "title": "로그인 실패" if r["result"] == "reject" else "인증 서버 응답 없음",
                                       "cause": "새 비밀번호나 OTP 가 틀렸습니다" if r["result"] == "reject" else "잠시 뒤 다시 시도하세요",
                                       "fix": "같은 OTP 는 한 번만 쓸 수 있으니 앱 숫자가 바뀐 뒤 다시 시도하세요"})
