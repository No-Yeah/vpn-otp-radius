"""가림 해제, 열람 기록, FreeRADIUS 기록 읽기, 정기 작업(임시 중지 끝, 파기, 해시 기준점), 점검, 정기 점검 찾기."""
import datetime
import json
import os
import re
import threading
import time
import traceback

from . import accounts, adminsvc, config, hclient, mailer, radclient, store, totp, util
from .errors import AppError

UNMASK_ROLES = ("admin", "mask_admin")


# ---- 가림 해제 ---------------------------------------------------------------------
def unmask_window(sess):
    """(해제 중 여부, 끝 시각)"""
    if sess and sess["unmask_until"] and sess["unmask_until"] > util.ts():
        return True, sess["unmask_until"]
    return False, None


def _ulog(action, requester, role, ip="", handler="", reason="", minutes=None, extra=None):
    d = {"role": adminsvc.ROLES.get(role, role), "handler": handler, "reason": reason, "minutes": minutes}
    d.update(extra or {})
    store.log("unmask", action, actor=requester, ip=ip, target=requester, detail=d)


def _clean_reason(reason):
    reason = (reason or "").strip()
    if not (5 <= len(reason) <= 200):
        raise AppError("사유를 넣으세요", "5~200자로 무엇을 왜 보는지 적어야 합니다", "예: 계정 실패 원인 확인 (사용자 문의 #1234)")
    return reason


def _minutes(m):
    s = store.settings_all()
    try:
        m = int(m)
    except (TypeError, ValueError):
        m = int(s["unmask_default"])
    if not (1 <= m <= int(s["unmask_max"])):
        raise AppError("해제 시간이 맞지 않습니다", "1~%s분까지 고를 수 있습니다" % s["unmask_max"], "")
    return m


def unmask_direct(admin, sess, reason, minutes, ip):
    if admin["role"] not in UNMASK_ROLES:
        raise AppError("바로 해제할 권한이 없습니다", "운영자는 신청 후 승인을 받아야 합니다", "'신청'을 쓰세요")
    reason, minutes = _clean_reason(reason), _minutes(minutes)
    until = util.ts(util.now() + datetime.timedelta(minutes=minutes))
    store.x("UPDATE sessions SET unmask_from=?, unmask_until=?, unmask_reason=? WHERE sid_hash=?", (util.ts(), until, reason, sess["sid_hash"]))
    _ulog("바로 해제", admin["username"], admin["role"], ip, handler="본인 (승인 필요 없음)", reason=reason, minutes=minutes)


def unmask_end(admin, sess, ip):
    if sess["unmask_until"]:
        store.x("UPDATE sessions SET unmask_until=NULL, unmask_from=NULL, unmask_reason=NULL WHERE sid_hash=?", (sess["sid_hash"],))
        _ulog("다시 가림", admin["username"], admin["role"], ip, handler="본인", reason="'다시 가리기'를 누름")


def unmask_request(admin, reason, minutes, ip):
    reason, minutes = _clean_reason(reason), _minutes(minutes)
    if store.q1("SELECT 1 FROM unmask_requests WHERE admin_id=? AND status='pending'", (admin["id"],)):
        raise AppError("이미 승인 대기 중인 신청이 있습니다", "", "처리될 때까지 기다리거나 관리자에게 알려 주세요")
    store.x("INSERT INTO unmask_requests(admin_id, reason, minutes, status, created, ip) VALUES (?,?,?,?,?,?)",
            (admin["id"], reason, minutes, "pending", util.ts(), ip))
    _ulog("신청", admin["username"], admin["role"], ip, reason=reason, minutes=minutes)
    approvers = [a["email"] for a in store.q("SELECT email FROM admins WHERE status='active' AND role IN ('admin','mask_admin')")]
    for m in approvers:
        mailer.send("alert", m, "[VPN OTP] 개인정보 가림 해제 신청", "%s(%s) 님이 가림 해제를 신청했습니다.\n사유: %s\n시간: %d분\n"
                    "관리 화면 > 기록 > 가림 해제 이력에서 승인·반려하세요. %s분 안에 처리하지 않으면 만료됩니다.\n" %
                    (admin["username"], adminsvc.ROLES[admin["role"]], reason, minutes, store.setting("req_expire")), actor="시스템")


def pending_requests():
    return store.q("SELECT r.*, a.username, a.role FROM unmask_requests r JOIN admins a ON a.id=r.admin_id WHERE r.status='pending' ORDER BY r.created")


def my_pending(admin):
    return store.q1("SELECT * FROM unmask_requests WHERE admin_id=? AND status='pending'", (admin["id"],))


def handle_request(approver, req_id, approve, reject_reason, ip):
    if approver["role"] not in UNMASK_ROLES:
        raise AppError("승인·반려 권한이 없습니다", "관리자와 마스킹 관리자만 처리할 수 있습니다", "")
    r = store.q1("SELECT r.*, a.username, a.role FROM unmask_requests r JOIN admins a ON a.id=r.admin_id WHERE r.id=?", (req_id,))
    if not r or r["status"] != "pending":
        raise AppError("처리할 수 없는 신청입니다", "이미 처리됐거나 만료됐습니다", "")
    handler = "%s (%s)" % (approver["username"], adminsvc.ROLES[approver["role"]])
    if approve:
        until = util.ts(util.now() + datetime.timedelta(minutes=r["minutes"]))
        store.x("UPDATE unmask_requests SET status='approved', handled_by=?, handled_at=? WHERE id=?", (approver["id"], util.ts(), req_id))
        store.x("UPDATE sessions SET unmask_from=?, unmask_until=?, unmask_reason=? WHERE admin_id=? AND ended IS NULL",
                (util.ts(), until, r["reason"], r["admin_id"]))
        _ulog("승인", r["username"], r["role"], ip, handler=handler, reason=r["reason"], minutes=r["minutes"])
    else:
        rr = (reject_reason or "").strip()
        if not rr:
            raise AppError("반려 이유를 넣으세요", "운영자 화면에 보이고 기록에 남습니다", "")
        store.x("UPDATE unmask_requests SET status='rejected', handled_by=?, handled_at=?, reject_reason=? WHERE id=?",
                (approver["id"], util.ts(), rr, req_id))
        _ulog("반려", r["username"], r["role"], ip, handler=handler, reason="반려 이유: " + rr, minutes=r["minutes"])


def apply_approved_on_login(admin_id, sid_hash):
    r = store.q1("SELECT * FROM unmask_requests WHERE admin_id=? AND status='approved' ORDER BY handled_at DESC LIMIT 1", (admin_id,))
    if r:
        until = util.ts(util.parse_ts(r["handled_at"]) + datetime.timedelta(minutes=r["minutes"]))
        if until > util.ts():
            store.x("UPDATE sessions SET unmask_from=?, unmask_until=?, unmask_reason=? WHERE sid_hash=?", (r["handled_at"], until, r["reason"], sid_hash))


# ---- 열람 기록 -------------------------------------------------------------------
def log_access(admin, ip, sid, action, subjects, masked, where, reason="", count=None):
    subjects = [s for s in subjects if s]
    h = util.now().hour
    store.log("access", action, actor=admin["username"], ip=ip, sid=sid, target=subjects[0] if subjects else "",
              detail={"subjects": subjects[:500], "masked": masked, "where": where, "reason": reason, "count": count if count is not None else len(subjects),
                      "role": adminsvc.ROLES.get(admin["role"]), "night": h >= 22 or h < 6})
    s = store.settings_all()
    if action == "CSV 내려받기" and (count or 0) > int(s["dl_alert"]):
        for a in store.q("SELECT email FROM admins WHERE status='active' AND role IN ('admin','mask_admin')"):
            mailer.send("alert", a["email"], "[VPN OTP] 대량 다운로드 알림", "%s 님이 %s 에서 %d건을 내려받았습니다 (%s).\n사유: %s\n" %
                        (admin["username"], where, count, "가림" if masked else "가림 해제", reason or "-"), actor="시스템")


PAM_KO = [("ingroup vpnotp-nootp", ""), ("notingroup vpnotp-hold", "로그인 임시 중지 중인 계정"),
          ("ingroup vpnotp", "VPN 계정이 아님 (없는 계정이거나 vpnotp 그룹이 아님)"),
          ("Authentication failure", "비밀번호 또는 OTP 가 틀림"), ("authentication error", "비밀번호 또는 OTP 가 틀림"),
          ("Account expired", "계정 사용 기간 지남"), ("account expired", "계정 사용 기간 지남"),
          ("new authentication token", "비밀번호 기간 지남 또는 변경 강제"), ("Permission denied", "권한 오류 (OTP 시크릿 파일·shadow 권한 확인)"),
          ("User not known", "없는 계정"), ("No such user", "없는 계정")]


def pam_ko(msg):
    """PAM 실패 문구 → 사람이 읽는 원인"""
    for k, v in PAM_KO:
        if k in (msg or "") and v:
            return v
    return ""


AUTH_STATE_KO = {"expired": "비밀번호 사용 기간 지남 (접속 막힘)", "idle": "장기 미사용으로 막힘", "hold": "로그인 임시 중지 중",
                 "none": "관리 웹에 없는 계정"}


def fail_reason(detail):
    """VPN 인증 실패 기록(detail) → 원인 한 줄"""
    return AUTH_STATE_KO.get(detail.get("state"), "") or pam_ko(detail.get("msg") or "") or "비밀번호 또는 OTP 가 틀림"


# ---- FreeRADIUS 기록 읽기 ------------------------------------------------------------
def _tail(path):
    try:
        st = os.stat(path)
    except OSError:
        return []
    r = store.q1("SELECT * FROM ingest WHERE path=?", (path,))
    pos = r["pos"] if r and r["inode"] == st.st_ino and r["pos"] <= st.st_size else 0
    lines = []
    with open(path, "rb") as fh:
        fh.seek(pos)
        data = fh.read(8 * 1024 * 1024)
        cut = data.rfind(b"\n") + 1
        lines = data[:cut].decode("utf-8", "replace").splitlines()
        pos += cut
    store.x("INSERT INTO ingest(path, inode, pos) VALUES (?,?,?) ON CONFLICT(path) DO UPDATE SET inode=excluded.inode, pos=excluded.pos",
            (path, st.st_ino, pos))
    return lines


_ingest_lock = threading.Lock()


def ingest():
    with _ingest_lock:
        return _ingest()


def radlog_paths(prefix):
    """FreeRADIUS 기록 파일: 옛 이름(auth.log, 업그레이드 전) 먼저, 그다음 날짜별(auth-YYYYMMDD.log) 날짜 순"""
    out = []
    legacy = os.path.join(config.RADLOG_DIR, prefix + ".log")
    if os.path.exists(legacy):
        out.append(legacy)
    try:
        names = sorted(n for n in os.listdir(config.RADLOG_DIR) if re.fullmatch(prefix + r"-\d{8}\.log", n))
    except OSError:
        names = []
    return out + [os.path.join(config.RADLOG_DIR, n) for n in names]


def _tail_all(prefix):
    for path in radlog_paths(prefix):
        for line in _tail(path):
            yield line


def _forget_gone():
    """압축하고 지운 기록 파일의 읽은 위치는 지운다"""
    for r in store.q("SELECT path FROM ingest"):
        if r["path"].startswith(config.RADLOG_DIR + "/") and not os.path.exists(r["path"]):
            store.x("DELETE FROM ingest WHERE path=?", (r["path"],))


def _ingest():
    s = store.settings_all()
    n = 0
    for line in _tail_all("auth"):
        f = line.split("\t", 5)
        if len(f) < 5:
            continue
        when, res, src, calling, user = f[:5]
        msg = f[5] if len(f) > 5 else ""
        is_web = src in (config.RADIUS_SOURCE, "127.0.0.1")
        ok = res == "accept"
        a = accounts.get(user)
        state = ""
        if not ok:
            state = ("none" if not a else "expired" if a["pw_expired"] else "idle" if a["idle_blocked"] else "hold" if a["login_hold_until"] else "")
        store.log("auth", "VPN 인증 성공" if ok else "VPN 인증 실패", actor=user, ip=calling, target=user, result="ok" if ok else "fail",
                  detail={"nas": src, "msg": msg, "src": "web" if is_web else "vpn", "calling": calling, "state": state}, when=when or None)
        n += 1
        if is_web or not a:
            continue
        if not a["first_vpn_at"] or (when and when < a["first_vpn_at"]):
            store.x("UPDATE accounts SET first_vpn_at=? WHERE username=?", (when or util.ts(), user))   # 월간 접속 이력 메일 대상
        if ok:
            store.x("UPDATE accounts SET fail_streak=0, last_success_at=? WHERE username=?", (when, user))
        else:
            streak = (a["fail_streak"] or 0) + 1
            store.x("UPDATE accounts SET fail_streak=?, last_fail_at=? WHERE username=?", (streak, when, user))
            cool_ok = not a["last_reset_mail_at"] or util.parse_ts(a["last_reset_mail_at"]) < util.now() - datetime.timedelta(hours=int(s["reset_cool"]))
            if s.get("reset_auto") and streak > int(s["reset_count"]) and cool_ok and not a["pw_expired"]:
                accounts.send_reset_mail(user)
    for line in _tail_all("acct"):
        f = line.split("\t", 8)
        if len(f) < 9:
            continue
        when, status, nas, calling, framed, sid, stime, cause, user = f
        row = store.q1("SELECT * FROM vpn_sessions WHERE session_id=? AND nas_ip=? AND username=?", (sid, nas, user))
        if status == "Start" or (status in ("Interim-Update", "Alive") and not row):
            if not row:
                start = when
                if status != "Start" and stime.isdigit():
                    start = util.ts(util.parse_ts(when) - datetime.timedelta(seconds=int(stime)))
                store.x("INSERT OR IGNORE INTO vpn_sessions(session_id, username, nas_ip, client_ip, framed_ip, started, last_update) VALUES (?,?,?,?,?,?,?)",
                        (sid, user, nas, calling, framed, start, when))
        elif status in ("Interim-Update", "Alive"):
            store.x("UPDATE vpn_sessions SET last_update=?, framed_ip=COALESCE(NULLIF(?, ''), framed_ip) WHERE id=?", (when, framed, row["id"]))
        elif status == "Stop":
            dur = int(stime) if stime.isdigit() else None
            if not row:
                start = util.ts(util.parse_ts(when) - datetime.timedelta(seconds=dur or 0))
                store.x("INSERT OR IGNORE INTO vpn_sessions(session_id, username, nas_ip, client_ip, framed_ip, started, last_update, stopped, duration, cause) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)", (sid, user, nas, calling, framed, start, when, when, dur, cause))
            else:
                store.x("UPDATE vpn_sessions SET stopped=?, last_update=?, duration=?, cause=? WHERE id=?", (when, when, dur, cause, row["id"]))
        if status in ("Start", "Interim-Update", "Alive", "Stop") and when:
            # 접속해 있는 동안도 '사용'으로 센다 (장기 미사용의 마지막 VPN 접속)
            store.x("UPDATE accounts SET last_success_at=? WHERE username=? AND (last_success_at IS NULL OR last_success_at < ?)", (when, user, when))
            store.x("UPDATE accounts SET first_vpn_at=? WHERE username=? AND (first_vpn_at IS NULL OR first_vpn_at > ?)", (when, user, when))
        n += 1
    return n


CAUSE_KO = {"User-Request": "사용자 종료", "Idle-Timeout": "유휴 시간 초과", "Session-Timeout": "세션 시간 초과", "Admin-Reset": "관리자 끊기",
            "Lost-Carrier": "연결 끊김", "Lost-Service": "서비스 끊김", "NAS-Reboot": "장비 재시작", "NAS-Request": "장비 요청", "Port-Error": "포트 오류",
            "Admin-Reboot": "장비 재시작", "": "-", "목록에서 정리": "목록에서 정리"}


# ---- 정기 작업 ------------------------------------------------------------------
def expire_holds():
    now = util.ts()
    for a in store.q("SELECT username FROM accounts WHERE otp_hold_until IS NOT NULL AND otp_hold_until < ?", (now,)):
        try:
            accounts.unhold("시스템", a["username"], "otp", "", auto=True)
        except AppError:
            pass
    for a in store.q("SELECT username FROM accounts WHERE login_hold_until IS NOT NULL AND login_hold_until < ?", (now,)):
        try:
            accounts.unhold("시스템", a["username"], "login", "", auto=True)
        except AppError:
            pass


_pw_last = [0.0]


def expire_passwords(force=False):
    """비밀번호 사용 기간: 기한이 지나면 vpnotp-expired 그룹으로 접속을 막고, 기한 전·기한 지남 때 초기화 링크 메일을 보낸다.
    막는 것은 바로 하고, 메일은 09~18시에만 보낸다. 돌려주는 값: (새로 막음, 새로 풂, 보낸 메일)"""
    if not force and time.time() - _pw_last[0] < 300:
        return None
    _pw_last[0] = time.time()
    s = store.settings_all()
    now = util.now()
    daytime = 9 <= now.hour < 18
    locked = unlocked = mailed = 0
    for a in accounts.all_accounts():
        u = a["username"]
        st, due, left = accounts.pw_state(a, s)
        base = accounts.pw_base(a)
        expired = bool(a["pw_expired"])
        try:
            if st == "expired" and not expired:
                hclient.call("group", user=u, group="expired", on=True)
                store.x("UPDATE accounts SET pw_expired=1, pw_expired_at=? WHERE username=?", (util.ts(), u))
                store.log("change", "비밀번호 기간 지남 (접속 막음)", actor="시스템", target=u,
                          detail={"category": "계정", "from": "사용 가능", "to": "기한 %s 지남 (마지막 변경 %s, %s개월)" % (
                              due.strftime("%Y-%m-%d"), util.short_ts(a["pw_changed_at"]) if a["pw_changed_at"] else "없음", s["pw_max_months"])})
                expired = True
                locked += 1
            elif st != "expired" and expired:
                hclient.call("group", user=u, group="expired", on=False)
                store.x("UPDATE accounts SET pw_expired=0 WHERE username=?", (u,))
                store.log("change", "비밀번호 기간 해제", actor="시스템", target=u,
                          detail={"category": "계정", "from": "기간 지남 (접속 막음)", "to": "해제 (사용 기간 설정이 바뀜)"})
                expired = False
                unlocked += 1
        except AppError as exc:
            store.set_meta("job_error", "%s 비밀번호 기간 처리 실패 %s: %s %s" % (util.ts(), u, exc.message, exc.cause))
            continue
        if not s.get("pw_mail") or not daytime:
            continue
        if expired and not (a["pw_expire_mail_at"] and a["pw_expire_mail_at"] >= base):
            accounts.send_pw_age_mail(u, "expired")
            mailed += 1
        elif st == "soon" and not (a["pw_notice_at"] and a["pw_notice_at"] >= base):
            accounts.send_pw_age_mail(u, "notice")
            mailed += 1
    return locked, unlocked, mailed


_idle_last = [0.0]


def apply_idle(force=False):
    """장기 미사용: 설정이 '로그인 막기'면 기준 날수를 넘은 계정에 로그인 임시 중지(vpnotp-hold)를 걸고,
    '알림만'으로 바꾸거나 기준을 늘리면 자동으로 건 것만 푼다. 관리자가 직접 건 중지는 건드리지 않는다.
    돌려주는 값: (새로 막음, 새로 풂, 보낸 메일)"""
    if not force and time.time() - _idle_last[0] < 300:
        return None
    _idle_last[0] = time.time()
    s = store.settings_all()
    block = s.get("idle_vpn_action") == "block"
    daytime = 9 <= util.now().hour < 18
    locked = unlocked = mailed = 0
    for a in accounts.all_accounts():
        u = a["username"]
        idle, ago, last = accounts.idle_state(a, s)
        try:
            if block and idle and not a["login_hold_until"]:
                reason = "장기 미사용 %d일 (기준 %s일, 마지막 VPN 접속 %s)" % (ago, s["idle_vpn"], util.short_ts(last) if last else "없음")
                hclient.call("group", user=u, group="hold", on=True)
                store.x("UPDATE accounts SET login_hold_until='9999-12-31 00:00:00', login_hold_reason=?, idle_blocked=1, idle_mail_at=NULL WHERE username=?",
                        (reason, u))
                store.log("change", "장기 미사용 로그인 막음", actor="시스템", target=u,
                          detail={"category": "계정", "from": "사용 가능", "to": reason})
                locked += 1
                a = accounts.get(u)
            elif a["idle_blocked"] and (not block or not idle):
                hclient.call("group", user=u, group="hold", on=False)
                store.x("UPDATE accounts SET login_hold_until=NULL, login_hold_reason=NULL, idle_blocked=0 WHERE username=?", (u,))
                store.log("change", "장기 미사용 막힘 해제", actor="시스템", target=u,
                          detail={"category": "계정", "from": "장기 미사용으로 막힘", "to": "해제 (설정이 바뀜: %s)" % (
                              "알림만" if not block else "기준 %s일" % s["idle_vpn"])})
                unlocked += 1
                continue
        except AppError as exc:
            store.set_meta("job_error", "%s 장기 미사용 처리 실패 %s: %s %s" % (util.ts(), u, exc.message, exc.cause))
            continue
        if a["idle_blocked"] and not a["idle_mail_at"] and daytime:
            res = mailer.send("idle", a["email"], "[VPN OTP] 오래 사용하지 않아 VPN 로그인을 막았습니다",
                              "%s 님,\n\nVPN 계정(%s)을 %s일 넘게 사용하지 않아 VPN 로그인을 막았습니다.\n마지막 VPN 접속: %s\n\n"
                              "계속 써야 하면 관리부서에 다시 허용을 요청하세요. 비밀번호와 OTP 는 그대로입니다.\n" % (
                                  a["name"], u, s["idle_vpn"], util.short_ts(a["last_success_at"]) if a["last_success_at"] else "없음"),
                              account=u, actor="자동 (장기 미사용)")
            store.x("UPDATE accounts SET idle_mail_at=? WHERE username=?", (util.ts(), u))
            mailed += res["result"] == "sent"
    return locked, unlocked, mailed


def purge_imports():
    """파일로 추가: 불러온 목록은 30분, 등록 결과는 등록 30분 뒤 지운다 (개인정보 최소 보관). 조직도 파일도 30분."""
    cut = util.ts(util.now() - datetime.timedelta(minutes=30))
    store.x("DELETE FROM imports WHERE (done IS NULL AND created < ?) OR (done IS NOT NULL AND done < ?)", (cut, cut))
    store.x("DELETE FROM org_imports WHERE created < ?", (cut,))


def purge_portal():
    """끝난 부서장 화면 세션 정리 (접속 기록 보관 기간이 지난 것)"""
    keep = int(store.setting("ret_access") or 2)
    store.x("DELETE FROM portal_sessions WHERE ended IS NOT NULL AND ended < ?", (util.ts(util.now() - datetime.timedelta(days=int(365.25 * keep))),))


def monthly_reports():
    from . import reports
    return reports.tick()   # 말일 공휴일 동기화 + 첫 평일 발송 (보내기 직전에 한 번 더 동기화)


# ---- 등록 안 된 계정의 VPN 접속 시도 ------------------------------------------------------
UNKNOWN_DAYS = 30


def unknown_attempts(days=UNKNOWN_DAYS, include_acked=False):
    """관리 웹에 없는 계정으로 VPN 장비에서 들어온 인증 시도 (계정별). 숨긴 계정은 숨긴 뒤 새 시도가 있을 때만 다시 보인다."""
    since = util.ts(util.now() - datetime.timedelta(days=days))
    rows = store.q("SELECT actor, COUNT(*) n, MIN(ts) first, MAX(ts) last, GROUP_CONCAT(DISTINCT ip) ips, "
                   "GROUP_CONCAT(DISTINCT json_extract(detail,'$.nas')) nas FROM events WHERE kind='auth' AND ts>=? "
                   "AND json_extract(detail,'$.src')='vpn' AND json_extract(detail,'$.state')='none' GROUP BY actor ORDER BY last DESC", (since,))
    known = {r["username"] for r in store.q("SELECT username FROM accounts")}
    acked = {r["username"]: r["acked_at"] for r in store.q("SELECT * FROM unknown_ack")}
    out = []
    for r in rows:
        u = r["actor"]
        if u in known:
            continue
        if u in acked and r["last"] <= acked[u] and not include_acked:
            continue
        out.append({"user": u, "n": r["n"], "first": r["first"], "last": r["last"], "ips": [x for x in (r["ips"] or "").split(",") if x][:5],
                    "nas": [x for x in (r["nas"] or "").split(",") if x][:3], "acked": acked.get(u)})
    return out


def expire_sessions():
    """오래 아무것도 안 한 관리자 세션을 끝낸다 (화면을 닫고 떠난 경우도 기록에 남게)."""
    idle = int(store.setting("idle_minutes"))
    cut = util.ts(util.now() - datetime.timedelta(minutes=idle))
    for r in store.q("SELECT * FROM sessions WHERE ended IS NULL AND last_seen < ?", (cut,)):
        adminsvc.end_session(r, "자동 로그아웃(작업 없음 %d분)" % idle)


def expire_unmask():
    now = util.ts()
    for srow in store.q("SELECT s.*, a.username, a.role FROM sessions s JOIN admins a ON a.id=s.admin_id WHERE s.unmask_until IS NOT NULL AND s.unmask_until <= ?", (now,)):
        store.x("UPDATE sessions SET unmask_until=NULL, unmask_from=NULL, unmask_reason=NULL WHERE sid_hash=?", (srow["sid_hash"],))
        if not srow["ended"]:
            _ulog("자동 다시 가림", srow["username"], srow["role"], handler="시스템", reason="해제 시간 끝남")
    exp = int(store.setting("req_expire"))
    cutoff = util.ts(util.now() - datetime.timedelta(minutes=exp))
    for r in store.q("SELECT r.*, a.username, a.role FROM unmask_requests r JOIN admins a ON a.id=r.admin_id WHERE r.status='pending' AND r.created < ?", (cutoff,)):
        store.x("UPDATE unmask_requests SET status='expired', handled_at=? WHERE id=?", (now, r["id"]))
        _ulog("신청 만료", r["username"], r["role"], handler="시스템", reason="%d분 동안 승인·반려가 없어 자동 취소" % exp)
    for r in store.q("SELECT * FROM unmask_requests WHERE status='approved'"):
        end = util.parse_ts(r["handled_at"]) + datetime.timedelta(minutes=r["minutes"])
        if end < util.now():
            store.x("UPDATE unmask_requests SET status='done' WHERE id=?", (r["id"],))


def purge():
    s = store.settings_all()
    now = util.now()

    def before(years):
        return util.ts(now - datetime.timedelta(days=int(365.25 * max(1, int(years)))))

    admin_years = max(store.RET_FIXED_ADMIN_YEARS, int(s["ret_change"]))
    cut = [("kind IN ('auth','web','access') AND ts < ?", (before(s["ret_access"]),), "접속기록"),
           ("kind IN ('mail','unmask') AND ts < ?", (before(s["ret_mail"]),), "메일·가림 해제"),
           ("kind='change' AND json_extract(detail,'$.category')='관리자·권한' AND ts < ?", (before(admin_years),), "관리자·권한 변경"),
           ("kind='change' AND COALESCE(json_extract(detail,'$.category'),'')!='관리자·권한' AND ts < ?", (before(s["ret_change"]),), "변경 이력")]
    counts = store.purge_before(cut)
    cur = store.conn().execute("DELETE FROM vpn_sessions WHERE stopped IS NOT NULL AND stopped < ?", (before(s["ret_access"]),))
    counts["VPN 접속"] = cur.rowcount
    store.x("DELETE FROM links WHERE expires < ? AND state != 'active'", (before(1),))
    store.x("DELETE FROM sessions WHERE ended IS NOT NULL AND ended < ?", (before(s["ret_access"]),))
    total = sum(counts.values())
    store.set_meta("last_purge", json.dumps({"ts": util.ts(), "total": total, "counts": counts}, ensure_ascii=False))
    store.log("change", "자동 파기", actor="시스템", target="보관 기간 지난 기록",
              detail={"category": "시스템", "diff": " · ".join("%s %d건" % (k, v) for k, v in counts.items() if v) or "지울 기록 없음"})
    return counts


def sync_shadow(actor="시스템", ip="", s=None):
    """관리 웹 비밀번호 사용 기간 → 모든 VPN 계정 /etc/shadow (최대 사용 일수·경고 일수). 바뀐 계정이 있으면 변경 이력에 남긴다."""
    max_days, warn_days = accounts.shadow_policy(s)
    r = hclient.call("pw_policy", max_days=max_days, warn_days=warn_days, timeout=300)
    if r["changed"] or r["failed"]:
        store.log("change", "서버 비밀번호 기한 맞춤", actor=actor, ip=ip, target="/etc/shadow", result="fail" if r["failed"] else "ok",
                  detail={"category": "계정", "diff": "VPN 계정 %d개 중 %d개를 최대 %s일·경고 %s일로 (chage -M %s -W %s)%s" % (
                      r["total"], len(r["changed"]), r["max_days"], r["warn_days"], r["max_days"], r["warn_days"],
                      ", 실패 %d개: %s" % (len(r["failed"]), ", ".join(f["user"] for f in r["failed"][:5])) if r["failed"] else "")})
    return r


def daily():
    today = util.now().strftime("%Y-%m-%d")
    if store.get_meta("last_daily") == today or util.now().hour < 3:
        return False
    store.set_meta("last_daily", today)
    try:
        sync_shadow()   # 누가 서버에서 chage 로 바꿨어도 매일 관리 웹 설정으로 되돌린다
    except AppError as exc:
        store.set_meta("job_error", "%s 서버 비밀번호 기한 맞춤 실패: %s %s" % (util.ts(), exc.message, exc.cause))
    from . import holidays, org
    org.sync_gecos(None)   # 서버 계정 설명(이름,부서)도 관리 웹 값으로 되돌린다
    purge_portal()
    try:
        holidays.daily()   # 올해·내년 공휴일 계산, 특일 정보 연동(인증키가 있으면), 내년 확인 알림
    except Exception as exc:
        store.set_meta("job_error", "%s 공휴일 처리 실패: %s" % (util.ts(), exc))
    _forget_gone()
    try:
        from . import backupsvc
        backupsvc.push(force=True)   # 누가 서버에서 백업 설정·타이머를 고쳤어도 매일 관리 웹 값으로 되돌린다
    except AppError as exc:
        store.set_meta("job_error", "%s 백업 설정 반영 실패: %s %s" % (util.ts(), exc.message, exc.cause))
    purge()
    store.anchor_today()
    ok, bad, n = store.verify_chain()
    store.set_meta("integrity", json.dumps({"ts": util.ts(), "ok": ok, "bad": bad, "n": n}))
    idle_admins = idle_admin_list()
    if idle_admins:
        for a in store.q("SELECT email FROM admins WHERE status='active' AND role='admin'"):
            mailer.send("alert", a["email"], "[VPN OTP] 오래 안 쓴 웹 관리자", "다음 관리자가 %s일 넘게 로그인하지 않았습니다.\n%s\n업무가 바뀌었으면 권한을 바꾸거나 지우세요.\n" %
                        (store.setting("idle_admin"), "\n".join("- %s (마지막 %s)" % (x["username"], x["last_login"] or "없음") for x in idle_admins)), actor="시스템")
    return True


def idle_admin_list():
    days = int(store.setting("idle_admin"))
    cut = util.ts(util.now() - datetime.timedelta(days=days))
    return store.q("SELECT * FROM admins WHERE status IN ('active','disabled') AND COALESCE(last_login, created_at) < ?", (cut,))


_stop = threading.Event()


def job_loop(interval=20):
    while not _stop.is_set():
        from . import backupsvc
        for fn in (ingest, expire_holds, expire_passwords, apply_idle, expire_sessions, expire_unmask, purge_imports, monthly_reports, daily,
                   backupsvc.watch):
            try:
                fn()
            except Exception:
                store.set_meta("job_error", "%s %s" % (util.ts(), traceback.format_exc()[-800:]))
        _stop.wait(interval)


def start_jobs():
    t = threading.Thread(target=job_loop, daemon=True, name="vpn-otp-jobs")
    t.start()
    return t


# ---- 점검 --------------------------------------------------------------------
def selftest():
    """임시 계정을 만들어 실제 VPN 과 같은 경로로 로그인해 보고 지운다. (상태, 내용, 원인, 조치)"""
    user = "vpnotp-selftest-" + util.token(4).lower().replace("_", "x").replace("-", "x")[:6]
    pw = "St!" + util.token(12)
    secret = totp.new_secret()
    try:
        hclient.call("user_create", user=user, name="vpn-otp 자체 시험", password=pw, secret=secret)
    except AppError as exc:
        return ("bad", "임시 계정을 만들지 못함", exc.cause, exc.fix)
    try:
        lsec = accounts.local_secret()
        r1 = radclient.authenticate(user, pw + totp.now_code(secret, -1), lsec, host=config.RADIUS_HOST, port=config.RADIUS_PORT, source=config.RADIUS_SOURCE, calling="selftest")
        r2 = radclient.authenticate(user, "Wrong!" + util.token(6) + totp.now_code(secret), lsec, host=config.RADIUS_HOST, port=config.RADIUS_PORT, source=config.RADIUS_SOURCE, calling="selftest")
    finally:
        try:
            hclient.call("user_delete", user=user)
        except AppError:
            pass
    if r1["result"] == "accept" and r2["result"] == "reject":
        return ("good", "임시 계정 생성 → 비밀번호+OTP 로그인 허용 → 틀린 비밀번호 거부 → 계정 삭제 (%s)" % user, "", "")
    if r1["result"] == "timeout":
        return ("bad", "인증 서버 응답 없음", "FreeRADIUS 가 꺼졌거나 관리 웹 클라이언트(127.0.0.2) 비밀키가 다릅니다",
                "systemctl status freeradius, 그리고 RADIUS 장비 화면을 한 번 저장해 클라이언트 설정을 다시 쓰세요")
    if r1["result"] != "accept":
        return ("bad", "올바른 비밀번호+OTP 가 거부됨 (%s)" % r1["result"], "PAM(pam_unix 또는 pam_google_authenticator) 단계에서 실패했습니다",
                "서버에서 freeradius -X 로 실행해 로그를 보세요. freerad 가 shadow 그룹인지, OTP 폴더 권한(freerad 700)인지 확인하세요")
    return ("bad", "틀린 비밀번호가 허용됨", "PAM 설정이 비밀번호를 확인하지 않습니다", "/etc/pam.d/radiusd 를 install.sh 로 다시 만드세요")


def run_diag(actor="시스템", ip=""):
    s = store.settings_all()
    items = []

    def add(item, state, detail, cause="", fix=""):
        items.append({"item": item, "state": state, "detail": detail, "cause": cause, "fix": fix})

    try:
        items += hclient.call("diag", timeout=180)["items"]
        add("서버 도우미", "good", "vpn-otp-helper 응답 정상")
    except AppError as exc:
        add("서버 도우미", "bad", exc.message, exc.cause, exc.fix)
    lsec = accounts.local_secret()
    r = radclient.authenticate("vpnotp-probe", "x", lsec or "none", host=config.RADIUS_HOST, port=config.RADIUS_PORT, source=config.RADIUS_SOURCE, calling="diag")
    add("인증 서버 응답", "good" if r["result"] == "reject" else "bad", "응답 정상 (점검용 요청은 정상 거부, %dms)" % r["ms"] if r["result"] == "reject" else r["result"],
        "관리 웹이 FreeRADIUS 에 인증을 물어볼 수 없습니다", "FreeRADIUS 상태와 관리 웹 클라이언트(127.0.0.2) 비밀키를 확인하세요")
    st = selftest()
    add("임시 계정 자동 로그인", st[0], st[1], st[2], st[3])
    for prefix, label in (("auth", "인증 기록 남김"), ("acct", "VPN 접속·종료 기록")):
        paths = radlog_paths(prefix)
        ok = bool(paths)
        add(label, "good" if ok else ("warn" if "접속" in label else "bad"),
            "%s (날짜별 파일 %d개, 매일 00:00 압축)" % (os.path.basename(paths[-1]), len(paths)) if ok else "기록 파일 없음",
            "VPN 장비가 Accounting(1813)을 보내지 않으면 접속 기록이 남지 않습니다" if "접속" in label else "FreeRADIUS 가 인증 기록을 쓰지 못합니다",
            "VPN 장비 RADIUS 설정에서 Accounting 을 켜고 이 서버를 지정하세요" if "접속" in label else "install.sh 를 다시 실행하세요")
    week = util.ts(util.now() - datetime.timedelta(days=7))
    ok_n = store.q1("SELECT COUNT(*) n FROM events WHERE kind='auth' AND result='ok' AND ts>? AND json_extract(detail,'$.src')='vpn'", (week,))["n"]
    acct_n = store.q1("SELECT COUNT(*) n FROM vpn_sessions WHERE started>?", (week,))["n"]
    if ok_n and not acct_n:
        add("VPN 접속 기록 들어옴", "warn", "최근 7일 로그인 성공 %d건, 접속 기록 0건" % ok_n,
            "VPN 장비가 RADIUS Accounting 을 이 서버로 보내지 않아 접속·종료 기록이 남지 않습니다", "VPN 장비 RADIUS 설정에서 Accounting(1813)을 켜고 이 서버를 지정하세요")
    add("접속 허용 IP", "good" if s["admin_cidrs"] else "bad", "관리 %d개, 비밀번호 변경 %d개" % (len(s["admin_cidrs"]), len(s["company_cidrs"])),
        "허용 IP 가 비면 아무도 들어올 수 없습니다", "서버에서 vpn-otp-ctl allow-admin <IP/대역>")
    add("메일 허용 도메인", "good" if s["mail_domains"] else "bad", ", ".join(s["mail_domains"]) or "없음",
        "허용 도메인이 없으면 모든 메일이 차단됩니다", "설정 > 메일 > 허용 도메인에 회사 도메인을 넣으세요")
    mc = mailer.test_connection()
    add("메일 서버 연결", "good" if mc["ok"] else "bad", mc.get("detail") or mc.get("message"), mc.get("cause", ""), mc.get("fix", ""))
    add("초기 비밀번호", "good" if accounts.initial_password() else "bad", "설정됨" if accounts.initial_password() else "없음",
        "없으면 새 계정을 만들 수 없습니다", "설정 > 일반 > 계정·링크에서 정하세요")
    portal = s.get("portal_url") or ""
    add("비밀번호 변경 링크 주소", "good" if portal.startswith("https://") else "bad", portal or "없음",
        "메일 링크가 HTTPS 가 아니면 비밀번호가 암호화되지 않고 전송됩니다", "설정 > 일반에서 https://서버주소/password 로 넣으세요")
    n_admin = store.q1("SELECT COUNT(*) n FROM admins WHERE status='active'")["n"]
    roles = {r["role"]: r["n"] for r in store.q("SELECT role, COUNT(*) n FROM admins WHERE status='active' GROUP BY role")}
    add("관리자 계정", "good" if n_admin >= 2 else "warn", "사용 중 %d명 (관리자 %d, 마스킹 관리자 %d, 운영자 %d)" % (
        n_admin, roles.get("admin", 0), roles.get("mask_admin", 0), roles.get("operator", 0)),
        "관리자가 한 명뿐이면 그 사람이 OTP 를 잃으면 아무도 못 들어옵니다", "설정 > 관리자·권한에서 한 명 더 초대하세요")
    ok, bad, n = store.verify_chain()
    store.set_meta("integrity", json.dumps({"ts": util.ts(), "ok": ok, "bad": bad, "n": n}))
    sy = store.syslog_state()
    add("기록 무결성", "good" if ok else "bad", "기록 %d건 해시 사슬 일치%s" % (n, ", 사본 서버 전송 정상" if sy["ok"] else (", 사본 서버 미설정" if not s["syslog_target"] else "")),
        "기록 %s번이 고쳐졌거나 지워졌습니다" % bad if not ok else "", "DB 파일을 누가 건드렸는지 서버 접속 기록을 확인하고 사본 서버 기록과 비교하세요")
    if s["syslog_target"] and sy["ok"] is False:
        add("기록 사본 전송", "bad", sy["error"], "사본 서버로 기록을 보내지 못합니다", "설정 > 개인정보 보호의 사본 서버 주소와 방화벽을 확인하세요")
    left = store.q1("SELECT COUNT(*) n FROM imports")["n"]
    add("올린 파일 남은 것", "good", "없음 (파일 자체는 저장하지 않고, 불러온 목록은 30분 뒤 지움)" if not left else "불러온 목록 %d건 (30분 안에 지워짐)" % left)
    add("관리자 로그인 잠금", "good", "연속 %s회 실패 시 %s분 잠금" % (s["admin_fail"], s["admin_lock"]))
    max_days, warn_days = accounts.shadow_policy(s)
    want = (max_days or 99999, warn_days if max_days else 7)
    try:
        rows = accounts.all_accounts()
        infos, _ = accounts.linux_infos([a["username"] for a in rows])
        diff = [u for u, i in infos.items() if i.get("exists") and (i.get("pw_max_days"), i.get("pw_warn_days")) != want]
        add("서버 비밀번호 기한 (/etc/shadow)", "bad" if diff else "good",
            ("관리 웹과 다른 계정 %d개: %s" % (len(diff), ", ".join(util.mask_part(u) for u in diff[:5]))) if diff else
            "VPN 계정 %d개 모두 최대 %s일·경고 %s일 (관리 웹 %s)" % (len(infos), want[0], want[1],
                                                         "%s개월" % s["pw_max_months"] if max_days else "기한 없음"),
            "누가 서버에서 chage 로 직접 바꿨거나 적용이 실패했습니다", "설정 > 일반 > 비밀번호 사용 기간을 다시 저장하거나 서버에서 vpn-otp-ctl apply")
        from . import org
        want_g = {i["user"]: org.gecos_text(i["name"], i["dept"]) for i in org.gecos_items(None)}
        gdiff = [u for u, i in infos.items() if i.get("exists") and u in want_g and i.get("gecos") != want_g[u]]
        add("서버 계정 설명 (/etc/passwd 이름,부서)", "bad" if gdiff else "good",
            ("관리 웹과 다른 계정 %d개: %s" % (len(gdiff), ", ".join(util.mask_part(u) for u in gdiff[:5]))) if gdiff else
            "VPN 계정 %d개 모두 관리 웹의 이름·부서와 같음" % len(want_g),
            "누가 서버에서 usermod·chfn 으로 직접 바꿨거나 적용이 실패했습니다", "조직도를 한 번 저장하거나 서버에서 vpn-otp-ctl apply")
    except AppError as exc:
        add("서버 비밀번호 기한 (/etc/shadow)", "bad", exc.message, exc.cause, exc.fix)
    from . import holidays
    hw = holidays.warnings()
    yrs = " · ".join("%d년 %s" % (y, holidays.STATUS_LABEL.get((holidays.year_row(y) or {"status": "없음"})["status"], "없음"))
                     for y in (util.now().year, util.now().year + 1))
    if hw:
        lv, t, c, fx = sorted(hw, key=lambda x: x[0] != "bad")[0]
        add("공휴일 자료 (월간 메일 발송일)", lv, "%s · %s" % (t, yrs), c, fx)
    else:
        add("공휴일 자료 (월간 메일 발송일)", "good", yrs)
    from . import backupsvc
    backupsvc.watch(force=True)
    bal = backupsvc.alerts()
    if bal:
        b0 = bal[0]
        add("백업·로그 압축", b0["level"], "%s%s" % (b0["title"], " 외 %d건" % (len(bal) - 1) if len(bal) > 1 else ""), b0["cause"], b0["fix"])
    else:
        bst = backupsvc.state()
        add("백업·로그 압축", "good", "시스템 백업 마지막 성공 %s · 로그 압축 마지막 성공 %s" % (
            util.short_ts((bst.get("last_ok") or {}).get("backup")) or "없음", util.short_ts((bst.get("last_ok") or {}).get("logarchive")) or "없음"))
    add("기록 보관", "good", "접속기록 %s년, 관리자·권한 변경 %d년, 기간 지난 기록 매일 03:00 자동 파기" % (
        s["ret_access"], max(3, int(s["ret_change"]))))
    accts = account_checks(s)
    nbad = sum(1 for a in accts if a["state"] == "bad")
    nwarn = sum(1 for a in accts if a["state"] == "warn")
    add("계정 상태", "good" if not nbad else "bad", "계정 %d개 중 문제 %d개, 주의 %d개" % (len(accounts.all_accounts()), nbad, nwarn),
        "만료·잠김·시크릿 오류 등으로 VPN 로그인이 안 되는 계정이 있습니다" if nbad else "", "아래 '계정별 점검'에서 계정마다 원인과 조치를 확인하세요")
    res = {"ts": util.ts(), "items": items, "accounts": accts, "by": actor}
    store.set_meta("diag_last", json.dumps(res, ensure_ascii=False))
    store.log("web", "전체 점검 실행", actor=actor, ip=ip, detail={"bad": sum(1 for i in items if i["state"] == "bad"), "warn": sum(1 for i in items if i["state"] == "warn")})
    return res


def account_checks(s=None):
    s = s or store.settings_all()
    rows = accounts.all_accounts()
    infos, orphans = accounts.linux_infos([a["username"] for a in rows])
    out = []
    for a in rows:
        info = infos.get(a["username"])
        for title, cause, fix in accounts.checks_for(a, info, s):
            out.append({"user": a["username"], "state": "bad", "item": title, "cause": cause, "fix": fix})
        pst, pdue, pleft = accounts.pw_state(a, s)
        if pst == "soon":
            out.append({"user": a["username"], "state": "warn", "item": "비밀번호 기한 D-%d" % pleft,
                        "cause": "%s 에 비밀번호 사용 기간(%s개월)이 끝나 VPN 접속이 막힙니다" % (pdue.strftime("%Y-%m-%d"), s["pw_max_months"]),
                        "fix": "사용자가 안내 메일의 링크로 바꾸게 하세요 (안내 메일: %s)" % (util.short_ts(a["pw_notice_at"]) if a["pw_notice_at"] else "아직 안 보냄")})
        if info and info.get("pw_expires_in") is not None and 0 <= info["pw_expires_in"] <= 14:
            out.append({"user": a["username"], "state": "warn", "item": "비밀번호 곧 만료", "cause": "%d일 뒤 비밀번호 사용 기간이 끝납니다" % info["pw_expires_in"],
                        "fix": "사용자에게 변경을 안내하거나 '메일 재발송'으로 변경 링크를 보내세요"})
        if info and info.get("acct_expires_in") is not None and 0 <= info["acct_expires_in"] <= 14:
            out.append({"user": a["username"], "state": "warn", "item": "계정 곧 만료", "cause": "%d일 뒤 계정 사용 기간이 끝납니다" % info["acct_expires_in"], "fix": "계속 쓸 계정이면 기한을 늘리세요"})
        idle, ago, lastv = accounts.idle_state(a, s)
        if idle and not a["idle_blocked"]:
            last = a["last_success_at"] or a["created_at"]
            out.append({"user": a["username"], "state": "warn", "item": "오래 안 씀",
                        "cause": "마지막 VPN 접속 %s (%d일, 기준 %s일)" % (util.short_ts(a["last_success_at"]) if a["last_success_at"] else "없음(만든 날 기준)", util.ago_days(last), s["idle_vpn"]),
                        "fix": "퇴사·전보 여부를 확인하고 로그인 임시 중지 또는 삭제"})
    for u in orphans:
        out.append({"user": u, "state": "warn", "item": "관리 웹에 없는 VPN 계정", "cause": "서버에는 vpnotp 그룹 계정이 있지만 관리 웹 목록에 없습니다",
                    "fix": "서버에서 직접 만든 계정인지 확인하고, 필요 없으면 userdel 로 지우세요"})
    for a in idle_admin_list():
        out.append({"user": a["username"], "admin": True, "state": "warn", "item": "관리자 오래 안 씀",
                    "cause": "마지막 로그인 %s (기준 %s일)%s" % (a["last_login"] or "없음", s["idle_admin"], ", 사용 중지 상태" if a["status"] == "disabled" else ""),
                    "fix": "다시 쓸 일이 없으면 설정 > 관리자·권한에서 삭제"})
    return out


# ---- 기록 정기 점검 -------------------------------------------------------------
def review_period(s=None, ref=None):
    """(점검 대상 이름, 시작, 끝, 기한)"""
    s = s or store.settings_all()
    ref = ref or util.now()
    cyc = s.get("review_cycle", "매월")
    if cyc == "매주":
        start = (ref - datetime.timedelta(days=ref.weekday() + 7)).replace(hour=0, minute=0, second=0)
        end = start + datetime.timedelta(days=7)
        name = "%s 주" % start.strftime("%m-%d")
    elif cyc == "분기":
        qn = (ref.month - 1) // 3
        y = ref.year if qn else ref.year - 1
        qn = qn - 1 if qn else 3
        start = datetime.datetime(y, qn * 3 + 1, 1)
        end = datetime.datetime(y + (1 if qn == 3 else 0), 1 if qn == 3 else qn * 3 + 4, 1)
        name = "%d년 %d분기" % (y, qn + 1)
    else:
        first = ref.replace(day=1, hour=0, minute=0, second=0)
        end = first
        start = (first - datetime.timedelta(days=1)).replace(day=1)
        name = "%d월분" % start.month
    due = end + datetime.timedelta(days=int(s.get("review_due", 10)))
    return name, util.ts(start), util.ts(end), util.ts(due)


def review_findings(start, end):
    s = store.settings_all()
    out = []
    night = store.q("SELECT * FROM events WHERE kind='access' AND ts>=? AND ts<? AND json_extract(detail,'$.night')=1 ORDER BY ts", (start, end))
    if night:
        out.append(("밤(22시~6시) 개인정보 열람", "%d건 · %s %s%s" % (len(night), night[0]["actor"], util.short_ts(night[0]["ts"]), " 외 %d건" % (len(night) - 1) if len(night) > 1 else ""),
                    "access", {"night": 1}))
    for r in store.q("SELECT actor, COUNT(*) n FROM events WHERE kind='unmask' AND action IN ('바로 해제','승인') AND ts>=? AND ts<? GROUP BY actor HAVING n>=5", (start, end)):
        out.append(("가림 해제가 잦음", "%s %d회 (기준 5회)" % (r["actor"], r["n"]), "unmask", {"user": r["actor"]}))
    for r in store.q("SELECT * FROM events WHERE kind='access' AND action='CSV 내려받기' AND ts>=? AND ts<? AND json_extract(detail,'$.count')>?", (start, end, int(s["dl_alert"]))):
        d = json.loads(r["detail"])
        out.append(("대량 다운로드", "%s %s건, %s%s" % (r["actor"], format(d.get("count", 0), ","), "가림" if d.get("masked") else "가림 해제",
                                                    ", 사유 있음" if d.get("reason") else ""), "access", {"user": r["actor"]}))
    denied = store.q("SELECT ip, COUNT(*) n FROM events WHERE kind='web' AND action='접속 차단' AND ts>=? AND ts<? GROUP BY ip ORDER BY n DESC", (start, end))
    if denied:
        out.append(("허용 IP 밖 관리 웹 접근", "%d건 · %s" % (sum(r["n"] for r in denied), ", ".join(r["ip"] for r in denied[:3])), "web", {"denied": 1}))
    return out


def save_review(admin, period, result, note, ip):
    if result not in ("이상 없음", "조치 필요"):
        raise AppError("점검 결과를 고르세요", "이상 없음 또는 조치 필요", "")
    if result == "조치 필요" and not (note or "").strip():
        raise AppError("조치 내용을 적으세요", "조치 필요면 무엇을 했는지 적어야 합니다", "")
    store.x("INSERT INTO reviews(period, admin, ts, result, note) VALUES (?,?,?,?,?)", (period, admin["username"], util.ts(), result, (note or "").strip()[:1000]))
    store.log("web", "기록 정기 점검", actor=admin["username"], ip=ip, detail={"period": period, "result": result})
