"""백업 알림: 실패하거나 백업이 안 돌면 메일·웹훅으로 알린다.

- 경고(backupsvc.compute_alerts)마다 붙은 key 로 같은 문제는 한 번만 보낸다.
- 문제가 모두 풀리면 '정상으로 돌아옴'을 한 번 보낸다 (끌 수 있음).
- 모든 곳으로 못 보냈으면 30분 뒤 다시 보낸다. 못 보낸 것은 화면 경고에 나온다.
- 웹훅 주소·서명 비밀값은 주소 안에 토큰이 들어 있는 경우가 많아 DB 가 아니라 /etc/vpn-otp 파일(vpnotpweb 600)에 둔다.
"""
import datetime
import hashlib
import hmac
import json
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from . import config, mailer, store, util
from .errors import AppError

HOOK_URL_FILE = os.path.join(config.ETC_DIR, "backup_webhook_url")
HOOK_SECRET_FILE = os.path.join(config.ETC_DIR, "backup_webhook_secret")
RETRY_MIN = 30
EVENT_LABEL = {"problem": "문제 생김", "recovered": "정상으로 돌아옴", "test": "시험"}


# ---- 설정 ------------------------------------------------------------------------------
def _read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _write(path, value):
    if not value:
        try:
            os.remove(path)
        except OSError:
            pass
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    os.chmod(path, 0o600)


def hook_url():
    return _read(HOOK_URL_FILE)


def hook_secret():
    return _read(HOOK_SECRET_FILE)


def mask_url(url):
    """주소 안 토큰을 화면·기록에 남기지 않게 scheme://호스트/… 만"""
    if not url:
        return ""
    p = urllib.parse.urlsplit(url)
    return "%s://%s/…" % (p.scheme, p.hostname or "")


def check_url(url):
    p = urllib.parse.urlsplit(url)
    if len(url) > 500 or p.scheme not in ("https", "http") or not p.hostname or any(c.isspace() for c in url):
        raise AppError("웹훅 주소가 맞지 않습니다", "https:// 또는 http:// 로 시작하는 주소 하나여야 합니다 (500자 이하, 공백 없음)",
                       "받는 쪽에서 만든 웹훅 주소를 그대로 붙여 넣으세요. 예: https://hooks.example.com/vpn-otp/XXXX")
    if p.username or p.password:
        raise AppError("웹훅 주소에 계정·비밀번호를 넣을 수 없습니다", mask_url(url), "주소 안 토큰을 쓰거나 '서명 비밀값'을 쓰세요")
    return url


def set_hook(url=None, secret=None):
    if url is not None:
        _write(HOOK_URL_FILE, check_url(url) if url else "")
    if secret is not None:
        if len(secret) > 200 or "\n" in secret:
            raise AppError("서명 비밀값이 맞지 않습니다", "200자 이하 한 줄이어야 합니다", "")
        _write(HOOK_SECRET_FILE, secret)


def admin_emails():
    return [r["email"] for r in store.q("SELECT email FROM admins WHERE status='active' AND role='admin' AND COALESCE(email,'')!='' ORDER BY username")]


def recipients(s=None):
    s = s or store.settings_all()
    if not s.get("backup_notify_on"):
        return []
    if s.get("backup_notify_to") == "custom":
        return list(s.get("backup_notify_emails") or [])
    return admin_emails()


def channels(s=None):
    """지금 켜진 알림 곳 설명 (현황 화면 한 줄용)"""
    s = s or store.settings_all()
    out = []
    if s.get("backup_notify_on"):
        n = len(recipients(s))
        out.append("메일 %s %d명" % ("관리자" if s.get("backup_notify_to") != "custom" else "지정한", n))
    if s.get("backup_hook_on") and hook_url():
        out.append("웹훅 %s" % mask_url(hook_url()))
    return out


# ---- 내용 ------------------------------------------------------------------------------
def _url():
    from . import adminsvc
    b = adminsvc.base_url()
    return (b + "/admin/settings/backup") if b else "https://<서버 주소>/admin/settings/backup"


def build(event, open_items, new_items, actor=""):
    host = socket.gethostname()
    if event == "problem":
        head = new_items[0]["title"] + (" 외 %d건" % (len(new_items) - 1) if len(new_items) > 1 else "")
        subject = "[VPN OTP] 백업 문제: %s" % head
        lead = "%s 서버 백업에 문제가 생겼습니다." % host
    elif event == "recovered":
        subject = "[VPN OTP] 백업 정상으로 돌아옴"
        lead = "%s 서버의 백업 문제가 모두 풀렸습니다." % host
    else:
        subject = "[VPN OTP] 백업 알림 시험"
        lead = "백업 알림이 잘 오는지 시험으로 보냈습니다 (보낸 사람: %s)." % (actor or "-")
    url = _url()
    lines = [lead, ""]
    for title, its in (("새 문제", new_items), ("지금 남아 있는 문제 전체", open_items if len(open_items) > len(new_items) else [])):
        if not its:
            continue
        lines.append("%s %d건" % (title, len(its)))
        for i in its:
            lines.append("- %s" % i["title"])
            if i.get("cause"):
                lines.append("  원인: %s" % i["cause"])
            if i.get("fix"):
                lines.append("  조치: %s" % i["fix"])
        lines.append("")
    lines += ["자세히 보기: %s" % url, "", "같은 문제는 한 번만 보냅니다. 받는 곳은 설정 > 백업 > 알림에서 바꿉니다."]
    text = "\n".join(lines)
    rows = "".join(
        '<tr><td style="padding:8px 10px;border-top:1px solid #e5e7eb;border-left:3px solid %s"><b>%s</b>%s%s</td></tr>' % (
            "#dc2626" if i["level"] == "bad" else "#d97706", util.e(i["title"]),
            '<div style="color:#374151;margin-top:4px">원인: %s</div>' % util.e(i["cause"]) if i.get("cause") else "",
            '<div style="color:#374151;margin-top:2px">조치: %s</div>' % util.e(i["fix"]) if i.get("fix") else "")
        for i in (new_items or []))
    html = ('<div style="font-family:sans-serif;font-size:14px;color:#111827"><p>%s</p>%s'
            '<p><a href="%s">설정 &gt; 백업에서 자세히 보기</a></p><p style="color:#6b7280;font-size:12px">같은 문제는 한 번만 보냅니다. 받는 곳은 설정 &gt; 백업 &gt; 알림에서 바꿉니다.</p></div>') % (
        util.e(lead), ('<table style="border-collapse:collapse;width:100%%;max-width:640px">%s</table>' % rows) if rows else "", util.e(url))
    strip = lambda its: [{k: i.get(k, "") for k in ("level", "title", "cause", "fix", "key")} for i in its]
    payload = {"event": "backup." + event, "host": host, "time": util.ts(), "summary": subject.replace("[VPN OTP] ", ""),
               "new": strip(new_items), "open": strip(open_items), "url": url}
    return subject, text, html, payload


# ---- 보내기 ----------------------------------------------------------------------------
def _hook_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        fix = {401: "주소 안 토큰이나 서명 비밀값이 받는 쪽과 같은지 확인하세요", 403: "주소 안 토큰이나 서명 비밀값이 받는 쪽과 같은지 확인하세요",
               404: "웹훅 주소가 맞는지(지워진 웹훅인지) 확인하세요", 410: "받는 쪽에서 웹훅이 지워졌습니다. 새로 만들어 주소를 바꾸세요"}.get(
            exc.code, "받는 쪽 서버 문제일 수 있습니다. 잠시 뒤 '시험 웹훅 보내기'로 다시 확인하세요" if exc.code >= 500 else "받는 쪽이 요구하는 형식(JSON/메신저 호환)인지 확인하세요")
        return "웹훅 주소가 HTTP %d 로 거절했습니다" % exc.code, fix
    reason = getattr(exc, "reason", exc)
    r = str(reason)
    if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in r:
        return "웹훅 주소의 HTTPS 인증서를 믿을 수 없습니다 (%s)" % r[:120], "사내 인증서면 서버에 CA 인증서를 넣으세요 (/usr/local/share/ca-certificates 에 두고 update-ca-certificates)"
    if isinstance(reason, socket.gaierror) or "Name or service not known" in r or "Temporary failure in name resolution" in r:
        return "웹훅 주소의 이름을 찾지 못했습니다 (DNS)", "주소가 맞는지, 이 서버의 DNS 설정을 확인하세요"
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in r:
        return "웹훅 주소가 10초 안에 답하지 않았습니다", "이 서버에서 밖으로 나가는 방화벽을 확인하세요. 프록시가 필요하면 /etc/default/vpn-otp 에 https_proxy= 를 넣고 vpn-otp-web 을 다시 시작하세요"
    if "refused" in r:
        return "웹훅 주소가 연결을 거부했습니다", "주소·포트가 맞는지 확인하세요"
    return "웹훅을 보내지 못했습니다: %s" % r[:160], "주소와 이 서버의 바깥 연결(방화벽·프록시)을 확인하세요"


def post_hook(url, payload, fmt, secret, timeout=10):
    """돌려주는 값: (result, 내용, 원인, 조치)"""
    if fmt == "text":
        t = payload["summary"]
        for i in payload["new"]:
            t += "\n• %s%s%s" % (i["title"], (" — 원인: " + i["cause"]) if i.get("cause") else "", (" / 조치: " + i["fix"]) if i.get("fix") else "")
        body = json.dumps({"text": t + "\n" + payload["url"]}, ensure_ascii=False).encode()
    else:
        body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8", "User-Agent": "vpn-otp/%s" % config.VERSION, "X-Vpnotp-Event": payload["event"]})
    if secret:
        req.add_header("X-Vpnotp-Signature", "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "sent", "HTTP %d" % r.status, "", ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        cause, fix = _hook_error(exc)
        return "failed", "", cause, fix


def send(event, open_items, new_items, actor="시스템", ip="", only=None):
    """켜진 곳 모두로 보낸다. only: 'mail'|'hook' (시험 보내기). [{channel, to, result, cause, fix}]"""
    s = store.settings_all()
    subject, text, html, payload = build(event, open_items, new_items, actor)
    out = []
    if only in (None, "mail") and (s.get("backup_notify_on") or only == "mail"):
        tos = recipients(dict(s, backup_notify_on=True))
        if not tos:
            out.append({"channel": "메일", "to": "", "result": "failed", "cause": "받는 사람이 없습니다",
                        "fix": "관리자 권한 계정에 메일이 없거나 '따로 정하기' 목록이 비었습니다. 설정 > 백업 > 알림에서 받는 사람을 넣으세요"})
        for to in tos:
            r = mailer.send("backup", to, subject, text, actor=actor, ip=ip, html=html)
            out.append({"channel": "메일", "to": to, "result": r["result"], "cause": r["cause"], "fix": r["fix"]})
    url = hook_url()
    if only in (None, "hook") and ((s.get("backup_hook_on") and url) or only == "hook"):
        if not url:
            out.append({"channel": "웹훅", "to": "", "result": "failed", "cause": "웹훅 주소가 없습니다", "fix": "설정 > 백업 > 알림에 주소를 넣고 저장하세요"})
        else:
            res, detail, cause, fix = post_hook(url, payload, s.get("backup_hook_format") or "json", hook_secret())
            store.log("change", "백업 알림 웹훅", actor=actor, ip=ip, target=mask_url(url), result="ok" if res == "sent" else "fail",
                      detail={"category": "백업", "diff": "%s · %s%s" % (EVENT_LABEL[event], payload["summary"], (" · " + detail) if detail else ""),
                              "cause": cause, "fix": fix})
            out.append({"channel": "웹훅", "to": mask_url(url), "result": res, "cause": cause, "fix": fix})
    return out


def last_error():
    try:
        return json.loads(store.get_meta("backup_notify_err") or "null")
    except ValueError:
        return None


def _record(results):
    bad = [r for r in results if r["result"] != "sent"]
    if bad:
        b = bad[0]
        store.set_meta("backup_notify_err", json.dumps({"ts": util.ts(), "channel": b["channel"], "cause": b["cause"], "fix": b["fix"]}, ensure_ascii=False))
    elif results:
        store.set_meta("backup_notify_err", "")
    return bad


def notify(items, now=None):
    """경고 목록이 바뀔 때마다 부름 (backupsvc.watch). 새 문제만 보낸다."""
    now = now or util.now()
    s = store.settings_all()
    on = s.get("backup_notify_on") or (s.get("backup_hook_on") and hook_url())
    if not on:
        store.set_meta("backup_notified", "{}")
        return []
    levels = {"bad", "warn"} if s.get("backup_notify_warn") else {"bad"}
    active = {}
    for i in items:
        if i["level"] in levels and i.get("key") and i["key"] != "notify":
            active.setdefault(i["key"], i)
    try:
        notified = json.loads(store.get_meta("backup_notified") or "{}")
    except ValueError:
        notified = {}
    retry_at = store.get_meta("backup_notify_retry") or ""
    if retry_at and util.ts(now) < retry_at:
        return []
    results, ok = [], True
    new = [i for k, i in active.items() if k not in notified]
    if new:
        results = send("problem", list(active.values()), new)
        ok = any(r["result"] == "sent" for r in results)
        if ok:
            for i in new:
                notified[i["key"]] = util.ts(now)
    elif not active and notified:
        if s.get("backup_notify_recover"):
            results = send("recovered", [], [])
            ok = any(r["result"] == "sent" for r in results)
        if ok:
            notified = {}
    if active:
        notified = {k: v for k, v in notified.items() if k in active}   # 풀린 문제는 잊는다 (다시 생기면 다시 보냄)
    _record(results)
    store.set_meta("backup_notify_retry", "" if ok else util.ts(now + datetime.timedelta(minutes=RETRY_MIN)))
    store.set_meta("backup_notified", json.dumps(notified, ensure_ascii=False))
    return results


def history(n=8):
    """최근 보낸 알림 (메일은 메일 발송 기록, 웹훅은 변경 이력에서)"""
    rows = store.q("SELECT ts, kind, action, target, result, detail FROM events WHERE (kind='mail' AND action='backup') OR "
                   "(kind='change' AND action='백업 알림 웹훅') ORDER BY id DESC LIMIT ?", (n,))
    out = []
    for r in rows:
        d = json.loads(r["detail"] or "{}")
        if r["kind"] == "mail":
            out.append({"ts": r["ts"], "channel": "메일", "to": d.get("to", ""), "what": (d.get("subject") or "").replace("[VPN OTP] ", ""),
                        "ok": r["result"] == "sent", "cause": d.get("cause", "")})
        else:
            out.append({"ts": r["ts"], "channel": "웹훅", "to": r["target"], "what": d.get("diff", ""), "ok": r["result"] == "ok", "cause": d.get("cause", "")})
    return out
