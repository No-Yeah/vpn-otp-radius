"""root 권한 도우미 데몬.

관리 웹(vpnotpweb 계정)은 root 가 아니다. 리눅스 계정·OTP 시크릿 파일·RADIUS 클라이언트·방화벽처럼
root 가 필요한 일만 이 데몬이 유닉스 소켓(/run/vpn-otp/helper.sock, root:vpnotpweb 0660)으로 받아서 한다.
- 한 줄 JSON 요청 → 한 줄 JSON 응답 {"ok": true, ...} 또는 {"ok": false, "message", "cause", "fix"}
- VPN 그룹(vpnotp)에 속한 계정만 바꾸거나 지운다. 다른 리눅스 계정은 절대 건드리지 않는다.
"""
import grp
import json
import os
import pwd
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import time

from . import config, radclients, totp

USER_RE = re.compile(r"^[a-z][a-z0-9._-]{1,63}$")
GROUPS = {"nootp": config.NOOTP_GROUP, "hold": config.HOLD_GROUP, "expired": config.EXPIRED_GROUP}


class Fail(Exception):
    def __init__(self, message, cause="", fix=""):
        super().__init__(message)
        self.d = {"ok": False, "message": message, "cause": cause, "fix": fix}


def run(args, inp=None, timeout=60):
    try:
        r = subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return 127, "%s 명령이 없습니다" % args[0]
    except subprocess.TimeoutExpired:
        return 124, "%s 가 %d초 안에 끝나지 않았습니다" % (args[0], timeout)


def _user(u):
    if not isinstance(u, str) or not USER_RE.match(u):
        raise Fail("계정 이름이 맞지 않습니다", "값: %r" % (u,), "영문 소문자로 시작하는 2~32자")
    return u


def _vpn_user(u):
    _user(u)
    try:
        pw = pwd.getpwnam(u)
    except KeyError:
        raise Fail("리눅스 계정이 없습니다", "%s 계정을 서버에서 찾지 못했습니다" % u, "계정을 다시 만들거나 목록에서 정리하세요")
    try:
        g = grp.getgrnam(config.VPN_GROUP)
    except KeyError:
        raise Fail("vpnotp 그룹이 없습니다", "설치가 덜 끝났습니다", "install.sh 를 다시 실행하세요")
    if pw.pw_gid != g.gr_gid:
        raise Fail("VPN 계정이 아닙니다", "%s 는 vpnotp 그룹 계정이 아니라 바꿀 수 없습니다" % u, "다른 리눅스 계정은 이 화면에서 관리하지 않습니다")
    return pw


def _secret_path(u):
    return os.path.join(config.OTP_DIR, u)


def _write_secret(u, secret):
    if not re.match(r"^[A-Z2-7]{16,64}$", secret or ""):
        raise Fail("OTP 시크릿 형식이 맞지 않습니다", "", "")
    fr = pwd.getpwnam(config.RADIUS_USER)
    os.makedirs(config.OTP_DIR, exist_ok=True)
    os.chown(config.OTP_DIR, fr.pw_uid, fr.pw_gid)
    os.chmod(config.OTP_DIR, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".%s." % u, dir=config.OTP_DIR)
    with os.fdopen(fd, "w") as fh:
        fh.write(totp.ga_file(secret))
    os.chown(tmp, fr.pw_uid, fr.pw_gid)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _secret_path(u))


def _read_secret(u):
    try:
        with open(_secret_path(u)) as fh:
            first = fh.readline().strip()
    except FileNotFoundError:
        raise Fail("OTP 시크릿 파일이 없습니다", _secret_path(u), "OTP 재발급을 하세요")
    if not re.match(r"^[A-Z2-7]{16,64}$", first):
        raise Fail("OTP 시크릿 파일이 손상됐습니다", "첫 줄이 시크릿 형식이 아닙니다", "OTP 재발급을 하세요")
    return first


def _gecos(name, dept=""):
    """/etc/passwd 5번째 칸(GECOS) = "이름,부서". 부서는 chfn 의 두 번째 칸(사무실)에 들어간다."""
    def clean(v):
        return re.sub(r"[:,=\n\r\t]", " ", v or "").strip()[:60]
    g, d = clean(name), clean(dept)
    return g + ("," + d if d else "")


def _chpasswd(u, password):
    if not isinstance(password, str) or not password or "\n" in password or "\r" in password:
        raise Fail("비밀번호가 비었거나 줄바꿈이 있습니다", "", "")
    rc, out = run(["chpasswd"], inp="%s:%s\n" % (u, password))
    if rc != 0:
        raise Fail("비밀번호를 적용하지 못했습니다", out.strip()[:300], "서버의 PAM 비밀번호 규칙(pwquality)에 걸렸는지 확인하세요")
    # chpasswd 가 /etc/shadow 3번째 칸(마지막 변경일)을 오늘(UTC 날짜 수)로 적는다. pam_unix 도 같은 값으로 기한을 센다.


def _policy_args(a):
    """관리 웹의 비밀번호 사용 기간 → /etc/shadow 5번째(최대 사용 일수)·6번째(경고 일수) 칸."""
    try:
        max_days = int(a.get("max_days"))
        warn_days = int(a.get("warn_days"))
    except (TypeError, ValueError):
        raise Fail("비밀번호 기한 값이 숫자가 아닙니다", "max_days=%r warn_days=%r" % (a.get("max_days"), a.get("warn_days")), "관리 웹 설정을 다시 저장하세요")
    if not (0 <= max_days <= 99999 and 0 <= warn_days <= 99999):
        raise Fail("비밀번호 기한 값이 범위를 벗어났습니다", "max_days=%d warn_days=%d" % (max_days, warn_days), "")
    return (max_days or 99999), (warn_days if max_days else 7)


def _apply_policy(u, max_days, warn_days, sh=None):
    """다르면 chage 로 맞춘다. 돌려주는 값: 바꿨으면 True"""
    sh = sh if sh is not None else _shadow()
    f = sh.get(u)
    if f and f[4] == str(max_days) and f[5] == str(warn_days):
        return False
    rc, out = run(["chage", "-M", str(max_days), "-W", str(warn_days), u])
    if rc != 0:
        raise Fail("서버 비밀번호 기한을 바꾸지 못했습니다 (%s)" % u, out.strip()[:200], "서버에서 chage -l %s 로 확인하세요" % u)
    return True


def _shadow():
    out = {}
    with open(config.p("/etc/shadow")) as fh:
        for line in fh:
            f = line.rstrip("\n").split(":")
            if len(f) >= 9:
                out[f[0]] = f
    return out


def _info(u, sh=None, groups=None):
    d = {"user": u, "exists": False}
    try:
        pw = pwd.getpwnam(u)
    except KeyError:
        return d
    d["exists"] = True
    d["vpn"] = pw.pw_gid == grp.getgrnam(config.VPN_GROUP).gr_gid
    d["gecos"] = pw.pw_gecos
    groups = groups if groups is not None else {g.gr_name: set(g.gr_mem) for g in grp.getgrall()}
    d["nootp"] = u in groups.get(config.NOOTP_GROUP, set())
    d["hold"] = u in groups.get(config.HOLD_GROUP, set())
    d["expired"] = u in groups.get(config.EXPIRED_GROUP, set())
    sh = sh if sh is not None else _shadow()
    f = sh.get(u)
    if f:
        today = int(time.time() // 86400)
        hashv = f[1]
        d["locked"] = hashv.startswith("!")
        d["no_password"] = hashv in ("", "*", "!", "!!", "!*")
        lastchg = int(f[2]) if f[2].isdigit() else None
        maxd = int(f[4]) if f[4].isdigit() else None
        expire = int(f[7]) if f[7].isdigit() else None
        d["pw_changed_day"] = lastchg
        d["pw_max_days"] = maxd
        d["pw_warn_days"] = int(f[5]) if f[5].isdigit() else None
        d["pw_expires_in"] = (lastchg + maxd - today) if (lastchg is not None and maxd is not None and maxd < 99999) else None
        d["must_change"] = lastchg == 0
        d["acct_expires_in"] = (expire - today) if expire is not None else None
        d["acct_expire_date"] = time.strftime("%Y-%m-%d", time.gmtime(expire * 86400)) if expire is not None else ""
    path = _secret_path(u)
    try:
        st = os.stat(path)
        fr = pwd.getpwnam(config.RADIUS_USER)
        d["secret"] = "ok"
        if st.st_uid != fr.pw_uid or (st.st_mode & 0o077):
            d["secret"] = "perm"
            d["secret_detail"] = "소유자 %s, 권한 %o" % (pwd.getpwuid(st.st_uid).pw_name, st.st_mode & 0o777)
        else:
            with open(path) as fh:
                if not re.match(r"^[A-Z2-7]{16,64}$", fh.readline().strip()):
                    d["secret"] = "bad"
        d["secret_mtime"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
    except FileNotFoundError:
        d["secret"] = "missing"
    return d


# ---- 명령 ----------------------------------------------------------------------
def c_ping(a):
    return {"version": config.VERSION}


def c_user_create(a):
    u = _user(a.get("user"))
    try:
        pwd.getpwnam(u)
        raise Fail("이미 있는 리눅스 계정입니다", "%s 이름의 계정이 서버에 이미 있습니다" % u, "다른 계정 이름을 쓰세요")
    except KeyError:
        pass
    rc, out = run(["useradd", "-M", "-N", "-g", config.VPN_GROUP, "-d", "/nonexistent", "-s", "/usr/sbin/nologin",
                   "-c", _gecos(a.get("name"), a.get("dept")), u])
    if rc != 0:
        raise Fail("리눅스 계정을 만들지 못했습니다", out.strip()[:300], "서버 로그를 확인하세요")
    try:
        _chpasswd(u, a.get("password"))
        if a.get("max_days") is not None:
            _apply_policy(u, *_policy_args(a))
        _write_secret(u, a.get("secret"))
    except Fail:
        run(["userdel", u])
        try:
            os.remove(_secret_path(u))
        except FileNotFoundError:
            pass
        raise
    return {"info": _info(u)}


def c_user_passwd(a):
    u = _vpn_user(a.get("user")).pw_name
    _chpasswd(u, a.get("password"))
    return {}


def c_user_name(a):
    p = _vpn_user(a.get("user"))
    want = _gecos(a.get("name"), a.get("dept"))
    if p.pw_gecos != want:
        rc, out = run(["usermod", "-c", want, p.pw_name])
        if rc != 0:
            raise Fail("서버 계정 설명(이름·부서)을 바꾸지 못했습니다", out.strip()[:200], "서버에서 getent passwd %s 로 확인하세요" % p.pw_name)
    return {"gecos": want}


def c_gecos_sync(a):
    """관리 웹의 이름·부서 → VPN 계정 /etc/passwd GECOS("이름,부서"). 다른 것만 usermod -c 로 맞춘다."""
    vpn_gid = grp.getgrnam(config.VPN_GROUP).gr_gid
    changed, failed, total = [], [], 0
    for it in a.get("items") or []:
        u = it.get("user") if isinstance(it, dict) else None
        if not isinstance(u, str) or not USER_RE.match(u):
            continue
        try:
            p = pwd.getpwnam(u)
        except KeyError:
            continue
        if p.pw_gid != vpn_gid:
            continue
        total += 1
        want = _gecos(it.get("name"), it.get("dept"))
        if p.pw_gecos == want:
            continue
        rc, out = run(["usermod", "-c", want, u])
        if rc == 0:
            changed.append(u)
        else:
            failed.append({"user": u, "cause": out.strip()[:200]})
    return {"total": total, "changed": changed, "failed": failed}


def c_user_delete(a):
    u = _vpn_user(a.get("user")).pw_name
    run(["pkill", "-KILL", "-u", u])
    rc, out = run(["userdel", u])
    if rc != 0:
        raise Fail("리눅스 계정을 지우지 못했습니다", out.strip()[:300], "서버에서 userdel %s 결과를 확인하세요" % u)
    try:
        os.remove(_secret_path(u))
    except FileNotFoundError:
        pass
    return {}


def c_user_info(a):
    return {"info": _info(_user(a.get("user")))}


def c_users_info(a):
    sh = _shadow()
    groups = {g.gr_name: set(g.gr_mem) for g in grp.getgrall()}
    out = {}
    for u in a.get("users") or []:
        if isinstance(u, str) and USER_RE.match(u):
            out[u] = _info(u, sh, groups)
    vpn_gid = grp.getgrnam(config.VPN_GROUP).gr_gid
    orphans = [p.pw_name for p in pwd.getpwall() if p.pw_gid == vpn_gid and p.pw_name not in out and not p.pw_name.startswith("vpnotp-selftest")]
    return {"infos": out, "linux_only": orphans}


def c_pw_policy(a):
    """모든 VPN 계정(vpnotp 기본 그룹)의 /etc/shadow 최대 사용 일수·경고 일수를 관리 웹 설정과 같게 맞춘다."""
    max_days, warn_days = _policy_args(a)
    sh = _shadow()
    vpn_gid = grp.getgrnam(config.VPN_GROUP).gr_gid
    users = [p.pw_name for p in pwd.getpwall() if p.pw_gid == vpn_gid]
    changed, failed = [], []
    for u in users:
        try:
            if _apply_policy(u, max_days, warn_days, sh):
                changed.append(u)
        except Fail as exc:
            failed.append({"user": u, "cause": exc.cause})
    return {"total": len(users), "changed": changed, "failed": failed, "max_days": max_days, "warn_days": warn_days}


def c_otp_set(a):
    u = _vpn_user(a.get("user")).pw_name
    _write_secret(u, a.get("secret"))
    return {}


def c_otp_get(a):
    u = _vpn_user(a.get("user")).pw_name
    return {"secret": _read_secret(u)}


def _used_steps(u):
    """pam_google_authenticator 가 시크릿 파일의 DISALLOW_REUSE 줄에 적어 두는 이미 쓴 30초 칸 번호."""
    try:
        with open(_secret_path(u)) as fh:
            for line in fh:
                if line.startswith('" DISALLOW_REUSE'):
                    return {int(x) for x in line.split()[2:] if x.isdigit()}
    except OSError:
        pass
    return set()


def c_otp_code(a):
    """로그인 테스트용 서버 OTP. 사용자 앱의 지금 숫자는 건드리지 않게 앞(-1)이나 뒤(+1) 칸 중 아직 안 쓴 것을 고른다."""
    u = _vpn_user(a.get("user")).pw_name
    secret = _read_secret(u)
    used = _used_steps(u)
    now = totp.step()
    want = int(a.get("offset", -1))
    for off in (want, 1, -1, 0):
        if now + off not in used:
            return {"code": totp.code_at(secret, now + off), "offset": off}
    return {"code": totp.code_at(secret, now + want), "offset": want}


def c_group(a):
    u = _vpn_user(a.get("user")).pw_name
    g = GROUPS.get(a.get("group"))
    if not g:
        raise Fail("알 수 없는 그룹입니다", "", "")
    rc, out = run(["gpasswd", "-a" if a.get("on") else "-d", u, g])
    if rc != 0 and "is not a member" not in out:
        raise Fail("임시 중지를 적용하지 못했습니다", out.strip()[:300], "")
    return {}


def c_fw_status(a):
    rc, out = run(["ufw", "status"])
    if rc == 127:
        return {"state": "none", "detail": "ufw 가 설치돼 있지 않습니다"}
    active = "Status: active" in out
    rules = [line for line in out.splitlines() if "vpn-otp-web" in line]
    return {"state": "active" if active else "inactive", "rules": rules}


def c_fw_sync(a):
    st = c_fw_status(a)
    if st["state"] != "active":
        return st
    cidrs = [c for c in a.get("cidrs") or [] if re.match(r"^[0-9a-fA-F:./]+$", c)]
    rc, out = run(["ufw", "status", "numbered"])
    nums = [int(m.group(1)) for m in re.finditer(r"^\[\s*(\d+)\].*vpn-otp-web", out, re.M)]
    for n in sorted(nums, reverse=True):
        run(["ufw", "--force", "delete", str(n)])
    for c in cidrs:
        for port in sorted({config.HTTPS_PORT, config.HTTP_PORT} - {0}):
            run(["ufw", "allow", "proto", "tcp", "from", c, "to", "any", "port", str(port), "comment", "vpn-otp-web"])
    return c_fw_status(a)


def _fw_radius(clients):
    """ufw 가 켜져 있으면 RADIUS 1812/1813(UDP)을 등록한 장비 IP 에서만 받게 맞춘다."""
    st = c_fw_status({})
    if st["state"] != "active":
        return
    rc, out = run(["ufw", "status", "numbered"])
    nums = [int(m.group(1)) for m in re.finditer(r"^\[\s*(\d+)\].*vpn-otp-radius", out, re.M)]
    for n in sorted(nums, reverse=True):
        run(["ufw", "--force", "delete", str(n)])
    for c in clients:
        if c.get("enabled", True) and re.match(r"^[0-9a-fA-F:./]+$", c.get("ipaddr", "")):
            run(["ufw", "allow", "proto", "udp", "from", c["ipaddr"], "to", "any", "port", "1812:1813", "comment", "vpn-otp-radius"])


def c_radius_apply(a):
    """관리 웹이 저장한 JSON(/etc/vpn-otp/radius_clients.json)을 다시 검사해 clients.conf 관리 블록을 만들고 적용한다.
    웹이 보낸 글자를 그대로 쓰지 않으므로, 웹 계정이 뚫려도 FreeRADIUS 설정에 다른 내용을 넣을 수 없다."""
    data = radclients.load(config.RAD_JSON)
    checked, errors, _ = radclients.parse_and_validate(json.dumps(data), data)
    if errors:
        e0 = errors[0]
        raise Fail("RADIUS 장비 설정에 오류가 있어 적용하지 않았습니다", "%s: %s (%s)" % (e0["where"], e0["message"], e0["cause"]), e0.get("fix", ""))
    try:
        with open(config.LOCAL_SECRET_FILE) as fh:
            web_secret = fh.read().strip()
    except OSError:
        raise Fail("관리 웹 RADIUS 비밀키 파일이 없습니다", config.LOCAL_SECRET_FILE, "install.sh 를 다시 실행하세요")
    block = radclients.render_block(checked, web_secret, config.RADIUS_SOURCE, config.RAD_JSON)
    old = radclients.apply_block(config.FR_CLIENTS, block)
    rc, out = run(["freeradius", "-XC"], timeout=60)
    if rc != 0:
        radclients.write_conf(config.FR_CLIENTS, old)
        lines = [ln for ln in out.splitlines() if re.search(r"error|Error|ERROR|failed|Failed", ln)][-6:]
        raise Fail("FreeRADIUS 가 새 장비 설정을 거부해 되돌렸습니다", " / ".join(lines)[:600] or out[-600:],
                   "JSON 의 ipaddr·secret 값을 확인하세요. 서버에서 freeradius -XC 로 자세히 볼 수 있습니다")
    rc, out = run(["systemctl", "restart", "freeradius"], timeout=90)
    if rc != 0:
        radclients.write_conf(config.FR_CLIENTS, old)
        run(["systemctl", "restart", "freeradius"], timeout=90)
        raise Fail("FreeRADIUS 를 다시 시작하지 못해 되돌렸습니다", out.strip()[-400:], "서버에서 journalctl -u freeradius 를 확인하세요")
    _fw_radius(checked["clients"])
    return {"clients": len(checked["clients"])}


def c_radius_status(a):
    rc, out = run(["systemctl", "is-active", "freeradius"])
    return {"active": out.strip() == "active", "state": out.strip()}


_LOG_TS = re.compile(r"^(\w{3} \w{3}\s+\d+ \d\d:\d\d:\d\d \d{4}) : ")
_UNKNOWN = re.compile(r"unknown client ([0-9a-fA-F:.]+)")
_BADSECRET = re.compile(r"[Rr]eceived packet from ([0-9a-fA-F:.]+) with invalid Message-Authenticator")


def _scan_fr_log(since):
    """FreeRADIUS 기록(radius.log)에서 등록 안 된 IP 요청과 비밀키 불일치를 찾는다."""
    out = []
    try:
        size = os.path.getsize(config.FR_LOG)
        with open(config.FR_LOG, "rb") as fh:
            fh.seek(max(0, size - 4 * 1024 * 1024))
            data = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    import datetime
    for line in data:
        m = _LOG_TS.match(line)
        if not m:
            continue
        try:
            t = datetime.datetime.strptime(re.sub(r"\s+", " ", m.group(1)), "%a %b %d %H:%M:%S %Y").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if t <= since:
            continue
        u = _UNKNOWN.search(line)
        if u:
            out.append({"ts": t, "kind": "unknown", "ip": u.group(1)})
            continue
        b = _BADSECRET.search(line)
        if b:
            out.append({"ts": t, "kind": "badsecret", "ip": b.group(1)})
    return out[-500:]


def c_radius_check(a):
    """RADIUS 장비 연결 테스트용 서버 쪽 정보."""
    rc, out = run(["systemctl", "is-active", "freeradius"])
    active = out.strip() == "active"
    sections = []
    try:
        conf = open(config.FR_CLIENTS, encoding="utf-8").read()
        blk = conf.split(radclients.MARK_BEGIN, 1)[1].split(radclients.MARK_END, 1)[0] if radclients.MARK_BEGIN in conf else ""
        for m in re.finditer(r"client (\S+) \{\s*ipaddr = (\S+)\s*secret = \"([^\"]*)\"", blk):
            sections.append({"section": m.group(1), "ipaddr": m.group(2), "secret_sha": __import__("hashlib").sha256(m.group(3).encode()).hexdigest()})
    except OSError:
        pass
    rc, ss = run(["ss", "-lun"])
    ports = {p_: re.search(r":%s\s" % p_, ss) is not None for p_ in ("1812", "1813")}
    fw = c_fw_status({})
    rc, fwout = run(["ufw", "status"])
    fw["radius_rules"] = [ln for ln in fwout.splitlines() if "vpn-otp-radius" in ln]
    log = _scan_fr_log(a.get("since") or "0000")
    return {"active": active, "sections": sections, "ports": ports, "fw": fw, "log": log}


def c_radius_log(a):
    return {"log": _scan_fr_log(a.get("since") or "0000") or []}


def c_time_status(a):
    rc, out = run(["chronyc", "tracking"], timeout=10)
    if rc == 0:
        m = re.search(r"System time\s*:\s*([\d.]+) seconds", out)
        return {"synced": "Leap status     : Normal" in out, "detail": "chrony 동기화, 오차 %s초" % (m.group(1) if m else "?")}
    rc, out = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=10)
    if rc == 0:
        return {"synced": out.strip() == "yes", "detail": "NTP 동기화됨" if out.strip() == "yes" else "NTP 동기화 안 됨"}
    return {"synced": None, "detail": "확인 불가"}


def _sshd_denies():
    rc, out = run(["sshd", "-T"])
    m = re.search(r"^denygroups (.*)$", out, re.M)
    return m.group(1).split() if m else []


def c_diag(a):
    """서버 쪽 점검 항목. [{key, item, ok(True/False/None=주의), detail, cause, fix}]"""
    items = []

    def add(item, state, detail, cause="", fix=""):
        items.append({"item": item, "state": state, "detail": detail, "cause": cause, "fix": fix})

    rc, out = run(["systemctl", "is-active", "freeradius"])
    add("FreeRADIUS 서비스", "good" if out.strip() == "active" else "bad", out.strip() or "확인 불가",
        "서비스가 실행 중이 아닙니다", "systemctl status freeradius 와 journalctl -u freeradius 로 원인을 보세요")
    rc, out = run(["freeradius", "-XC"], timeout=60)
    add("FreeRADIUS 설정 검사", "good" if rc == 0 else "bad", "통과" if rc == 0 else out.strip().splitlines()[-1:][0] if out.strip() else "실패",
        "설정 파일에 오류가 있습니다", "서버에서 freeradius -XC 를 실행해 오류 줄을 확인하세요")
    try:
        pam = open(config.PAM_FILE).read()
        ok = "vpn-otp" in pam and "pam_google_authenticator.so" in pam
        add("PAM 설정", "good" if ok else "bad", config.PAM_FILE, "vpn-otp 가 만든 PAM 설정이 아닙니다", "install.sh 를 다시 실행하세요")
    except OSError as exc:
        add("PAM 설정", "bad", str(exc), "PAM 설정 파일이 없습니다", "install.sh 를 다시 실행하세요")
    mods = [p for p in ("/usr/lib/x86_64-linux-gnu/security/pam_google_authenticator.so",
                        "/usr/lib/aarch64-linux-gnu/security/pam_google_authenticator.so",
                        "/lib/x86_64-linux-gnu/security/pam_google_authenticator.so") if os.path.exists(p)]
    add("OTP 모듈", "good" if mods else "bad", mods[0] if mods else "없음", "libpam-google-authenticator 가 없습니다",
        "apt install libpam-google-authenticator")
    rc, out = run(["ss", "-lun"])
    for port, label in (("1812", "RADIUS 인증 포트 1812"), ("1813", "RADIUS 접속 기록 포트 1813")):
        ok = re.search(r":%s\s" % port, out) is not None
        add(label, "good" if ok else "bad", "수신 대기 중" if ok else "열려 있지 않음", "FreeRADIUS 가 포트를 열지 않았습니다",
            "FreeRADIUS 서비스 상태와 다른 프로그램이 포트를 쓰는지 확인하세요")
    try:
        sh_members = grp.getgrnam("shadow").gr_mem
        ok = config.RADIUS_USER in sh_members
        add("FreeRADIUS 비밀번호 확인 권한", "good" if ok else "bad", "freerad 가 shadow 그룹에 있음" if ok else "shadow 그룹에 없음",
            "freerad 가 /etc/shadow 를 못 읽어 비밀번호 확인이 실패합니다", "usermod -aG shadow freerad 후 FreeRADIUS 재시작")
    except KeyError:
        pass
    try:
        st = os.stat(config.OTP_DIR)
        own = pwd.getpwuid(st.st_uid).pw_name
        ok = own == config.RADIUS_USER and (st.st_mode & 0o077) == 0
        add("OTP 시크릿 폴더", "good" if ok else "bad", "%s (%s, %o)" % (config.OTP_DIR, own, st.st_mode & 0o777),
            "소유자나 권한이 맞지 않으면 OTP 확인이 실패합니다", "chown freerad:freerad %s; chmod 700 %s" % (config.OTP_DIR, config.OTP_DIR))
        bad = []
        fr = pwd.getpwnam(config.RADIUS_USER).pw_uid
        names = [n for n in os.listdir(config.OTP_DIR) if not n.startswith(".")]
        for n in names:
            s2 = os.stat(os.path.join(config.OTP_DIR, n))
            if s2.st_uid != fr or (s2.st_mode & 0o077):
                bad.append(n)
        add("OTP 시크릿 파일 권한", "good" if not bad else "bad",
            "%d개 모두 freerad 전용 (600)" % len(names) if not bad else "%d개 권한 이상: %s" % (len(bad), ", ".join(bad[:5])),
            "권한이 넓으면 다른 사람이 시크릿을 읽을 수 있고, 소유자가 다르면 OTP 확인이 실패합니다", "계정마다 OTP 재발급을 하세요")
    except OSError as exc:
        add("OTP 시크릿 폴더", "bad", str(exc), "폴더가 없습니다", "install.sh 를 다시 실행하세요")
    try:
        conf = open(os.path.join(config.FR_DIR, "radiusd.conf")).read()
        bad = [k for k in ("auth_badpass", "auth_goodpass") if re.search(r"^\s*%s\s*=\s*yes" % k, conf, re.M)]
        add("RADIUS 로그 비밀번호", "good" if not bad else "bad", "남기지 않음 (auth_badpass, auth_goodpass 꺼짐)" if not bad else "켜짐: " + ", ".join(bad),
            "로그에 비밀번호가 평문으로 남습니다", "%s/radiusd.conf 에서 %s = no 로 바꾸고 재시작" % (config.FR_DIR, " / ".join(bad)))
    except OSError:
        pass
    rc, out = run(["chronyc", "tracking"])
    if rc == 0:
        m = re.search(r"System time\s*:\s*([\d.]+) seconds", out)
        off = float(m.group(1)) if m else None
        sync = "Leap status     : Normal" in out
        add("서버 시간 동기화", "good" if sync and (off is None or off < 5) else "bad",
            "chrony 동기화됨, 오차 %.3f초" % off if off is not None else out.strip().splitlines()[0],
            "시간이 30초 넘게 틀리면 OTP 가 모두 실패합니다", "chronyc sources 로 NTP 서버 연결을 확인하세요")
    else:
        rc, out = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
        add("서버 시간 동기화", "good" if out.strip() == "yes" else "bad", "NTP 동기화됨" if out.strip() == "yes" else "동기화 안 됨",
            "시간이 30초 넘게 틀리면 OTP 가 모두 실패합니다", "apt install chrony 후 systemctl enable --now chrony")
    fw = c_fw_status({})
    add("방화벽(ufw)", "good" if fw["state"] == "active" else "warn",
        {"active": "켜짐, 관리 웹 규칙 %d개" % len(fw.get("rules", [])), "inactive": "꺼짐", "none": "ufw 없음"}[fw["state"]],
        "서버 방화벽이 꺼져 있으면 웹·RADIUS 포트를 다른 장비(네트워크 방화벽)에서 막아야 합니다", "필요하면 ufw 를 켜고 설정 > 일반에서 허용 IP 를 다시 저장하세요")
    denies = _sshd_denies()
    add("VPN 계정 SSH 차단", "good" if config.VPN_GROUP in denies else "bad", "DenyGroups %s" % " ".join(denies) if denies else "설정 없음",
        "VPN 계정으로 서버에 SSH 로그인할 수 있습니다", "/etc/ssh/sshd_config.d/vpn-otp.conf 에 DenyGroups vpnotp 를 넣고 sshd 재시작")
    rc, out = run(["aa-status"])
    if rc == 0:
        prof = "freeradius" in out
        add("AppArmor", "good", "freeradius 프로필 있음 (vpn-otp 허용 규칙 추가됨)" if prof else "freeradius 프로필 없음")
    du = shutil.disk_usage(config.p("/var"))
    pct = du.used * 100 // du.total
    add("로그 디스크", "good" if pct < 85 else "bad", "%d%% 사용, %.1fGB 남음" % (pct, du.free / 1e9), "디스크가 차면 기록이 멈춥니다", "오래된 파일을 정리하세요")
    rc, out = run(["openssl", "x509", "-enddate", "-noout", "-in", config.TLS_CERT])
    if rc == 0:
        end = out.strip().split("=", 1)[-1]
        rc2, _ = run(["openssl", "x509", "-checkend", str(30 * 86400), "-noout", "-in", config.TLS_CERT])
        add("관리 웹 HTTPS", "good" if rc2 == 0 else "warn", "인증서 만료 %s" % end, "인증서가 30일 안에 만료됩니다",
            "%s, %s 를 새 인증서로 바꾸고 vpn-otp-web 을 재시작하세요" % (config.TLS_CERT, config.TLS_KEY))
    else:
        add("관리 웹 HTTPS", "bad", "인증서 없음", "HTTPS 인증서 파일이 없습니다", "install.sh 를 다시 실행하세요")
    return {"items": items}


# ---- 백업 (설정 > 백업) ----------------------------------------------------------------
def _bk(fn, *args, **kw):
    from . import backup
    try:
        return fn(*args, **kw)
    except backup.JobError as exc:
        raise Fail(exc.message, exc.cause, exc.fix)


def _target(a):
    from . import backup
    t = a.get("name")
    if t not in backup.TARGETS:
        raise Fail("알 수 없는 백업 대상입니다", "값: %r" % (t,), "backup 또는 logs")
    return t


def c_backup_apply(a):
    """관리 웹 설정 → /etc/vpn-otp/backup.json + systemd 타이머 (웹이 원본)"""
    from . import backup
    cfg = _bk(backup.clean_cfg, a.get("cfg") or {})
    backup.save_cfg(cfg)
    changed, msgs = backup.write_schedule(cfg)
    if msgs:
        raise Fail("백업 일정을 systemd 에 등록하지 못했습니다", " / ".join(msgs)[:400],
                   "systemctl status vpn-otp-backup.timer vpn-otp-logarchive.timer 를 확인하세요. 서비스 파일이 없으면 install.sh 를 다시 실행하세요")
    if any(t["on"] and t["mode"] == "ssh" for t in cfg["targets"].values()):
        _bk(backup.ensure_key)
    return {"changed": changed, "timers": backup.timers()}


def c_backup_timers(a):
    from . import backup
    return {"timers": backup.timers(), "space": backup.local_space(backup.load_cfg()["local_dir"])}


def c_backup_info(a):
    from . import backup
    return backup.info()


def c_backup_remote(a):
    """원격 파일 목록 (+ SSH 면 남은 공간)"""
    from . import backup
    t = _target(a)
    items = _bk(backup.remote_list, t, "**" if t == "logs" else "")
    return {"items": items, "df": backup.remote_df(t)}


def c_backup_test(a):
    from . import backup
    return {"steps": backup.test_target(_target(a))}


def c_backup_hostkey(a):
    from . import backup
    t = _target(a)
    if a.get("act") == "trust":
        return {"fingerprints": _bk(backup.trust_hostkey, t)}
    keys, fps = _bk(backup.scan_hostkey, t)
    return {"fingerprints": fps}


def c_backup_secret(a):
    from . import backup
    pw = a.get("password") or ""
    if pw and (len(pw) > 200 or "\n" in pw):
        raise Fail("rsync 비밀번호가 맞지 않습니다", "줄바꿈이 있거나 200자를 넘습니다", "상대 서버 rsyncd.secrets 의 비밀번호를 그대로 넣으세요")
    return {"set": backup.set_secret(_target(a), pw)}


def c_backup_key(a):
    from . import backup
    if a.get("renew"):
        for f in (backup.KEY_FILE, backup.KEY_FILE + ".pub"):
            try:
                os.remove(f)
            except OSError:
                pass
    return _bk(backup.ensure_key)


def c_backup_start(a):
    from . import backup
    kind = a.get("kind")
    _bk(backup.start, kind, str(a.get("actor") or "")[:64])
    return {"kind": kind}


def c_backup_verify(a):
    from . import backup
    kind = a.get("kind")
    name = os.path.basename(str(a.get("file") or ""))
    if kind not in ("system", "logs") or not (backup.NAME_SYS if kind == "system" else backup.NAME_LOG).match(name):
        raise Fail("확인할 파일 이름이 맞지 않습니다", name, "목록에서 고르세요")
    return _bk(backup.verify_local, kind, name)


COMMANDS = {k[2:]: v for k, v in globals().items() if k.startswith("c_")}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(1024 * 1024)
            req = json.loads(line.decode())
            fn = COMMANDS.get(req.get("cmd"))
            if not fn:
                raise Fail("알 수 없는 명령입니다", req.get("cmd", ""), "")
            res = {"ok": True}
            res.update(fn(req.get("args") or {}))
        except Fail as f:
            res = f.d
        except Exception as exc:  # 예상 못 한 오류도 원인을 돌려준다
            res = {"ok": False, "message": "도우미 처리 중 오류", "cause": "%s: %s" % (type(exc).__name__, exc), "fix": "journalctl -u vpn-otp-helper 를 확인하세요"}
        self.wfile.write((json.dumps(res, ensure_ascii=False) + "\n").encode())


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if sys.argv[1:2] == ["job"]:   # systemd 타이머가 부름: vpn-otp-helper job backup|logarchive
        from . import backup
        return backup.job_cli(sys.argv[2:])
    path = config.HELPER_SOCK
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    srv = Server(path, Handler)
    try:
        gid = grp.getgrnam(config.SERVICE_USER).gr_gid
        os.chown(path, 0, gid)
    except KeyError:
        pass
    os.chmod(path, 0o660)
    print("vpn-otp-helper listening on %s" % path, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
