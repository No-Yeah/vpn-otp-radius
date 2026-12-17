"""시험 환경: 실제 root 도우미 + FreeRADIUS·PAM 흉내 RADIUS 서버 + SMTP 받기 + 관리 웹(vpnotpweb 계정).

FreeRADIUS·libpam-google-authenticator 는 이 컨테이너에 설치할 수 없어서, RADIUS 서버는
설치본의 PAM 순서(vpnotp 그룹 → hold/expired 그룹 제외 → nootp 면 OTP 건너뜀 → OTP 6자리 → 리눅스 비밀번호)를
그대로 흉내 내고, FreeRADIUS linelog 와 같은 형식으로 auth-YYYYMMDD.log / acct-YYYYMMDD.log 를 쓴다.
"""
import ctypes
import grp
import hashlib
import hmac
import json
import os
import pwd
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
ROOT = os.environ.get("T_ROOT", "/srv/vpnotp-test")
WEB_PORT = 18443
RAD_PORT = 18120
SMTP_PORT = 2525
APP = ROOT + "/opt/vpn-otp"


def _host_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("192.0.2.1", 9))
    ip = s.getsockname()[0]
    s.close()
    return ip


NAS_IP = _host_ip()   # VPN 장비 흉내: 이 컨테이너의 실제 IP 에서 127.0.0.1 로 보낸다
sys.path.insert(0, PROJ + "/app")

ENV = dict(os.environ, VPNOTP_ROOT=ROOT, VPNOTP_HELPER_SOCK=ROOT + "/run/vpn-otp/helper.sock", VPNOTP_NO_TLS="1",
           VPNOTP_HTTPS_PORT=str(WEB_PORT), VPNOTP_HTTP_PORT="0", VPNOTP_RADIUS_PORT=str(RAD_PORT), VPNOTP_FR_DIR=ROOT + "/etc/freeradius/3.0",
           PATH=ROOT + "/stub:" + os.environ["PATH"])
for k, v in ENV.items():
    if k.startswith("VPNOTP_"):
        os.environ[k] = v

STUBS = {
    "freeradius": "#!/bin/sh\necho \"freeradius stub $*\" >> %s/stub.log\nexit 0\n" % ROOT,
    "ufw": "#!/bin/sh\necho \"Status: inactive\"\nexit 0\n",
}
# rsync·ssh 는 이 컨테이너에 없어 netstub.py 로 흉내 (원격 서버 = ROOT/remote/<주소>)
for _n in ("rsync", "ssh", "ssh-keygen", "ssh-keyscan", "journalctl", "systemctl"):
    STUBS[_n] = "#!/bin/sh\nNETSTUB_ROOT=%s exec python3 %s/netstub.py %s \"$@\"\n" % (ROOT, HERE, _n)
STUBS.update({
    "chronyc": "#!/bin/sh\nprintf 'Leap status     : Normal\\nSystem time     : 0.000012 seconds fast of NTP time\\n'\n",
    "ss": "#!/bin/sh\nprintf 'UNCONN 0 0 0.0.0.0:1812 0.0.0.0:*\\nUNCONN 0 0 0.0.0.0:1813 0.0.0.0:*\\n'\n",
    "sshd": "#!/bin/sh\necho 'denygroups vpnotp'\n",
    "qrencode": "#!/bin/sh\nfor a; do t=$prev; prev=$a; done\ncase \"$*\" in *SVG*) printf '<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"120\" height=\"120\"><rect width=\"120\" height=\"120\" fill=\"#000\"/></svg>' ;;\n"
                 "*) printf '\\211PNG\\r\\n\\032\\n' ;; esac\n",
})


def sh(*a, check=True):
    return subprocess.run(a, check=check, capture_output=True, text=True)


def setup_system():
    for g in ("vpnotp", "vpnotp-nootp", "vpnotp-hold", "vpnotp-expired"):
        if sh("getent", "group", g, check=False).returncode:
            sh("groupadd", "--system", g)
    for u in ("freerad", "vpnotpweb"):
        if sh("id", u, check=False).returncode:
            sh("useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", "--user-group", u)
    # 이전 시험에서 남은 VPN 계정 지우기
    gid = grp.getgrnam("vpnotp").gr_gid
    for p in pwd.getpwall():
        if p.pw_gid == gid:
            sh("userdel", p.pw_name, check=False)


def setup_root():
    if os.path.exists(ROOT):
        shutil.rmtree(ROOT)
    web = pwd.getpwnam("vpnotpweb")
    fr = pwd.getpwnam("freerad")
    for d in ("etc/vpn-otp/tls", "var/lib/vpn-otp/web", "var/lib/vpn-otp/otp", "var/log/vpn-otp-radius", "run/vpn-otp", "stub", "mails",
              "etc/freeradius/3.0", "var/log/freeradius", "opt"):
        os.makedirs(os.path.join(ROOT, d), exist_ok=True)
    os.chmod(ROOT, 0o755)
    for d in ("", "/etc", "/var", "/var/lib", "/var/log", "/run", "/opt"):
        os.chmod(ROOT + d, 0o755)
    os.symlink("/etc/shadow", ROOT + "/etc/shadow")
    shutil.copytree(PROJ + "/app", APP)
    for dp, dns, fns in os.walk(APP):
        for n in dns:
            os.chmod(os.path.join(dp, n), 0o755)
        for n in fns:
            os.chmod(os.path.join(dp, n), 0o755 if "/bin" in dp else 0o644)
    for name, body in STUBS.items():
        p = os.path.join(ROOT, "stub", name)
        with open(p, "w") as fh:
            fh.write(body)
        os.chmod(p, 0o755)
    for d in ("etc/vpn-otp", "etc/vpn-otp/tls", "var/lib/vpn-otp/web"):
        os.chown(os.path.join(ROOT, d), web.pw_uid, web.pw_gid)
        os.chmod(os.path.join(ROOT, d), 0o700)
    os.chown(ROOT + "/var/lib/vpn-otp/otp", fr.pw_uid, fr.pw_gid)
    os.chmod(ROOT + "/var/lib/vpn-otp/otp", 0o700)
    os.chown(ROOT + "/var/log/vpn-otp-radius", fr.pw_uid, web.pw_gid)
    os.chmod(ROOT + "/var/log/vpn-otp-radius", 0o2750)
    for f in ("auth", "acct"):
        p = ROOT + "/var/log/vpn-otp-radius/" + f + time.strftime("-%Y%m%d.log")
        open(p, "w").close()
        os.chown(p, fr.pw_uid, web.pw_gid)
        os.chmod(p, 0o640)
    secret = "LocalSecret" + os.urandom(8).hex()
    files = {"radius_local_secret": secret + "\n", "radius_clients.json": '{"clients": []}\n', "initial_password": "Init!Pass2026\n"}
    for n, body in files.items():
        p = ROOT + "/etc/vpn-otp/" + n
        with open(p, "w") as fh:
            fh.write(body)
        os.chown(p, web.pw_uid, web.pw_gid)
        os.chmod(p, 0o600)
    with open(ROOT + "/etc/freeradius/3.0/clients.conf", "w") as fh:
        fh.write("client localhost {\n\tipaddr = 127.0.0.1\n\tsecret = testing123\n}\n")
    with open(ROOT + "/etc/freeradius/3.0/radiusd.conf", "w") as fh:
        fh.write("log {\n\tauth_badpass = no\n\tauth_goodpass = no\n}\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "825",
                    "-subj", "/CN=127.0.0.1", "-keyout", ROOT + "/etc/vpn-otp/tls/key.pem", "-out", ROOT + "/etc/vpn-otp/tls/cert.pem"],
                   check=True, capture_output=True)
    for f in ("key.pem", "cert.pem"):
        os.chown(ROOT + "/etc/vpn-otp/tls/" + f, web.pw_uid, web.pw_gid)
    return secret


# ---- PAM 흉내 + RADIUS 서버 --------------------------------------------------------------
_libcrypt = ctypes.CDLL("libcrypt.so.1")
_libcrypt.crypt.restype = ctypes.c_char_p
_libcrypt.crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
USED_STEPS = {}
RAD_LOG = []


def check_unix_pw(user, pw):
    with open("/etc/shadow") as fh:
        for line in fh:
            f = line.split(":")
            if f[0] == user:
                h = f[1]
                if not h or h[0] in "!*":
                    return False, "잠김"
                out = _libcrypt.crypt(pw.encode(), h.encode())
                return (out is not None and hmac.compare_digest(out.decode(), h)), "비밀번호"
    return False, "없음"


def pam_like(user, password):
    """설치본 /etc/pam.d/radiusd 순서를 흉내. (성공, 실패 이유)"""
    from vpnotp import totp
    try:
        p = pwd.getpwnam(user)
    except KeyError:
        return False, "User not known"

    def ingroup(g):
        gr = grp.getgrnam(g)
        return p.pw_gid == gr.gr_gid or user in gr.gr_mem
    if not ingroup("vpnotp"):
        return False, 'requirement "user ingroup vpnotp" not met'
    if ingroup("vpnotp-hold") or ingroup("vpnotp-expired"):
        return False, "Authentication failure"
    if not ingroup("vpnotp-nootp"):
        if len(password) < 7:
            return False, "Authentication failure"
        code, password = password[-6:], password[:-6]
        try:
            with open(ROOT + "/var/lib/vpn-otp/otp/" + user) as fh:
                secret = fh.readline().strip()
        except OSError:
            return False, "Authentication failure (no secret)"
        st = totp.verify(secret, code, window=1, used_steps=USED_STEPS.get(user, set()))
        if st is None:
            return False, "Authentication failure (otp)"
        USED_STEPS.setdefault(user, set()).add(st)
        # pam_google_authenticator 처럼 쓴 칸을 시크릿 파일에 적는다
        path = ROOT + "/var/lib/vpn-otp/otp/" + user
        lines = open(path).read().splitlines()
        lines = [(l + " %d" % st) if l.startswith('" DISALLOW_REUSE') else l for l in lines]
        open(path, "w").write("\n".join(lines) + "\n")
    ok, why = check_unix_pw(user, password)
    return (True, "") if ok else (False, "Authentication failure")


def client_secret(ip):
    if ip in ("127.0.0.2",):
        with open(ROOT + "/etc/vpn-otp/radius_local_secret") as fh:
            return fh.read().strip().encode()
    with open(ROOT + "/etc/vpn-otp/radius_clients.json") as fh:
        for c in json.load(fh)["clients"]:
            if c.get("enabled", True) and c["ipaddr"].split("/")[0] == ip:
                return c["secret"].encode()
    return None


def unhide(data, secret, ra):
    out, last = b"", ra
    for i in range(0, len(data), 16):
        b = hashlib.md5(secret + last).digest()
        chunk = data[i:i + 16]
        out += bytes(x ^ y for x, y in zip(chunk, b))
        last = chunk
    return out.rstrip(b"\x00").decode("utf-8", "replace")


def now_s():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write_line(name, line):
    """FreeRADIUS linelog 처럼 날짜별 파일(auth-YYYYMMDD.log)에 쓴다"""
    name = name.replace(".log", time.strftime("-%Y%m%d.log"))
    with open(ROOT + "/var/log/vpn-otp-radius/" + name, "a") as fh:
        fh.write(line + "\n")


class RadHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        src = self.client_address[0]
        secret = client_secret(src)
        if secret is None:
            with open(ROOT + "/var/log/freeradius/radius.log", "a") as fh:
                fh.write("%s : Error: Ignoring request to auth address * port 1812 bound to server vpn-otp from unknown client %s port 1 proto udp\n" % (
                    time.strftime("%a %b %d %H:%M:%S %Y"), src))
            return
        code, ident, length = struct.unpack("!BBH", data[:4])
        ra = data[4:20]
        attrs, i = {}, 20
        ma_at = None
        while i + 2 <= length:
            t, ln = data[i], data[i + 1]
            if t == 80:
                ma_at = i
            attrs.setdefault(t, data[i + 2:i + ln])
            i += ln
        if ma_at is not None:
            z = data[:ma_at + 2] + b"\x00" * 16 + data[ma_at + 18:length]
            if not hmac.compare_digest(hmac.new(secret, z, hashlib.md5).digest(), data[ma_at + 2:ma_at + 18]):
                with open(ROOT + "/var/log/freeradius/radius.log", "a") as fh:
                    fh.write("%s : Error: Dropping packet without response because of error: Received packet from %s with invalid Message-Authenticator!  (Shared secret is incorrect.)\n" % (
                        time.strftime("%a %b %d %H:%M:%S %Y"), src))
                return
        user = attrs.get(1, b"").decode("utf-8", "replace")
        calling = attrs.get(31, b"").decode("utf-8", "replace")
        if code == 1:
            pw = unhide(attrs.get(2, b""), secret, ra)
            ok, why = pam_like(user, pw)
            RAD_LOG.append((user, ok, why))
            rcode = 2 if ok else 3
            write_line("auth.log", "%s\t%s\t%s\t%s\t%s\t%s" % (now_s(), "accept" if ok else "reject", src, calling, user, "" if ok else "pam: " + why))
        elif code == 4:
            st = {1: "Start", 2: "Stop", 3: "Interim-Update"}.get(struct.unpack("!I", attrs.get(40, b"\0\0\0\0"))[0], "")
            framed = socket.inet_ntoa(attrs[8]) if 8 in attrs else ""
            sess = attrs.get(44, b"").decode()
            stime = str(struct.unpack("!I", attrs[46])[0]) if 46 in attrs else ""
            cause = {1: "User-Request", 4: "Idle-Timeout"}.get(struct.unpack("!I", attrs[49])[0], "") if 49 in attrs else ""
            write_line("acct.log", "\t".join([now_s(), st, src, calling, framed, sess, stime, cause, user]))
            rcode = 5
        else:
            return
        body = b""
        resp = struct.pack("!BBH", rcode, ident, 20 + len(body))
        auth = hashlib.md5(resp + ra + body + secret).digest()
        sock.sendto(resp + auth + body, self.client_address)


# ---- SMTP 받기 ------------------------------------------------------------------
MAILS = []


class SmtpHandler(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda s: self.wfile.write((s + "\r\n").encode())
        w("220 test smtp")
        rcpt, mail = [], None
        while True:
            line = self.rfile.readline()
            if not line:
                return
            cmd = line.decode("utf-8", "replace").strip()
            up = cmd.upper()
            if up.startswith("EHLO") or up.startswith("HELO"):
                w("250-test\r\n250 8BITMIME")
            elif up.startswith("MAIL FROM"):
                rcpt = []
                w("250 ok")
            elif up.startswith("RCPT TO"):
                rcpt.append(cmd.split(":", 1)[1].strip("<> "))
                w("250 ok")
            elif up == "DATA":
                w("354 go")
                buf = []
                while True:
                    l2 = self.rfile.readline()
                    if l2 in (b".\r\n", b".\n", b""):
                        break
                    buf.append(l2)
                raw = b"".join(buf)
                import email
                msg = email.message_from_bytes(raw, policy=__import__("email.policy").policy.default)
                text, html = "", ""
                for part in msg.walk():
                    if part.get_content_type() == "text/plain" and not part.get_filename():
                        text += part.get_content()
                    elif part.get_content_type() == "text/html":
                        html += part.get_content()
                MAILS.append({"to": rcpt, "subject": str(msg["Subject"]), "body": text, "html": html,
                              "attachments": [p.get_filename() for p in msg.iter_attachments()]})
                w("250 queued")
            elif up == "QUIT":
                w("221 bye")
                return
            elif up in ("RSET", "NOOP"):
                w("250 ok")
            else:
                w("502 no")


class TSmtp(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class TRad(socketserver.ThreadingMixIn, socketserver.UDPServer):
    allow_reuse_address = True
    daemon_threads = True


PROCS = []


def start():
    setup_system()
    secret = setup_root()
    rad = TRad(("127.0.0.1", RAD_PORT), RadHandler)
    threading.Thread(target=rad.serve_forever, daemon=True).start()
    smtp = TSmtp(("127.0.0.1", SMTP_PORT), SmtpHandler)
    threading.Thread(target=smtp.serve_forever, daemon=True).start()
    log = open(ROOT + "/helper.log", "w")
    PROCS.append(subprocess.Popen(["python3", "-I", APP + "/bin/vpn-otp-helper"], env=ENV, stdout=log, stderr=subprocess.STDOUT))
    for _ in range(50):
        if os.path.exists(ENV["VPNOTP_HELPER_SOCK"]):
            break
        time.sleep(0.1)
    r = subprocess.run(["python3", "-I", APP + "/bin/vpn-otp-ctl", "init", "--admin-cidr", "127.0.0.0/8", "--company-cidr", "10.99.0.0/16",
                        "--portal-url", "http://127.0.0.1:%d/password" % WEB_PORT, "--mail-domain", "example.com"], env=ENV, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run(["python3", "-I", APP + "/bin/vpn-otp-ctl", "setup-code"], env=ENV, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    code = r.stdout.split("코드:")[1].split()[0]
    wlog = open(ROOT + "/web.log", "w")
    PROCS.append(subprocess.Popen(["runuser", "-u", "vpnotpweb", "--", "env"] + ["%s=%s" % (k, v) for k, v in ENV.items() if k.startswith("VPNOTP_") or k == "PATH"] +
                                  ["python3", "-I", APP + "/bin/vpn-otp-web"], stdout=wlog, stderr=subprocess.STDOUT))
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", WEB_PORT), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    return {"code": code, "secret": secret, "base": "http://127.0.0.1:%d" % WEB_PORT}


def stop():
    for p in PROCS:
        p.terminate()
    for p in PROCS:
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


def nas_send(kind, user, password="", src=None, secret=b"", status=1, sess="S1", framed="10.8.0.5", calling="203.0.113.9", stime=0, cause=0, ma=True):
    """VPN 장비처럼 RADIUS 요청 보내기 (출발지: 컨테이너 IP)."""
    from vpnotp import radclient
    src = src or NAS_IP
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((src, 0))
    s.settimeout(2)
    if kind == "auth":
        pkt, ident, ra = radclient.build_request(user, password, secret, nas_ip=src, calling=calling)
        if not ma:
            pkt = pkt[:-18]
            pkt = pkt[:2] + struct.pack("!H", len(pkt)) + pkt[4:]
    else:
        a = (radclient._attr(1, user.encode()) + radclient._attr(40, struct.pack("!I", status)) + radclient._attr(44, sess.encode()) +
             radclient._attr(8, socket.inet_aton(framed)) + radclient._attr(31, calling.encode()))
        if stime:
            a += radclient._attr(46, struct.pack("!I", stime))
        if cause:
            a += radclient._attr(49, struct.pack("!I", cause))
        hdr = struct.pack("!BBH", 4, 7, 20 + len(a))
        ra = hashlib.md5(hdr + b"\0" * 16 + a + secret).digest()
        pkt = hdr + ra + a
    s.sendto(pkt, ("127.0.0.1", RAD_PORT))
    try:
        r = s.recv(4096)
        return {2: "accept", 3: "reject", 5: "acct-ok"}.get(r[0], r[0])
    except socket.timeout:
        return "timeout"
    finally:
        s.close()
