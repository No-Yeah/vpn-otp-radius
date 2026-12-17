"""대한민국 관공서 공휴일을 규칙으로 계산한다 (해마다 자동으로, 외부 연결 없이).

- 양력 공휴일: 1월 1일, 3·1절, 노동절(5/1), 어린이날, 현충일, 제헌절(7/17), 광복절, 개천절, 한글날, 기독탄신일
  (노동절·제헌절은 2026년부터 공휴일 — 인사혁신처 2026-04 보도자료)
- 음력 공휴일: 설날 연휴(음력 12월 말일·1/1·1/2), 부처님오신날(음력 4/8), 추석 연휴(음력 8/14~16)
  음력은 천문 계산으로 구한다: 삭(새달)과 중기(태양 황경 30° 마다)를 Meeus「Astronomical Algorithms」식으로 계산하고,
  한국 표준시(UTC+9) 날짜로 바꾼 뒤, 동지가 든 달을 11월로 하고 두 동지 사이가 13달이면 중기 없는 첫 달을 윤달로 한다
  (한국천문연구원·중국 표준과 같은 규칙). 그래서 한국과 중국 설날이 다른 해(예: 2027년)도 한국 날짜가 나온다.
- 대체공휴일 (「관공서의 공휴일에 관한 규정」 제3조, 2026년 기준):
  설날·추석 연휴가 일요일이나 다른 공휴일과 겹치면 연휴 다음 첫 평일,
  어린이날·국경일(3·1절·제헌절·광복절·개천절·한글날)·부처님오신날·기독탄신일·노동절이 토·일요일이나 다른 공휴일과 겹치면 다음 첫 평일.
  1월 1일·현충일은 대체공휴일이 없다.
- 계산하지 않는 것: 선거일, 임시공휴일 (발표되면 관리 웹에서 더하거나, 특일 정보 연동으로 가져온다).

계산값은 법이 바뀌거나 정부가 따로 정하면 달라질 수 있으므로 관리 웹에서 '확인 필요'로 보여 주고,
공식 자료(특일 정보 연동) 또는 관리자 확인으로 바꾼다.
"""
import datetime
import math

VERSION = "2026-12b"
J2000 = 2451545.0
KST = 9.0 / 24.0

# 설치할 때 넣는 자료 중 규칙으로 계산되지 않는 것 (2026년, 한국천문연구원 월력요항)
KNOWN_EXTRA = [("2026-06-03", "전국동시지방선거")]
CONFIRMED_YEARS = {2026: "한국천문연구원 월력요항·인사혁신처 보도자료(2026-04, 노동절·제헌절)로 확인 (2026-12)"}


# ---- 천문 계산 ------------------------------------------------------------------------
def _sin(d):
    return math.sin(math.radians(d))


def delta_t(year):
    """TT - UT (초). Espenak·Meeus 다항식."""
    if year < 2005:
        t = year - 2000
        return 63.86 + 0.3345 * t - 0.060374 * t ** 2 + 0.0017275 * t ** 3 + 0.000651814 * t ** 4 + 0.00002373599 * t ** 5
    if year < 2050:
        t = year - 2000
        return 62.92 + 0.32217 * t + 0.005589 * t ** 2
    if year <= 2150:
        return -20 + 32 * ((year - 1820) / 100.0) ** 2 - 0.5628 * (2150 - year)
    return -20 + 32 * ((year - 1820) / 100.0) ** 2


def new_moon(k):
    """k 번째 삭의 JDE (역학시). Meeus 49장."""
    T = k / 1236.85
    jde = (2451550.09766 + 29.530588861 * k + 0.00015437 * T ** 2 - 0.000000150 * T ** 3 + 0.00000000073 * T ** 4)
    E = 1 - 0.002516 * T - 0.0000074 * T ** 2
    M = 2.5534 + 29.10535670 * k - 0.0000014 * T ** 2 - 0.00000011 * T ** 3
    Mp = 201.5643 + 385.81693528 * k + 0.0107582 * T ** 2 + 0.00001238 * T ** 3 - 0.000000058 * T ** 4
    F = 160.7108 + 390.67050284 * k - 0.0016118 * T ** 2 - 0.00000227 * T ** 3 + 0.000000011 * T ** 4
    O = 124.7746 - 1.56375588 * k + 0.0020672 * T ** 2 + 0.00000215 * T ** 3
    c = (-0.40720 * _sin(Mp) + 0.17241 * E * _sin(M) + 0.01608 * _sin(2 * Mp) + 0.01039 * _sin(2 * F)
         + 0.00739 * E * _sin(Mp - M) - 0.00514 * E * _sin(Mp + M) + 0.00208 * E * E * _sin(2 * M)
         - 0.00111 * _sin(Mp - 2 * F) - 0.00057 * _sin(Mp + 2 * F) + 0.00056 * E * _sin(2 * Mp + M)
         - 0.00042 * _sin(3 * Mp) + 0.00042 * E * _sin(M + 2 * F) + 0.00038 * E * _sin(M - 2 * F)
         - 0.00024 * E * _sin(2 * Mp - M) - 0.00017 * _sin(O) - 0.00007 * _sin(Mp + 2 * M)
         + 0.00004 * _sin(2 * Mp - 2 * F) + 0.00004 * _sin(3 * M) + 0.00003 * _sin(Mp + M - 2 * F)
         + 0.00003 * _sin(2 * Mp + 2 * F) - 0.00003 * _sin(Mp + M + 2 * F) + 0.00003 * _sin(Mp - M + 2 * F)
         - 0.00002 * _sin(Mp - M - 2 * F) - 0.00002 * _sin(3 * Mp + M) + 0.00002 * _sin(4 * Mp))
    A = [(299.77 + 0.107408 * k - 0.009173 * T ** 2, 0.000325), (251.88 + 0.016321 * k, 0.000165), (251.83 + 26.651886 * k, 0.000164),
         (349.42 + 36.412478 * k, 0.000126), (84.66 + 18.206239 * k, 0.000110), (141.74 + 53.303771 * k, 0.000062),
         (207.14 + 2.453732 * k, 0.000060), (154.84 + 7.306860 * k, 0.000056), (34.52 + 27.261239 * k, 0.000047),
         (207.19 + 0.121824 * k, 0.000042), (291.34 + 1.844379 * k, 0.000040), (161.72 + 24.198154 * k, 0.000037),
         (239.56 + 25.513099 * k, 0.000035), (331.55 + 3.592518 * k, 0.000023)]
    return jde + c + sum(w * _sin(a) for a, w in A)


def sun_longitude(jde):
    """태양의 겉보기 황경(도). Meeus 25장 (정확도 약 0.01°)."""
    T = (jde - J2000) / 36525.0
    L0 = 280.46646 + 36000.76983 * T + 0.0003032 * T * T
    M = 357.52911 + 35999.05029 * T - 0.0001537 * T * T
    C = ((1.914602 - 0.004817 * T - 0.000014 * T * T) * _sin(M) + (0.019993 - 0.000101 * T) * _sin(2 * M) + 0.000289 * _sin(3 * M))
    O = 125.04 - 1934.136 * T
    return (L0 + C - 0.00569 - 0.00478 * _sin(O)) % 360.0


def solar_term(year, lon):
    """그해 태양 황경이 lon 도가 되는 JDE"""
    jde = J2000 + 365.2422 * (year - 2000) + ((lon - 280.0) % 360.0) / 360.0 * 365.2422
    for _ in range(8):
        d = (lon - sun_longitude(jde) + 180.0) % 360.0 - 180.0
        jde += d * 365.2422 / 360.0
        if abs(d) < 1e-7:
            break
    return jde


def kst_date(jde):
    """역학시 JDE → 한국 표준시 날짜"""
    approx_year = 2000 + (jde - J2000) / 365.2422
    ut = jde - delta_t(approx_year) / 86400.0
    dt = datetime.datetime(2000, 1, 1, 12) + datetime.timedelta(days=ut - J2000 + KST)
    return dt.date()


def _new_moons(d_from, d_to):
    k = math.floor((d_from.year + (d_from.timetuple().tm_yday - 30) / 365.25 - 2000) * 12.3685)
    out = []
    while True:
        d = kst_date(new_moon(k))
        if d > d_to:
            break
        if d >= d_from:
            out.append(d)
        k += 1
    return out


def lunar_months(year):
    """양력 year 의 음력 달: [(시작 날짜, 달 번호, 윤달 여부)] — 전해 11월(동지 든 달)부터 그해 10월까지"""
    ws0 = kst_date(solar_term(year - 1, 270))
    ws1 = kst_date(solar_term(year, 270))
    nms = _new_moons(ws0 - datetime.timedelta(days=40), ws1 + datetime.timedelta(days=40))
    m11a = max(d for d in nms if d <= ws0)
    m11b = max(d for d in nms if d <= ws1)
    starts = [d for d in nms if m11a <= d < m11b]
    terms = sorted(kst_date(solar_term(y, lon)) for y in (year - 1, year) for lon in range(0, 360, 30))
    leap_year = len(starts) == 13
    out, num, leap_done = [], 10, False
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else m11b
        has_term = any(s <= t < e for t in terms)
        if leap_year and not leap_done and i > 0 and not has_term:
            out.append((s, num, True))
            leap_done = True
            continue
        num = num % 12 + 1
        out.append((s, num, False))
    return out


def lunar_day(year, month, day):
    """음력 month 월 day 일(윤달 아님)의 양력 날짜 (양력 year 안)"""
    for s, num, leap in lunar_months(year):
        if num == month and not leap:
            return s + datetime.timedelta(days=day - 1)
    raise ValueError("음력 %d월을 찾지 못함 (%d년)" % (month, year))


# ---- 공휴일 -----------------------------------------------------------------------------
FIXED = [(1, 1, "1월 1일", False), (3, 1, "3·1절", True), (5, 1, "노동절", True), (5, 5, "어린이날", True), (6, 6, "현충일", False),
         (7, 17, "제헌절", True), (8, 15, "광복절", True), (10, 3, "개천절", True), (10, 9, "한글날", True), (12, 25, "기독탄신일", True)]


def holidays(year):
    """[(date, 이름)] 날짜 순. 계산할 수 없는 선거일·임시공휴일은 없음."""
    base = {}       # date → [이름]
    sub_ok = []     # (date, 이름) 토·일·공휴일 겹치면 대체
    blocks = []     # (이름, [date, date, date]) 일요일·공휴일 겹치면 대체
    for m, d, name, sub in FIXED:
        dt = datetime.date(year, m, d)
        base.setdefault(dt, []).append(name)
        if sub:
            sub_ok.append((dt, name))
    seol = lunar_day(year, 1, 1)
    chuseok = lunar_day(year, 8, 15)
    buddha = lunar_day(year, 4, 8)
    one = datetime.timedelta(days=1)
    for name, mid in (("설날", seol), ("추석", chuseok)):
        days = [mid - one, mid, mid + one]
        blocks.append((name, days))
        for dt in days:
            base.setdefault(dt, []).append(name if dt == mid else name + " 연휴")
    base.setdefault(buddha, []).append("부처님오신날")
    sub_ok.append((buddha, "부처님오신날"))
    taken = set(base)
    subs = []

    def next_free(dt):
        dt += one
        while dt.weekday() >= 5 or dt in taken:
            dt += one
        return dt
    block_of = {dt: (name, days) for name, days in blocks for dt in days}
    eligible = {}
    for dt, name in sub_ok:
        eligible.setdefault(dt, []).append(name)
    # 날짜마다: 잃은 공휴일 수만큼(대체 대상만) 대체공휴일. 같은 날 여러 규칙이 겹쳐도 그날 잃은 만큼만 준다.
    for dt in sorted(base):
        names = base[dt]
        wd = dt.weekday()
        blk = block_of.get(dt)
        if wd == 6:
            lost, elig = len(names), len(eligible.get(dt, [])) + (1 if blk else 0)
        elif wd == 5:
            lost, elig = len(eligible.get(dt, [])), len(eligible.get(dt, []))   # 토요일: 설날·추석 연휴는 대체 없음
        else:
            lost, elig = len(names) - 1, len(eligible.get(dt, [])) + (1 if blk else 0)
        n = min(lost, elig)
        if n <= 0:
            continue
        what = "·".join(eligible.get(dt, []) or [blk[0]]) if not blk else blk[0]
        after = blk[1][-1] if blk else dt
        for _ in range(n):
            s_ = next_free(after)
            taken.add(s_)
            subs.append((s_, "대체공휴일(%s)" % what))
    out = [(dt, "·".join(names)) for dt, names in base.items()] + subs
    return sorted(out)
