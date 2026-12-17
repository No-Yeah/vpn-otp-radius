"""장기 미사용 '알림만 / 로그인 막기' 토글 단위 시험 (도우미·메일은 가짜)."""
import datetime
import os
import shutil
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="idle-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import accounts, hclient, mailer, services, store, util  # noqa: E402

calls, sent = [], []
hclient.call = lambda cmd, timeout=120, **a: calls.append((cmd, a)) or {}
mailer.send = lambda kind, to, subject, body, account="", actor="", ip="", images=None: sent.append((kind, to, subject, body)) or {"result": "sent", "cause": "", "fix": ""}
NOW = [datetime.datetime(2026, 12, 10, 10, 0, 0)]
util.now = lambda: NOW[0]
store.init()
store.set_setting("pw_max_months", 0)
res = []


def check(name, cond, detail=""):
    res.append(bool(cond))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


def add(u, created, last=None):
    store.x("INSERT INTO accounts(username, name, email, created_at, created_by, pw_initial, last_success_at) VALUES (?,?,?,?,?,0,?)",
            (u, "시험", u + "@example.com", created, "test", last))


add("old.used", "2026-01-01 09:00:00", "2026-08-01 09:00:00")   # 131일 전 접속 → 오래 안 씀
add("never.used", "2026-08-15 09:00:00")                          # 접속 없음, 만든 지 117일 → 오래 안 씀
add("recent.user", "2026-01-01 09:00:00", "2026-12-01 09:00:00")  # 9일 전
add("manual.hold", "2026-01-01 09:00:00", "2026-07-01 09:00:00")  # 오래 안 씀 + 관리자가 직접 건 중지
store.x("UPDATE accounts SET login_hold_until='9999-12-31 00:00:00', login_hold_reason='퇴사 확인 중' WHERE username='manual.hold'")
s = store.settings_all()
check("기본값: 90일, 알림만", s["idle_vpn"] == 90 and s["idle_vpn_action"] == "notify", (s["idle_vpn"], s["idle_vpn_action"]))
st = {a["username"]: accounts.idle_state(a, s)[:2] for a in accounts.all_accounts()}
check("오래 안 씀 판정 (마지막 접속, 없으면 만든 날 기준)", st["old.used"] == (True, 131) and st["never.used"] == (True, 117) and not st["recent.user"][0], st)

r = services.apply_idle(force=True)
check("알림만: 아무도 막지 않음", r == (0, 0, 0) and not calls, (r, calls))
a = accounts.get("old.used")
chips = [t for k, t in accounts.status_chips(a, {}, 0, 0, s)]
check("알림만: 목록 상태에 '오래 안 씀 131일'", "오래 안 씀 131일" in chips, chips)

store.set_setting("idle_vpn_action", "block")
r = services.apply_idle(force=True)
check("로그인 막기: 2명 막음 (직접 건 중지·최근 접속은 그대로)", r[0] == 2, r)
check("막을 때 vpnotp-hold 그룹 추가 (PAM 이 거부)", ("group", {"user": "old.used", "group": "hold", "on": True}) in calls, calls)
a = accounts.get("old.used")
check("막힘 표시·사유", a["idle_blocked"] == 1 and "장기 미사용" in a["login_hold_reason"], dict(a))
check("본인 메일로 안내 (2통)", sorted(m[1] for m in sent) == ["never.used@example.com", "old.used@example.com"] and all(m[0] == "idle" for m in sent), sent)
check("직접 건 중지는 사유 그대로", accounts.get("manual.hold")["login_hold_reason"] == "퇴사 확인 중")
chips = [t for k, t in accounts.status_chips(accounts.get("old.used"), {}, 0, 0, s)]
check("상태 알약: '오래 안 씀 · 막힘' (로그인 중지와 겹치지 않음)", "오래 안 씀 · 막힘" in chips and "로그인 중지" not in chips, chips)
r = services.apply_idle(force=True)
check("다시 돌려도 중복 처리·메일 없음", r == (0, 0, 0) and len(sent) == 2, r)

calls.clear()
accounts.unhold("admin", "old.used", "login", "127.0.0.1")
a = accounts.get("old.used")
check("관리자 '로그인 다시 허용' → 풀림 + 오늘부터 다시 셈", not a["idle_blocked"] and a["idle_reset_at"] == util.ts() and not accounts.idle_state(a)[0], dict(a))
r = services.apply_idle(force=True)
check("푼 계정은 바로 다시 막히지 않음", r[0] == 0, r)
NOW[0] += datetime.timedelta(days=91)
r = services.apply_idle(force=True)
check("푼 뒤에도 90일 넘게 안 쓰면 다시 막음", accounts.get("old.used")["idle_blocked"] == 1, r)

calls.clear()
store.set_setting("idle_vpn_action", "notify")
r = services.apply_idle(force=True)
check("알림만으로 바꾸면 자동으로 막은 계정만 풂", r[1] >= 2 and all(not x["idle_blocked"] for x in accounts.all_accounts())
      and accounts.get("manual.hold")["login_hold_until"], r)
check("풀 때 vpnotp-hold 그룹에서 뺌", ("group", {"user": "never.used", "group": "hold", "on": False}) in calls, calls)
store.set_setting("idle_vpn_action", "block")
store.set_setting("idle_vpn", 365)
r = services.apply_idle(force=True)
check("기준을 365일로 늘리면 막을 계정 없음", r[0] == 0, r)
ev = [e["action"] for e in store.q("SELECT action FROM events WHERE kind='change'")]
check("변경 이력: 막음·해제 기록", "장기 미사용 로그인 막음" in ev and "장기 미사용 막힘 해제" in ev, ev)
ok, bad, n = store.verify_chain()
check("기록 해시 사슬 일치", ok, bad)
shutil.rmtree(ROOT)
print("결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
