"""부서장 화면 (/dept): 조직도에서 부서장으로 지정된 사람이 VPN 계정(비밀번호 + OTP, RADIUS 로 확인)으로 로그인해
맡은 부서(아래 부서 포함) 사람들의 VPN 접속 이력을 본다. 접속은 비밀번호 변경 링크와 같은 허용 IP(자사 대역·관리 대역)에서만.
보는 것은 모두 기록 > 열람·다운로드에 '부서장 열람'으로 남는다. 접속 IP 는 가운데를 가린다.
"""
import datetime
import hashlib
import urllib.parse

from . import accounts, config, icons, org, radclient, reports, store, util
from .errors import AppError
from .ui import HELP_BTN, doc, field, h, inp, note, sel, table
from .util import e
from .web import SECURE, redirect, route

COOKIE = "vds"
FAIL_LIMIT = 5        # 같은 계정
FAIL_LIMIT_IP = 20    # 같은 IP (사무실 NAT 뒤 여러 사람)
FAIL_MINUTES = 15


def _sha(v):
    return hashlib.sha256(v.encode()).hexdigest()


def session(ctx, touch=True):
    sid = ctx.cookie(COOKIE)
    if not sid:
        return None
    r = store.q1("SELECT * FROM portal_sessions WHERE sid_hash=?", (_sha(sid),))
    if not r or r["ended"]:
        return None
    idle = int(store.setting("idle_minutes"))
    last = util.parse_ts(r["last_seen"])
    if not last or (util.now() - last).total_seconds() > idle * 60:
        _end(r, "자동 로그아웃(작업 없음 %d분)" % idle)
        return None
    if not org.head_depts(r["username"]) or not accounts.get(r["username"]):
        _end(r, "부서장 지정이 풀림")
        return None
    if touch:
        store.x("UPDATE portal_sessions SET last_seen=? WHERE sid_hash=?", (util.ts(), r["sid_hash"]))
        r = store.q1("SELECT * FROM portal_sessions WHERE sid_hash=?", (r["sid_hash"],))
    return r


def _end(r, reason):
    store.x("UPDATE portal_sessions SET ended=?, end_reason=? WHERE sid_hash=?", (util.ts(), reason, r["sid_hash"]))
    store.log("web", "부서장 화면 로그아웃" if reason == "로그아웃" else "부서장 화면 세션 종료", actor=r["username"], ip=r["ip"], target=r["username"],
              detail={"reason": reason})


def _blocked(u, ip):
    since = util.ts(util.now() - datetime.timedelta(minutes=FAIL_MINUTES))
    r = store.q1("SELECT SUM(actor=?) by_user, SUM(ip=?) by_ip FROM events WHERE kind='web' AND action='부서장 화면 로그인 실패' AND ts>? "
                 "AND json_extract(detail,'$.cause') NOT LIKE '잠시 막힘%'", (u, ip, since))
    return (r["by_user"] or 0) >= FAIL_LIMIT or (r["by_ip"] or 0) >= FAIL_LIMIT_IP


def login(username, password, otp, ip, ua):
    u = (username or "").strip().lower()
    fail = lambda cause: store.log("web", "부서장 화면 로그인 실패", actor=u[:40], ip=ip, target=u[:40], result="fail", detail={"cause": cause})
    if not util.USERNAME_RE.match(u):
        fail("계정 형식이 아님")
        raise AppError("로그인 실패", "계정, 비밀번호 또는 OTP 가 맞지 않습니다", "VPN 에 접속할 때 쓰는 계정을 넣으세요")
    if _blocked(u, ip):
        fail("잠시 막힘 (%d분에 %d번 실패)" % (FAIL_MINUTES, FAIL_LIMIT))
        raise AppError("로그인을 잠시 막았습니다", "%d분 동안 %d번 넘게 틀렸습니다" % (FAIL_MINUTES, FAIL_LIMIT), "%d분 뒤에 다시 하세요. 본인이 아니면 관리부서에 알려 주세요" % FAIL_MINUTES)
    otp = (otp or "").strip()
    if otp and not (otp.isdigit() and len(otp) == 6):
        fail("OTP 형식이 아님")
        raise AppError("OTP 는 6자리 숫자입니다", "넣은 값: %d자" % len(otp), "휴대폰 OTP 앱의 6자리 숫자를 넣으세요")
    r = radclient.authenticate(u, (password or "") + otp, accounts.local_secret(), host=config.RADIUS_HOST, port=config.RADIUS_PORT,
                               source=config.RADIUS_SOURCE, calling="dept-portal")
    if r["result"] == "timeout":
        fail("인증 서버 응답 없음")
        raise AppError("인증 서버가 응답하지 않습니다", "FreeRADIUS 가 응답하지 않았습니다", "잠시 뒤 다시 하고, 계속되면 관리부서에 알려 주세요")
    if r["result"] != "accept":
        fail("비밀번호 또는 OTP 틀림 (VPN 로그인이 막힌 계정 포함)")
        raise AppError("로그인 실패", "계정, 비밀번호 또는 OTP 가 맞지 않거나 VPN 로그인이 막힌 계정입니다",
                       "VPN 접속 때와 같은 계정·비밀번호와 앱의 OTP 6자리를 넣으세요. 같은 OTP 는 한 번만 쓸 수 있으니 숫자가 바뀐 뒤 다시 하세요")
    if not org.head_depts(u):
        fail("부서장이 아님")
        raise AppError("부서장으로 지정된 계정만 볼 수 있습니다", "%s 은(는) 조직도에서 맡은 부서가 없습니다" % u,
                       "관리부서에 조직도에서 부서장 지정을 요청하세요")
    sid = util.token(32)
    store.x("INSERT INTO portal_sessions(sid_hash, username, csrf, created, last_seen, ip) VALUES (?,?,?,?,?,?)",
            (_sha(sid), u, util.token(18), util.ts(), util.ts(), ip))
    store.log("web", "부서장 화면 로그인", actor=u, ip=ip, target=u, detail={"note": "맡은 부서 %d개" % len(org.head_depts(u))})
    return sid


def _shell(ctx, sess, a, main):
    idle = int(store.setting("idle_minutes"))
    left = max(0, int(idle * 60 - (util.now() - util.parse_ts(sess["last_seen"])).total_seconds()))
    bar = ('<header class="topbar"><a class="brand" href="/dept">%s<span>VPN OTP · 부서장 화면</span></a><div class="top-right">'
           '<span class="session"><span class="session-label">자동 로그아웃까지</span><span class="session-left js-countdown" data-left="%d" data-expire="1" data-expire-url="/dept">%02d:%02d</span></span>'
           '<div class="me"><span class="avatar" aria-hidden="true">%s</span><span class="who"><strong>%s</strong><small>%s · 부서장</small></span></div>'
           '<form class="logout" method="post" action="/dept/logout">%s<button type="submit" class="btn-bar">로그아웃</button></form></div></header>') % (
        icons.BRAND, left, left // 60, left % 60, e(a["username"][:2]), e(a["name"]), e(a["username"]), ctx.csrf_input())
    fl = "".join(note(f.get("kind", "ok"), f.get("title", ""), f.get("cause", ""), f.get("fix", "")) for f in ctx.flash)
    return doc("부서장 화면", '<div class="app-root">%s<main class="content portal">%s%s</main></div>' % (bar, fl, main), "page_dept")


@route("GET", r"/dept", "public")
def dept_page(ctx):
    sess = session(ctx)
    if not sess:
        return login_page(ctx)
    u = sess["username"]
    a = accounts.get(u)
    ids, kids = org.tree()
    mine = org.head_depts(u)
    scope = set()
    for d in mine:
        scope |= org.descendants(d, kids)
    months = reports.months_for_resend()
    v = ctx.arg("m") if ctx.arg("m") in months else reports.add_months(reports.ym(util.now()), -1)
    dsel = ctx.arg("d")
    view = scope
    if dsel and dsel.isdigit() and int(dsel) in scope:
        view = org.descendants(int(dsel), kids) & scope
    members = org.members_of(view)
    st = reports.month_stats([m["username"] for m in members], v, v)
    pick = ctx.arg("u")
    rows, subjects = [], []
    tot = {"ok": 0, "fail": 0, "sec": 0, "people": 0}
    for m in sorted(members, key=lambda m: (org.path(m["dept_id"], ids), m["username"])):
        x = st.get((m["username"], v)) or {"ok": 0, "fail": 0, "days": set(), "sec": 0, "last": ""}
        tot["ok"] += x["ok"]
        tot["fail"] += x["fail"]
        tot["sec"] += x["sec"]
        tot["people"] += 1 if (x["ok"] or x["sec"]) else 0
        subjects.append(m["username"])
        q = urllib.parse.urlencode({"m": v, "d": dsel, "u": m["username"]})
        rows.append((' class="is-selected"' if m["username"] == pick else "", [
            ("", e(org.path(m["dept_id"], ids))), (' class="id"', '<a href="/dept?%s#detail">%s</a>' % (e(q), e(m["username"]))), ("", e(m["name"])),
            (' class="num"', str(x["ok"])), (' class="num%s"' % (" t-bad" if x["fail"] else ""), str(x["fail"])), (' class="num"', "%d일" % len(x["days"])),
            (' class="num"', e(reports.fmt_dur(x["sec"]))), (' class="num"', e(x["last"][5:16] if x["last"] else "-"))]))
    dopts = [("", "맡은 부서 전체 (아래 부서 포함)")] + [(i, p) for i, p, depth in org.options(ids, kids) if i in scope]
    mopts = [(m, reports.ym_label(m) + (" (지금까지)" if i == 0 else "")) for i, m in enumerate(months)]
    stats = ('<section class="stats" aria-label="요약">%s%s%s%s</section>') % tuple(
        '<div class="stat"%s><div><div class="stat-label">%s</div><div class="stat-value">%s</div><span class="stat-sub">%s</span></div></div>' % (h(k, "요약"), e(l), e(vv), e(sb))
        for k, l, vv, sb in (("dp_people", "사람", len(members), "아래 부서 포함"), ("dp_active", "접속한 사람", tot["people"], reports.ym_label(v)),
                             ("dp_fail", "로그인 실패", tot["fail"], "비밀번호·OTP 틀림 등"), ("dp_time", "총 접속 시간", reports.fmt_dur(tot["sec"]), "VPN 장비 접속 기록 기준")))
    detail = ""
    where = "부서장 화면 > %s (%s)" % (", ".join(ids[d]["name"] for d in mine if d in ids), reports.ym_label(v))
    if pick and pick in subjects:
        pa = accounts.get(pick)
        drows = reports.month_detail(pick, v)
        hrows, _, more = reports.detail_tables(drows, True, reports.nas_names())
        yrows = reports.year_rows(pick, v)
        yh, _ = reports.year_tables(yrows)
        detail = ('<section class="panel" id="detail"%s><div class="panel-head"><h2>%s (%s) · %s</h2><a class="btn-quiet btn-sm" href="/dept?%s">닫기</a></div>'
                  '<p class="small muted">접속 IP 는 가운데를 가렸습니다. %s</p>'
                  '<div class="table-wrap table-scroll"><table class="log"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>'
                  '<h3 class="section-sm">최근 1년 월별</h3><div class="table-wrap"><table class="log"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div></section>') % (
            h("dp_detail", "사람별 이력"), e(pa["name"]), e(pick), e(reports.ym_label(v)), e(urllib.parse.urlencode({"m": v, "d": dsel})),
            ("줄인 기록 %d건" % more) if more else "",
            "".join("<th>%s</th>" % e(c) for c in reports.DETAIL_HEAD),
            "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in r) for r in hrows) or '<tr><td colspan="7" class="muted">이 달 기록 없음</td></tr>',
            "".join("<th>%s</th>" % e(c) for c in reports.YEAR_HEAD), "".join(yh))
        where += " · %s 자세히" % pick
    store.log("access", "부서장 열람", actor=u, ip=ctx.ip, target=pick or (subjects[0] if subjects else ""),
              detail={"subjects": ([pick] if pick and pick in subjects else subjects)[:500], "masked": True, "where": where,
                      "count": 1 if pick and pick in subjects else len(subjects), "role": "부서장", "night": util.now().hour >= 22 or util.now().hour < 6})
    main = ('<h1>부서 VPN 접속 이력%s</h1><p class="sub">맡은 부서: <b>%s</b> (아래 부서 포함). 조직도에서 부서장으로 지정된 동안만 볼 수 있고, 본 내용은 관리부서 기록에 남습니다.</p>'
            '<form class="filters" method="get" action="/dept">%s%s<div class="actions"><button class="btn" type="submit"%s>보기</button></div></form>%s%s%s') % (
        HELP_BTN, e(", ".join(ids[d]["name"] for d in mine if d in ids)),
        field("달", sel("m", mopts, v), "dp_month", "조회"), field("부서", sel("d", dopts, dsel), "dp_dept", "조회"), h("dp_go", "조회"), stats,
        table(["부서", "계정", "이름", "로그인 성공", "로그인 실패", "접속한 날", "총 접속 시간", "마지막 접속"], rows,
              th_keys={"로그인 실패": "dp_th_fail", "총 접속 시간": "dp_th_time"}, group="사람별 요약"), detail)
    return _shell(ctx, sess, a, main)


def login_page(ctx):
    inner = ('<section class="panel token"><h1>부서장 화면 로그인%s</h1><p class="muted"%s>조직도에서 부서장으로 지정된 사람이 맡은 부서의 VPN 접속 이력을 봅니다. '
             'VPN 에 접속할 때와 같은 계정·비밀번호와 휴대폰 OTP 로 로그인합니다.</p>'
             '<form method="post" action="/dept/login" class="stack">%s%s%s%s<button class="btn" type="submit"%s>로그인</button></form></section>') % (
        HELP_BTN, h("dp_intro", "안내"), ctx.csrf_input(),
        field("VPN 계정", inp("username", autocomplete="username", required="required", autofocus="autofocus"), "dp_user", "입력"),
        field("VPN 비밀번호", inp("password", typ="password", autocomplete="current-password", required="required"), "dp_pw", "입력"),
        field("OTP 6자리", inp("otp", inputmode="numeric", maxlength="6", autocomplete="one-time-code", class_="lcd"), "dp_otp", "입력",
              hint="OTP 임시 중지 중이면 비워 두세요. 같은 숫자는 한 번만 쓸 수 있습니다"),
        h("dp_login", "실행"))
    from .ui import solo
    return solo("부서장 화면 로그인", inner, "page_dept_login", ctx)


@route("POST", r"/dept/login", "public")
def dept_login(ctx):
    try:
        sid = login(ctx.arg("username"), ctx.arg("password"), ctx.arg("otp"), ctx.ip, ctx.ua)
    except AppError as exc:
        return redirect("/dept", {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix})
    r = redirect("/dept")
    r.headers.append(("Set-Cookie", "%s=%s; Path=/dept; HttpOnly%s; SameSite=Strict" % (COOKIE, sid, SECURE)))
    return r


@route("POST", r"/dept/logout", "public")
def dept_logout(ctx):
    sess = session(ctx, touch=False)
    if sess:
        _end(sess, "로그아웃")
    r = redirect("/dept", {"kind": "ok", "title": "로그아웃했습니다"})
    r.headers.append(("Set-Cookie", "%s=; Path=/dept; Max-Age=0; HttpOnly%s; SameSite=Strict" % (COOKIE, SECURE)))
    return r
