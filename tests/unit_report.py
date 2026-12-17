"""월간 접속 이력 메일 단위 시험: 첫 평일(주말·공휴일·회사 휴무일), 자동 발송 시점, 받는 사람, 표 내용, 부서장 메일, 재발송."""
import datetime
import json
import os
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="report-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import hclient, mailer, org, reports, store, util  # noqa: E402
from vpnotp.errors import AppError  # noqa: E402

calls, sent = [], []
hclient.call = lambda cmd, timeout=120, **a: calls.append((cmd, a)) or {"total": 0, "changed": [], "failed": []}
FAIL_TO = set()


def fake_send(kind, to, subject, body, account="", actor="", ip="", images=None, html=None):
    r = {"result": "failed", "cause": "시험: 받는 서버 거부", "fix": ""} if to in FAIL_TO else {"result": "sent", "cause": "", "fix": ""}
    sent.append({"kind": kind, "to": to, "subject": subject, "body": body, "html": html or "", "account": account, "result": r["result"]})
    store.log("mail", kind, actor=actor, target=account, result=r["result"], detail={"to": to})
    return r


mailer.send = fake_send
NOW = [datetime.datetime(2026, 12, 11, 10, 0, 0)]
util.now = lambda: NOW[0]
store.init()
res = []


def check(name, cond, detail=""):
    res.append(bool(cond))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


def fw(y, m):
    return reports.first_workday(y, m).isoformat()


# ---- 첫 평일 -------------------------------------------------------------------
print("[첫 평일]")
n = store.q1("SELECT COUNT(*) n FROM holidays")["n"]
check("기본 공휴일 넣음 (2026·2027)", n >= 40 and store.q1("SELECT 1 FROM holidays WHERE day='2027-02-09'"), n)
for (y, m), want in {(2026, 3): "2026-03-03", (2026, 11): "2026-11-02", (2026, 12): "2026-12-01", (2027, 1): "2027-01-04",
                     (2027, 2): "2027-02-01", (2027, 3): "2027-03-02", (2027, 5): "2027-05-04", (2027, 8): "2027-08-02",
                     (2027, 10): "2027-10-01", (2027, 11): "2027-11-01", (2026, 6): "2026-06-01"}.items():
    check("%d년 %d월 첫 평일 = %s" % (y, m, want), fw(y, m) == want, fw(y, m))
store.x("INSERT INTO holidays(day, name, source, off) VALUES ('2027-01-04','창립기념일','회사',0)")
check("회사 휴무일 더하면 뒤로 밀림 (1/4 → 1/5)", fw(2027, 1) == "2027-01-05", fw(2027, 1))
store.x("UPDATE holidays SET off=1 WHERE day='2027-03-01'")
check("기본 공휴일을 빼면 평일로 셈 (3/1)", fw(2027, 3) == "2027-03-01", fw(2027, 3))
store.x("DELETE FROM holidays WHERE day='2027-01-04'")
store.x("UPDATE holidays SET off=0 WHERE day='2027-03-01'")
check("달 계산: 2026-01 -1 → 2025-12, 2026-12 +1 → 2027-01", reports.add_months("2026-01", -1) == "2025-12" and reports.add_months("2026-12", 1) == "2027-01")
up = reports.upcoming(3)
check("앞으로 발송일 3개 (2027-01-04 부터)", [a.date().isoformat() for a, _ in up] == ["2027-01-04", "2027-02-01", "2027-03-02"] and up[0][1] == "2026-12", up)

# ---- 자료 ----------------------------------------------------------------------
def add(u, name, email, first=None, dept=None):
    store.x("INSERT INTO accounts(username, name, email, created_at, created_by, pw_initial, first_vpn_at, dept_id) VALUES (?,?,?,?,?,0,?,?)",
            (u, name, email, "2026-01-01 09:00:00", "test", first, dept))


def auth(u, ts, ok, state="", ip="203.0.113.9", msg=""):
    store.log("auth", "VPN 인증 성공" if ok else "VPN 인증 실패", actor=u, ip=ip, target=u, result="ok" if ok else "fail",
              detail={"nas": "192.0.2.2", "msg": msg, "src": "vpn", "calling": ip, "state": state}, when=ts)


def sess(u, start, stop, dur, sid):
    store.x("INSERT INTO vpn_sessions(session_id, username, nas_ip, client_ip, framed_ip, started, last_update, stopped, duration, cause) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", (sid, u, "192.0.2.2", "203.0.113.9", "10.8.0.5", start, stop, stop, dur, "User-Request"))


d_hq = org.create("t", "", "경영지원본부")
d_hr = org.create("t", "", "인사팀", d_hq)
d_sales = org.create("t", "", "영업팀")
add("hong.gd", "홍길동", "hong.gd@example.com", "2026-10-02 09:00:00", d_hr)
add("kim.cs", "김철수", "kim.cs@example.com", "2026-12-01 08:00:00", d_hr)
add("park.hn", "박하나", "park.hn@example.com", "2026-11-03 09:00:00", d_hq)
add("never.vpn", "이없음", "never.vpn@example.com", None, d_sales)
add("lee.yh", "이영희", "lee.yh@example.com", "2026-12-02 09:00:00", d_sales)
org.set_head("t", "", d_hq, "park.hn")
org.set_head("t", "", d_sales, "lee.yh")
auth("hong.gd", "2026-10-02 09:00:00", True)
auth("hong.gd", "2026-12-01 08:59:00", False, msg="pam: Authentication failure")
auth("hong.gd", "2026-12-01 09:00:00", True)
sess("hong.gd", "2026-12-01 09:00:10", "2026-12-01 17:30:10", 30600, "S1")
auth("hong.gd", "2026-12-03 13:00:00", True)
auth("hong.gd", "2026-12-05 22:00:00", False, state="hold")
auth("kim.cs", "2026-12-01 08:00:00", True)
sess("kim.cs", "2026-12-01 08:00:05", "2026-12-01 09:00:05", 3600, "S2")

print("[표 내용]")
rows = reports.month_detail("hong.gd", "2026-12")
check("12월 상세: 4줄 (실패 2, 성공 2)", len(rows) == 4 and sum(1 for r in rows if not r["ok"]) == 2, rows)
r1 = next(r for r in rows if r["ts"] == "2026-12-01 09:00:00")
check("로그인 성공 ↔ 접속 기록 이어 붙임 (8시간 30분, 종료 시각)", r1["sec"] == 30600 and r1["end"] == "2026-12-01 17:30:10", r1)
check("실패 원인: 비밀번호·OTP / 로그인 임시 중지", [r["why"] for r in rows if not r["ok"]] == ["비밀번호 또는 OTP 가 틀림", "로그인 임시 중지 중"], rows)
yr = reports.year_rows("hong.gd", "2026-12")
check("최근 1년 표: 기록이 있는 10월부터 (10·11·12월)", [(y, m) for y, m, *_ in yr] == [(2026, 10), (2026, 11), (2026, 12)], yr)
check("12월 합계: 성공 2, 실패 2, 접속한 날 2, 30600초", yr[-1][2:] == (2, 2, 2, 30600), yr[-1])
a = store.q1("SELECT * FROM accounts WHERE username='hong.gd'")
subj, text, html = reports.render_user(a, "2026-12")
check("제목: 2026년 12월 VPN 접속 이력", subj == "[VPN OTP] 2026년 12월 VPN 접속 이력", subj)
check("HTML 표: 지난달 표 머리글·최근 1년 표(년 칸 rowspan)·합계", all(k in html for k in ("<table", "접속 IP", "로그인 실패", "rowspan=\"3\"", "2026년", "합계 (3개월)", "8시간 30분")), html[:300])
check("본인 메일은 IP 를 가리지 않음", "203.0.113.9" in html)
check("글 본문(HTML 못 여는 프로그램용)에도 표", "날짜" in text and "합계" in text and "12-01" in text, text[:300])
subj2, _, html2 = reports.render_user(a, "2026-12", mask_ip=True, for_other=True)
check("재발송(다른 사람에게): 제목에 대상, IP 가림", "홍길동(hong.gd)" in subj2 and "203.***.***.9" in html2 and "203.0.113.9" not in html2, subj2)
yr2 = reports.year_rows("never.vpn", "2026-12")
check("기록이 하나도 없으면 그 달 한 줄 (0)", yr2 == [(2026, 12, 0, 0, 0, 0)], yr2)

# ---- 받는 사람·자동 발송 ----------------------------------------------------------------
print("[자동 발송]")
check("받는 사람: VPN 시도 있는 4명 (시도 없는 never.vpn 빠짐)", [r["username"] for r in reports.recipients()] == ["hong.gd", "kim.cs", "lee.yh", "park.hn"],
      [r["username"] for r in reports.recipients()])
store.x("UPDATE accounts SET report_exclude=1 WHERE username='kim.cs'")
check("발송 제외는 빠짐", "kim.cs" not in [r["username"] for r in reports.recipients()])
check("꺼져 있으면 보내지 않음", reports.run_due() is None and not sent)
store.set_setting("report_on", True)
store.set_setting("report_since", "2026-12-11 10:00:00")
check("12월 발송 시각(12-01 09:00) 뒤에 켜면 이번 달은 건너뜀", reports.run_due() is None and reports.state()["state"] == "late", reports.state())
check("다음 발송 = 2027-01-04 09:00, 12월분", reports.state()["next"][0] == datetime.datetime(2027, 1, 4, 9) and reports.state()["next"][1] == "2026-12",
      reports.state()["next"])
NOW[0] = datetime.datetime(2027, 1, 4, 8, 59)
check("첫 평일 09시 전에는 안 보냄", reports.run_due() is None and not sent)
NOW[0] = datetime.datetime(2027, 1, 1, 10, 0)
check("1월 1일(공휴일)에는 안 보냄", reports.run_due() is None and not sent)
NOW[0] = datetime.datetime(2027, 1, 4, 9, 0, 30)
FAIL_TO.add("lee.yh@example.com")
info = reports.run_due()
users = sorted(m["account"] for m in sent if m["kind"] == "report")
check("1월 첫 평일 09시: 12월분을 받는 사람에게 보냄 (제외 빼고)", users == ["hong.gd", "lee.yh", "park.hn"], users)
heads = sorted(m["account"] for m in sent if m["kind"] == "report_head")
check("부서장 메일: park.hn(경영지원본부), lee.yh(영업팀)", heads == ["lee.yh", "park.hn"], heads)
hm = next(m for m in sent if m["kind"] == "report_head" and m["account"] == "park.hn")
check("부서장 메일: 아래 부서(인사팀) 사람까지, 제외된 사람 기록도 나옴", "인사팀" in hm["html"] and "hong.gd" in hm["html"] and "kim.cs" in hm["html"] and "영업팀" not in hm["html"].split("<table")[1],
      hm["html"][:400])
check("부서장 메일에는 IP 없음", "203.0.113.9" not in hm["html"] and "203.***" not in hm["html"])
check("결과 기록: 실패 1 (lee.yh)", info["user"]["failed"] == 1 and info["user"]["sent"] == 2, info)
n_before = len(sent)
NOW[0] = datetime.datetime(2027, 1, 4, 9, 5)
check("같은 달은 다시 보내지 않음", reports.run_due() is None and len(sent) == n_before)
FAIL_TO.clear()
info2 = reports.send_month("2026-12", "admin.kim", only_failed=True)
again = sorted((m["kind"], m["account"]) for m in sent[n_before:])
check("실패한 사람만 다시 보내기: lee.yh 의 본인 메일·부서장 메일만", again == [("report", "lee.yh"), ("report_head", "lee.yh")] and
      info2["totals"]["user"].get("sent") == 3 and info2["totals"]["head"].get("sent") == 2, (again, info2))
NOW[0] = datetime.datetime(2027, 2, 1, 18, 30)
check("18시 넘으면 그날은 안 보냄", reports.run_due() is None)
NOW[0] = datetime.datetime(2027, 2, 2, 9, 10)
n_before = len(sent)
reports.run_due()
check("서버가 꺼져 첫 평일을 놓쳐도 그달 안에 보냄 (2/2, 1월분)", any(m["subject"].startswith("[VPN OTP] 2027년 1월") for m in sent[n_before:]), [m["subject"] for m in sent[n_before:]][:3])
store.set_setting("report_heads", False)
NOW[0] = datetime.datetime(2027, 3, 2, 9, 0)
n_before = len(sent)
reports.run_due()
check("부서장 메일 끄면 부서장 메일 없음", not any(m["kind"] == "report_head" for m in sent[n_before:]))

# ---- 재발송 -------------------------------------------------------------------
print("[재발송]")
admin = {"username": "admin.kim", "role": "admin"}
op = {"username": "op.lee", "role": "operator"}


def raises(fn, text):
    try:
        fn()
    except AppError as exc:
        return text in exc.message
    return False


check("사유 없으면 거부", raises(lambda: reports.resend(admin, "s", False, "hong.gd", "2026-12", ["kim.cs"], "", True, "127.0.0.1"), "사유"))
check("받는 사람 없으면 거부", raises(lambda: reports.resend(admin, "s", False, "hong.gd", "2026-12", [], "본인 재요청 #1", True, "127.0.0.1"), "받는 사람"))
check("1년보다 오래된 달 거부", raises(lambda: reports.resend(admin, "s", False, "hong.gd", "2025-01", ["kim.cs"], "본인 재요청 #1", True, "127.0.0.1"), "달"))
check("운영자는 승인 없이 IP 를 가리지 않고 못 보냄", raises(lambda: reports.resend(op, "s", False, "hong.gd", "2026-12", ["kim.cs"], "본인 재요청 #1", False, "127.0.0.1"), "IP"))
n_before = len(sent)
out = reports.resend(admin, "s", False, "hong.gd", "2026-12", ["kim.cs", "hong.gd"], "팀장 확인 요청 #7", True, "127.0.0.1")
new = sent[n_before:]
check("재발송: 2명에게 (각자 등록된 메일)", sorted(m["to"] for m in new) == ["hong.gd@example.com", "kim.cs@example.com"], new)
check("다른 사람에게 간 메일: '재발송' 제목 + 가린 IP", any("재발송" in m["subject"] and "203.***.***.9" in m["html"] for m in new if m["to"].startswith("kim")))
check("본인에게 간 메일: 본인 안내 문구", any("요청하신" in m["html"] for m in new if m["to"].startswith("hong")))
ev = store.q1("SELECT * FROM events WHERE kind='access' AND action='접속 이력 재발송' ORDER BY id DESC")
d = json.loads(ev["detail"]) if ev else {}
check("열람·다운로드 기록: 대상·받는 사람·사유·가림", ev and d["subjects"] == ["hong.gd", "hong.gd", "kim.cs"] and d["reason"] == "팀장 확인 요청 #7" and d["masked"] is True, d)

print("\n결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
