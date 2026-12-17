"""웹 관리자(VPN 계정과 완전히 별개)와 관리자 세션."""
import base64
import datetime
import hashlib
import hmac
import os
import secrets

from . import config, mailer, store, totp, util
from .errors import AppError

ROLES = {"admin": "관리자", "mask_admin": "마스킹 관리자", "operator": "운영자"}
ROLE_KEYS = {v: k for k, v in ROLES.items()}
STATUS = {"active": "사용 중", "pending": "등록 대기", "disabled": "중지"}
PBKDF2_ROUNDS = 310000


def hash_password(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ROUNDS)
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF2_ROUNDS, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def check_password(pw, stored):
    try:
        algo, rounds, salt, dk = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        test = hashlib.pbkdf2_hmac("sha256", (pw or "").encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(test, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def count_active():
    return store.q1("SELECT COUNT(*) n FROM admins WHERE status='active'")["n"]


def any_admin():
    return store.q1("SELECT COUNT(*) n FROM admins")["n"] > 0


def get(admin_id=None, username=None):
    if admin_id is not None:
        return store.q1("SELECT * FROM admins WHERE id=?", (admin_id,))
    return store.q1("SELECT * FROM admins WHERE username=?", (username,))


def all_admins():
    return store.q("SELECT * FROM admins ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'mask_admin' THEN 1 ELSE 2 END, username")


def _check_new_admin(username, name, email):
    if not util.USERNAME_RE.match(username or ""):
        raise AppError("관리자 계정 이름이 맞지 않습니다", "영문 소문자로 시작해 2~32자, 소문자·숫자·. _ - 만 쓸 수 있습니다", "예: admin.park")
    if get(username=username):
        raise AppError("이미 있는 관리자 계정입니다", username, "다른 이름을 쓰세요")
    if not (1 <= len(name or "") <= 50):
        raise AppError("이름을 넣으세요", "1~50자", "")
    if not util.EMAIL_RE.match(email or ""):
        raise AppError("메일 주소 형식이 맞지 않습니다", email or "비어 있음", "예: name@example.com")


def _check_pw(pw, pw2, username):
    if pw != pw2:
        raise AppError("비밀번호 확인이 다릅니다", "두 칸에 같은 비밀번호를 넣어야 합니다", "")
    probs = util.password_problems(pw, username)
    if probs:
        raise AppError("비밀번호 규칙에 맞지 않습니다", " / ".join(probs), "규칙에 맞게 다시 넣으세요")


# ---- 설치 코드 · 최초 관리자 ------------------------------------------------------
def setup_code_ok(code):
    try:
        with open(config.SETUP_CODE_FILE) as fh:
            stored = fh.read().strip()
    except OSError:
        return False
    return bool(code) and hmac.compare_digest(stored, sha(code.strip().upper()))


def create_first(code, username, name, email, pw, pw2, secret, otp, ip):
    if any_admin():
        raise AppError("이미 관리자가 있습니다", "최초 관리자 등록은 관리자가 한 명도 없을 때만 됩니다", "관리자에게 초대를 요청하세요")
    if not setup_code_ok(code):
        store.log("web", "최초 관리자 등록 실패", actor=username, ip=ip, result="fail", detail={"cause": "설치 코드 불일치"})
        raise AppError("설치 코드가 맞지 않습니다", "설치 스크립트가 마지막에 보여 준 코드와 다릅니다", "서버에서 vpn-otp-ctl setup-code 로 새 코드를 만드세요")
    _check_new_admin(username, name, email)
    _check_pw(pw, pw2, username)
    st = totp.verify(secret, otp)
    if st is None:
        raise AppError("OTP 6자리가 맞지 않습니다", "앱에 등록한 QR 과 지금 숫자를 확인하세요", "휴대폰 시간이 자동으로 맞춰져 있는지 확인하세요")
    store.x("INSERT INTO admins(username, name, email, role, pw_hash, totp, totp_used, status, created_at, created_by, pw_changed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (username, name, email, "admin", hash_password(pw), secret, st, "active", util.ts(), "설치", util.ts()))
    try:
        os.remove(config.SETUP_CODE_FILE)
    except OSError:
        pass
    store.log("change", "최초 관리자 등록", actor=username, ip=ip, target=username,
              detail={"category": "관리자·권한", "diff": "권한 관리자"})


# ---- 로그인 ------------------------------------------------------------------
def login(username, pw, otp, ip, ua):
    s = store.settings_all()
    a = get(username=username)
    fail_ev = lambda cause: store.log("web", "관리자 로그인 실패", actor=username, ip=ip, result="fail", detail={"cause": cause})
    if not a or a["status"] != "active":
        fail_ev("없는 계정 또는 사용 중이 아닌 계정")
        raise AppError("로그인 실패", "계정, 비밀번호 또는 OTP 가 맞지 않습니다", "다시 확인하세요")
    if a["locked_until"] and a["locked_until"] > util.ts():
        fail_ev("잠김")
        raise AppError("잠긴 관리자 계정입니다", "%s 까지 잠겨 있습니다 (연속 실패 %d회)" % (a["locked_until"], a["fail_count"]),
                       "기다리거나 다른 관리자에게 설정 > 관리자·권한에서 풀어 달라고 하세요")
    ok_pw = check_password(pw, a["pw_hash"])
    st = totp.verify(a["totp"], otp, used_steps={a["totp_used"] or 0}) if ok_pw else None
    if not ok_pw or st is None:
        n = (a["fail_count"] or 0) + 1
        locked = None
        if n >= int(s["admin_fail"]):
            mins = int(s["admin_lock"])
            locked = "9999-12-31 00:00:00" if mins == 0 else util.ts(util.now() + datetime.timedelta(minutes=mins))
        store.x("UPDATE admins SET fail_count=?, locked_until=? WHERE id=?", (n, locked, a["id"]))
        fail_ev("비밀번호 틀림" if not ok_pw else "OTP 틀림")
        if locked:
            store.log("web", "관리자 계정 잠김", actor=username, ip=ip, result="fail", detail={"until": locked, "fails": n})
        raise AppError("로그인 실패", "계정, 비밀번호 또는 OTP 가 맞지 않습니다", "다시 확인하세요")
    store.x("UPDATE admins SET fail_count=0, locked_until=NULL, totp_used=?, last_login=?, last_ip=? WHERE id=?",
            (st, util.ts(), ip, a["id"]))
    sid = util.token(32)
    csrf = util.token(24)
    store.x("INSERT INTO sessions(sid_hash, admin_id, csrf, created, last_seen, ip, ua) VALUES (?,?,?,?,?,?,?)",
            (sha(sid), a["id"], csrf, util.ts(), util.ts(), ip, (ua or "")[:200]))
    store.log("web", "관리자 로그인", actor=username, ip=ip, sid=sha(sid)[:16])
    return sid


def session(sid, touch=True):
    """살아 있는 세션 행 또는 None. 시간이 지나면 끝내고 기록한다."""
    if not sid:
        return None
    r = store.q1("SELECT * FROM sessions WHERE sid_hash=?", (sha(sid),))
    if not r or r["ended"]:
        return None
    idle = int(store.setting("idle_minutes"))
    last = util.parse_ts(r["last_seen"])
    if last and (util.now() - last).total_seconds() > idle * 60:
        end_session(r, "자동 로그아웃(작업 없음 %d분)" % idle)
        return None
    if touch:
        store.x("UPDATE sessions SET last_seen=? WHERE sid_hash=?", (util.ts(), r["sid_hash"]))
        r = store.q1("SELECT * FROM sessions WHERE sid_hash=?", (r["sid_hash"],))
    return r


def end_session(r, reason):
    store.x("UPDATE sessions SET ended=?, end_reason=? WHERE sid_hash=?", (util.ts(), reason, r["sid_hash"]))
    a = get(r["admin_id"])
    store.log("web", "로그아웃" if reason == "로그아웃" else "세션 종료", actor=a["username"] if a else "", ip=r["ip"],
              sid=r["sid_hash"][:16], detail={"reason": reason})


def remaining_seconds(r):
    idle = int(store.setting("idle_minutes"))
    last = util.parse_ts(r["last_seen"])
    return max(0, int(idle * 60 - (util.now() - last).total_seconds())) if last else 0


# ---- 초대 · 재등록 ---------------------------------------------------------------
def _link(admin_id, kind, hours=24):
    tok = util.token(32)
    store.x("UPDATE admin_links SET used_at='replaced' WHERE admin_id=? AND used_at IS NULL", (admin_id,))
    store.x("INSERT INTO admin_links(token_hash, admin_id, kind, created, expires) VALUES (?,?,?,?,?)",
            (sha(tok), admin_id, kind, util.ts(), util.ts(util.now() + datetime.timedelta(hours=hours))))
    return tok


def base_url():
    s = store.settings_all()
    url = (s.get("portal_url") or "").rstrip("/")
    if url.endswith("/password"):
        url = url[: -len("/password")]
    return url


def invite(actor, username, name, email, role_label, ip):
    role = ROLE_KEYS.get(role_label, role_label)
    if role not in ROLES:
        raise AppError("권한을 고르세요", role_label, "")
    _check_new_admin(username, name, email)
    aid = store.x("INSERT INTO admins(username, name, email, role, status, created_at, created_by) VALUES (?,?,?,?,?,?,?)",
                  (username, name, email, role, "pending", util.ts(), actor["username"]))
    tok = _link(aid, "invite")
    store.log("change", "관리자 초대", actor=actor["username"], ip=ip, target=username,
              detail={"category": "관리자·권한", "diff": "권한 %s, 링크 24시간" % ROLES[role]})
    url = "%s/invite/%s" % (base_url(), tok)
    res = mailer.send("invite", email, "[VPN OTP] 웹 관리자 등록 초대",
                      "%s 님,\n\nVPN OTP 관리 웹의 관리자(%s)로 초대되었습니다.\n아래 링크를 관리부서 사내망에서 열어 24시간 안에 비밀번호와 OTP 를 등록하세요.\n\n%s\n\n"
                      "링크는 한 번만 쓸 수 있습니다. 본인이 요청한 것이 아니면 무시하세요.\n" % (name, ROLES[role], url),
                      actor=actor["username"], ip=ip)
    return res, url


def reregister(actor, admin_id, ip):
    a = get(admin_id)
    if not a:
        raise AppError("관리자가 없습니다", "", "")
    tok = _link(a["id"], "reregister")
    store.log("change", "관리자 재등록 링크", actor=actor["username"], ip=ip, target=a["username"],
              detail={"category": "관리자·권한", "diff": "비밀번호·OTP 재등록 링크 24시간"})
    url = "%s/invite/%s" % (base_url(), tok)
    res = mailer.send("reregister", a["email"], "[VPN OTP] 웹 관리자 재등록",
                      "%s 님,\n\n관리 웹 비밀번호·OTP 를 다시 등록하는 링크입니다 (24시간, 1회).\n\n%s\n" % (a["name"], url),
                      actor=actor["username"], ip=ip)
    return res, url


def reinvite(actor, admin_id, ip):
    a = get(admin_id)
    if not a or a["status"] != "pending":
        raise AppError("등록 대기 중인 관리자가 아닙니다", "이미 등록을 마쳤거나 지워졌습니다", "등록을 마친 관리자는 '재등록 링크'를 쓰세요")
    tok = _link(a["id"], "invite")
    store.log("change", "관리자 초대 다시", actor=actor["username"], ip=ip, target=a["username"],
              detail={"category": "관리자·권한", "diff": "새 초대 링크 24시간 (이전 링크 만료)"})
    url = "%s/invite/%s" % (base_url(), tok)
    res = mailer.send("invite", a["email"], "[VPN OTP] 웹 관리자 등록 초대",
                      "%s 님,\n\nVPN OTP 관리 웹의 관리자(%s)로 초대되었습니다.\n아래 링크를 관리부서 사내망에서 열어 24시간 안에 비밀번호와 OTP 를 등록하세요.\n\n%s\n\n"
                      "링크는 한 번만 쓸 수 있습니다. 본인이 요청한 것이 아니면 무시하세요.\n" % (a["name"], ROLES[a["role"]], url),
                      actor=actor["username"], ip=ip)
    return res, url


def link_admin(tok):
    r = store.q1("SELECT * FROM admin_links WHERE token_hash=?", (sha(tok or ""),))
    if not r or r["used_at"] or r["expires"] < util.ts():
        return None, r
    return get(r["admin_id"]), r


def complete_link(tok, pw, pw2, secret, otp, ip):
    a, link = link_admin(tok)
    if not a:
        raise AppError("쓸 수 없는 링크입니다", "이미 썼거나 기간(24시간)이 지났습니다", "관리자에게 새 링크를 요청하세요")
    _check_pw(pw, pw2, a["username"])
    st = totp.verify(secret, otp)
    if st is None:
        raise AppError("OTP 6자리가 맞지 않습니다", "앱에 등록한 QR 과 지금 숫자를 확인하세요", "휴대폰 시간이 자동으로 맞춰져 있는지 확인하세요")
    store.x("UPDATE admins SET pw_hash=?, totp=?, totp_used=?, status='active', fail_count=0, locked_until=NULL, pw_changed_at=? WHERE id=?",
            (hash_password(pw), secret, st, util.ts(), a["id"]))
    store.x("UPDATE admin_links SET used_at=? WHERE token_hash=?", (util.ts(), link["token_hash"]))
    store.log("change", "관리자 등록 완료" if link["kind"] == "invite" else "관리자 재등록 완료", actor=a["username"], ip=ip,
              target=a["username"], detail={"category": "관리자·권한", "diff": "비밀번호·OTP 등록"})
    return a


# ---- 권한 · 상태 -----------------------------------------------------------------
def require_admin(actor):
    if actor["role"] != "admin":
        raise AppError("권한이 없습니다", "관리자·권한 변경은 '관리자' 권한만 할 수 있습니다 (지금 권한: %s)" % ROLES.get(actor["role"]), "관리자에게 요청하세요")


def set_role(actor, admin_id, role_label, ip):
    require_admin(actor)
    a = get(admin_id)
    role = ROLE_KEYS.get(role_label, role_label)
    if not a or role not in ROLES:
        raise AppError("권한을 바꾸지 못했습니다", "관리자나 권한 값이 맞지 않습니다", "")
    if a["id"] == actor["id"]:
        raise AppError("자기 권한은 바꿀 수 없습니다", "", "다른 관리자에게 요청하세요")
    if a["role"] == role:
        return
    if a["role"] == "admin" and _active_admin_role_count() <= 1 and a["status"] == "active":
        raise AppError("마지막 '관리자' 권한입니다", "관리자 권한이 한 명도 없으면 권한을 바꿀 수 없게 됩니다", "다른 사람을 먼저 관리자로 만드세요")
    store.x("UPDATE admins SET role=? WHERE id=?", (role, a["id"]))
    store.log("change", "권한 변경", actor=actor["username"], ip=ip, target=a["username"],
              detail={"category": "관리자·권한", "from": ROLES[a["role"]], "to": ROLES[role]})


def _active_admin_role_count():
    return store.q1("SELECT COUNT(*) n FROM admins WHERE role='admin' AND status='active'")["n"]


def set_status(actor, admin_id, status, ip):
    require_admin(actor)
    a = get(admin_id)
    if not a or a["id"] == actor["id"]:
        raise AppError("자기 자신은 중지·삭제할 수 없습니다" if a else "관리자가 없습니다", "", "")
    if status in ("disabled", "delete") and a["role"] == "admin" and a["status"] == "active" and _active_admin_role_count() <= 1:
        raise AppError("마지막 '관리자' 권한입니다", "", "다른 사람을 먼저 관리자로 만드세요")
    if status == "delete":
        store.x("DELETE FROM admins WHERE id=?", (a["id"],))
        store.x("UPDATE sessions SET ended=?, end_reason='관리자 삭제' WHERE admin_id=? AND ended IS NULL", (util.ts(), a["id"]))
        store.log("change", "관리자 삭제", actor=actor["username"], ip=ip, target=a["username"],
                  detail={"category": "관리자·권한", "diff": "권한 %s 말소" % ROLES[a["role"]]})
        return
    store.x("UPDATE admins SET status=? WHERE id=?", (status, a["id"]))
    if status == "disabled":
        store.x("UPDATE sessions SET ended=?, end_reason='관리자 중지' WHERE admin_id=? AND ended IS NULL", (util.ts(), a["id"]))
    store.log("change", "사용 중지" if status == "disabled" else "다시 사용", actor=actor["username"], ip=ip, target=a["username"],
              detail={"category": "관리자·권한", "from": STATUS[a["status"]], "to": STATUS[status]})


def unlock(actor, admin_id, ip):
    a = get(admin_id)
    store.x("UPDATE admins SET fail_count=0, locked_until=NULL WHERE id=?", (admin_id,))
    store.log("web", "관리자 잠금 해제", actor=actor["username"], ip=ip, target=a["username"] if a else "")


def change_own_password(actor, cur, pw, pw2, ip):
    a = get(actor["id"])
    if not check_password(cur, a["pw_hash"]):
        raise AppError("현재 비밀번호가 맞지 않습니다", "", "")
    _check_pw(pw, pw2, a["username"])
    store.x("UPDATE admins SET pw_hash=?, pw_changed_at=? WHERE id=?", (hash_password(pw), util.ts(), a["id"]))
    store.log("web", "내 비밀번호 변경", actor=a["username"], ip=ip)
