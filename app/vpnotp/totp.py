"""TOTP (RFC 6238, SHA1, 6자리, 30초) — 일반 OTP 앱과 같은 방식."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse


def new_secret(nbytes=20):
    return base64.b32encode(secrets.token_bytes(nbytes)).decode().rstrip("=")


def _key(secret):
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def hotp(secret, counter, digits=6):
    mac = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def step(t=None):
    return int((time.time() if t is None else t) // 30)


def code_at(secret, step_no):
    return hotp(secret, step_no)


def now_code(secret, offset_steps=0):
    return hotp(secret, step() + offset_steps)


def verify(secret, code, window=1, used_steps=()):
    """맞으면 쓴 step 번호, 틀리면 None. used_steps 에 있는 step 은 다시 못 쓴다."""
    code = (code or "").strip()
    if not code.isdigit() or len(code) != 6:
        return None
    now = step()
    for d in range(-window, window + 1):
        s = now + d
        if s in used_steps:
            continue
        if hmac.compare_digest(hotp(secret, s), code):
            return s
    return None


def uri(secret, account, issuer):
    label = urllib.parse.quote("%s:%s" % (issuer, account))
    q = urllib.parse.urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": 30})
    return "otpauth://totp/%s?%s" % (label, q)


def ga_file(secret):
    """pam_google_authenticator 가 읽는 시크릿 파일 내용."""
    return "%s\n\" RATE_LIMIT 3 30\n\" WINDOW_SIZE 3\n\" DISALLOW_REUSE\n\" TOTP_AUTH\n" % secret
