"""설정(일반·메일·관리자·권한·개인정보 보호·점검), RADIUS 장비, 세션 연장·로그아웃, 가림 해제 처리."""
import datetime
import json
import os
import secrets
import string

from . import accounts, adminsvc, config, hclient, mailer, radclients, services, store, util
from .errors import AppError
from .ui import (HELP_BTN, chip, dialog, field, h, h1, inp, note, page, sel, state_chip, table, tabs, why)
from .util import e
from .web import SECURE, Resp, redirect, route, safe_next

SET_TABS = [("general", "/admin/settings/general", "일반", "stab_general", False),
            ("mail", "/admin/settings/mail", "메일", "stab_mail", False),
            ("admins", "/admin/settings/admins", "관리자·권한", "stab_admins", False),
            ("report", "/admin/settings/report", "월간 접속 이력", "stab_report", False),
            ("backup", "/admin/settings/backup", "백업", "stab_backup", False),
            ("privacy", "/admin/settings/privacy", "개인정보 보호", "stab_privacy", False),
            ("check", "/admin/settings/check", "점검", "stab_check", False)]

LABELS = {"admin_cidrs": "관리 화면 허용 IP", "company_cidrs": "비밀번호 변경 링크 허용 IP", "idle_minutes": "자동 로그아웃(분)",
          "fail_count": "실패 알림 기준", "fail_hours": "실패 세는 기간", "reset_auto": "초기화 링크 자동 발송", "reset_count": "연속 실패 기준",
          "reset_hours": "초기화 링크 유효", "reset_cool": "재발송 간격", "issuer": "OTP 앱 이름", "portal_url": "비밀번호 변경 화면 주소",
          "link_days": "변경 링크 유효(일)", "smtp_host": "메일 서버", "smtp_port": "포트", "smtp_security": "암호화", "smtp_verify": "인증서 검증",
          "smtp_from": "보내는 주소", "smtp_user": "SMTP 계정", "mail_domains": "메일 허용 도메인", "unmask_default": "기본 해제 시간",
          "unmask_max": "최대 해제 시간", "req_expire": "신청 만료 시간", "ret_access": "접속기록 보관(년)", "ret_mail": "메일·가림 해제 보관(년)",
          "ret_change": "변경 이력 보관(년)", "admin_fail": "관리자 연속 실패 기준", "admin_lock": "관리자 잠금(분)", "dl_alert": "대량 다운로드 기준",
          "syslog_target": "기록 사본 서버", "idle_vpn": "VPN 계정 장기 미사용(일)", "idle_admin": "웹 관리자 장기 미사용(일)",
          "review_cycle": "정기 점검 주기", "review_due": "정기 점검 기한(일)", "stale_hours": "갱신 없는 세션 기준(시간)",
          "pw_max_months": "비밀번호 사용 기간(개월)", "pw_notice_days": "안내 메일 시작(기한 며칠 전)", "pw_link_days": "초기화 링크 유효(일)",
          "pw_mail": "기간 안내 메일", "idle_vpn_action": "장기 미사용 처리",
          "report_on": "월간 접속 이력 자동 발송", "report_hour": "월간 메일 보내는 시각", "report_heads": "부서장 메일", "report_since": "자동 발송 켠 시각"}


def fmt(v):
    if v in ("notify", "block"):
        return {"notify": "알림만", "block": "로그인 막기"}[v]
    if isinstance(v, bool):
        return "켬" if v else "끔"
    if isinstance(v, list):
        return ", ".join(v) or "없음"
    return "없음" if v in ("", None) else str(v)


def save_settings(ctx, section, new, extra=None):
    cur = store.settings_all()
    changed = []
    for k, v in new.items():
        if cur.get(k) != v:
            store.set_setting(k, v)
            changed.append("%s %s → %s" % (LABELS.get(k, k), fmt(cur.get(k)), fmt(v)))
    changed += extra or []
    if changed:
        store.log("change", "설정 변경", actor=ctx.admin["username"], ip=ctx.ip, target=section,
                  detail={"category": "설정", "diff": " · ".join(changed)})
    return changed


def num(ctx, name, lo, hi, label):
    v = ctx.arg(name).strip()
    try:
        n = int(v)
    except ValueError:
        raise AppError("%s 값이 숫자가 아닙니다" % label, "값: %s" % (v or "비어 있음"), "%d~%d 사이 숫자를 넣으세요" % (lo, hi))
    if not (lo <= n <= hi):
        raise AppError("%s 값이 범위를 벗어났습니다" % label, "값: %d" % n, "%d~%d 사이로 넣으세요" % (lo, hi))
    return n


def saved(back, changed, what):
    if not changed:
        return redirect(back, {"kind": "ok", "title": "%s: 바뀐 값이 없습니다" % what})
    return redirect(back, {"kind": "ok", "title": "%s 저장했습니다" % what, "fix": "바뀐 항목: " + " · ".join(changed)[:400]})


def shead(ctx, cur):
    return '%s%s<p class="sub">저장하면 바로 적용됩니다. 비밀번호 값은 화면에 다시 보여 주지 않고, 바뀐 항목은 기록 &gt; 변경 이력에 남습니다.</p>' % (
        h1("설정"), tabs(SET_TABS, cur, "설정 항목", "설정 탭"))


def textarea(name, lines, rows=3, ph=""):
    return '<textarea name="%s" rows="%d" spellcheck="false" placeholder="%s">%s</textarea>' % (e(name), rows, e(ph), e("\n".join(lines)))


def fw_line():
    try:
        st = hclient.call("fw_status", timeout=20)
    except AppError as exc:
        return "방화벽 상태를 확인하지 못했습니다 (%s)" % exc.cause
    if st["state"] == "active":
        return "방화벽: ufw 켜짐, 관리 웹(443·80) 허용 규칙 %d개" % len(st.get("rules", []))
    if st["state"] == "inactive":
        return "방화벽: ufw 꺼짐. 서버 앞 방화벽에서 443 을 허용 대역에만 열어 두세요"
    return "방화벽: ufw 없음. 서버 앞 방화벽에서 443 을 허용 대역에만 열어 두세요"


# ---- 공통: 연장 · 로그아웃 · 가림 해제 ------------------------------------------------------
@route("POST", r"/admin/extend")
def extend(ctx):
    store.log("web", "세션 연장", actor=ctx.admin["username"], ip=ctx.ip)
    return redirect(safe_next(ctx.arg("next")))


@route("POST", r"/admin/logout")
def logout(ctx):
    adminsvc.end_session(ctx.sess, "로그아웃")
    r = redirect("/admin/login", {"kind": "ok", "title": "로그아웃했습니다"})
    r.headers.append(("Set-Cookie", "vs=; Path=/; Max-Age=0; HttpOnly%s; SameSite=Strict" % SECURE))
    return r


@route("POST", r"/admin/unmask")
def unmask_go(ctx):
    services.unmask_direct(ctx.admin, ctx.sess, ctx.arg("reason"), ctx.arg("minutes"), ctx.ip)
    return redirect(_strip_dlg(ctx.arg("next")), {"kind": "warn", "title": "개인정보 가림을 풀었습니다 (%s분)" % ctx.arg("minutes"),
                                                   "fix": "시간이 끝나면 자동으로 다시 가립니다. 다 봤으면 상단 '다시 가리기'를 누르세요"})


def _strip_dlg(n):
    n = safe_next(n)
    import urllib.parse
    u = urllib.parse.urlsplit(n)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k != "dlg"]
    return u.path + ("?" + urllib.parse.urlencode(q) if q else "")


@route("POST", r"/admin/unmask/request")
def unmask_req(ctx):
    services.unmask_request(ctx.admin, ctx.arg("reason"), ctx.arg("minutes"), ctx.ip)
    return redirect(_strip_dlg(ctx.arg("next")), {"kind": "ok", "title": "가림 해제를 신청했습니다",
                                                   "fix": "관리자나 마스킹 관리자가 승인하면 정한 시간 동안 풀립니다. %s분 안에 처리되지 않으면 신청이 만료됩니다" % store.setting("req_expire")})


@route("POST", r"/admin/unmask/end")
def unmask_end(ctx):
    services.unmask_end(ctx.admin, ctx.sess, ctx.ip)
    return redirect(_strip_dlg(ctx.arg("next")), {"kind": "ok", "title": "개인정보를 다시 가렸습니다"})


@route("POST", r"/admin/unmask/(\d+)/handle")
def unmask_handle(ctx, rid):
    ok = ctx.arg("act") == "approve"
    services.handle_request(ctx.admin, int(rid), ok, ctx.arg("reject_reason"), ctx.ip)
    return redirect(_strip_dlg(ctx.arg("next")), {"kind": "ok", "title": "승인했습니다" if ok else "반려했습니다",
                                                   "fix": "신청자 화면은 정한 시간 동안 가림이 풀리고, 끝나면 자동으로 다시 가립니다" if ok else "반려 이유가 기록에 남습니다"})


# ---- 일반 ---------------------------------------------------------------------------
@route("GET", r"/admin/settings/?")
def settings_root(ctx):
    return redirect("/admin/settings/general")


@route("GET", r"/admin/settings/general")
def general(ctx):
    s = store.settings_all()
    has_init = bool(accounts.initial_password())
    portal_warn = "" if (s["portal_url"] or "").startswith("https://") else '<small class="warn-text">https:// 로 시작해야 비밀번호가 암호화되어 전송됩니다.</small>'
    main = shead(ctx, "general") + (
        '<section class="panel"><h2 id="access">접속 허용 IP</h2><p class="sub">웹 접속 IP 검증에 쓰는 목록입니다. 저장하면 서버 방화벽(ufw)에도 함께 반영됩니다.</p>'
        '<form class="stack form-wide" method="post" action="/admin/settings/general">%s<input type="hidden" name="section" value="access"><input type="hidden" name="back" value="/admin/settings/general">'
        '<label class="field"%s><span>관리 화면 허용 IP</span>%s<small>한 줄에 하나, IP 또는 CIDR (예: 10.10.5.0/24). 지금 접속한 IP <code>%s</code> 가 빠지면 저장하지 않습니다.</small></label>'
        '<label class="field"%s><span>비밀번호 변경 링크 허용 IP</span>%s<small>메일의 비밀번호 변경 링크를 열 수 있는 자사 대역. 관리 화면 허용 IP 에서도 열립니다.</small></label>'
        '<p class="hint"%s>%s</p><div class="actions"><button class="btn" type="submit"%s>접속 허용 IP 저장</button></div></form></section>') % (
        ctx.csrf_input(), h("f_admin_cidrs", "접속 허용 IP"), textarea("admin_cidrs", s["admin_cidrs"]), e(ctx.m("ip", ctx.ip)),
        h("f_company_cidrs", "접속 허용 IP"), textarea("company_cidrs", s["company_cidrs"]), h("fw_status", "접속 허용 IP"), e(fw_line()),
        h("btn_save_access", "접속 허용 IP")) + (
        '<section class="panel"><h2 id="session">세션·실패 처리</h2><p class="sub">관리 화면 자동 로그아웃, 로그인 실패 알림 기준, 연속 실패 시 초기화 링크 자동 발송 설정입니다.</p>'
        '<form class="stack form-wide" method="post" action="/admin/settings/general">%s<input type="hidden" name="section" value="session"><input type="hidden" name="back" value="/admin/settings/general#session">'
        '%s<div class="row2">%s%s</div><small class="hint">이 기간 동안 기준 횟수 이상 로그인에 실패한 IP·계정을 계정 관리와 기록 화면 위에 따로 보여 줍니다.</small>'
        '<label class="check"%s><input type="checkbox" name="reset_auto" value="1"%s> VPN 로그인 연속 실패가 기준을 넘으면 등록된 메일로 1회용 비밀번호 초기화 링크 보내기</label>'
        '<div class="row3">%s%s%s</div><small class="hint">예: 기준 5회면 6번째 연속 실패 때 보냅니다. 로그인에 성공하면 연속 실패 수는 0으로 돌아갑니다. 초기화 링크는 현재 비밀번호 없이 OTP 로 본인을 확인합니다.</small>'
        '<div class="actions"><button class="btn" type="submit"%s>세션·실패 처리 저장</button></div></form></section>') % (
        ctx.csrf_input(),
        field("자동 로그아웃 (분)", inp("idle_minutes", s["idle_minutes"], "number", min="5", max="240", required="required"), "f_idle", "세션·실패 알림",
              hint="마지막 활동 또는 '연장' 후 이 시간이 지나면 로그아웃됩니다. 기본 30분."),
        field("실패 알림 기준 (회)", inp("fail_count", s["fail_count"], "number", min="3", max="100", required="required"), "f_fail_count", "세션·실패 알림"),
        field("실패를 세는 기간 (시간)", inp("fail_hours", s["fail_hours"], "number", min="1", max="168", required="required"), "f_fail_hours", "세션·실패 알림"),
        h("chk_reset_auto", "초기화 링크 자동 발송"), " checked" if s["reset_auto"] else "",
        field("연속 실패 기준 (회)", inp("reset_count", s["reset_count"], "number", min="3", max="20", required="required"), "f_reset_count", "초기화 링크 자동 발송"),
        field("초기화 링크 유효 (시간)", inp("reset_hours", s["reset_hours"], "number", min="1", max="168", required="required"), "f_reset_hours", "초기화 링크 자동 발송"),
        field("같은 계정 재발송 간격 (시간)", inp("reset_cool", s["reset_cool"], "number", min="1", max="168", required="required"), "f_reset_cool", "초기화 링크 자동 발송"),
        h("btn_save_session", "초기화 링크 자동 발송")) + (
        '<section class="panel"><h2 id="account">계정·링크</h2><p class="sub">새 계정에 쓰는 초기 비밀번호와 메일로 보내는 비밀번호 변경 링크 설정입니다.</p>'
        '<form class="stack form-wide" method="post" action="/admin/settings/general">%s<input type="hidden" name="section" value="account"><input type="hidden" name="back" value="/admin/settings/general#account">'
        '<label class="field"%s><span>초기 비밀번호 %s</span>%s</label>%s%s'
        '<label class="field"%s><span>비밀번호 변경 화면 주소 (메일 링크의 앞부분)</span>%s<small>메일에는 이 주소 뒤에 1회용 값이 붙은 링크가 들어갑니다.</small>%s</label>%s'
        '<div class="actions"><button class="btn" type="submit"%s>계정·링크 설정 저장</button></div></form></section>') % (
        ctx.csrf_input(), h("f_initial", "계정·링크"), chip("good", "설정됨") if has_init else chip("bad", "없음"),
        inp("initial1", "", "password", autocomplete="new-password", maxlength="64", placeholder="바꿀 때만 입력"),
        field("초기 비밀번호 확인", inp("initial2", "", "password", autocomplete="new-password", maxlength="64")),
        field("OTP 앱에 보일 이름", inp("issuer", s["issuer"], maxlength="30", required="required"), "f_issuer", "계정·링크"),
        h("f_portal", "계정·링크"), inp("portal_url", s["portal_url"], placeholder="https://10.0.0.5/password"), portal_warn,
        field("비밀번호 변경 링크 유효기간 (일)", inp("link_days", s["link_days"], "number", min="1", max="90", required="required"), "f_link_days", "계정·링크",
              hint="한 번 쓰면 기간과 상관없이 바로 만료됩니다. 메일 재발송 시 새 링크가 가고 이전 링크는 만료됩니다."),
        h("btn_save_account", "계정·링크")) + pwage_panel(ctx, s)
    return page(ctx, "설정 · 일반", "settings", main, "page_settings")


def pwage_panel(ctx, s):
    rows = accounts.all_accounts()
    st = [accounts.pw_state(a, s)[0] for a in rows]
    n_exp = sum(1 for a, x in zip(rows, st) if a["pw_expired"] or x == "expired")
    n_soon = st.count("soon")
    months = int(s.get("pw_max_months") or 0)
    now_line = ('지금: 기간 지남(접속 막힘) <a href="/admin/accounts?f=expired"><b>%d명</b></a> · %d일 안에 기한 <a href="/admin/accounts?f=soon"><b>%d명</b></a>' % (
        n_exp, int(s["pw_notice_days"]), n_soon)) if months else "지금: 정책 꺼짐 (사용 기간 0)"
    return ('<section class="panel"%s><h2 id="pwage">비밀번호 사용 기간</h2><p class="sub">정한 개월 수 안에 VPN 비밀번호를 바꾸지 않으면 VPN 접속을 막습니다. '
            '기한 전과 기한이 지났을 때 각 사용자의 등록된 메일로 비밀번호 초기화 링크(휴대폰 OTP 로 본인 확인)를 보냅니다. 새 비밀번호를 정하면 바로 풀립니다.</p>'
            '<form class="stack form-wide" method="post" action="/admin/settings/general">%s<input type="hidden" name="section" value="pwage"><input type="hidden" name="back" value="/admin/settings/general#pwage">'
            '<div class="row3">%s%s%s</div>'
            '<label class="check"%s><input type="checkbox" name="pw_mail" value="1"%s> 기한 전 안내와 기한 지남 안내를 등록된 메일로 보내기 (메일은 09~18시에만 보냄, 막는 것은 기한이 되면 바로)</label>'
            '<p class="hint">%s · 기준: 마지막 비밀번호 변경일 (바꾼 적 없으면 계정을 만든 날). 관리자가 \'비밀번호 변경\'으로 정해도 새로 셉니다.</p>'
            '<div class="actions"><button class="btn" type="submit"%s>비밀번호 사용 기간 저장</button></div></form></section>') % (
        h("h2_pwage", "비밀번호 사용 기간"), ctx.csrf_input(),
        field("사용 기간 (개월)", inp("pw_max_months", months, "number", min="0", max="24", required="required"), "f_pw_months", "비밀번호 사용 기간",
              hint="1개월 = 30일 (3개월 = 90일). 0 이면 쓰지 않음. 서버 /etc/shadow 에도 같은 일수로 넣습니다"),
        field("안내 메일 시작 (기한 며칠 전)", inp("pw_notice_days", s["pw_notice_days"], "number", min="1", max="60", required="required"), "f_pw_notice", "비밀번호 사용 기간"),
        field("초기화 링크 유효 (일)", inp("pw_link_days", s["pw_link_days"], "number", min="1", max="30", required="required"), "f_pw_link_days", "비밀번호 사용 기간"),
        h("chk_pw_mail", "비밀번호 사용 기간"), " checked" if s.get("pw_mail") else "", now_line, h("btn_save_pwage", "비밀번호 사용 기간"))


@route("POST", r"/admin/settings/general")
def general_post(ctx):
    sec = ctx.arg("section")
    back = safe_next(ctx.arg("back"), "/admin/settings/general")
    if sec == "access":
        adm, bad1 = util.parse_cidrs(ctx.arg("admin_cidrs"))
        com, bad2 = util.parse_cidrs(ctx.arg("company_cidrs"))
        if bad1 or bad2:
            raise AppError("IP 형식이 맞지 않는 줄이 있습니다", ", ".join(bad1 + bad2), "한 줄에 하나씩 IP 또는 CIDR(예: 10.10.5.0/24)로 넣으세요")
        if not adm:
            raise AppError("관리 화면 허용 IP 가 비었습니다", "비우면 아무도 관리 화면에 들어올 수 없습니다", "지금 접속한 대역을 넣으세요")
        if not util.ip_in(ctx.ip, adm):
            raise AppError("지금 접속한 IP 가 빠져 저장하지 않았습니다", "%s 가 새 목록에 없어 저장하면 바로 잠깁니다" % ctx.m("ip", ctx.ip),
                           "지금 쓰는 대역을 목록에 넣으세요")
        changed = save_settings(ctx, "접속 허용 IP", {"admin_cidrs": adm, "company_cidrs": com})
        try:
            st = hclient.call("fw_sync", cidrs=sorted(set(adm + com)), timeout=60)
            if st.get("state") == "active":
                store.log("web", "방화벽 맞춤", actor=ctx.admin["username"], ip=ctx.ip, detail={"note": "관리 웹 허용 %d개" % len(st.get("rules", []))})
        except AppError as exc:
            return redirect(back, {"kind": "warn", "title": "허용 IP 는 저장했지만 방화벽에 반영하지 못했습니다", "cause": exc.cause, "fix": exc.fix})
        return saved(back, changed, "접속 허용 IP")
    if sec == "session":
        new = {"idle_minutes": num(ctx, "idle_minutes", 5, 240, "자동 로그아웃"), "fail_count": num(ctx, "fail_count", 3, 100, "실패 알림 기준"),
               "fail_hours": num(ctx, "fail_hours", 1, 168, "실패 세는 기간"), "reset_auto": ctx.arg("reset_auto") == "1",
               "reset_count": num(ctx, "reset_count", 3, 20, "연속 실패 기준"), "reset_hours": num(ctx, "reset_hours", 1, 168, "초기화 링크 유효"),
               "reset_cool": num(ctx, "reset_cool", 1, 168, "재발송 간격")}
        return saved(back, save_settings(ctx, "세션·실패 처리", new), "세션·실패 처리")
    if sec == "account":
        extra = []
        p1, p2 = ctx.arg("initial1"), ctx.arg("initial2")
        if p1 or p2:
            if p1 != p2:
                raise AppError("초기 비밀번호 확인이 다릅니다", "두 칸에 같은 값을 넣으세요", "")
            probs = util.password_problems(p1)
            if probs:
                raise AppError("초기 비밀번호가 규칙에 맞지 않습니다", " / ".join(probs), "규칙에 맞게 다시 넣으세요")
            accounts.set_initial_password(p1)
            extra.append("초기 비밀번호 바뀜 (값은 남기지 않음)")
        issuer = ctx.arg("issuer").strip()
        if not (1 <= len(issuer) <= 30) or ":" in issuer:
            raise AppError("OTP 앱 이름이 맞지 않습니다", "1~30자, 콜론(:)은 쓸 수 없습니다", "예: VPN")
        portal = ctx.arg("portal_url").strip().rstrip("/")
        if portal and not portal.startswith(("https://", "http://")):
            raise AppError("비밀번호 변경 화면 주소가 맞지 않습니다", "값: %s" % portal, "예: https://10.0.0.5/password")
        changed = save_settings(ctx, "계정·링크", {"issuer": issuer, "portal_url": portal, "link_days": num(ctx, "link_days", 1, 90, "변경 링크 유효기간")}, extra)
        if portal.startswith("http://"):
            return redirect(back, {"kind": "warn", "title": "저장했지만 링크 주소가 http:// 입니다", "cause": "메일 링크 화면에서 비밀번호가 암호화되지 않고 전송됩니다",
                                   "fix": "https:// 로 바꾸세요 (이 서버는 HTTPS 로 열립니다)"})
        return saved(back, changed, "계정·링크 설정")
    if sec == "pwage":
        new = {"pw_max_months": num(ctx, "pw_max_months", 0, 24, "사용 기간"), "pw_notice_days": num(ctx, "pw_notice_days", 1, 60, "안내 메일 시작"),
               "pw_link_days": num(ctx, "pw_link_days", 1, 30, "초기화 링크 유효"), "pw_mail": ctx.arg("pw_mail") == "1"}
        # 서버(/etc/shadow)에 먼저 넣는다. 서버가 받지 못하면 관리 웹 값도 저장하지 않는다.
        cur = store.settings_all()
        trial = dict(cur, **new)
        try:
            r = services.sync_shadow(ctx.admin["username"], ctx.ip, trial)
        except AppError as exc:
            raise AppError("서버에 반영하지 못해 저장하지 않았습니다", "%s (%s)" % (exc.message, exc.cause), exc.fix or "서버에서 systemctl status vpn-otp-helper 를 확인하세요")
        changed = save_settings(ctx, "비밀번호 사용 기간", new)
        x = services.expire_passwords(force=True) or (0, 0, 0)
        srv = "서버 /etc/shadow: VPN 계정 %d개 최대 %s일·경고 %s일 (바꾼 계정 %d개)" % (r["total"], r["max_days"], r["warn_days"], len(r["changed"]))
        if r["failed"]:
            return redirect(back, {"kind": "warn", "title": "저장했지만 서버에 반영하지 못한 계정이 있습니다",
                                   "cause": ", ".join("%s: %s" % (f["user"], f["cause"]) for f in r["failed"][:5]),
                                   "fix": "서버에서 chage -l <계정> 으로 확인하고 다시 저장하세요 · " + srv})
        fl = {"kind": "ok", "title": "비밀번호 사용 기간 저장했습니다" if changed else "비밀번호 사용 기간: 바뀐 값이 없습니다",
              "fix": "%s · 바로 적용: 새로 막음 %d명, 막힘 풂 %d명, 안내 메일 %d통%s" % (
                  srv, x[0], x[1], x[2], "" if 9 <= util.now().hour < 18 else " (메일은 09~18시에 보냄)")}
        return redirect(back, fl)
    raise AppError("알 수 없는 저장 요청입니다", sec, "")


# ---- 메일 -------------------------------------------------------------------------
SEC_OPTS = [("auto", "서버가 지원하면 STARTTLS 사용"), ("starttls", "STARTTLS 반드시 사용"), ("ssl", "SSL/TLS 바로 연결 (보통 465)"), ("none", "사용 안 함")]


@route("GET", r"/admin/settings/mail")
def mail_page(ctx):
    s = store.settings_all()
    has_pw = bool(mailer.smtp_password())
    main = shead(ctx, "mail") + (
        '<section class="panel"><h2 id="mail">메일</h2><p class="sub">OTP 등록 메일과 알림을 보내는 SMTP 서버입니다. 저장 뒤 \'연결 확인\'으로 시험하세요.</p>'
        '<form class="stack form-wide" method="post" action="/admin/settings/mail">%s<input type="hidden" name="back" value="/admin/settings/mail">'
        '<div class="row2">%s%s</div>%s<div class="row2">%s<label class="field"%s><span>SMTP 비밀번호 %s</span>%s</label></div>'
        '<label class="check"%s><input type="checkbox" name="smtp_password_clear" value="1"> SMTP 비밀번호 지우기</label>'
        '<label class="field"%s><span>메일 허용 도메인 (화이트리스트)</span>%s<small>한 줄에 하나. <code>example.com</code> 은 그 도메인만, <code>*.example.com</code> 은 하위 도메인까지. '
        '목록에 없는 주소로는 어떤 메일도 보내지 않고 "메일 차단(도메인 정책)"으로 기록합니다. 비우면 모든 메일을 막습니다.</small></label>'
        '<div class="row2">%s%s</div><div class="actions"><button class="btn" type="submit"%s>메일 설정 저장</button></div></form>'
        '<div class="actions mail-tools"><form method="post" action="/admin/settings/mail/conn">%s<input type="hidden" name="back" value="/admin/settings/mail">'
        '<button class="btn-quiet" type="submit"%s>연결 확인</button></form>'
        '<form class="inline" method="post" action="/admin/settings/mail/test">%s<input type="hidden" name="back" value="/admin/settings/mail">'
        '<input name="to" type="email" value="%s" required aria-label="테스트 메일 받을 주소" placeholder="받을 주소">'
        '<button class="btn-quiet" type="submit"%s>테스트 메일 보내기</button></form></div></section>') % (
        ctx.csrf_input(),
        field("메일 서버", inp("smtp_host", s["smtp_host"], placeholder="mail.example.com"), "f_smtp_host", "메일 서버"),
        field("포트", inp("smtp_port", s["smtp_port"], "number", min="1", max="65535"), "f_smtp_port", "메일 서버"),
        field("보내는 주소", inp("smtp_from", s["smtp_from"], "email", placeholder="vpn-otp@example.com"), "f_smtp_from", "메일 서버"),
        field("SMTP 계정 (필요할 때만)", inp("smtp_user", s["smtp_user"], autocomplete="off"), "f_smtp_user", "메일 서버"),
        h("f_smtp_pw", "메일 서버"), chip("good", "설정됨") if has_pw else chip("", "없음"),
        inp("smtp_password", "", "password", autocomplete="new-password", placeholder="바꿀 때만 입력"), h("chk_smtp_clear", "메일 서버"),
        h("f_domains", "메일 정책·암호화"), textarea("mail_domains", s["mail_domains"], 3, "example.com"),
        field("암호화", sel("smtp_security", SEC_OPTS, s["smtp_security"]), "f_starttls", "메일 정책·암호화"),
        field("인증서 검증", sel("smtp_verify", [("yes", "검증함"), ("no", "검증 안 함 (사내 인증서)")], "yes" if s["smtp_verify"] else "no"), "f_tlsverify", "메일 정책·암호화"),
        h("btn_save_mail", "메일 저장·시험"), ctx.csrf_input(), h("btn_mail_conn", "메일 저장·시험"), ctx.csrf_input(), e(ctx.admin["email"]),
        h("btn_mail_test", "메일 저장·시험"))
    return page(ctx, "설정 · 메일", "settings", main, "page_settings")


@route("POST", r"/admin/settings/mail")
def mail_post(ctx):
    host = ctx.arg("smtp_host").strip()
    if host and not all(c.isalnum() or c in ".-:[]" for c in host):
        raise AppError("메일 서버 주소가 맞지 않습니다", "값: %s" % host, "예: mail.example.com 또는 10.0.0.25")
    frm = ctx.arg("smtp_from").strip()
    if frm and not util.EMAIL_RE.match(frm):
        raise AppError("보내는 주소 형식이 맞지 않습니다", frm, "예: vpn-otp@example.com")
    doms = []
    for d in ctx.arg("mail_domains").replace(",", "\n").splitlines():
        d = d.strip().lower().lstrip("@")
        if not d:
            continue
        if not all(c.isalnum() or c in ".-*" for c in d) or "." not in d or ("*" in d and not d.startswith("*.")):
            raise AppError("허용 도메인 형식이 맞지 않습니다", "값: %s" % d, "예: example.com 또는 *.example.com")
        doms.append(d)
    sec = ctx.arg("smtp_security")
    if sec not in dict(SEC_OPTS):
        sec = "auto"
    extra = []
    pw = ctx.arg("smtp_password")
    if ctx.arg("smtp_password_clear") == "1":
        try:
            os.remove(config.SMTP_PW_FILE)
            extra.append("SMTP 비밀번호 지움")
        except FileNotFoundError:
            pass
    elif pw:
        tmp = config.SMTP_PW_FILE + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(pw + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, config.SMTP_PW_FILE)
        extra.append("SMTP 비밀번호 바뀜 (값은 남기지 않음)")
    new = {"smtp_host": host, "smtp_port": num(ctx, "smtp_port", 1, 65535, "포트"), "smtp_from": frm, "smtp_user": ctx.arg("smtp_user").strip(),
           "mail_domains": doms, "smtp_security": sec, "smtp_verify": ctx.arg("smtp_verify") != "no"}
    return saved("/admin/settings/mail", save_settings(ctx, "메일", new, extra), "메일 설정")


@route("POST", r"/admin/settings/mail/conn")
def mail_conn(ctx):
    r = mailer.test_connection()
    store.log("web", "메일 연결 시험", actor=ctx.admin["username"], ip=ctx.ip, result="ok" if r["ok"] else "fail",
              detail={"note": r.get("detail") or r.get("message"), "cause": r.get("cause", "")})
    if r["ok"]:
        return redirect("/admin/settings/mail", {"kind": "ok", "title": "메일 서버 연결 성공", "fix": r["detail"]})
    return redirect("/admin/settings/mail", {"kind": "bad", "title": r["message"], "cause": r["cause"], "fix": r["fix"]})


@route("POST", r"/admin/settings/mail/test")
def mail_test(ctx):
    to = ctx.arg("to").strip()
    if not util.EMAIL_RE.match(to):
        raise AppError("받을 주소 형식이 맞지 않습니다", to or "비어 있음", "")
    res = mailer.send("test", to, "[VPN OTP] 테스트 메일", "VPN OTP 관리 웹에서 보낸 테스트 메일입니다.\n보낸 사람: %s\n보낸 시각: %s\n" % (
        ctx.admin["username"], util.ts()), actor=ctx.admin["username"], ip=ctx.ip)
    if res["result"] == "sent":
        return redirect("/admin/settings/mail", {"kind": "ok", "title": "테스트 메일을 보냈습니다", "fix": "받은 편지함(스팸함 포함)을 확인하세요"})
    return redirect("/admin/settings/mail", {"kind": "bad", "title": "테스트 메일을 보내지 못했습니다 (%s)" % {"blocked": "차단(도메인 정책)", "failed": "발송 실패"}[res["result"]],
                                             "cause": res["cause"], "fix": res["fix"]})


# ---- 관리자·권한 ---------------------------------------------------------------------
ROLE_ROWS = [("개인정보 가림 바로 해제 (사유·시간 기록)", "good:가능", "good:가능", "warn:신청 → 승인"),
             ("운영자 신청 승인·반려", "good:가능", "good:가능", ":-"),
             ("가림 해제 이력 보기", "good:가능", "good:가능", "bad:권한 없음"),
             ("권한 바꾸기 · 관리자 초대·삭제 · 가림 정책·개인정보 보호 설정 저장", "good:가능", ":-", ":-"),
             ("계정 관리 · 기록(가림 해제 이력 제외) · RADIUS 장비 · 그 밖의 설정", "good:가능", "good:가능", "good:가능")]


def _rc(v):
    k, t = v.split(":", 1)
    return chip(k, t) if k else '<span class="muted">%s</span>' % e(t)


@route("GET", r"/admin/settings/admins")
def admins_page(ctx):
    me = ctx.admin
    is_admin = me["role"] == "admin"
    s = store.settings_all()
    rows = []
    for a in adminsvc.all_admins():
        mine = a["id"] == me["id"]
        if is_admin and not mine and a["status"] != "pending":
            role = ('<form method="post" action="/admin/settings/admins/%d/role" class="inline">%s<input type="hidden" name="back" value="/admin/settings/admins">%s'
                    '<button class="btn-quiet btn-sm" type="submit">바꾸기</button></form>') % (
                a["id"], ctx.csrf_input(), sel("role", list(adminsvc.ROLES.values()), adminsvc.ROLES[a["role"]], aria_label="%s 권한" % ctx.m("id", a["username"])))
        else:
            role = chip("ink" if a["role"] == "admin" else "", adminsvc.ROLES[a["role"]]) + (chip("", "나") if mine else "")
        locked = a["locked_until"] and a["locked_until"] > util.ts()
        stc = chip({"active": "good", "pending": "warn", "disabled": ""}[a["status"]], adminsvc.STATUS[a["status"]])
        if locked:
            stc += chip("bad", "잠김 ~%s" % ("해제할 때까지" if a["locked_until"].startswith("9999") else util.short_ts(a["locked_until"])))
        acts = []

        def post(path, label, cls="btn-quiet", extra=""):
            return ('<form method="post" action="/admin/settings/admins/%d/%s" class="inline-btn">%s<input type="hidden" name="back" value="/admin/settings/admins">%s'
                    '<button class="%s btn-sm" type="submit">%s</button></form>') % (a["id"], path, ctx.csrf_input(), extra, cls, label)
        if mine:
            acts.append('<a class="btn-quiet btn-sm" href="/admin/settings/admins?dlg=mypw">내 비밀번호 변경</a>')
        elif is_admin:
            if a["status"] == "pending":
                acts.append(post("reinvite", "초대 메일 다시"))
            else:
                acts.append(post("reregister", "재등록 링크"))
            if locked:
                acts.append(post("unlock", "잠금 풀기"))
            if a["status"] == "active":
                acts.append(post("status", "사용 중지", extra='<input type="hidden" name="status" value="disabled">'))
            elif a["status"] == "disabled":
                acts.append(post("status", "다시 사용", extra='<input type="hidden" name="status" value="active">'))
            acts.append('<a class="btn-danger btn-sm" href="/admin/settings/admins?dlg=adel&amp;id=%d">삭제</a>' % a["id"])
        elif locked:
            acts.append(post("unlock", "잠금 풀기"))
        rows.append([("", '<span class="id">%s</span><div class="small muted nowrap">%s</div>' % (e(ctx.m("id", a["username"])), e(ctx.m("name", a["name"])))),
                     ("", e(ctx.m("mail", a["email"]))), (' class="nowrap"', role), ("", stc),
                     (' class="num"', "%s<div class=\"small muted\">%s</div>" % (e(a["last_login"] or "-"), e(ctx.m("ip", a["last_ip"] or "")))),
                     ("", '<div class="acts-cell">%s</div>' % "".join(acts))])
    n = len(rows)
    tbl = table(["관리자 계정", "메일", "권한", "상태", "마지막 로그인 (IP)", "작업"], rows, cls="admins", scroll=False,
                th_keys={"권한": "th_adm_role", "상태": "th_adm_status", "작업": "th_adm_actions"}, group="관리자 목록")
    role_t = table(["할 수 있는 일", "관리자", "마스킹 관리자", "운영자"], [[("", e(r[0]))] + [("", _rc(x)) for x in r[1:]] for r in ROLE_ROWS], scroll=False)
    mx = int(s["unmask_max"])
    opts = sorted({10, 30, 60, int(s["unmask_default"])} | ({mx} if mx <= 120 else set()))
    policy = ('<section class="panel"><h2>가림 해제 정책</h2><p class="sub">승인할 수 있는 권한은 관리자와 마스킹 관리자입니다(바꿀 수 없음). 가림 해제 이력은 %s년 동안 보관합니다.</p>'
              '<form class="stack form-wide" method="post" action="/admin/settings/admins/maskpolicy">%s<input type="hidden" name="back" value="/admin/settings/admins">'
              '<div class="row3">%s%s%s</div><div class="actions">%s<button class="btn" type="submit"%s%s>가림 정책 저장</button></div></form></section>') % (
        s["ret_mail"], ctx.csrf_input(),
        field("기본 해제 시간 (분)", sel("unmask_default", [(m, "%d분" % m) for m in opts], s["unmask_default"]), "f_unmask_default", "가림 해제 정책"),
        field("최대 해제 시간 (분)", inp("unmask_max", s["unmask_max"], "number", min="1", max="120"), "f_unmask_max", "가림 해제 정책"),
        field("신청 만료 시간 (분)", inp("req_expire", s["req_expire"], "number", min="10", max="240"), "f_req_expire", "가림 해제 정책"),
        "" if is_admin else '<span class="muted small">관리자만 저장할 수 있습니다.</span>', " disabled" if not is_admin else "", h("btn_save_mask_policy", "가림 해제 정책"))
    main = shead(ctx, "admins") + (
        '<div class="head"><h2 class="section-sm">웹 관리자 <span class="count">%d명</span></h2>%s</div>'
        '<p class="sub">관리 화면에 로그인하는 계정입니다. VPN(RADIUS) 계정과 따로 관리되며 VPN 접속 권한이 없습니다.</p>%s'
        '<section class="panel"%s><h2>권한별로 할 수 있는 일</h2><p class="sub">마스킹 관리자는 가림 해제에 한해서만 관리자와 같은 권한을 가집니다.</p>%s</section>%s') % (
        n, '<a class="btn" href="/admin/settings/admins?dlg=invite"%s>관리자 초대</a>' % h("btn_invite", "관리자 목록") if is_admin else "",
        tbl, h("role_table", "권한"), role_t, policy)
    overlay = ""
    d = ctx.arg("dlg")
    if d == "invite" and is_admin:
        inner = ('<form method="post" action="/admin/settings/admins/invite" class="stack">%s<input type="hidden" name="back" value="/admin/settings/admins?dlg=invite">'
                 '<p class="hint">1회용 초대 링크(24시간)를 메일로 보냅니다. 받은 사람이 직접 비밀번호를 정하고 OTP 를 등록합니다.</p>%s%s%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="/admin/settings/admins">취소</a><button class="btn" type="submit"%s>초대 메일 보내기</button></div></form>') % (
            ctx.csrf_input(), field("관리자 계정", inp("username", required="required", placeholder="예: admin.park", autocomplete="off")),
            field("이름", inp("name", required="required", maxlength="50")), field("메일", inp("email", typ="email", required="required")),
            field("권한", sel("role", list(adminsvc.ROLES.values()), "운영자")), h("btn_invite_ok", "실행"))
        overlay = dialog("dlg_new", "관리자 초대", inner, "/admin/settings/admins")
    elif d == "adel" and is_admin:
        a = adminsvc.get(int(ctx.arg("id") or 0))
        if a:
            inner = ('<form method="post" action="/admin/settings/admins/%d/delete" class="stack">%s<input type="hidden" name="back" value="/admin/settings/admins">'
                     '<p class="hint">웹 관리자 계정만 지웁니다 (VPN 계정과 무관). 기록에는 남습니다. 확인을 위해 관리자 계정 이름(<b>%s</b>) 전체를 넣으세요.</p>%s'
                     '<div class="dlg-actions"><a class="btn-quiet" href="/admin/settings/admins">취소</a><button class="btn-danger" type="submit">삭제</button></div></form>') % (
                a["id"], ctx.csrf_input(), e(ctx.m("id", a["username"])), field("관리자 계정 이름 확인", inp("confirm", required="required", autocomplete="off")))
            overlay = dialog("dlg_pw", "관리자 삭제: %s" % ctx.m("id", a["username"]), inner, "/admin/settings/admins")
    elif d == "mypw":
        inner = ('<form method="post" action="/admin/settings/admins/mypw" class="stack">%s<input type="hidden" name="back" value="/admin/settings/admins?dlg=mypw">%s%s%s'
                 '<div class="dlg-actions"><a class="btn-quiet" href="/admin/settings/admins">취소</a><button class="btn" type="submit">비밀번호 변경</button></div></form>') % (
            ctx.csrf_input(), field("현재 비밀번호", inp("current", typ="password", required="required", autocomplete="current-password")),
            field("새 비밀번호", inp("password", typ="password", required="required", autocomplete="new-password"), hint="2종류 이상 문자면 10자 이상, 3종류 이상이면 8자 이상"),
            field("새 비밀번호 확인", inp("password2", typ="password", required="required", autocomplete="new-password")))
        overlay = dialog("dlg_pw", "내 비밀번호 변경", inner, "/admin/settings/admins")
    return page(ctx, "설정 · 관리자·권한", "settings", main, "page_admins", overlay)


def _invite_flash(res, url, what):
    if res["result"] == "sent":
        return {"kind": "ok", "title": "%s 메일을 보냈습니다" % what, "fix": "링크는 24시간 동안 한 번만 쓸 수 있습니다"}
    return {"kind": "warn", "title": "%s 링크는 만들었지만 메일을 보내지 못했습니다" % what, "cause": res["cause"],
            "fix": "아래 링크를 본인에게 안전한 방법으로 직접 전달하세요 (24시간, 1회)",
            "html": '<p class="key"><code>%s</code></p>' % e(url)}


@route("POST", r"/admin/settings/admins/invite")
def admin_invite(ctx):
    adminsvc.require_admin(ctx.admin)
    res, url = adminsvc.invite(ctx.admin, ctx.arg("username").strip().lower(), ctx.arg("name").strip(), ctx.arg("email").strip(), ctx.arg("role"), ctx.ip)
    return redirect("/admin/settings/admins", _invite_flash(res, url, "초대"))


@route("POST", r"/admin/settings/admins/(\d+)/(role|reregister|reinvite|status|unlock|delete)")
def admin_act(ctx, aid, act):
    aid = int(aid)
    a = adminsvc.get(aid)
    if not a:
        raise AppError("관리자가 없습니다", "이미 지워졌습니다", "화면을 새로 고치세요")
    if act == "unlock":
        if ctx.role != "admin" and aid == ctx.admin["id"]:
            raise AppError("자기 잠금은 풀 수 없습니다", "", "")
        adminsvc.unlock(ctx.admin, aid, ctx.ip)
        return redirect("/admin/settings/admins", {"kind": "ok", "title": "잠금을 풀었습니다"})
    adminsvc.require_admin(ctx.admin)
    if act == "role":
        adminsvc.set_role(ctx.admin, aid, ctx.arg("role"), ctx.ip)
        return redirect("/admin/settings/admins", {"kind": "ok", "title": "권한을 바꿨습니다", "fix": "다음 화면부터 바로 적용됩니다"})
    if act == "reregister":
        res, url = adminsvc.reregister(ctx.admin, aid, ctx.ip)
        return redirect("/admin/settings/admins", _invite_flash(res, url, "재등록"))
    if act == "reinvite":
        res, url = adminsvc.reinvite(ctx.admin, aid, ctx.ip)
        return redirect("/admin/settings/admins", _invite_flash(res, url, "초대"))
    if act == "status":
        st = ctx.arg("status")
        if st not in ("active", "disabled"):
            raise AppError("알 수 없는 상태입니다", st, "")
        adminsvc.set_status(ctx.admin, aid, st, ctx.ip)
        return redirect("/admin/settings/admins", {"kind": "ok", "title": "사용 중지했습니다" if st == "disabled" else "다시 사용하게 했습니다"})
    if ctx.arg("confirm").strip() != a["username"]:
        raise AppError("확인 칸의 계정 이름이 다릅니다", "삭제하려면 관리자 계정 이름을 똑같이 넣어야 합니다", "")
    adminsvc.set_status(ctx.admin, aid, "delete", ctx.ip)
    return redirect("/admin/settings/admins", {"kind": "ok", "title": "관리자를 지웠습니다"})


@route("POST", r"/admin/settings/admins/mypw")
def admin_mypw(ctx):
    adminsvc.change_own_password(ctx.admin, ctx.arg("current"), ctx.arg("password"), ctx.arg("password2"), ctx.ip)
    return redirect("/admin/settings/admins", {"kind": "ok", "title": "내 비밀번호를 바꿨습니다"})


@route("POST", r"/admin/settings/admins/maskpolicy")
def mask_policy(ctx):
    adminsvc.require_admin(ctx.admin)
    mx = num(ctx, "unmask_max", 1, 120, "최대 해제 시간")
    dflt = num(ctx, "unmask_default", 1, 120, "기본 해제 시간")
    if dflt > mx:
        raise AppError("기본 해제 시간이 최대보다 깁니다", "기본 %d분, 최대 %d분" % (dflt, mx), "기본을 최대 이하로 고르세요")
    new = {"unmask_default": dflt, "unmask_max": mx, "req_expire": num(ctx, "req_expire", 10, 240, "신청 만료 시간")}
    return saved("/admin/settings/admins", save_settings(ctx, "가림 해제 정책", new), "가림 해제 정책")


# ---- 개인정보 보호 ---------------------------------------------------------------------
def cert_info():
    """(만료 시각, 남은 일수). openssl 로 읽고, 안 되면 None."""
    import subprocess
    try:
        r = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", config.TLS_CERT], capture_output=True, text=True, timeout=10)
        v = r.stdout.strip().split("=", 1)[-1]
        end = datetime.datetime.strptime(v, "%b %d %H:%M:%S %Y %Z")
        return end, (end - datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)).days
    except Exception:
        return None, None


YEARS = [(1, "1년"), (2, "2년"), (3, "3년"), (5, "5년")]


@route("GET", r"/admin/settings/privacy")
def privacy(ctx):
    s = store.settings_all()
    is_admin = ctx.role == "admin"
    dis = "" if is_admin else " disabled"
    ret = table(["기록", "보관 기간", "비고"], [
        [("", "<strong>VPN 인증 · VPN 접속 · 관리 웹 · 열람·다운로드</strong>"), ("", sel("ret_access", YEARS, s["ret_access"])), ("", "접속기록. 1년보다 짧게 할 수 없음")],
        [("", "<strong>메일 발송 · 가림 해제 이력</strong>"), ("", sel("ret_mail", YEARS, s["ret_mail"])), ("", "")],
        [("", "<strong>변경 이력: 계정 · 설정 · RADIUS 장비</strong>"), ("", sel("ret_change", YEARS, s["ret_change"])), ("", "")],
        [("", "<strong>변경 이력: 관리자·권한 (부여·변경·말소)</strong>"), ("", "%d년 (고정)" % max(store.RET_FIXED_ADMIN_YEARS, int(s["ret_change"]))),
         ("", "3년보다 짧게 할 수 없음. 위 변경 이력 기간이 더 길면 그 기간")]], cls="diag", scroll=False)
    end, left = cert_info()
    if config.NO_TLS:
        https = chip("bad", "HTTPS 꺼짐 (시험 모드)") + "<span>VPNOTP_NO_TLS=1 로 실행 중입니다. 운영에서는 쓰지 마세요</span>"
    elif end:
        https = chip("good" if left > 30 else "warn", "HTTPS 사용 중") + "<span>관리 웹과 메일 링크 화면은 HTTPS 로만 열립니다 · 인증서 만료 %s (%d일 남음) · HTTP 로 들어오면 HTTPS 로 넘김</span>" % (end.strftime("%Y-%m-%d"), left)
    else:
        https = chip("bad", "인증서 확인 불가") + "<span>%s 를 읽지 못했습니다</span>" % e(config.TLS_CERT)
    integ = json.loads(store.get_meta("integrity") or "null")
    sy = store.syslog_state()
    if integ:
        ichip = chip("good" if integ["ok"] else "bad", "정상" if integ["ok"] else "어긋남")
        itext = "기록 %s건 해시 사슬 %s · %s 확인" % (format(integ["n"], ","), "모두 일치" if integ["ok"] else "%s번 기록부터 어긋남" % integ["bad"], util.short_ts(integ["ts"]))
    else:
        ichip, itext = chip("", "확인 전"), "아직 확인하지 않았습니다"
    if s["syslog_target"]:
        itext += " · 사본 전송 %s" % ({True: "정상 (%d건)" % sy["sent"], False: "실패: " + sy["error"], None: "대기"}[sy["ok"]])
    else:
        itext += " · 사본 서버 미설정"
    lp = json.loads(store.get_meta("last_purge") or "null")
    lp_text = "마지막 자동 파기: %s · %s건" % (util.short_ts(lp["ts"]), format(lp["total"], ",")) if lp else "아직 자동 파기를 하지 않았습니다 (매일 03:00)"
    main = shead(ctx, "privacy") + ('<form method="post" action="/admin/settings/privacy">%s<input type="hidden" name="back" value="/admin/settings/privacy">'
        '<fieldset class="plain"%s>'
        '<section class="panel"%s><h2>기록 보관 기간</h2><p class="sub">기간이 지난 기록은 매일 03:00 에 자동으로 지우고, 지운 건수를 변경 이력에 남깁니다.</p>%s</section>'
        '<section class="panel"><h2>관리 웹 로그인 보호</h2><div class="stack form-wide"><div class="row3">%s%s</div>'
        '<p class="hint">잠긴 관리자 계정은 다른 관리자가 설정 &gt; 관리자·권한에서 바로 풀 수 있습니다. 잠금 시간 0 은 풀어 줄 때까지 잠금입니다.</p>'
        '<div class="https-line"%s>%s</div></div></section>'
        '<section class="panel"><h2>다운로드</h2><div class="stack form-wide"><label class="check"><input type="checkbox" checked disabled> CSV 는 가린 채로 받는 것이 기본 (끌 수 없음)</label>'
        '<label class="check"><input type="checkbox" checked disabled> 가림 푼 CSV 는 사유를 받고 열람·다운로드 기록에 남김 (끌 수 없음)</label><div class="row3">%s</div></div></section>'
        '<section class="panel"%s><h2>파기</h2><ul class="purge-list">'
        '<li>%s<strong>파일로 추가에 올린 파일</strong><span>파일은 저장하지 않고 바로 읽음. 읽은 목록은 등록이 끝나고 30분 뒤나 불러온 뒤 30분이 지나면 삭제</span></li>'
        '<li>%s<strong>계정 삭제</strong><span>이름·메일·OTP 시크릿·리눅스 계정 바로 삭제. 기록은 보관 기간 동안만</span></li>'
        '<li>%s<strong>보관 기간 지난 기록</strong><span>매일 03:00 자동 삭제, 지운 건수를 변경 이력에 남김</span></li>'
        '<li>%s<strong>내려받는 CSV</strong><span>만들어 바로 보내고 서버에 남기지 않음</span></li></ul><p class="sub">%s</p></section>'
        '<section class="panel"%s><h2>기록 무결성</h2><p>기록은 추가만 되고 관리자도 고치거나 지울 수 없습니다. 기록마다 앞 기록의 해시를 이어 두고 날마다 기준점을 남기므로, 중간 기록을 고치면 드러납니다.</p>'
        '<div class="stack form-wide"><div class="row2">%s</div></div></section>'
        '<section class="panel"><h2>장기 미사용</h2><p class="sub">VPN 계정은 마지막 VPN 접속(없으면 만든 날)부터 기준 날수를 넘으면 계정 관리 목록·상세 창과 설정 &gt; 점검에 \'오래 안 씀\'으로 표시합니다. '
        '\'로그인 막기\'를 고르면 로그인 임시 중지도 자동으로 걸고 본인에게 안내 메일을 보냅니다. 관리자가 \'로그인 다시 허용\'을 누르면 그날부터 다시 셉니다. '
        '웹 관리자는 기준을 넘으면 관리자에게 메일을 보냅니다.</p><div class="stack form-wide"><div class="row3">%s%s%s</div></div></section>'
        '<section class="panel"><h2>기록 정기 점검</h2><p class="sub">점검은 설정 &gt; 점검에서 합니다. 주기·방법·사후 조치는 회사 내부 관리계획에 맞춰 정하세요.</p><div class="stack form-wide"><div class="row3">%s%s</div></div></section>'
        '</fieldset><div class="actions save-bar"><span class="muted small">관리자만 저장할 수 있고, 바꾼 내용은 기록 &gt; 변경 이력에 남습니다.</span>'
        '<button class="btn" type="submit"%s%s>개인정보 보호 설정 저장</button></div></form>'
        '<form method="post" action="/admin/settings/privacy/verify" class="https-line">%s<input type="hidden" name="back" value="/admin/settings/privacy">%s<span>%s</span>'
        '<button class="btn-quiet btn-sm" type="submit"%s>지금 확인</button></form>') % (
        ctx.csrf_input(), dis, h("ret_table", "보관"), ret,
        field("연속 실패 기준 (회)", inp("admin_fail", s["admin_fail"], "number", min="3", max="10"), "f_admin_fail", "로그인 보호"),
        field("잠금 시간 (분)", inp("admin_lock", s["admin_lock"], "number", min="0", max="1440"), "f_admin_lock", "로그인 보호"),
        h("https_status", "로그인 보호"), https,
        field("대량 다운로드 알림 기준 (건)", inp("dl_alert", s["dl_alert"], "number", min="100", max="1000000"), "f_dl_alert", "다운로드"),
        h("purge_rules", "파기"), chip("good", "켜짐"), chip("good", "켜짐"), chip("good", "켜짐"), chip("good", "켜짐"), e(lp_text), h("integrity", "무결성"),
        field("사본 보낼 서버 (syslog)", inp("syslog_target", s["syslog_target"], placeholder="tls://192.0.2.50:6514 또는 udp://192.0.2.50:514"), "f_syslog", "무결성",
              hint="비우면 보내지 않습니다. tls:// 를 권장합니다 (udp 는 암호화되지 않음)."),
        field("VPN 계정 (일)", inp("idle_vpn", s["idle_vpn"], "number", min="30", max="3650"), "f_idle_vpn", "장기 미사용"),
        field("기준을 넘은 VPN 계정", sel("idle_vpn_action", [("notify", "알림만"), ("block", "로그인 막기")], s["idle_vpn_action"]),
              "f_idle_action", "장기 미사용", hint="알림만: 목록·점검에 표시 / 로그인 막기: 로그인 임시 중지 자동"),
        field("웹 관리자 (일)", inp("idle_admin", s["idle_admin"], "number", min="14", max="3650"), "f_idle_admin", "장기 미사용"),
        field("주기", sel("review_cycle", ["매주", "매월", "분기"], s["review_cycle"]), "f_review_cycle", "정기 점검"),
        field("기한 (주기가 끝난 뒤 며칠 안)", inp("review_due", s["review_due"], "number", min="1", max="31"), "f_review_due", "정기 점검"),
        dis, h("btn_save_priv", "저장"), ctx.csrf_input(), ichip, e(itext), h("btn_integrity_check", "무결성"))
    return page(ctx, "설정 · 개인정보 보호", "settings", main, "page_privacy")


@route("POST", r"/admin/settings/privacy")
def privacy_post(ctx):
    if ctx.role != "admin":
        raise AppError("권한이 없습니다", "개인정보 보호 설정은 '관리자' 권한만 저장할 수 있습니다", "관리자에게 요청하세요")
    yrs = dict(YEARS)
    new = {}
    for k in ("ret_access", "ret_mail", "ret_change"):
        v = int(ctx.arg(k) or 0)
        if v not in yrs:
            raise AppError("보관 기간 값이 맞지 않습니다", "%s: %s" % (LABELS[k], v), "1, 2, 3, 5년 중에서 고르세요")
        new[k] = v
    tgt = ctx.arg("syslog_target").strip()
    if tgt:
        proto, _, rest = tgt.partition("://")
        if not rest:
            proto, rest = "udp", tgt
        host, _, port = rest.rpartition(":")
        if proto not in ("udp", "tcp", "tls") or not host or not port.isdigit():
            raise AppError("사본 서버 주소가 맞지 않습니다", "값: %s" % tgt, "예: tls://192.0.2.50:6514 또는 udp://192.0.2.50:514")
    new.update({"admin_fail": num(ctx, "admin_fail", 3, 10, "연속 실패 기준"), "admin_lock": num(ctx, "admin_lock", 0, 1440, "잠금 시간"),
                "dl_alert": num(ctx, "dl_alert", 100, 1000000, "대량 다운로드 기준"), "syslog_target": tgt,
                "idle_vpn": num(ctx, "idle_vpn", 30, 3650, "VPN 계정 장기 미사용"),
                "idle_vpn_action": "block" if ctx.arg("idle_vpn_action") == "block" else "notify", "idle_admin": num(ctx, "idle_admin", 14, 3650, "웹 관리자 장기 미사용"),
                "review_due": num(ctx, "review_due", 1, 31, "정기 점검 기한")})
    cyc = ctx.arg("review_cycle")
    new["review_cycle"] = cyc if cyc in ("매주", "매월", "분기") else "매월"
    changed = save_settings(ctx, "개인정보 보호", new)
    r = services.apply_idle(force=True) or (0, 0, 0)
    if not changed:
        return redirect("/admin/settings/privacy", {"kind": "ok", "title": "개인정보 보호 설정: 바뀐 값이 없습니다"})
    return redirect("/admin/settings/privacy", {"kind": "ok", "title": "개인정보 보호 설정 저장했습니다",
                                                "fix": "바뀐 항목: %s · 장기 미사용 바로 적용: 새로 막음 %d명, 풂 %d명" % (" · ".join(changed)[:300], r[0], r[1])})


@route("POST", r"/admin/settings/privacy/verify")
def privacy_verify(ctx):
    ok, bad, n = store.verify_chain()
    store.set_meta("integrity", json.dumps({"ts": util.ts(), "ok": ok, "bad": bad, "n": n}))
    store.log("web", "기록 무결성 확인", actor=ctx.admin["username"], ip=ctx.ip, result="ok" if ok else "fail", detail={"note": "%d건, %s" % (n, "일치" if ok else "%s번부터 어긋남" % bad)})
    if ok:
        return redirect("/admin/settings/privacy", {"kind": "ok", "title": "기록 %s건의 해시 사슬이 모두 일치합니다" % format(n, ",")})
    return redirect("/admin/settings/privacy", {"kind": "bad", "title": "기록 무결성이 깨졌습니다", "cause": "%s번 기록이 고쳐졌거나 그 앞 기록이 지워졌습니다" % bad,
                                                "fix": "DB 파일(/var/lib/vpn-otp/vpn-otp.db)을 누가 건드렸는지 서버 접속 기록을 확인하고, 사본 서버 기록과 비교하세요"})


# ---- 점검 ---------------------------------------------------------------------------
REVIEW_LINK = {"access": "/admin/logs/access", "unmask": "/admin/logs/unmask", "web": "/admin/logs/web"}


@route("GET", r"/admin/settings/check")
def check_page(ctx):
    s = store.settings_all()
    name, start, end, due = services.review_period(s)
    done = store.q1("SELECT * FROM reviews WHERE period=? ORDER BY id DESC LIMIT 1", (name,))
    finds = services.review_findings(start, end)
    rows = []
    for title, text, tab, q in finds:
        params = "from=%s&to=%s" % (start[:10], (util.parse_ts(end) - datetime.timedelta(days=1)).strftime("%Y-%m-%d"))
        for k, v in q.items():
            params += "&%s=%s" % (k, v)
        rows.append([("", "<strong>%s</strong>" % e(title)), ("", e(text)), ("", '<a href="%s?%s">기록 보기</a>' % (REVIEW_LINK[tab], e(params)))])
    hist = store.q("SELECT * FROM reviews ORDER BY id DESC LIMIT 12")
    hrows = [[("", e(r["period"])), (' class="id"', e(ctx.m("id", r["admin"]))), (' class="num"', e(r["ts"][:10])),
              ("", chip("good" if r["result"] == "이상 없음" else "warn", r["result"])), (' class="detail"', e(r["note"] or "-"))] for r in hist]
    if done:
        state = chip("good", "%s · %s 완료 (%s)" % (name, done["ts"][:10], done["result"]))
    else:
        state = chip("bad" if util.ts() > due else "warn", "%s · 기한 %s · 아직 안 함" % (name, due[5:10]))
    review = ('<section class="panel"%s><div class="head"><h2>기록 정기 점검</h2>%s</div>'
              '<p class="sub">관리자 접속·열람·다운로드·가림 해제 기록을 정한 주기(%s)로 확인하고 결과를 남깁니다. 대상 기간 %s ~ %s.</p>'
              '<h3 class="section-sm"%s>자동으로 찾은 확인할 것 <span class="muted">%d건</span></h3>%s'
              '<form class="stack form-wide review-form" method="post" action="/admin/settings/check/review">%s<input type="hidden" name="back" value="/admin/settings/check">'
              '<input type="hidden" name="period" value="%s"><fieldset class="field radio-set"%s><legend>점검 결과</legend>'
              '<label class="check"><input type="radio" name="result" value="이상 없음" required> 이상 없음</label><label class="check"><input type="radio" name="result" value="조치 필요"> 조치 필요</label></fieldset>'
              '<label class="field"%s><span>확인한 내용·조치</span><textarea name="note" rows="3" maxlength="1000" placeholder="예: 대량 다운로드 사유를 본인에게 확인, 받은 파일 삭제 확인"></textarea></label>'
              '<div class="actions"><button class="btn" type="submit"%s>점검 완료 기록</button></div></form>'
              '<h3 class="section-sm"%s>지난 점검</h3>%s</section>') % (
        h("review_panel", "정기 점검"), state, e(s["review_cycle"]), e(start[:10]), e((util.parse_ts(end) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")),
        h("review_findings", "정기 점검"), len(rows),
        table(["항목", "내용", ""], rows, cls="diag", scroll=False) if rows else '<p class="muted">자동으로 찾은 항목이 없습니다. 그래도 기록을 훑어보고 결과를 남기세요.</p>',
        ctx.csrf_input(), e(name), h("f_review_result", "정기 점검"), h("f_review_action", "정기 점검"), h("btn_review_done", "정기 점검"),
        h("review_history", "정기 점검"), table(["대상", "점검한 사람", "날짜", "결과", "내용"], hrows, cls="diag", scroll=False))
    diag = json.loads(store.get_meta("diag_last") or "null")
    res_html = ""
    if diag:
        items = diag["items"]
        nb = sum(1 for i in items if i["state"] == "bad")
        nw = sum(1 for i in items if i["state"] == "warn")
        irows = [[("", state_chip(i["state"], skip="확인 안 함")), ("", "<strong>%s</strong>" % e(i["item"])),
                  ("", e(i["detail"]) + (why(i.get("cause"), i.get("fix")) if i["state"] in ("bad", "warn") else ""))] for i in items]
        acc = diag.get("accounts", [])
        arows = []
        for a in acc:
            who = ('<span class="id">%s</span> <span class="muted small">웹 관리자</span>' % e(ctx.m("id", a["user"])) if a.get("admin") else
                   '<a class="id" href="/admin/accounts?u=%s">%s</a>' % (e(a["user"]), e(ctx.m("id", a["user"]))))
            arows.append([("", who), ("", state_chip(a["state"])), ("", "<strong>%s</strong>" % e(a["item"])), ("", why(a["cause"], a["fix"]))])
        n_acc = store.q1("SELECT COUNT(*) n FROM accounts")["n"]
        res_html = ('<div id="diag-result"><p class="sub">%s 실행 (%s), 문제 %d건, 주의 %d건</p><h3 class="section-sm"%s>서버·설정 점검</h3>%s'
                    '<h3 class="section-sm" id="diag-accounts"%s>계정별 점검 <span class="muted">(계정 %d개, 문제 %d개, 주의 %d개)</span></h3>%s</div>') % (
            e(diag["ts"]), e(ctx.m("id", diag.get("by", "")) if util.USERNAME_RE.match(diag.get("by", "") or "") else diag.get("by", "")), nb, nw,
            h("h3_diag_server", "점검"), table(["결과", "항목", "내용"], irows, cls="diag", scroll=False),
            h("h3_diag_accounts", "점검"), n_acc, sum(1 for a in acc if a["state"] == "bad"), sum(1 for a in acc if a["state"] == "warn"),
            table(["계정", "결과", "항목", "원인·조치"], arows, cls="diag") if arows else '<p class="muted">확인할 계정이 없습니다.</p>')
    main = shead(ctx, "check") + review + (
        '<section class="panel"><h2 id="diag">점검</h2><p class="sub">FreeRADIUS·PAM 설정, 포트, 서버 시간, 메일, 방화벽, AppArmor, 기록 보관, 디스크, HTTPS 인증서를 확인하고, '
        '임시 계정으로 로그인까지 자동 시험한 뒤 지웁니다. 이미 만든 계정은 계정 만료, 비밀번호 사용 기간 만료, 잠김, OTP 시크릿 손상·권한, 메일·링크 상태를 하나씩 확인합니다.</p>'
        '<form method="post" action="/admin/settings/check/run">%s<input type="hidden" name="back" value="/admin/settings/check">'
        '<button class="btn js-once" type="submit"%s>전체 점검 실행</button> <span class="muted small">10~30초 걸립니다.</span></form>%s</section>') % (
        ctx.csrf_input(), h("btn_diag", "점검"), res_html)
    return page(ctx, "설정 · 점검", "settings", main, "page_settings")


@route("POST", r"/admin/settings/check/run")
def check_run(ctx):
    res = services.run_diag(ctx.admin["username"], ctx.ip)
    nb = sum(1 for i in res["items"] if i["state"] == "bad") + sum(1 for a in res["accounts"] if a["state"] == "bad")
    nw = sum(1 for i in res["items"] if i["state"] == "warn") + sum(1 for a in res["accounts"] if a["state"] == "warn")
    return redirect("/admin/settings/check#diag", {"kind": "bad" if nb else ("warn" if nw else "ok"),
                                                   "title": "전체 점검을 마쳤습니다: " + ("문제 %d건, 주의 %d건" % (nb, nw) if nb or nw else "이상 없음"),
                                                   "fix": "아래 표에서 항목마다 원인과 조치를 확인하세요" if nb or nw else ""})


@route("POST", r"/admin/settings/check/review")
def check_review(ctx):
    name, _, _, _ = services.review_period()
    if ctx.arg("period") != name:
        raise AppError("점검 대상 기간이 바뀌었습니다", "화면을 연 뒤 주기가 넘어갔습니다", "화면을 새로 고친 뒤 다시 하세요")
    services.save_review(ctx.admin, name, ctx.arg("result"), ctx.arg("note"), ctx.ip)
    return redirect("/admin/settings/check", {"kind": "ok", "title": "%s 기록 정기 점검을 남겼습니다" % name})


# ---- RADIUS 장비 --------------------------------------------------------------------
def rad_load():
    return radclients.load(config.RAD_JSON)


def example_secret():
    al = string.ascii_letters + string.digits
    return "".join(secrets.choice(al) for _ in range(24))


def rad_page(ctx, text=None, problems=None, okmsg=None, test=None):
    data = rad_load()
    clients = data["clients"]
    try:
        fw = hclient.call("radius_check", since=util.ts(util.now() - datetime.timedelta(hours=24)), timeout=30)
    except AppError:
        fw = None
    rules = (fw or {}).get("fw", {}).get("radius_rules", [])
    fw_state = (fw or {}).get("fw", {}).get("state")
    rows = []
    for c in clients:
        chips = chip("good", "사용") if c.get("enabled", True) else chip("", "사용 중지")
        if fw_state == "active":
            chips += chip("good", "방화벽 허용") if any(c["ipaddr"] in r_ for r_ in rules) else chip("bad", "방화벽 없음")
        elif fw_state in ("inactive", "none"):
            chips += chip("", "서버 방화벽 꺼짐")
        if c.get("require_message_authenticator"):
            chips += chip("ink", "Message-Authenticator 필수")
        nm = e(c["name"])

        def pbtn(path, label, cls="btn-quiet"):
            return ('<form method="post" action="/admin/radius/%s" class="inline-btn">%s<input type="hidden" name="name" value="%s"><input type="hidden" name="back" value="/admin/radius">'
                    '<button class="%s btn-sm" type="submit">%s</button></form>') % (path, ctx.csrf_input(), nm, cls, label)
        acts = ('<a class="btn-quiet btn-sm" href="/admin/radius?test=%s#test">연결 테스트</a>' % nm + pbtn("secret", "비밀키 보기") +
                pbtn("toggle", "사용 중지" if c.get("enabled", True) else "다시 사용") +
                '<a class="btn-danger btn-sm" href="/admin/radius?dlg=rdel&amp;name=%s">삭제</a>' % nm)
        rows.append(("", [(' class="id"', nm), (' class="num"', e(c["ipaddr"])), ("", e(c.get("description", ""))), ("", chips),
                          ("", chip("", "설정됨 (%d자)" % len(c.get("secret", ""))) if c.get("secret") else chip("bad", "없음")),
                          (' class="acts-cell"', acts)]))
    tbl = table(["장비 이름", "IP", "설명", "상태", "비밀키", "작업"], rows, cls="admins", scroll=False,
                th_keys={"상태": "th_rad_status", "비밀키": "th_rad_secret", "작업": "th_rad_actions"}, group="장비 목록")
    if not clients:
        tbl = '<p class="empty">등록된 VPN 장비가 없습니다. 아래 JSON 편집기에서 \'장비 틀 넣기\'로 추가하세요.</p>'
    msg = ""
    if problems:
        msg = '<div class="note note-bad" role="alert"><strong>저장하지 않았습니다: 고칠 곳 %d개</strong><ul class="issues">%s</ul></div>' % (
            len(problems), "".join('<li><strong>%s</strong> %s%s</li>' % (e(p["where"]), e(p["message"]), why(p["cause"], p.get("fix"))) for p in problems))
    elif okmsg:
        msg = note(okmsg[0], okmsg[1], body=okmsg[2] if len(okmsg) > 2 else "")
    main = ('<div class="head">%s</div><p class="sub">VPN 장비는 RADIUS 클라이언트로 등록해야 이 서버에 로그인을 물어볼 수 있습니다. '
            '장비마다 IP 와 공유 비밀키가 필요하고, VPN 장비 쪽에도 같은 비밀키를 넣어야 합니다. 저장하면 설정 검사 후 FreeRADIUS 를 다시 시작하고(1~2초) '
            '서버 방화벽(ufw, UDP 1812/1813)도 맞춥니다. 검사에 실패하면 이전 설정으로 되돌립니다.</p>%s%s'
            '<section class="panel" id="editor"><div class="panel-head"><h2>JSON 편집기</h2><div class="actions">'
            '<button type="button" class="btn-quiet btn-sm" data-json-add="#radius-json"%s>장비 틀 넣기</button>'
            '<button type="button" class="btn-quiet btn-sm" data-json-format="#radius-json"%s>형식 맞추기</button></div></div>'
            '<p>비밀키는 <code>%s</code> 로 가려져 있습니다. 그대로 두면 기존 비밀키를 유지하고, 바꿀 때만 새 값을 넣으세요. 무작위 비밀키 예: <code class="copy">%s</code></p>%s'
            '<form class="stack" method="post" action="/admin/radius">%s'
            '<textarea id="radius-json" name="json" rows="18" spellcheck="false" class="json-editor" aria-label="RADIUS 장비 JSON"%s>%s</textarea>'
            '<p class="json-status muted" data-json-status="#radius-json" aria-live="polite"></p>'
            '<details class="help"><summary>항목 설명</summary><table class="mini"><tbody>'
            '<tr><td class="id">name</td><td>장비 이름 (영문·숫자·_ . -, 40자). 필수</td></tr>'
            '<tr><td class="id">ipaddr</td><td>VPN 장비가 RADIUS 요청을 보내는 IP 또는 대역. 필수</td></tr>'
            '<tr><td class="id">secret</td><td>공유 비밀키 8~128자 (16자 이상 권장). 장비에도 같은 값. 필수</td></tr>'
            '<tr><td class="id">description</td><td>설명 (100자)</td></tr>'
            '<tr><td class="id">enabled</td><td>true / false. false 면 삭제하지 않고 요청만 받지 않음</td></tr>'
            '<tr><td class="id">require_message_authenticator</td><td>true 면 Message-Authenticator 가 없는 요청을 거부 (장비가 지원하면 켜는 것을 권장)</td></tr>'
            '<tr><td class="id">nas_type</td><td>장비 종류 (FreeRADIUS 값). 모르면 other(기본)</td></tr></tbody></table></details>'
            '<div class="actions"><button type="submit" name="mode" value="check" class="btn-quiet"%s>검증만 하기</button>'
            '<button type="submit" name="mode" value="save" class="btn js-once"%s>저장하고 적용</button></div></form></section>'
            '<section class="panel"><h2>변경 이력</h2><p>RADIUS 장비 설정 변경, 비밀키 보기, 연결 테스트 기록은 기록 메뉴의 \'변경 이력\'·\'관리 웹\' 탭에 남습니다.</p>'
            '<a class="btn-quiet" href="/admin/logs/changes?kind=RADIUS+%%EC%%9E%%A5%%EB%%B9%%84"%s>변경 이력 보기 (RADIUS 장비만)</a></section>') % (
        h1("RADIUS 장비", "%d대" % len(clients)), tbl, test or "", h("btn_json_add", "JSON 편집기"), h("btn_json_fmt", "JSON 편집기"),
        radclients.MASK, example_secret(), msg, ctx.csrf_input(), h("h2_json", "JSON 편집기"),
        e(text if text is not None else radclients.masked(data)), h("btn_json_check", "저장"), h("btn_json_save", "저장"), h("rad_history_link", "변경 이력"))
    overlay = ""
    if ctx.arg("dlg") == "rdel":
        nm = ctx.arg("name")
        if any(c["name"] == nm for c in clients):
            inner = ('<form method="post" action="/admin/radius/delete" class="stack">%s<input type="hidden" name="name" value="%s"><input type="hidden" name="back" value="/admin/radius">'
                     '<p class="hint">장비를 목록에서 지우고 FreeRADIUS 를 다시 시작합니다. 이 장비에서 오는 VPN 로그인은 바로 실패합니다. 확인을 위해 장비 이름(<b>%s</b>)을 넣으세요.</p>%s'
                     '<div class="dlg-actions"><a class="btn-quiet" href="/admin/radius">취소</a><button class="btn-danger" type="submit">삭제</button></div></form>') % (
                ctx.csrf_input(), e(nm), e(nm), field("장비 이름 확인", inp("confirm", required="required", autocomplete="off")))
            overlay = dialog("dlg_pw", "RADIUS 장비 삭제: %s" % nm, inner, "/admin/radius")
    return page(ctx, "RADIUS 장비", "radius", main, "page_radius", overlay)


@route("GET", r"/admin/radius")
def radius(ctx):
    test = None
    nm = ctx.arg("test")
    if nm:
        c = next((c for c in rad_load()["clients"] if c["name"] == nm), None)
        if c:
            test = radius_test(ctx, c)
    return rad_page(ctx, test=test)


def _in_net(ip, net):
    return util.ip_in(ip, [net])


def radius_test(ctx, c):
    import hashlib
    steps = []

    def add(state, title, detail, cause="", fix=""):
        steps.append((state, title, detail, cause, fix))
    try:
        info = hclient.call("radius_check", since=util.ts(util.now() - datetime.timedelta(hours=24)), timeout=30)
    except AppError as exc:
        info = None
        add("bad", "서버 도우미", exc.message, exc.cause, exc.fix)
    if info:
        add("good" if info["active"] else "bad", "FreeRADIUS 서비스", "실행 중" if info["active"] else "멈춤",
            "FreeRADIUS 가 실행 중이 아니면 모든 VPN 로그인이 실패합니다", "systemctl status freeradius 와 journalctl -u freeradius 를 확인하세요")
        sec = next((x for x in info["sections"] if x["section"] == radclients.section_name(c["name"])), None)
        if not c.get("enabled", True):
            add("skip", "FreeRADIUS 설정 반영", "사용 중지 상태라 설정에 넣지 않음")
        elif not sec:
            add("bad", "FreeRADIUS 설정 반영", "clients.conf 에 이 장비가 없음", "저장 뒤 적용이 실패했거나 누가 clients.conf 를 직접 고쳤습니다", "'저장하고 적용'을 다시 누르세요")
        elif sec["ipaddr"] != c["ipaddr"] or sec["secret_sha"] != hashlib.sha256(c["secret"].encode()).hexdigest():
            add("bad", "FreeRADIUS 설정 반영", "화면 설정과 clients.conf 가 다름", "IP 나 비밀키가 적용된 값과 다릅니다", "'저장하고 적용'을 다시 누르세요")
        else:
            add("good", "FreeRADIUS 설정 반영", "%s (IP %s, 비밀키 일치)" % (sec["section"], c["ipaddr"]))
        for p_, label in (("1812", "수신 포트 1812(인증)"), ("1813", "수신 포트 1813(접속 기록)")):
            ok = info["ports"].get(p_)
            add("good" if ok else "bad", label, "FreeRADIUS 수신 대기 중" if ok else "열려 있지 않음", "FreeRADIUS 가 포트를 열지 않았습니다", "FreeRADIUS 상태와 다른 프로그램이 포트를 쓰는지 확인하세요")
        fw = info["fw"]
        if fw["state"] == "active":
            ok = any(c["ipaddr"] in r_ for r_ in fw.get("radius_rules", []))
            add("good" if ok else "bad", "방화벽", "%s 에서 UDP 1812/1813 허용" % c["ipaddr"] if ok else "허용 규칙 없음", "ufw 가 이 장비의 요청을 막습니다", "'저장하고 적용'을 다시 누르면 규칙을 맞춥니다")
        else:
            add("warn", "방화벽", "서버 방화벽(ufw) %s" % ("꺼짐" if fw["state"] == "inactive" else "없음"), "서버 앞 방화벽에서 UDP 1812/1813 을 이 장비에만 열어야 합니다", "네트워크 방화벽 설정을 확인하세요")
    week = util.ts(util.now() - datetime.timedelta(days=7))
    evs = [r for r in store.q("SELECT ts, result, detail FROM events WHERE kind='auth' AND ts>? AND json_extract(detail,'$.src')='vpn'", (week,))
           if _in_net(json.loads(r["detail"]).get("nas", ""), c["ipaddr"])]
    accts = [r for r in store.q("SELECT nas_ip FROM vpn_sessions WHERE started>?", (week,)) if _in_net(r["nas_ip"] or "", c["ipaddr"])]
    if evs:
        add("good", "최근 요청", "마지막 %s, 최근 7일 인증 성공 %s건·실패 %s건, 접속 기록 %s건" % (
            max(r["ts"] for r in evs), format(sum(1 for r in evs if r["result"] == "ok"), ","), format(sum(1 for r in evs if r["result"] == "fail"), ","), format(len(accts), ",")))
    else:
        add("warn", "최근 요청", "최근 7일 이 장비에서 온 인증 요청이 없음", "장비가 아직 이 서버를 쓰지 않거나, 요청이 다른 IP 로 오고 있습니다",
            "아래 '장비에서 테스트 요청 기다리기'를 누르고 장비에서 테스트하세요")
    log = (info or {}).get("log")
    if log is None:
        add("skip", "비밀키 불일치", "FreeRADIUS 기록(radius.log)을 읽지 못해 확인하지 않음")
    else:
        bad = [x for x in log if x["kind"] == "badsecret" and _in_net(x["ip"], c["ipaddr"])]
        if bad:
            add("bad", "비밀키 불일치", "최근 24시간 %d건 (마지막 %s)" % (len(bad), bad[-1]["ts"]), "이 장비에서 온 요청의 비밀키가 서버 설정과 달라 FreeRADIUS 가 버렸습니다",
                "VPN 장비의 RADIUS 비밀키를 이 화면의 비밀키와 똑같이 맞추세요('비밀키 보기')")
        else:
            add("good", "비밀키 불일치", "최근 24시간 없음 (Message-Authenticator 를 보내는 장비만 확인 가능)")
        unk = sorted({x["ip"] for x in log if x["kind"] == "unknown"})
        if unk:
            add("warn", "등록 안 된 IP 의 요청", ", ".join(unk[:5]) + (" 외 %d개" % (len(unk) - 5) if len(unk) > 5 else ""),
                "등록되지 않은 IP 에서 RADIUS 요청이 왔습니다. 장비가 NAT 뒤에 있거나 다른 인터페이스로 보내면 IP 가 다르게 보입니다",
                "이 IP 가 이 장비라면 ipaddr 를 그 IP 로 고치세요")
    store.log("web", "RADIUS 연결 테스트", actor=ctx.admin["username"], ip=ctx.ip, target=c["name"],
              result="fail" if any(s_[0] == "bad" for s_ in steps) else "ok", detail={"steps": [(s_[1], s_[0]) for s_ in steps]})
    nb = sum(1 for s_ in steps if s_[0] == "bad")
    nw = sum(1 for s_ in steps if s_[0] == "warn")
    lis = "".join('<li><div class="step-head">%s<strong>%s</strong><span class="muted">%s</span></div>%s</li>' % (
        state_chip(st, warn="확인 필요", skip="건너뜀"), e(t), e(d), why(ca, fx) if st in ("bad", "warn") else "") for st, t, d, ca, fx in steps)
    head_t = "문제 %d건, 확인 필요 %d건" % (nb, nw) if nb or nw else "서버 쪽 항목 모두 정상"
    return ('<section class="panel" id="test"%s><div class="panel-head"><h2>연결 테스트: %s</h2><span class="muted">%s</span></div>'
            '<div class="note note-%s"><strong>%s</strong><ol class="steps">%s</ol></div>'
            '<div class="watch" data-watch-name="%s"><p class="hint">실제 요청 확인: 아래 버튼을 누른 뒤 VPN 장비의 RADIUS 서버 설정 화면에서 연결 테스트(또는 사용자 인증 테스트)를 실행하세요. 60초 동안 이 장비에서 오는 요청을 기다립니다.</p>'
            '<button type="button" class="btn-quiet" data-watch-start%s>장비에서 테스트 요청 기다리기 (60초)</button><ul class="watch-log" aria-live="polite"></ul></div></section>') % (
        h("h2_rad_test", "연결 테스트"), e(c["name"]), util.ts(), "bad" if nb else ("warn" if nw else "ok"), head_t, lis, e(c["name"]), h("btn_watch", "연결 테스트"))


@route("GET", r"/admin/radius/watch")
def radius_watch(ctx):
    c = next((c for c in rad_load()["clients"] if c["name"] == ctx.arg("name")), None)
    since = ctx.arg("since") or util.ts()
    if not c:
        return Resp(json.dumps({"error": "없는 장비"}), 404, "application/json")
    services.ingest()
    items = []
    for r in store.q("SELECT ts, actor, result, detail FROM events WHERE kind='auth' AND ts>? ORDER BY id", (since,)):
        d = json.loads(r["detail"])
        if d.get("src") == "vpn" and _in_net(d.get("nas", ""), c["ipaddr"]):
            if r["result"] == "ok":
                items.append({"ts": r["ts"], "state": "good", "text": "인증 요청 도착 · 계정 %s → 허용 (비밀키 일치)" % ctx.m("id", r["actor"])})
            else:
                items.append({"ts": r["ts"], "state": "warn", "text": "인증 요청 도착 · 계정 %s → 거부 (비밀번호·OTP 가 틀렸거나 비밀키가 다를 수 있음)" % ctx.m("id", r["actor"])})
    try:
        for x in hclient.call("radius_log", since=since, timeout=20)["log"]:
            if x["kind"] == "badsecret" and _in_net(x["ip"], c["ipaddr"]):
                items.append({"ts": x["ts"], "state": "bad", "text": "%s 에서 온 요청을 비밀키 불일치로 버림" % x["ip"]})
            elif x["kind"] == "unknown":
                items.append({"ts": x["ts"], "state": "bad", "text": "등록 안 된 IP %s 에서 요청 (장비 ipaddr 확인)" % x["ip"]})
    except AppError:
        pass
    items.sort(key=lambda i: i["ts"])
    return Resp(json.dumps({"now": util.ts(), "items": items}, ensure_ascii=False), 200, "application/json; charset=utf-8")


def rad_apply(ctx, new_data, what, diff):
    """JSON 을 쓰고 도우미에게 적용을 맡긴다. 실패하면 JSON 을 되돌린다."""
    old_text = None
    try:
        with open(config.RAD_JSON, encoding="utf-8") as fh:
            old_text = fh.read()
    except FileNotFoundError:
        pass
    radclients.save(config.RAD_JSON, new_data)
    try:
        hclient.call("radius_apply", timeout=150)
    except AppError:
        if old_text is None:
            os.remove(config.RAD_JSON)
        else:
            tmp = config.RAD_JSON + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(old_text)
            os.chmod(tmp, 0o600)
            os.replace(tmp, config.RAD_JSON)
        store.log("change", what, actor=ctx.admin["username"], ip=ctx.ip, target="RADIUS 장비", result="fail",
                  detail={"category": "RADIUS 장비", "diff": " · ".join(diff) + " (적용 실패, 되돌림)"})
        raise
    store.log("change", what, actor=ctx.admin["username"], ip=ctx.ip, target="RADIUS 장비", detail={"category": "RADIUS 장비", "diff": " · ".join(diff) or "바뀐 점 없음"})


@route("POST", r"/admin/radius")
def radius_post(ctx):
    text = ctx.arg("json")
    cur = rad_load()
    data, errors, warns = radclients.parse_and_validate(text, cur)
    if errors:
        return rad_page(ctx, text=text, problems=errors)
    diff = radclients.diff(cur, data)
    wtxt = "".join('<p class="small">주의: %s %s</p>' % (e(w["where"]), e(w["message"] + " · " + w["cause"])) for w in warns)
    if ctx.arg("mode") != "save":
        return rad_page(ctx, text=text, okmsg=("ok", "검증 통과: 장비 %d대" % len(data["clients"]),
                                               '<p>저장하면 바뀌는 점: %s</p>%s' % (e(" · ".join(diff) or "없음"), wtxt)))
    if not diff:
        return redirect("/admin/radius", {"kind": "ok", "title": "바뀐 점이 없어 저장하지 않았습니다"})
    try:
        rad_apply(ctx, data, "장비 설정 저장", diff)
    except AppError as exc:
        return rad_page(ctx, text=text, okmsg=("bad", exc.message, why(exc.cause, exc.fix)))
    return redirect("/admin/radius", {"kind": "ok", "title": "저장하고 FreeRADIUS 에 적용했습니다", "fix": "바뀐 점: " + " · ".join(diff),
                                      "html": "<p class=\"small\">VPN 장비 쪽에도 같은 IP·비밀키가 들어가 있는지 확인하세요.</p>"})


@route("POST", r"/admin/radius/(secret|toggle|delete)")
def radius_act(ctx, act):
    cur = rad_load()
    nm = ctx.arg("name")
    c = next((c for c in cur["clients"] if c["name"] == nm), None)
    if not c:
        raise AppError("없는 장비입니다", nm, "화면을 새로 고치세요")
    if act == "secret":
        store.log("change", "비밀키 보기", actor=ctx.admin["username"], ip=ctx.ip, target=nm, detail={"category": "RADIUS 장비", "diff": "값은 남기지 않음"})
        return redirect("/admin/radius", {"kind": "warn", "title": "%s 비밀키 (한 번만 보입니다)" % nm,
                                          "html": '<p class="key"><code>%s</code></p><p class="small muted">본 기록이 변경 이력에 남았습니다. 메신저·메일에 붙여 넣지 마세요.</p>' % e(c["secret"])})
    new = json.loads(json.dumps(cur))
    if act == "toggle":
        for x in new["clients"]:
            if x["name"] == nm:
                x["enabled"] = not x.get("enabled", True)
        what = "사용 중지" if c.get("enabled", True) else "다시 사용"
    else:
        if ctx.arg("confirm").strip() != nm:
            raise AppError("확인 칸의 장비 이름이 다릅니다", "삭제하려면 장비 이름을 똑같이 넣어야 합니다", "")
        new["clients"] = [x for x in new["clients"] if x["name"] != nm]
        what = "장비 삭제"
    diff = radclients.diff(cur, new)
    rad_apply(ctx, new, what, diff)
    return redirect("/admin/radius", {"kind": "ok", "title": "%s: %s · FreeRADIUS 에 적용했습니다" % (nm, what)})
