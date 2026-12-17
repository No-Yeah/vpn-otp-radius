"""공통 도구: 시각, HTML, 가림(마스킹), IP 대역, 비밀번호 규칙."""
import datetime
import html
import ipaddress
import re
import secrets

USERNAME_RE = re.compile(r"^[a-z][a-z0-9._-]{1,31}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
RESERVED_USERS = {"root", "admin", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news", "uucp", "proxy",
                  "www-data", "backup", "list", "irc", "nobody", "systemd-network", "systemd-resolve", "messagebus",
                  "syslog", "freerad", "vpnotpweb", "sshd", "ubuntu", "_apt", "polkitd", "chrony"}


def now():
    return datetime.datetime.now().replace(microsecond=0)


def ts(dt=None):
    return (dt or now()).strftime("%Y-%m-%d %H:%M:%S")


def parse_ts(s):
    try:
        return datetime.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def short_ts(s):
    """'2026-12-08 13:05:22' → '12-08 13:05'"""
    return s[5:16] if s and len(s) >= 16 else (s or "-")


def ago_days(s):
    d = parse_ts(s)
    return (now() - d).days if d else None


def e(x):
    return html.escape("" if x is None else str(x), quote=True)


def token(n=32):
    return secrets.token_urlsafe(n)


# ---- 가림(마스킹) -------------------------------------------------------------
def mask_part(s):
    """앞뒤 한 글자만 남기고 가운데를 *. 두 글자면 뒤 한 글자만 가림."""
    s = s or ""
    n = len(s)
    if n <= 1:
        return s
    if n == 2:
        return s[0] + "*"
    return s[0] + "*" * (n - 2) + s[-1]


def mask_mail(m):
    if not m or "@" not in m:
        return mask_part(m or "")
    local, dom = m.rsplit("@", 1)
    return mask_part(local) + "@" + dom


def mask_ip(ip):
    if not ip:
        return ip or ""
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        if parts[0] == "127":
            return ip
        return "%s.***.***.%s" % (parts[0], parts[3])
    if ":" in ip:  # IPv6: 앞 두 묶음만 보임
        segs = ip.split(":")
        return ":".join(segs[:2]) + ":****"
    return ip


MASKERS = {"id": mask_part, "name": mask_part, "mail": mask_mail, "ip": mask_ip}
_MAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def mask_emails(text):
    """글 속의 메일 주소를 가린다 (원인 문구 등)."""
    return _MAIL_IN_TEXT.sub(lambda m: mask_mail(m.group(0)), text or "")


# ---- IP 대역 -------------------------------------------------------------------
def parse_cidrs(text):
    """줄바꿈·쉼표로 나눈 IP/CIDR 목록 → (정규화 목록, 오류 목록)."""
    out, bad = [], []
    for raw in re.split(r"[\s,]+", text or ""):
        raw = raw.strip()
        if not raw:
            continue
        try:
            net = ipaddress.ip_network(raw, strict=False)
            if net.prefixlen == 0:
                bad.append("%s (모든 IP 는 넣을 수 없습니다)" % raw)
                continue
            out.append(str(net))
        except ValueError:
            bad.append(raw)
    return out, bad


def ip_in(ip, cidrs):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for c in cidrs or []:
        try:
            if a in ipaddress.ip_network(c, strict=False):
                return True
        except ValueError:
            continue
    return False


# ---- 비밀번호 규칙 ----------------------------------------------------------------
def password_problems(pw, username="", initial=""):
    """규칙에 맞지 않는 이유 목록. 비어 있으면 통과."""
    probs = []
    pw = pw or ""
    kinds = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if kinds >= 3 and len(pw) < 8:
        probs.append("3종류 이상 문자면 8자 이상이어야 합니다 (지금 %d자)" % len(pw))
    elif kinds == 2 and len(pw) < 10:
        probs.append("2종류 문자면 10자 이상이어야 합니다 (지금 %d자)" % len(pw))
    elif kinds < 2:
        probs.append("영문 대문자·소문자·숫자·특수문자 중 2종류 이상을 섞어야 합니다")
    if len(pw) > 64:
        probs.append("64자 이하로 넣으세요")
    if username and username.lower() in pw.lower():
        probs.append("계정 이름이 들어간 비밀번호는 쓸 수 없습니다")
    if initial and pw == initial:
        probs.append("초기 비밀번호와 같은 비밀번호는 쓸 수 없습니다")
    if any(c in pw for c in "\r\n\t") or any(ord(c) < 32 for c in pw):
        probs.append("줄바꿈·탭 같은 제어 문자는 쓸 수 없습니다")
    return probs


def username_problem(u):
    if not USERNAME_RE.match(u or ""):
        return "영문 소문자로 시작해 2~32자, 소문자·숫자·. _ - 만 쓸 수 있습니다"
    if u in RESERVED_USERS or u.startswith("vpnotp"):
        return "시스템이 쓰는 이름이라 쓸 수 없습니다"
    return ""


def domain_allowed(email, domains):
    """허용 도메인(화이트리스트) 검사. *.corp.example.com 형식 지원. 목록이 비면 모두 막는다."""
    if not email or "@" not in email:
        return False
    dom = email.rsplit("@", 1)[1].lower()
    for d in domains or []:
        d = d.strip().lower()
        if not d:
            continue
        if d.startswith("*."):
            if dom.endswith(d[1:]):
                return True
        elif dom == d:
            return True
    return False
