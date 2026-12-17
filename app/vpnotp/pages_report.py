"""설정 > 월간 접속 이력: 자동 발송 켜기·끄기, 발송 제외, 재발송, 미리보기, 공휴일·회사 휴무일."""
import datetime

from . import accounts, holidays, org, reports, services, store, util
from .errors import AppError
from .pages_settings import num, save_settings, shead
from .ui import chip, dialog, field, h, inp, note, page, sel, table
from .util import e
from .web import redirect, route

BACK = "/admin/settings/report"


def _run_line(info):
    if not info:
        return ""
    u, hd = info.get("totals", {}).get("user", {}), info.get("totals", {}).get("head", {})
    return "보냄 %d · 실패 %d · 차단(정책) %d · 부서장 %d (마지막 %s, %s)" % (
        u.get("sent", 0), u.get("failed", 0), u.get("blocked", 0), hd.get("sent", 0), util.short_ts(info.get("ts")), info.get("by", ""))


def _picker(ctx, accts, ids, mode):
    """계정 고르는 표. mode: exclude(체크) | resend(기록 대상 라디오 + 받는 사람 체크)"""
    rows = []
    for a in accts:
        dn = ids[a["dept_id"]]["name"] if a["dept_id"] in ids else ""
        key = ' data-key="%s"' % e("%s %s" % (a["username"], dn))
        tried = "있음 (%s)" % a["first_vpn_at"][:10] if a["first_vpn_at"] else "없음"
        if mode == "exclude":
            cells = [("", '<input type="checkbox" name="u" value="%s" aria-label="발송 제외에 넣기">' % e(a["username"]))]
        else:
            cells = [("", '<input type="radio" name="subject" value="%s" aria-label="이 사람의 기록">' % e(a["username"])),
                     ("", '<input type="checkbox" name="to" value="%s" aria-label="받는 사람">' % e(a["username"]))]
        cells += [(' class="id"', e(ctx.m("id", a["username"]))), ("", e(ctx.m("name", a["name"]))), ("", e(dn or "-")),
                  ("", e(ctx.m("mail", a["email"]))), (' class="num small"', e(tried))]
        rows.append((key, cells))
    head = (["제외"] if mode == "exclude" else ["기록 대상", "받는 사람"]) + ["계정", "이름", "부서", "메일", "VPN 접속 시도"]
    tid = "pick-" + mode
    return table(head, rows, cls="mini pick", tid=tid, th_keys={"기록 대상": "th_rs_subject", "받는 사람": "th_rs_to", "VPN 접속 시도": "th_rs_tried"},
                 group="재발송" if mode != "exclude" else "발송 제외")


@route("GET", r"/admin/settings/report")
def report_page(ctx):
    s = store.settings_all()
    st = reports.state()
    ids, _ = org.tree()
    accts = accounts.all_accounts()
    recips = reports.recipients()
    excl = reports.excluded()
    heads = reports.head_accounts()
    never = reports.never_tried()
    hol = reports.holiday_set()
    # ---- 1. 자동 발송 ----
    v = st["covers"]
    at = st["at"]
    state_txt = {
        "sent": ("good", "%s분 보냄" % reports.ym_label(v), _run_line(st["info"])),
        "off": ("", "꺼짐", "켜면 다음 달 첫 평일부터 보냅니다. 이번 달 발송일(%s)이 지나지 않았으면 이번 달부터." % reports.day_label(at.date())),
        "late": ("warn", "이번 달은 건너뜀", "켠 시각(%s)이 이번 달 발송 시각(%s %02d:00)보다 늦어 다음 달부터 보냅니다. 이번 달분이 필요하면 '지금 보내기'를 쓰세요." % (
            util.short_ts(s.get("report_since")), reports.day_label(at.date()), at.hour)),
        "wait": ("ink", "보낼 예정", "%s %02d:00 에 %s분을 보냅니다" % (reports.day_label(at.date()), at.hour, reports.ym_label(v))),
        "due": ("warn", "보낼 차례", "발송 시각이 지났습니다. 업무 시간(%02d~18시) 안이면 1분 안에 보냅니다." % at.hour),
    }[st["state"]]
    nxt = st["next"]
    nxt_txt = "%s %02d:00 · %s분" % (reports.day_label(nxt[0].date()), nxt[0].hour, reports.ym_label(nxt[1])) if nxt else "-"
    hours = [(x, "%02d:00" % x) for x in range(8, 18)]
    sw = '<label class="switch"%s><input type="checkbox" name="report_on" value="1"%s><span class="switch-ui" aria-hidden="true"></span><span>자동 발송 %s</span></label>' % (
        h("sw_report_on", "자동 발송"), " checked" if s.get("report_on") else "", "켜짐" if s.get("report_on") else "꺼짐")
    auto = ('<section class="panel"><h2 id="auto">자동 발송</h2><p class="sub">매월 주말·공휴일·회사 휴무일이 아닌 첫 평일에, 지난달 VPN 접속 이력을 표로 만들어 각자 등록된 메일로 보냅니다. '
            '밑에는 최근 1년 월별 이력(년·월 구분)을 붙이고, 1년이 안 되면 기록이 있는 달부터 보여 줍니다.</p>'
            '<form class="stack form-wide" method="post" action="/admin/settings/report">%s<input type="hidden" name="section" value="auto"><input type="hidden" name="back" value="/admin/settings/report#auto">'
            '%s<div class="row2">%s<div%s>%s</div></div>'
            '<div class="actions"><button class="btn" type="submit"%s>자동 발송 저장</button></div></form>'
            '<dl class="facts facts-tight wide"%s><div><dt>이번 달</dt><dd>%s %s</dd></div><div><dt>다음 발송</dt><dd>%s</dd></div>'
            '<div><dt>받는 사람</dt><dd><b>%d명</b> (VPN 접속 시도가 한 번이라도 있는 계정) · 발송 제외 %d명 · 시도 없음 %d명</dd></div>'
            '<div><dt>부서장</dt><dd>%s</dd></div><div><dt%s>공휴일 맞춤</dt><dd>%s</dd></div></dl>%s</section>') % (
        ctx.csrf_input(), sw,
        field("보내는 시각 (첫 평일)", sel("report_hour", hours, s.get("report_hour") or 9), "f_report_hour", "자동 발송",
              hint="이 시각부터 18시 전까지 보냅니다. 서버가 꺼져 있었으면 그달 안에 켜졌을 때 보냅니다"),
        h("chk_report_heads", "자동 발송"), '<label class="check"><input type="checkbox" name="report_heads" value="1"%s> 부서장에게 부서(아래 부서 포함) 이력 메일도 보내기</label>' % (
            " checked" if s.get("report_heads") else ""),
        h("btn_save_report", "자동 발송"), h("report_status", "자동 발송"), chip(state_txt[0], state_txt[1]), e(state_txt[2]), e(nxt_txt),
        len(recips), len(excl), len(never),
        e("%d명 (%s)" % (len(heads), ", ".join(ctx.m("id", x["username"]) for x in heads[:8]) + (" 외" if len(heads) > 8 else "")) if heads else
          "없음 · 계정 관리 > 조직도에서 부서장을 정하세요") + ("" if s.get("report_heads") else " · 부서장 메일 꺼짐"),
        h("hol_presync", "자동 발송"), presync_text(st),
        ('<div class="actions mail-tools"><a class="btn-quiet" href="%s?dlg=send"%s>지금 보내기 (%s분)</a>%s</div>') % (
            BACK, h("btn_report_now", "자동 발송"), e(reports.ym_label(v)),
            ('<form method="post" action="/admin/settings/report/send" class="inline">%s<input type="hidden" name="only_failed" value="1"><input type="hidden" name="back" value="/admin/settings/report">'
             '<button class="btn-quiet" type="submit"%s>실패한 사람만 다시 보내기</button></form>') % (ctx.csrf_input(), h("btn_report_retry", "자동 발송"))
            if st["info"] and (st["info"]["totals"]["user"].get("failed") or st["info"]["totals"]["user"].get("blocked") or
                               st["info"]["totals"]["head"].get("failed")) else ""))
    # ---- 2. 발송 제외 ----
    chips = "".join(('<form method="post" action="/admin/settings/report/exclude" class="inline">%s<input type="hidden" name="act" value="remove"><input type="hidden" name="back" value="/admin/settings/report#exclude">'
                     '<input type="hidden" name="u" value="%s"><span class="chip chip-x"><span class="id">%s</span> %s'
                     '<button type="submit" class="chip-del" aria-label="발송 제외에서 빼기" title="발송 제외에서 빼기">×</button></span></form>') % (
        ctx.csrf_input(), e(a["username"]), e(ctx.m("id", a["username"])), e(ctx.m("name", a["name"]))) for a in excl) or '<span class="muted">없음</span>'
    cand = [a for a in accts if not a["report_exclude"]]
    excl_html = ('<section class="panel"><h2 id="exclude">발송 제외</h2><p class="sub">여기 넣은 사람에게는 월간 이력 메일(부서장 메일 포함)을 보내지 않습니다. 그 사람의 기록은 부서장 메일과 부서장 화면에는 그대로 나옵니다.</p>'
                 '<div class="excl-chips"%s>%s</div>'
                 '<details class="org-more"%s><summary>계정 목록에서 골라 제외에 넣기 (%d명)</summary>'
                 '<form method="post" action="/admin/settings/report/exclude" class="stack">%s<input type="hidden" name="act" value="add"><input type="hidden" name="back" value="/admin/settings/report#exclude">'
                 '<div class="list-tools"><input type="search" data-filter="#pick-exclude" placeholder="계정·부서로 찾기" aria-label="계정 찾기"><span class="muted" data-filter-count="#pick-exclude"></span></div>'
                 '%s<div class="actions"><button class="btn" type="submit"%s>고른 사람 발송 제외</button></div></form></details></section>') % (
        h("excl_list", "발송 제외"), chips, h("excl_pick", "발송 제외"), len(cand), ctx.csrf_input(), _picker(ctx, cand, ids, "exclude"), h("btn_excl_add", "발송 제외"))
    # ---- 3. 재발송 ----
    months = [(m, reports.ym_label(m) + (" (지금까지)" if i == 0 else "")) for i, m in enumerate(reports.months_for_resend())]
    can_unmask = ctx.role in services.UNMASK_ROLES or ctx.unmasked
    resend = ('<section class="panel"><h2 id="resend">재발송</h2><p class="sub">한 사람의 접속 이력을 계정 목록에 있는 여러 사람에게 보냅니다 (본인에게 다시 보낼 때도 씀). '
              '누가 누구의 기록을 누구에게 보냈는지 사유와 함께 기록 &gt; 열람·다운로드에 남습니다.</p>'
              '<form method="post" action="/admin/settings/report/resend" class="stack">%s<input type="hidden" name="back" value="/admin/settings/report#resend">'
              '<div class="list-tools"><input type="search" data-filter="#pick-resend" placeholder="계정·부서로 찾기" aria-label="계정 찾기"><span class="muted" data-filter-count="#pick-resend"></span></div>'
              '%s<div class="row3">%s%s<div%s>%s</div></div>'
              '<div class="actions"><button class="btn-quiet" type="submit" formaction="/admin/settings/report/preview"%s>미리보기</button>'
              '<button class="btn" type="submit"%s>재발송</button></div></form></section>') % (
        ctx.csrf_input(), _picker(ctx, accts, ids, "resend"),
        field("보낼 달", sel("month", months, reports.add_months(reports.ym(util.now()), -1)), "f_rs_month", "재발송"),
        field("사유 (필수, 기록에 남음)", inp("reason", "", maxlength="200", placeholder="예: 본인이 메일을 못 받아 재요청 (#3021)"), "f_rs_reason", "재발송"),
        h("chk_rs_mask", "재발송"), '<label class="check"><input type="checkbox" name="mask_ip" value="1" checked%s> 접속 IP 가운데 가리기%s</label>' % (
            "" if can_unmask else " disabled", "" if can_unmask else " (운영자는 승인 없이 끌 수 없음)") + (
            "" if can_unmask else '<input type="hidden" name="mask_ip" value="1">'),
        h("btn_rs_preview", "재발송"), h("btn_rs_send", "재발송"))
    # ---- 4. 공휴일·휴무일 ----
    holi = holiday_panel(ctx)
    main = shead(ctx, "report") + auto + excl_html + resend + holi
    overlay = send_dialog(ctx, st, recips, heads, s) if ctx.arg("dlg") == "send" else ""
    if ctx.unmasked:
        services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "목록 열람", [a["username"] for a in accts], False, "설정 > 월간 접속 이력")
    return page(ctx, "설정 · 월간 접속 이력", "settings", main, "page_report", overlay)


def send_dialog(ctx, st, recips, heads, s):
    v = st["covers"]
    done = st["info"]
    inner = ('<form method="post" action="/admin/settings/report/send" class="stack">%s<input type="hidden" name="back" value="/admin/settings/report?dlg=send">'
             '<p class="hint"><b>%s분</b> VPN 접속 이력을 지금 보냅니다. 받는 사람 <b>%d명</b>%s. 이미 이번 달분을 받은 사람은 건너뜁니다. '
             '메일은 되돌릴 수 없으니 받는 사람 수를 확인하세요.</p>%s'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn js-once" type="submit"%s>지금 보내기</button></div></form>') % (
        ctx.csrf_input(), e(reports.ym_label(v)), len(recips), (" · 부서장 %d명" % len(heads)) if s.get("report_heads") else "",
        note("warn", "이번 달분은 이미 보냈습니다", body=" " + e(_run_line(done)) + " · 다시 눌러도 받은 사람에게는 또 보내지 않습니다.") if done else "",
        BACK, h("btn_report_go", "실행"))
    return dialog("dlg_report_send", "지금 보내기", inner, BACK)


@route("POST", r"/admin/settings/report")
def report_post(ctx):
    cur = store.settings_all()
    on = ctx.arg("report_on") == "1"
    new = {"report_on": on, "report_hour": num(ctx, "report_hour", 8, 17, "보내는 시각"), "report_heads": ctx.arg("report_heads") == "1"}
    if on and not cur.get("report_on"):
        new["report_since"] = util.ts()
    changed = save_settings(ctx, "월간 접속 이력", new)
    st = reports.state()
    fix = "다음 발송: %s" % ("%s %02d:00 · %s분" % (reports.day_label(st["next"][0].date()), st["next"][0].hour, reports.ym_label(st["next"][1])) if st["next"] else "-")
    if st["state"] == "wait":
        fix = "이번 달 발송: %s %02d:00 · %s분" % (reports.day_label(st["at"].date()), st["at"].hour, reports.ym_label(st["covers"]))
    if not on:
        fix = "자동 발송 꺼짐. 켜기 전까지 보내지 않습니다"
    return redirect(BACK, {"kind": "ok", "title": "자동 발송 저장했습니다" if changed else "자동 발송: 바뀐 값이 없습니다", "fix": fix})


@route("POST", r"/admin/settings/report/send")
def report_send(ctx):
    v = reports.add_months(reports.ym(util.now()), -1)
    info = reports.send_month(v, ctx.admin["username"], ctx.ip, only_failed=ctx.arg("only_failed") == "1")
    u, hd = info["user"], info["head"]
    bad = u["failed"] + u["blocked"] + hd["failed"] + hd["blocked"]
    return redirect(BACK, {"kind": "warn" if bad else "ok", "title": "%s분 접속 이력을 보냈습니다" % reports.ym_label(v),
                           "cause": "실패·차단 %d통: 기록 > 메일 발송에서 원인을 보세요" % bad if bad else "",
                           "fix": "사용자 보냄 %d · 실패 %d · 차단 %d · 건너뜀(이미 받음) %d / 부서장 보냄 %d · 실패 %d" % (
                               u["sent"], u["failed"], u["blocked"], u["skipped"], hd["sent"], hd["failed"])})


@route("POST", r"/admin/settings/report/exclude")
def report_exclude(ctx):
    act = ctx.arg("act")
    users = [u for u in (ctx.args("u") or [ctx.arg("u")]) if u]
    if not users:
        raise AppError("고른 사람이 없습니다", "", "표에서 사람을 체크하세요")
    val = 1 if act == "add" else 0
    n = 0
    for u in users:
        a = accounts.get(u)
        if not a:
            continue
        if (a["report_exclude"] or 0) != val:
            store.x("UPDATE accounts SET report_exclude=? WHERE username=?", (val, u))
            store.log("change", "월간 메일 발송 제외" if val else "월간 메일 발송 제외 뺌", actor=ctx.admin["username"], ip=ctx.ip, target=u,
                      detail={"category": "계정", "from": "받음" if val else "제외", "to": "제외" if val else "받음"})
            n += 1
    return redirect(BACK + "#exclude", {"kind": "ok", "title": ("%d명을 발송 제외에 넣었습니다" if val else "%d명을 발송 제외에서 뺐습니다") % n})


@route("POST", r"/admin/settings/report/resend")
def report_resend(ctx):
    res = reports.resend(ctx.admin, ctx.sess["sid_hash"][:16], ctx.unmasked, ctx.arg("subject"), ctx.arg("month"), ctx.args("to"),
                         ctx.arg("reason"), ctx.arg("mask_ip") == "1", ctx.ip)
    ok = sum(1 for _, r in res if r["result"] == "sent")
    bad = [(u, r) for u, r in res if r["result"] != "sent"]
    if bad:
        return redirect(BACK + "#resend", {"kind": "warn", "title": "%d명 중 %d명에게 보냈습니다" % (len(res), ok),
                                           "cause": " / ".join("%s: %s" % (ctx.m("id", u), ctx.mt(r["cause"])) for u, r in bad[:5]),
                                           "fix": bad[0][1].get("fix") or "기록 > 메일 발송에서 원인을 보세요"})
    return redirect(BACK + "#resend", {"kind": "ok", "title": "%d명에게 접속 이력을 다시 보냈습니다" % ok,
                                       "fix": "누가 누구의 기록을 누구에게 보냈는지 기록 > 열람·다운로드에 남았습니다"})


@route("POST", r"/admin/settings/report/preview")
def report_preview(ctx):
    u = ctx.arg("subject").strip()
    a = accounts.get(u)
    if not a:
        raise AppError("미리볼 사람을 고르세요", "표에서 '기록 대상'을 하나 고르세요", "")
    v = ctx.arg("month")
    if v not in reports.months_for_resend():
        raise AppError("보낼 달이 맞지 않습니다", v, "최근 1년 안의 달을 고르세요")
    mask_ip = ctx.arg("mask_ip") == "1" or not (ctx.role in services.UNMASK_ROLES or ctx.unmasked)
    subject, text, html_ = reports.render_user(a, v, mask_ip=mask_ip)
    services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "접속 이력 미리보기", [u], mask_ip, "설정 > 월간 접속 이력 > 미리보기 (%s)" % reports.ym_label(v))
    body = html_.split('<div style=', 1)[1] if '<div style=' in html_ else html_
    body = '<div style=' + body.rsplit("</body>", 1)[0]
    main = shead(ctx, "report") + ('<p class="crumb"><a href="%s#resend">월간 접속 이력</a> / 미리보기</p>'
                                   '<section class="panel mail-preview"%s><div class="panel-head"><h2>%s</h2><span class="muted small">받는 사람에게는 이 모양으로 갑니다 (메일 프로그램에 따라 조금 다름)</span></div>'
                                   '<div class="mail-body">%s</div></section>') % (BACK, h("mail_preview", "미리보기"), e(subject), body)
    return page(ctx, "설정 · 월간 접속 이력 미리보기", "settings", main, "page_report")


SRC_CHIP = {"계산": ("", "계산"), "공식": ("good", "공식"), "직접": ("ink", "직접 넣음")}


def presync_text(st):
    """발송 전 공휴일 자동 맞춤: 언제 하고, 마지막 결과는 어땠는지 (HTML)"""
    src = "특일 정보(공식 자료)" if holidays.api_key() else "규칙 계산 (특일 정보 인증키를 넣으면 공식 자료)"
    nxt = st["presync_next"]
    head = "자동 · 매월 말일과 발송 직전, 매일 03:00 · %s · 다음 말일 맞춤 %s" % (src, reports.day_label(nxt))
    ls = st.get("presync_last")
    if not ls:
        return e(head + " · 아직 한 적 없음")
    if ls["ok"]:
        last = "마지막 %s (%s, %s분 발송일): %s" % (util.short_ts(ls["ts"]), ls["stage"], reports.ym_label(ls["target"]),
                                               ", ".join("%s년 %s" % (y, holidays.STATUS_LABEL.get(v, v)) for y, v in ls.get("status", {}).items()))
        return e(head) + "<br>" + chip("good", "맞춤") + e(last)
    return e(head) + "<br>" + chip("bad", "실패") + e("마지막 %s (%s): %s · %s → 가지고 있던 공휴일로 계속하고 1시간 뒤 다시 합니다" % (
        util.short_ts(ls["ts"]), ls["stage"], ls["error"], ls["cause"]))


def holiday_panel(ctx):
    now = util.now()
    holidays.ensure_years(now)
    y = now.year
    status = {yy: holidays.year_row(yy) for yy in (y, y + 1)}
    cards = []
    for yy, r in status.items():
        st = r["status"] if r else "없음"
        kind = {"계산": "warn", "공식": "good", "확인": "good"}.get(st, "bad")
        btns = ""
        if st == "계산":
            btns += ('<form method="post" action="/admin/settings/report/holiday/year" class="inline">%s<input type="hidden" name="back" value="%s#holiday">'
                     '<input type="hidden" name="year" value="%d"><button class="btn btn-sm" type="submit" name="act" value="confirm"%s>확인함</button></form>') % (
                ctx.csrf_input(), BACK, yy, h("btn_hol_confirm", "공휴일"))
        btns += ('<form method="post" action="/admin/settings/report/holiday/year" class="inline">%s<input type="hidden" name="back" value="%s#holiday">'
                 '<input type="hidden" name="year" value="%d"><button class="btn-quiet btn-sm" type="submit" name="act" value="recompute"%s>다시 계산</button></form>') % (
            ctx.csrf_input(), BACK, yy, h("btn_hol_recompute", "공휴일"))
        n = store.q1("SELECT COUNT(*) n FROM holidays WHERE day LIKE ? AND COALESCE(off,0)=0", ("%d-%%" % yy,))["n"]
        cards.append('<div class="year-card is-%s"%s><div class="year-top"><b>%d년</b>%s<span class="muted small">쉬는 날 %d일</span></div>'
                     '<p class="small muted">%s%s</p><div class="acts-cell">%s</div></div>' % (
                         kind, h("hol_year", "공휴일"), yy, chip(kind, holidays.STATUS_LABEL.get(st, "자료 없음")), n,
                         e(r["note"] if r else ""), " · %s %s" % (e(util.short_ts(r["updated_at"])), e(r["updated_by"] or "")) if r else "", btns))
    warn = "".join(note("bad" if lv == "bad" else "warn", t, c, f) for lv, t, c, f in holidays.warnings(now))
    hrows = store.q("SELECT * FROM holidays WHERE day>=? AND day<? ORDER BY day", (now.strftime("%Y-%m-01"), "%d-01-01" % (y + 2)))
    trs = []
    for r in hrows:
        d = datetime.date.fromisoformat(r["day"])
        src = r["source"] or "직접"
        yst = status.get(d.year)
        need = src == "계산" and yst and yst["status"] == "계산"
        act = "지우기" if src == "직접" else ("빼기" if not r["off"] else "다시 넣기")
        ck, cl = SRC_CHIP.get(src, ("", src))
        trs.append((' class="is-off"' if r["off"] else "", [
            (' class="num"', e(reports.day_label(d))), ("", e(r["name"])), ("", chip(ck, cl) + (chip("warn", "확인 필요") if need else "")),
            ("", chip("", "빠짐 (평일로 셈)") if r["off"] else (chip("warn", "주말") if d.weekday() >= 5 else chip("good", "쉬는 날"))),
            (' class="acts-cell"', ('<form method="post" action="/admin/settings/report/holiday" class="inline">%s<input type="hidden" name="act" value="%s">'
                                    '<input type="hidden" name="back" value="%s#holiday"><input type="hidden" name="day" value="%s">'
                                    '<button type="submit" class="btn-quiet btn-sm">%s</button></form>') % (
                ctx.csrf_input(), {"빼기": "off", "다시 넣기": "on", "지우기": "delete"}[act], BACK, e(r["day"]), act))]))
    firsts = []
    for at_, cov in reports.upcoming(12):
        d = at_.date()
        moved = d.day != 1
        firsts.append('<li%s><b>%d월</b> %s%s</li>' % (' class="moved"' if moved else "", d.month, e(reports.day_label(d)[5:]),
                                                         ' <span class="muted small">(1일이 %s)</span>' % ("주말" if datetime.date(d.year, d.month, 1).weekday() >= 5 else "공휴일") if moved else ""))
    ls = holidays.last_sync()
    has_key = bool(holidays.api_key())
    if ls:
        sync_line = ("마지막 가져오기 %s · 성공 · %s" % (util.short_ts(ls["ts"]), " · ".join("%s년 %d일%s" % (yy, v["n"], "" if v["applied"] else " (발표 전이라 안 바꿈)")
                                                                                   for yy, v in sorted(ls["years"].items()))) if ls["ok"] else
                     "마지막 가져오기 %s · 실패: %s (%s)" % (util.short_ts(ls["ts"]), ls["error"], ls["cause"]))
    else:
        sync_line = "아직 가져온 적 없음"
    api = ('<details class="org-more"%s%s><summary>특일 정보 연동 (선택, 공식 자료 자동 반영) · %s</summary>'
           '<p class="small muted">공공데이터포털(data.go.kr)에서 \'한국천문연구원_특일 정보\' 활용 신청을 하고 받은 인증키를 넣으면, 매일 올해·내년 공휴일을 받아 계산값을 공식 자료로 바꿉니다. '
           '임시공휴일·선거일도 들어옵니다. 이 서버에서 밖(HTTPS)으로 나갈 수 있어야 합니다. 인증키는 서버 파일에만 두고 화면에 다시 보여 주지 않습니다.</p>'
           '<form method="post" action="/admin/settings/report/holiday/api" class="stack">%s<input type="hidden" name="back" value="%s#holiday">'
           '<div class="row2"><label class="field"%s><span>인증키 %s</span>%s</label>%s</div>'
           '<label class="check"><input type="checkbox" name="clear" value="1"> 인증키 지우기 (연동 끄기)</label>'
           '<p class="small muted"%s>%s</p>'
           '<div class="actions"><button class="btn-quiet" type="submit" name="act" value="save"%s>연동 저장</button>'
           '<button class="btn-quiet" type="submit" name="act" value="sync"%s%s>지금 가져오기</button></div></form></details>') % (
        h("hol_api", "공휴일"), " open" if has_key or (ls and not ls["ok"]) else "", "켜짐" if has_key else "꺼짐",
        ctx.csrf_input(), BACK, h("f_hol_key", "공휴일"), chip("good", "설정됨") if has_key else chip("", "없음"),
        inp("key", "", "password", autocomplete="off", placeholder="바꿀 때만 입력"),
        field("주소 (보통 그대로)", inp("url", store.setting("holiday_api_url") or holidays.DEFAULT_API, maxlength="300"), "f_hol_url", "공휴일"),
        h("hol_sync_line", "공휴일"), e(sync_line), h("btn_hol_api_save", "공휴일"), h("btn_hol_sync", "공휴일"), "" if has_key else " disabled")
    add = ('<form method="post" action="/admin/settings/report/holiday" class="upload-row">%s<input type="hidden" name="act" value="add"><input type="hidden" name="back" value="%s#holiday">%s%s'
           '<button class="btn-quiet" type="submit"%s>휴무일 더하기</button></form>'
           '<details class="org-more"%s><summary>여러 날 한 번에 넣기</summary><form method="post" action="/admin/settings/report/holiday" class="stack">%s'
           '<input type="hidden" name="act" value="bulk"><input type="hidden" name="back" value="%s#holiday">'
           '<textarea name="lines" rows="4" spellcheck="false" placeholder="한 줄에 하루: 날짜 이름\n2027-06-03 임시공휴일\n2027-12-31 회사 휴무일"></textarea>'
           '<div class="actions"><button class="btn-quiet" type="submit">한 번에 넣기</button></div></form></details>') % (
        ctx.csrf_input(), BACK, field("날짜", inp("day", "", "date", required="required"), "f_hol_day", "공휴일"),
        field("이름", inp("name", "", maxlength="40", required="required", placeholder="예: 창립기념일"), "f_hol_name", "공휴일"),
        h("btn_hol_add", "공휴일"), h("hol_bulk", "공휴일"), ctx.csrf_input(), BACK)
    return ('<section class="panel"><h2 id="holiday">공휴일·회사 휴무일</h2><p class="sub">첫 평일을 셀 때 빼는 날입니다. <b>손댈 일 없이 자동으로 맞춥니다</b>: '
            '매월 말일(다음 달 발송일을 정하기 전)과 발송 직전, 그리고 매일 03:00 에 올해·내년 공휴일을 다시 계산하고, 특일 정보 인증키가 있으면 공식 자료로 바꿉니다. '
            '보내기 직전에 늦게 정해진 임시공휴일이 들어오면 그날은 보내지 않고 다음 평일에 보냅니다.</p>'
            '%s<div class="year-cards">%s</div>%s<h3 class="section-sm"%s>앞으로 12개월 발송일</h3><ol class="firsts">%s</ol>%s%s</section>') % (
        warn, "".join(cards), api, h("firsts", "공휴일"), "".join(firsts), add,
        table(["날짜", "이름", "구분", "상태", ""], trs, cls="mini", th_keys={"구분": "th_hol_kind"}, group="공휴일"))


def _parse_day(v):
    v = (v or "").strip().replace(".", "-").replace("/", "-")
    try:
        return datetime.date.fromisoformat(v)
    except ValueError:
        return None


@route("POST", r"/admin/settings/report/holiday/year")
def holiday_year(ctx):
    try:
        y = int(ctx.arg("year"))
    except ValueError:
        y = 0
    now = util.now()
    if y not in (now.year, now.year + 1):
        raise AppError("고칠 수 없는 해입니다", "값: %s" % ctx.arg("year"), "올해나 내년만 고칠 수 있습니다")
    if ctx.arg("act") == "confirm":
        holidays.confirm(y, ctx.admin["username"], ctx.ip)
        return redirect(BACK + "#holiday", {"kind": "ok", "title": "%d년 공휴일을 확인함으로 바꿨습니다" % y, "fix": "임시공휴일·선거일이 새로 정해지면 아래에서 더하세요"})
    if ctx.arg("act") == "recompute":
        added, removed = holidays.recompute(y, ctx.admin["username"], ctx.ip)
        return redirect(BACK + "#holiday", {"kind": "ok", "title": "%d년 공휴일을 다시 계산했습니다" % y,
                                            "fix": "더함 %d일, 뺌 %d일. 공식 자료·직접 넣은 날·'빼기' 표시는 그대로입니다" % (added, len(removed))})
    raise AppError("알 수 없는 요청입니다", ctx.arg("act"), "")


@route("POST", r"/admin/settings/report/holiday/api")
def holiday_api(ctx):
    who = ctx.admin["username"]
    if ctx.arg("act") == "save":
        url = ctx.arg("url").strip() or holidays.DEFAULT_API
        if not url.startswith(("https://", "http://")) or any(c in url for c in " \r\n?#"):
            raise AppError("주소 형식이 맞지 않습니다", "값: %s" % url, "기본 주소 %s 를 쓰세요" % holidays.DEFAULT_API)
        extra = []
        if ctx.arg("clear") == "1":
            if holidays.api_key():
                holidays.set_api_key("")
                extra.append("특일 정보 인증키 지움 (연동 끔)")
        elif ctx.arg("key").strip():
            holidays.set_api_key(ctx.arg("key").strip())
            extra.append("특일 정보 인증키 바뀜 (값은 남기지 않음)")
        changed = save_settings(ctx, "공휴일 연동", {"holiday_api_url": url}, extra)
        if not holidays.api_key():
            return redirect(BACK + "#holiday", {"kind": "ok", "title": "저장했습니다 · 연동 꺼짐" if changed else "바뀐 값이 없습니다",
                                                "fix": "계산값과 관리자 확인으로 운영합니다"})
    res = holidays.sync(who, ctx.ip)
    store.log("web", "공휴일 가져오기", actor=who, ip=ctx.ip, result="ok" if res["ok"] else "fail",
              detail={"note": res.get("error") or ", ".join("%s년 %d일" % (y, v["n"]) for y, v in res["years"].items()), "cause": res.get("cause", "")})
    if not res["ok"]:
        return redirect(BACK + "#holiday", {"kind": "bad", "title": res["error"], "cause": res["cause"], "fix": res["fix"]})
    return redirect(BACK + "#holiday", {"kind": "ok", "title": "특일 정보에서 공휴일을 가져왔습니다",
                                        "fix": " · ".join("%s년 %d일%s" % (y, v["n"], " (더함 %d, 뺌 %d)" % (v["added"], v["removed"]) if v["applied"] else " (발표 전이라 계산값 그대로)")
                                                          for y, v in sorted(res["years"].items()))})


@route("POST", r"/admin/settings/report/holiday")
def report_holiday(ctx):
    act = ctx.arg("act")
    who = ctx.admin["username"]
    if act == "bulk":
        good, bad = [], []
        for n, line in enumerate(ctx.arg("lines").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            parts = line.replace(",", " ").replace("\t", " ").split(None, 1)
            d = _parse_day(parts[0])
            name = parts[1].strip() if len(parts) > 1 else ""
            if not d or not (1 <= len(name) <= 40):
                bad.append("%d번째 줄 '%s'" % (n, line[:30]))
            else:
                good.append((d, name))
        if bad or not good:
            raise AppError("넣지 않았습니다: 형식이 맞지 않는 줄이 있습니다", ", ".join(bad[:5]) or "넣을 줄이 없습니다", "한 줄에 '2027-06-03 임시공휴일' 처럼 날짜와 이름을 넣으세요")
        for d, name in good:
            old = store.q1("SELECT * FROM holidays WHERE day=?", (d.isoformat(),))
            store.x("INSERT INTO holidays(day, name, source, off, changed_by, changed_at) VALUES (?,?,?,0,?,?) ON CONFLICT(day) DO UPDATE SET "
                    "name=excluded.name, off=0, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
                    (d.isoformat(), name, "직접" if not old else old["source"], who, util.ts()))
        diff = "%d일 한 번에 넣음: %s" % (len(good), ", ".join("%s %s" % (d.isoformat()[5:], n) for d, n in good[:10]))
        store.log("change", "공휴일·휴무일 변경", actor=who, ip=ctx.ip, target="월간 접속 이력 발송일", detail={"category": "설정", "diff": diff})
        nxt = reports.upcoming(1)
        return redirect(BACK + "#holiday", {"kind": "ok", "title": "저장했습니다: " + diff[:200], "fix": "다음 발송일 %s" % reports.day_label(nxt[0][0].date()) if nxt else ""})
    day = ctx.arg("day").strip()
    d = _parse_day(day)
    if not d:
        raise AppError("날짜가 맞지 않습니다", "값: %s" % (day or "비어 있음"), "달력에서 날짜를 고르세요")
    day = d.isoformat()
    if act == "add":
        name = ctx.arg("name").strip()
        if not (1 <= len(name) <= 40):
            raise AppError("휴무일 이름을 넣으세요", "1~40자", "예: 창립기념일")
        old = store.q1("SELECT * FROM holidays WHERE day=?", (day,))
        if old and not old["off"]:
            raise AppError("이미 쉬는 날로 들어 있습니다", "%s %s" % (day, old["name"]), "")
        store.x("INSERT INTO holidays(day, name, source, off, changed_by, changed_at) VALUES (?,?,?,0,?,?) ON CONFLICT(day) DO UPDATE SET "
                "name=excluded.name, off=0, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
                (day, name, "직접" if not old else old["source"], who, util.ts()))
        diff = "%s %s 더함" % (reports.day_label(d), name)
    elif act in ("off", "on", "delete"):
        old = store.q1("SELECT * FROM holidays WHERE day=?", (day,))
        if not old:
            raise AppError("없는 날입니다", day, "화면을 새로 고치세요")
        if act == "delete":
            if old["source"] != "직접":
                raise AppError("계산·공식 공휴일은 지우지 않고 '빼기'로 평일로 셉니다", "다시 계산하거나 가져올 때 또 들어오기 때문입니다", "'빼기'를 누르세요")
            store.x("DELETE FROM holidays WHERE day=?", (day,))
            diff = "%s %s 지움" % (reports.day_label(d), old["name"])
        else:
            store.x("UPDATE holidays SET off=?, changed_by=?, changed_at=? WHERE day=?", (1 if act == "off" else 0, who, util.ts(), day))
            diff = "%s %s %s" % (reports.day_label(d), old["name"], "평일로 셈 (뺌)" if act == "off" else "다시 쉬는 날로")
    else:
        raise AppError("알 수 없는 요청입니다", act, "")
    store.log("change", "공휴일·휴무일 변경", actor=who, ip=ctx.ip, target="월간 접속 이력 발송일", detail={"category": "설정", "diff": diff})
    nxt = reports.upcoming(1)
    return redirect(BACK + "#holiday", {"kind": "ok", "title": "저장했습니다: " + diff,
                                        "fix": "다음 발송일 %s" % reports.day_label(nxt[0][0].date()) if nxt else ""})
