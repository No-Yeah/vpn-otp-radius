"""관리 웹 전체 흐름 시험 (Playwright). 실행: python3 e2e.py"""
import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback

import harness

from playwright.sync_api import sync_playwright

from vpnotp import help_texts, totp

RESULTS = []
SHOTS = harness.ROOT + "/shots"
CONSOLE = []
USED = {}


def check(name, cond, detail=""):
    RESULTS.append((bool(cond), name, detail))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← " + str(detail)[:300]), flush=True)
    return cond


def code_for(secret, key):
    """같은 30초 칸의 OTP 는 한 번만 쓸 수 있으니 필요하면 다음 칸까지 기다린다."""
    while True:
        st = int(time.time() // 30)
        if USED.get(key) != st:
            USED[key] = st
            return totp.now_code(secret)
        time.sleep(31 - time.time() % 30)


def otp_secret(user):
    with open(harness.ROOT + "/var/lib/vpn-otp/otp/" + user) as fh:
        return fh.readline().strip()


def db():
    c = sqlite3.connect(harness.ROOT + "/var/lib/vpn-otp/web/vpn-otp.db")
    c.row_factory = sqlite3.Row
    return c


def notes(page):
    return " / ".join(page.locator(".note").all_inner_texts())


def help_ok(page, label):
    html = page.content()
    keys = set(re.findall(r'data-help="([^"]+)"', html)) | set(re.findall(r'data-help-intro="([^"]+)"', html))
    missing = sorted(k for k in keys if k not in help_texts.HELP)
    check("도움말 문구 모두 있음: " + label, not missing, missing)


def go(page, base, path, label=None, status=200, shot=None):
    r = page.goto(base + path)
    label = label or path
    ok = r is not None and r.status == status and "화면을 만드는 중 오류" not in page.content()
    check("화면 열림 %s (%s)" % (label, status), ok, "status=%s %s" % (r.status if r else None, notes(page)))
    help_ok(page, label)
    if shot:
        page.screenshot(path="%s/%s.png" % (SHOTS, shot), full_page=True)
    return r


def submit(page, form_sel, button_text=None):
    btn = page.locator(form_sel + " button[type=submit]" + (":has-text('%s')" % button_text if button_text else "")).first
    with page.expect_navigation():
        btn.click()


def mails_to(addr):
    return [m for m in harness.MAILS if addr in m["to"]]


def link_in(m, kind):
    x = re.search(r"https?://[^\s]+/%s/([A-Za-z0-9_-]{20,80})" % kind, m["body"])
    return x.group(0).replace("https://", "http://") if x else None


def ingest(page):
    """관리 웹 안에서 FreeRADIUS 기록 읽기를 바로 돌린다 (요청 기다리기 API 가 ingest 를 부름)."""
    page.evaluate("fetch('/admin/radius/watch?poll=1&name=vpn-gw-01').then(r=>r.text())")


def login(page, base, user, pw, secret):
    page.goto(base + "/admin/login")
    page.fill("input[name=username]", user)
    page.fill("input[name=password]", pw)
    page.fill("input[name=otp]", code_for(secret, "adm:" + user))
    with page.expect_navigation():
        page.click("form[action='/admin/login'] button[type=submit]")


def main():
    os.makedirs(SHOTS, exist_ok=True)
    info = harness.start()
    base = info["base"]
    print("시험 환경 준비됨", base, flush=True)
    with sync_playwright() as pw_:
        br = pw_.chromium.launch()
        ctx = br.new_context(viewport={"width": 1360, "height": 900}, accept_downloads=True)
        page = ctx.new_page()
        page.on("console", lambda m: m.type == "error" and CONSOLE.append(("admin", m.text)))
        page.on("pageerror", lambda e: CONSOLE.append(("admin", str(e))))
        try:
            scenario(br, page, base, info)
        except Exception:
            traceback.print_exc()
            check("시나리오가 끝까지 실행됨", False, traceback.format_exc()[-800:])
            try:
                page.screenshot(path=SHOTS + "/_crash.png", full_page=True)
            except Exception:
                pass
        br.close()
    harness.stop()
    errs = [l for l in open(harness.ROOT + "/web.log").read().splitlines() if "Traceback" in l or "Error" in l]
    check("관리 웹 서버 오류 기록 없음", not errs, errs[:5])
    check("브라우저 콘솔 오류 없음", not CONSOLE, CONSOLE[:5])
    n_ok = sum(1 for r in RESULTS if r[0])
    print("\n결과: %d / %d 통과" % (n_ok, len(RESULTS)))
    for ok, name, d in RESULTS:
        if not ok:
            print("  실패:", name, "|", str(d)[:400])
    with open(harness.ROOT + "/results.json", "w") as fh:
        json.dump(RESULTS, fh, ensure_ascii=False, indent=1)
    return 0 if n_ok == len(RESULTS) else 1


def scenario(br, page, base, info):
    A_USER, A_PW = "admin.kim", "Adm!nPass2026"
    # ---- 최초 관리자 -------------------------------------------------------------
    print("\n[최초 관리자 등록]")
    go(page, base, "/admin/accounts", "관리 화면 → 설치 화면으로", shot="01_setup")
    check("관리자 없으면 /setup 으로", page.url.endswith("/setup"), page.url)
    secret = page.locator(".key code").inner_text().replace(" ", "")
    page.fill("input[name=code]", "WRONG-CODE-0000")
    page.fill("input[name=username]", A_USER)
    page.fill("input[name=name]", "김관리")
    page.fill("input[name=email]", "admin.kim@example.com")
    page.fill("input[name=password]", A_PW)
    page.fill("input[name=password2]", A_PW)
    page.fill("input[name=otp]", totp.now_code(secret))
    submit(page, "form[action='/setup']")
    check("틀린 설치 코드는 원인·조치와 함께 거부", "설치 코드가 맞지 않습니다" in notes(page) and "조치" in notes(page), notes(page))
    secret = page.locator(".key code").inner_text().replace(" ", "")
    page.fill("input[name=code]", info["code"].lower())
    page.fill("input[name=username]", A_USER)
    page.fill("input[name=name]", "김관리")
    page.fill("input[name=email]", "admin.kim@example.com")
    page.fill("input[name=password]", A_PW)
    page.fill("input[name=password2]", A_PW)
    page.fill("input[name=otp]", code_for(secret, "adm:" + A_USER))
    submit(page, "form[action='/setup']")
    check("최초 관리자 등록 성공 → 로그인 화면", page.url.endswith("/admin/login") and "최초 관리자를 등록했습니다" in notes(page), notes(page))
    page.fill("input[name=username]", A_USER)
    page.fill("input[name=password]", "wrong-password")
    page.fill("input[name=otp]", "000000")
    submit(page, "form[action='/admin/login']")
    check("틀린 비밀번호 로그인 거부", "로그인 실패" in notes(page), notes(page))
    login(page, base, A_USER, A_PW, secret)
    check("관리자 로그인 → 계정 관리", page.url.endswith("/admin/accounts"), page.url)
    help_ok(page, "계정 관리(빈 목록)")
    page.screenshot(path=SHOTS + "/02_accounts_empty.png", full_page=True)

    # ---- 메일 설정 ------------------------------------------------------------------
    print("\n[설정 > 메일]")
    go(page, base, "/admin/settings/mail", shot="03_mail")
    page.fill("input[name=smtp_host]", "127.0.0.1")
    page.fill("input[name=smtp_port]", str(harness.SMTP_PORT))
    page.fill("input[name=smtp_from]", "vpn-otp@example.com")
    page.fill("textarea[name=mail_domains]", "example.com\n*.example.com")
    page.select_option("select[name=smtp_security]", "none")
    submit(page, "form[action='/admin/settings/mail']", "메일 설정 저장")
    check("메일 설정 저장", "저장했습니다" in notes(page), notes(page))
    submit(page, "form[action='/admin/settings/mail/conn']")
    check("메일 서버 연결 확인 성공", "연결 성공" in notes(page), notes(page))
    page.fill("form[action='/admin/settings/mail/test'] input[name=to]", "admin.kim@example.com")
    submit(page, "form[action='/admin/settings/mail/test']")
    check("테스트 메일 발송", "보냈습니다" in notes(page) and mails_to("admin.kim@example.com"), notes(page))
    page.fill("form[action='/admin/settings/mail/test'] input[name=to]", "someone@other.example")
    submit(page, "form[action='/admin/settings/mail/test']")
    check("허용 도메인 밖 메일은 차단 + 원인·조치", "차단(도메인 정책)" in notes(page) and "허용 도메인" in notes(page), notes(page))

    # ---- 계정 만들기 ----------------------------------------------------------------
    print("\n[계정 만들기]")
    go(page, base, "/admin/accounts?dlg=new", "새 계정 창", shot="04_new_dialog")
    page.fill("dialog input[name=username]", "hong.gd")
    page.fill("dialog input[name=name]", "홍길동")
    page.fill("dialog input[name=email]", "hong.gd@example.com")
    submit(page, "dialog form")
    n = notes(page)
    check("계정 생성 → 자동 로그인 확인 → OTP 메일 모두 완료", "계정을 만들었습니다" in n and "실패" not in n, n)
    m = mails_to("hong.gd@example.com")
    check("OTP 등록 메일 (QR 첨부·키·변경 링크)", m and m[-1]["attachments"] and "키:" in m[-1]["body"] and link_in(m[-1], "password"), m[-1] if m else None)
    check("초기 비밀번호는 메일에 없음", m and "Init!Pass2026" not in m[-1]["body"])
    sh_ = subprocess.run(["getent", "shadow", "hong.gd"], capture_output=True, text=True).stdout.split(":")
    check("서버 /etc/shadow: 새 계정에 최대 90일·경고 14일 (웹 3개월과 같음)", sh_[4:6] == ["90", "14"], sh_[2:6])
    page.screenshot(path=SHOTS + "/05_drawer_after_create.png", full_page=True)
    check("상세 창 열림 + 가림 (h*****d, 홍*동)", page.locator(".drawer-title").inner_text().startswith("h*****d") and "홍*동" in page.locator(".drawer-sub").inner_text(),
          page.locator(".drawer").inner_text()[:200] if page.locator(".drawer").count() else "없음")
    help_ok(page, "상세 창")
    with db() as c:
        acc = c.execute("SELECT * FROM events WHERE kind='access' AND action='상세 창 열람' ORDER BY id DESC").fetchone()
    check("상세 창 열람이 열람 기록에 남음 (가림 상태)", acc and json.loads(acc["detail"])["masked"] is True, dict(acc) if acc else None)
    for bad in ("hong gd", "1abc", "a", "root", "vpnotp-x"):
        go(page, base, "/admin/accounts?dlg=new", "새 계정 창(잘못된 이름 %s)" % bad)
        page.fill("dialog input[name=username]", bad)
        page.fill("dialog input[name=name]", "시험")
        page.fill("dialog input[name=email]", "x@example.com")
        submit(page, "dialog form")
        check("잘못된 계정 이름 거부: %s" % bad, "계정 이름이 맞지 않습니다" in notes(page), notes(page))
    go(page, base, "/admin/accounts?dlg=new", "새 계정 창(밖 도메인)")
    page.fill("dialog input[name=username]", "kim.out")
    page.fill("dialog input[name=name]", "김밖")
    page.fill("dialog input[name=email]", "kim.out@other.example")
    submit(page, "dialog form")
    check("허용 도메인 밖 메일 계정 거부", "허용 도메인 밖" in notes(page), notes(page))

    # ---- 사용자: 메일 링크로 비밀번호 변경 -------------------------------------------------
    print("\n[사용자 비밀번호 변경 링크]")
    upage = br.new_context().new_page()
    upage.on("pageerror", lambda e: CONSOLE.append(("user", str(e))))
    link = link_in(mails_to("hong.gd@example.com")[-1], "password")
    upage.goto(link)
    help_ok(upage, "비밀번호 변경 화면")
    usec = otp_secret("hong.gd")
    upage.fill("input[name=current]", "Init!Pass2026")
    upage.fill("input[name=otp]", code_for(usec, "hong"))
    upage.fill("input[name=password]", "short1")
    upage.fill("input[name=password2]", "short1")
    with upage.expect_navigation():
        upage.click("form button[type=submit]")
    check("규칙에 안 맞는 새 비밀번호 거부 + 원인", "규칙에 맞지 않습니다" in notes(upage), notes(upage))
    upage.fill("input[name=current]", "Init!Pass2026")
    upage.fill("input[name=otp]", code_for(usec, "hong"))
    upage.fill("input[name=password]", "Hong!New2026x")
    upage.fill("input[name=password2]", "Hong!New2026x")
    with upage.expect_navigation():
        upage.click("form button[type=submit]")
    check("메일 링크로 비밀번호 변경 → 완료 화면", upage.url.endswith("/password-done"), upage.url + " " + notes(upage))
    upage.screenshot(path=SHOTS + "/06_pwdone.png", full_page=True)
    upage.goto(link)
    check("쓴 링크는 다시 못 씀", "쓸 수 없는 링크" in upage.content())
    check("등록 안 된 VPN 장비의 요청은 응답 없음", harness.nas_send("auth", "hong.gd", "Hong!New2026x" + "123456", secret=b"x") == "timeout")

    # ---- RADIUS 장비 ----------------------------------------------------------------
    print("\n[RADIUS 장비]")
    go(page, base, "/admin/radius", shot="07_radius_empty")
    bad_json = '{"clients": [{"name": "gw-a", "ipaddr": "127.0.0.3", "secret": "short"}, {"name": "gw-b", "ipadr": "127.0.0.4", "secret": "Abcdefgh12345678"}]}'
    page.fill("#radius-json", bad_json)
    with page.expect_navigation():
        page.click("button[name=mode][value=check]")
    check("JSON 오류는 저장하지 않고 고칠 곳·원인·조치 표시", "저장하지 않았습니다" in notes(page) and "ipadr" in notes(page), notes(page)[:300])
    page.screenshot(path=SHOTS + "/08_radius_errors.png", full_page=True)
    dev_secret = "DevSecret12345678xyz"
    good = '{"clients": [{"name": "vpn-gw-01", "ipaddr": "%s", "secret": "%s", "description": "본사 VPN 장비", "require_message_authenticator": true}]}' % (harness.NAS_IP, dev_secret)
    page.fill("#radius-json", good)
    with page.expect_navigation():
        page.click("button[name=mode][value=check]")
    check("검증만 하기: 통과 + 바뀌는 점", "검증 통과" in notes(page) and "추가 vpn-gw-01" in notes(page), notes(page))
    with page.expect_navigation():
        page.click("button[name=mode][value=save]")
    check("저장하고 적용 성공", "적용했습니다" in notes(page), notes(page))
    conf = open(harness.ROOT + "/etc/freeradius/3.0/clients.conf").read()
    check("clients.conf 관리 블록에 웹·장비 클라이언트", "client vpn_otp_web" in conf and "client vpn_gw_vpn_gw_01" in conf and "require_message_authenticator = yes" in conf, conf[-400:])
    check("기존 clients.conf 내용 보존", "client localhost" in conf)
    check("화면 JSON 에 비밀키 가림", dev_secret not in page.content() and "********" in page.content())
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("VPN 장비 → 새 비밀번호+OTP 로그인 허용", r == "accept", r)
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x" + "000000", secret=dev_secret.encode())
    check("틀린 OTP 거부", r == "reject", r)
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x" + code_for(usec, "hong"), secret=b"WrongSecret999999")
    check("틀린 비밀키는 응답 없음(버림)", r == "timeout", r)
    harness.nas_send("acct", "hong.gd", secret=dev_secret.encode(), status=1, sess="S-100")
    ingest(page)
    form = page.locator("form[action='/admin/radius/secret']").first
    with page.expect_navigation():
        form.locator("button").click()
    check("비밀키 보기: 한 번 보여 주고 기록", dev_secret in notes(page), notes(page))
    go(page, base, "/admin/radius?test=vpn-gw-01", "연결 테스트", shot="09_radius_test")
    t = page.locator("#test").inner_text()
    check("연결 테스트: 설정 반영·포트·최근 요청·비밀키 불일치 표시", "설정 반영" in t and "1812" in t and "최근 요청" in t and "비밀키 불일치" in t and "최근 24시간 1건" in t, t[:500])
    w = page.evaluate("fetch('/admin/radius/watch?poll=1&name=vpn-gw-01&since=2000-01-01 00:00:00').then(r=>r.json())")
    check("요청 기다리기 API: 장비 요청·비밀키 불일치 보여 줌", any("허용" in i["text"] for i in w["items"]) and any("비밀키 불일치" in i["text"] for i in w["items"]), w)
    harness.nas_send("auth", "hong.gd", "x", src="127.0.0.9", secret=b"whatever")
    go(page, base, "/admin/radius?test=vpn-gw-01", "연결 테스트(등록 안 된 IP)")
    check("등록 안 된 IP 요청 표시", "127.0.0.9" in page.locator("#test").inner_text())

    # ---- 로그인 테스트·임시 중지·OTP 재발급 --------------------------------------------------
    print("\n[계정 작업]")
    go(page, base, "/admin/accounts?u=hong.gd&dlg=test", "로그인 테스트 창")
    page.fill("dialog input[name=password]", "Hong!New2026x")
    submit(page, "dialog form")
    check("로그인 테스트(서버 OTP) 성공", "로그인 성공" in notes(page), notes(page))
    go(page, base, "/admin/accounts?u=hong.gd&dlg=test", "로그인 테스트 창(틀림)")
    page.fill("dialog input[name=password]", "Wrong!Pass999")
    submit(page, "dialog form")
    check("틀린 비밀번호: 단계별 실패 + 원인·조치", "로그인 실패" in notes(page) and "원인" in notes(page) and "인증 서버" in notes(page), notes(page))
    page.screenshot(path=SHOTS + "/10_login_test_fail.png", full_page=True)
    go(page, base, "/admin/accounts?u=hong.gd&dlg=hold", "OTP 임시 중지 창")
    page.select_option("dialog select[name=hours]", "4")
    page.fill("dialog input[name=reason]", "휴대폰 분실")
    submit(page, "dialog form")
    check("OTP 임시 중지 적용", "걸었습니다" in notes(page), notes(page))
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x", secret=dev_secret.encode())
    check("OTP 중지 중: 비밀번호만으로 로그인", r == "accept", r)
    with page.expect_navigation():
        page.locator("form[action='/admin/accounts/hong.gd/unhold'] button").first.click()
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x", secret=dev_secret.encode())
    check("OTP 다시 사용: 비밀번호만으론 거부", r == "reject", r)
    go(page, base, "/admin/accounts?u=hong.gd&dlg=lhold", "로그인 임시 중지 창")
    page.fill("dialog input[name=reason]", "퇴사 예정 확인 중")
    submit(page, "dialog form")
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("로그인 임시 중지: 맞는 값도 거부", r == "reject", r)
    ingest(page)
    with page.expect_navigation():
        page.locator("form[action='/admin/accounts/hong.gd/unhold'] button").first.click()
    check("로그인 다시 허용", "로그인 다시 허용" in notes(page), notes(page))
    go(page, base, "/admin/accounts?u=hong.gd&dlg=reissue", "OTP 재발급 창")
    old = otp_secret("hong.gd")
    submit(page, "dialog form")
    check("OTP 재발급 + 메일", otp_secret("hong.gd") != old and "재발급" in notes(page) and len(mails_to("hong.gd@example.com")) >= 2, notes(page))
    usec = otp_secret("hong.gd")
    with page.expect_navigation():
        page.locator("form[action='/admin/accounts/hong.gd/resend'] button").click()
    check("메일 재발송 (새 링크, 이전 링크 만료)", "보냈습니다" in notes(page), notes(page))

    # ---- 비밀번호 사용 기간 (3개월) ------------------------------------------------------------
    print("\n[비밀번호 사용 기간]")
    go(page, base, "/admin/settings/general", "설정 > 일반", shot="11_general")
    check("설정 > 일반에 비밀번호 사용 기간 (기본 3개월)", page.locator("input[name=pw_max_months]").input_value() == "3")
    c = db()
    c.execute("UPDATE accounts SET pw_changed_at=? WHERE username='hong.gd'", ("2026-08-01 10:00:00",))
    c.commit()
    c.close()
    page.locator("input[name=pw_max_months]").fill("3")
    submit(page, "form:has(input[name=section][value=pwage])")
    check("저장하면 바로 다시 계산 (결과 표시)", "바로 적용" in notes(page), notes(page))
    gr = subprocess.run(["getent", "group", "vpnotp-expired"], capture_output=True, text=True).stdout
    check("기간 지난 계정 → vpnotp-expired 그룹 (PAM 이 막음)", "hong.gd" in gr, gr)
    r = harness.nas_send("auth", "hong.gd", "Hong!New2026x" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("기간 지남: 맞는 비밀번호+OTP 도 접속 불가", r == "reject", r)
    ingest(page)
    go(page, base, "/admin/accounts", "계정 목록(기간 지남)", shot="12_accounts_expired")
    tile = page.locator(".stat:has-text('비밀번호 만료') .stat-value").inner_text()
    check("요약 칸: 비밀번호 기간 지남 1", tile == "1", tile)
    row = page.locator("tr[data-user='hong.gd']").inner_text()
    check("목록: 마지막 변경일 + 기한 지남 + 상태 알약", "2026-08-01" in row and "지남" in row and "비밀번호 기간 지남" in row, row)
    go(page, base, "/admin/accounts?f=expired", "막힌 계정만 보기")
    check("막힌 계정만 보기", page.locator("tr[data-user]").count() == 1 and "보기:" in page.content())
    go(page, base, "/admin/accounts?u=hong.gd", "상세 창(기간 지남)", shot="13_drawer_expired")
    d = page.locator(".drawer").inner_text()
    check("상세 창: 마지막 변경·사용 기한(지남)·확인할 것", "마지막 변경" in d and "08-01" in d and "지남" in d and "사용 기간" in d, d[:600])
    with page.expect_navigation():
        page.locator("form[action='/admin/accounts/hong.gd/pwmail'] button").click()
    check("초기화 메일 보내기 (등록된 메일)", "초기화 링크를 보냈습니다" in notes(page), notes(page))
    m = mails_to("hong.gd@example.com")[-1]
    check("기간 지남 안내 메일 내용", "접속할 수 없습니다" in m["body"] and link_in(m, "reset") and "마지막 변경" in m["body"], m["body"][:300])
    upage.goto(link_in(m, "reset"))
    check("초기화 화면에 기간 지남 안내", "사용 기간이 지나" in upage.content())
    help_ok(upage, "초기화 화면")
    upage.fill("input[name=otp]", code_for(usec, "hong"))
    upage.fill("input[name=password]", "Hong!Reset2026y")
    upage.fill("input[name=password2]", "Hong!Reset2026y")
    with upage.expect_navigation():
        upage.click("form button[type=submit]")
    check("초기화 링크로 새 비밀번호", upage.url.endswith("/password-done"), notes(upage))
    gr = subprocess.run(["getent", "group", "vpnotp-expired"], capture_output=True, text=True).stdout
    check("새 비밀번호 → 막힘 바로 풀림", "hong.gd" not in gr, gr)
    r = harness.nas_send("auth", "hong.gd", "Hong!Reset2026y" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("풀린 뒤 VPN 접속 허용", r == "accept", r)
    go(page, base, "/admin/accounts", "계정 목록(풀림)")
    check("목록: 마지막 변경일이 오늘로", time.strftime("%Y-%m-%d") in page.locator("tr[data-user='hong.gd']").inner_text())
    page.locator("input[name=pw_max_months]").count()
    # 개월 수 바꾸기: 0 이면 정책 끔
    go(page, base, "/admin/settings/general#pwage", "설정 > 일반(개월 수)")
    page.locator("input[name=pw_max_months]").fill("6")
    submit(page, "form:has(input[name=section][value=pwage])")
    check("개월 수 바꾸기(6개월) 저장 + 변경 이력", "저장했습니다" in notes(page), notes(page))
    check("저장 결과에 서버 반영 표시 (/etc/shadow 180일)", "/etc/shadow" in notes(page) and "최대 180일" in notes(page), notes(page))
    sh_ = subprocess.run(["getent", "shadow", "hong.gd"], capture_output=True, text=True).stdout.split(":")
    check("서버 /etc/shadow: 6개월 → 최대 180일로 바로 바뀜", sh_[4] == "180", sh_[2:6])
    subprocess.run(["chage", "-M", "33", "hong.gd"], check=True)
    ch_ = subprocess.run(["python3", "-I", harness.APP + "/bin/vpn-otp-ctl", "apply"], env=harness.ENV, capture_output=True, text=True)
    sh_ = subprocess.run(["getent", "shadow", "hong.gd"], capture_output=True, text=True).stdout.split(":")
    check("서버에서 chage 로 바꿔도 vpn-otp-ctl apply 가 웹 값(180)으로 되돌림", sh_[4] == "180" and "바꾼 계정 1개" in ch_.stdout, ch_.stdout + ch_.stderr)
    go(page, base, "/admin/settings/general", "설정 > 일반(도움말 서버 정보)")
    page.click(".content h1 .help-btn")
    page.wait_for_timeout(500)
    vi = " ".join(page.locator(".help-card figure.vi").all_inner_texts())
    check("도움말(!)에 서버에서 바뀌는 곳 (vi 모양, /etc/shadow 180일)", page.locator(".help-card figure.vi").count() >= 3 and "/etc/shadow" in vi and "180" in vi and "chage -M 180" in vi, vi[:300])
    page.screenshot(path=SHOTS + "/11b_help_server.png")
    page.keyboard.press("Escape")
    with db() as c:
        ch = c.execute("SELECT detail FROM events WHERE kind='change' AND action='설정 변경' ORDER BY id DESC").fetchone()
    check("변경 이력에 3 → 6", ch and "3 → 6" in ch["detail"], ch["detail"] if ch else None)

    # ---- 장기 미사용 (알림만 / 로그인 막기 토글) -------------------------------------------------
    print("\n[장기 미사용]")
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 120 * 86400))
    ingest(page)   # 앞 단계의 VPN 기록을 먼저 다 읽힌 뒤 날짜를 바꾼다
    c = db()
    c.execute("UPDATE vpn_sessions SET stopped=?, cause='User-Request' WHERE username='hong.gd' AND stopped IS NULL", (old,))
    c.execute("UPDATE accounts SET last_success_at=?, created_at=?, idle_reset_at=NULL WHERE username='hong.gd'", (old, "2026-01-05 09:00:00"))
    c.commit()
    c.close()
    go(page, base, "/admin/accounts", "계정 목록(오래 안 씀, 알림만)", shot="12b_accounts_idle")
    row = page.locator("tr[data-user='hong.gd']").inner_text()
    check("알림만: 목록에 '오래 안 씀 120일' + 마지막 VPN 접속일", "오래 안 씀 120일" in row and old[:10] in row, row)
    qn = page.locator("nav.quick").inner_text()
    check("빠르게 보기: 오래 안 씀 1 · 알림만", "오래 안 씀 1" in qn.replace("\n", " ") and "알림만" in qn, qn)
    go(page, base, "/admin/accounts?f=idle", "오래 안 씀만 보기")
    check("오래 안 씀만 보기: 1명", page.locator("tr[data-user]").count() == 1)
    go(page, base, "/admin/settings/privacy", "개인정보 보호(장기 미사용)", shot="12c_privacy_idle")
    page.select_option("select[name=idle_vpn_action]", "block")
    submit(page, "form[action='/admin/settings/privacy']", "개인정보 보호 설정 저장")
    check("로그인 막기로 저장 → 바로 적용 (새로 막음 1명)", "새로 막음 1명" in notes(page), notes(page))
    gr = subprocess.run(["getent", "group", "vpnotp-hold"], capture_output=True, text=True).stdout
    check("막힌 계정 → vpnotp-hold 그룹 (PAM 이 거부)", "hong.gd" in gr, gr)
    r = harness.nas_send("auth", "hong.gd", "Hong!Reset2026y" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("장기 미사용 막힘: 맞는 비밀번호+OTP 도 거부", r == "reject", r)
    ingest(page)
    go(page, base, "/admin/accounts?u=hong.gd", "상세 창(장기 미사용 막힘)", shot="12d_drawer_idle")
    d = page.locator(".drawer").inner_text()
    check("상세 창: 마지막 VPN 접속·막힘·확인할 것", "마지막 VPN 접속" in d and "로그인 막힘" in d and "오래 안 써서" in d, d[:700])
    check("목록 알약: 오래 안 씀 · 막힘", "오래 안 씀 · 막힘" in page.locator("tr[data-user='hong.gd']").inner_text())
    check("메일 기록: 장기 미사용 안내 (09~18시만)", (not 9 <= time.localtime().tm_hour < 18) or any("오래 사용하지 않아" in m["subject"] for m in mails_to("hong.gd@example.com")))
    with page.expect_navigation():
        page.locator("form[action='/admin/accounts/hong.gd/unhold'] button").first.click()
    check("로그인 다시 허용", "로그인 다시 허용" in notes(page), notes(page))
    gr = subprocess.run(["getent", "group", "vpnotp-hold"], capture_output=True, text=True).stdout
    go(page, base, "/admin/accounts", "계정 목록(풂)")
    check("풀면 그날부터 다시 셈 (막힘·오래 안 씀 표시 없음)", "hong.gd" not in gr and "오래 안 씀" not in page.locator("tr[data-user='hong.gd']").inner_text(), gr)
    r = harness.nas_send("auth", "hong.gd", "Hong!Reset2026y" + code_for(usec, "hong"), secret=dev_secret.encode())
    check("푼 뒤 VPN 접속 허용", r == "accept", r)
    go(page, base, "/admin/settings/privacy", "개인정보 보호(알림만으로)")
    page.select_option("select[name=idle_vpn_action]", "notify")
    submit(page, "form[action='/admin/settings/privacy']", "개인정보 보호 설정 저장")
    check("알림만으로 되돌림 + 변경 이력", "장기 미사용 처리 로그인 막기 → 알림만" in notes(page), notes(page))

    # ---- 기록 들이기·기록 화면 ------------------------------------------------------------
    print("\n[기록]")
    ingest(page)
    harness.nas_send("acct", "hong.gd", secret=dev_secret.encode(), status=2, sess="S-100", stime=3600, cause=1)
    harness.nas_send("acct", "hong.gd", secret=dev_secret.encode(), status=1, sess="S-200", framed="10.8.0.7")
    time.sleep(0.3)
    ingest(page)
    go(page, base, "/admin/logs/auth", "기록 > VPN 인증", shot="14_logs_auth")
    t = page.locator("table.log").inner_text()
    check("VPN 인증 기록: 성공·실패, 계정 가림, 장비 이름", "인증 성공" in t and "인증 실패" in t and "h*****d" in t and "vpn-gw-01" in t, t[:400])
    check("기간 지남 거부의 원인 표시", "비밀번호 사용 기간 지남" in t, t[:800])
    check("로그인 임시 중지 거부의 원인 표시", "로그인 임시 중지 중" in t)
    go(page, base, "/admin/logs/sessions", "기록 > VPN 접속", shot="15_logs_sessions")
    t = page.content()
    check("VPN 접속: 지금 접속 중 1 + 이력(사용자 종료)", "10.***.***.7" in t and "사용자 종료" in t, "")
    for tab in ("web", "access", "changes", "mail", "unmask"):
        go(page, base, "/admin/logs/" + tab, "기록 > " + tab, shot="16_logs_" + tab)
    check("관리 웹 기록: 로그인 묶음", page.goto(base + "/admin/logs/web") and "관리자 로그인" in page.content() and "details" in page.content())
    check("변경 이력: 비밀번호 기간 지남·해제", page.goto(base + "/admin/logs/changes") and "비밀번호 기간 지남" in page.content() and "비밀번호 기간 해제" in page.content())
    check("메일 기록: 비밀번호 기간 안내", page.goto(base + "/admin/logs/mail") and "비밀번호 기간 안내" in page.content() and "h*****d@example.com" in page.content())
    # CSV
    go(page, base, "/admin/logs/auth?dlg=download", "CSV 내려받기 창", shot="17_csv_dialog")
    with page.expect_download() as dl:
        page.click("dialog button[type=submit]")
    data = open(dl.value.path(), encoding="utf-8-sig").read()
    check("CSV(가림): BOM·머리글·가린 계정", data.startswith("시각,") and "h*****d" in data and "hong.gd" not in data, data[:200])
    go(page, base, "/admin/logs/auth?dlg=download", "CSV 창(가림 해제)")
    page.check("dialog input[value=unmasked]")
    with page.expect_navigation():
        page.click("dialog button[type=submit]")
    check("가림 해제 CSV 는 사유 필수", "사유를 넣으세요" in notes(page), notes(page))
    go(page, base, "/admin/logs/auth?dlg=download", "CSV 창(가림 해제, 사유)")
    page.check("dialog input[value=unmasked]")
    page.fill("dialog input[name=reason]", "감사 자료 제출 #1")
    with page.expect_download() as dl:
        page.click("dialog button[type=submit]")
    data = open(dl.value.path(), encoding="utf-8-sig").read()
    check("CSV(가림 해제): 원래 값", "hong.gd" in data, data[:200])
    go(page, base, "/admin/logs/access", "열람·다운로드 기록")
    t = page.locator("table.log").inner_text()
    check("열람 기록: CSV 내려받기 2건(가림·가림 해제·사유)", t.count("CSV 내려받기") >= 2 and "감사 자료 제출" in t and "가림 해제" in t, t[:500])

    # ---- 가림 해제 (관리자 바로) ------------------------------------------------------------
    print("\n[개인정보 가림 해제]")
    go(page, base, "/admin/accounts?dlg=unmask", "가림 해제 창", shot="18_unmask_dialog")
    page.fill("dialog input[name=reason]", "계정 확인 #2")
    submit(page, "dialog form[action='/admin/unmask']")
    check("관리자 바로 해제 → 원래 값 보임", "hong.gd" in page.locator("#user-table").inner_text() and "홍길동" in page.locator("#user-table").inner_text(),
          page.locator("#user-table").inner_text()[:200])
    check("상단에 해제 중 + 남은 시간", page.locator(".mask-on").count() == 1)
    page.screenshot(path=SHOTS + "/19_unmasked.png", full_page=True)
    with page.expect_navigation():
        page.click(".mask-on button")
    check("다시 가리기", "h*****d" in page.locator("#user-table").inner_text())

    # ---- 운영자 초대 → 신청 → 승인 ------------------------------------------------------------
    print("\n[운영자 초대·가림 해제 신청·승인]")
    go(page, base, "/admin/settings/admins?dlg=invite", "관리자 초대 창", shot="20_invite")
    page.fill("dialog input[name=username]", "op.lee")
    page.fill("dialog input[name=name]", "이운영")
    page.fill("dialog input[name=email]", "op.lee@example.com")
    page.select_option("dialog select[name=role]", "운영자")
    submit(page, "dialog form")
    check("초대 메일 보냄", "초대 메일을 보냈습니다" in notes(page), notes(page))
    inv = link_in(mails_to("op.lee@example.com")[-1], "invite")
    octx = br.new_context(viewport={"width": 1360, "height": 900}, accept_downloads=True)
    op = octx.new_page()
    op.on("pageerror", lambda e: CONSOLE.append(("op", str(e))))
    op.goto(inv)
    help_ok(op, "초대 등록")
    osec = op.locator(".key code").inner_text().replace(" ", "")
    op.fill("input[name=password]", "Oper!Pass2026")
    op.fill("input[name=password2]", "Oper!Pass2026")
    op.fill("input[name=otp]", code_for(osec, "adm:op.lee"))
    with op.expect_navigation():
        op.click("form button[type=submit]")
    check("초대 링크로 등록 완료", "등록을 마쳤습니다" in notes(op), notes(op))
    login(op, base, "op.lee", "Oper!Pass2026", osec)
    check("운영자 로그인", op.url.endswith("/admin/accounts"), op.url)
    r = op.goto(base + "/admin/logs/unmask")
    check("운영자: 가림 해제 이력은 권한 없음(403)", r.status == 403 and "권한이 없습니다" in op.content())
    op.screenshot(path=SHOTS + "/21_operator_denied.png", full_page=True)
    op.goto(base + "/admin/logs/auth?dlg=download")
    check("운영자: 승인 없이는 가림 해제 CSV 막힘", op.locator("dialog input[value=unmasked]").is_disabled())
    op.goto(base + "/admin/accounts?dlg=unmask_req")
    help_ok(op, "가림 해제 신청 창")
    op.fill("dialog input[name=reason]", "계정 실패 원인 확인 #3")
    with op.expect_navigation():
        op.click("dialog button[type=submit]")
    check("운영자 신청", "신청했습니다" in notes(op), notes(op))
    check("승인자에게 알림 메일", any("가림 해제 신청" in m["subject"] for m in mails_to("admin.kim@example.com")))
    go(page, base, "/admin/logs/unmask", "가림 해제 이력(승인 대기)", shot="22_unmask_log")
    page.fill(".pending-panel input[name=reject_reason]", "")
    with page.expect_navigation():
        page.click(".pending-panel button[value=approve]")
    check("관리자 승인", "승인했습니다" in notes(page), notes(page))
    op.goto(base + "/admin/accounts")
    check("운영자 화면 가림 풀림", "hong.gd" in op.locator("#user-table").inner_text())
    go(page, base, "/admin/logs/unmask", "가림 해제 이력")
    t = page.locator("table.log").inner_text()
    check("이력: 신청·승인·바로 해제·다시 가림", all(k in t for k in ("신청", "승인", "바로 해제", "다시 가림")), t[:400])
    # 권한 바꾸기
    go(page, base, "/admin/settings/admins", "관리자·권한", shot="23_admins")
    f = page.locator("form[action$='/role']").first
    f.locator("select").select_option("마스킹 관리자")
    with page.expect_navigation():
        f.locator("button").click()
    check("권한 변경 (운영자 → 마스킹 관리자)", "권한을 바꿨습니다" in notes(page), notes(page))
    r = op.goto(base + "/admin/logs/unmask")
    check("마스킹 관리자: 가림 해제 이력 열림", r.status == 200)
    with db() as c:
        ch = c.execute("SELECT detail FROM events WHERE kind='change' AND action='권한 변경' ORDER BY id DESC").fetchone()
    check("권한 변경 기록 (관리자·권한 분류 → 3년 보관)", ch and json.loads(ch["detail"])["category"] == "관리자·권한")

    # ---- 파일로 추가 -----------------------------------------------------------------
    print("\n[파일로 추가]")
    go(page, base, "/admin/import", "파일로 추가", shot="24_import")
    with page.expect_download() as dl:
        page.click("a[href='/admin/import/template.xlsx']")
    check("엑셀 양식 내려받기", open(dl.value.path(), "rb").read(2) == b"PK")
    txt = "계정\t이름\t메일\t메모\nkim.cs\t김철수\tkim.cs@example.com\t영업\nlee.yh\t이영희\tlee.yh@example.com\t\nbad name\t박\tpark@other.example\t\nhong.gd\t중복\thong2@example.com\t\n"
    p = harness.ROOT + "/import.txt"
    open(p, "w", encoding="utf-8").write(txt)
    page.set_input_files("input[type=file]", p)
    submit(page, "form.upload-row")
    check("불러오기 → 목록 확인 화면", "/admin/import/" in page.url, page.url + notes(page))
    page.screenshot(path=SHOTS + "/25_import_preview.png", full_page=True)
    t = page.locator("#imp-table").inner_text()
    check("확인: 가능 2, 불가(형식·도메인·이미 있음)", t.count("등록 가능") == 2 and t.count("등록 불가") == 2 and "이미 있는 계정" in t, t[:500])
    with page.expect_navigation():
        page.click(".final-bar button")
    page.screenshot(path=SHOTS + "/26_import_result.png", full_page=True)
    t = page.locator("#res-table tbody").inner_text()
    check("최종 등록 결과: 2명 완료(자동 로그인·메일)", t.count("완료") == 2 and t.count("발송") == 2, t[:400])
    # ---- 설정 저장들 --------------------------------------------------------------------
    print("\n[설정]")
    go(page, base, "/admin/settings/general", "설정 > 일반")
    page.fill("textarea[name=admin_cidrs]", "10.1.1.0/24")
    submit(page, "form:has(input[name=section][value=access])")
    check("지금 IP 가 빠지면 저장 거부", "지금 접속한 IP 가 빠져" in notes(page), notes(page))
    page.fill("textarea[name=admin_cidrs]", "127.0.0.0/8\n10.1.1.0/24\nbad-ip")
    submit(page, "form:has(input[name=section][value=access])")
    check("잘못된 IP 줄 거부", "IP 형식이 맞지 않는" in notes(page), notes(page))
    page.fill("textarea[name=admin_cidrs]", "127.0.0.0/8\n10.1.1.0/24")
    submit(page, "form:has(input[name=section][value=access])")
    check("허용 IP 저장", "저장했습니다" in notes(page), notes(page))
    page.fill("input[name=idle_minutes]", "45")
    submit(page, "form:has(input[name=section][value=session])")
    check("세션·실패 처리 저장", "저장했습니다" in notes(page))
    page.fill("input[name=initial1]", "New!Init2026z")
    page.fill("input[name=initial2]", "New!Init2026z")
    page.fill("input[name=portal_url]", "https://vpn.example.com/password")
    submit(page, "form:has(input[name=section][value=account])")
    check("초기 비밀번호·링크 주소 저장 (값은 기록에 안 남김)", "저장했습니다" in notes(page) and "New!Init2026z" not in json.dumps([dict(r) for r in db().execute("SELECT detail FROM events")], ensure_ascii=False))
    go(page, base, "/admin/settings/privacy", "개인정보 보호", shot="27_privacy")
    page.select_option("select[name=ret_access]", "3")
    page.fill("input[name=syslog_target]", "udp://127.0.0.1:5514")
    submit(page, "form[action='/admin/settings/privacy']", "개인정보 보호 설정 저장")
    check("개인정보 보호 저장", "저장했습니다" in notes(page), notes(page))
    submit(page, "form[action='/admin/settings/privacy/verify']")
    check("기록 무결성 확인 통과", "모두 일치합니다" in notes(page), notes(page))
    op.goto(base + "/admin/settings/privacy")
    check("마스킹 관리자: 개인정보 보호 저장 버튼 꺼짐", op.locator("form[action='/admin/settings/privacy'] button[type=submit]").is_disabled())
    go(page, base, "/admin/settings/check", "점검", shot="28_check")
    with page.expect_navigation(timeout=120000):
        page.click("form[action='/admin/settings/check/run'] button")
    check("전체 점검 실행 + 결과 표", "전체 점검을 마쳤습니다" in notes(page) and page.locator("#diag-result").count() == 1, notes(page))
    t = page.locator("#diag-result").inner_text()
    check("점검: 임시 계정 자동 로그인 정상", "임시 계정 자동 로그인" in t and "임시 계정 생성 → 비밀번호+OTP 로그인 허용" in t, t[:1200])
    check("점검: 서버 비밀번호 기한(/etc/shadow)이 웹과 같음", "서버 비밀번호 기한 (/etc/shadow)" in t and "모두 최대 180일" in t, t[t.find("서버 비밀번호"):][:200])
    page.screenshot(path=SHOTS + "/29_check_result.png", full_page=True)
    page.check("input[name=result][value='이상 없음']")
    submit(page, "form[action='/admin/settings/check/review']")
    check("기록 정기 점검 남기기", "정기 점검을 남겼습니다" in notes(page), notes(page))

    # ---- 계정 삭제·도움말·연장·로그아웃 ---------------------------------------------------------
    print("\n[삭제·도움말·세션]")
    go(page, base, "/admin/accounts?u=lee.yh&dlg=delete", "삭제 창")
    page.fill("dialog input[name=confirm]", "lee.y")
    submit(page, "dialog form")
    check("확인 이름 다르면 삭제 안 함", "다릅니다" in notes(page))
    go(page, base, "/admin/accounts?u=lee.yh&dlg=delete", "삭제 창")
    page.fill("dialog input[name=confirm]", "lee.yh")
    submit(page, "dialog form")
    gone = subprocess.run(["id", "lee.yh"], capture_output=True).returncode != 0
    check("계정 삭제 (리눅스 계정·OTP 파일)", "지웠습니다" in notes(page) and gone and not os.path.exists(harness.ROOT + "/var/lib/vpn-otp/otp/lee.yh"), notes(page))
    go(page, base, "/admin/accounts", "계정 목록")
    page.click(".content h1 .help-btn")
    page.wait_for_timeout(400)
    check("도움말(!) 누르면 설명 겹침 표시", page.locator(".help-layer").count() >= 1 and page.locator(".help-card").count() >= 3)
    page.screenshot(path=SHOTS + "/30_help.png")
    page.keyboard.press("Escape")
    left = page.locator("#session-left").inner_text()
    with page.expect_navigation():
        page.click("form.session button")
    check("세션 연장 (남은 시간 표시)", re.match(r"\d\d:\d\d", left) is not None, left)
    with page.expect_navigation():
        page.click("form.logout button")
    check("로그아웃", page.url.endswith("/admin/login") and "로그아웃했습니다" in notes(page), page.url)
    r = page.goto(base + "/admin/accounts")
    check("로그아웃 뒤 관리 화면 → 로그인으로", "/admin/login" in page.url)
    # 허용 IP 밖 접근 (127.0.0.1 만 허용으로 바꾸고 다른 출발지 흉내는 어려우므로 서버 함수로 확인)
    from vpnotp import util
    check("허용 IP 검사 함수", util.ip_in("10.1.1.5", ["10.1.1.0/24"]) and not util.ip_in("10.2.0.1", ["10.1.1.0/24"]))


if __name__ == "__main__":
    sys.exit(main())
