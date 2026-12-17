"""설치본 /etc/pam.d/radiusd 의 그룹 순서를 실제 libpam 으로 시험한다.
pam_google_authenticator 는 이 컨테이너에 없어서 그 줄만 pam_deny 로 바꾼다
(= OTP 임시 중지 그룹이면 그 줄을 건너뛰어 비밀번호만 확인, 아니면 거기서 실패)."""
import ctypes
import ctypes.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(os.path.dirname(HERE), "conf", "pam-radiusd")).read()
TEST = SRC.replace("pam_google_authenticator.so forward_pass secret=/var/lib/vpn-otp/otp/${USER} user=freerad", "pam_deny.so")
assert "pam_deny.so" in TEST
open("/etc/pam.d/vpnotp-test", "w").write(TEST)

libpam = ctypes.CDLL(ctypes.util.find_library("pam"))
libc = ctypes.CDLL(None)
libc.calloc.restype = ctypes.c_void_p
libc.strdup.restype = ctypes.c_void_p


class PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class PamResponse(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


CONV = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.POINTER(PamMessage)), ctypes.POINTER(ctypes.POINTER(PamResponse)), ctypes.c_void_p)


class PamConv(ctypes.Structure):
    _fields_ = [("conv", CONV), ("appdata_ptr", ctypes.c_void_p)]


def pam_auth(user, password):
    pw = password.encode()

    @CONV
    def conv(n, msgs, resp, _):
        arr = libc.calloc(n, ctypes.sizeof(PamResponse))
        rs = ctypes.cast(arr, ctypes.POINTER(PamResponse))
        for i in range(n):
            if msgs[i].contents.msg_style == 1:  # PAM_PROMPT_ECHO_OFF
                rs[i].resp = libc.strdup(pw)
        resp[0] = rs
        return 0
    h = ctypes.c_void_p()
    c = PamConv(conv, None)
    r = libpam.pam_start(b"vpnotp-test", user.encode(), ctypes.byref(c), ctypes.byref(h))
    if r:
        return "start-fail"
    a = libpam.pam_authenticate(h, 0)
    m = libpam.pam_acct_mgmt(h, 0) if a == 0 else None
    libpam.pam_end(h, 0)
    return "ok" if a == 0 and m == 0 else "fail(auth=%s acct=%s)" % (a, m)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


results = []


def check(name, cond, detail=""):
    results.append(cond)
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← " + str(detail)))


for g in ("vpnotp", "vpnotp-nootp", "vpnotp-hold", "vpnotp-expired"):
    if sh("getent", "group", g).returncode:
        sh("groupadd", "--system", g)
users = {"pt.nootp": [], "pt.otp": [], "pt.hold": ["vpnotp-hold"], "pt.exp": ["vpnotp-expired"], "pt.chg": []}
for u, extra in users.items():
    sh("userdel", u)
    assert sh("useradd", "-M", "-N", "-g", "vpnotp", "-d", "/nonexistent", "-s", "/usr/sbin/nologin", u).returncode == 0
    subprocess.run(["chpasswd"], input="%s:Pt!Pass2026x\n" % u, text=True, check=True)
    for g in extra + (["vpnotp-nootp"] if u != "pt.otp" else []):
        sh("gpasswd", "-a", u, g)
sh("userdel", "pt.other")
sh("useradd", "-M", "-s", "/usr/sbin/nologin", "pt.other")
subprocess.run(["chpasswd"], input="pt.other:Pt!Pass2026x\n", text=True, check=True)
sh("chage", "-d", "0", "pt.chg")

print("[실제 libpam 으로 /etc/pam.d/radiusd 순서 시험]")
check("vpnotp 기본 그룹 계정 + OTP 중지 → 비밀번호만으로 성공 (기본 그룹을 ingroup 으로 인식)", pam_auth("pt.nootp", "Pt!Pass2026x") == "ok", pam_auth("pt.nootp", "Pt!Pass2026x"))
check("틀린 비밀번호 거부", pam_auth("pt.nootp", "wrong") != "ok")
check("OTP 중지 아님 → OTP 줄에서 멈춤 (건너뛰기 [success=1] 가 OTP 중지일 때만)", pam_auth("pt.otp", "Pt!Pass2026x") != "ok")
check("로그인 임시 중지(vpnotp-hold) → 맞는 비밀번호도 거부", pam_auth("pt.hold", "Pt!Pass2026x") != "ok")
check("비밀번호 기간 지남(vpnotp-expired) → 맞는 비밀번호도 거부", pam_auth("pt.exp", "Pt!Pass2026x") != "ok")
check("vpnotp 그룹 아닌 리눅스 계정 → 거부", pam_auth("pt.other", "Pt!Pass2026x") != "ok")
check("다음 로그인 때 변경 강제(chage -d 0) → 계정 단계에서 거부", pam_auth("pt.chg", "Pt!Pass2026x") != "ok", pam_auth("pt.chg", "Pt!Pass2026x"))
import time as _t
today = int(_t.time() // 86400)
sh("chage", "-M", "90", "-W", "14", "-d", _t.strftime("%Y-%m-%d", _t.gmtime((today - 89) * 86400)), "pt.nootp")
check("서버 /etc/shadow 최대 90일: 89일 전 변경 → 성공", pam_auth("pt.nootp", "Pt!Pass2026x") == "ok", pam_auth("pt.nootp", "Pt!Pass2026x"))
sh("chage", "-d", _t.strftime("%Y-%m-%d", _t.gmtime((today - 91) * 86400)), "pt.nootp")
check("서버 /etc/shadow 최대 90일: 91일 전 변경 → 계정 단계에서 거부", pam_auth("pt.nootp", "Pt!Pass2026x") != "ok", pam_auth("pt.nootp", "Pt!Pass2026x"))
sh("gpasswd", "-d", "pt.exp", "vpnotp-expired")
check("vpnotp-expired 에서 빼면 바로 다시 성공", pam_auth("pt.exp", "Pt!Pass2026x") == "ok")
for u in list(users) + ["pt.other"]:
    sh("userdel", u)
os.remove("/etc/pam.d/vpnotp-test")
print("결과: %d / %d 통과" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
