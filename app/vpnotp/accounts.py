"""VPN 계정: 만들기, 비밀번호, OTP, 임시 중지, 삭제, 메일·링크, 로그인 테스트, 파일로 추가."""
import datetime
import json
import os
import time

from . import config, hclient, importer, mailer, radclient, store, totp, util
from .errors import AppError


def initial_password():
    try:
        with open(config.INITIAL_PW_FILE) as fh:
            return fh.read().rstrip("\n")
    except OSError:
        return ""


def set_initial_password(pw):
    os.makedirs(os.path.dirname(config.INITIAL_PW_FILE), exist_ok=True)
    tmp = config.INITIAL_PW_FILE + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(pw + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, config.INITIAL_PW_FILE)


def local_secret():
    try:
        with open(config.LOCAL_SECRET_FILE) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def get(username):
    return store.q1("SELECT * FROM accounts WHERE username=?", (username,))


def all_accounts():
    return store.q("SELECT * FROM accounts ORDER BY username")


def online_counts():
    out = {}
    for r in store.q("SELECT username, COUNT(*) n FROM vpn_sessions WHERE stopped IS NULL GROUP BY username"):
        out[r["username"]] = r["n"]
    return out


# ---- 비밀번호 사용 기간 -----------------------------------------------------------
def pw_base(a):
    """사용 기간을 세는 시작: 마지막 비밀번호 변경, 없으면 계정을 만든 날."""
    return a["pw_changed_at"] or a["created_at"] or ""


DAYS_PER_MONTH = 30   # 1개월 = 30일 (3개월 = 90일). 서버 /etc/shadow 최대 사용 일수와 같은 값을 쓴다


def pw_days(s=None):
    s = s or store.settings_all()
    return int(s.get("pw_max_months") or 0) * DAYS_PER_MONTH


def shadow_policy(s=None):
    """/etc/shadow 에 넣을 (최대 사용 일수, 경고 일수). 정책을 끄면 (0 → 도우미가 99999 = 기한 없음)."""
    s = s or store.settings_all()
    return pw_days(s), int(s.get("pw_notice_days") or 14)


def pw_state(a, s=None):
    """(상태 off|ok|soon|expired, 막히는 시각 datetime, 남은 일수)
    서버 pam_unix 와 똑같이 센다: 마지막 변경일(UTC 날짜 수) + 최대 사용 일수 를 넘긴 날부터 막힘."""
    s = s or store.settings_all()
    days = pw_days(s)
    base = util.parse_ts(pw_base(a))
    if not days or not base:
        return "off", None, None
    base_day = int(time.mktime(base.timetuple()) // 86400)
    due = datetime.datetime.fromtimestamp((base_day + days + 1) * 86400)
    now = util.now()
    left = (due.date() - now.date()).days
    if due <= now:
        return "expired", due, left
    if left <= int(s.get("pw_notice_days") or 14):
        return "soon", due, left
    return "ok", due, left


# ---- 장기 미사용 -----------------------------------------------------------------
def idle_state(a, s=None):
    """(오래 안 씀, 지난 일수, 마지막 VPN 접속 문자열 또는 None).
    세는 시작: 마지막 VPN 접속 성공, 없으면 만든 날. 관리자가 막힘을 풀면 그날부터 다시 센다."""
    s = s or store.settings_all()
    days = int(s.get("idle_vpn") or 90)
    base = max(x for x in (a["last_success_at"] or "", a["created_at"] or "", a["idle_reset_at"] or ""))
    t = util.parse_ts(base)
    if not t:
        return False, 0, a["last_success_at"]
    ago = (util.now() - t).days
    return ago >= days, ago, a["last_success_at"]


def last_vpn_text(a, s=None):
    idle, ago, last = idle_state(a, s)
    if last:
        return "%s (%d일 전)" % (util.short_ts(last), util.ago_days(last) or 0)
    return "없음 (만든 날 %s)" % (a["created_at"] or "")[:10]


def clear_expired(username, actor, ip, why="새 비밀번호"):
    """비밀번호를 새로 정하면 '기간 지남' 막힘을 푼다."""
    a = get(username)
    if a and a["pw_expired"]:
        hclient.call("group", user=username, group="expired", on=False)
        store.x("UPDATE accounts SET pw_expired=0 WHERE username=?", (username,))
        store.log("change", "비밀번호 기간 해제", actor=actor, ip=ip, target=username,
                  detail={"category": "계정", "from": "기간 지남 (접속 막음)", "to": "해제 (%s)" % why})


def send_pw_age_mail(username, stage, actor="자동 (비밀번호 사용 기간)", ip=""):
    """등록된 메일로 비밀번호 초기화 링크(OTP 로 본인 확인)를 보낸다. stage: notice | expired | manual"""
    a = get(username)
    if not a:
        return None
    s = store.settings_all()
    months = int(s.get("pw_max_months") or 0)
    st, due, left = pw_state(a, s)
    days = int(s.get("pw_link_days") or 7)
    tok = new_link(username, "reset", days * 24)
    last = util.short_ts(a["pw_changed_at"]) if a["pw_changed_at"] else "없음 (계정을 만든 뒤 바꾸지 않음)"
    if st == "expired":
        head = "VPN 비밀번호를 %d개월 동안 바꾸지 않아 %s 부터 VPN 에 접속할 수 없습니다." % (months, due.strftime("%Y-%m-%d %H:%M"))
        subject = "[VPN OTP] 비밀번호 사용 기간이 지나 접속이 막혔습니다"
    elif due:
        head = "VPN 비밀번호를 %d개월(%d일)마다 바꿔야 합니다. %s 부터 VPN 에 접속할 수 없습니다 (%d일 남음)." % (
            months, pw_days(s), due.strftime("%Y-%m-%d %H:%M"), max(left, 0))
        subject = "[VPN OTP] 비밀번호 변경 안내 (기한 %s)" % due.strftime("%m-%d")
    else:
        head = "관리부서에서 VPN 비밀번호 변경을 요청했습니다."
        subject = "[VPN OTP] 비밀번호 변경 안내"
    body = ("%s 님,\n\n%s\n마지막 변경: %s\n\n"
            "아래 1회용 링크를 사내망에서 열어 휴대폰 OTP 6자리로 본인 확인 후 새 비밀번호를 정하세요 (%s 까지).\n%s\n\n"
            "새 비밀번호를 정하면 바로 VPN 에 접속할 수 있습니다. 이 메일을 요청한 적이 없거나 VPN 을 쓰지 않으면 관리부서에 알려 주세요.\n" %
            (a["name"], head, last, util.short_ts(util.ts(util.now() + datetime.timedelta(days=days))), link_url(tok, "reset")))
    res = mailer.send("expire", a["email"], subject, body, account=username, actor=actor, ip=ip)
    col = "pw_expire_mail_at" if st == "expired" else "pw_notice_at"
    store.x("UPDATE accounts SET %s=? WHERE username=?" % col, (util.ts(), username))
    return res


def linux_infos(users):
    if not users:
        return {}, []
    try:
        r = hclient.call("users_info", users=list(users))
        return r["infos"], r.get("linux_only", [])
    except AppError:
        return {}, []


# ---- 상태 표시(알약) ----------------------------------------------------------
def status_chips(a, info, online, fails, s=None):
    chips = []
    st, due, left = pw_state(a, s)
    if a["pw_expired"] or st == "expired":
        chips.append(("bad", "비밀번호 기간 지남"))
    elif st == "soon":
        chips.append(("warn", "비밀번호 D-%d" % left))
    if info is not None and not info.get("exists"):
        chips.append(("bad", "리눅스 계정 없음"))
    if a["pw_initial"]:
        chips.append(("warn", "초기 비밀번호"))
    if info:
        if info.get("secret") in ("missing", "bad", "perm"):
            chips.append(("bad", {"missing": "OTP 없음", "bad": "OTP 손상", "perm": "OTP 권한 이상"}[info["secret"]]))
        if info.get("locked"):
            chips.append(("bad", "잠김"))
        if info.get("acct_expires_in") is not None and info["acct_expires_in"] < 0:
            chips.append(("bad", "계정 만료"))
        if info.get("pw_expires_in") is not None and info["pw_expires_in"] < 0 and st == "off":
            chips.append(("bad", "비밀번호 기간 만료"))
    if a["last_mail_result"] == "failed":
        chips.append(("bad", "메일 실패"))
    elif a["last_mail_result"] == "blocked":
        chips.append(("bad", "메일 차단(정책)"))
    if fails:
        chips.append(("bad", "실패 %d회" % fails))
    if a["otp_hold_until"]:
        chips.append(("warn", "OTP 중지"))
    if a["idle_blocked"]:
        chips.append(("bad", "오래 안 씀 · 막힘"))
    elif a["login_hold_until"]:
        chips.append(("warn", "로그인 중지"))
    if not a["idle_blocked"] and not online:
        idle, ago, last = idle_state(a, s)
        if idle:
            chips.append(("warn", "오래 안 씀 %d일" % ago))
    if online:
        chips.append(("good", "접속 중"))
    return chips


def checks_for(a, info, s):
    """상세 창 맨 위 '확인할 것' [(제목, 원인, 조치)]"""
    out = []
    st = pw_state(a, s)[0]
    if info is not None and not info.get("exists"):
        out.append(("리눅스 계정이 없습니다", "서버에 %s 계정이 없어 VPN 로그인이 안 됩니다" % a["username"], "계정을 지우고 다시 만드세요"))
        return out
    if info:
        sec = info.get("secret")
        if sec == "missing" and not a["otp_hold_until"]:
            out.append(("OTP 시크릿이 없습니다", "OTP 파일이 없어 로그인이 실패합니다", "'OTP 재발급'을 누르세요"))
        elif sec in ("bad", "perm"):
            out.append(("OTP 시크릿 파일 이상", info.get("secret_detail", "파일 형식이나 권한이 맞지 않습니다"), "'OTP 재발급'을 누르세요"))
        if info.get("locked"):
            out.append(("리눅스 계정이 잠겼습니다", "passwd -l 등으로 잠겨 로그인이 안 됩니다", "서버에서 usermod -U %s 로 풀거나 비밀번호 변경을 하세요" % a["username"]))
        if info.get("acct_expires_in") is not None and info["acct_expires_in"] < 0:
            out.append(("계정 사용 기간이 지났습니다", "계정 만료일 %s 이 지나 VPN 로그인이 거부됩니다" % info.get("acct_expire_date"),
                        "계속 쓸 계정이면 서버에서 chage -E -1 %s 로 기한을 풀거나 새 기한을 정하세요" % a["username"]))
        if info.get("pw_expires_in") is not None and info["pw_expires_in"] < 0 and not (a["pw_expired"] or st == "expired"):
            out.append(("서버의 비밀번호 기한(/etc/shadow)이 지났습니다", "관리 웹 기준으로는 아직이지만 서버 값이 달라 로그인이 거부됩니다",
                        "설정 > 일반 > 비밀번호 사용 기간을 다시 저장해 서버 값을 맞추거나 '비밀번호 변경'으로 새 비밀번호를 정하세요"))
        elif info.get("must_change"):
            out.append(("비밀번호 변경이 강제돼 있습니다", "다음 로그인 때 변경해야 하는 상태라 VPN 로그인이 거부됩니다", "'비밀번호 변경'으로 새 비밀번호를 정하세요"))
    if a["last_mail_result"] in ("failed", "blocked"):
        out.append(("최근 메일이 %s" % ("차단됐습니다(도메인 정책)" if a["last_mail_result"] == "blocked" else "실패했습니다"),
                    a["last_mail_cause"] or "", "원인을 고친 뒤 '메일 재발송'을 누르세요"))
    st, due, left = pw_state(a, s)
    if a["pw_expired"] or st == "expired":
        out.append(("비밀번호 사용 기간(%s개월)이 지나 VPN 접속이 막혔습니다" % s.get("pw_max_months"),
                    "마지막 변경 %s, 기한 %s" % (util.short_ts(a["pw_changed_at"]) if a["pw_changed_at"] else "없음(만든 날 기준)",
                                            due.strftime("%Y-%m-%d") if due else "-"),
                    "'초기화 메일 보내기'로 사용자가 직접 바꾸게 하거나, '비밀번호 변경'으로 새 비밀번호를 정하세요"))
    if a["idle_blocked"]:
        out.append(("오래 안 써서(%s일 기준) VPN 로그인이 막혔습니다" % s.get("idle_vpn"), "마지막 VPN 접속 %s" % last_vpn_text(a, s),
                    "본인에게 계속 쓰는지 확인한 뒤 '로그인 다시 허용'을 누르세요. 그날부터 다시 셉니다. 퇴사·전보면 삭제하세요"))
    if a["fail_streak"] and a["fail_streak"] >= int(s["reset_count"]):
        out.append(("로그인 연속 실패 %d회" % a["fail_streak"], "비밀번호나 OTP 를 계속 틀리고 있습니다",
                    "본인 확인 후 '로그인 테스트'로 원인을 보거나, 본인이 아니면 '로그인 임시 중지'를 고려하세요"))
    if a["last_test_ok"] == 0:
        out.append(("최근 로그인 테스트 실패", a["last_test_note"] or "", "'로그인 테스트'를 다시 실행해 단계별 원인을 보세요"))
    return out


# ---- 링크 --------------------------------------------------------------------
def _sha(t):
    import hashlib
    return hashlib.sha256(t.encode()).hexdigest()


def new_link(username, kind, hours):
    tok = util.token(32)
    store.x("UPDATE links SET state='replaced' WHERE username=? AND state='active' AND kind IN (?, ?)",
            (username, kind, "change" if kind == "setup" else kind))
    store.x("INSERT INTO links(token_hash, username, kind, created, expires, state) VALUES (?,?,?,?,?,?)",
            (_sha(tok), username, kind, util.ts(), util.ts(util.now() + datetime.timedelta(hours=hours)), "active"))
    return tok


def link_state(username, kinds):
    r = store.q1("SELECT * FROM links WHERE username=? AND kind IN (%s) ORDER BY created DESC LIMIT 1" % ",".join("?" * len(kinds)),
                 (username,) + tuple(kinds))
    if not r:
        return None, "보낸 적 없음"
    if r["state"] == "used":
        return r, "사용함 (%s)" % util.short_ts(r["used_at"])
    if r["state"] == "replaced":
        return r, "새 링크로 바뀜"
    if r["state"] == "blocked":
        return r, "막힘 (OTP 5회 틀림)"
    if r["expires"] < util.ts():
        return r, "기간 지남 (%s)" % util.short_ts(r["expires"])
    return r, "미사용 (%s 까지)" % util.short_ts(r["expires"])


def get_link(tok, kinds):
    r = store.q1("SELECT * FROM links WHERE token_hash=?", (_sha(tok or ""),))
    if not r or r["kind"] not in kinds:
        return None, "없는 링크"
    if r["state"] == "used":
        return None, "이미 쓴 링크"
    if r["state"] == "replaced":
        return None, "새 링크를 보내 이 링크는 만료됐습니다"
    if r["state"] == "blocked":
        return None, "OTP 를 5번 틀려 막힌 링크"
    if r["expires"] < util.ts():
        return None, "기간이 지난 링크"
    return r, ""


def link_url(tok, kind):
    s = store.settings_all()
    base = (s.get("portal_url") or "").rstrip("/")
    if not base:
        return "(설정 > 일반 > 비밀번호 변경 화면 주소가 비어 있음)/" + tok
    if kind == "reset":
        base = base[: -len("/password")] + "/reset" if base.endswith("/password") else base + "/reset"
    return "%s/%s" % (base, tok)


def _mail_setup(a, secret, tok, actor, ip, reason="OTP 등록"):
    s = store.settings_all()
    uri = totp.uri(secret, a["username"], s["issuer"])
    png = mailer.qr_png(uri)
    key = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    body = ("%s 님,\n\nVPN 접속용 OTP 정보와 비밀번호 변경 링크입니다 (%s).\n\n"
            "1) 휴대폰에 시간 기반(TOTP) OTP 앱을 설치하고, 첨부한 QR 코드를 찍으세요.\n"
            "   QR 을 못 쓰면 '키 직접 입력'에 아래 키를 넣으세요 (시간 기반).\n"
            "   계정: %s\n   키: %s\n\n"
            "2) 아래 1회용 링크를 사내망에서 열어 VPN 비밀번호를 바꾸세요 (%s 까지).\n   %s\n\n"
            "3) VPN 접속할 때 비밀번호 칸에 '비밀번호 바로 뒤에 OTP 6자리'를 붙여 넣습니다.\n   예: 비밀번호가 abcd1234! 이고 OTP 가 123456 이면 abcd1234!123456\n\n"
            "본인이 요청하지 않았거나 모르는 메일이면 관리부서에 알려 주세요.\n" %
            (a["name"], reason, a["username"], key, util.short_ts(util.ts(util.now() + datetime.timedelta(days=int(s["link_days"])))),
             link_url(tok, "change")))
    return mailer.send("setup", a["email"], "[VPN OTP] %s 정보" % reason, body, account=a["username"], actor=actor, ip=ip,
                       images=[("otp-qr.png", png)] if png else None)


# ---- 로그인 테스트 ---------------------------------------------------------------
STEP_NAMES = ["계정", "계정 상태", "OTP 시크릿", "서버 시간", "OTP", "인증 서버"]


def login_test(username, password, code="", server_code=True, actor="시스템", ip=""):
    """단계별 결과 [{'step','state':good|bad|skip,'detail','cause','fix'}], 성공 여부"""
    a = get(username)
    steps = []

    def add(step, state, detail, cause="", fix=""):
        steps.append({"step": step, "state": state, "detail": detail, "cause": cause, "fix": fix})

    def finish(ok):
        note = next(("%s: %s" % (s_["step"], s_["cause"] or s_["detail"]) for s_ in steps if s_["state"] == "bad"), "")
        if a:
            store.x("UPDATE accounts SET last_test_at=?, last_test_ok=?, last_test_note=? WHERE username=?",
                    (util.ts(), 1 if ok else 0, note, username))
        store.log("web", "로그인 테스트", actor=actor, ip=ip, target=username, result="ok" if ok else "fail",
                  detail={"steps": [(s_["step"], s_["state"]) for s_ in steps], "note": note})
        return steps, ok

    try:
        info = hclient.call("user_info", user=username)["info"]
    except AppError as exc:
        add("계정", "bad", exc.message, exc.cause, exc.fix)
        return finish(False)
    if not info.get("exists") or not info.get("vpn"):
        add("계정", "bad", "서버에 없음", "%s 리눅스 계정이 없거나 VPN 그룹 계정이 아닙니다" % username, "계정을 다시 만드세요")
        return finish(False)
    add("계정", "good", "리눅스 계정·vpnotp 그룹 확인")
    probs = []
    if info.get("hold"):
        probs.append(("로그인 임시 중지 중", "'로그인 다시 허용'을 누르세요"))
    if info.get("expired"):
        probs.append(("비밀번호 사용 기간 지남 (접속 막음)", "'초기화 메일 보내기' 또는 '비밀번호 변경'"))
    if info.get("locked"):
        probs.append(("계정 잠김", "서버에서 usermod -U %s" % username))
    if info.get("acct_expires_in") is not None and info["acct_expires_in"] < 0:
        probs.append(("계정 사용 기간 지남 (%s)" % info.get("acct_expire_date"), "chage -E -1 %s 또는 새 기한" % username))
    if info.get("pw_expires_in") is not None and info["pw_expires_in"] < 0:
        probs.append(("비밀번호 사용 기간 지남", "'비밀번호 변경'"))
    elif info.get("must_change"):
        probs.append(("비밀번호 변경 강제 상태", "'비밀번호 변경'"))
    if probs:
        add("계정 상태", "bad", "로그인이 막힌 상태", " / ".join(p[0] for p in probs), " / ".join(p[1] for p in probs))
        return finish(False)
    add("계정 상태", "good", "잠김·만료·중지 없음")
    nootp = bool(info.get("nootp"))
    if nootp:
        add("OTP 시크릿", "skip", "OTP 임시 중지 중이라 확인하지 않음")
    elif info.get("secret") != "ok":
        add("OTP 시크릿", "bad", {"missing": "파일 없음", "bad": "파일 손상", "perm": "권한 이상"}.get(info.get("secret"), "이상"),
            info.get("secret_detail", "OTP 시크릿 파일을 쓸 수 없습니다"), "'OTP 재발급'을 누르세요")
        return finish(False)
    else:
        add("OTP 시크릿", "good", "파일·권한 정상")
    try:
        tinfo = hclient.call("time_status")
        if tinfo.get("synced") is False:
            add("서버 시간", "bad", "동기화 안 됨", "서버 시간이 맞지 않으면 OTP 가 틀린 것으로 나옵니다", "chrony(NTP) 동기화를 확인하세요")
            return finish(False)
        add("서버 시간", "good", tinfo.get("detail", "동기화됨"))
    except AppError:
        add("서버 시간", "skip", "확인하지 못함")
    otp = ""
    if nootp:
        add("OTP", "skip", "OTP 없이 비밀번호만 보냄")
    elif server_code or not code:
        try:
            oc = hclient.call("otp_code", user=username, offset=-1)
            otp = oc["code"]
            add("OTP", "good", "서버가 %s OTP 를 만들어 씀 (사용자 앱의 지금 숫자는 쓰지 않음)" % ("30초 뒤" if oc.get("offset") == 1 else "30초 전"))
        except AppError as exc:
            add("OTP", "bad", exc.message, exc.cause, exc.fix)
            return finish(False)
    else:
        otp = code.strip()
        if not (otp.isdigit() and len(otp) == 6):
            add("OTP", "bad", "6자리 숫자가 아님", "넣은 OTP: %s" % (otp or "없음"), "앱의 6자리 숫자를 넣으세요")
            return finish(False)
        add("OTP", "good", "입력한 6자리 사용")
    secret = local_secret()
    if not secret:
        add("인증 서버", "bad", "관리 웹 RADIUS 비밀키 없음", "%s 파일이 없습니다" % config.LOCAL_SECRET_FILE, "install.sh 를 다시 실행하세요")
        return finish(False)
    r = radclient.authenticate(username, (password or "") + otp, secret, host=config.RADIUS_HOST, port=config.RADIUS_PORT,
                               source=config.RADIUS_SOURCE, calling="web-test")
    if r["result"] == "accept":
        add("인증 서버", "good", "RADIUS → PAM 인증 성공 (%dms)" % r["ms"])
        return finish(True)
    if r["result"] == "reject":
        cause = "비밀번호가 틀렸거나 OTP 가 틀렸습니다" if not nootp else "비밀번호가 틀렸습니다"
        fix = "비밀번호를 확인하세요. 입력한 OTP 를 썼다면 앱 숫자가 바뀐 뒤 다시 시도하세요 (같은 OTP 는 한 번만 쓸 수 있음)"
        add("인증 서버", "bad", "거부됨" + (" · %s" % r["message"] if r["message"] else ""), cause, fix)
    elif r["result"] == "timeout":
        add("인증 서버", "bad", "응답 없음", "FreeRADIUS 가 꺼졌거나 관리 웹 클라이언트(%s)가 등록돼 있지 않습니다" % config.RADIUS_SOURCE,
            "설정 > 점검을 실행하고 systemctl status freeradius 를 확인하세요")
    else:
        add("인증 서버", "bad", r["result"], r["message"], "설정 > 점검을 실행하세요")
    return finish(False)


# ---- 계정 작업 ---------------------------------------------------------------
def _check_new(username, name, email, memo, s, extra_users=()):
    p = util.username_problem(username)
    if p:
        raise AppError("계정 이름이 맞지 않습니다", "%s (값: %s)" % (p, username or "비어 있음"), "예: hong.gd")
    if get(username) or username in extra_users:
        raise AppError("이미 있는 계정입니다", username, "다른 계정 이름을 쓰세요")
    if not (1 <= len(name or "") <= 50):
        raise AppError("이름을 넣으세요", "1~50자", "")
    if not util.EMAIL_RE.match(email or ""):
        raise AppError("메일 주소 형식이 맞지 않습니다", email or "비어 있음", "예: name@example.com")
    if not util.domain_allowed(email, s.get("mail_domains")):
        raise AppError("메일 허용 도메인 밖 주소입니다", "%s 는 허용 도메인(%s)이 아닙니다" % (email, ", ".join(s.get("mail_domains") or []) or "없음"),
                       "회사 메일 주소를 쓰거나 설정 > 메일 > 허용 도메인을 확인하세요")
    if len(memo or "") > 200:
        raise AppError("메모는 200자까지입니다", "", "")


def _dept_for_new(dept_id, dept_name):
    """(부서 id 또는 None, 부서 이름) — id 로 고른 부서가 우선, 없으면 이름(파일로 추가)"""
    from . import org
    if dept_id not in (None, "", "0", 0):
        d = org.get(dept_id)
        if not d:
            raise AppError("고른 부서가 없습니다", "지워졌거나 잘못된 값입니다", "화면을 새로 고친 뒤 다시 고르세요")
        return d["id"], d["name"]
    dept_name = (dept_name or "").strip()
    if dept_name:
        d = org.by_name(dept_name)
        if d:
            return d["id"], d["name"]
        org.check_name(dept_name)
        return None, dept_name
    return None, ""


def create(actor, username, name, email, memo, ip, send_mail=True, dept_id=None, dept_name=None):
    """계정 생성 → 자동 로그인 확인 → OTP 등록 메일. 단계 결과 목록을 돌려준다."""
    from . import org
    s = store.settings_all()
    username = (username or "").strip().lower()
    _check_new(username, (name or "").strip(), (email or "").strip(), memo, s)
    did, dname = _dept_for_new(dept_id, dept_name)
    init = initial_password()
    if not init:
        raise AppError("초기 비밀번호가 설정되지 않았습니다", "새 계정에 넣을 비밀번호가 없습니다", "설정 > 일반 > 계정·링크에서 초기 비밀번호를 정하세요")
    secret = totp.new_secret()
    max_days, warn_days = shadow_policy()
    hclient.call("user_create", user=username, name=name, dept=dname, password=init, secret=secret, max_days=max_days, warn_days=warn_days)
    store.x("INSERT INTO accounts(username, name, email, memo, created_at, created_by, pw_initial, otp_issued_at) VALUES (?,?,?,?,?,?,1,?)",
            (username, name.strip(), email.strip(), (memo or "").strip(), util.ts(), actor, util.ts()))
    if did:
        store.x("UPDATE accounts SET dept_id=? WHERE username=?", (did, username))
    elif dname:
        org.set_user_dept_by_name(actor, ip, username, dname)
    store.log("change", "계정 생성", actor=actor, ip=ip, target=username,
              detail={"category": "계정", "diff": "리눅스 계정·OTP 시크릿 생성%s (이름·메일 값은 기록에 남기지 않음)" % (", 부서 " + dname if dname else ""),
                      "subjects": [username]})
    steps = [("계정 생성", "good", "리눅스 계정·OTP 시크릿 만듦" + (" · 부서 %s" % dname if dname else ""))]
    st, ok = login_test(username, init, server_code=True, actor=actor, ip=ip)
    bad = next((x for x in st if x["state"] == "bad"), None)
    steps.append(("자동 로그인 확인", "good" if ok else "bad", "성공" if ok else "%s: %s" % (bad["step"], bad["cause"] or bad["detail"])))
    if send_mail:
        tok = new_link(username, "setup", int(s["link_days"]) * 24)
        res = _mail_setup(get(username), secret, tok, actor, ip)
        steps.append(("OTP 등록 메일", "good" if res["result"] == "sent" else "bad",
                      "발송" if res["result"] == "sent" else "%s: %s" % ({"blocked": "차단(정책)", "failed": "실패"}[res["result"]], res["cause"])))
    return steps


KEEP = object()


def update_info(actor, username, name, email, memo, ip, dept_id=KEEP):
    """돌려주는 값: 서버(GECOS) 반영 오류 문구 또는 ''"""
    from . import org
    a = get(username)
    s = store.settings_all()
    if not a:
        raise AppError("계정이 없습니다", "", "")
    if not util.EMAIL_RE.match(email or "") or not util.domain_allowed(email, s.get("mail_domains")):
        raise AppError("메일 주소가 맞지 않거나 허용 도메인 밖입니다", email, "회사 메일 주소를 쓰세요")
    if not (1 <= len(name or "") <= 50):
        raise AppError("이름을 넣으세요", "1~50자", "")
    store.x("UPDATE accounts SET name=?, email=?, memo=? WHERE username=?", (name, email, memo, username))
    ch = [k for k, o, n in (("이름", a["name"], name), ("메일", a["email"], email), ("메모", a["memo"], memo)) if (o or "") != (n or "")]
    if dept_id is not KEEP:
        moved = org.move_users(actor, ip, [username], dept_id or None)
        if moved:
            ch.append("부서")
    if ch:
        store.log("change", "기본 정보 변경", actor=actor, ip=ip, target=username, detail={"category": "계정", "diff": ", ".join(ch) + " 바뀜"})
    r, err = org.sync_gecos([username], actor, ip)
    return err


def set_password(actor, username, pw, pw2, autotest, ip, by_user=False):
    a = get(username)
    if not a:
        raise AppError("계정이 없습니다", "", "")
    if pw != pw2:
        raise AppError("비밀번호 확인이 다릅니다", "두 칸에 같은 비밀번호를 넣으세요", "")
    probs = util.password_problems(pw, username, initial_password())
    if probs:
        raise AppError("비밀번호 규칙에 맞지 않습니다", " / ".join(probs), "규칙에 맞게 다시 넣으세요")
    hclient.call("user_passwd", user=username, password=pw)
    store.x("UPDATE accounts SET pw_initial=0, pw_changed_at=?, pw_changed_by=?, fail_streak=0 WHERE username=?",
            (util.ts(), "본인(메일 링크)" if by_user else actor, username))
    clear_expired(username, actor, ip, "관리자가 비밀번호 지정")
    store.log("change", "비밀번호 변경(본인)" if by_user else "비밀번호 지정(관리자)", actor=actor, ip=ip, target=username,
              detail={"category": "계정", "diff": "값은 남기지 않음"})
    if autotest:
        return login_test(username, pw, server_code=True, actor=actor, ip=ip)
    return None


def reissue_otp(actor, username, send_mail, ip):
    a = get(username)
    if not a:
        raise AppError("계정이 없습니다", "", "")
    secret = totp.new_secret()
    hclient.call("otp_set", user=username, secret=secret)
    store.x("UPDATE accounts SET otp_issued_at=? WHERE username=?", (util.ts(), username))
    store.log("change", "OTP 재발급", actor=actor, ip=ip, target=username, detail={"category": "계정", "diff": "새 시크릿 (값은 남기지 않음)"})
    if send_mail:
        s = store.settings_all()
        tok = new_link(username, "setup", int(s["link_days"]) * 24)
        return _mail_setup(get(username), secret, tok, actor, ip, reason="OTP 재발급")
    return None


def resend(actor, username, ip):
    a = get(username)
    if not a:
        raise AppError("계정이 없습니다", "", "")
    secret = hclient.call("otp_get", user=username)["secret"]
    s = store.settings_all()
    tok = new_link(username, "setup", int(s["link_days"]) * 24)
    store.log("web", "메일 재발송", actor=actor, ip=ip, target=username)
    return _mail_setup(a, secret, tok, actor, ip, reason="재발송")


def hold(actor, username, kind, hours, reason, ip):
    a = get(username)
    if not a:
        raise AppError("계정이 없습니다", "", "")
    reason = (reason or "").strip()
    if not (1 <= len(reason) <= 200):
        raise AppError("사유를 넣으세요", "1~200자", "예: 휴대폰 분실, 새 휴대폰 받을 때까지")
    hours = int(hours or 0)
    if kind == "otp" and not (1 <= hours <= 168):
        raise AppError("기간이 맞지 않습니다", "OTP 임시 중지는 1시간~7일입니다", "")
    until = util.ts(util.now() + datetime.timedelta(hours=hours)) if hours else "9999-12-31 00:00:00"
    hclient.call("group", user=username, group="nootp" if kind == "otp" else "hold", on=True)
    col = "otp_hold" if kind == "otp" else "login_hold"
    store.x("UPDATE accounts SET %s_until=?, %s_reason=? WHERE username=?" % (col, col), (until, reason, username))
    if kind == "login":
        store.x("UPDATE accounts SET idle_blocked=0 WHERE username=?", (username,))   # 관리자가 직접 건 중지가 우선
    store.log("change", "OTP 임시 중지" if kind == "otp" else "로그인 임시 중지", actor=actor, ip=ip, target=username,
              detail={"category": "계정", "from": "없음", "to": "%s 까지 (%s)" % (util.short_ts(until) if hours else "해제할 때", reason)})


def unhold(actor, username, kind, ip, auto=False):
    a = get(username)
    if not a:
        return
    hclient.call("group", user=username, group="nootp" if kind == "otp" else "hold", on=False)
    col = "otp_hold" if kind == "otp" else "login_hold"
    store.x("UPDATE accounts SET %s_until=NULL, %s_reason=NULL WHERE username=?" % (col, col), (username,))
    idle = kind == "login" and a["idle_blocked"]
    if idle:
        # 관리자가 풀어 주면 장기 미사용을 그날부터 다시 센다 (바로 다시 막히지 않게)
        store.x("UPDATE accounts SET idle_blocked=0, idle_reset_at=? WHERE username=?", (util.ts(), username))
    store.log("change", ("OTP 다시 사용" if kind == "otp" else "로그인 다시 허용") + (" (기간 끝남)" if auto else ""),
              actor=actor, ip=ip, target=username,
              detail={"category": "계정", "from": "장기 미사용으로 막힘" if idle else "중지", "to": "해제 (장기 미사용은 오늘부터 다시 셈)" if idle else "해제"})


def delete(actor, username, confirm, ip):
    a = get(username)
    if not a:
        raise AppError("계정이 없습니다", "", "")
    if confirm != username:
        raise AppError("확인 칸의 계정 이름이 다릅니다", "삭제하려면 계정 이름을 똑같이 넣어야 합니다", "")
    try:
        hclient.call("user_delete", user=username)
    except AppError as exc:
        if "리눅스 계정이 없습니다" not in exc.message:
            raise
    store.x("DELETE FROM accounts WHERE username=?", (username,))
    store.x("DELETE FROM links WHERE username=?", (username,))
    store.x("UPDATE depts SET head=NULL WHERE head=?", (username,))
    store.log("change", "계정 삭제", actor=actor, ip=ip, target=username,
              detail={"category": "계정", "diff": "리눅스 계정·OTP 시크릿·이름·메일 삭제 (기록에는 계정 ID 만 남음)"})


# ---- 사용자 화면(메일 링크) -----------------------------------------------------
def use_change_link(tok, current, code, pw, pw2, ip):
    link, why = get_link(tok, ("setup", "change"))
    if not link:
        raise AppError("쓸 수 없는 링크입니다", why, "관리부서에 새 링크(메일 재발송)를 요청하세요")
    u = link["username"]
    a = get(u)
    if pw != pw2:
        raise AppError("새 비밀번호 확인이 다릅니다", "두 칸에 같은 비밀번호를 넣으세요", "")
    probs = util.password_problems(pw, u, initial_password())
    if probs:
        raise AppError("새 비밀번호가 규칙에 맞지 않습니다", " / ".join(probs), "규칙에 맞게 다시 넣으세요")
    if a and a["pw_expired"]:
        raise AppError("비밀번호 사용 기간이 지나 이 링크로는 바꿀 수 없습니다", "기간이 지나 현재 비밀번호로 본인 확인을 할 수 없습니다",
                       "메일로 받은 '비밀번호 초기화' 링크를 쓰거나 관리부서에 초기화 메일을 요청하세요")
    info = hclient.call("user_info", user=u)["info"]
    otp = "" if info.get("nootp") else (code or "").strip()
    r = radclient.authenticate(u, (current or "") + otp, local_secret(), host=config.RADIUS_HOST, port=config.RADIUS_PORT,
                               source=config.RADIUS_SOURCE, calling="password-link")
    if r["result"] != "accept":
        store.log("web", "비밀번호 변경 실패(링크)", actor=u, ip=ip, target=u, result="fail", detail={"cause": r["result"]})
        if r["result"] == "timeout":
            raise AppError("인증 서버가 응답하지 않습니다", "잠시 뒤 다시 시도하세요", "계속되면 관리부서에 알려 주세요")
        raise AppError("현재 비밀번호 또는 OTP 가 맞지 않습니다", "본인 확인에 실패했습니다",
                       "현재 비밀번호(처음이면 안내받은 초기 비밀번호)와 앱의 6자리를 확인하세요. 같은 OTP 는 한 번만 쓸 수 있습니다")
    hclient.call("user_passwd", user=u, password=pw)
    store.x("UPDATE links SET state='used', used_at=? WHERE token_hash=?", (util.ts(), link["token_hash"]))
    store.x("UPDATE accounts SET pw_initial=0, pw_changed_at=?, pw_changed_by='본인(메일 링크)', fail_streak=0 WHERE username=?", (util.ts(), u))
    clear_expired(u, u, ip, "본인이 메일 링크로 변경")
    store.log("web", "비밀번호 변경(메일 링크)", actor=u, ip=ip, target=u)
    store.log("change", "비밀번호 변경(본인)", actor=u, ip=ip, target=u, detail={"category": "계정", "diff": "값은 남기지 않음"})
    return a


def use_reset_link(tok, code, pw, pw2, ip):
    link, why = get_link(tok, ("reset",))
    if not link:
        raise AppError("쓸 수 없는 링크입니다", why, "관리부서에 문의하세요")
    u = link["username"]
    try:
        secret = hclient.call("otp_get", user=u)["secret"]
    except AppError as exc:
        raise AppError("OTP 로 본인 확인을 할 수 없습니다", exc.cause, "관리부서에 OTP 재발급을 요청하세요")
    if totp.verify(secret, code, window=1) is None:
        n = (link["otp_fail"] or 0) + 1
        store.x("UPDATE links SET otp_fail=?, state=? WHERE token_hash=?", (n, "blocked" if n >= 5 else "active", link["token_hash"]))
        store.log("web", "초기화 링크 OTP 틀림", actor=u, ip=ip, target=u, result="fail", detail={"count": n})
        raise AppError("OTP 6자리가 맞지 않습니다", "%d번 틀렸습니다 (5번 틀리면 링크가 막힙니다)" % n, "앱의 숫자가 바뀐 뒤 다시 넣으세요")
    if pw != pw2:
        raise AppError("새 비밀번호 확인이 다릅니다", "", "")
    probs = util.password_problems(pw, u, initial_password())
    if probs:
        raise AppError("새 비밀번호가 규칙에 맞지 않습니다", " / ".join(probs), "규칙에 맞게 다시 넣으세요")
    hclient.call("user_passwd", user=u, password=pw)
    store.x("UPDATE links SET state='used', used_at=? WHERE token_hash=?", (util.ts(), link["token_hash"]))
    store.x("UPDATE accounts SET pw_initial=0, pw_changed_at=?, pw_changed_by='본인(초기화 링크)', fail_streak=0 WHERE username=?", (util.ts(), u))
    clear_expired(u, u, ip, "본인이 초기화 링크로 변경")
    store.log("change", "비밀번호 초기화(본인)", actor=u, ip=ip, target=u, detail={"category": "계정", "diff": "값은 남기지 않음"})
    return get(u)


def send_reset_mail(username):
    a = get(username)
    s = store.settings_all()
    if not a:
        return None
    tok = new_link(username, "reset", int(s["reset_hours"]))
    store.x("UPDATE accounts SET last_reset_mail_at=? WHERE username=?", (util.ts(), username))
    body = ("%s 님,\n\nVPN 로그인이 연속 %d회 넘게 실패했습니다 (마지막 %s).\n"
            "본인이 시도한 것이라면 아래 1회용 링크를 사내망에서 열어 OTP 로 본인 확인 후 비밀번호를 새로 정하세요 (%s 까지).\n\n%s\n\n"
            "본인이 시도한 로그인이 아니면 링크를 쓰지 말고 관리부서에 바로 알려 주세요.\n" %
            (a["name"], int(s["reset_count"]), util.short_ts(a["last_fail_at"]),
             util.short_ts(util.ts(util.now() + datetime.timedelta(hours=int(s["reset_hours"])))), link_url(tok, "reset")))
    return mailer.send("reset", a["email"], "[VPN OTP] 로그인 연속 실패 · 비밀번호 초기화 링크", body, account=username, actor="자동 (연속 실패)")


# ---- 파일로 추가 ------------------------------------------------------------------
def import_check(admin_id, filename, data):
    """파일을 읽어 줄마다 확인한 결과를 저장(파일 자체는 저장하지 않음)하고 묶음 번호를 돌려준다."""
    s = store.settings_all()
    table = importer.read_table(filename, data)
    rows = importer.parse_rows(table)
    existing = {r["username"] for r in store.q("SELECT username FROM accounts")}
    linux = set()
    try:
        infos = hclient.call("users_info", users=[r["username"] for r in rows if util.USERNAME_RE.match(r["username"])])["infos"]
        linux = {u for u, i in infos.items() if i.get("exists")}
    except AppError:
        pass
    mails = {}
    for r in store.q("SELECT username, email FROM accounts"):
        mails.setdefault(r["email"].lower(), []).append(r["username"])
    seen = {}
    for r in rows:
        problems, warns = [], []
        p = util.username_problem(r["username"])
        if p:
            problems.append(("계정 형식", p))
        elif r["username"] in existing:
            problems.append(("이미 있는 계정", "계정 관리에 이미 있습니다"))
        elif r["username"] in linux:
            problems.append(("서버에 같은 이름", "서버에 같은 이름의 리눅스 계정이 있습니다"))
        if r["username"] in seen:
            problems.append(("파일 안 중복", "%s번째 줄과 계정이 같습니다" % seen[r["username"]]))
        seen.setdefault(r["username"], r["line"])
        if not (1 <= len(r["name"]) <= 50):
            problems.append(("이름", "1~50자로 넣으세요"))
        if not util.EMAIL_RE.match(r["email"]):
            problems.append(("메일 형식", r["email"] or "비어 있음"))
        elif not util.domain_allowed(r["email"], s.get("mail_domains")):
            problems.append(("허용 밖 메일 도메인", "%s 는 허용 도메인이 아닙니다" % r["email"].rsplit("@", 1)[1]))
        elif r["email"].lower() in mails:
            warns.append(("같은 메일", "%s 계정이 같은 메일을 씁니다" % ", ".join(mails[r["email"].lower()])))
        if len(r["memo"]) > 200:
            problems.append(("메모", "200자까지"))
        if r.get("dept"):
            from . import org
            if org.NAME_BAD.search(r["dept"]) or len(r["dept"]) > 40:
                problems.append(("부서 이름", "40자 이하, 쉼표·콜론·등호·빗금·꺾쇠는 쓸 수 없습니다"))
            elif not org.by_name(r["dept"]):
                warns.append(("새 부서", "조직도에 없는 부서 '%s' 를 최상위에 새로 만듭니다" % r["dept"]))
        r["state"] = "bad" if problems else ("warn" if warns else "ok")
        r["problems"] = problems + warns
    bid = util.token(9)
    store.x("INSERT INTO imports(id, admin_id, filename, created, rows) VALUES (?,?,?,?,?)",
            (bid, admin_id, os.path.basename(filename)[:100], util.ts(), json.dumps(rows, ensure_ascii=False)))
    return bid


def import_get(bid, admin_id):
    r = store.q1("SELECT * FROM imports WHERE id=? AND admin_id=?", (bid, admin_id))
    if not r:
        return None
    d = dict(r)
    d["rows"] = json.loads(r["rows"])
    d["result"] = json.loads(r["result"]) if r["result"] else None
    return d


def import_final(bid, admin, lines, ip):
    b = import_get(bid, admin["id"])
    if not b:
        raise AppError("불러온 목록이 없습니다", "시간이 지나 지워졌거나 다른 관리자의 목록입니다", "파일을 다시 불러오세요")
    if b["done"]:
        raise AppError("이미 최종 등록한 목록입니다", "같은 목록은 두 번 등록할 수 없습니다", "새 파일을 불러오세요")
    store.x("UPDATE imports SET done=? WHERE id=?", (util.ts(), bid))
    lines = {int(x) for x in lines}
    result = []
    for r in b["rows"]:
        if r["line"] not in lines or r["state"] == "bad":
            continue
        item = {"line": r["line"], "username": r["username"], "name": r["name"], "email": r["email"]}
        try:
            steps = create(admin["username"], r["username"], r["name"], r["email"], r["memo"], ip, dept_name=r.get("dept"))
            item["steps"] = steps
            item["state"] = "ok" if all(s_[1] == "good" for s_ in steps) else "attn"
        except AppError as exc:
            item["state"] = "fail"
            item["cause"] = "%s: %s" % (exc.message, exc.cause)
            item["fix"] = exc.fix
        result.append(item)
    store.x("UPDATE imports SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), bid))
    store.log("change", "파일로 추가", actor=admin["username"], ip=ip, target="파일 등록 %d줄" % len(b["rows"]),
              detail={"category": "계정", "diff": "생성 %d, 실패 %d" % (sum(1 for i in result if i["state"] != "fail"),
                                                                     sum(1 for i in result if i["state"] == "fail")),
                      "subjects": [i["username"] for i in result]})
    return result
