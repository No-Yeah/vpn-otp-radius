"""계정 관리: 목록, 상세 창, 창(새 계정·비밀번호·OTP·임시 중지·로그인 테스트·삭제), 파일로 추가."""
import datetime
import json
import urllib.parse

from . import accounts, icons, importer, org, services, store, util
from .errors import AppError
from .ui import HELP_BTN, chip, dialog, field, h, h1, inp, note, page, sel, table, tabs, url_with, why
from .util import e
from .web import Resp, redirect, route


ACC_TABS = [("list", "/admin/accounts", "계정 목록", "atab_list", False), ("org", "/admin/org", "조직도", "atab_org", False)]


def acc_tabs(cur):
    return tabs(ACC_TABS, cur, "계정 관리 화면", "계정 관리 탭")


def _q(**kw):
    return "/admin/accounts?" + urllib.parse.urlencode({k: v for k, v in kw.items() if v})


def dept_select(name, chosen=None, none_label="부서 없음", extra=(), **attrs):
    opts = [("", none_label)] + list(extra) + [(i, "\u3000" * depth + p.rsplit(" > ", 1)[-1] if depth else p) for i, p, depth in org.options()]
    return sel(name, opts, chosen if chosen is not None else "", **attrs)


def unknown_card(ctx):
    """관리 웹에 없는 계정으로 들어온 VPN 접속 시도 (30초마다 화면에서 다시 물어봄)"""
    items = services.unknown_attempts()
    now = util.ts()[11:19]
    poll = ' id="unknown-card" data-poll="/admin/accounts/unknown?poll=1" data-poll-sec="30"'
    if not items:
        return ('<p class="quiet-ok"%s%s>최근 %d일 동안 등록 안 된 계정의 VPN 접속 시도가 없습니다. <span class="muted small">자동 확인 %s</span></p>') % (
            poll, h("unknown_card", "미등록 계정"), services.UNKNOWN_DAYS, now)
    names = {}
    try:
        from .pages_logs import nas_names
        names = nas_names()
    except Exception:
        pass
    rows = []
    for it in items[:20]:
        u = it["user"]
        make = ('<a class="btn-quiet btn-sm" href="%s"%s>계정 만들기</a>' % (e(_q(dlg="new", nu=u)), h("btn_unknown_make", "미등록 계정"))
                if util.USERNAME_RE.match(u) and not util.username_problem(u) else "")
        hide = ('<form method="post" action="/admin/accounts/unknown/ack" class="inline">%s<input type="hidden" name="u" value="%s"><input type="hidden" name="back" value="/admin/accounts">'
                '<button type="submit" class="btn-quiet btn-sm"%s>숨기기</button></form>') % (ctx.csrf_input(), e(u), h("btn_unknown_ack", "미등록 계정"))
        rows.append([(' class="id"', '<a href="/admin/logs/auth?unknown=1&amp;user=%s&amp;from=%s">%s</a>' % (
            e(urllib.parse.quote(u)), e((util.now() - datetime.timedelta(days=services.UNKNOWN_DAYS)).strftime("%Y-%m-%d")), e(ctx.m("id", u)))),
            (' class="num strong"', "%d회" % it["n"]), (' class="num"', e(util.short_ts(it["first"]))), (' class="num"', e(util.short_ts(it["last"]))),
            (' class="id small"', e(", ".join(ctx.m("ip", i) for i in it["ips"][:3]))),
            (' class="small"', e(", ".join(names.get(n, n) for n in it["nas"]) or "-")), (' class="acts-cell"', make + hide)])
    t = table(["계정 (VPN 장비에 넣은 이름)", "시도", "처음", "마지막", "접속 IP", "VPN 장비", ""], rows, cls="mini", scroll=False)
    more = ' · <a href="/admin/logs/auth?unknown=1&amp;from=%s">전체 %d개 계정 기록 보기</a>' % (
        e((util.now() - datetime.timedelta(days=services.UNKNOWN_DAYS)).strftime("%Y-%m-%d")), len(items))
    return ('<section class="alert-card is-info"%s%s><div class="alert-head"><h2>등록 안 된 계정의 VPN 접속 시도 <span class="count">%d개 계정</span></h2>'
            '<span class="muted">최근 %d일 · 30초마다 자동 갱신 · 마지막 확인 <b class="num">%s</b>%s</span></div>%s'
            '<p class="small muted">계정 관리에 없는 이름이라 VPN 이 거부했습니다. 오타·예전 계정이면 \'숨기기\', 써야 할 사람이면 \'계정 만들기\'. '
            '모르는 이름이 계속 오면 비밀번호 대입 시도일 수 있으니 접속 IP 를 확인하세요.</p></section>') % (
        poll, h("unknown_card", "미등록 계정"), len(items), services.UNKNOWN_DAYS, now, more, t)


@route("GET", r"/admin/accounts/unknown")
def unknown_poll(ctx):
    html_ = unknown_card(ctx)
    return Resp(json.dumps({"html": html_, "n": len(services.unknown_attempts())}, ensure_ascii=False), 200, "application/json; charset=utf-8",
                headers=[("Cache-Control", "no-store")])


@route("POST", r"/admin/accounts/unknown/ack")
def unknown_ack(ctx):
    u = ctx.arg("u").strip()[:200]
    if not u:
        raise AppError("숨길 계정이 없습니다", "", "화면을 새로 고치세요")
    store.x("INSERT INTO unknown_ack(username, acked_at, acked_by) VALUES (?,?,?) ON CONFLICT(username) DO UPDATE SET "
            "acked_at=excluded.acked_at, acked_by=excluded.acked_by", (u, util.ts(), ctx.admin["username"]))
    store.log("web", "미등록 계정 숨김", actor=ctx.admin["username"], ip=ctx.ip, target=u, detail={"note": "새 시도가 오면 다시 보임"})
    return redirect("/admin/accounts", {"kind": "ok", "title": "목록에서 숨겼습니다", "fix": "같은 이름으로 새 접속 시도가 오면 다시 나타납니다"})


def fail_stats(s, which="all"):
    """최근 실패 (전체 수, IP별, 계정별). which: all | vpn | web"""
    since = util.ts(util.now() - datetime.timedelta(hours=int(s["fail_hours"])))
    vpn = "(kind='auth' AND json_extract(detail,'$.src')='vpn')"
    web = "(kind='web' AND action IN ('관리자 로그인 실패','비밀번호 변경 실패(링크)','초기화 링크 OTP 틀림','부서장 화면 로그인 실패'))"
    cond = {"vpn": vpn, "web": web}.get(which, "(%s OR %s)" % (vpn, web))
    rows = store.q("SELECT ts, actor, ip, kind, action FROM events WHERE ts>? AND result='fail' AND " + cond, (since,))
    by_ip, by_user = {}, {}
    for r in rows:
        if r["ip"]:
            d = by_ip.setdefault(r["ip"], {"n": 0, "last": "", "users": set()})
            d["n"] += 1
            d["last"] = max(d["last"], r["ts"])
            d["users"].add(r["actor"])
        if r["actor"]:
            d = by_user.setdefault(r["actor"], {"n": 0, "last": "", "ips": set()})
            d["n"] += 1
            d["last"] = max(d["last"], r["ts"])
            d["ips"].add(r["ip"])
    return len(rows), by_ip, by_user


def stat(label, value, sub, icon, key, href=None, hot=False):
    tag = 'a href="%s"' % e(href) if href else "div"
    return ('<%s class="stat%s"%s><div><div class="stat-label">%s</div><div class="stat-value">%s</div><span class="stat-sub">%s</span></div>'
            '%s</%s>') % (tag, " is-hot" if hot else "", h(key, "요약"), e(label), e(value), e(sub),
                         '<span class="stat-icon">%s</span>' % icon if icon else "", "a" if href else "div")


def pw_cell(a, pst):
    st, due, left = pst
    last = (a["pw_changed_at"] or "")[:10] or "-"
    if a["pw_expired"] or st == "expired":
        sub = '<div class="small t-bad">기한 %s 지남</div>' % due.strftime("%m-%d") if due else '<div class="small t-bad">기간 지남</div>'
    elif st == "soon":
        sub = '<div class="small t-warn">기한 %s (D-%d)</div>' % (due.strftime("%m-%d"), left)
    elif st == "ok":
        sub = '<div class="small muted">기한 %s</div>' % due.strftime("%Y-%m-%d")
    else:
        sub = ""
    return e(last) + sub


def last_cell(a, ist, online):
    idle, ago, last = ist
    txt = e((last or "")[:10] or "없음")
    if online:
        return txt + '<div class="small muted">접속 중</div>'
    if a["idle_blocked"]:
        return txt + '<div class="small t-bad">%d일 · 막힘</div>' % ago
    if idle:
        return txt + '<div class="small t-warn">%d일 안 씀</div>' % ago
    return txt


def idle_html(a, s, online):
    txt = accounts.last_vpn_text(a, s)
    idle, ago, last = accounts.idle_state(a, s)
    if a["idle_blocked"]:
        return '<span class="t-bad">%s · %s일 기준 넘어 로그인 막힘</span>' % (e(txt), e(s["idle_vpn"]))
    if idle and not online:
        how = "로그인 막기 설정이라 곧 막힘" if s.get("idle_vpn_action") == "block" else "알림만 (막지 않음)"
        return '<span class="t-warn">%s · %s일 기준 넘음, %s</span>' % (e(txt), e(s["idle_vpn"]), how)
    return e(txt)


def fail_card(ctx, s, by_ip, by_user):
    lim = int(s["fail_count"])
    ips = sorted(((k, v) for k, v in by_ip.items() if v["n"] >= lim), key=lambda x: -x[1]["n"])[:8]
    users = sorted(((k, v) for k, v in by_user.items() if v["n"] >= lim), key=lambda x: -x[1]["n"])[:8]
    if not ips and not users:
        return ""
    t_ip = table(["IP", "실패", "마지막", "시도한 계정"], [[
        (' class="id"', '<a href="/admin/logs/auth?ip=%s&amp;result=fail">%s</a>' % (e(ip), e(ctx.m("ip", ip)))), (' class="num strong"', "%d회" % v["n"]),
        (' class="num"', e(util.short_ts(v["last"]))), (' class="id small"', e(", ".join(ctx.m("id", u) for u in sorted(v["users"])[:4])))] for ip, v in ips],
        cls="mini", scroll=False)
    t_u = table(["계정", "실패", "마지막", "접속 IP"], [[
        (' class="id"', '<a href="/admin/logs/auth?user=%s&amp;result=fail">%s</a>' % (e(u), e(ctx.m("id", u)))), (' class="num strong"', "%d회" % v["n"]),
        (' class="num"', e(util.short_ts(v["last"]))), (' class="id small"', e(", ".join(ctx.m("ip", i) for i in sorted(v["ips"])[:3])))] for u, v in users],
        cls="mini", scroll=False)
    return ('<section class="alert-card" aria-labelledby="fail-title"%s><div class="alert-head"><h2 id="fail-title">로그인 실패가 많은 IP·계정</h2>'
            '<span class="muted">최근 %s시간, %s회 이상 (VPN 로그인, 관리자 로그인, 비밀번호 변경)</span></div>'
            '<div class="alert-grid"><div><h3>IP</h3>%s</div><div><h3>계정</h3>%s</div></div></section>') % (
        h("fail_card", "실패 알림"), e(s["fail_hours"]), e(s["fail_count"]), t_ip, t_u)


@route("GET", r"/admin/accounts")
def accounts_page(ctx):
    s = store.settings_all()
    q = ctx.arg("q").strip().lower()
    rows = accounts.all_accounts()
    infos, orphans = accounts.linux_infos([a["username"] for a in rows])
    online = accounts.online_counts()
    nfail, by_ip, by_user = fail_stats(s)
    flt = ctx.arg("f")
    pstate = {a["username"]: accounts.pw_state(a, s) for a in rows}
    shown = [a for a in rows if not q or any(q in (a[k] or "").lower() for k in ("username", "name", "email", "memo"))]
    if flt == "expired":
        shown = [a for a in shown if a["pw_expired"] or pstate[a["username"]][0] == "expired"]
    elif flt == "soon":
        shown = [a for a in shown if pstate[a["username"]][0] == "soon"]
    elif flt == "initial":
        shown = [a for a in shown if a["pw_initial"]]
    istate = {a["username"]: accounts.idle_state(a, s) for a in rows}
    if flt == "idle":
        shown = [a for a in shown if a["idle_blocked"] or istate[a["username"]][0]]
    ids, kids = org.tree()
    fd = ctx.arg("dept")
    if fd == "none":
        shown = [a for a in shown if a["dept_id"] not in ids]
    elif fd:
        try:
            scope = org.descendants(int(fd), kids)
        except ValueError:
            scope = set()
        shown = [a for a in shown if a["dept_id"] in scope]
    if q:
        hitd = {i for i, d in ids.items() if q in d["name"].lower()}
        shown = shown + [a for a in rows if a["dept_id"] in hitd and a not in shown]
    heads = {d["head"] for d in ids.values() if d["head"]}
    sel_u = ctx.arg("u")
    trs = []
    for a in shown:
        info = infos.get(a["username"])
        fails = a["fail_streak"] if (a["fail_streak"] or 0) >= int(s["reset_count"]) else 0
        chips = accounts.status_chips(a, info, online.get(a["username"]), fails, s)
        if a["otp_hold_until"]:
            chips = [(k, "OTP 중지~%s" % util.short_ts(a["otp_hold_until"]) if t == "OTP 중지" else t) for k, t in chips]
        cell = "".join(chip(k, t) for k, t in chips) or chip("good", "정상")
        dname = ids[a["dept_id"]]["name"] if a["dept_id"] in ids else ""
        trs.append((' data-user="%s"%s' % (e(a["username"]), ' class="is-selected"' if a["username"] == sel_u else ""), [
            ("", '<a class="id" href="%s">%s</a>' % (e(_q(q=ctx.arg("q"), dept=fd, u=a["username"])), e(ctx.m("id", a["username"])))),
            ("", e(ctx.m("name", a["name"]))), ("", (e(dname) + (' <span class="chip chip-ink">부서장</span>' if a["username"] in heads else "")) if dname else
                                                    ('<span class="chip chip-ink">부서장</span>' if a["username"] in heads else '<span class="muted">-</span>')),
            ("", e(ctx.m("mail", a["email"]))), ("", cell),
            (' class="num"', pw_cell(a, pstate[a["username"]])), (' class="num"', last_cell(a, istate[a["username"]], online.get(a["username"]))),
            (' class="num"', e((a["otp_issued_at"] or "")[:10] or "-")), (' class="num"', e((a["created_at"] or "")[:10]))]))
    if not q and not fd:
        for u in orphans:
            trs.append(("", [("", '<span class="id">%s</span>' % e(ctx.m("id", u))), ("", ""), ("", ""), ("", ""),
                             ("", chip("warn", "수동 생성 (관리 웹 밖)")), (' class="num"', ""), (' class="num"', ""), (' class="num"', ""), (' class="num"', "")]))
    if q:
        services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "목록 검색", [a["username"] for a in shown], not ctx.unmasked,
                            "계정 관리 (검색어 %d자)" % len(q))
    elif ctx.unmasked and not sel_u:
        services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "목록 열람", [a["username"] for a in shown], False, "계정 관리")
    n_init = sum(1 for a in rows if a["pw_initial"])
    n_exp = sum(1 for a in rows if a["pw_expired"] or pstate[a["username"]][0] == "expired")
    n_soon = sum(1 for a in rows if pstate[a["username"]][0] == "soon")
    months = int(s.get("pw_max_months") or 0)
    n_mail = sum(1 for a in rows if a["last_mail_result"] in ("failed", "blocked"))
    stats = '<section class="stats stats-5" aria-label="요약">%s%s%s%s%s</section>' % (
        stat("전체 계정", len(rows), "지금 접속 %d명" % len(online), icons.STAT_USERS, "tile_total", "/admin/accounts" if flt else None),
        stat("초기 비밀번호", n_init, "변경 안내 필요", icons.STAT_KEY, "tile_initial", "/admin/accounts?f=initial"),
        stat("비밀번호 만료", n_exp, ("접속 막힘 · 곧 만료 %d명" % n_soon) if months else "사용 기간 정책 꺼짐",
             icons.LOCK_BIG, "tile_pw_expired", "/admin/accounts?f=expired", hot=bool(n_exp)),
        stat("로그인 실패", nfail, "최근 %s시간" % s["fail_hours"], icons.STAT_ALERT, "tile_fail"),
        stat("메일 문제 계정", n_mail, "발송 실패·정책 차단", icons.STAT_MAIL, "tile_mail"))
    n_idle = sum(1 for a in rows if a["idle_blocked"] or istate[a["username"]][0])
    n_idle_blk = sum(1 for a in rows if a["idle_blocked"])
    block = s.get("idle_vpn_action") == "block"

    def qf(key, label, n):
        return '<a class="chip%s" href="/admin/accounts?f=%s"%s>%s <b>%d</b></a>' % (" chip-on" if flt == key else "", key, ' aria-current="true"' if flt == key else "", e(label), n)
    stats += ('<nav class="quick" aria-label="빠르게 보기"%s><span class="muted">빠르게 보기</span>%s%s%s%s'
              '<span class="muted small">장기 미사용 기준 %s일 · %s</span></nav>') % (
        h("quick_filters", "목록"), qf("initial", "초기 비밀번호", n_init), qf("expired", "비밀번호 만료", n_exp), qf("soon", "곧 만료", n_soon),
        qf("idle", "오래 안 씀", n_idle), e(s["idle_vpn"]), "넘으면 로그인 막음 (막힘 %d명)" % n_idle_blk if block else "알림만 (막지 않음)")
    if fd:
        dl = "부서 없음" if fd == "none" else (org.path(int(fd), ids) + " (아래 부서 포함)" if fd.isdigit() and int(fd) in ids else "없는 부서")
        stats += '<div class="filter-line">부서: <b>%s</b> %d명 <a href="/admin/accounts">전체 보기</a> · <a href="/admin/org%s">조직도에서 보기</a></div>' % (
            e(dl), len(shown), "?d=" + e(fd) if fd.isdigit() else "")
    if flt in ("expired", "soon", "initial", "idle"):
        label = {"expired": "비밀번호 기간 지남 (접속 막힘)", "soon": "%d일 안에 비밀번호 기한" % int(s["pw_notice_days"]), "initial": "초기 비밀번호 사용 중",
                 "idle": "오래 안 씀 (마지막 VPN 접속 %s일 넘음)" % s["idle_vpn"]}[flt]
        stats += ('<div class="filter-line">보기: <b>%s</b> %d명 %s<a href="/admin/accounts">전체 보기</a></div>') % (
            e(label), len(shown), '· <a href="/admin/accounts?f=soon">곧 기한 %d명</a> ' % n_soon if flt == "expired" and n_soon else "")
    unmask_note = ""
    if ctx.unmasked:
        unmask_note = note("warn", "개인정보 가림 해제 중 · %s 까지" % util.short_ts(ctx.sess["unmask_until"]),
                           body=" 사유: %s. 끝나면 자동으로 다시 가리고, 기록 &gt; 가림 해제 이력에 남습니다." % e(ctx.sess["unmask_reason"] or ""))
        unmask_note = unmask_note.replace('<div class="note', '<div%s class="note' % h("mask_note", "가림 해제"), 1)
    main = ('%s<div class="head">%s<div class="head-tools"><form class="search" method="get" action="/admin/accounts"%s>'
            '<input type="search" name="q" value="%s" placeholder="계정, 이름, 메일, 메모, 부서로 찾기" aria-label="계정 검색" autocomplete="off">'
            '<span%s>%s</span><noscript><button class="btn-quiet btn-sm" type="submit">보기</button></noscript></form>'
            '<a class="btn-quiet" href="/admin/import"%s>%s파일로 추가</a><a class="btn" href="%s"%s>새 계정 만들기</a></div></div>%s'
            '<p class="sub">초기 비밀번호를 아직 쓰는 계정 %d명. 계정 이름을 누르면 오른쪽에 상세 창이 열립니다.</p>%s%s%s'
            '<div class="table-wrap table-scroll" id="user-table" tabindex="0" aria-label="계정 목록"%s><table class="users"><thead><tr>'
            '<th>계정</th><th>이름</th><th%s>부서</th><th>메일</th><th%s>상태</th><th%s>비밀번호 변경 (기한)</th><th%s>마지막 VPN 접속</th><th>OTP 발급</th><th>생성</th></tr></thead><tbody>%s</tbody></table></div>%s') % (
        unmask_note, h1("계정 관리", "%d명" % len(rows)), h("user_search", "목록"), e(ctx.arg("q")), h("f_dept_filter", "목록"),
        dept_select("dept", fd, "부서: 전체", extra=[("none", "부서 없음")], data_autosubmit="1", aria_label="부서로 거르기"),
        h("import_btn", "목록"), icons.UPLOAD, e(_q(q=ctx.arg("q"), dlg="new")), h("new_user_btn", "목록"), acc_tabs("list"),
        n_init, unknown_card(ctx), stats, fail_card(ctx, s, by_ip, by_user), h("user_rows", "목록"),
        h("th_dept", "목록"), h("th_user_status", "목록"), h("th_pw_changed", "목록"), h("th_last_vpn", "목록"),
        "".join("<tr%s>%s</tr>" % (a, "".join("<td%s>%s</td>" % c for c in cells)) for a, cells in trs),
        '<p class="empty">조건에 맞는 계정이 없습니다. 검색어나 부서를 바꿔 보세요.</p>' if (q or fd) and not shown else
        ('<p class="empty">아직 계정이 없습니다. \'새 계정 만들기\'나 \'파일로 추가\'로 만드세요.</p>' if not rows else ""))
    overlay = ""
    if sel_u:
        a = accounts.get(sel_u)
        if a:
            overlay = drawer(ctx, a, infos.get(sel_u), online.get(sel_u), s)
            services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "상세 창 열람", [sel_u], not ctx.unmasked, "계정 관리 > 상세 창")
    dlg = ctx.arg("dlg")
    if dlg == "new":
        overlay += new_dialog(ctx)
    elif dlg and sel_u and accounts.get(sel_u):
        overlay += account_dialog(ctx, accounts.get(sel_u), dlg, s)
    if dlg in ("unmask", "unmask_req"):
        from .ui import mask_dialog
        overlay += mask_dialog(ctx)
    return page(ctx, "계정 관리", "accounts", main, "page_accounts", overlay)


def _kv(rows):
    return '<dl class="kv">%s</dl>' % "".join('<div class="kv-row"%s><dt>%s</dt><dd>%s</dd></div>' % (h(k, g) if k else "", e(dt), dd) for dt, dd, k, g in rows)


def _btn(href, label, key, group, danger=False):
    return '<a class="%s btn-sm" href="%s"%s>%s</a>' % ("btn-danger" if danger else "btn-quiet", e(href), h(key, group), e(label))


def _post_btn(ctx, action, label, key, group, extra=""):
    return ('<form method="post" action="%s" class="inline">%s<input type="hidden" name="back" value="%s">%s'
            '<button type="submit" class="btn-quiet btn-sm"%s>%s</button></form>') % (e(action), ctx.csrf_input(), e(ctx.path_qs), extra, h(key, group), e(label))


def drawer(ctx, a, info, online, s):
    u = a["username"]
    base = _q(q=ctx.arg("q"), u=u)
    checks = accounts.checks_for(a, info, s)
    if checks:
        cb = '<section class="check-box is-warn"%s><h3>확인할 것 %d건</h3>%s</section>' % (h("drawer_check", "상세 창"), len(checks), "".join(
            '<div class="check-item">%s<div><strong>%s</strong><p>%s</p><p><b>조치</b>%s</p></div></div>' % (chip("bad", "확인"), e(t), e(ctx.mt(c)), e(f)) for t, c, f in checks))
    else:
        cb = '<section class="check-box is-ok"%s>확인할 것 없음. 로그인에 필요한 상태가 모두 정상입니다.</section>' % h("drawer_check", "상세 창")
    who = a["pw_changed_by"] or ""
    pw_state = "초기 비밀번호 사용 중" if a["pw_initial"] else "%s 가 변경 (%s)" % (ctx.m("id", who) if who and "본인" not in who else who, util.short_ts(a["pw_changed_at"]))
    pst, pdue, pleft = accounts.pw_state(a, s)
    months = int(s.get("pw_max_months") or 0)
    if pst == "off":
        due_txt = "사용 기간 정책 꺼짐 (설정 > 일반)"
    elif a["pw_expired"] or pst == "expired":
        due_txt = "%s 부터 VPN 접속 막힘 (%d개월=%d일 정책)" % (pdue.strftime("%Y-%m-%d %H:%M"), months, accounts.pw_days(s))
    else:
        due_txt = "%s 부터 막힘 (D-%d, %d개월=%d일마다 변경, 서버 /etc/shadow 같은 값)" % (pdue.strftime("%Y-%m-%d %H:%M"), pleft, months, accounts.pw_days(s))
    last_txt = util.short_ts(a["pw_changed_at"]) if a["pw_changed_at"] else "없음 (만든 날 %s 기준)" % (a["created_at"] or "")[:10]
    mails = []
    if a["pw_notice_at"]:
        mails.append("기한 전 안내 %s" % util.short_ts(a["pw_notice_at"]))
    if a["pw_expire_mail_at"]:
        mails.append("기간 지남 안내 %s" % util.short_ts(a["pw_expire_mail_at"]))
    due_html = ('<span class="t-bad">%s</span>' % e(due_txt)) if (a["pw_expired"] or pst == "expired") else (
        '<span class="t-warn">%s</span>' % e(due_txt) if pst == "soon" else e(due_txt))
    sec_pw = '<section class="dsec"><div class="dsec-head"><h3>비밀번호</h3><div class="dsec-actions">%s%s</div></div>%s</section>' % (
        _post_btn(ctx, "/admin/accounts/%s/pwmail" % u, "초기화 메일 보내기", "btn_pw_mail", "비밀번호"),
        _btn(base + "&dlg=pw", "비밀번호 변경", "btn_pw_change", "비밀번호"),
        _kv([("상태", e(pw_state), "dt_pw", "비밀번호"), ("마지막 변경", e(last_txt), "dt_pw_last", "비밀번호"),
             ("사용 기한", due_html, "dt_pw_due", "비밀번호"), ("기간 안내 메일", e(" · ".join(mails) or "보낸 적 없음"), "dt_pw_mail", "비밀번호")]))
    otp_hold = ("%s 까지 · %s" % (util.short_ts(a["otp_hold_until"]), e(a["otp_hold_reason"] or ""))) if a["otp_hold_until"] else "없음"
    otp_btns = _btn(base + "&dlg=reissue", "OTP 재발급", "btn_reissue", "OTP") + (
        _post_btn(ctx, "/admin/accounts/%s/unhold" % u, "OTP 다시 사용", "btn_otp_on", "OTP", '<input type="hidden" name="kind" value="otp">')
        if a["otp_hold_until"] else _btn(base + "&dlg=hold", "OTP 임시 중지", "btn_otp_off", "OTP"))
    sec_otp = '<section class="dsec"><div class="dsec-head"><h3>OTP</h3><div class="dsec-actions">%s</div></div>%s</section>' % (
        otp_btns, _kv([("발급", e(a["otp_issued_at"] or "-"), "dt_otp", "OTP"), ("임시 중지", e(otp_hold) if not a["otp_hold_until"] else otp_hold, "dt_otp_hold", "OTP")]))
    mail = "없음"
    if a["last_mail_at"]:
        res = {"sent": "발송 성공", "failed": "발송 실패", "blocked": "차단(도메인 정책)"}.get(a["last_mail_result"], a["last_mail_result"])
        mail = "%s (%s)%s" % (res, util.short_ts(a["last_mail_at"]), " · %s" % ctx.mt(a["last_mail_cause"]) if a["last_mail_cause"] else "")
    _, ch = accounts.link_state(u, ("setup", "change"))
    _, rs = accounts.link_state(u, ("reset",))
    sec_mail = '<section class="dsec"><div class="dsec-head"><h3>메일·링크</h3><div class="dsec-actions">%s</div></div>%s</section>' % (
        _post_btn(ctx, "/admin/accounts/%s/resend" % u, "메일 재발송", "btn_resend", "메일·링크"),
        _kv([("최근 메일", e(ctx.m("mail", a["email"]) + " · " + mail), "dt_mail", "메일·링크"), ("변경 링크", e(ch), "dt_link", "메일·링크"),
             ("초기화 링크", e(rs), "dt_reset", "메일·링크")]))
    sess = store.q("SELECT * FROM vpn_sessions WHERE username=? AND stopped IS NULL ORDER BY started", (u,))
    on = "접속 중 (%d세션, %s부터, VPN IP %s)" % (len(sess), util.short_ts(sess[0]["started"]), ctx.m("ip", sess[0]["framed_ip"] or "-")) if sess else "접속 안 함"
    lhold = ("%s · %s" % ("해제할 때까지" if a["login_hold_until"].startswith("9999") else util.short_ts(a["login_hold_until"]) + " 까지", a["login_hold_reason"] or "")) if a["login_hold_until"] else "없음"
    login_btns = _btn(base + "&dlg=test", "로그인 테스트", "btn_login_test", "로그인") + (
        _post_btn(ctx, "/admin/accounts/%s/unhold" % u, "로그인 다시 허용", "btn_login_on", "로그인", '<input type="hidden" name="kind" value="login">')
        if a["login_hold_until"] else _btn(base + "&dlg=lhold", "로그인 임시 중지", "btn_login_off", "로그인"))
    sec_login = '<section class="dsec"><div class="dsec-head"><h3>로그인</h3><div class="dsec-actions">%s</div></div>%s</section>' % (
        login_btns, _kv([("지금 접속", e(on), "dt_online", "로그인"), ("마지막 VPN 접속", idle_html(a, s, bool(sess)), "dt_last_vpn", "로그인"), ("연속 실패", e("%d회 (마지막 %s)" % (a["fail_streak"], util.short_ts(a["last_fail_at"])) if a["fail_streak"] else "없음"), "dt_streak", "로그인"),
                         ("임시 중지", e(lhold), "dt_login_hold", "로그인"),
                         ("최근 테스트", e(("성공" if a["last_test_ok"] else "실패 · " + (a["last_test_note"] or "")) + " (%s)" % util.short_ts(a["last_test_at"])) if a["last_test_at"] else "없음", None, None)]))
    ids, kids = org.tree()
    dpath = org.path(a["dept_id"], ids) if a["dept_id"] in ids else ""
    hd = [d for d in ids.values() if d["head"] == u]
    head_txt = ""
    if hd:
        scope = set()
        for d in hd:
            scope |= org.descendants(d["id"], kids)
        head_txt = "%s · 아래 부서 포함 %d명의 접속 이력을 봄 (부서장 화면·월간 메일)" % (", ".join(d["name"] for d in hd), len(org.members_of(scope)))
    sec_basic = '<section class="dsec"%s><div class="dsec-head"><h3>기본 정보</h3><div class="dsec-actions">%s</div></div>%s</section>' % (
        h("dt_basic", "기본 정보"), '<a class="btn-quiet btn-sm" href="%s">정보 고치기</a>' % e(base + "&dlg=info"),
        _kv([("이름", e(ctx.m("name", a["name"])), None, None), ("부서", ('<a href="/admin/org?d=%d">%s</a>' % (a["dept_id"], e(dpath))) if dpath else "부서 없음", "dt_dept", "기본 정보")] +
            ([("부서장", e(head_txt), "dt_head", "기본 정보")] if head_txt else []) +
            [("메일", e(ctx.m("mail", a["email"])), None, None), ("메모", e(a["memo"] or "-"), None, None),
             ("생성", e("%s (%s)" % (a["created_at"], ctx.m("id", a["created_by"]) if a["created_by"] not in ("파일", "설치") else a["created_by"])), None, None)]))
    danger = ('<div class="danger-zone"><div><strong>계정 삭제</strong><p>리눅스 계정, OTP 시크릿, 이름·메일을 바로 지웁니다. 기록은 보관 기간 동안만 남습니다. 되돌릴 수 없습니다.</p></div>'
              '<a class="btn-danger btn-sm" href="%s"%s>계정 삭제</a></div>') % (e(base + "&dlg=delete"), h("btn_delete", "계정 삭제"))
    chips = accounts.status_chips(a, info, online, a["fail_streak"] if (a["fail_streak"] or 0) >= int(s["reset_count"]) else 0, s)
    close = _q(q=ctx.arg("q"))
    return ('<a class="drawer-backdrop" href="%s" aria-label="상세 창 닫기"></a><aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title" data-help-intro="drawer">'
            '<header class="drawer-head"><div class="drawer-top"><div><p class="drawer-kicker">VPN 계정</p><h2 class="drawer-title" id="drawer-title"><span class="id">%s</span>%s</h2>'
            '<p class="drawer-sub">%s · %s</p></div><div class="drawer-top-actions"><a class="btn-quiet btn-sm" href="/admin/logs/auth?user=%s"%s>기록 보기</a>'
            '<a class="drawer-close" href="%s" aria-label="상세 창 닫기">%s</a></div></div><div class="drawer-chips">%s</div></header>'
            '<div class="drawer-body">%s%s%s%s%s%s%s</div></aside>') % (
        e(close), e(ctx.m("id", u)), HELP_BTN, e(ctx.m("name", a["name"])), e(ctx.m("mail", a["email"])), e(urllib.parse.quote(u)), h("btn_user_logs", "상세 창"),
        e(close), icons.CLOSE, "".join(chip(k, t) for k, t in chips) or chip("good", "정상"), cb, sec_pw, sec_otp, sec_mail, sec_login, sec_basic, danger)


def new_dialog(ctx):
    close = _q(q=ctx.arg("q"))
    inner = ('<form method="post" action="/admin/accounts/new" class="stack">%s<input type="hidden" name="back" value="%s">'
             '<p class="hint">계정 생성 → 자동 로그인 확인 → OTP 등록 메일 발송을 차례로 합니다. 초기 비밀번호는 메일로 보내지 않으니 사용자에게 따로 알려 주세요.</p>%s%s%s%s'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>계정 만들기</button></div></form>') % (
        ctx.csrf_input(), e(_q(q=ctx.arg("q"), dlg="new", nu=ctx.arg("nu"))),
        field("계정", inp("username", ctx.arg("nu")[:32], required="required", placeholder="예: hong.gd", autocomplete="off"), "f_new_user", "입력"),
        field("이름", inp("name", required="required"), "f_new_name", "입력"),
        field("메일", inp("email", typ="email", required="required"), "f_new_mail", "입력"),
        field("부서 (선택)", dept_select("dept_id"), "f_new_dept", "입력", hint="조직도의 부서. 비우면 '부서 없음'으로 두고 나중에 조직도에서 끌어다 넣어도 됩니다") +
        field("메모 (선택)", inp("memo", maxlength="200"), "f_new_memo", "입력"),
        e(close), h("btn_create", "실행"))
    return dialog("dlg_new", "새 계정 만들기", inner, close)


HOLD_HOURS = [(1, "1시간"), (4, "4시간"), (8, "8시간"), (24, "1일"), (48, "2일"), (72, "3일"), (168, "7일 (최대)")]


def account_dialog(ctx, a, dlg, s):
    u = a["username"]
    base = _q(q=ctx.arg("q"), u=u)
    me = _q(q=ctx.arg("q"), u=u, dlg=dlg)
    mid = e(ctx.m("id", u))
    head = '%s<input type="hidden" name="back" value="%s">' % (ctx.csrf_input(), e(me))
    if dlg == "pw":
        inner = ('<form method="post" action="/admin/accounts/%s/password" class="stack">%s<p class="hint">관리자가 이 계정의 VPN 비밀번호를 새로 정합니다. '
                 '정한 비밀번호는 사용자에게 안전한 방법으로 따로 알려 주세요.</p>%s%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>비밀번호 변경</button></div></form>') % (
            e(u), head, field("새 비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), "f_dlg_newpw", "입력",
                              hint="2종류 이상 문자면 10자 이상, 3종류 이상이면 8자 이상"),
            field("새 비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")),
            '<div%s>%s</div>' % (h("chk_autotest", "입력"), '<label class="check"><input type="checkbox" name="autotest" value="1" checked> 바꾼 뒤 서버가 OTP 를 만들어 로그인까지 자동 확인</label>'),
            e(base), h("btn_pw_confirm", "실행"))
        return dialog("dlg_pw", "비밀번호 변경: %s" % ctx.m("id", u), inner, base)
    if dlg in ("hold", "lhold"):
        otp = dlg == "hold"
        hours = HOLD_HOURS if otp else HOLD_HOURS + [(0, "해제할 때까지")]
        inner = ('<form method="post" action="/admin/accounts/%s/hold" class="stack">%s<input type="hidden" name="kind" value="%s"><p class="hint">%s</p>%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>%s 실행</button></div></form>') % (
            e(u), head, "otp" if otp else "login",
            "정한 기간 동안 OTP 없이 비밀번호만으로 VPN 에 로그인하게 합니다. 기간이 지나면 자동으로 다시 OTP 를 요구합니다." if otp else
            "비밀번호와 OTP 는 그대로 두고 새 VPN 로그인만 막습니다. 이미 접속 중인 세션은 VPN 장비에서 끊으세요.",
            field("기간", sel("hours", hours, 24 if otp else 0), "f_hold_hours", "입력"),
            field("사유", inp("reason", required="required", maxlength="200", placeholder="예: 휴대폰 분실, 새 휴대폰 받을 때까지"), "f_hold_reason", "입력"),
            e(base), h("btn_hold_ok", "실행"), "OTP 임시 중지" if otp else "로그인 임시 중지")
        return dialog("dlg_hold", "%s: %s" % ("OTP 임시 중지" if otp else "로그인 임시 중지", ctx.m("id", u)), inner, base)
    if dlg == "test":
        inner = ('<form method="post" action="/admin/accounts/%s/test" class="stack">%s<p class="hint">VPN 장비와 같은 경로(RADIUS → PAM)로 로그인을 시험하고, 실패하면 어느 단계에서 왜 실패했는지 보여 줍니다.</p>%s%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>로그인 테스트</button></div></form>') % (
            e(u), head, field("비밀번호 (사용자가 알려 준 지금 비밀번호)", inp("password", typ="password", required="required"), "f_test_pw", "입력"),
            '<label class="check"><input type="checkbox" name="server_code" value="1" checked> 서버가 OTP 만들기 (사용자 앱 숫자를 쓰지 않음)</label>',
            field("사용자 앱의 OTP 6자리 (위 칸을 끈 경우)", inp("code", inputmode="numeric", maxlength="6", class_="lcd"), "f_user_otp", "입력"),
            e(base), h("btn_login_test", "실행"))
        return dialog("dlg_pw", "로그인 테스트: %s" % ctx.m("id", u), inner, base)
    if dlg == "reissue":
        inner = ('<form method="post" action="/admin/accounts/%s/reissue" class="stack">%s<p class="hint">OTP 시크릿을 새로 만듭니다. 예전 휴대폰 앱의 OTP 는 바로 쓸 수 없게 됩니다.</p>'
                 '<label class="check"><input type="checkbox" name="mail" value="1" checked> 새 QR 코드·키와 새 변경 링크를 메일로 같이 보내기</label>'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>OTP 재발급</button></div></form>') % (
            e(u), head, e(base), h("btn_reissue", "실행"))
        return dialog("dlg_pw", "OTP 재발급: %s" % ctx.m("id", u), inner, base)
    if dlg == "info":
        if ctx.unmasked:
            f_name = field("이름", inp("name", a["name"], required="required", maxlength="50"))
            f_mail = field("메일", inp("email", a["email"], typ="email", required="required"))
            tip = "가림 해제 중이라 지금 값을 보여 줍니다."
        else:
            f_name = field("이름 (바꿀 때만 입력)", inp("name", "", maxlength="50", placeholder=ctx.m("name", a["name"])))
            f_mail = field("메일 (바꿀 때만 입력)", inp("email", "", typ="email", placeholder=ctx.m("mail", a["email"])))
            tip = "개인정보 가림 중이라 지금 값은 가려서 보여 줍니다. 비워 둔 칸은 그대로 둡니다."
        inner = ('<form method="post" action="/admin/accounts/%s/info" class="stack">%s<p class="hint">%s</p>%s%s%s%s'
                 '<p class="small muted">이름·부서는 서버 계정 설명(/etc/passwd 5번째 칸)에도 \'이름,부서\'로 들어갑니다.</p>'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>저장</button></div></form>') % (
            e(u), head, tip, f_name, f_mail, field("부서", dept_select("dept_id", a["dept_id"] or ""), "f_info_dept", "입력"),
            field("메모", inp("memo", a["memo"] or "", maxlength="200")), e(base), h("btn_info_save", "실행"))
        return dialog("dlg_new", "기본 정보 고치기: %s" % ctx.m("id", u), inner, base)
    if dlg == "delete":
        inner = ('<form method="post" action="/admin/accounts/%s/delete" class="stack">%s<p class="hint">리눅스 계정, OTP 시크릿, 이름·메일을 바로 지웁니다. 되돌릴 수 없습니다. '
                 '확인을 위해 계정 이름(<b>%s</b>) 전체를 그대로 넣으세요.</p>%s<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a>'
                 '<button class="btn-danger" type="submit"%s>삭제</button></div></form>') % (
            e(u), head, e(ctx.m("id", u)),
            field("계정 이름 확인", inp("confirm", required="required", autocomplete="off")), e(base), h("btn_delete", "실행"))
        return dialog("dlg_pw", "계정 삭제: %s" % ctx.m("id", u), inner, base)
    return ""


def steps_html(steps, title_ok, title_bad):
    ok = all(st["state"] != "bad" for st in steps)
    lis = "".join('<li><div class="step-head">%s<strong>%s</strong><span class="muted">%s</span></div>%s</li>' % (
        chip({"good": "good", "bad": "bad"}.get(st["state"], ""), {"good": "통과", "bad": "실패", "skip": "건너뜀"}.get(st["state"], st["state"])),
        e(st["step"]), e(st["detail"]), why(st.get("cause"), st.get("fix")) if st["state"] == "bad" else "") for st in steps)
    return '<div class="test-result"%s role="status"><p class="muted">%s</p><ol class="steps">%s</ol></div>' % (
        h("test_result", "로그인 테스트"), util.ts() + " 로그인 테스트", lis), ok


# ---- 계정 작업(POST) --------------------------------------------------------------
@route("POST", r"/admin/accounts/new")
def new_post(ctx):
    steps = accounts.create(ctx.admin["username"], ctx.arg("username"), ctx.arg("name"), ctx.arg("email"), ctx.arg("memo"), ctx.ip,
                            dept_id=ctx.arg("dept_id") or None)
    u = ctx.arg("username").strip().lower()
    lis = "".join('<li><div class="step-head">%s<strong>%s</strong><span class="muted">%s</span></div></li>' % (
        chip("good" if st == "good" else "bad", "완료" if st == "good" else "실패"), e(n), e(d)) for n, st, d in steps)
    ok = all(st == "good" for _, st, _ in steps)
    return redirect(_q(u=u), {"kind": "ok" if ok else "warn", "title": "계정을 만들었습니다" if ok else "계정은 만들었지만 확인할 단계가 있습니다",
                              "html": '<ol class="steps">%s</ol>' % lis,
                              "fix": "" if ok else "실패한 단계의 원인을 고친 뒤 '로그인 테스트'나 '메일 재발송'을 하세요"})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/password")
def pw_post(ctx, u):
    res = accounts.set_password(ctx.admin["username"], u, ctx.arg("password"), ctx.arg("password2"), ctx.arg("autotest") == "1", ctx.ip)
    if res is None:
        return redirect(_q(u=u), {"kind": "ok", "title": "비밀번호를 바꿨습니다"})
    html, ok = steps_html(res[0], "", "")
    return redirect(_q(u=u), {"kind": "ok" if ok else "bad", "title": "비밀번호를 바꿨고 자동 로그인 확인에 성공했습니다" if ok else "비밀번호는 바꿨지만 자동 로그인 확인이 실패했습니다",
                              "html": html})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/test")
def test_post(ctx, u):
    steps, ok = accounts.login_test(u, ctx.arg("password"), ctx.arg("code"), ctx.arg("server_code") == "1", ctx.admin["username"], ctx.ip)
    html, _ = steps_html(steps, "", "")
    return redirect(_q(u=u), {"kind": "ok" if ok else "bad", "title": "로그인 성공" if ok else "로그인 실패: 아래 '실패' 항목을 먼저 해결하세요", "html": html})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/reissue")
def reissue_post(ctx, u):
    res = accounts.reissue_otp(ctx.admin["username"], u, ctx.arg("mail") == "1", ctx.ip)
    if res and res["result"] != "sent":
        return redirect(_q(u=u), {"kind": "warn", "title": "OTP 는 재발급했지만 메일을 보내지 못했습니다", "cause": res["cause"], "fix": res["fix"]})
    return redirect(_q(u=u), {"kind": "ok", "title": "OTP 를 재발급했습니다" + (" (메일 발송)" if res else "")})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/pwmail")
def pwmail_post(ctx, u):
    if not accounts.get(u):
        raise AppError("계정이 없습니다", u, "목록을 새로 고치세요")
    res = accounts.send_pw_age_mail(u, "manual", actor=ctx.admin["username"], ip=ctx.ip)
    if res["result"] != "sent":
        return redirect(_q(u=u), {"kind": "bad", "title": "초기화 메일을 보내지 못했습니다 (%s)" % {"blocked": "차단(도메인 정책)", "failed": "발송 실패"}[res["result"]],
                                  "cause": res["cause"], "fix": res["fix"]})
    return redirect(_q(u=u), {"kind": "ok", "title": "등록된 메일로 비밀번호 초기화 링크를 보냈습니다",
                              "fix": "사용자가 링크에서 OTP 로 본인 확인 후 새 비밀번호를 정하면, 기간 지남으로 막힌 접속도 바로 풀립니다"})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/resend")
def resend_post(ctx, u):
    res = accounts.resend(ctx.admin["username"], u, ctx.ip)
    if res["result"] != "sent":
        return redirect(_q(u=u), {"kind": "bad", "title": "메일을 보내지 못했습니다 (%s)" % {"blocked": "차단(도메인 정책)", "failed": "발송 실패"}[res["result"]],
                                  "cause": res["cause"], "fix": res["fix"]})
    return redirect(_q(u=u), {"kind": "ok", "title": "OTP 정보와 새 변경 링크를 보냈습니다", "fix": "이전 링크는 바로 만료됐습니다"})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/hold")
def hold_post(ctx, u):
    accounts.hold(ctx.admin["username"], u, ctx.arg("kind"), ctx.arg("hours"), ctx.arg("reason"), ctx.ip)
    return redirect(_q(u=u), {"kind": "ok", "title": "%s 을(를) 걸었습니다" % ("OTP 임시 중지" if ctx.arg("kind") == "otp" else "로그인 임시 중지")})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/unhold")
def unhold_post(ctx, u):
    accounts.unhold(ctx.admin["username"], u, ctx.arg("kind"), ctx.ip)
    return redirect(_q(u=u), {"kind": "ok", "title": "OTP 다시 사용" if ctx.arg("kind") == "otp" else "로그인 다시 허용"})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/info")
def info_post(ctx, u):
    a = accounts.get(u)
    if not a:
        raise AppError("계정이 없습니다", u, "목록을 새로 고치세요")
    err = accounts.update_info(ctx.admin["username"], u, ctx.arg("name").strip() or a["name"], ctx.arg("email").strip() or a["email"], ctx.arg("memo").strip(),
                               ctx.ip, dept_id=(ctx.arg("dept_id") or None) if "dept_id" in ctx.form else accounts.KEEP)
    if err:
        return redirect(_q(u=u), {"kind": "warn", "title": "저장했지만 서버 계정 설명(이름,부서)에 반영하지 못했습니다", "cause": err,
                                  "fix": "서버에서 systemctl status vpn-otp-helper 를 확인한 뒤 vpn-otp-ctl apply 로 다시 맞추세요"})
    return redirect(_q(u=u), {"kind": "ok", "title": "기본 정보를 저장했습니다"})


@route("POST", r"/admin/accounts/([a-z0-9._-]+)/delete")
def delete_post(ctx, u):
    accounts.delete(ctx.admin["username"], u, ctx.arg("confirm").strip(), ctx.ip)
    return redirect("/admin/accounts", {"kind": "ok", "title": "계정을 지웠습니다", "fix": "기록은 보관 기간 동안만 남고 기간이 지나면 자동으로 지워집니다"})


# ---- 파일로 추가 -------------------------------------------------------------------
GATE = [("양식 내려받기", 1), ("파일 불러오기", 2), ("목록 확인", 3), ("최종 등록", 4)]


def gate(now):
    return '<ol class="gate gate-row" aria-label="진행 단계">%s</ol>' % "".join(
        '<li class="%s"><span class="gate-n" aria-hidden="true">%d</span><strong>%s</strong></li>' % (
            "gate-done" if n < now else ("gate-now" if n == now else ""), n, e(t)) for t, n in GATE)


@route("GET", r"/admin/import")
def import_page(ctx):
    main = ('<p class="crumb"><a href="/admin/accounts">계정 관리</a></p>%s<p class="sub">양식에 여러 명을 채워 올리면, 내용을 확인한 목록을 보여 주고 \'최종 등록\'을 누를 때 계정을 만듭니다.</p>%s'
            '<div class="split2"><section class="panel"><h2>1. 양식 내려받기</h2><p>머리글(계정, 이름, 메일, 부서, 메모)만 있는 빈 양식입니다.</p>'
            '<div class="actions"><a class="btn-quiet" href="/admin/import/template.xlsx"%s>%s엑셀 양식 (.xlsx)</a><a class="btn-quiet" href="/admin/import/template.txt"%s>%s텍스트 양식 (.txt)</a></div></section>'
            '<section class="panel"><h2>2. 파일 불러오기</h2><p>채운 파일을 고른 뒤 불러오기를 누르세요. 이 단계에서는 아직 계정을 만들지 않습니다.</p>'
            '<form class="upload-row" method="post" action="/admin/import" enctype="multipart/form-data">%s<input type="hidden" name="back" value="/admin/import">'
            '<label class="file-pick"%s><span>%s파일 선택</span><input type="file" name="file" accept=".xlsx,.txt,.csv" required></label>'
            '<button class="btn" type="submit"%s>불러오기</button></form>'
            '<p class="small muted purge-note"%s>올린 파일은 서버에 저장하지 않고 바로 읽은 뒤 버립니다. 읽은 목록은 등록이 끝나고 30분 뒤나 불러온 뒤 30분이 지나면 지웁니다.</p></section></div>'
            '<section class="panel"%s><h2>작성 규칙</h2><ul class="rules"><li>첫 줄은 머리글 <b>계정, 이름, 메일, 부서, 메모</b> 그대로 두고 둘째 줄부터 한 명씩 채웁니다. 부서·메모는 비워도 됩니다.</li>'
            '<li>부서는 조직도의 부서 이름 그대로 넣습니다. 조직도에 없는 이름이면 최상위에 새 부서로 만듭니다 (확인 화면에 \'확인 필요\'로 표시).</li>'
            '<li>엑셀(.xlsx) 또는 텍스트(.txt, .csv). 텍스트는 탭이나 쉼표로 나누고 UTF-8 또는 한글 윈도우 기본(CP949)으로 저장합니다.</li>'
            '<li>한 번에 500명까지, 파일 크기 2MB 까지 올릴 수 있습니다. 엑셀 97-2003(.xls)은 .xlsx 로 다시 저장하세요.</li>'
            '<li>계정은 영문 소문자로 시작해 2~32자(소문자·숫자·. _ -). 메일은 허용 도메인 안의 주소만 됩니다.</li></ul></section>') % (
        h1("파일로 계정 추가"), gate(2), h("btn_tpl_xlsx", "1. 양식"), icons.UPLOAD, h("btn_tpl_txt", "1. 양식"), icons.UPLOAD, ctx.csrf_input(),
        h("file_pick", "2. 불러오기"), icons.UPLOAD, h("btn_load", "2. 불러오기"), h("import_purge", "2. 불러오기"), h("h2_rules", "규칙"))
    return page(ctx, "파일로 계정 추가", "accounts", main, "page_import")


@route("GET", r"/admin/import/template\.(xlsx|txt)")
def template(ctx, ext):
    if ext == "xlsx":
        return Resp(importer.template_xlsx(), 200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers=[("Content-Disposition", "attachment; filename=vpn-accounts-template.xlsx")])
    return Resp(importer.template_txt().encode("utf-8-sig"), 200, "text/plain; charset=utf-8",
                headers=[("Content-Disposition", "attachment; filename=vpn-accounts-template.txt")])


@route("POST", r"/admin/import")
def import_post(ctx):
    f = ctx.files.get("file")
    if not f or not f[1]:
        raise AppError("파일을 고르세요", "올린 파일이 없습니다", "'파일 선택'으로 채운 양식을 고르세요")
    bid = accounts.import_check(ctx.admin["id"], f[0], f[1])
    return redirect("/admin/import/" + bid)


@route("GET", r"/admin/import/([A-Za-z0-9_-]{8,20})")
def import_view(ctx, bid):
    b = accounts.import_get(bid, ctx.admin["id"])
    if not b:
        return redirect("/admin/import", {"kind": "bad", "title": "불러온 목록이 없습니다", "cause": "30분이 지나 지워졌거나 다른 관리자의 목록입니다", "fix": "파일을 다시 불러오세요"})
    rows = b["rows"]
    if b["result"] is not None:
        return import_result(ctx, b)
    cnt = {k: sum(1 for r in rows if r["state"] == k) for k in ("ok", "warn", "bad")}
    trs = []
    for r in rows:
        issues = "".join('<div class="issue"><span class="%s">%s</span> %s</div>' % ("t-bad" if r["state"] == "bad" else "t-warn", e(t), e(d)) for t, d in r["problems"]) or '<span class="muted">-</span>'
        trs.append((' class="st-%s"' % r["state"], [
            ("", '<input type="checkbox" name="line" value="%d"%s%s aria-label="%d번째 줄 등록">' % (r["line"], " checked" if r["state"] != "bad" else "", " disabled" if r["state"] == "bad" else "", r["line"])),
            (' class="num"', str(r["line"])), (' class="id"', e(ctx.m("id", r["username"]) if r["username"] else "")), ("", e(ctx.m("name", r["name"]))),
            ("", e(ctx.m("mail", r["email"]))), ("", e(r.get("dept", ""))), ("", e(r["memo"])), ("", chip({"ok": "good", "warn": "warn", "bad": "bad"}[r["state"]], {"ok": "등록 가능", "warn": "확인 필요", "bad": "등록 불가"}[r["state"]])),
            (' class="detail"', issues)]))
    stats = '<section class="stats" aria-label="요약">%s%s%s%s</section>' % (
        stat("불러온 줄", len(rows), b["filename"], icons.STAT_USERS, "tile_rows"), stat("등록 가능", cnt["ok"], "기본 체크", icons.STAT_KEY, "tile_ok"),
        stat("확인 필요", cnt["warn"], "원인 보고 판단", icons.STAT_ALERT, "tile_warn"), stat("등록 불가", cnt["bad"], "파일 고쳐 다시", icons.STAT_MAIL, "tile_bad"))
    main = ('<p class="crumb"><a href="/admin/accounts">계정 관리</a> / <a href="/admin/import">파일로 추가</a></p>%s%s'
            '<div class="head"><p class="sub file-line"><b>%s</b>, %s 불러옴. 체크한 줄만 등록합니다.</p><div class="actions"><a class="btn-quiet" href="/admin/import"%s>다른 파일 불러오기</a></div></div>%s'
            '<form method="post" action="/admin/import/%s">%s<input type="hidden" name="back" value="/admin/import/%s">'
            '<div class="list-tools"><input type="search" data-filter="#imp-table" placeholder="계정·이름·메일로 찾기" aria-label="목록 검색"%s>'
            '<label class="check"%s><input type="checkbox" class="js-checkall" data-target="#imp-table" checked> 등록 가능한 줄 모두 선택</label></div>'
            '%s<div class="final-bar"><p>체크한 줄만 계정을 만들고, 줄마다 자동 로그인 확인 후 OTP 등록 메일을 보냅니다. 같은 목록은 두 번 등록할 수 없습니다.</p>'
            '<button class="btn btn-lg js-once" type="submit"%s>최종 등록</button></div></form>') % (
        h1("파일로 계정 추가: 목록 확인"), gate(3), e(b["filename"]), e(b["created"][5:16]), h("btn_other_file", "목록"), stats, e(bid), ctx.csrf_input(), e(bid),
        h("import_search", "목록"), h("chk_all", "목록"),
        table(["선택", "줄", "계정", "이름", "메일", "부서", "메모", "확인", "원인·조치"], trs, cls="import", th_keys={"선택": "th_pick", "확인": "th_check"}, group="목록", tid="imp-table"),
        h("btn_final", "등록"))
    return page(ctx, "파일로 계정 추가", "accounts", main, "page_import")


@route("POST", r"/admin/import/([A-Za-z0-9_-]{8,20})")
def import_final(ctx, bid):
    accounts.import_final(bid, ctx.admin, ctx.args("line"), ctx.ip)
    return redirect("/admin/import/" + bid)


def import_result(ctx, b):
    res = b["result"]
    trs = []
    for r in res:
        steps = {n: (st, d) for n, st, d in r.get("steps", [])}
        auto = steps.get("자동 로그인 확인")
        mail = steps.get("OTP 등록 메일")
        trs.append([(' class="num"', str(r["line"])), (' class="id"', e(ctx.m("id", r["username"]))), ("", e(ctx.m("name", r["name"]))),
                    ("", chip({"ok": "good", "attn": "warn", "fail": "bad"}[r["state"]], {"ok": "완료", "attn": "확인 필요", "fail": "생성 실패"}[r["state"]])),
                    ("", chip("good" if auto and auto[0] == "good" else "bad", "성공" if auto and auto[0] == "good" else "실패") + ("" if not auto or auto[0] == "good" else '<div class="small">%s</div>' % e(auto[1])) if auto else "-"),
                    ("", chip("good" if mail and mail[0] == "good" else "bad", "발송" if mail and mail[0] == "good" else "실패") + ("" if not mail or mail[0] == "good" else '<div class="small">%s</div>' % e(mail[1])) if mail else "-"),
                    (' class="detail"', e(r.get("cause", "")) + ('<div class="small muted">%s</div>' % e(r.get("fix", "")) if r.get("fix") else ""))])
    n_done = sum(1 for r in res if r["state"] != "fail")
    stats = '<section class="stats" aria-label="요약">%s%s%s%s</section>' % (
        stat("등록 요청", len(res), "체크한 줄", icons.STAT_USERS, "tile_req"), stat("생성 완료", n_done, "계정·OTP 발급", icons.STAT_KEY, "tile_done"),
        stat("생성 실패", len(res) - n_done, "원인 확인", icons.STAT_ALERT, "tile_fail_create"), stat("확인 필요", sum(1 for r in res if r["state"] == "attn"), "로그인 확인·메일 실패", icons.STAT_MAIL, "tile_attn"))
    main = ('<p class="crumb"><a href="/admin/accounts">계정 관리</a></p>%s%s<div class="head"><p class="sub file-line"><b>%s</b>, %s 등록.</p>'
            '<div class="actions"><a class="btn-quiet" href="/admin/accounts"%s>계정 관리로</a><a class="btn" href="/admin/import"%s>새 파일 불러오기</a></div></div>'
            '<div class="note note-ok" role="status"%s>올린 파일은 서버에 저장하지 않았고, 이 결과 목록도 30분 뒤 지웁니다. 기록 &gt; 변경 이력에는 건수만 남습니다.</div>%s'
            '<div class="list-tools"><input type="search" data-filter="#res-table" placeholder="계정·이름으로 찾기" aria-label="결과 검색"%s></div>%s') % (
        h1("파일로 계정 추가: 등록 결과"), gate(5), e(b["filename"]), e((b["done"] or "")[5:16]), h("btn_back_accounts", "결과"), h("btn_new_file", "결과"),
        h("import_purge", "결과"), stats, h("result_search", "결과"),
        table(["줄", "계정", "이름", "결과", "자동 로그인 확인", "메일 발송", "원인·조치"], trs, th_keys={"자동 로그인 확인": "th_r_auto", "메일 발송": "th_r_mail"}, group="결과", tid="res-table"))
    return page(ctx, "등록 결과", "accounts", main, "page_import_result")
