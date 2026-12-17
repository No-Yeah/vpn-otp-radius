"""RADIUS 인증 요청(PAP) 보내기 — 관리 웹의 로그인 테스트·점검용 (RFC 2865, Message-Authenticator 포함)."""
import hashlib
import hmac
import os
import socket
import struct
import time

ACCESS_REQUEST, ACCESS_ACCEPT, ACCESS_REJECT, ACCESS_CHALLENGE = 1, 2, 3, 11
A_USER_NAME, A_USER_PASSWORD, A_NAS_IP, A_REPLY_MESSAGE, A_CALLING, A_NAS_ID, A_MSG_AUTH = 1, 2, 4, 18, 31, 32, 80


def _attr(t, v):
    if len(v) > 253:
        raise ValueError("RADIUS 속성 값이 너무 깁니다")
    return struct.pack("!BB", t, len(v) + 2) + v


def hide_password(pw, secret, authenticator):
    pw = pw.encode()
    if len(pw) > 128:
        raise ValueError("비밀번호가 너무 깁니다")
    pw += b"\x00" * (-len(pw) % 16 or (16 if not pw else 0))
    out, last = b"", authenticator
    for i in range(0, len(pw), 16):
        b = hashlib.md5(secret + last).digest()
        chunk = bytes(x ^ y for x, y in zip(pw[i:i + 16], b))
        out += chunk
        last = chunk
    return out


def build_request(user, password, secret, ident=None, nas_ip="127.0.0.2", calling="", nas_id="vpn-otp-web"):
    secret = secret.encode() if isinstance(secret, str) else secret
    ident = os.urandom(1)[0] if ident is None else ident
    ra = os.urandom(16)
    attrs = (_attr(A_USER_NAME, user.encode()) + _attr(A_USER_PASSWORD, hide_password(password, secret, ra)) +
             _attr(A_NAS_IP, socket.inet_aton(nas_ip)) + _attr(A_NAS_ID, nas_id.encode()))
    if calling:
        attrs += _attr(A_CALLING, calling.encode())
    ma_pos = len(attrs)
    attrs += _attr(A_MSG_AUTH, b"\x00" * 16)
    length = 20 + len(attrs)
    pkt = struct.pack("!BBH", ACCESS_REQUEST, ident, length) + ra + attrs
    mac = hmac.new(secret, pkt, hashlib.md5).digest()
    pkt = pkt[:20 + ma_pos + 2] + mac + pkt[20 + ma_pos + 18:]
    return pkt, ident, ra


def parse_attrs(data):
    out, i = [], 20
    while i + 2 <= len(data):
        t, ln = data[i], data[i + 1]
        if ln < 2 or i + ln > len(data):
            break
        out.append((t, data[i + 2:i + ln]))
        i += ln
    return out


def check_response(resp, ident, ra, secret):
    secret = secret.encode() if isinstance(secret, str) else secret
    if len(resp) < 20:
        return False
    code, rid, length = struct.unpack("!BBH", resp[:4])
    if rid != ident or length > len(resp):
        return False
    expect = hashlib.md5(resp[:4] + ra + resp[20:length] + secret).digest()
    return hmac.compare_digest(expect, resp[4:20])


def authenticate(user, password, secret, host="127.0.0.1", port=1812, source="127.0.0.2", timeout=3.0, tries=2, calling=""):
    """{'result': accept|reject|challenge|timeout|bad_secret|error, 'message': 서버 답변 문구, 'ms': 걸린 시간}"""
    t0 = time.time()
    try:
        pkt, ident, ra = build_request(user, password, secret, nas_ip=source, calling=calling)
    except ValueError as exc:
        return {"result": "error", "message": str(exc), "ms": 0}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            s.bind((source, 0))
        except OSError:
            pass  # 출발지 주소를 못 쓰면 기본 주소로 보낸다 (점검에서 따로 알려 준다)
        s.settimeout(timeout)
        for _ in range(tries):
            try:
                s.sendto(pkt, (host, port))
                while True:
                    resp, _addr = s.recvfrom(4096)
                    if len(resp) >= 2 and resp[1] == ident:
                        break
            except socket.timeout:
                continue
            except OSError as exc:
                return {"result": "error", "message": "%s" % exc, "ms": int((time.time() - t0) * 1000)}
            ms = int((time.time() - t0) * 1000)
            if not check_response(resp, ident, ra, secret):
                return {"result": "bad_secret", "message": "응답 검증 실패(비밀키 불일치 가능)", "ms": ms}
            msg = " ".join(v.decode("utf-8", "replace") for t, v in parse_attrs(resp) if t == A_REPLY_MESSAGE)
            code = resp[0]
            res = {ACCESS_ACCEPT: "accept", ACCESS_REJECT: "reject", ACCESS_CHALLENGE: "challenge"}.get(code, "error")
            return {"result": res, "message": msg, "ms": ms}
        return {"result": "timeout", "message": "응답 없음", "ms": int((time.time() - t0) * 1000)}
    finally:
        s.close()
