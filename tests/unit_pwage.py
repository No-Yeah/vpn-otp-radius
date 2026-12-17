"""비밀번호 사용 기간 계산·자동 처리 단위 시험 (도우미·메일은 가짜로 바꿔 끼움)."""
import datetime
import os
import shutil
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="pwage-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import accounts, hclient, mailer, services, store, util  # noqa: E402

calls, sent = [], []
hclient.call = lambda cmd, timeout=120, **a: calls.append((cmd, a)) or {}
mailer.send = lambda kind, to, subject, body, account="", actor="", ip="", images=None: sent.append((kind, to, subject, body)) or {"result": "sent", "cause": "", "fix": ""}
NOW = [datetime.datetime(2026, 12, 9, 10, 0, 0)]
util.now = lambda: NOW[0]
store.init()
store.set_setting("portal_url", "https://vpn.example.com/password")
res = []


def check(name, cond, detail=""):
    res.append(cond)
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


import time as _t
s0 = store.settings_all()
check("3개월 = 90일 (서버 /etc/shadow 최대 사용 일수)", accounts.pw_days(s0) == 90 and accounts.shadow_policy(s0) == (90, 14), accounts.shadow_policy(s0))
fake = {"pw_changed_at": "2026-09-01 08:00:00", "created_at": "2026-01-01 00:00:00"}
lastchg = int(_t.mktime(datetime.datetime(2026, 9, 1, 8).timetuple()) // 86400)   # chpasswd 가 적는 값과 같은 계산


def pam_expired(at):
    """pam_unix: curdays - lastchg > max 이면 만료"""
    return int(_t.mktime(at.timetuple()) // 86400) - lastchg > 90


st0, due0, _ = accounts.pw_state(fake, s0)
before = due0 - datetime.timedelta(seconds=1)
NOW[0] = before
b_ = accounts.pw_state(fake, s0)[0]
NOW[0] = due0
a_ = accounts.pw_state(fake, s0)[0]
NOW[0] = datetime.datetime(2026, 12, 9, 10, 0, 0)
check("막히는 시각이 서버 pam_unix 계산과 1초도 안 어긋남", b_ != "expired" and a_ == "expired" and not pam_expired(before) and pam_expired(due0), (due0, b_, a_))


def add(u, changed, created="2026-01-01 09:00:00"):
    store.x("INSERT INTO accounts(username, name, email, created_at, created_by, pw_initial, pw_changed_at) VALUES (?,?,?,?,?,?,?)",
            (u, "시험", u + "@example.com", created, "test", 0 if changed else 1, changed))


add("old.user", "2026-09-01 08:00:00")       # 12-01 기한 → 지남
add("soon.user", "2026-09-20 08:00:00")      # 12-20 기한 → 11일 남음 (안내 대상)
add("ok.user", "2026-11-01 08:00:00")        # 2027-02-01 기한
add("new.user", None, "2026-08-15 08:00:00")  # 바꾼 적 없음 → 만든 날 기준 11-15 기한 → 지남
s = store.settings_all()
check("기본 사용 기간 3개월", s["pw_max_months"] == 3)
st = {a["username"]: accounts.pw_state(a, s)[0] for a in accounts.all_accounts()}
check("상태 계산 (지남·곧·정상·만든 날 기준)", st == {"old.user": "expired", "soon.user": "soon", "ok.user": "ok", "new.user": "expired"}, st)

r = services.expire_passwords(force=True)
check("자동 처리: 2명 막고 3통 보냄 (지남 2 + 기한 전 안내 1)", r == (2, 0, 3), r)
check("막을 때 도우미에 vpnotp-expired 그룹 추가 요청", ("group", {"user": "old.user", "group": "expired", "on": True}) in calls, calls)
check("메일은 각 사용자의 등록된 메일로", sorted(m[1] for m in sent) == ["new.user@example.com", "old.user@example.com", "soon.user@example.com"], [m[1] for m in sent])
check("안내 메일에 초기화 링크", all("/reset/" in m[3] for m in sent))
r = services.expire_passwords(force=True)
check("같은 주기에는 메일을 다시 보내지 않음", r == (0, 0, 0) and len(sent) == 3, r)

NOW[0] = datetime.datetime(2026, 12, 10, 22, 0, 0)
store.x("UPDATE accounts SET pw_changed_at='2026-09-09 08:00:00' WHERE username='ok.user'")  # 12-09 기한 → 지남
r = services.expire_passwords(force=True)
check("밤(22시): 막는 것은 바로, 메일은 미룸", r == (1, 0, 0), r)
NOW[0] = datetime.datetime(2026, 12, 11, 9, 5, 0)
r = services.expire_passwords(force=True)
check("다음 날 09시 넘어 메일 보냄", r == (0, 0, 1), r)

store.set_setting("pw_max_months", 6)
r = services.expire_passwords(force=True)
check("6개월로 늘리면 기한 안 지난 계정은 풀림", r[1] == 3 and ("group", {"user": "old.user", "group": "expired", "on": False}) in calls, r)
store.set_setting("pw_max_months", 0)
r = services.expire_passwords(force=True)
check("0(사용 안 함)이면 모두 풀림", all(not a["pw_expired"] for a in accounts.all_accounts()), r)

store.set_setting("pw_max_months", 3)
services.expire_passwords(force=True)
calls.clear()
store.x("UPDATE accounts SET pw_changed_at=? WHERE username='old.user'", (util.ts(),))
accounts.clear_expired("old.user", "admin", "127.0.0.1", "시험")
check("새 비밀번호 → 막힘 해제 (그룹에서 뺌)", ("group", {"user": "old.user", "group": "expired", "on": False}) in calls and not accounts.get("old.user")["pw_expired"], calls)
ev = store.q("SELECT action FROM events WHERE kind='change' ORDER BY id")
check("변경 이력: 기간 지남·해제 기록", any(e["action"] == "비밀번호 기간 지남 (접속 막음)" for e in ev) and any(e["action"] == "비밀번호 기간 해제" for e in ev))
ok, bad, n = store.verify_chain()
check("기록 해시 사슬 일치", ok, bad)
shutil.rmtree(ROOT)
print("결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
