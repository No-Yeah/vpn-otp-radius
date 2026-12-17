"""화면 뼈대와 공통 조각. 캔버스 시안의 구조·클래스를 그대로 쓴다."""
import json
import re
import urllib.parse

from . import adminsvc, help_texts, icons, services
from .util import e

MENU = [("accounts", "/admin/accounts", "계정 관리", icons.NAV_USERS), ("logs", "/admin/logs/auth", "기록", icons.NAV_LOGS),
        ("radius", "/admin/radius", "RADIUS 장비", icons.NAV_RADIUS), ("settings", "/admin/settings/general", "설정", icons.NAV_SETTINGS)]
HELP_BTN = '<button type="button" class="help-btn" data-help-open aria-label="이 화면 도움말 보기" title="도움말">!</button>'


def h(key, group):
    """도움말 표시 속성"""
    return ' data-help="%s" data-help-group="%s"' % (e(key), e(group))


def chip(kind, text, extra=""):
    return '<span class="chip%s"%s>%s</span>' % (" chip-" + kind if kind else "", extra, e(text))


STATE_CHIP = {"good": ("good", "정상"), "bad": ("bad", "문제"), "warn": ("warn", "주의"), "skip": ("", "건너뜀")}


def state_chip(state, good="정상", bad="문제", warn="주의", skip="건너뜀"):
    kind, _ = STATE_CHIP.get(state, ("", state))
    return chip(kind, {"good": good, "bad": bad, "warn": warn, "skip": skip}.get(state, state))


def field(label, inner, key=None, group=None, hint=""):
    return '<label class="field"%s><span>%s</span>%s%s</label>' % (h(key, group) if key else "", e(label), inner,
                                                                    '<small>%s</small>' % e(hint) if hint else "")


def inp(name, value="", typ="text", **attrs):
    extra = "".join(' %s="%s"' % (k.rstrip("_").replace("_", "-"), e(v)) for k, v in attrs.items() if v is not None and v is not False)
    return '<input type="%s" name="%s" value="%s"%s>' % (typ, e(name), e(value), extra)


def sel(name, opts, chosen=None, **attrs):
    extra = "".join(' %s="%s"' % (k.replace("_", "-"), e(v)) for k, v in attrs.items() if v)
    out = []
    for o in opts:
        val, label = (o if isinstance(o, tuple) else (o, o))
        out.append('<option value="%s"%s>%s</option>' % (e(val), " selected" if str(val) == str(chosen) else "", e(label)))
    return '<select name="%s"%s>%s</select>' % (e(name), extra, "".join(out))


def check(name, label, checked=False, value="1", disabled=False, typ="checkbox"):
    return '<label class="check"><input type="%s" name="%s" value="%s"%s%s> %s</label>' % (
        typ, e(name), e(value), " checked" if checked else "", " disabled" if disabled else "", label)


def table(cols, rows, cls="log", th_keys=None, group=None, scroll=True, tid=""):
    th_keys = th_keys or {}
    head = "".join("<th%s>%s</th>" % (h(th_keys[c], group) if c in th_keys else "", e(c)) for c in cols)
    body = "".join("<tr%s>%s</tr>" % (r[0] if isinstance(r, tuple) else "", "".join(
        "<td%s>%s</td>" % (a, v) for a, v in (r[1] if isinstance(r, tuple) else r))) for r in rows)
    if not rows:
        body = '<tr><td colspan="%d" class="muted">표시할 기록이 없습니다.</td></tr>' % len(cols)
    return '<div class="table-wrap%s"%s><table class="%s"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (
        " table-scroll" if scroll else "", ' id="%s"' % tid if tid else "", cls, head, body)


def why(cause, fix):
    if not cause and not fix:
        return ""
    return '<dl class="why">%s%s</dl>' % ("<dt>원인</dt><dd>%s</dd>" % e(cause) if cause else "", "<dt>조치</dt><dd>%s</dd>" % e(fix) if fix else "")


def note(kind, title, cause="", fix="", body=""):
    return '<div class="note note-%s" role="status"><strong>%s</strong>%s%s</div>' % (kind, e(title), body, why(cause, fix))


def tabs(items, cur, aria, group="탭"):
    """items: [(이름, 주소, 글자, 도움말키, 자물쇠)]"""
    out = []
    for name, href, label, key, lock in items:
        on = name == cur
        out.append('<a role="tab" href="%s" aria-selected="%s" class="tab%s"%s%s>%s%s</a>' % (
            e(href), "true" if on else "false", " is-current" if on else "", h(key, group) if key else "",
            ' title="관리자·마스킹 관리자만 볼 수 있음"' if lock else "", icons.LOCK if lock else "", e(label)))
    return '<nav class="tabs" role="tablist" aria-label="%s">%s</nav>' % (e(aria), "".join(out))


def url_with(ctx, **params):
    q = {k: v[0] for k, v in ctx.query.items()}
    for k, v in params.items():
        if v is None:
            q.pop(k, None)
        else:
            q[k] = v
    return ctx.path + ("?" + urllib.parse.urlencode(q) if q else "")


# ---- 상단 바 · 메뉴 ----------------------------------------------------------------
def topbar(ctx):
    a = ctx.admin
    left = adminsvc.remaining_seconds(ctx.sess)
    if ctx.unmasked:
        mleft = ctx.unmask_left
        mask = ('<div class="mask-on"%s>%s<span>가림 해제 중</span><strong class="js-countdown" data-left="%d">%02d:%02d</strong>'
                '<form method="post" action="/admin/unmask/end" class="inline">%s<input type="hidden" name="next" value="%s">'
                '<button class="btn-bar" type="submit">다시 가리기</button></form></div>' % (
                    h("mask_on", "개인정보 가림"), icons.EYE, mleft, mleft // 60, mleft % 60, ctx.csrf_input(), e(ctx.path_qs)))
    elif a["role"] in services.UNMASK_ROLES:
        n = len(services.pending_requests())
        mask = '<a class="mask-btn" href="%s"%s aria-label="개인정보 가림 해제%s">%s<span>개인정보 가림</span>%s</a>' % (
            e(url_with(ctx, dlg="unmask")), h("mask_btn", "개인정보 가림"), " (승인 대기 %d건)" % n if n else "", icons.EYE_OFF,
            '<span class="mask-count">%d</span>' % n if n else "")
    elif services.my_pending(a):
        mask = '<span class="mask-btn is-wait"%s>%s<span>신청함 · 승인 대기</span></span>' % (h("mask_wait", "개인정보 가림"), icons.EYE_OFF)
    else:
        mask = '<a class="mask-btn" href="%s"%s aria-label="개인정보 가림 해제 신청">%s<span>개인정보 가림</span></a>' % (
            e(url_with(ctx, dlg="unmask_req")), h("mask_btn_op", "개인정보 가림"), icons.EYE_OFF)
    warn = " is-warn" if left < 300 else ""
    return ('<header class="topbar"><a class="brand" href="/admin/accounts">%s<span>VPN OTP 관리</span></a><div class="top-right">%s'
            '<form class="session%s" method="post" action="/admin/extend"%s>%s<input type="hidden" name="next" value="%s">'
            '<span class="session-label">%s</span><span id="session-left" class="session-left js-countdown" data-left="%d" data-expire="1" role="timer" aria-live="off">%02d:%02d</span>'
            '<button type="submit" class="btn-bar">연장</button></form>'
            '<div class="me"><span class="avatar" aria-hidden="true">%s</span><span class="who"><strong>%s</strong><small>%s · %s</small></span></div>'
            '<form class="logout" method="post" action="/admin/logout"%s>%s<button type="submit" class="btn-bar">로그아웃</button></form>'
            '</div></header>') % (
        icons.BRAND, mask, warn, h("session_bar", "상단 바"), ctx.csrf_input(), e(ctx.path_qs), "곧 자동 로그아웃" if warn else "자동 로그아웃까지",
        left, left // 60, left % 60, e(a["username"][:2]), e(a["username"]), e(adminsvc.ROLES.get(a["role"], a["role"])), e(ctx.ip),
        h("logout", "상단 바"), ctx.csrf_input())


def side(active):
    links = "".join('<a href="%s"%s>%s<span>%s</span></a>' % (href, ' aria-current="page"' if k == active else "", ic, e(label))
                    for k, href, label, ic in MENU)
    return '<aside class="side" aria-label="메뉴"><p class="side-title">VPN 계정 관리</p><nav class="side-nav">%s</nav></aside>' % links


def flashes(ctx):
    out = []
    for f in ctx.flash:
        out.append(note(f.get("kind", "ok"), f.get("title", ""), f.get("cause", ""), f.get("fix", ""), f.get("html", "")))
    return "".join(out)


def help_json(html, intro):
    keys = set(re.findall(r'data-help="([^"]+)"', html))
    keys |= set(re.findall(r'data-help-intro="([^"]+)"', html))
    if intro:
        keys.add(intro)
    data = {k: list(help_texts.HELP[k]) for k in sorted(keys) if k in help_texts.HELP}
    try:
        from . import server_help, store
        s = store.settings_all()
        for k in data:
            srv = server_help.resolved(k, s)
            if srv:
                data[k].append(srv)   # 4번째: 서버에서 바뀌는 곳
    except Exception:
        pass
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def doc(title, body_html, intro="", body_attr=""):
    return ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>%s · VPN OTP</title><link rel="stylesheet" href="/static/app.css"></head><body data-help-intro="%s"%s>%s'
            '<script id="help-texts" type="application/json">%s</script><script src="/static/app.js"></script><script src="/static/help.js"></script></body></html>') % (
        e(title), e(intro), body_attr, body_html, help_json(body_html, intro))


def backup_banner(ctx):
    """백업·로그 압축 문제를 모든 관리 화면 맨 위에 (설정 > 백업 화면은 그 안에서 자세히 보여 주므로 뺌)"""
    if (ctx.path or "").startswith("/admin/settings/backup"):
        return ""
    try:
        from . import backupsvc
        items = backupsvc.alerts()
    except Exception:
        return ""
    if not items:
        return ""
    bad = sum(1 for i in items if i["level"] == "bad")
    li = "".join('<li><b>%s</b>%s%s</li>' % (e(i["title"]), ('<span class="small"> · 원인: %s</span>' % e(i["cause"])) if i["cause"] else "",
                                              ('<span class="small"> · 조치: %s</span>' % e(i["fix"])) if i["fix"] else "") for i in items[:4])
    return ('<section class="alert-card bk-alert%s" role="alert"%s><div class="alert-head"><h2>백업 %s <span class="count">%d건</span></h2>'
            '<a class="btn-quiet btn-sm" href="/admin/settings/backup"%s>백업 화면에서 보기</a></div><ul>%s</ul>%s</section>') % (
        "" if bad else " is-info", h("bk_banner", "백업 경고"), "문제" if bad else "주의", len(items), h("bk_banner_link", "백업 경고"), li,
        '<p class="small muted">외 %d건</p>' % (len(items) - 4) if len(items) > 4 else "")


def page(ctx, title, active, main_html, intro, overlay=""):
    body = '<div class="app-root">%s<div class="shell">%s<main class="content">%s%s%s</main></div>%s</div>' % (
        topbar(ctx), side(active), backup_banner(ctx), flashes(ctx), main_html, overlay or mask_dialog(ctx))
    return doc(title, body, intro)


def solo(title, inner, intro, ctx=None):
    """로그인 전 화면(가운데 상자 하나)."""
    fl = flashes(ctx) if ctx else ""
    body = '<div class="app-root"><main class="solo"><div class="brand solo-brand">%s<span>VPN OTP</span></div>%s%s</main></div>' % (icons.BRAND, fl, inner)
    return doc(title, body, intro)


def h1(title, count=""):
    return '<h1>%s%s%s</h1>' % (e(title), ' <span class="count">%s</span>' % e(count) if count else "", HELP_BTN)


def dialog(intro, title, inner, close_url, wide=False):
    return ('<a class="dlg-backdrop" href="%s" aria-label="창 닫기"></a><dialog class="dlg%s" open data-help-intro="%s" aria-labelledby="dlg-t">'
            '<h2 id="dlg-t">%s%s</h2>%s</dialog>') % (e(close_url), " dlg-wide" if wide else "", e(intro), e(title), HELP_BTN, inner)


# ---- 가림 해제 창 (어느 화면에서나 ?dlg=unmask) ------------------------------------------
def mask_dialog(ctx):
    d = ctx.arg("dlg")
    if d not in ("unmask", "unmask_req"):
        return ""
    close = url_with(ctx, dlg=None)
    from . import store
    s = store.settings_all()
    mins = [(m, "%d분%s" % (m, " (최대)" if m == int(s["unmask_max"]) else "")) for m in sorted({10, 30, 60, int(s["unmask_default"]), int(s["unmask_max"])}) if m <= int(s["unmask_max"])]
    if d == "unmask" and ctx.admin["role"] in services.UNMASK_ROLES:
        pend = services.pending_requests()
        items = "".join(
            '<div class="pend-item"><div class="pend-top"><strong class="id">%s</strong>%s<span class="muted">%s 신청 · %d분 · %s</span></div>'
            '<p>사유: %s</p><form method="post" action="/admin/unmask/%d/handle" class="pend-actions">%s<input type="hidden" name="next" value="%s">'
            '<input name="reject_reason" placeholder="반려 이유 (반려할 때)" aria-label="반려 이유">'
            '<button type="submit" name="act" value="reject" class="btn-quiet btn-sm"%s>반려</button>'
            '<button type="submit" name="act" value="approve" class="btn btn-sm"%s>승인</button></form></div>' % (
                e(ctx.m("id", r["username"])), chip("", adminsvc.ROLES.get(r["role"], r["role"])), e(r["created"][5:16]), r["minutes"], e(ctx.m("ip", r["ip"])),
                e(r["reason"]), r["id"], ctx.csrf_input(), e(close), h("btn_reject", "승인 대기"), h("btn_approve", "승인 대기"))
            for r in pend) or '<p class="muted">승인 대기 중인 신청이 없습니다.</p>'
        inner = ('<form method="post" action="/admin/unmask" class="stack">%s<input type="hidden" name="next" value="%s">'
                 '<p class="hint">관리자 권한은 승인 없이 바로 풀립니다. 사유와 시간이 기록 &gt; 가림 해제 이력에 남고, 시간이 끝나면 자동으로 다시 가립니다.</p>%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>가림 해제</button></div></form>'
                 '<section class="pending"%s><h3><span>승인 대기 <span class="count">%d건</span></span><a href="/admin/logs/unmask"%s>가림 해제 이력 보기</a></h3>%s</section>') % (
            ctx.csrf_input(), e(close),
            field("사유 (필수, 기록에 남음)", inp("reason", "", maxlength="200", required="required", placeholder="예: 계정 실패 원인 확인 (사용자 문의 #1234)"), "f_unmask_reason", "입력"),
            field("해제 시간 (지나면 자동으로 다시 가림)", sel("minutes", mins, s["unmask_default"]), "f_unmask_minutes", "입력"),
            e(close), h("btn_unmask_go", "실행"), h("unmask_pending", "승인 대기"), len(pend), h("link_unmask_log", "승인 대기"), items)
        return dialog("dlg_unmask", "개인정보 가림 해제", inner, close)
    inner = ('<form method="post" action="/admin/unmask/request" class="stack">%s<input type="hidden" name="next" value="%s">'
             '<p class="hint">운영자는 관리자나 마스킹 관리자 한 명의 승인을 받아야 볼 수 있습니다. 승인되면 정한 시간 동안만 풀리고 자동으로 다시 가립니다. 신청·승인·반려는 모두 기록에 남습니다.</p>%s%s'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>신청</button></div></form>') % (
        ctx.csrf_input(), e(close),
        field("사유 (필수, 승인하는 사람이 봄)", inp("reason", "", maxlength="200", required="required", placeholder="예: 어떤 계정의 무엇을 왜 봐야 하는지"), "f_req_reason", "입력"),
        field("필요한 시간 (지나면 자동으로 다시 가림)", sel("minutes", mins, s["unmask_default"]), "f_req_minutes", "입력"),
        e(close), h("btn_req_send", "실행"))
    return dialog("dlg_unmask_req", "개인정보 가림 해제 신청", inner, close)
