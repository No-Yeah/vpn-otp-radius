"""발송 전 공휴일 자동 맞춤 시험: 매월 말일 + 보내기 직전 (+ 매일). 늦게 정해진 임시공휴일이면 그날은 안 보냄,
실패해도 메일은 보내고 1시간 뒤 다시, 발송을 꺼 두어도 말일 맞춤은 돔."""
import datetime
import http.server
import json
import os
import sys
import tempfile
import threading
import urllib.parse

ROOT = tempfile.mkdtemp(prefix="presync-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import holidays, holidays_kr as H, mailer, reports, services, store, util  # noqa: E402

mailer.send = lambda *a, **k: {"result": "sent", "cause": "", "fix": ""}
NOW = [datetime.datetime(2027, 1, 30, 23, 0)]
util.now = lambda: NOW[0]
res = []


def check(name, cond, detail=""):
    res.append(bool(cond))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


def at(*a):
    NOW[0] = datetime.datetime(*a)
    return services.monthly_reports()


def presync_events():
    return [dict(r) for r in store.q("SELECT * FROM events WHERE action='발송 전 공휴일 동기화' ORDER BY id")]


EXTRA = {}
SEEN = []
MODE = ["ok"]


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        SEEN.append(q)
        if MODE[0] == "500":
            self.send_response(500)
            self.end_headers()
            return
        y, m = int(q["solYear"][0]), int(q["solMonth"][0])
        days = [(d.strftime("%Y%m%d"), n) for d, n in H.holidays(y)] if y == 2027 else []
        days += [(d, n) for d, n in EXTRA.items() if d[:4] == str(y)]
        items = "".join("<item><dateName>%s</dateName><isHoliday>Y</isHoliday><locdate>%s</locdate></item>" % (n, d) for d, n in days if int(d[4:6]) == m)
        data = ("<response><header><resultCode>00</resultCode></header><body><items>%s</items></body></response>" % items).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
store.init()
store.set_setting("holiday_api_url", "http://127.0.0.1:%d/getRestDeInfo" % srv.server_address[1])

print("[인증키 없이: 규칙 계산으로 맞춤]")
check("말일 전날엔 안 함", at(2027, 1, 30, 23, 0) is None and not presync_events())
at(2027, 1, 31, 0, 5)
ev = presync_events()
check("말일(1/31)에 2월 발송일 맞춤 한 번 (발송을 꺼 두어도)", len(ev) == 1 and "2027-02 발송일" == ev[0]["target"] and "규칙 계산" in ev[0]["detail"], ev)
at(2027, 1, 31, 12, 0)
check("같은 달은 한 번만", len(presync_events()) == 1)
store.x("DELETE FROM holidays WHERE day='2027-03-01'")
at(2027, 2, 28, 0, 1)
check("2월 말일: 지워진 계산값(3·1절)을 다시 채움", store.q1("SELECT 1 FROM holidays WHERE day='2027-03-01'") and
      store.q1("SELECT 1 FROM events WHERE action='공휴일 다시 계산' AND actor=?", (holidays.PRESYNC_ACTOR,)))
st = reports.state()
check("설정 화면 값: 다음 말일 맞춤 2027-02-28, 마지막 결과 있음", st["presync_next"] == datetime.date(2027, 2, 28) and st["presync_last"]["ok"], st)

print("[인증키 있음: 공식 자료로 맞춤 + 보내기 직전 한 번 더]")
holidays.set_api_key("TestKey123")
store.set_setting("report_on", True)
store.set_setting("report_since", "2027-02-27 00:00:00")   # 2월 발송일 뒤에 켬 → 3월부터
store.set_meta("holiday_presync:2027-03:월말", "")
n0 = len(SEEN)
at(2027, 2, 28, 6, 0)
check("말일 맞춤: 특일 정보를 올해·내년 달마다 물어봄 (24번)", len(SEEN) - n0 == 24, len(SEEN) - n0)
check("2027년 상태: 공식 자료", holidays.year_row(2027)["status"] == "공식")
check("3월 발송일 = 3/2 (3/1 공휴일)", reports.slot(2027, 3).date() == datetime.date(2027, 3, 2))
EXTRA["20270302"] = "임시공휴일"
n0 = len(SEEN)
r = at(2027, 3, 2, 9, 0)
check("보내기 직전에 한 번 더 맞춤", len(SEEN) - n0 == 24)
check("늦게 정해진 임시공휴일(3/2) → 그날은 안 보냄", r is None and not reports.run_info("2027-02"), r)
moved = store.q1("SELECT * FROM events WHERE action='월간 접속 이력 발송일 바뀜'")
check("발송일 바뀜이 기록에 남음 (3/2 → 3/3)", moved and "2027-03-03" in moved["detail"], dict(moved) if moved else None)
n0 = len(SEEN)
r = at(2027, 3, 2, 9, 5)
check("같은 날은 다시 묻지 않고 기다림", r is None and len(SEEN) == n0)
r = at(2027, 3, 3, 9, 0)
check("다음 평일(3/3) 09시: 맞춘 뒤 보냄", r is not None and reports.run_info("2027-02"), r)
store.set_meta("report_run:2027-04", "")
check("놓친 날을 채울 때도 새벽엔 안 보냄 (5/4 06시)", at(2027, 5, 4, 6, 0) is None and not reports.run_info("2027-04"))

print("[실패해도 계속]")
MODE[0] = "500"
at(2027, 3, 31, 0, 5)
last = holidays.last_presync()
check("말일 맞춤 실패: 원인 기록, 경고에 보임", not last["ok"] and "500" in last["cause"] and any("연동 실패" in t for _, t, _, _ in holidays.warnings()), last)
n0 = len(SEEN)
at(2027, 3, 31, 0, 40)
check("1시간 안에는 다시 안 함", len(SEEN) == n0)
MODE[0] = "ok"
at(2027, 3, 31, 1, 10)
check("1시간 뒤 다시 해서 성공", holidays.last_presync()["ok"] and holidays.last_presync()["stage"] == "월말")
MODE[0] = "500"
r = at(2027, 4, 1, 9, 0)
check("보내기 직전 맞춤이 실패해도 메일은 가지고 있던 공휴일로 보냄", r is not None and reports.run_info("2027-03"), r)
MODE[0] = "ok"

print("[해가 바뀔 때]")
at(2027, 12, 31, 0, 5)
check("12월 말일: 내년(2028) 1월 발송일 맞춤", holidays.last_presync()["target"] == "2028-01" and holidays.year_row(2028) is not None)
check("2028년 1월 발송일 1/3 (1/1 토요일)", reports.slot(2028, 1).date() == datetime.date(2028, 1, 3))
srv.shutdown()
srv.server_close()
print("\n결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
