"""계정 관리 > 조직도: 부서 나무(끌어다 놓기), 부서장, 사람 배치, 파일로 올리기(미리 보고 적용), 내려받기."""
import urllib.parse

from . import accounts, icons, importer, org, services, util
from .errors import AppError
from .pages_accounts import acc_tabs, dept_select, stat
from .ui import chip, dialog, field, h, h1, inp, note, page, sel, table
from .util import e
from .web import Resp, redirect, route, safe_next

PEOPLE_MAX = 300


def _back(ctx, d=None):
    b = safe_next(ctx.arg("back"), "/admin/org")
    if not b.startswith("/admin/org"):
        b = "/admin/org"
    if d:
        b = "/admin/org?d=%s" % d
    return b


def _gecos_flash(title, users, actor, ip, extra=""):
    r, err = org.sync_gecos(users, actor, ip)
    if err:
        return {"kind": "warn", "title": title + " · 서버 계정 설명에는 반영하지 못했습니다", "cause": err,
                "fix": "서버에서 systemctl status vpn-otp-helper 를 확인한 뒤 vpn-otp-ctl apply 로 다시 맞추세요"}
    srv = "서버 /etc/passwd 계정 설명(이름,부서) %d명 바꿈" % len(r["changed"]) if r["changed"] else "서버 계정 설명은 바꿀 것 없음"
    return {"kind": "ok", "title": title, "fix": (extra + " · " if extra else "") + srv}


def person_chip(ctx, a, drag=True):
    return ('<a class="org-person"%s href="/admin/accounts?u=%s" title="계정 상세 창 열기"><span class="id">%s</span><span>%s</span></a>') % (
        ' draggable="true" data-drag="user:%s"' % e(a["username"]) if drag else "", e(urllib.parse.quote(a["username"])),
        e(ctx.m("id", a["username"])), e(ctx.m("name", a["name"])))


@route("GET", r"/admin/org")
def org_page(ctx):
    ids, kids = org.tree()
    accts = accounts.all_accounts()
    by_dept = {}
    for a in accts:
        by_dept.setdefault(a["dept_id"] if a["dept_id"] in ids else None, []).append(a)
    cur = org.get(ctx.arg("d")) if ctx.arg("d") else None

    def total(did):
        return sum(len(by_dept.get(x, [])) for x in org.descendants(did, kids))

    def node(d):
        sub = "".join(node(k) for k in kids.get(d["id"], []))
        on = cur and cur["id"] == d["id"]
        n_self, n_all = len(by_dept.get(d["id"], [])), total(d["id"])
        head = chip("ink", "부서장 " + ctx.m("id", d["head"])) if d["head"] else chip("warn", "부서장 없음")
        return ('<li class="org-node"><div class="org-row%s" draggable="true" data-drag="dept:%d" data-drop="dept:%d">'
                '<span class="org-grip" aria-hidden="true"></span><a href="/admin/org?d=%d" draggable="false"%s>%s</a><span class="org-n" title="이 부서 %d명 · 아래 부서 포함 %d명">%d명%s</span>%s</div>'
                '%s</li>') % (" is-current" if on else "", d["id"], d["id"], d["id"], ' aria-current="true"' if on else "", e(d["name"]),
                              n_self, n_all, n_self, (" · 전체 %d" % n_all) if n_all != n_self else "", head,
                              '<ul class="org-kids">%s</ul>' % sub if sub else "")

    roots = kids.get(0, [])
    tree_html = '<ul class="org-tree">%s</ul>' % "".join(node(d) for d in roots) if roots else \
        '<p class="panel-hint">아직 부서가 없습니다. \'새 부서\'로 만들거나 \'파일로 올리기\'로 한 번에 넣으세요.</p>'
    none_people = by_dept.get(None, [])
    none_box = ('<div class="org-none" data-drop="none"%s><h3>부서 없음 <span class="count">%d명</span></h3><div class="org-people">%s%s</div>'
                '<p class="small muted">사람을 부서로 끌어다 놓거나, 부서에서 여기로 끌어다 놓으면 부서에서 뺍니다.</p></div>') % (
        h("org_none", "조직도"), len(none_people), "".join(person_chip(ctx, a) for a in none_people[:PEOPLE_MAX]),
        '<span class="muted small">외 %d명 · <a href="/admin/accounts?dept=none">계정 목록에서 보기</a></span>' % (len(none_people) - PEOPLE_MAX)
        if len(none_people) > PEOPLE_MAX else "")
    n_nohead = sum(1 for d in ids.values() if not d["head"])
    stats = '<section class="stats" aria-label="요약">%s%s%s%s</section>' % (
        stat("부서", len(ids), "최상위 %d개" % len(roots), icons.STAT_USERS, "tile_depts"),
        stat("부서 있는 사람", len(accts) - len(none_people), "전체 %d명" % len(accts), icons.STAT_KEY, "tile_in_dept"),
        stat("부서 없음", len(none_people), "조직도에 넣을 사람", icons.STAT_ALERT, "tile_no_dept", "/admin/accounts?dept=none" if none_people else None, hot=bool(none_people)),
        stat("부서장 없는 부서", n_nohead, "월간 부서 메일 못 받음", icons.STAT_MAIL, "tile_no_head"))
    detail = detail_panel(ctx, cur, ids, kids, by_dept) if cur else (
        '<section class="panel org-detail"%s><h2>부서를 고르세요</h2><p>왼쪽 나무에서 부서 이름을 누르면 여기에서 이름, 상위 부서, 부서장, 사람을 바꿉니다.</p>'
        '<ul class="rules"><li><b>부서 옮기기</b>: 부서 줄을 다른 부서 위에 끌어다 놓으면 그 아래로 들어갑니다. 맨 위 \'최상위\' 칸에 놓으면 최상위 부서가 됩니다.</li>'
        '<li><b>사람 옮기기</b>: 사람 칸을 부서 줄이나 \'부서 없음\'에 끌어다 놓습니다.</li>'
        '<li><b>부서장</b>: 부서를 고른 뒤 오른쪽에서 정합니다. 부서장은 아래 부서까지 그 부서 사람들의 VPN 접속 이력을 부서장 화면과 매월 메일로 봅니다.</li>'
        '<li>마우스를 쓰기 어려우면 부서를 고른 뒤 선택 상자로도 같은 일을 할 수 있습니다.</li></ul></section>') % h("org_detail_empty", "조직도")
    if ctx.unmasked:
        shown = [a["username"] for a in none_people[:PEOPLE_MAX]] + ([a["username"] for a in by_dept.get(cur["id"], [])] if cur else [])
        services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "조직도 열람", shown, False, "계정 관리 > 조직도")
    main = ('%s%s<div class="head"><p class="sub">부서를 끌어다 놓아 상위 부서를 바꾸고, 사람을 끌어다 부서에 넣습니다. 바꾼 내용은 바로 저장되고 기록 &gt; 변경 이력에 남으며, '
            '서버 계정 설명(/etc/passwd)에도 \'이름,부서\'로 들어갑니다.</p><div class="head-tools">'
            '<a class="btn-quiet" href="/admin/org/export.xlsx"%s>조직도 내려받기</a><a class="btn-quiet" href="/admin/org/upload"%s>%s파일로 올리기</a>'
            '<a class="btn" href="/admin/org?dlg=new%s"%s>새 부서</a></div></div>%s'
            '<div class="org-grid"><section class="panel org-left"%s><div class="org-root" data-drop="dept:0"%s>최상위 · 부서를 여기에 놓으면 맨 위 부서가 됩니다</div>%s%s</section>%s</div>'
            '<form id="org-move" method="post" action="/admin/org/move" hidden>%s<input type="hidden" name="kind"><input type="hidden" name="id">'
            '<input type="hidden" name="to"><input type="hidden" name="back" value="%s"></form>') % (
        h1("계정 관리", "%d명" % len(accts)), acc_tabs("org"), h("btn_org_export", "조직도"), h("btn_org_upload", "조직도"), icons.UPLOAD,
        "&amp;d=%d" % cur["id"] if cur else "", h("btn_org_new", "조직도"), stats, h("org_tree", "조직도"), h("org_root", "조직도"),
        tree_html, none_box, detail, ctx.csrf_input(), e(ctx.path_qs))
    overlay = ""
    dlg = ctx.arg("dlg")
    if dlg == "new":
        overlay = new_dialog(ctx, cur)
    elif dlg == "add" and cur:
        overlay = add_dialog(ctx, cur, ids, accts)
    elif dlg == "delete" and cur:
        overlay = delete_dialog(ctx, cur, ids, by_dept)
    return page(ctx, "계정 관리 · 조직도", "accounts", main, "page_org", overlay)


def detail_panel(ctx, d, ids, kids, by_dept):
    did = d["id"]
    members = by_dept.get(did, [])
    blocked = org.descendants(did, kids)
    parents = [("", "최상위 (상위 부서 없음)")] + [(i, p) for i, p, depth in org.options(ids, kids) if i not in blocked]
    accts = accounts.all_accounts()
    mine = [(a["username"], "%s %s (이 부서)" % (ctx.m("id", a["username"]), ctx.m("name", a["name"]))) for a in members]
    others = [(a["username"], "%s %s · %s" % (ctx.m("id", a["username"]), ctx.m("name", a["name"]), ids[a["dept_id"]]["name"] if a["dept_id"] in ids else "부서 없음"))
              for a in accts if a["dept_id"] != did]
    head_opts = [("", "없음")] + mine + others
    sub = [k for k in kids.get(did, [])]
    scope = org.descendants(did, kids)
    n_scope = sum(len(by_dept.get(x, [])) for x in scope)
    sub_html = ", ".join('<a href="/admin/org?d=%d">%s</a>' % (k["id"], e(k["name"])) for k in sub) or "없음"
    form = lambda act, inner, key: ('<form method="post" action="/admin/org/dept/%d" class="org-form">%s<input type="hidden" name="act" value="%s">'
                                    '<input type="hidden" name="back" value="/admin/org?d=%d">%s</form>') % (did, ctx.csrf_input(), act, did, inner)
    move_opts = [("", "부서 없음")] + [(i, p) for i, p, depth in org.options(ids, kids) if i != did]
    people = "".join(person_chip(ctx, a) for a in members[:PEOPLE_MAX])
    checks = "".join('<label class="check"><input type="checkbox" name="u" value="%s"> <span class="id">%s</span> %s</label>' % (
        e(a["username"]), e(ctx.m("id", a["username"])), e(ctx.m("name", a["name"]))) for a in members[:PEOPLE_MAX])
    return ('<section class="panel org-detail"%s><div class="panel-head"><h2>%s</h2><a class="btn-quiet btn-sm" href="/admin/accounts?dept=%d"%s>계정 목록에서 보기</a></div>'
            '<p class="muted small">%s · 아래 부서: %s · 이 부서 %d명, 아래 부서 포함 %d명</p>'
            '<div class="org-forms">%s%s%s</div>'
            '<h3 class="section-sm">사람 <span class="count">%d명</span></h3>'
            '<div class="org-people org-drop" data-drop="dept:%d"%s>%s%s</div>'
            '<details class="org-more"%s><summary>선택해서 옮기기 (마우스 없이)</summary><form method="post" action="/admin/org/members" class="stack">%s'
            '<input type="hidden" name="back" value="/admin/org?d=%d"><div class="org-checks">%s</div><div class="row2">%s<div class="actions"><button class="btn-quiet" type="submit">고른 사람 옮기기</button></div></div></form></details>'
            '<div class="actions"><a class="btn-quiet" href="/admin/org?d=%d&amp;dlg=add"%s>사람 넣기</a></div>'
            '<div class="danger-zone"><div><strong>부서 지우기</strong><p>아래 부서가 없을 때만 지울 수 있습니다. 이 부서 사람은 상위 부서(최상위면 부서 없음)로 옮깁니다.</p></div>'
            '<a class="btn-danger btn-sm" href="/admin/org?d=%d&amp;dlg=delete"%s>부서 지우기</a></div></section>') % (
        h("org_detail", "부서"), e(d["name"]), did, h("btn_org_list", "부서"),
        e(org.path(did, ids)), sub_html, len(members), n_scope,
        form("rename", field("부서 이름", inp("name", d["name"], maxlength="40", required="required"), "f_org_name", "부서") +
             '<button class="btn-quiet" type="submit">이름 바꾸기</button>', "f_org_name"),
        form("parent", field("상위 부서", sel("parent", parents, d["parent_id"] or ""), "f_org_parent", "부서") +
             '<button class="btn-quiet" type="submit">옮기기</button>', "f_org_parent"),
        form("head", field("부서장", sel("head", head_opts, d["head"] or ""), "f_org_head", "부서",
                           hint="아래 부서까지 이 부서 사람들의 VPN 접속 이력을 봅니다") + '<button class="btn" type="submit"%s>부서장 저장</button>' % h("btn_org_head", "부서"),
             "f_org_head"),
        len(members), did, h("org_people", "부서"), people or '<span class="muted small">이 부서에 바로 속한 사람이 없습니다. 사람을 여기로 끌어다 놓으세요.</span>',
        '<span class="muted small">외 %d명</span>' % (len(members) - PEOPLE_MAX) if len(members) > PEOPLE_MAX else "",
        h("org_move_sel", "부서"), ctx.csrf_input(), did, checks or '<span class="muted small">옮길 사람이 없습니다.</span>',
        field("옮길 곳", sel("to", move_opts, ""), "f_org_move_to", "부서"),
        did, h("btn_org_add", "부서"), did, h("btn_org_delete", "부서"))


def new_dialog(ctx, cur):
    close = "/admin/org" + ("?d=%d" % cur["id"] if cur else "")
    inner = ('<form method="post" action="/admin/org/dept/new" class="stack">%s<input type="hidden" name="back" value="%s">'
             '<p class="hint">부서 이름은 조직도 전체에서 하나만 쓸 수 있습니다. 만든 뒤 사람을 끌어다 넣고 부서장을 정하세요.</p>%s%s'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>부서 만들기</button></div></form>') % (
        ctx.csrf_input(), e(close + ("&" if cur else "?") + "dlg=new"),
        field("부서 이름", inp("name", "", maxlength="40", required="required", placeholder="예: 인사팀"), "f_org_name", "입력"),
        field("상위 부서", dept_select("parent", cur["id"] if cur else "", "최상위 (상위 부서 없음)"), "f_org_parent", "입력"),
        e(close), h("btn_org_create", "실행"))
    return dialog("dlg_org_new", "새 부서", inner, close)


def add_dialog(ctx, cur, ids, accts):
    close = "/admin/org?d=%d" % cur["id"]
    rows = []
    for a in accts:
        if a["dept_id"] == cur["id"]:
            continue
        dn = ids[a["dept_id"]]["name"] if a["dept_id"] in ids else "부서 없음"
        rows.append((' data-key="%s"' % e(a["username"] + " " + dn), [
            ("", '<input type="checkbox" name="u" value="%s" aria-label="넣기">' % e(a["username"])),
            (' class="id"', e(ctx.m("id", a["username"]))), ("", e(ctx.m("name", a["name"]))), ("", e(dn))]))
    inner = ('<form method="post" action="/admin/org/dept/%d/add" class="stack">%s<input type="hidden" name="back" value="%s&amp;dlg=add">'
             '<p class="hint">고른 사람을 <b>%s</b> 로 옮깁니다. 다른 부서에 있던 사람은 그 부서에서 빠집니다.</p>'
             '<input type="search" data-filter="#add-table" placeholder="계정·부서로 찾기" aria-label="사람 찾기"%s>%s'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>고른 사람 넣기</button></div></form>') % (
        cur["id"], ctx.csrf_input(), e(close), e(cur["name"]), h("org_add_search", "입력"),
        table(["", "계정", "이름", "지금 부서"], rows, cls="mini", tid="add-table"), e(close), h("btn_org_add_go", "실행"))
    return dialog("dlg_org_add", "사람 넣기: %s" % cur["name"], inner, close, wide=True)


def delete_dialog(ctx, cur, ids, by_dept):
    close = "/admin/org?d=%d" % cur["id"]
    n = len(by_dept.get(cur["id"], []))
    to = org.path(cur["parent_id"], ids) if cur["parent_id"] in ids else "부서 없음"
    inner = ('<form method="post" action="/admin/org/dept/%d/delete" class="stack">%s<input type="hidden" name="back" value="%s">'
             '<p class="hint"><b>%s</b> 부서를 지웁니다. 이 부서 사람 %d명은 <b>%s</b> 로 옮깁니다. 부서장 지정도 없어집니다. 변경 이력에 남습니다.</p>'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn-danger" type="submit"%s>부서 지우기</button></div></form>') % (
        cur["id"], ctx.csrf_input(), e(close), e(cur["name"]), n, e(to), e(close), h("btn_org_delete", "실행"))
    return dialog("dlg_org_delete", "부서 지우기: %s" % cur["name"], inner, close)


# ---- 바꾸기 (POST) ---------------------------------------------------------------------
@route("POST", r"/admin/org/dept/new")
def dept_new(ctx):
    did = org.create(ctx.admin["username"], ctx.ip, ctx.arg("name"), ctx.arg("parent") or None)
    return redirect("/admin/org?d=%d" % did, {"kind": "ok", "title": "부서를 만들었습니다", "fix": "사람을 끌어다 넣고 부서장을 정하세요"})


@route("POST", r"/admin/org/dept/(\d+)")
def dept_edit(ctx, did):
    act = ctx.arg("act")
    a = ctx.admin["username"]
    if act == "rename":
        users = org.rename(a, ctx.ip, did, ctx.arg("name"))
        return redirect(_back(ctx, did), _gecos_flash("부서 이름을 바꿨습니다", users, a, ctx.ip) if users else {"kind": "ok", "title": "부서 이름을 바꿨습니다"})
    if act == "parent":
        org.set_parent(a, ctx.ip, did, ctx.arg("parent") or None)
        return redirect(_back(ctx, did), {"kind": "ok", "title": "상위 부서를 바꿨습니다"})
    if act == "head":
        org.set_head(a, ctx.ip, did, ctx.arg("head"))
        return redirect(_back(ctx, did), {"kind": "ok", "title": "부서장을 저장했습니다" if ctx.arg("head") else "부서장을 뺐습니다",
                                          "fix": "부서장은 부서장 화면(/dept)과 매월 메일로 아래 부서까지 접속 이력을 봅니다" if ctx.arg("head") else ""})
    raise AppError("알 수 없는 요청입니다", act, "")


@route("POST", r"/admin/org/dept/(\d+)/delete")
def dept_delete(ctx, did):
    d = org.get(did)
    users = org.delete(ctx.admin["username"], ctx.ip, did)
    return redirect("/admin/org" + ("?d=%d" % d["parent_id"] if d and d["parent_id"] else ""),
                    _gecos_flash("부서를 지웠습니다", users, ctx.admin["username"], ctx.ip, "사람 %d명 옮김" % len(users)) if users else
                    {"kind": "ok", "title": "부서를 지웠습니다"})


@route("POST", r"/admin/org/dept/(\d+)/add")
def dept_add(ctx, did):
    users = [u for u in ctx.args("u") if u]
    if not users:
        raise AppError("넣을 사람을 고르세요", "체크한 사람이 없습니다", "표에서 넣을 사람을 체크하세요")
    moved = org.move_users(ctx.admin["username"], ctx.ip, users, did)
    return redirect("/admin/org?d=%s" % did, _gecos_flash("%d명을 넣었습니다" % len(moved), moved, ctx.admin["username"], ctx.ip))


@route("POST", r"/admin/org/members")
def members_move(ctx):
    users = [u for u in ctx.args("u") if u]
    if not users:
        raise AppError("옮길 사람을 고르세요", "체크한 사람이 없습니다", "'선택해서 옮기기'에서 사람을 체크하세요")
    to = ctx.arg("to") or None
    moved = org.move_users(ctx.admin["username"], ctx.ip, users, to)
    return redirect(_back(ctx), _gecos_flash("%d명을 옮겼습니다" % len(moved), moved, ctx.admin["username"], ctx.ip))


@route("POST", r"/admin/org/move")
def drag_move(ctx):
    """끌어다 놓기: kind=dept|user, id=부서 id 또는 계정, to=dept:<id>|dept:0|none"""
    kind, ident, to = ctx.arg("kind"), ctx.arg("id"), ctx.arg("to")
    a = ctx.admin["username"]
    back = _back(ctx)
    if kind == "dept":
        if not to.startswith("dept:"):
            raise AppError("부서는 다른 부서나 '최상위'에만 놓을 수 있습니다", "놓은 곳: 부서 없음", "부서 줄 위나 맨 위 '최상위' 칸에 놓으세요")
        if to == "dept:%s" % ident:
            return redirect(back)
        org.set_parent(a, ctx.ip, ident, to[5:] if to != "dept:0" else None)
        d = org.get(ident)
        return redirect(back, {"kind": "ok", "title": "부서를 옮겼습니다", "fix": "%s → %s" % (d["name"], org.path(d["id"], org.tree()[0]))})
    if kind == "user":
        if to == "dept:0":
            raise AppError("사람은 '최상위'에 놓을 수 없습니다", "최상위 칸은 부서를 옮길 때만 씁니다", "부서 줄이나 '부서 없음' 칸에 놓으세요")
        target = None if to == "none" else to[5:] if to.startswith("dept:") else ""
        if target == "":
            raise AppError("놓은 곳이 맞지 않습니다", to, "부서 줄이나 '부서 없음' 칸에 놓으세요")
        moved = org.move_users(a, ctx.ip, [ident], target)
        if not moved:
            return redirect(back)
        where = "부서 없음" if not target else org.get(target)["name"]
        return redirect(back, _gecos_flash("%s 를 %s 로 옮겼습니다" % (ctx.m("id", ident), where), moved, a, ctx.ip))
    raise AppError("알 수 없는 끌어다 놓기입니다", kind, "화면을 새로 고치세요")


# ---- 파일로 올리기 -----------------------------------------------------------------------
EXAMPLE = [("경영지원본부", "", "park.hn", "park.hn"), ("인사팀", "경영지원본부", "hong.gd", "hong.gd, kim.cs"),
           ("영업본부", "", "lee.yh", ""), ("영업1팀", "영업본부", "", "choi.mj")]


@route("GET", r"/admin/org/upload")
def upload_page(ctx):
    ex = table(["부서", "상위 부서", "부서장", "계정"], [[("", e(c)) for c in r] for r in EXAMPLE], cls="mini", scroll=False)
    main = ('%s%s<p class="crumb"><a href="/admin/org">조직도</a></p><p class="sub">부서·상위 부서·부서장·사람을 파일 한 장으로 넣습니다. 올리면 지금 조직도와 비교한 \'바뀌는 점\'을 먼저 보여 주고, '
            '\'적용\'을 눌러야 바뀝니다.</p>'
            '<div class="split2"><section class="panel"><h2>1. 양식</h2><p>머리글(부서, 상위 부서, 부서장, 계정)만 있는 빈 양식, 또는 지금 조직도를 그대로 내려받아 고쳐 올려도 됩니다.</p>'
            '<div class="actions"><a class="btn-quiet" href="/admin/org/template.xlsx"%s>엑셀 양식 (.xlsx)</a><a class="btn-quiet" href="/admin/org/template.txt">텍스트 양식 (.txt)</a>'
            '<a class="btn-quiet" href="/admin/org/export.xlsx"%s>지금 조직도 내려받기</a></div></section>'
            '<section class="panel"><h2>2. 올리기</h2><form method="post" action="/admin/org/upload" enctype="multipart/form-data" class="stack">%s<input type="hidden" name="back" value="/admin/org/upload">'
            '<fieldset class="field radio-set"%s><legend>적용 방법</legend>'
            '<label class="check"><input type="radio" name="mode" value="add" checked> 파일에 있는 부서·사람만 더하고 고치기 (기본, 파일에 없는 것은 그대로)</label>'
            '<label class="check"><input type="radio" name="mode" value="full"> 파일과 똑같이 맞추기 (파일에 없는 부서는 지우고, 없는 사람은 부서 없음으로)</label></fieldset>'
            '<div class="upload-row"><label class="file-pick"%s><span>%s파일 선택</span><input type="file" name="file" accept=".xlsx,.txt,.csv" required></label>'
            '<button class="btn" type="submit"%s>불러와서 비교</button></div></form>'
            '<p class="small muted">올린 파일은 저장하지 않고 바로 읽고 버립니다. 비교 결과는 30분 뒤 지웁니다.</p></section></div>'
            '<section class="panel"%s><h2>작성 규칙</h2><ul class="rules">'
            '<li>한 줄 = 부서 하나 (또는 부서 하나와 그 부서 사람). <b>계정</b> 칸에는 여러 명을 쉼표로 넣어도 되고, 같은 부서를 여러 줄에 나눠 써도 됩니다.</li>'
            '<li><b>상위 부서</b>를 비우면 최상위 부서입니다 (더하고 고치기에서는 지금 상위 부서를 그대로 둡니다). 상위 부서만 있고 줄이 없는 부서는 새로 만듭니다.</li>'
            '<li><b>부서장</b>은 계정 관리에 있는 VPN 계정이어야 합니다. 부서장이 그 부서 사람일 필요는 없습니다 (예: 본부장이 본부를 맡음).</li>'
            '<li>부서 이름은 조직도 전체에서 하나만 쓸 수 있고, 쉼표·콜론·등호·빗금·꺾쇠는 쓸 수 없습니다 (서버 계정 설명 \'이름,부서\'에 들어가기 때문).</li>'
            '<li>엑셀(.xlsx) 첫 시트, 또는 탭·쉼표로 나눈 텍스트(UTF-8·CP949). 3,000줄까지.</li></ul>'
            '<h3 class="section-sm">예시 (가상의 값)</h3>%s</section>') % (
        h1("조직도 파일로 올리기"), acc_tabs("org"), h("btn_tpl_org", "1. 양식"), h("btn_org_export", "1. 양식"), ctx.csrf_input(),
        h("f_org_mode", "2. 올리기"), h("file_pick", "2. 올리기"), icons.UPLOAD, h("btn_org_load", "2. 올리기"), h("h2_org_rules", "규칙"), ex)
    return page(ctx, "조직도 파일로 올리기", "accounts", main, "page_org_upload")


@route("GET", r"/admin/org/template\.(xlsx|txt)")
def org_template(ctx, ext):
    if ext == "xlsx":
        return Resp(importer.template_xlsx(org.HEADERS, sheet="조직도", widths=[24, 24, 18, 40]), 200,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers=[("Content-Disposition", "attachment; filename=vpn-org-template.xlsx")])
    return Resp(importer.template_txt(org.HEADERS), 200, "text/plain; charset=utf-8", headers=[("Content-Disposition", "attachment; filename=vpn-org-template.txt")])


@route("GET", r"/admin/org/export\.xlsx")
def org_export(ctx):
    rows = org.export_rows()
    full = ctx.role in services.UNMASK_ROLES or ctx.unmasked
    if not full:
        rows = [[r[0], r[1], util.mask_part(r[2]) if r[2] else "", util.mask_part(r[3]) if r[3] else ""] for r in rows]
    users = sorted({x for r in org.export_rows() for x in (r[2], r[3]) if x})
    services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "조직도 내려받기", users, not full,
                        "계정 관리 > 조직도 (%d줄%s)" % (len(rows), "" if full else ", 운영자라 계정을 가림"), "", len(rows))
    return Resp(importer.template_xlsx(org.HEADERS, rows, sheet="조직도", widths=[24, 24, 18, 24]), 200,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers=[("Content-Disposition", "attachment; filename=vpn-org-%s.xlsx" % util.now().strftime("%Y%m%d")), ("Cache-Control", "no-store")])


@route("POST", r"/admin/org/upload")
def upload_post(ctx):
    f = ctx.files.get("file")
    if not f or not f[1]:
        raise AppError("파일을 고르세요", "올린 파일이 없습니다", "'파일 선택'으로 채운 양식을 고르세요")
    bid = org.upload_check(ctx.admin["id"], f[0], f[1], ctx.arg("mode"))
    return redirect("/admin/org/upload/" + bid)


@route("GET", r"/admin/org/upload/([A-Za-z0-9_-]{8,20})")
def upload_view(ctx, bid):
    b = org.upload_get(bid, ctx.admin["id"])
    if not b:
        return redirect("/admin/org/upload", {"kind": "bad", "title": "올린 조직도가 없습니다", "cause": "30분이 지나 지워졌거나 다른 관리자가 올린 것입니다", "fix": "파일을 다시 올리세요"})
    p = b["plan"]
    mid = lambda u: ctx.m("id", u) if u else "-"
    n_change = len(p["new_depts"]) + len(p["parent_changes"]) + len(p["head_changes"]) + len(p["moves"]) + len(p["unassign"]) + len(p["delete_depts"])
    stats = '<section class="stats stats-5" aria-label="요약">%s%s%s%s%s</section>' % (
        stat("새 부서", len(p["new_depts"]), "만듦", icons.STAT_USERS, "tile_org_new"),
        stat("상위·부서장 바뀜", len(p["parent_changes"]) + len(p["head_changes"]), "상위 %d · 부서장 %d" % (len(p["parent_changes"]), len(p["head_changes"])), icons.STAT_KEY, "tile_org_change"),
        stat("사람 옮김", len(p["moves"]), "부서 없음으로 %d명" % len(p["unassign"]), icons.STAT_USERS, "tile_org_moves"),
        stat("지울 부서", len(p["delete_depts"]), "파일과 똑같이 맞추기" if p["mode"] == "full" else "더하고 고치기: 지우지 않음", icons.STAT_ALERT, "tile_org_delete", hot=bool(p["delete_depts"])),
        stat("고칠 곳", len(p["problems"]), "있으면 적용 안 됨", icons.STAT_ALERT, "tile_org_problems", hot=bool(p["problems"])))
    parts = []
    if p["problems"]:
        parts.append(note("bad", "고칠 곳 %d건 · 이대로는 적용하지 않습니다" % len(p["problems"]), "파일 내용이 조직도 규칙에 맞지 않습니다",
                          "아래 줄 번호를 보고 파일을 고쳐 다시 올리세요",
                          body='<ul>%s</ul>' % "".join("<li>%s%s</li>" % ("%d번째 줄: " % ln if ln else "", e(t)) for ln, t in p["problems"][:100])))
    if p["warns"]:
        parts.append(note("warn", "확인할 것 %d건" % len(p["warns"]), body='<ul>%s</ul>' % "".join("<li>%d번째 줄: %s</li>" % (ln, e(t)) for ln, t in p["warns"][:50])))

    def sect(title, key, cols, rows):
        if not rows:
            return ""
        return '<h3 class="section-sm"%s>%s <span class="count">%d</span></h3>%s' % (h(key, "바뀌는 점"), e(title), len(rows),
                                                                                  table(cols, [[("", e(c)) for c in r] for r in rows], cls="mini"))
    parts.append(sect("새로 만드는 부서", "org_new_depts", ["부서", "상위 부서", "부서장"],
                      [(n, (p["apply_depts"].get(n) or {}).get("parent") or "최상위", mid((p["apply_depts"].get(n) or {}).get("head"))) for n in p["new_depts"]]))
    parts.append(sect("상위 부서가 바뀌는 부서", "org_parent_changes", ["부서", "지금 상위", "바뀐 상위"], p["parent_changes"]))
    parts.append(sect("부서장이 바뀌는 부서", "org_head_changes", ["부서", "지금 부서장", "바뀐 부서장"], [(n, mid(o), mid(x)) for n, o, x in p["head_changes"]]))
    parts.append(sect("부서를 옮기는 사람", "org_moves", ["계정", "지금 부서", "바뀐 부서"], [(mid(u), o, x) for u, o, x in p["moves"]]))
    parts.append(sect("부서 없음으로 가는 사람", "org_unassign", ["계정", "지금 부서", "바뀐 부서"], [(mid(u), o, x) for u, o, x in p["unassign"]]))
    parts.append(sect("지우는 부서", "org_delete_depts", ["부서"], [(n,) for n in p["delete_depts"]]))
    if not n_change and not p["problems"]:
        parts.append('<p class="empty">지금 조직도와 같습니다. 바꿀 것이 없습니다.</p>')
    can = not p["problems"] and n_change and not b["done"]
    main = ('%s%s<p class="crumb"><a href="/admin/org">조직도</a> / <a href="/admin/org/upload">파일로 올리기</a></p>'
            '<p class="sub file-line"><b>%s</b>, %s 불러옴 · %d줄 · %s</p>%s%s'
            '<form method="post" action="/admin/org/upload/%s" class="final-bar">%s<input type="hidden" name="back" value="/admin/org/upload/%s">'
            '<p>%s</p><button class="btn btn-lg js-once" type="submit"%s%s>적용</button></form>') % (
        h1("조직도 파일로 올리기: 바뀌는 점"), acc_tabs("org"), e(b["filename"]), e(b["created"][5:16]), p["rows"],
        "파일과 똑같이 맞추기" if p["mode"] == "full" else "파일에 있는 것만 더하고 고치기", stats, "".join(parts), e(bid), ctx.csrf_input(), e(bid),
        "이미 적용했습니다." if b["done"] else ("고칠 곳이 있어 적용할 수 없습니다." if p["problems"] else
                                         "위 내용대로 조직도를 바꿉니다. 변경 이력에 남고, 부서가 바뀐 사람의 서버 계정 설명(이름,부서)도 맞춥니다."),
        "" if can else " disabled", h("btn_org_apply", "적용"))
    return page(ctx, "조직도 파일로 올리기", "accounts", main, "page_org_preview")


@route("POST", r"/admin/org/upload/([A-Za-z0-9_-]{8,20})")
def upload_apply(ctx, bid):
    summary, r, err = org.upload_apply(bid, ctx.admin, ctx.ip)
    if err:
        return redirect("/admin/org", {"kind": "warn", "title": "조직도를 바꿨지만 서버 계정 설명에 반영하지 못했습니다", "cause": err,
                                       "fix": summary + " · 서버에서 vpn-otp-ctl apply 로 다시 맞추세요"})
    return redirect("/admin/org", {"kind": "ok", "title": "조직도를 파일대로 바꿨습니다",
                                   "fix": "%s · 서버 계정 설명(이름,부서) %d명 바꿈" % (summary, len(r["changed"]))})
