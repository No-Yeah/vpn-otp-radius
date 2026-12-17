"""메일 보내기: 허용 도메인(화이트리스트) 검사, SMTP 발송, 결과 기록."""
import email.message
import email.utils
import os
import smtplib
import socket
import ssl
import subprocess

from . import config, store, util


def qr_png(text):
    try:
        r = subprocess.run(["qrencode", "-t", "PNG", "-s", "6", "-m", "2", "-o", "-", text], capture_output=True, timeout=10)
        return r.stdout if r.returncode == 0 else None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None


def qr_svg(text):
    try:
        r = subprocess.run(["qrencode", "-t", "SVG", "--inline", "-s", "5", "-m", "2", "-o", "-", text], capture_output=True, timeout=10)
        return r.stdout.decode() if r.returncode == 0 else ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def smtp_password():
    try:
        with open(config.SMTP_PW_FILE) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _connect(s):
    host, port = s["smtp_host"], int(s["smtp_port"] or 25)
    if not host:
        raise MailFail("메일 서버 설정이 없습니다", "설정 > 메일에 SMTP 서버가 비어 있습니다", "설정 > 메일에서 서버 주소를 넣으세요")
    ctx = ssl.create_default_context()
    if not s.get("smtp_verify", True):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        if s.get("smtp_security") == "ssl":
            cli = smtplib.SMTP_SSL(host, port, timeout=15, context=ctx)
        else:
            cli = smtplib.SMTP(host, port, timeout=15)
            cli.ehlo()
            if s.get("smtp_security") == "auto" and cli.has_extn("starttls"):
                cli.starttls(context=ctx)
                cli.ehlo()
            elif s.get("smtp_security") == "starttls":
                if not cli.has_extn("starttls"):
                    cli.quit()
                    raise MailFail("메일 서버가 STARTTLS 를 지원하지 않습니다", "%s:%s" % (host, port), "보안 방식을 '없음' 또는 'SSL' 로 바꾸거나 메일 서버 설정을 확인하세요")
                cli.starttls(context=ctx)
                cli.ehlo()
        user = s.get("smtp_user")
        if user:
            cli.login(user, smtp_password())
        return cli
    except MailFail:
        raise
    except ssl.SSLCertVerificationError as exc:
        raise MailFail("메일 서버 인증서를 믿을 수 없습니다", str(exc.verify_message or exc), "메일 서버 인증서를 확인하거나 '인증서 확인'을 끄세요(사내망일 때만)")
    except smtplib.SMTPAuthenticationError as exc:
        raise MailFail("메일 서버 로그인 실패", "%s %s" % (exc.smtp_code, exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else exc.smtp_error),
                       "설정 > 메일의 SMTP 계정·비밀번호를 확인하세요")
    except (socket.timeout, TimeoutError):
        raise MailFail("메일 서버 응답 없음", "%s:%s 에 15초 안에 연결되지 않았습니다" % (host, port), "주소·포트와 방화벽(서버 → 메일 서버)을 확인하세요")
    except (ConnectionRefusedError, socket.gaierror, OSError) as exc:
        raise MailFail("메일 서버에 연결하지 못했습니다", "%s:%s (%s)" % (host, port, exc), "주소·포트와 방화벽을 확인하세요")
    except smtplib.SMTPException as exc:
        raise MailFail("메일 서버 오류", str(exc), "메일 서버 로그를 확인하세요")


class MailFail(Exception):
    def __init__(self, message, cause, fix):
        super().__init__(message)
        self.message, self.cause, self.fix = message, cause, fix


def test_connection():
    s = store.settings_all()
    try:
        cli = _connect(s)
        cli.quit()
        return {"ok": True, "detail": "연결 %s:%s, 보안 %s%s" % (s["smtp_host"], s["smtp_port"], s["smtp_security"], ", 로그인 성공" if s.get("smtp_user") else "")}
    except MailFail as f:
        return {"ok": False, "message": f.message, "cause": f.cause, "fix": f.fix}


def send(kind, to, subject, body, account="", actor="시스템", ip="", images=None, html=None):
    """보내고 결과를 기록한다. 돌려주는 값: {'result': sent|failed|blocked, 'cause', 'fix'}"""
    s = store.settings_all()
    res = {"result": "sent", "cause": "", "fix": ""}
    if not util.domain_allowed(to, s.get("mail_domains")):
        doms = ", ".join(s.get("mail_domains") or []) or "(없음)"
        res = {"result": "blocked", "cause": "%s 은(는) 메일 허용 도메인(%s)이 아닙니다" % (to, doms),
               "fix": "계정 메일을 회사 도메인으로 바꾸거나, 맞는 도메인이면 설정 > 메일 > 허용 도메인에 추가하세요"}
    else:
        msg = email.message.EmailMessage()
        msg["From"] = s.get("smtp_from") or "vpn-otp@localhost"
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid(domain="vpn-otp")
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")   # 표가 있는 메일 (글 본문은 HTML 을 못 여는 프로그램용)
        for name, data in (images or []):
            msg.add_attachment(data, maintype="image", subtype="png", filename=name)
        try:
            cli = _connect(s)
            try:
                cli.send_message(msg)
            finally:
                try:
                    cli.quit()
                except Exception:
                    pass
        except MailFail as f:
            res = {"result": "failed", "cause": "%s: %s" % (f.message, f.cause), "fix": f.fix}
        except smtplib.SMTPRecipientsRefused as exc:
            res = {"result": "failed", "cause": "받는 주소를 메일 서버가 거부했습니다: %s" % list(exc.recipients.values())[:1],
                   "fix": "메일 주소가 맞는지 확인하세요"}
        except smtplib.SMTPException as exc:
            res = {"result": "failed", "cause": "메일 서버 오류: %s" % exc, "fix": "메일 서버 로그를 확인하세요"}
    store.log("mail", kind, actor=actor, ip=ip, target=account, result=res["result"],
              detail={"to": to, "cause": res["cause"], "fix": res["fix"], "subject": subject})
    if account:
        store.x("UPDATE accounts SET last_mail_at=?, last_mail_kind=?, last_mail_result=?, last_mail_cause=? WHERE username=?",
                (util.ts(), kind, res["result"], res["cause"], account))
    return res


MAIL_KIND_LABEL = {"setup": "OTP 등록", "change": "변경 링크", "reset": "초기화 링크", "invite": "관리자 초대",
                   "reregister": "관리자 재등록", "test": "테스트", "alert": "알림",
                   "expire": "비밀번호 기간 안내", "idle": "장기 미사용 안내",
                   "report": "월간 접속 이력", "report_head": "부서 접속 이력(부서장)", "report_resend": "접속 이력 재발송",
                   "backup": "백업 알림"}
