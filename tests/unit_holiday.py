"""공휴일 자료 단위 시험: 규칙 계산(음력·대체공휴일) 검증, 해마다 자동으로 이어짐, 앞 버전에서 올리기, 확인·다시 계산,
특일 정보(공공데이터포털) 연동(가짜 서버), 10월 알림."""
import datetime
import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import urllib.parse

ROOT = tempfile.mkdtemp(prefix="hol-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import config, holidays, holidays_kr as H, mailer, reports, store, util  # noqa: E402
from vpnotp.errors import AppError  # noqa: E402

sent = []
mailer.send = lambda kind, to, subject, body, account="", actor="", ip="", images=None, html=None: sent.append((kind, to, subject)) or {"result": "sent", "cause": "", "fix": ""}
NOW = [datetime.datetime(2026, 12, 11, 10, 0, 0)]
util.now = lambda: NOW[0]
res = []


def check(name, cond, detail=""):
    res.append(bool(cond))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


def ds(lst):
    return [(d.isoformat(), n) for d, n in lst]


print("[규칙 계산 검증]")
KNOWN = {  # 한국천문연구원 자료로 알려진 날짜 (윤달이 든 해 2017·2020·2023·2025 포함)
    "설날": {2017: "01-28", 2018: "02-16", 2019: "02-05", 2020: "01-25", 2021: "02-12", 2022: "02-01", 2023: "01-22", 2024: "02-10", 2025: "01-29", 2026: "02-17", 2027: "02-07"},
    "부처님오신날": {2017: "05-03", 2018: "05-22", 2019: "05-12", 2020: "04-30", 2021: "05-19", 2022: "05-08", 2023: "05-27", 2024: "05-15", 2025: "05-05", 2026: "05-24", 2027: "05-13"},
    "추석": {2017: "10-04", 2018: "09-24", 2019: "09-13", 2020: "10-01", 2021: "09-21", 2022: "09-10", 2023: "09-29", 2024: "09-17", 2025: "10-06", 2026: "09-25", 2027: "09-15"},
}
miss = []
for name, by_year in KNOWN.items():
    m, d = {"설날": (1, 1), "부처님오신날": (4, 8), "추석": (8, 15)}[name]
    for y, want in by_year.items():
        got = H.lunar_day(y, m, d).strftime("%m-%d")
        if got != want:
            miss.append((y, name, got, want))
check("음력 공휴일 33개 (2017~2027 설날·부처님오신날·추석) 모두 한국천문연구원 날짜와 같음", not miss, miss)
check("한국과 중국 설날이 다른 해(2027): 한국 날짜 2월 7일", H.lunar_day(2027, 1, 1) == datetime.date(2027, 2, 7))
check("삭 계산식 확인 (Meeus 예제 1977년 2월)", abs(H.new_moon(-283) - 2443192.65118) < 0.00002, H.new_moon(-283))
KASI_2027 = [("2027-01-01", "1월 1일"), ("2027-02-06", "설날 연휴"), ("2027-02-07", "설날"), ("2027-02-08", "설날 연휴"), ("2027-02-09", "대체공휴일(설날)"),
             ("2027-03-01", "3·1절"), ("2027-05-01", "노동절"), ("2027-05-03", "대체공휴일(노동절)"), ("2027-05-05", "어린이날"), ("2027-05-13", "부처님오신날"),
             ("2027-06-06", "현충일"), ("2027-07-17", "제헌절"), ("2027-07-19", "대체공휴일(제헌절)"), ("2027-08-15", "광복절"), ("2027-08-16", "대체공휴일(광복절)"),
             ("2027-09-14", "추석 연휴"), ("2027-09-15", "추석"), ("2027-09-16", "추석 연휴"), ("2027-10-03", "개천절"), ("2027-10-04", "대체공휴일(개천절)"),
             ("2027-10-09", "한글날"), ("2027-10-11", "대체공휴일(한글날)"), ("2027-12-25", "기독탄신일"), ("2027-12-27", "대체공휴일(기독탄신일)")]
check("2027년 계산 = 한국천문연구원 2027 자료 24일 (대체공휴일 8일 포함)", ds(H.holidays(2027)) == KASI_2027, ds(H.holidays(2027)))
got26 = [d for d, n in ds(H.holidays(2026))]
want26 = ["2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-01", "2026-03-02", "2026-05-01", "2026-05-05", "2026-05-24", "2026-05-25",
          "2026-06-06", "2026-07-17", "2026-08-15", "2026-08-17", "2026-09-24", "2026-09-25", "2026-09-26", "2026-10-03", "2026-10-05", "2026-10-09", "2026-12-25"]
check("2026년 계산 = 월력요항 (선거일 6/3 만 빼고), 토요일 추석 연휴는 대체 없음", got26 == want26, got26)
h25 = dict(ds(H.holidays(2025)))
h28 = dict(ds(H.holidays(2028)))
check("2028 개천절이 추석 연휴와 겹침 → 대체공휴일 하루(10/5)", h28.get("2028-10-05", "").startswith("대체공휴일") and "2028-10-06" not in h28, h28)
check("같은 날 겹침(2025-05-05 어린이날·부처님오신날) → 대체공휴일 하루(5/6)", "대체" in h25.get("2025-05-06", "") and "2025-05-07" not in h25, h25)
for y in range(2028, 2101):
    try:
        hs = H.holidays(y)
        names = " ".join(n for _, n in hs)
        assert len(hs) >= 16 and hs[0][0] == datetime.date(y, 1, 1) and all(k in names for k in ("설날", "추석", "부처님오신날")), (y, len(hs))
    except Exception as exc:  # noqa
        check("%d년 계산" % y, False, exc)
        break
else:
    check("2028~2100년 해마다 계산됨 (설날·추석·부처님오신날 모두 있음)", True)

print("[처음 설치 · 해마다 이어짐]")
store.init()
yr = {r["year"]: r["status"] for r in store.q("SELECT * FROM holiday_years")}
check("설치: 2026 관리자 확인(설치 자료), 2027 계산값", yr == {2026: "확인", 2027: "계산"}, yr)
check("2026 선거일은 '직접'(설치 자료)으로 들어감", store.q1("SELECT source FROM holidays WHERE day='2026-06-03'")["source"] == "직접")
check("2027년 첫 평일: 1/4, 2/1, 3/2, 5/4", [reports.first_workday(2027, m).isoformat() for m in (1, 2, 3, 5)] == ["2027-01-04", "2027-02-01", "2027-03-02", "2027-05-04"])
w = holidays.warnings()
check("12월인데 내년(2027)이 계산값 → 확인 필요 알림", any("2027년" in t for _, t, _, _ in w), w)
NOW[0] = datetime.datetime(2027, 12, 1, 4, 0)
added = holidays.ensure_years()
check("해가 바뀌면 다음 해를 자동 계산 (2027-12 → 2028 넣음)", added == [2028] and holidays.year_row(2028)["status"] == "계산", added)
check("2028년 1월 첫 평일 = 1/3 (1/1 토요일)", reports.first_workday(2028, 1) == datetime.date(2028, 1, 3), reports.first_workday(2028, 1))
check("'공휴일 계산'이 변경 이력에 남음", store.q1("SELECT 1 FROM events WHERE action='공휴일 계산' AND target='2028년 공휴일'"))
NOW[0] = datetime.datetime(2041, 3, 2, 10, 0)
holidays.ensure_years()
up = reports.upcoming(12)
check("멀리 2041년에도 앞으로 12개월 발송일이 이어짐", len(up) == 12 and up[-1][0].year == 2042, [a.date() for a, _ in up][-2:])

print("[확인 · 다시 계산 · 알림]")
NOW[0] = datetime.datetime(2027, 9, 20, 10, 0)
check("9월엔 내년(2028) 알림 없음", not any("2028년" in t for _, t, _, _ in holidays.warnings()))
check("9월엔 알림 메일 없음", holidays.remind() == 0)
store.x("INSERT INTO admins(username, name, email, role, status) VALUES ('admin.kim','김관리','admin.kim@example.com','admin','active')")
NOW[0] = datetime.datetime(2027, 10, 5, 10, 0)
check("10월부터 내년이 계산값이면 알림 + 관리자 메일 1번", any("2028년" in t for _, t, _, _ in holidays.warnings()) and holidays.remind() == 1 and holidays.remind() == 0,
      sent)
store.x("UPDATE holidays SET off=1 WHERE day='2028-01-01'")
store.x("INSERT INTO holidays(day, name, source, off) VALUES ('2028-03-02','창립기념일','직접',0)")
store.x("DELETE FROM holidays WHERE day='2028-10-03'")
a, r = holidays.recompute(2028, "admin.kim", "")
check("다시 계산: 지운 계산값은 되살리고, '빼기'·직접 넣은 날은 그대로", a == 1 and store.q1("SELECT off FROM holidays WHERE day='2028-01-01'")["off"] == 1
      and store.q1("SELECT 1 FROM holidays WHERE day='2028-03-02'"), (a, r))
holidays.confirm(2028, "admin.kim", "")
check("확인함 → 관리자 확인, 알림 사라짐", holidays.year_row(2028)["status"] == "확인" and not any("2028년" in t for _, t, _, _ in holidays.warnings()))

print("[특일 정보 연동 (가짜 서버)]")
OFFICIAL = {2027: [(d.replace("-", ""), {"1월 1일": "1월1일", "3·1절": "삼일절"}.get(n, n)) for d, n in KASI_2027] + [("20270603", "임시공휴일")]}
SEEN = []
MODE = ["ok"]


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        SEEN.append(q)
        if MODE[0] == "badkey":
            body = ("<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
                    "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
        elif MODE[0] == "500":
            self.send_response(500)
            self.end_headers()
            return
        else:
            y, m = int(q["solYear"][0]), int(q["solMonth"][0])
            items = "".join("<item><dateKind>01</dateKind><dateName>%s</dateName><isHoliday>Y</isHoliday><locdate>%s</locdate><seq>1</seq></item>" % (n, d)
                            for d, n in OFFICIAL.get(y, []) if int(d[4:6]) == m)
            body = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><response><header><resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>'
                    "<body><items>%s</items><numOfRows>100</numOfRows><pageNo>1</pageNo><totalCount>0</totalCount></body></response>" % items)
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
store.set_setting("holiday_api_url", "http://127.0.0.1:%d/getRestDeInfo" % srv.server_address[1])
NOW[0] = datetime.datetime(2027, 1, 10, 10, 0)
r0 = holidays.sync()
check("인증키 없으면 원인·조치와 함께 실패", not r0["ok"] and "인증키" in r0["error"] and r0["fix"], r0)
holidays.set_api_key("abc+/def==")
st = os.stat(holidays.KEY_FILE)
check("인증키는 서버 파일(600)에만, DB·기록에 없음", oct(st.st_mode & 0o777) == "0o600" and "abc+/def" not in json.dumps([dict(r) for r in store.q("SELECT * FROM events")], ensure_ascii=False)
      and "abc+/def" not in json.dumps([dict(r) for r in store.q("SELECT * FROM settings")]))
store.x("UPDATE holidays SET off=1 WHERE day='2027-12-27'")
store.x("INSERT INTO holidays(day, name, source, off) VALUES ('2027-12-31','회사 휴무일','직접',0)")
r1 = holidays.sync()
check("가져오기 성공: 2027년 25일, 2028년은 발표 전이라 안 바꿈", r1["ok"] and r1["years"]["2027"]["n"] == 25 and r1["years"]["2027"]["applied"] and not r1["years"]["2028"]["applied"], r1)
check("월마다 물어봄 + 인증키는 그대로 전달", len(SEEN) == 24 and SEEN[0]["serviceKey"] == ["abc+/def=="] and SEEN[0]["solMonth"] == ["01"], SEEN[:1])
check("2027 상태: 공식 자료", holidays.year_row(2027)["status"] == "공식")
row = store.q1("SELECT * FROM holidays WHERE day='2027-06-03'")
check("계산에 없던 임시공휴일이 공식 자료로 들어옴", row and row["source"] == "공식" and row["name"] == "임시공휴일")
check("공식 이름으로 바뀜 (3·1절 → 삼일절)", store.q1("SELECT name FROM holidays WHERE day='2027-03-01'")["name"] == "삼일절")
check("관리자가 뺀 날·직접 넣은 날은 그대로", store.q1("SELECT off FROM holidays WHERE day='2027-12-27'")["off"] == 1 and store.q1("SELECT source FROM holidays WHERE day='2027-12-31'")["source"] == "직접")
check("첫 평일이 공식 자료로 계산 (2027-06 첫 평일 6/1)", reports.first_workday(2027, 6) == datetime.date(2027, 6, 1))
ev = store.q1("SELECT detail FROM events WHERE action='공휴일 공식 자료로 맞춤' ORDER BY id DESC")
check("바뀐 점이 변경 이력에 남음 (더함 06-03 임시공휴일)", ev and "06-03 임시공휴일" in ev["detail"], ev["detail"] if ev else None)
OFFICIAL[2027] = [x for x in OFFICIAL[2027] if x[0] != "20271011"]
holidays.sync()
check("공식 자료에서 빠진 날은 지움 (10/11)", not store.q1("SELECT 1 FROM holidays WHERE day='2027-10-11'"))
MODE[0] = "badkey"
r2 = holidays.sync()
check("인증키 거부: 원인(코드)·조치", not r2["ok"] and "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in r2["cause"] and "활용 신청" in r2["fix"], r2)
check("연동 실패는 알림(문제)으로 보임", any(lv == "bad" and "연동 실패" in t for lv, t, _, _ in holidays.warnings()))
MODE[0] = "500"
r3 = holidays.sync()
check("서버 오류(HTTP 500): 원인·조치", not r3["ok"] and "500" in r3["cause"], r3)
srv.shutdown()
srv.server_close()
r4 = holidays.sync()
check("연결 안 됨: 밖으로 나갈 수 있는지·프록시 조치", not r4["ok"] and "연결하지 못했습니다" in r4["error"] and "https_proxy" in r4["fix"], r4)
check("실패해도 자료는 그대로 (2027 공식 유지)", holidays.year_row(2027)["status"] == "공식" and store.q1("SELECT 1 FROM holidays WHERE day='2027-06-03'"))

print("[앞 버전에서 올리기]")
old = tempfile.mkdtemp(prefix="hol-old-")
db = os.path.join(old, "old.db")
c = sqlite3.connect(db)
c.execute("CREATE TABLE holidays(day TEXT PRIMARY KEY, name TEXT, source TEXT, off INTEGER DEFAULT 0, changed_by TEXT, changed_at TEXT)")
c.executemany("INSERT INTO holidays(day, name, source, off) VALUES (?,?,?,?)",
              [("2026-06-03", "전국동시지방선거", "기본", 0), ("2026-10-09", "한글날", "기본", 0), ("2027-03-01", "3·1절", "기본", 1), ("2027-04-01", "창립기념일", "회사", 0)])
c.commit()
c.close()
config.DB_PATH = db
store._local.c = None
NOW[0] = datetime.datetime(2026, 12, 20, 10, 0)
store.init()
src = {r["day"]: r["source"] for r in store.q("SELECT day, source FROM holidays WHERE day IN ('2026-06-03','2026-10-09','2027-03-01','2027-04-01')")}
check("앞 버전 구분 바꿈: 기본→계산, 선거일·회사→직접", src == {"2026-06-03": "직접", "2026-10-09": "계산", "2027-03-01": "계산", "2027-04-01": "직접"}, src)
check("앞 버전에서 뺀 날(3·1절)은 그대로 빠짐", store.q1("SELECT off FROM holidays WHERE day='2027-03-01'")["off"] == 1)
yr = {r["year"]: r["status"] for r in store.q("SELECT * FROM holiday_years")}
check("앞 버전 해 상태: 2026 확인, 2027 계산", yr == {2026: "확인", 2027: "계산"}, yr)

print("\n결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
