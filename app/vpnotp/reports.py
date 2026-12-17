"""월간 VPN 접속 이력 메일.

- 보내는 날: 매월 주말·공휴일·회사 휴무일이 아닌 첫 평일, 설정한 시각(기본 09시) 이후 18시 전.
  서버가 꺼져 있었으면 그달 안에 켜졌을 때 보낸다. 켠 날이 그달 발송 시각보다 뒤면 다음 달부터.
- 받는 사람: 계정 관리에 등록된 계정 중 VPN 접속 시도가 한 번이라도 있었던 사람 (발송 제외 빼고), 각자 등록된 메일로.
- 내용: 지난달 접속 이력 표 + 최근 1년 월별 표(년·월 구분, 1년이 안 되면 기록이 있는 달부터).
- 부서장: 맡은 부서(아래 부서 포함) 사람들의 지난달 요약 + 최근 1년 부서 합계.
- 재발송: 한 사람의 기록을 여러 사람에게 (사유 필수, 기록 > 열람·다운로드에 남김, IP 는 기본으로 가림).
"""
import datetime
import json
import threading

from . import adminsvc, mailer, org, services, store, util
from .errors import AppError
from .util import e

WEEK = "월화수목금토일"
DETAIL_MAX = 400
SEND_END_HOUR = 18
_lock = threading.Lock()


# ---- 날짜 ------------------------------------------------------------------------
def ym(d):
    return "%04d-%02d" % (d.year, d.month)


def add_months(v, n):
    y, m = int(v[:4]), int(v[5:7])
    k = y * 12 + (m - 1) + n
    return "%04d-%02d" % (k // 12, k % 12 + 1)


def ym_label(v):
    return "%d년 %d월" % (int(v[:4]), int(v[5:7]))


def month_range(v):
    return v + "-01 00:00:00", add_months(v, 1) + "-01 00:00:00"


def holiday_set():
    return {r["day"] for r in store.q("SELECT day FROM holidays WHERE COALESCE(off,0)=0")}


def is_workday(d, hol):
    return d.weekday() < 5 and d.isoformat() not in hol


def first_workday(year, month, hol=None):
    hol = hol if hol is not None else holiday_set()
    d = datetime.date(year, month, 1)
    while not is_workday(d, hol):
        d += datetime.timedelta(days=1)
    return d


def slot(year, month, s=None, hol=None):
    """그달 발송 시각 (첫 평일의 설정 시각)"""
    s = s or store.settings_all()
    d = first_workday(year, month, hol)
    return datetime.datetime(d.year, d.month, d.day, int(s.get("report_hour") or 9))


def day_label(d):
    return "%s (%s)" % (d.strftime("%Y-%m-%d"), WEEK[d.weekday()])


def upcoming(n=12, now=None, s=None):
    """앞으로의 발송일 [(발송 시각, 보낼 달)]"""
    now = now or util.now()
    hol = holiday_set()
    out = []
    v = ym(now)
    for i in range(n + 1):
        m = add_months(v, i)
        at = slot(int(m[:4]), int(m[5:7]), s, hol)
        if i == 0 and at < now:
            continue
        out.append((at, add_months(m, -1)))
    return out[:n]


# ---- 대상 ----------------------------------------------------------------------
def recipients():
    """매월 받을 사람: VPN 접속 시도가 한 번이라도 있고 발송 제외가 아닌 계정"""
    return store.q("SELECT * FROM accounts WHERE first_vpn_at IS NOT NULL AND COALESCE(report_exclude,0)=0 ORDER BY username")


def never_tried():
    return store.q("SELECT username FROM accounts WHERE first_vpn_at IS NULL AND COALESCE(report_exclude,0)=0")


def excluded():
    return store.q("SELECT * FROM accounts WHERE COALESCE(report_exclude,0)=1 ORDER BY username")


def head_accounts():
    return store.q("SELECT a.* FROM accounts a WHERE COALESCE(a.report_exclude,0)=0 AND a.username IN (SELECT head FROM depts WHERE head IS NOT NULL) "
                   "ORDER BY a.username")


# ---- 기록 모으기 ---------------------------------------------------------------------
def nas_names():
    from . import config, radclients
    try:
        return {c["ipaddr"]: c["name"] for c in radclients.load(config.RAD_JSON)["clients"]}
    except (OSError, ValueError, KeyError):
        return {}


def _sess_seconds(r, now, end=None):
    if r["stopped"]:
        if r["duration"] is not None:
            return int(r["duration"])
        a, b = util.parse_ts(r["started"]), util.parse_ts(r["stopped"])
        return int((b - a).total_seconds()) if a and b else 0
    a = util.parse_ts(r["started"])
    stop = min(now, util.parse_ts(end)) if end else now
    return max(0, int((stop - a).total_seconds())) if a else 0


def fmt_dur(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    h, m = sec // 3600, (sec % 3600) // 60
    if h:
        return "%d시간 %d분" % (h, m)
    return "%d분" % (m if sec >= 60 else (1 if sec else 0))


def month_detail(username, v):
    """지난달 표: [{'ts','ok','why','ip','nas','end','sec','open'}]"""
    start, end = month_range(v)
    now = util.now()
    evs = store.q("SELECT ts, result, ip, detail FROM events WHERE kind='auth' AND actor=? AND ts>=? AND ts<? "
                  "AND json_extract(detail,'$.src')='vpn' ORDER BY ts", (username, start, end))
    early = util.ts(util.parse_ts(start) - datetime.timedelta(minutes=10))
    sess = store.q("SELECT * FROM vpn_sessions WHERE username=? AND started>=? AND started<? ORDER BY started", (username, early, end))
    used = set()
    rows = []
    for r in evs:
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            d = {}
        ok = r["result"] == "ok"
        row = {"ts": r["ts"], "ok": ok, "why": "" if ok else services.fail_reason(d), "ip": r["ip"] or d.get("calling") or "",
               "nas": d.get("nas") or "", "end": None, "sec": None, "open": False}
        if ok:
            t = util.parse_ts(r["ts"])
            for s_ in sess:
                if s_["id"] in used:
                    continue
                st = util.parse_ts(s_["started"])
                if st and -120 <= (st - t).total_seconds() <= 600:
                    used.add(s_["id"])
                    row["end"] = s_["stopped"]
                    row["sec"] = _sess_seconds(s_, now, end)
                    row["open"] = not s_["stopped"]
                    row["nas"] = row["nas"] or s_["nas_ip"]
                    break
        rows.append(row)
    for s_ in sess:
        if s_["id"] in used or s_["started"] < start:
            continue
        rows.append({"ts": s_["started"], "ok": True, "why": "", "ip": s_["client_ip"] or "", "nas": s_["nas_ip"] or "",
                     "end": s_["stopped"], "sec": _sess_seconds(s_, now, end), "open": not s_["stopped"], "acct_only": True})
    rows.sort(key=lambda x: x["ts"])
    return rows


def month_stats(usernames, first, last):
    """{(계정, 'YYYY-MM'): {'ok','fail','days','sec','last'}}  first~last 달 (둘 다 포함)"""
    out = {}
    if not usernames:
        return out
    start, _ = month_range(first)
    _, end = month_range(last)
    now = util.now()
    users = list(usernames)
    for i in range(0, len(users), 500):
        part = users[i:i + 500]
        ph = ",".join("?" * len(part))
        for r in store.q("SELECT actor, substr(ts,1,7) m, substr(ts,1,10) d, result, COUNT(*) n, MAX(ts) last FROM events "
                         "WHERE kind='auth' AND ts>=? AND ts<? AND json_extract(detail,'$.src')='vpn' AND actor IN (%s) "
                         "GROUP BY actor, m, d, result" % ph, (start, end) + tuple(part)):
            x = out.setdefault((r["actor"], r["m"]), {"ok": 0, "fail": 0, "days": set(), "sec": 0, "last": ""})
            if r["result"] == "ok":
                x["ok"] += r["n"]
                x["days"].add(r["d"])
                x["last"] = max(x["last"], r["last"])
            else:
                x["fail"] += r["n"]
        for r in store.q("SELECT * FROM vpn_sessions WHERE started>=? AND started<? AND username IN (%s)" % ph, (start, end) + tuple(part)):
            x = out.setdefault((r["username"], r["started"][:7]), {"ok": 0, "fail": 0, "days": set(), "sec": 0, "last": ""})
            x["sec"] += _sess_seconds(r, now, month_range(r["started"][:7])[1])
            x["days"].add(r["started"][:10])
            x["last"] = max(x["last"], r["started"])
    return out


def year_rows(username, last):
    """최근 1년 월별 [(년, 월, 성공, 실패, 접속한 날, 초)] — 1년이 안 되면 기록이 있는 달부터"""
    first = add_months(last, -11)
    st = month_stats([username], first, last)
    months = [add_months(first, i) for i in range(12)]
    has = [m for m in months if (username, m) in st]
    if has:
        months = months[months.index(has[0]):]
    else:
        months = [last]
    out = []
    for m in months:
        x = st.get((username, m)) or {"ok": 0, "fail": 0, "days": set(), "sec": 0}
        out.append((int(m[:4]), int(m[5:7]), x["ok"], x["fail"], len(x["days"]), x["sec"]))
    return out


# ---- 메일 모양 --------------------------------------------------------------------
TH = 'style="background:#eaf3fb;border:1px solid #d3e0ee;padding:6px 8px;text-align:left;font-weight:600;white-space:nowrap"'
TD = 'style="border:1px solid #e6edf5;padding:6px 8px;vertical-align:top"'
TDN = 'style="border:1px solid #e6edf5;padding:6px 8px;text-align:right;white-space:nowrap"'
BAD = 'style="border:1px solid #e6edf5;padding:6px 8px;color:#d43c3c;white-space:nowrap"'
TABLE = 'style="border-collapse:collapse;width:100%;font-size:13px;margin:4px 0 14px"'


def _wrap(body):
    return ('<!doctype html><html lang="ko"><body style="margin:0;padding:16px;background:#ffffff">'
            '<div style="font-family:\'Malgun Gothic\',\'Apple SD Gothic Neo\',sans-serif;color:#1d2939;font-size:14px;line-height:1.6;max-width:880px">'
            '%s</div></body></html>') % body


def _h(t):
    return '<h3 style="font-size:15px;margin:20px 0 4px">%s</h3>' % e(t)


def _table(head, rows, nums=()):
    th = "".join("<th %s>%s</th>" % (TH, e(c)) for c in head)
    trs = []
    for r in rows:
        if isinstance(r, str):
            trs.append(r)
            continue
        trs.append("<tr>%s</tr>" % "".join("<td %s>%s</td>" % (TDN if i in nums else TD, c) for i, c in enumerate(r)))
    if not rows:
        trs.append('<tr><td %s colspan="%d">기록 없음</td></tr>' % (TD, len(head)))
    return "<table %s><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (TABLE, th, "".join(trs))


def _text_table(head, rows):
    w = [max(len(str(c)) for c in col) for col in zip(head, *rows)] if rows else [len(c) for c in head]
    line = lambda r: "  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)).rstrip()
    return "\n".join([line(head), "-" * (sum(w) + 2 * (len(w) - 1))] + [line(r) for r in rows] + ([] if rows else ["(기록 없음)"]))


def _ipv(ip, mask):
    return util.mask_ip(ip) if mask else (ip or "")


def detail_tables(rows, mask_ip, names):
    shown = rows[:DETAIL_MAX]
    hrows, trows = [], []
    for r in shown:
        t = util.parse_ts(r["ts"])
        day = "%s (%s)" % (r["ts"][5:10], WEEK[t.weekday()]) if t else r["ts"][:10]
        res = "로그인 성공" if r["ok"] and not r.get("acct_only") else ("접속 (장비 기록)" if r["ok"] else "로그인 실패")
        why = r["why"]
        endt = "접속 중" if r["open"] else (r["end"][5:16] if r["end"] else "-")
        dur = fmt_dur(r["sec"]) if r["sec"] is not None else "-"
        nas = names.get(r["nas"], r["nas"]) or "-"
        ip = _ipv(r["ip"], mask_ip) or "-"
        hrows.append([e(day), e(r["ts"][11:16]), ('<span style="color:#d43c3c">%s</span>%s' % (e(res), '<br><span style="color:#667085;font-size:12px">%s</span>' % e(why) if why else ""))
                      if not r["ok"] else e(res), e(ip), e(nas), e(endt), e(dur)])
        trows.append([day, r["ts"][11:16], res + (" (%s)" % why if why else ""), ip, nas, endt, dur])
    more = len(rows) - len(shown)
    return hrows, trows, more


def year_tables(yrows):
    hrows, trows = [], []
    years = {}
    for y, m, ok, fail, days, sec in yrows:
        years[y] = years.get(y, 0) + 1
    seen = set()
    for y, m, ok, fail, days, sec in yrows:
        ycell = ""
        if y not in seen:
            seen.add(y)
            ycell = '<td %s rowspan="%d"><b>%d년</b></td>' % (TD, years[y], y)
        hrows.append("<tr>%s<td %s>%d월</td><td %s>%d</td><td %s>%s</td><td %s>%d일</td><td %s>%s</td></tr>" % (
            ycell, TD, m, TDN, ok, TDN if not fail else BAD, fail, TDN, days, TDN, e(fmt_dur(sec))))
        trows.append(["%d년" % y, "%d월" % m, ok, fail, "%d일" % days, fmt_dur(sec)])
    tot = [sum(r[2] for r in yrows), sum(r[3] for r in yrows), sum(r[4] for r in yrows), sum(r[5] for r in yrows)]
    hrows.append('<tr style="background:#f4f9fe;font-weight:600"><td %s colspan="2">합계 (%d개월)</td><td %s>%d</td><td %s>%d</td><td %s>%d일</td><td %s>%s</td></tr>' % (
        TD, len(yrows), TDN, tot[0], TDN, tot[1], TDN, tot[2], TDN, e(fmt_dur(tot[3]))))
    trows.append(["합계", "%d개월" % len(yrows), tot[0], tot[1], "%d일" % tot[2], fmt_dur(tot[3])])
    return hrows, trows


DETAIL_HEAD = ["날짜", "시각", "결과", "접속 IP", "VPN 장비", "종료", "접속 시간"]
YEAR_HEAD = ["년", "월", "로그인 성공", "로그인 실패", "접속한 날", "총 접속 시간"]
FOOT = ("본인이 접속하지 않은 기록이 있으면 바로 관리부서에 알려 주세요. 접속 시간은 VPN 장비가 보내는 접속·종료 기록으로 세며, "
        "접속을 시작한 달에 넣습니다. 이 메일은 매월 첫 평일에 자동으로 보냅니다.")


def render_user(a, v, mask_ip=False, intro=None, for_other=False):
    """(제목, 글 본문, HTML 본문)"""
    names = nas_names()
    rows = month_detail(a["username"], v)
    yrows = year_rows(a["username"], v)
    hrows, trows, more = detail_tables(rows, mask_ip, names)
    yh, yt = year_tables(yrows)
    n_ok = sum(1 for r in rows if r["ok"] and not r.get("acct_only"))
    n_fail = sum(1 for r in rows if not r["ok"])
    who = "%s(%s)" % (a["name"], a["username"])
    if for_other:
        subject = "[VPN OTP] %s 님의 %s VPN 접속 이력 (재발송)" % (who, ym_label(v))
    else:
        subject = "[VPN OTP] %s VPN 접속 이력" % ym_label(v)
    intro = intro or "%s 님, %s VPN 접속 이력입니다." % (a["name"], ym_label(v))
    first = (a["first_vpn_at"] or "")[:10] if "first_vpn_at" in a.keys() else ""
    summary = "계정 %s · 로그인 성공 %d건 · 실패 %d건%s" % (a["username"], n_ok, n_fail, " · IP 가운데 가림" if mask_ip else "")
    cur = v == ym(util.now())
    t1 = "1. %s 접속 이력%s" % (ym_label(v), " (오늘까지)" if cur else "")
    t2 = "2. 최근 1년 월별 이력" + ("" if len(yrows) >= 12 else " (%d개월, 기록이 있는 달부터)" % len(yrows))
    more_txt = "그 밖에 %d건은 줄였습니다. 전체가 필요하면 관리부서에 요청하세요." % more if more else ""
    html_body = ("<p>%s</p><p style=\"color:#667085\">%s</p>%s%s%s%s%s"
                 "<p style=\"color:#667085;font-size:12px;margin-top:18px\">%s%s</p>") % (
        e(intro), e(summary), _h(t1), _table(DETAIL_HEAD, hrows, nums=(6,)),
        '<p style="color:#667085;font-size:12px">%s</p>' % e(more_txt) if more_txt else "",
        _h(t2), _table(YEAR_HEAD, yh, nums=(2, 3, 4, 5)), e(FOOT), " 처음 VPN 접속 시도: %s." % e(first) if first else "")
    text = "%s\n%s\n\n%s\n%s\n%s\n\n%s\n%s\n\n%s\n" % (intro, summary, t1, _text_table(DETAIL_HEAD, trows), more_txt, t2,
                                                   _text_table(YEAR_HEAD, yt), FOOT)
    return subject, text, _wrap(html_body)


def head_data(head, v):
    """부서장이 볼 수 있는 사람들의 그달 요약 [(부서 경로, 계정 행, 통계)], 부서 id 집합"""
    ids, kids = org.tree()
    scope = org.head_scope(head)
    members = org.members_of(scope)
    st = month_stats([m["username"] for m in members], v, v)
    rows = []
    for m in members:
        x = st.get((m["username"], v)) or {"ok": 0, "fail": 0, "days": set(), "sec": 0, "last": ""}
        rows.append((org.path(m["dept_id"], ids), m, x))
    rows.sort(key=lambda r: (r[0], r[1]["username"]))
    return rows, scope


def head_year(members, last):
    first = add_months(last, -11)
    st = month_stats([m["username"] for m in members], first, last)
    months = [add_months(first, i) for i in range(12)]
    has = [mm for mm in months if any(k[1] == mm for k in st)]
    months = months[months.index(has[0]):] if has else [last]
    out = []
    for mm in months:
        xs = [x for (u, m2), x in st.items() if m2 == mm]
        out.append((int(mm[:4]), int(mm[5:7]), sum(x["ok"] for x in xs), sum(x["fail"] for x in xs),
                    sum(1 for x in xs if x["ok"] or x["sec"]), sum(x["sec"] for x in xs)))
    return out


def render_head(h, v):
    ids = org.tree()[0]
    rows, scope = head_data(h["username"], v)
    depts = ", ".join(sorted(ids[d]["name"] for d in org.head_depts(h["username"]) if d in ids))
    head = ["부서", "계정", "이름", "로그인 성공", "로그인 실패", "접속한 날", "총 접속 시간", "마지막 접속"]
    hrows, trows = [], []
    for p, m, x in rows:
        last = x["last"][5:16] if x["last"] else "-"
        hrows.append([e(p), e(m["username"]), e(m["name"]), str(x["ok"]), ('<span style="color:#d43c3c">%d</span>' % x["fail"]) if x["fail"] else "0",
                      "%d일" % len(x["days"]), e(fmt_dur(x["sec"])), e(last)])
        trows.append([p, m["username"], m["name"], x["ok"], x["fail"], "%d일" % len(x["days"]), fmt_dur(x["sec"]), last])
    yrows = head_year([r[1] for r in rows], v)
    yh, yt = [], []
    years = {}
    for y, *_ in yrows:
        years[y] = years.get(y, 0) + 1
    seen = set()
    for y, mo, ok, fail, people, sec in yrows:
        ycell = ""
        if y not in seen:
            seen.add(y)
            ycell = '<td %s rowspan="%d"><b>%d년</b></td>' % (TD, years[y], y)
        yh.append("<tr>%s<td %s>%d월</td><td %s>%d명</td><td %s>%d</td><td %s>%d</td><td %s>%s</td></tr>" % (
            ycell, TD, mo, TDN, people, TDN, ok, TDN if not fail else BAD, fail, TDN, e(fmt_dur(sec))))
        yt.append(["%d년" % y, "%d월" % mo, "%d명" % people, ok, fail, fmt_dur(sec)])
    yhead = ["년", "월", "접속한 사람", "로그인 성공", "로그인 실패", "총 접속 시간"]
    portal = adminsvc.base_url()
    link = (portal + "/dept") if portal else ""
    subject = "[VPN OTP] %s 부서 VPN 접속 이력 (%s)" % (ym_label(v), depts or "부서")
    intro = "%s 님, 부서장으로 지정된 부서(%s, 아래 부서 포함)의 %s VPN 접속 이력입니다. 사람 %d명." % (h["name"], depts, ym_label(v), len(rows))
    tail = ("사람별 날짜·시각 이력은 사내망에서 부서장 화면%s 에 VPN 계정(비밀번호 + OTP)으로 로그인해 볼 수 있습니다. "
            "부서·부서장은 관리부서가 조직도에서 정합니다.") % ((" " + link) if link else "")
    html_body = ("<p>%s</p>%s%s%s%s<p style=\"color:#667085;font-size:12px;margin-top:18px\">%s</p>") % (
        e(intro), _h("1. %s 사람별 요약" % ym_label(v)), _table(head, hrows, nums=(3, 4, 5, 6)),
        _h("2. 최근 1년 부서 합계 (지금 부서 사람 기준)"), _table(yhead, yh, nums=(2, 3, 4, 5)), e(tail))
    text = "%s\n\n1. %s 사람별 요약\n%s\n\n2. 최근 1년 부서 합계\n%s\n\n%s\n" % (intro, ym_label(v), _text_table(head, trows), _text_table(yhead, yt), tail)
    return subject, text, _wrap(html_body)


# ---- 보내기 -------------------------------------------------------------------------
def run_info(v):
    raw = store.get_meta("report_run:" + v)
    return json.loads(raw) if raw else None


def _record(v, kind, username, res):
    store.x("INSERT INTO report_sent(month, kind, username, sent_at, result, cause) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(month, kind, username) DO UPDATE SET sent_at=excluded.sent_at, result=excluded.result, cause=excluded.cause",
            (v, kind, username, util.ts(), res["result"], res.get("cause", "")))


def send_month(v, actor, ip="", only_failed=False):
    """v 달의 이력을 보낸다. 이미 성공한 사람은 건너뛴다. 결과 요약 dict"""
    with _lock:
        s = store.settings_all()
        cnt = {"user": {"sent": 0, "failed": 0, "blocked": 0, "skipped": 0}, "head": {"sent": 0, "failed": 0, "blocked": 0, "skipped": 0}}
        jobs = [("user", a) for a in recipients()]
        if s.get("report_heads"):
            jobs += [("head", h) for h in head_accounts()]
        for kind, a in jobs:
            prev = store.q1("SELECT result FROM report_sent WHERE month=? AND kind=? AND username=?", (v, kind, a["username"]))
            if (prev and prev["result"] == "sent") or (only_failed and not prev):
                cnt[kind]["skipped"] += 1
                continue
            try:
                subject, text, html_ = render_user(a, v) if kind == "user" else render_head(a, v)
            except Exception as exc:  # 한 사람 때문에 전체가 멈추지 않게
                res = {"result": "failed", "cause": "메일 내용을 만들지 못함: %s" % exc}
            else:
                res = mailer.send("report" if kind == "user" else "report_head", a["email"], subject, text, account=a["username"],
                                  actor=actor, ip=ip, html=html_)
            _record(v, kind, a["username"], res)
            cnt[kind][res["result"]] += 1
        old = run_info(v) or {}
        info = {"ts": util.ts(), "by": actor, "first_ts": old.get("first_ts") or util.ts(), "user": cnt["user"], "head": cnt["head"],
                "totals": {k: dict((r["result"], r["n"]) for r in store.q(
                    "SELECT result, COUNT(*) n FROM report_sent WHERE month=? AND kind=? GROUP BY result", (v, k))) for k in ("user", "head")}}
        store.set_meta("report_run:" + v, json.dumps(info, ensure_ascii=False))
        store.log("change", "월간 접속 이력 발송", actor=actor, ip=ip, target="%s분" % ym_label(v),
                  result="ok" if not (cnt["user"]["failed"] + cnt["head"]["failed"]) else "fail",
                  detail={"category": "시스템", "diff": "사용자 보냄 %d · 실패 %d · 차단 %d · 건너뜀 %d / 부서장 보냄 %d · 실패 %d%s" % (
                      cnt["user"]["sent"], cnt["user"]["failed"], cnt["user"]["blocked"], cnt["user"]["skipped"], cnt["head"]["sent"],
                      cnt["head"]["failed"], " (실패한 사람만 다시)" if only_failed else "")})
        return info


def month_end_presync(now=None):
    """전달 말일(다음 달 1일 0시 하루 전부터): 다음 달 발송일을 정하기 전에 공휴일을 맞춘다. 발송을 꺼 두어도 돈다."""
    from . import holidays
    now = now or util.now()
    nxt = add_months(ym(now), 1)
    first = datetime.date(int(nxt[:4]), int(nxt[5:7]), 1)
    if now.date() < first - datetime.timedelta(days=1):
        return None
    return holidays.presync_once(nxt, "월말", now)


def tick(now=None):
    """정기 작업(20초마다): 말일 공휴일 동기화 → 발송할 때가 됐으면 보내기"""
    now = now or util.now()
    month_end_presync(now)
    return run_due(now)


def run_due(now=None):
    """정기 작업: 이번 달 발송 시각이 지났고 아직 안 보냈으면 지난달 이력을 보낸다.
    보내기 바로 전에 공휴일을 한 번 더 맞추고 발송일을 다시 계산한다 (늦게 정해진 임시공휴일이면 그날은 보내지 않음)."""
    from . import holidays
    s = store.settings_all()
    if not s.get("report_on"):
        return None
    now = now or util.now()
    v = add_months(ym(now), -1)
    if run_info(v):
        return None
    at = slot(now.year, now.month, s)
    if now < at or not (at.hour <= now.hour < SEND_END_HOUR):   # 놓친 날을 채울 때도 업무 시간(보내는 시각~18시)에만
        return None
    since = s.get("report_since") or ""
    if since and since > util.ts(at):
        return None
    if holidays.presync_once(ym(now), "발송 직전", now, key_extra=":" + now.strftime("%Y-%m-%d")):
        at2 = slot(now.year, now.month, s)
        if now < at2:
            store.log("change", "월간 접속 이력 발송일 바뀜", actor=holidays.PRESYNC_ACTOR, target="%s분" % ym_label(v),
                      detail={"category": "시스템", "diff": "공휴일을 새로 맞춘 결과 %s %02d:00 → %s %02d:00" % (
                          day_label(at.date()), at.hour, day_label(at2.date()), at2.hour)})
            return None
    return send_month(v, "자동 (월간 접속 이력)")


def state(now=None):
    """설정 화면용: 이번 달·다음 발송"""
    s = store.settings_all()
    now = now or util.now()
    v = add_months(ym(now), -1)
    at = slot(now.year, now.month, s)
    info = run_info(v)
    since = s.get("report_since") or ""
    if info:
        st = "sent"
    elif not s.get("report_on"):
        st = "off"
    elif since and since > util.ts(at):
        st = "late"     # 이번 달 발송 시각 뒤에 켬 → 다음 달부터
    elif now < at:
        st = "wait"
    else:
        st = "due"      # 곧 보냄 (정기 작업이 20초마다 확인, 18시 넘으면 다음 날 업무 시간)
    nxt = upcoming(2, now, s)
    if st in ("sent", "late") or (nxt and nxt[0][0] <= now):
        nxt = [x for x in nxt if x[0] > at]
    # 다음 공휴일 동기화: 이번 달 말일 (다음 달 발송일을 정하기 전)
    nm = add_months(ym(now), 1)
    last_day = datetime.date(int(nm[:4]), int(nm[5:7]), 1) - datetime.timedelta(days=1)
    from . import holidays
    return {"covers": v, "at": at, "info": info, "state": st, "next": nxt[0] if nxt else None,
            "presync_last": holidays.last_presync(), "presync_next": last_day}


# ---- 재발송 -------------------------------------------------------------------------
def months_for_resend(now=None):
    now = now or util.now()
    cur = ym(now)
    return [add_months(cur, -i) for i in range(0, 13)]


def resend(admin, sid, ctx_unmasked, subject_user, v, to_users, reason, mask_ip, ip):
    a = store.q1("SELECT * FROM accounts WHERE username=?", ((subject_user or "").strip(),))
    if not a:
        raise AppError("기록을 보낼 계정을 고르세요", "고른 계정이 없습니다 (값: %s)" % (subject_user or "비어 있음"), "표에서 '기록 대상'을 하나 고르세요")
    if v not in months_for_resend():
        raise AppError("보낼 달이 맞지 않습니다", "값: %s" % (v or "비어 있음"), "최근 1년 안의 달을 고르세요")
    to_users = sorted({u for u in to_users if u})
    if not to_users:
        raise AppError("받는 사람을 고르세요", "한 명 이상 골라야 합니다", "표의 '받는 사람' 칸을 체크하세요")
    if len(to_users) > 50:
        raise AppError("받는 사람이 너무 많습니다", "%d명 (한 번에 50명까지)" % len(to_users), "나눠서 보내세요")
    reason = (reason or "").strip()
    if not (5 <= len(reason) <= 200):
        raise AppError("사유를 넣으세요", "5~200자. 누구의 기록을 왜 다른 사람에게 보내는지 기록 > 열람·다운로드에 남습니다", "예: 본인이 메일을 못 받아 재요청 (#3021)")
    if not mask_ip and admin["role"] not in services.UNMASK_ROLES and not ctx_unmasked:
        raise AppError("IP 를 가리지 않고 보낼 수 없습니다", "운영자는 가림 해제 승인을 받은 동안만 IP 를 그대로 보낼 수 있습니다", "'IP 가운데 가리기'를 켜 두고 보내세요")
    recips = []
    for u in to_users:
        r = store.q1("SELECT * FROM accounts WHERE username=?", (u,))
        if not r:
            raise AppError("없는 받는 사람이 있습니다", u, "화면을 새로 고친 뒤 다시 고르세요")
        recips.append(r)
    results = []
    for r in recips:
        self_ = r["username"] == a["username"]
        intro = ("%s 님, 요청하신 %s VPN 접속 이력을 다시 보냅니다." % (a["name"], ym_label(v)) if self_ else
                 "%s 님, 관리부서에서 %s(%s) 님의 %s VPN 접속 이력을 보냅니다. 업무에 필요한 만큼만 보고 다른 곳에 옮기지 마세요." % (
                     r["name"], a["name"], a["username"], ym_label(v)))
        subject, text, html_ = render_user(a, v, mask_ip=mask_ip, intro=intro, for_other=not self_)
        res = mailer.send("report_resend", r["email"], subject, text, account=r["username"], actor=admin["username"], ip=ip, html=html_)
        results.append((r["username"], res))
    services.log_access(admin, ip, sid, "접속 이력 재발송", [a["username"]] + to_users, mask_ip,
                        "설정 > 월간 접속 이력 > 재발송 (%s, %s 의 기록 → %d명)" % (ym_label(v), a["username"], len(to_users)), reason, len(to_users))
    return results
