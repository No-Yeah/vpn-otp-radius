"""기록: VPN 인증, VPN 접속, 관리 웹, 열람·다운로드, 변경 이력, 메일 발송, 가림 해제 이력 + CSV 내려받기."""
import csv
import datetime
import io
import json
import urllib.parse

from . import adminsvc, icons, mailer, services, store, util
from .errors import AppError
from .pages_accounts import fail_stats, stat
from .ui import (chip, dialog, field, h, h1, inp, note, page, sel, table, tabs, url_with)
from .util import e
from .web import Resp, redirect, route

LOG_TABS = [("auth", "/admin/logs/auth", "VPN 인증", "tab_auth", False),
            ("sessions", "/admin/logs/sessions", "VPN 접속", "tab_session", False),
            ("web", "/admin/logs/web", "관리 웹", "tab_web", False),
            ("access", "/admin/logs/access", "열람·다운로드", "tab_access", False),
            ("changes", "/admin/logs/changes", "변경 이력", "tab_change", False),
            ("mail", "/admin/logs/mail", "메일 발송", "tab_mail", False),
            ("unmask", "/admin/logs/unmask", "가림 해제 이력", "tab_unmask", True)]
TAB_LABEL = {k: label for k, _, label, _, _ in LOG_TABS}
SHOW_MAX = 1000
CSV_MAX = 200000

PAM_KO = services.PAM_KO
pam_ko = services.pam_ko


def mid(ctx, v):
    """계정처럼 생긴 값만 가린다(시스템, 자동 같은 글자는 그대로)."""
    return ctx.m("id", v) if v and util.USERNAME_RE.match(v) else (v or "")


def dur(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    h_, m_ = sec // 3600, (sec % 3600) // 60
    return "%d시간 %d분" % (h_, m_) if h_ else "%d분" % max(m_, 0 if sec < 60 else 1)


def detail_of(r):
    try:
        return json.loads(r["detail"] or "{}")
    except ValueError:
        return {}


# ---- 조회 조건 -------------------------------------------------------------------
class F:
    def __init__(self, ctx):
        today = util.now().date()
        self.ctx = ctx
        self.frm = self._date(ctx.arg("from"), today - datetime.timedelta(days=6))
        self.to = self._date(ctx.arg("to"), today)
        if self.to < self.frm:
            self.frm, self.to = self.to, self.frm
        self.start = self.frm.strftime("%Y-%m-%d 00:00:00")
        self.end = (self.to + datetime.timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
        for k in ("user", "ip", "result", "cat", "kind", "target", "admin", "subject", "mask", "quiet", "night", "denied", "unknown"):
            setattr(self, k, ctx.arg(k).strip())

    @staticmethod
    def _date(v, default):
        try:
            return datetime.datetime.strptime(v, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return default

    def params(self):
        out = {"from": self.frm.isoformat(), "to": self.to.isoformat()}
        for k in ("user", "ip", "result", "cat", "kind", "target", "admin", "subject", "mask", "quiet", "night", "denied", "unknown"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out

    def range_text(self):
        return "%s ~ %s" % (self.frm.strftime("%m-%d"), self.to.strftime("%m-%d"))


def like(v):
    return "%" + v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def filters(ctx, f, fields, tab):
    out = ['<form class="filters" method="get" action="/admin/logs/%s">' % tab,
           field("시작일", inp("from", f.frm.isoformat(), "date"), "f_from", "조회 조건"),
           field("종료일", inp("to", f.to.isoformat(), "date"), "f_to", "조회 조건")]
    for name, label, kind, key, opts in fields:
        if kind == "select":
            out.append(field(label, sel(name, opts, getattr(f, name)), key, "조회 조건"))
        elif kind == "check":
            out.append('<label class="check"%s><input type="checkbox" name="%s" value="1"%s> %s</label>' % (
                h(key, "조회 조건"), name, " checked" if getattr(f, name) else "", e(label)))
        else:
            out.append(field(label, inp(name, getattr(f, name), placeholder=opts or "전체"), key, "조회 조건"))
    out.append('<div class="actions"><button type="submit" class="btn"%s>조회</button><a class="btn-quiet" href="%s"%s>CSV 내려받기</a></div></form>' % (
        h("btn_query", "조회·내려받기"), e(url_with(ctx, dlg="download")), h("btn_csv", "조회·내려받기")))
    return "".join(out)


def head(ctx, cur, sub):
    s = store.settings_all()
    keep = " 보관 기간 %s년 (관리자·권한 변경은 %d년)." % (s["ret_access"], max(store.RET_FIXED_ADMIN_YEARS, int(s["ret_change"])))
    return '%s%s<p class="sub">%s%s</p>' % (h1("기록"), tabs(LOG_TABS, cur, "기록 종류", "기록 탭"), sub, e(keep))


def count_line(n, extra=""):
    if n > SHOW_MAX:
        return '<p class="sub">최근 %s건만 보여 줍니다 (조건에 맞는 기록 %s건). 전부 보려면 CSV 로 받으세요.%s</p>' % (format(SHOW_MAX, ","), format(n, ","), extra)
    return '<p class="sub">%s건%s</p>' % (format(n, ","), extra)


def log_view(ctx, tab, subjects):
    """가림 해제 중에 기록을 보면 누구의 정보를 봤는지 남긴다."""
    if ctx.unmasked and subjects:
        services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "기록 조회", sorted(set(subjects))[:500], False,
                            "기록 > %s" % TAB_LABEL[tab])


def result_chip(r):
    return {"ok": chip("good", "성공"), "fail": chip("bad", "실패"), "sent": chip("good", "성공"), "failed": chip("bad", "실패"),
            "blocked": chip("bad", "차단(정책)")}.get(r, chip("", r or "-"))


def nas_label(ip, names):
    return "%s%s" % (ip or "-", (" · " + names[ip]) if ip in names else "")


def nas_names():
    from . import config, radclients
    try:
        return {c["ipaddr"]: c["name"] for c in radclients.load(config.RAD_JSON)["clients"]}
    except (OSError, ValueError, KeyError):
        return {}


# ---- 탭별 기록 ---------------------------------------------------------------------
def q_auth(f, limit):
    sql = "FROM events WHERE kind='auth' AND ts>=? AND ts<?"
    args = [f.start, f.end]
    if f.user:
        sql += " AND actor LIKE ? ESCAPE '\\'"
        args.append(like(f.user))
    if f.ip:
        sql += " AND ip LIKE ? ESCAPE '\\'"
        args.append(like(f.ip))
    if f.result in ("ok", "fail"):
        sql += " AND result=?"
        args.append(f.result)
    if f.unknown:
        sql += " AND json_extract(detail,'$.state')='none' AND json_extract(detail,'$.src')='vpn'"
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit]), n


WEB_SRC = {"web-test": "관리 웹 로그인 테스트", "dept-portal": "부서장 화면 로그인", "password-link": "비밀번호 변경 링크", "user-test": "사용자 로그인 테스트",
           "selftest": "자체 시험", "diag": "점검"}


def rec_auth(ctx, r, names):
    d = detail_of(r)
    web = d.get("src") == "web"
    msg = d.get("msg") or ""
    ko = ""
    if r["result"] == "fail":
        ko = {"expired": "비밀번호 사용 기간 지남 (접속 막힘)", "idle": "장기 미사용으로 막힘", "hold": "로그인 임시 중지 중",
              "none": "관리 웹에 없는 계정"}.get(d.get("state"), "") or pam_ko(msg)
    det = "; ".join(x for x in (ko, msg) if x)
    return {"시각": r["ts"], "내용": ("인증 성공" if r["result"] == "ok" else "인증 실패") + (" (%s)" % WEB_SRC.get(d.get("calling"), "관리 웹") if web else ""),
            "결과": "성공" if r["result"] == "ok" else "실패", "계정": mid(ctx, r["actor"]), "접속 IP": ctx.m("ip", r["ip"]),
            "VPN 장비": "관리 웹" if web else nas_label(d.get("nas"), names), "상세": det, "_r": r["result"], "_u": r["actor"]}


def q_mail(f, limit):
    sql = "FROM events WHERE kind='mail' AND ts>=? AND ts<?"
    args = [f.start, f.end]
    if f.user:
        sql += " AND (target LIKE ? ESCAPE '\\' OR json_extract(detail,'$.to') LIKE ? ESCAPE '\\')"
        args += [like(f.user), like(f.user)]
    if f.kind:
        sql += " AND action=?"
        args.append(f.kind)
    if f.result in ("sent", "failed", "blocked"):
        sql += " AND result=?"
        args.append(f.result)
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit]), n


def rec_mail(ctx, r):
    d = detail_of(r)
    return {"시각": r["ts"], "메일 종류": mailer.MAIL_KIND_LABEL.get(r["action"], r["action"]), "받는 계정": mid(ctx, r["target"]),
            "받는 주소": ctx.m("mail", d.get("to", "")), "결과": {"sent": "성공", "failed": "실패", "blocked": "차단(정책)"}.get(r["result"], r["result"]),
            "원인": ctx.mt(d.get("cause") or ""), "조치": d.get("fix") or "", "보낸 사람": mid(ctx, r["actor"]), "_r": r["result"], "_u": r["target"]}


CHG_CATS = ["계정", "조직도", "설정", "RADIUS 장비", "관리자·권한", "백업", "시스템"]


def q_changes(f, limit):
    sql = "FROM events WHERE kind='change' AND ts>=? AND ts<?"
    args = [f.start, f.end]
    if f.kind in CHG_CATS:
        sql += " AND COALESCE(json_extract(detail,'$.category'),'')=?"
        args.append(f.kind)
    if f.target:
        sql += " AND (target LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\')"
        args += [like(f.target), like(f.target)]
    if f.admin:
        sql += " AND actor LIKE ? ESCAPE '\\'"
        args.append(like(f.admin))
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit]), n


def rec_change(ctx, r):
    d = detail_of(r)
    cat = d.get("category") or "기타"
    tgt = mid(ctx, r["target"]) if cat in ("계정", "관리자·권한", "조직도") else (r["target"] or "")
    if "from" in d or "to" in d:
        diff = "%s → %s" % (d.get("from", ""), d.get("to", ""))
    else:
        diff = d.get("diff") or ""
    return {"시각": r["ts"], "구분": cat, "대상": tgt, "작업": r["action"], "바뀐 내용": diff, "한 사람": mid(ctx, r["actor"]),
            "IP": ctx.m("ip", r["ip"]), "결과": "성공" if r["result"] == "ok" else "실패", "_r": r["result"], "_u": r["target"],
            "_from": d.get("from"), "_to": d.get("to")}


ACC_KINDS = ["상세 창 열람", "목록 열람", "목록 검색", "기록 조회", "CSV 내려받기", "조직도 열람", "조직도 내려받기", "접속 이력 재발송",
             "접속 이력 미리보기", "부서장 열람"]


def q_access(f, limit):
    sql = "FROM events WHERE kind='access' AND ts>=? AND ts<?"
    args = [f.start, f.end]
    if f.admin:
        sql += " AND actor LIKE ? ESCAPE '\\'"
        args.append(like(f.admin))
    if f.user:
        sql += " AND actor LIKE ? ESCAPE '\\'"
        args.append(like(f.user))
    if f.subject:
        sql += " AND EXISTS (SELECT 1 FROM json_each(events.detail,'$.subjects') WHERE value LIKE ? ESCAPE '\\')"
        args.append(like(f.subject))
    if f.kind in ACC_KINDS:
        sql += " AND action=?"
        args.append(f.kind)
    if f.mask in ("masked", "unmasked"):
        sql += " AND json_extract(detail,'$.masked')=?"
        args.append(1 if f.mask == "masked" else 0)
    if f.night:
        sql += " AND json_extract(detail,'$.night')=1"
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit]), n


def rec_access(ctx, r):
    d = detail_of(r)
    subs = d.get("subjects") or []
    shown = ", ".join(mid(ctx, s) for s in subs[:5]) + (" 외 %d명" % (len(subs) - 5) if len(subs) > 5 else "")
    return {"시각": r["ts"], "관리자": mid(ctx, r["actor"]), "권한": d.get("role") or "", "IP": ctx.m("ip", r["ip"]), "작업": r["action"],
            "위치": d.get("where") or "", "건수": d.get("count", len(subs)), "열람한 계정": shown, "가림": "가림" if d.get("masked") else "가림 해제",
            "사유": d.get("reason") or "", "밤": "예" if d.get("night") else "", "_subs": subs, "_u": r["actor"]}


UM_KINDS = ["신청", "승인", "반려", "바로 해제", "다시 가림", "자동 다시 가림", "신청 만료"]


def q_unmask(f, limit):
    sql = "FROM events WHERE kind='unmask' AND ts>=? AND ts<?"
    args = [f.start, f.end]
    if f.kind in UM_KINDS:
        sql += " AND action=?"
        args.append(f.kind)
    if f.admin:
        sql += " AND (actor LIKE ? ESCAPE '\\' OR json_extract(detail,'$.handler') LIKE ? ESCAPE '\\')"
        args += [like(f.admin), like(f.admin)]
    if f.user:
        sql += " AND actor LIKE ? ESCAPE '\\'"
        args.append(like(f.user))
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit]), n


def rec_unmask(ctx, r):
    d = detail_of(r)
    hd = d.get("handler") or ""
    if hd and " (" in hd:
        who, rest = hd.split(" (", 1)
        hd = "%s (%s" % (mid(ctx, who), rest)
    return {"시각": r["ts"], "구분": r["action"], "신청자": mid(ctx, r["actor"]), "권한": d.get("role") or "", "IP": ctx.m("ip", r["ip"]),
            "처리자": hd or "-", "사유·내용": d.get("reason") or "", "해제 시간": ("%s분" % d["minutes"]) if d.get("minutes") else "-", "_u": r["actor"]}


# 관리 웹 (묶음)
LOGIN_ACTS = {"관리자 로그인", "관리자 로그인 실패", "로그아웃", "세션 종료", "관리자 계정 잠김", "접속 차단", "최초 관리자 등록 실패"}
USER_ACTS = {"비밀번호 변경(메일 링크)", "비밀번호 변경 실패(링크)", "초기화 링크 OTP 틀림", "로그인 테스트(본인)", "비밀번호 변경(본인)", "비밀번호 초기화(본인)"}
DEPT_ACTS = {"부서장 화면 로그인", "부서장 화면 로그인 실패", "부서장 화면 로그아웃", "부서장 화면 세션 종료"}
SET_ACTS = {"전체 점검 실행", "기록 정기 점검", "메일 연결 시험", "테스트 메일", "기록 무결성 확인", "방화벽 맞춤", "RADIUS 연결 테스트",
            "백업 접속 테스트", "백업 지금 실행", "백업 원격 목록 확인", "백업 파일 검사"}
WEB_CATS = [("login", "로그인·로그아웃"), ("account", "계정 작업"), ("admin", "웹 관리자 관리"), ("user", "사용자 비밀번호 변경(메일 링크)"),
            ("dept", "부서장 화면"), ("settings", "설정·점검"), ("view", "조회·내려받기")]


def web_cat(r, d):
    a = r["action"]
    if r["kind"] == "access" or a == "세션 연장":
        return "view"
    if a in LOGIN_ACTS:
        return "login"
    if a in USER_ACTS:
        return "user"
    if a in DEPT_ACTS:
        return "dept"
    if r["kind"] == "change":
        c = d.get("category")
        if c == "관리자·권한":
            return "admin"
        if c in ("설정", "RADIUS 장비", "시스템", "백업"):
            return "settings"
        return "account"
    if a in ("관리자 잠금 해제", "내 비밀번호 변경") or r["kind"] == "mail" and r["action"] in ("invite", "reregister"):
        return "admin"
    if a in SET_ACTS or (r["kind"] == "mail" and r["action"] == "test"):
        return "settings"
    return "account"


def web_detail(ctx, r, d):
    if r["kind"] == "mail":
        return "%s 메일 → %s%s" % (mailer.MAIL_KIND_LABEL.get(r["action"], r["action"]), ctx.m("mail", d.get("to", "")),
                                  (" · " + ctx.mt(d["cause"])) if d.get("cause") else "")
    if r["kind"] == "access":
        return "%s · %s건%s" % (d.get("where", ""), d.get("count", 0), " · 가림 해제" if not d.get("masked") else "")
    parts = []
    for k in ("cause", "reason", "diff", "note"):
        if d.get(k):
            parts.append(str(d[k]))
    if "from" in d or "to" in d:
        parts.append("%s → %s" % (d.get("from", ""), d.get("to", "")))
    if d.get("path"):
        parts.append("주소 %s" % d["path"])
    if d.get("period"):
        parts.append("%s %s" % (d["period"], d.get("result", "")))
    if d.get("steps"):
        parts.append(" → ".join("%s %s" % (s[0], {"good": "통과", "bad": "실패", "skip": "건너뜀", "warn": "확인 필요"}.get(s[1], s[1])) for s in d["steps"]))
    if "bad" in d and "warn" in d:
        parts.append("문제 %s, 주의 %s" % (d["bad"], d["warn"]))
    if d.get("count") and r["action"] == "초기화 링크 OTP 틀림":
        parts.append("%s번째" % d["count"])
    return ctx.mt(" · ".join(parts))


def q_web(f, limit):
    sql = ("FROM events WHERE ts>=? AND ts<? AND ((sid!='' AND kind IN ('web','change','mail','access')) OR "
           "(sid='' AND kind='web' AND actor!='시스템'))")
    args = [f.start, f.end]
    if f.user:
        sql += " AND (actor LIKE ? ESCAPE '\\' OR target LIKE ? ESCAPE '\\')"
        args += [like(f.user), like(f.user)]
    if f.ip:
        sql += " AND ip LIKE ? ESCAPE '\\'"
        args.append(like(f.ip))
    if f.result in ("ok", "fail"):
        sql += " AND result IN (%s)" % ("'ok','sent'" if f.result == "ok" else "'fail','failed','blocked'")
    if f.denied:
        sql += " AND action='접속 차단'"
    rows = store.q("SELECT * " + sql + " ORDER BY id DESC LIMIT ?", args + [limit])
    out = []
    for r in rows:
        d = detail_of(r)
        c = web_cat(r, d)
        if f.cat and c != f.cat:
            continue
        out.append((r, d, c))
    return out


def rec_web(ctx, r, d, c):
    return {"시각": r["ts"], "분류": dict(WEB_CATS).get(c, c), "한 사람": mid(ctx, r["actor"]), "IP": ctx.m("ip", r["ip"]),
            "작업": r["action"] if r["kind"] != "mail" else "메일 발송", "대상": r["target"] if c == "settings" else mid(ctx, r["target"]),
            "결과": {"ok": "성공", "fail": "실패", "sent": "성공", "failed": "실패", "blocked": "차단(정책)"}.get(r["result"], r["result"]),
            "상세": web_detail(ctx, r, d), "_r": r["result"], "_c": c, "_u": r["target"] or r["actor"]}


def q_sessions(f, limit):
    sql = "FROM vpn_sessions WHERE stopped IS NOT NULL AND started>=? AND started<?"
    args = [f.start, f.end]
    if f.user:
        sql += " AND username LIKE ? ESCAPE '\\'"
        args.append(like(f.user))
    if f.ip:
        sql += " AND (client_ip LIKE ? ESCAPE '\\' OR framed_ip LIKE ? ESCAPE '\\')"
        args += [like(f.ip), like(f.ip)]
    n = store.q1("SELECT COUNT(*) n " + sql, args)["n"]
    return store.q("SELECT * " + sql + " ORDER BY started DESC LIMIT ?", args + [limit]), n


def rec_session(ctx, r, names, accts):
    a = accts.get(r["username"])
    return {"계정": mid(ctx, r["username"]), "이름": ctx.m("name", a["name"]) if a else "", "접속 IP": ctx.m("ip", r["client_ip"]),
            "VPN IP": ctx.m("ip", r["framed_ip"]), "VPN 장비": nas_label(r["nas_ip"], names), "접속": r["started"], "종료": r["stopped"] or "",
            "접속 시간": dur(r["duration"]), "종료 사유": services.CAUSE_KO.get(r["cause"] or "", r["cause"] or "-") + (
                " (%s)" % mid(ctx, r["closed_by"]) if r["closed_by"] else ""), "_u": r["username"]}


# ---- CSV 공통 ---------------------------------------------------------------------
CSV_COLS = {
    "auth": ["시각", "내용", "결과", "계정", "접속 IP", "VPN 장비", "상세"],
    "sessions": ["계정", "이름", "접속 IP", "VPN IP", "VPN 장비", "접속", "종료", "접속 시간", "종료 사유"],
    "web": ["시각", "분류", "한 사람", "IP", "작업", "대상", "결과", "상세"],
    "access": ["시각", "관리자", "권한", "IP", "작업", "위치", "건수", "열람한 계정", "가림", "사유", "밤"],
    "changes": ["시각", "구분", "대상", "작업", "바뀐 내용", "한 사람", "IP", "결과"],
    "mail": ["시각", "메일 종류", "받는 계정", "받는 주소", "결과", "원인", "조치", "보낸 사람"],
    "unmask": ["시각", "구분", "신청자", "권한", "IP", "처리자", "사유·내용", "해제 시간"],
}


def records(ctx, tab, f, limit):
    """(기록 목록, 조건에 맞는 전체 수)"""
    if tab == "auth":
        rows, n = q_auth(f, limit)
        names = nas_names()
        return [rec_auth(ctx, r, names) for r in rows], n
    if tab == "mail":
        rows, n = q_mail(f, limit)
        return [rec_mail(ctx, r) for r in rows], n
    if tab == "changes":
        rows, n = q_changes(f, limit)
        return [rec_change(ctx, r) for r in rows], n
    if tab == "access":
        rows, n = q_access(f, limit)
        return [rec_access(ctx, r) for r in rows], n
    if tab == "unmask":
        rows, n = q_unmask(f, limit)
        return [rec_unmask(ctx, r) for r in rows], n
    if tab == "web":
        items = q_web(f, limit if limit > SHOW_MAX else 20000)
        if not f.quiet and limit <= SHOW_MAX:
            items = [x for x in items if x[2] != "view"]
        return [rec_web(ctx, r, d, c) for r, d, c in items[:limit]], len(items)
    if tab == "sessions":
        rows, n = q_sessions(f, limit)
        names = nas_names()
        accts = {a["username"]: a for a in store.q("SELECT username, name FROM accounts")}
        return [rec_session(ctx, r, names, accts) for r in rows], n
    raise AppError("없는 기록 종류입니다", tab, "")


def can_see(ctx, tab):
    return tab != "unmask" or ctx.role in services.UNMASK_ROLES


def download_dialog(ctx, tab, f, n):
    close = url_with(ctx, dlg=None)
    hidden = "".join('<input type="hidden" name="%s" value="%s">' % (e(k), e(v)) for k, v in f.params().items())
    op = ctx.role not in services.UNMASK_ROLES
    can_unmask = not op or ctx.unmasked
    s = store.settings_all()
    inner = ('<form method="post" action="/admin/logs/%s/csv" class="stack">%s<input type="hidden" name="back" value="%s">%s'
             '<p class="hint">지금 조건의 기록 %s건(%s, %s)을 받습니다. 누가 언제 무엇을 몇 건 받았는지 기록 &gt; 열람·다운로드에 남습니다.</p>'
             '<fieldset class="field radio-set"%s><legend>가림</legend><label class="check"><input type="radio" name="mask" value="masked" checked> 가린 채로 받기 (권장)</label>'
             '<label class="check"><input type="radio" name="mask" value="unmasked"%s> 가림 푼 채로 받기 (사유 필수%s)</label></fieldset>%s'
             '<p class="small muted">%s건 넘게 받으면 관리자와 마스킹 관리자에게 알림이 갑니다. 파일은 서버에 남기지 않으니, 받은 파일은 다 쓰면 지워 주세요.</p>'
             '<div class="dlg-actions"><a class="btn-quiet" href="%s">취소</a><button class="btn" type="submit"%s>내려받기</button></div></form>') % (
        e(tab), ctx.csrf_input(), e(ctx.path_qs), hidden, format(min(n, CSV_MAX), ","), f.range_text(), TAB_LABEL[tab],
        h("f_dl_mask", "입력"), "" if can_unmask else " disabled",
        ", 운영자는 가림 해제 승인을 받은 동안만" + ("" if can_unmask else " · 지금은 승인 없음") if op else "",
        field("사유 (가림 푼 채로 받을 때 필수)", inp("reason", "", maxlength="200", placeholder="예: 감사 자료 제출 (#2050)"), "f_dl_reason", "입력"),
        format(int(s["dl_alert"]), ","), e(close), h("btn_dl_go", "실행"))
    return dialog("dlg_download", "CSV 내려받기", inner, close)


@route("POST", r"/admin/logs/(auth|sessions|web|access|changes|mail|unmask)/csv")
def csv_post(ctx, tab):
    if not can_see(ctx, tab):
        raise AppError("권한이 없습니다", "가림 해제 이력은 관리자와 마스킹 관리자만 받을 수 있습니다", "")
    f = F(ctx)
    unmasked = ctx.arg("mask") == "unmasked"
    reason = ctx.arg("reason").strip()
    if unmasked:
        if not (5 <= len(reason) <= 200):
            raise AppError("사유를 넣으세요", "가림 푼 채로 받으려면 5~200자 사유가 필요합니다", "예: 감사 자료 제출 (#2050)")
        if ctx.role not in services.UNMASK_ROLES and not ctx.unmasked:
            raise AppError("가림 푼 채로 받을 수 없습니다", "운영자는 가림 해제 승인을 받은 동안만 가림 푼 파일을 받을 수 있습니다",
                           "상단 '개인정보 가림'에서 해제를 신청하고 승인받은 뒤 다시 하세요")
    saved = ctx.unmasked
    ctx.unmasked = unmasked
    try:
        recs, n = records(ctx, tab, f, CSV_MAX)
    finally:
        ctx.unmasked = saved
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = CSV_COLS[tab]
    w.writerow(cols)
    for r in recs:
        w.writerow([_csv_safe(r.get(c, "")) for c in cols])
    subjects = set()
    for r in recs:
        subjects.update(r.get("_subs") or [])
        if r.get("_u"):
            subjects.add(r["_u"])
    services.log_access(ctx.admin, ctx.ip, ctx.sess["sid_hash"][:16], "CSV 내려받기", sorted(subjects)[:500], not unmasked,
                        "기록 > %s (%s)" % (TAB_LABEL[tab], f.range_text()), reason, len(recs))
    name = "vpn-otp-%s-%s_%s%s.csv" % (tab, f.frm.strftime("%Y%m%d"), f.to.strftime("%Y%m%d"), "" if not unmasked else "-unmasked")
    return Resp(("﻿" + buf.getvalue()).encode("utf-8"), 200, "text/csv; charset=utf-8",
                headers=[("Content-Disposition", "attachment; filename=%s" % name), ("Cache-Control", "no-store")])


def _csv_safe(v):
    """엑셀에서 수식으로 실행되지 않게 = + - @ 로 시작하는 값 앞에 ' 를 붙인다."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


# ---- 화면 ----------------------------------------------------------------------
def overlay_for(ctx, tab, f, n):
    if ctx.arg("dlg") == "download":
        return download_dialog(ctx, tab, f, n)
    return ""


def fail_card_logs(ctx, s, which):
    nfail, by_ip, by_user = fail_stats(s, which)
    lim = int(s["fail_count"])
    if not any(v["n"] >= lim for v in by_ip.values()) and not any(v["n"] >= lim for v in by_user.values()):
        what = "VPN 로그인" if which == "vpn" else "관리자 로그인·비밀번호 변경"
        return '<p class="quiet-ok"%s>최근 %s시간 동안 %s 실패가 %s회 이상인 IP·계정이 없습니다.</p>' % (
            h("fail_quiet", "실패 알림"), e(s["fail_hours"]), what, e(s["fail_count"]))
    from .pages_accounts import fail_card
    html = fail_card(ctx, s, by_ip, by_user)
    return html.replace("로그인 실패가 많은 IP·계정", "VPN 로그인 실패가 많은 IP·계정" if which == "vpn" else "관리 웹 로그인 실패가 많은 IP·계정")


def simple_table(cols, recs, cells, th_keys=None, group=None):
    return table(cols, [cells(r) for r in recs], th_keys=th_keys, group=group)


@route("GET", r"/admin/logs/?")
def logs_root(ctx):
    return redirect("/admin/logs/auth")


@route("GET", r"/admin/logs/auth")
def logs_auth(ctx):
    s = store.settings_all()
    f = F(ctx)
    recs, n = records(ctx, "auth", f, SHOW_MAX)
    log_view(ctx, "auth", [r["_u"] for r in recs])
    t = simple_table(["시각", "내용", "결과", "계정", "접속 IP", "VPN 장비", "상세"], recs, lambda r: [
        (' class="num"', e(r["시각"])), ("", e(r["내용"])), ("", result_chip(r["_r"])), (' class="id"', e(r["계정"])),
        (' class="id"', e(r["접속 IP"])), (' class="id"', e(r["VPN 장비"])), (' class="detail"', e(r["상세"]))],
        {"VPN 장비": "th_nas", "상세": "th_detail"}, "기록 표")
    main = head(ctx, "auth", "VPN 장비를 거친 로그인 성공·실패입니다. 관리 웹의 로그인 테스트도 '(관리 웹 시험)'으로 남습니다.") + fail_card_logs(ctx, s, "vpn") + \
        filters(ctx, f, [("user", "계정", "text", "f_log_user", ""), ("ip", "접속 IP", "text", "f_log_ip", ""),
                         ("result", "결과", "select", "f_log_result", [("", "전체"), ("ok", "성공"), ("fail", "실패")]),
                         ("unknown", "계정 구분", "select", "f_log_unknown", [("", "전체"), ("1", "등록 안 된 계정만")])], "auth") + \
        count_line(n) + t.replace('class="table-wrap table-scroll"', 'class="table-wrap table-scroll tall"', 1)
    return page(ctx, "기록 · VPN 인증", "logs", main, "page_logs", overlay_for(ctx, "auth", f, n))


@route("GET", r"/admin/logs/sessions")
def logs_sessions(ctx):
    s = store.settings_all()
    f = F(ctx)
    names = nas_names()
    accts = {a["username"]: a for a in store.q("SELECT username, name FROM accounts")}
    live = store.q("SELECT * FROM vpn_sessions WHERE stopped IS NULL ORDER BY started")
    stale_cut = util.ts(util.now() - datetime.timedelta(hours=int(s["stale_hours"])))
    today = util.now().strftime("%Y-%m-%d 00:00:00")
    today_users = {r["username"] for r in store.q("SELECT DISTINCT username FROM vpn_sessions WHERE started>=? OR stopped IS NULL", (today,))}
    today_users |= {r["actor"] for r in store.q("SELECT DISTINCT actor FROM events WHERE kind='auth' AND result='ok' AND ts>=? AND json_extract(detail,'$.src')='vpn'", (today,))}
    n_stale = sum(1 for r in live if (r["last_update"] or r["started"]) < stale_cut)
    stats = '<section class="stats" aria-label="요약">%s%s%s%s</section>' % (
        stat("접속 중인 계정", len({r["username"] for r in live}), "지금", icons.STAT_ONLINE, "tile_online"),
        stat("접속 세션", len(live), "계정 하나에 여러 개 가능", icons.STAT_LAYERS, "tile_sessions"),
        stat("오늘 접속한 계정", len(today_users), "오늘 0시부터", icons.STAT_CALENDAR, "tile_today"),
        stat("갱신 없는 세션", n_stale, "VPN 장비 확인", icons.STAT_CLOCK, "tile_stale"))
    rows = []
    now = util.now()
    for r in live:
        a = accts.get(r["username"])
        last = r["last_update"] or r["started"]
        stale = last < stale_cut
        st = chip("warn", "갱신 없음 %d시간" % ((now - util.parse_ts(last)).total_seconds() // 3600)) if stale else chip("good", "정상")
        if stale:
            st += ('<form method="post" action="/admin/logs/sessions/%d/drop" class="inline">%s<input type="hidden" name="back" value="%s">'
                   '<button class="btn-quiet btn-sm" type="submit"%s>목록에서 정리</button></form>') % (r["id"], ctx.csrf_input(), e(ctx.path_qs), h("btn_drop", "지금 접속 중"))
        rows.append([("", '<a class="id" href="/admin/accounts?u=%s">%s</a><div class="small muted">%s</div>' % (
            e(urllib.parse.quote(r["username"])), e(mid(ctx, r["username"])), e(ctx.m("name", a["name"]) if a else "관리 웹에 없는 계정"))),
            (' class="num"', e(ctx.m("ip", r["client_ip"]))), (' class="num"', e(ctx.m("ip", r["framed_ip"]))), (' class="num"', e(nas_label(r["nas_ip"], names))),
            (' class="num"', e(util.short_ts(r["started"]))), (' class="num"', e(dur((now - util.parse_ts(r["started"])).total_seconds()))),
            (' class="num"', e(util.short_ts(last))), ("", st)])
    live_t = table(["계정", "접속 IP", "VPN IP", "VPN 장비", "접속 시각", "접속 시간", "마지막 확인", "상태"], rows,
                   th_keys={"VPN IP": "th_vpnip", "마지막 확인": "th_lastseen", "상태": "th_sess_status"}, group="지금 접속 중", tid="sess-table")
    live_t = live_t.replace('class="table-wrap table-scroll"', 'class="table-wrap table-scroll tall" tabindex="0" aria-label="접속 중인 세션"', 1)
    if not live:
        live_t = '<p class="empty">지금 접속 중인 세션이 없습니다. VPN 장비가 Accounting(1813)을 보내야 여기에 나옵니다.</p>'
    recs, n = records(ctx, "sessions", f, SHOW_MAX)
    log_view(ctx, "sessions", [r["_u"] for r in recs] + [r["username"] for r in live])
    hist = simple_table(CSV_COLS["sessions"][:1] + CSV_COLS["sessions"][2:], recs, lambda r: [
        ("", '<span class="id">%s</span><div class="small muted">%s</div>' % (e(r["계정"]), e(r["이름"]))), (' class="num"', e(r["접속 IP"])),
        (' class="num"', e(r["VPN IP"])), (' class="num"', e(r["VPN 장비"])), (' class="num"', e(util.short_ts(r["접속"]))),
        (' class="num"', e(util.short_ts(r["종료"]))), (' class="num"', e(r["접속 시간"])), ("", e(r["종료 사유"]))],
        {"종료 사유": "th_end_cause"}, "접속 이력")
    main = (head(ctx, "sessions", "VPN 장비가 보내는 접속 시작·종료 기록(RADIUS Accounting)으로 만듭니다.") +
            '<h2 class="section first"%s>지금 접속 중</h2>%s' % (h("h2_live", "지금 접속 중"), stats) +
            ('<div class="list-tools"><input type="search" data-filter="#sess-table" placeholder="계정, 이름, IP 로 찾기" aria-label="접속 목록 검색" autocomplete="off"%s>'
             '<span class="muted" data-filter-count="#sess-table"></span></div>' % h("sess_search", "지금 접속 중") if live else "") + live_t +
            '<p class="empty" data-filter-empty="#sess-table" hidden>검색어에 맞는 세션이 없습니다.</p>'
            '<h2 class="section"%s>접속 이력</h2>' % h("h2_sess_hist", "접속 이력") +
            filters(ctx, f, [("user", "계정", "text", "f_log_user", ""), ("ip", "접속 IP", "text", "f_log_ip", "")], "sessions") + count_line(n) + hist)
    return page(ctx, "기록 · VPN 접속", "logs", main, "page_sessions", overlay_for(ctx, "sessions", f, n))


@route("POST", r"/admin/logs/sessions/(\d+)/drop")
def session_drop(ctx, sid):
    r = store.q1("SELECT * FROM vpn_sessions WHERE id=? AND stopped IS NULL", (int(sid),))
    if not r:
        raise AppError("정리할 세션이 없습니다", "이미 끝났거나 정리된 세션입니다", "화면을 새로 고치세요")
    now = util.ts()
    dur_s = int((util.now() - util.parse_ts(r["started"])).total_seconds())
    store.x("UPDATE vpn_sessions SET stopped=?, duration=?, cause='목록에서 정리', closed_by=? WHERE id=?", (now, dur_s, ctx.admin["username"], r["id"]))
    store.log("web", "접속 목록 정리", actor=ctx.admin["username"], ip=ctx.ip, target=r["username"],
              detail={"note": "종료 기록이 오지 않은 세션을 목록에서 정리 (실제 VPN 연결은 끊지 않음)", "session": r["session_id"]})
    return redirect(ctx.arg("back") or "/admin/logs/sessions", {"kind": "ok", "title": "세션을 목록에서 정리했습니다",
                                                                  "fix": "실제 VPN 연결을 끊은 것은 아닙니다. 접속 중이면 VPN 장비에서 끊으세요"})


@route("GET", r"/admin/logs/web")
def logs_web(ctx):
    s = store.settings_all()
    f = F(ctx)
    items = q_web(f, 20000)
    n_quiet = sum(1 for x in items if x[2] == "view")
    if not f.quiet:
        items = [x for x in items if x[2] != "view"]
    items = items[:3000]
    groups, order = {}, []
    for r, d, c in items:
        key = r["sid"] or ("single", r["id"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((r, d, c))
    sess_rows = {}
    sids = [k for k in order if isinstance(k, str)]
    for i in range(0, len(sids), 400):
        part = sids[i:i + 400]
        for sr in store.q("SELECT s.*, a.username FROM sessions s LEFT JOIN admins a ON a.id=s.admin_id WHERE substr(s.sid_hash,1,16) IN (%s)" % ",".join("?" * len(part)), part):
            sess_rows[sr["sid_hash"][:16]] = sr
    quiet_by_sid = {}
    if not f.quiet:
        for r in store.q("SELECT sid, COUNT(*) n FROM events WHERE ts>=? AND ts<? AND sid!='' AND (kind='access' OR action='세션 연장') GROUP BY sid", (f.start, f.end)):
            quiet_by_sid[r["sid"]] = r["n"]
    subjects = []
    out = []
    for key in order[:300]:
        evs = list(reversed(groups[key]))
        if isinstance(key, tuple):
            r, d, c = evs[0]
            rec = rec_web(ctx, r, d, c)
            subjects.append(rec["_u"])
            out.append('<div class="single"><span class="sess-time num">%s</span><span>%s</span>%s<span class="id">%s</span><span class="id muted">%s</span>'
                       '<span class="detail">%s</span></div>' % (e(util.short_ts(r["ts"])), e(rec["작업"]), result_chip(rec["_r"]),
                                                                 e(rec["한 사람"]), e(rec["IP"]), e(rec["상세"] or (rec["대상"] and "대상 " + rec["대상"]) or "")))
            continue
        sr = sess_rows.get(key)
        who = sr["username"] if sr and sr["username"] else evs[0][0]["actor"]
        ip = sr["ip"] if sr else evs[0][0]["ip"]
        start = sr["created"] if sr else evs[0][0]["ts"]
        if sr and sr["ended"]:
            endt = ("로그아웃 " if sr["end_reason"] == "로그아웃" else "세션 만료 ") + sr["ended"][11:16]
        elif sr:
            endt = "접속 중"
        else:
            endt = ""
        n_act = sum(1 for x in evs if x[2] != "view")
        n_view = sum(1 for x in evs if x[2] == "view") + quiet_by_sid.get(key, 0)
        trs = []
        for r, d, c in evs:
            rec = rec_web(ctx, r, d, c)
            subjects.append(rec["_u"])
            trs.append('<tr class="cat-%s"><td class="num">%s</td><td>%s</td><td class="id">%s</td><td>%s</td><td class="detail">%s</td></tr>' % (
                c, e(r["ts"][11:19]), e(rec["작업"]), e(rec["대상"]), result_chip(rec["_r"]), e(rec["상세"])))
        out.append('<details class="sess"%s><summary><span class="sess-time num">%s</span><span class="id sess-who">%s</span><span class="id muted">%s</span>'
                   '<span class="sess-end">%s</span><span class="chip">작업 %d건, 조회 %d건</span></summary>'
                   '<table class="log acts"><thead><tr><th>시각</th><th>작업</th><th>대상</th><th>결과</th><th>상세</th></tr></thead><tbody>%s</tbody></table></details>' % (
                       " open" if not out else "", e(start[:16]), e(mid(ctx, who)), e(ctx.m("ip", ip)), e(endt), n_act, n_view, "".join(trs)))
    log_view(ctx, "web", subjects)
    nb = sum(1 for k in order if isinstance(k, str))
    body = '<div class="sess-list"%s>%s</div>' % (h("web_bundles", "기록 묶음"), "".join(out)) if out else '<p class="empty">조건에 맞는 기록이 없습니다.</p>'
    main = (head(ctx, "web", "관리 화면 로그인부터 로그아웃까지 한 묶음으로, 그 사이에 한 작업(계정 생성·삭제, 비밀번호 변경, OTP 재발급, 메일 발송, 설정 변경, 조회·내려받기)을 남깁니다. "
                 "사용자가 메일 링크로 비밀번호를 바꾼 기록과 허용 IP 밖 접근도 여기에 나옵니다.") + fail_card_logs(ctx, s, "web") +
            filters(ctx, f, [("user", "계정", "text", "f_log_user", ""), ("ip", "접속 IP", "text", "f_log_ip", ""),
                             ("cat", "작업 종류", "select", "f_log_cat", [("", "전체")] + WEB_CATS),
                             ("result", "결과", "select", "f_log_result", [("", "전체"), ("ok", "성공"), ("fail", "실패")]),
                             ("quiet", "조회·세션 연장 기록도 보기", "check", "chk_quiet", None)], "web") +
            '<p class="sub">묶음 %d개, 기록 %s건%s%s</p>' % (nb, format(len(items), ","), "" if f.quiet else " (조회·세션 연장 %s건 숨김)" % format(n_quiet, ","),
                                                         " · 최근 300묶음만 보여 줍니다" if len(order) > 300 else "") + body)
    return page(ctx, "기록 · 관리 웹", "logs", main, "page_logs", overlay_for(ctx, "web", f, len(items)))


def review_due_note(s=None):
    s = s or store.settings_all()
    name, start, end, due = services.review_period(s)
    if store.q1("SELECT 1 FROM reviews WHERE period=?", (name,)):
        return ""
    late = util.ts() > due
    return ('<div class="note note-%s" role="status"%s><strong>%s 기록 정기 점검을 아직 하지 않았습니다.</strong> 기한 %s%s. '
            '<a href="/admin/settings/check">점검하러 가기</a></div>') % ("bad" if late else "warn", h("review_due", "요약"), e(name), e(due[5:10]),
                                                                       " (지남)" if late else "")


def _link_chip(cls, href, text):
    return '<a class="chip%s" href="%s">%s</a>' % (" chip-" + cls if cls else "", e(href), e(text))


@route("GET", r"/admin/logs/access")
def logs_access(ctx):
    f = F(ctx)
    recs, n = records(ctx, "access", f, SHOW_MAX)
    week = util.ts(util.now() - datetime.timedelta(days=7))
    cnt = {r["action"]: r["n"] for r in store.q("SELECT action, COUNT(*) n FROM events WHERE kind='access' AND ts>? GROUP BY action", (week,))}
    dl_un = store.q1("SELECT COUNT(*) n FROM events WHERE kind='access' AND action='CSV 내려받기' AND ts>? AND json_extract(detail,'$.masked')=0", (week,))["n"]
    night = store.q1("SELECT COUNT(*) n FROM events WHERE kind='access' AND ts>? AND json_extract(detail,'$.night')=1", (week,))["n"]
    wf = (util.now() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    base = "/admin/logs/access?from=%s&to=%s" % (wf, util.now().strftime("%Y-%m-%d"))
    summ = '<div class="sum-row"%s><span class="muted">최근 7일</span>%s%s%s%s</div>' % (
        h("access_summary", "요약"),
        _link_chip("", base + "&kind=" + urllib.parse.quote("상세 창 열람"), "열람 %d" % (cnt.get("상세 창 열람", 0) + cnt.get("목록 열람", 0) + cnt.get("기록 조회", 0))),
        _link_chip("", base + "&kind=" + urllib.parse.quote("목록 검색"), "검색 %d" % cnt.get("목록 검색", 0)),
        _link_chip("", base + "&kind=" + urllib.parse.quote("CSV 내려받기"), "다운로드 %d (가림 해제 %d)" % (cnt.get("CSV 내려받기", 0), dl_un)),
        _link_chip("warn" if night else "", base + "&night=1", "밤 열람 %d" % night))
    rows = [[(' class="num"', e(util.short_ts(r["시각"]))),
             ("", '<span class="id">%s</span> <span class="muted small">%s</span><div class="small muted num">%s</div>' % (e(r["관리자"]), e(r["권한"]), e(r["IP"]))),
             ("", '<strong class="nowrap">%s</strong>%s<div class="small muted">%s · %s건</div>' % (
                 e(r["작업"]), ' <span class="chip chip-warn">밤</span>' if r["밤"] else "", e(r["위치"]), e(r["건수"]))),
             ("", '<span class="id">%s</span>' % e(r["열람한 계정"] or "-")), (' class="nowrap"', chip("" if r["가림"] == "가림" else "warn", r["가림"])),
             (' class="detail"', e(r["사유"] or "-"))] for r in recs]
    log_view(ctx, "access", [s_ for r in recs for s_ in r["_subs"]])
    main = (head(ctx, "access", "관리자가 누구의 개인정보를 언제 봤는지, CSV·조직도 내려받기, 접속 이력 재발송, 부서장 화면 열람을 남깁니다.") + review_due_note() + summ +
            filters(ctx, f, [("admin", "관리자", "text", "f_chg_admin", "관리자 계정"), ("subject", "열람한 계정", "text", "f_acc_subject", "VPN 계정"),
                             ("kind", "작업", "select", "f_acc_kind", [("", "전체")] + ACC_KINDS),
                             ("mask", "가림", "select", "f_acc_mask", [("", "전체"), ("masked", "가림"), ("unmasked", "가림 해제")])], "access") +
            count_line(n) + table(["시각", "관리자 (권한·IP)", "작업 (위치·건수)", "열람한 계정", "가림", "사유"], rows,
                                  th_keys={"열람한 계정": "th_acc_subject", "사유": "th_acc_reason"}, group="열람 표"))
    return page(ctx, "기록 · 열람·다운로드", "logs", main, "page_logs", overlay_for(ctx, "access", f, n))


@route("GET", r"/admin/logs/changes")
def logs_changes(ctx):
    f = F(ctx)
    recs, n = records(ctx, "changes", f, SHOW_MAX)
    rows = []
    for r in recs:
        if r["_from"] is not None or r["_to"] is not None:
            diff = '<span class="from">%s</span><span class="arrow">→</span>%s' % (e(r["_from"] or ""), e(r["_to"] or ""))
        else:
            diff = e(r["바뀐 내용"])
        rows.append([(' class="num"', e(util.short_ts(r["시각"]))),
                     (' class="nowrap"', '%s<div class="id">%s</div>' % (chip("ink" if r["구분"] == "관리자·권한" else "", r["구분"]), e(r["대상"]))),
                     ("", e(r["작업"])), (' class="detail"', diff),
                     ("", '<span class="id">%s</span><div class="small muted num">%s</div>' % (e(r["한 사람"]), e(r["IP"] or "-"))), ("", result_chip(r["_r"]))])
    log_view(ctx, "changes", [r["_u"] for r in recs])
    main = (head(ctx, "changes", "계정, 설정, RADIUS 장비, 관리자·권한을 바꾼 기록을 한 표에 모았습니다.") +
            filters(ctx, f, [("kind", "대상 구분", "select", "f_chg_kind", [("", "전체")] + [(c, c if c != "시스템" else "시스템(파기)") for c in CHG_CATS]),
                             ("target", "대상", "text", "f_chg_target", "계정, 설정 항목, 장비 이름"), ("admin", "한 사람", "text", "f_chg_admin", "관리자 계정")], "changes") +
            count_line(n, " · 비밀번호, OTP 시크릿, RADIUS 비밀키 값은 남기지 않습니다.") +
            table(["시각", "대상", "항목·작업", "바뀐 내용", "한 사람 (IP)", "결과"], rows, th_keys={"바뀐 내용": "th_chg_diff"}, group="변경 이력 표"))
    return page(ctx, "기록 · 변경 이력", "logs", main, "page_logs", overlay_for(ctx, "changes", f, n))


@route("GET", r"/admin/logs/mail")
def logs_mail(ctx):
    f = F(ctx)
    recs, n = records(ctx, "mail", f, SHOW_MAX)
    week = util.ts(util.now() - datetime.timedelta(days=7))
    cnt = {r["result"]: r["n"] for r in store.q("SELECT result, COUNT(*) n FROM events WHERE kind='mail' AND ts>? GROUP BY result", (week,))}
    wf = (util.now() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    base = "/admin/logs/mail?from=%s&to=%s&result=" % (wf, util.now().strftime("%Y-%m-%d"))
    summ = '<div class="sum-row"%s><span class="muted">최근 7일</span>%s%s%s</div>' % (
        h("mail_summary", "요약"), _link_chip("good", base + "sent", "성공 %d" % cnt.get("sent", 0)),
        _link_chip("bad" if cnt.get("failed") else "", base + "failed", "실패 %d" % cnt.get("failed", 0)),
        _link_chip("bad" if cnt.get("blocked") else "", base + "blocked", "차단(정책) %d" % cnt.get("blocked", 0)))
    rows = [[(' class="num"', e(util.short_ts(r["시각"]))), ("", e(r["메일 종류"])),
             ("", '<span class="id">%s</span><div class="small muted">%s</div>' % (e(r["받는 계정"] or "-"), e(r["받는 주소"]))), ("", result_chip(r["_r"])),
             (' class="detail"', e(r["원인"] or "-") + ('<div class="small muted">조치: %s</div>' % e(r["조치"]) if r["조치"] else "")), (' class="id"', e(r["보낸 사람"]))]
            for r in recs]
    log_view(ctx, "mail", [r["_u"] for r in recs])
    kinds = [("", "전체")] + [(k, v) for k, v in mailer.MAIL_KIND_LABEL.items()]
    main = (head(ctx, "mail", "OTP 등록 메일, 비밀번호 변경·초기화 링크, 관리자 초대, 알림, 테스트 메일을 보낸 결과입니다.") + summ +
            filters(ctx, f, [("user", "계정·주소", "text", "f_log_user", ""), ("kind", "메일 종류", "select", "f_mail_kind", kinds),
                             ("result", "결과", "select", "f_mail_result", [("", "전체"), ("sent", "성공"), ("failed", "실패"), ("blocked", "차단(정책)")])], "mail") +
            count_line(n) + table(["시각", "메일 종류", "받는 계정·주소", "결과", "원인", "보낸 사람"], rows, th_keys={"원인": "th_mail_cause"}, group="메일 표"))
    return page(ctx, "기록 · 메일 발송", "logs", main, "page_logs", overlay_for(ctx, "mail", f, n))


UM_CHIP = {"신청": "warn", "승인": "good", "반려": "bad", "바로 해제": "ink"}


@route("GET", r"/admin/logs/unmask")
def logs_unmask(ctx):
    if not can_see(ctx, "unmask"):
        main = (h1("기록") + tabs(LOG_TABS, "unmask", "기록 종류", "기록 탭") + '<p class="sub">개인정보 가림 해제 이력입니다.</p>'
                '<section class="denied"%s><h2>권한이 없습니다</h2><p>가림 해제 이력은 관리자와 마스킹 관리자만 볼 수 있습니다. 지금 권한은 <b>%s</b>입니다.</p>'
                '<p class="muted">필요하면 관리자에게 권한 변경을 요청하세요. 권한은 설정 &gt; 관리자·권한에서 바꿉니다.</p></section>') % (
            h("unmask_denied", "권한"), e(adminsvc.ROLES.get(ctx.role, ctx.role)))
        store.log("web", "권한 없는 화면 접근", actor=ctx.admin["username"], ip=ctx.ip, result="fail", detail={"path": "기록 > 가림 해제 이력"})
        r = page(ctx, "기록 · 가림 해제 이력", "logs", main, "page_unmask_denied")
        return Resp(r, 403)
    f = F(ctx)
    recs, n = records(ctx, "unmask", f, SHOW_MAX)
    pend = services.pending_requests()
    items = "".join(
        '<div class="pend-item"><div class="pend-top"><strong class="id">%s</strong>%s<span class="muted">%s 신청 · %d분 · %s</span></div>'
        '<p>사유: %s</p><form method="post" action="/admin/unmask/%d/handle" class="pend-actions">%s<input type="hidden" name="next" value="%s">'
        '<input name="reject_reason" placeholder="반려 이유 (반려할 때)" aria-label="반려 이유">'
        '<button type="submit" name="act" value="reject" class="btn-quiet btn-sm"%s>반려</button>'
        '<button type="submit" name="act" value="approve" class="btn btn-sm"%s>승인</button></form></div>' % (
            e(mid(ctx, r["username"])), chip("", adminsvc.ROLES.get(r["role"], r["role"])), e(r["created"][5:16]), r["minutes"], e(ctx.m("ip", r["ip"])),
            e(r["reason"]), r["id"], ctx.csrf_input(), e(ctx.path_qs), h("btn_reject", "승인 대기"), h("btn_approve", "승인 대기")) for r in pend)
    panel = '<section class="panel pending-panel"%s><h2>승인 대기 <span class="count">%d건</span></h2>%s</section>' % (
        h("unmask_pending", "승인 대기"), len(pend), items or '<p class="muted">승인 대기 중인 신청이 없습니다.</p>')
    rows = [[(' class="num"', e(util.short_ts(r["시각"]))), (' class="nowrap"', chip(UM_CHIP.get(r["구분"], ""), r["구분"])),
             ("", '<span class="id">%s</span> <span class="muted small">%s</span><div class="small muted num">%s</div>' % (e(r["신청자"]), e(r["권한"]), e(r["IP"]))),
             ("", e(r["처리자"])), (' class="detail"', e(r["사유·내용"])), (' class="num"', e(r["해제 시간"]))] for r in recs]
    main = (head(ctx, "unmask", "개인정보 가림 해제 신청·승인·반려·바로 해제·자동 다시 가림·신청 만료를 모두 남깁니다.") + panel +
            filters(ctx, f, [("kind", "구분", "select", "f_um_kind", [("", "전체")] + UM_KINDS), ("admin", "신청자·처리자", "text", "f_chg_admin", "관리자 계정")], "unmask") +
            count_line(n, " · 관리자와 마스킹 관리자만 볼 수 있습니다.") +
            table(["시각", "구분", "신청자 (권한·IP)", "처리자", "사유·내용", "해제 시간"], rows, th_keys={"구분": "th_um_kind", "처리자": "th_um_handler"}, group="이력 표"))
    return page(ctx, "기록 · 가림 해제 이력", "logs", main, "page_unmask_log", overlay_for(ctx, "unmask", f, n))
