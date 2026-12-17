"""부서·조직도 · 등록 안 된 계정 · 월간 접속 이력 메일 · 부서장 화면 흐름 시험 (Playwright). 실행: python3 e2e_org.py"""
import json
import os
import subprocess
import sys
import time
import traceback

import e2e
import harness
from e2e import CONSOLE, RESULTS, SHOTS, check, code_for, db, go, ingest, login, mails_to, notes, otp_secret, submit

from playwright.sync_api import sync_playwright

from vpnotp import totp


def gecos(u):
    return subprocess.run(["getent", "passwd", u], capture_output=True, text=True).stdout.split(":")[4] if u else ""


def org_url(page):
    return page.url.split("?")[0]


def setup(page, base, info):
    A_USER, A_PW = "admin.kim", "Adm!nPass2026"
    page.goto(base + "/setup")
    secret = page.locator(".key code").inner_text().replace(" ", "")
    for k, v in (("code", info["code"]), ("username", A_USER), ("name", "김관리"), ("email", "admin.kim@example.com"), ("password", A_PW), ("password2", A_PW)):
        page.fill("input[name=%s]" % k, v)
    page.fill("input[name=otp]", code_for(secret, "adm:" + A_USER))
    submit(page, "form[action='/setup']")
    login(page, base, A_USER, A_PW, secret)
    page.goto(base + "/admin/settings/mail")
    page.fill("input[name=smtp_host]", "127.0.0.1")
    page.fill("input[name=smtp_port]", str(harness.SMTP_PORT))
    page.fill("input[name=smtp_from]", "vpn-otp@example.com")
    page.fill("textarea[name=mail_domains]", "example.com")
    page.select_option("select[name=smtp_security]", "none")
    submit(page, "form[action='/admin/settings/mail']", "메일 설정 저장")
    page.goto(base + "/admin/radius")
    dev = "DevSecret12345678xyz"
    page.fill("#radius-json", '{"clients": [{"name": "vpn-gw-01", "ipaddr": "%s", "secret": "%s", "require_message_authenticator": true}]}' % (harness.NAS_IP, dev))
    with page.expect_navigation():
        page.click("button[name=mode][value=save]")
    check("준비: 관리자·메일·RADIUS 장비", "적용했습니다" in notes(page), notes(page))
    return dev.encode()


def new_dept(page, base, name, parent_label=None):
    go(page, base, "/admin/org?dlg=new", "새 부서 창 (%s)" % name)
    page.fill("dialog input[name=name]", name)
    if parent_label:
        page.select_option("dialog select[name=parent]", label=parent_label)
    else:
        page.select_option("dialog select[name=parent]", "")
    submit(page, "dialog form")
    return "부서를 만들었습니다" in notes(page)


def new_account(page, base, u, name, dept_label=None):
    go(page, base, "/admin/accounts?dlg=new", "새 계정 창 (%s)" % u)
    page.fill("dialog input[name=username]", u)
    page.fill("dialog input[name=name]", name)
    page.fill("dialog input[name=email]", u + "@example.com")
    if dept_label:
        page.select_option("dialog select[name=dept_id]", label=dept_label)
    submit(page, "dialog form")
    return notes(page)


def drag(page, src, dst):
    with page.expect_navigation():
        page.drag_and_drop(src, dst)


def scenario(br, page, base, info):
    dev = setup(page, base, info)

    # ---- 조직도: 부서 만들기 ------------------------------------------------------------
    print("\n[조직도: 부서 만들기]")
    go(page, base, "/admin/org", "조직도(빈)", shot="40_org_empty")
    check("계정 관리에 '계정 목록 | 조직도' 탭", page.locator("nav.tabs a").all_inner_texts()[:2] == ["계정 목록", "조직도"], page.locator("nav.tabs a").all_inner_texts())
    check("부서 만들기: 경영지원본부", new_dept(page, base, "경영지원본부"))
    check("부서 만들기: 인사팀 (경영지원본부 아래)", new_dept(page, base, "인사팀", "경영지원본부"))
    check("부서 만들기: 영업본부", new_dept(page, base, "영업본부"))
    check("같은 이름 부서는 거부 + 원인·조치", not new_dept(page, base, "인사팀") and "이미 있는 부서 이름" in notes(page) and "조치" in notes(page), notes(page))
    check("쉼표 든 부서 이름 거부 (서버 계정 설명 보호)", not new_dept(page, base, "영업,1팀") and "쓸 수 없는 글자" in notes(page), notes(page))

    # ---- 계정 + 부서 → 서버 GECOS ----------------------------------------------------------
    print("\n[계정과 부서]")
    n = new_account(page, base, "hong.gd", "홍길동", "　인사팀")
    check("새 계정 + 부서 → 생성 성공", "계정을 만들었습니다" in n and "부서 인사팀" in n, n)
    check("서버 /etc/passwd 계정 설명 = '홍길동,인사팀'", gecos("hong.gd") == "홍길동,인사팀", gecos("hong.gd"))
    new_account(page, base, "kim.cs", "김철수")
    new_account(page, base, "park.hn", "박하나", "경영지원본부")
    new_account(page, base, "lee.yh", "이영희", "영업본부")
    check("부서 없이 만든 계정은 이름만", gecos("kim.cs") == "김철수", gecos("kim.cs"))
    go(page, base, "/admin/accounts", "계정 목록(부서 칸)", shot="41_accounts_dept")
    row = page.locator("tr[data-user='hong.gd']").inner_text()
    check("목록에 부서 칸", "인사팀" in row, row)
    hdr = page.locator("table.users thead").inner_text()
    check("목록 머리글: 계정·이름·부서·메일", hdr.index("부서") < hdr.index("메일"), hdr)
    dsel = page.locator("form.search select[name=dept]")
    with page.expect_navigation():
        dsel.select_option(label="경영지원본부")
    check("부서로 거르기(아래 부서 포함): hong.gd·park.hn", sorted(page.locator("tr[data-user]").evaluate_all("rs => rs.map(r => r.dataset.user)")) == ["hong.gd", "park.hn"],
          page.locator("tr[data-user]").evaluate_all("rs => rs.map(r => r.dataset.user)"))
    go(page, base, "/admin/accounts?dept=none", "부서 없음만")
    check("부서 없음만: kim.cs", page.locator("tr[data-user]").evaluate_all("rs => rs.map(r => r.dataset.user)") == ["kim.cs"])
    go(page, base, "/admin/accounts?q=%EC%9D%B8%EC%82%AC", "부서 이름으로 찾기")
    check("검색어로 부서 이름도 찾음 ('인사')", "hong.gd" in page.locator("tr[data-user]").evaluate_all("rs => rs.map(r => r.dataset.user)"))
    go(page, base, "/admin/accounts?u=hong.gd&dlg=info", "정보 고치기(부서)")
    page.select_option("dialog select[name=dept_id]", label="영업본부")
    submit(page, "dialog form")
    check("정보 고치기로 부서 바꿈 → 서버 계정 설명도 바뀜", "저장했습니다" in notes(page) and gecos("hong.gd") == "홍길동,영업본부", (notes(page), gecos("hong.gd")))
    d = page.locator(".drawer").inner_text()
    check("상세 창: 부서 줄", "부서" in d and "영업본부" in d, d[:600])

    # ---- 조직도: 끌어다 놓기 ---------------------------------------------------------------
    print("\n[조직도: 끌어다 놓기]")
    go(page, base, "/admin/org", "조직도", shot="42_org_tree")
    drag(page, ".org-none [data-drag='user:kim.cs']", ".org-row:has(a:text-is('인사팀'))")
    check("사람 끌어다 놓기: kim.cs → 인사팀", "kim.cs" not in notes(page) and "옮겼습니다" in notes(page) and gecos("kim.cs") == "김철수,인사팀", (notes(page), gecos("kim.cs")))
    check("저장 결과에 서버 반영 표시", "/etc/passwd" in notes(page), notes(page))
    drag(page, ".org-row:has(a:text-is('영업본부'))", ".org-row:has(a:text-is('경영지원본부'))")
    check("부서 끌어다 놓기: 영업본부 → 경영지원본부 아래", "경영지원본부 > 영업본부" in notes(page), notes(page))
    drag(page, ".org-row:has(a:text-is('영업본부'))", ".org-root")
    with db() as c:
        top = c.execute("SELECT parent_id FROM depts WHERE name='영업본부'").fetchone()[0]
    check("부서를 '최상위' 칸에 놓으면 맨 위로", top is None, top)
    with page.expect_navigation():
        page.click(".org-row a:text-is('경영지원본부')")
    page.select_option(".org-form select[name=head]", "park.hn")
    submit(page, ".org-form:has(select[name=head])")
    check("부서장 지정: 경영지원본부 = park.hn", "부서장을 저장했습니다" in notes(page), notes(page))
    with page.expect_navigation():
        page.click(".org-row a:text-is('영업본부')")
    page.select_option(".org-form select[name=head]", "lee.yh")
    submit(page, ".org-form:has(select[name=head])")
    with page.expect_navigation():
        page.click(".org-row a:text-is('인사팀')")
    page.fill(".org-form input[name=name]", "인사총무팀")
    submit(page, ".org-form:has(input[name=name])")
    check("부서 이름 바꾸기 → 그 부서 사람 서버 설명도", "바꿨습니다" in notes(page) and gecos("kim.cs") == "김철수,인사총무팀", (notes(page), gecos("kim.cs")))
    page.screenshot(path=SHOTS + "/43_org_detail.png", full_page=True)
    e2e.help_ok(page, "조직도 상세")
    # 마우스 없이 옮기기
    page.click("details.org-more summary")
    page.check(".org-checks input[value='kim.cs']")
    page.select_option("details.org-more select[name=to]", "")
    submit(page, "details.org-more form")
    check("선택해서 옮기기(부서 없음으로)", "1명을 옮겼습니다" in notes(page) and gecos("kim.cs") == "김철수", (notes(page), gecos("kim.cs")))
    url = page.url
    go(page, base, url.replace(base, "") + "&dlg=add", "사람 넣기 창")
    page.check("dialog input[value='kim.cs']")
    page.check("dialog input[value='hong.gd']")
    submit(page, "dialog form")
    check("사람 넣기 창으로 2명 넣기", "2명을 넣었습니다" in notes(page), notes(page))
    go(page, base, "/admin/org?d=%s&dlg=delete" % page.url.split("d=")[1].split("&")[0], "부서 지우기 창")
    with db() as c:
        hrid = c.execute("SELECT id FROM depts WHERE name='인사총무팀'").fetchone()[0]
    page.goto(base + "/admin/org?d=%d" % hrid)
    page.screenshot(path=SHOTS + "/43b_org_filled.png", full_page=True)
    before = page.url
    page.drag_and_drop(".org-row:has(a:text-is('영업본부'))", ".org-none")
    page.wait_for_timeout(800)
    check("부서를 '부서 없음'에 놓으면 아무 일 없음(놓을 수 없는 곳)", page.url == before and not notes(page), (page.url, notes(page)))

    # ---- 조직도 파일로 올리기 ---------------------------------------------------------------
    print("\n[조직도 파일로 올리기]")
    go(page, base, "/admin/org/upload", "조직도 파일로 올리기", shot="44_org_upload")
    with page.expect_download() as dl:
        page.click("a[href='/admin/org/template.xlsx']")
    check("조직도 엑셀 양식 내려받기", open(dl.value.path(), "rb").read(2) == b"PK")
    bad = "부서\t상위 부서\t부서장\t계정\n노무파트\t인사총무팀\tghost.x\tnobody\nA팀\tB팀\t\t\nB팀\tA팀\t\t\n"
    p = harness.ROOT + "/org-bad.txt"
    open(p, "w", encoding="utf-8").write(bad)
    page.set_input_files("input[type=file]", p)
    submit(page, "form[action='/admin/org/upload']")
    t = page.content()
    check("문제 있는 파일: 줄 번호와 원인 + 적용 버튼 꺼짐", "고칠 곳" in t and "ghost.x" in t and "돌고 돕니다" in t and page.locator(".final-bar button").is_disabled(), notes(page)[:300])
    page.screenshot(path=SHOTS + "/45_org_upload_bad.png", full_page=True)
    good = "부서\t상위 부서\t부서장\t계정\n노무파트\t인사총무팀\thong.gd\thong.gd\n영업1팀\t영업본부\t\tlee.yh\n"
    open(p, "w", encoding="utf-8").write(good)
    page.goto(base + "/admin/org/upload")
    page.set_input_files("input[type=file]", p)
    submit(page, "form[action='/admin/org/upload']")
    t = page.locator("main").inner_text()
    check("바뀌는 점 미리 보기: 새 부서 2, 사람 옮김 2, 지우는 것 없음", "노무파트" in t and "영업1팀" in t and page.locator(".stat:has-text('새 부서') .stat-value").inner_text() == "2"
          and page.locator(".stat:has-text('사람 옮김') .stat-value").inner_text() == "2", t[:500])
    page.screenshot(path=SHOTS + "/46_org_upload_preview.png", full_page=True)
    with page.expect_navigation():
        page.click(".final-bar button")
    check("적용 → 조직도 바뀜 + 서버 반영", "파일대로 바꿨습니다" in notes(page) and gecos("hong.gd") == "홍길동,노무파트" and gecos("lee.yh") == "이영희,영업1팀",
          (notes(page), gecos("hong.gd"), gecos("lee.yh")))
    with page.expect_download() as dl:
        page.click("a[href='/admin/org/export.xlsx']")
    check("지금 조직도 내려받기(.xlsx)", open(dl.value.path(), "rb").read(2) == b"PK")
    with db() as c:
        acc = c.execute("SELECT * FROM events WHERE kind='access' AND action='조직도 내려받기' ORDER BY id DESC").fetchone()
    check("조직도 내려받기가 열람·다운로드 기록에 남음", acc is not None)

    # ---- VPN 접속 · 등록 안 된 계정 -----------------------------------------------------------
    print("\n[등록 안 된 계정의 VPN 접속 시도]")
    hsec = otp_secret("hong.gd")
    r = harness.nas_send("auth", "hong.gd", "Init!Pass2026" + code_for(hsec, "hong"), secret=dev)
    check("hong.gd VPN 로그인", r == "accept", r)
    harness.nas_send("acct", "hong.gd", secret=dev, status=1, sess="S-1")
    time.sleep(1.2)
    harness.nas_send("acct", "hong.gd", secret=dev, status=2, sess="S-1", stime=5400, cause=1)
    harness.nas_send("auth", "hong.gd", "Wrong!Pass1" + "000000", secret=dev)
    ksec = otp_secret("kim.cs")
    harness.nas_send("auth", "kim.cs", "Init!Pass2026" + code_for(ksec, "kim"), secret=dev)
    for i in range(3):
        harness.nas_send("auth", "ghost.user", "guess%d" % i + "123456", secret=dev, calling="198.51.100.7")
    go(page, base, "/admin/accounts", "계정 목록")
    ingest(page)
    time.sleep(0.5)
    go(page, base, "/admin/accounts", "계정 목록(등록 안 된 계정)", shot="47_unknown_card")
    card = page.locator("#unknown-card").inner_text()
    check("등록 안 된 계정 카드: ghost.user 3회, IP 가림", "g********r" in card and "3회" in card and "198.***.***.7" in card, card[:400])
    with db() as c:
        fv = {r["username"]: r["first_vpn_at"] for r in c.execute("SELECT username, first_vpn_at FROM accounts")}
    check("VPN 시도한 계정만 처음 시도 시각이 적힘 (월간 메일 대상)", fv["hong.gd"] and fv["kim.cs"] and not fv["park.hn"], fv)
    harness.nas_send("auth", "typo.name", "x" + "123456", secret=dev)
    page.evaluate("fetch('/admin/radius/watch?poll=1&name=vpn-gw-01').then(r=>r.text())")
    j = page.evaluate("fetch('/admin/accounts/unknown?poll=1').then(r=>r.json())")
    check("자동 갱신 주소: JSON 으로 새 시도 2개", j["n"] == 2 and "t*******e" in j["html"], j.get("n"))
    for _ in range(45):
        if "t*******e" in page.locator("#unknown-card").inner_text():
            break
        time.sleep(1)
    check("열어 둔 화면에서 30초 안에 카드가 새로 그려짐", "2개 계정" in page.locator("#unknown-card").inner_text(), page.locator("#unknown-card").inner_text()[:200])
    with page.expect_navigation():
        page.locator("#unknown-card tr:has-text('t*******e') form button").click()
    check("숨기기 → 카드에서 빠짐", "숨겼습니다" in notes(page) and "t*******e" not in page.locator("#unknown-card").inner_text())
    with page.expect_navigation():
        page.locator("#unknown-card a:has-text('계정 만들기')").first.click()
    check("계정 만들기 → 계정 칸이 채워진 새 계정 창", page.locator("dialog input[name=username]").input_value() == "ghost.user")
    go(page, base, "/admin/logs/auth?unknown=1", "기록 > VPN 인증(등록 안 된 계정만)")
    t = page.locator("table.log").inner_text()
    check("VPN 인증 기록: 등록 안 된 계정만 거르기", "g********r" in t and "h*****d" not in t and "관리 웹에 없는 계정" in t, t[:300])

    # ---- 설정 > 월간 접속 이력 ------------------------------------------------------------------
    print("\n[월간 접속 이력]")
    go(page, base, "/admin/settings/report", "설정 > 월간 접속 이력", shot="48_report_off")
    check("기본은 꺼짐", not page.locator("input[name=report_on]").is_checked())
    facts = page.locator("dl.facts").inner_text()
    check("공휴일 자동 맞춤 안내: 매월 말일·발송 직전, 다음 말일 날짜", "공휴일 맞춤" in facts and "매월 말일과 발송 직전" in facts and "12-31" in facts, facts[-300:])
    t = page.locator(".firsts").inner_text()
    check("앞으로 발송일: 2027년 1월은 4일(월) (1일 공휴일)", "2027-01-04" in page.content() or "01-04 (월)" in t, t[:200])
    page.check("input[name=report_on]", force=True)
    submit(page, "form[action='/admin/settings/report']", "자동 발송 저장")
    check("자동 발송 켬 → 다음 발송일 안내", "저장했습니다" in notes(page) and "발송" in notes(page), notes(page))
    page.fill("form[action='/admin/settings/report/holiday'] input[name=day]", "2027-01-04")
    page.fill("form[action='/admin/settings/report/holiday'] input[name=name]", "창립기념일")
    submit(page, "form[action='/admin/settings/report/holiday']")
    check("회사 휴무일 더하기 → 다음 발송일 1/5 로", "2027-01-05" in notes(page), notes(page))
    with page.expect_navigation():
        page.locator("tr:has-text('창립기념일') form button").click()
    check("회사 휴무일 지우기", "지움" in notes(page), notes(page))
    cards = page.locator(".year-cards").inner_text()
    check("해별 상태: 2026 관리자 확인, 2027 계산값 · 확인 필요", "2026년" in cards and "관리자 확인" in cards and "2027년" in cards and "계산값" in cards, cards)
    check("내년이 계산값이면 '확인 필요' 알림", "2027년 공휴일이 계산값입니다" in page.locator("section:has(#holiday)").inner_text())
    page.click("details:has(textarea[name=lines]) summary")
    page.fill("textarea[name=lines]", "2027-06-03 임시공휴일\n2027-13-01 잘못")
    submit(page, "form:has(textarea[name=lines])")
    check("여러 날 넣기: 틀린 줄이 있으면 하나도 안 넣고 줄 번호", "2번째 줄" in notes(page) and not page.locator("tr:has-text('임시공휴일')").count(), notes(page))
    page.click("details:has(textarea[name=lines]) summary")
    page.fill("textarea[name=lines]", "2027-06-03 임시공휴일\n2027.12.31 회사 휴무일")
    submit(page, "form:has(textarea[name=lines])")
    check("여러 날 넣기: 2일", "2일 한 번에 넣음" in notes(page) and page.locator("tr:has-text('임시공휴일')").count() == 1, notes(page))
    page.screenshot(path=SHOTS + "/49b_holiday.png", full_page=True)
    # 특일 정보 연동 (가짜 공공데이터포털)
    import http.server
    import threading
    import urllib.parse as up

    class Fake(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            q = up.parse_qs(up.urlsplit(self.path).query)
            y, m = int(q["solYear"][0]), int(q["solMonth"][0])
            from vpnotp import holidays_kr
            items = "".join("<item><dateName>%s</dateName><isHoliday>Y</isHoliday><locdate>%s</locdate></item>" % (n, d.strftime("%Y%m%d"))
                            for d, n in holidays_kr.holidays(y) if d.month == m and y == 2027)
            data = ("<response><header><resultCode>00</resultCode></header><body><items>%s</items></body></response>" % items).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    fsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=fsrv.serve_forever, daemon=True).start()
    page.click("details:has(form[action$='/holiday/api']) summary")
    page.fill("form[action$='/holiday/api'] input[name=key]", "TestKey+123/abc==")
    page.fill("form[action$='/holiday/api'] input[name=url]", "http://127.0.0.1:%d/getRestDeInfo" % fsrv.server_address[1])
    submit(page, "form[action$='/holiday/api']", "연동 저장")
    check("특일 정보 연동 저장 → 바로 가져옴 (2027년 24일)", "가져왔습니다" in notes(page) and "2027년 24일" in notes(page), notes(page))
    check("2027 상태: 공식 자료", "공식 자료" in page.locator(".year-cards").inner_text())
    check("인증키는 화면에 다시 안 보임", "TestKey+123" not in page.content())
    fsrv.shutdown()
    fsrv.server_close()
    submit(page, "form[action$='/holiday/api']", "지금 가져오기")
    check("연동 실패: 원인·조치 (밖으로 나갈 수 있는지·프록시)", "연결하지 못했습니다" in notes(page) and "https_proxy" in notes(page), notes(page))
    with db() as c:
        leaked = c.execute("SELECT COUNT(*) FROM events WHERE detail LIKE '%TestKey%'").fetchone()[0]
    check("인증키 값은 기록에 남지 않음", leaked == 0)
    page.click("details:has(#pick-exclude) summary")
    page.check("#pick-exclude input[value='kim.cs']")
    submit(page, "details:has(#pick-exclude) form")
    check("발송 제외에 넣기", "1명을 발송 제외에 넣었습니다" in notes(page) and "k****s" in page.locator(".excl-chips").inner_text(), notes(page))
    page.screenshot(path=SHOTS + "/49_report_on.png", full_page=True)
    n0 = len(harness.MAILS)
    go(page, base, "/admin/settings/report?dlg=send", "지금 보내기 창")
    submit(page, "dialog form")
    new = harness.MAILS[n0:]
    users = sorted(m["to"][0] for m in new if "부서" not in m["subject"])
    heads = sorted(m["to"][0] for m in new if "부서 VPN 접속 이력" in m["subject"])
    check("지금 보내기: 사용자 메일은 VPN 시도한 hong.gd 만 (kim.cs 제외, park.hn·lee.yh 시도 없음)", users == ["hong.gd@example.com"], (users, notes(page)))
    check("지금 보내기: 부서장 메일 3명 (경영지원본부 park.hn, 영업본부 lee.yh, 노무파트 hong.gd)",
          heads == ["hong.gd@example.com", "lee.yh@example.com", "park.hn@example.com"], heads)
    um = next(m for m in new if m["to"] == ["hong.gd@example.com"] and "부서" not in m["subject"])
    check("사용자 메일: HTML 표 (지난달·최근 1년, 년·월)", "<table" in um["html"] and "최근 1년 월별 이력" in um["html"] and "로그인 성공" in um["html"], um["subject"])
    hm = next(m for m in new if m["to"] == ["park.hn@example.com"])
    check("부서장 메일(park.hn): 아래 부서 사람 포함", "부서 VPN 접속 이력" in hm["subject"] and "hong.gd" in hm["html"] and "kim.cs" in hm["html"] and "/dept" in hm["html"],
          hm["subject"])
    go(page, base, "/admin/settings/report", "월간 접속 이력(보낸 뒤)")
    check("이번 달 상태: 보냄", "보냄" in page.locator(".facts").inner_text())
    # 재발송
    page.check("#pick-resend input[name=subject][value='hong.gd']")
    page.check("#pick-resend input[name=to][value='park.hn']")
    page.check("#pick-resend input[name=to][value='lee.yh']")
    month = time.strftime("%Y-%m")
    page.select_option("select[name=month]", month)
    page.fill("input[name=reason]", "팀장 확인 요청 #77")
    with page.expect_navigation():
        page.click("button[formaction='/admin/settings/report/preview']")
    check("미리보기: 메일 모양 표시", page.locator(".mail-body table").count() >= 2 and "VPN 접속 이력" in page.locator(".mail-preview h2").inner_text(), notes(page))
    page.screenshot(path=SHOTS + "/50_report_preview.png", full_page=True)
    go(page, base, "/admin/settings/report#resend", "재발송")
    page.check("#pick-resend input[name=subject][value='hong.gd']")
    page.check("#pick-resend input[name=to][value='park.hn']")
    page.check("#pick-resend input[name=to][value='lee.yh']")
    page.select_option("select[name=month]", month)
    n0 = len(harness.MAILS)
    with page.expect_navigation():
        page.click("form[action='/admin/settings/report/resend'] button:not([formaction])")
    check("재발송: 사유 없으면 거부", "사유를 넣으세요" in notes(page), notes(page))
    page.check("#pick-resend input[name=subject][value='hong.gd']")
    page.check("#pick-resend input[name=to][value='park.hn']")
    page.check("#pick-resend input[name=to][value='lee.yh']")
    page.select_option("select[name=month]", month)
    page.fill("input[name=reason]", "팀장 확인 요청 #77")
    with page.expect_navigation():
        page.click("form[action='/admin/settings/report/resend'] button:not([formaction])")
    new = harness.MAILS[n0:]
    check("재발송 2명 + IP 가림", "2명에게" in notes(page) and len(new) == 2 and all("203.***.***.9" in m["html"] and "203.0.113.9" not in m["html"] for m in new),
          (notes(page), [m["subject"] for m in new]))
    go(page, base, "/admin/logs/access", "열람·다운로드(재발송)")
    t = page.locator("table.log").inner_text()
    check("열람 기록: 접속 이력 재발송·미리보기 + 사유", "접속 이력 재발송" in t and "접속 이력 미리보기" in t and "팀장 확인 요청 #77" in t, t[:600])
    go(page, base, "/admin/logs/mail", "메일 기록(월간)")
    t = page.locator("table.log").inner_text()
    check("메일 기록: 월간 접속 이력·부서장·재발송", "월간 접속 이력" in t and "부서 접속 이력(부서장)" in t and "접속 이력 재발송" in t, t[:400])

    # ---- 부서장 화면 ----------------------------------------------------------------------
    print("\n[부서장 화면]")
    dctx = br.new_context(viewport={"width": 1360, "height": 900})
    dp = dctx.new_page()
    dp.on("console", lambda m: m.type == "error" and CONSOLE.append(("dept", m.text)))
    dp.on("pageerror", lambda e: CONSOLE.append(("dept", str(e))))
    r = dp.goto(base + "/dept")
    check("부서장 화면 → 로그인 화면", r.status == 200 and "부서장 화면 로그인" in dp.content())
    e2e.help_ok(dp, "부서장 로그인")
    dp.screenshot(path=SHOTS + "/51_dept_login.png", full_page=True)
    psec = otp_secret("park.hn")
    dp.fill("input[name=username]", "park.hn")
    dp.fill("input[name=password]", "Wrong!Pass1")
    dp.fill("input[name=otp]", "000000")
    with dp.expect_navigation():
        dp.click("form button[type=submit]")
    check("틀린 비밀번호: 원인·조치", "로그인 실패" in notes(dp) and "조치" in notes(dp), notes(dp))
    ks = otp_secret("kim.cs")
    dp.fill("input[name=username]", "kim.cs")
    dp.fill("input[name=password]", "Init!Pass2026")
    dp.fill("input[name=otp]", code_for(ks, "kim"))
    with dp.expect_navigation():
        dp.click("form button[type=submit]")
    check("부서장이 아닌 계정: 거부 + 이유", "부서장으로 지정된 계정만" in notes(dp), notes(dp))
    dp.fill("input[name=username]", "park.hn")
    dp.fill("input[name=password]", "Init!Pass2026")
    dp.fill("input[name=otp]", code_for(psec, "park"))
    with dp.expect_navigation():
        dp.click("form button[type=submit]")
    check("부서장 로그인 (VPN 비밀번호 + OTP, RADIUS)", "부서 VPN 접속 이력" in dp.content(), notes(dp))
    dp.select_option("select[name=m]", month)
    with dp.expect_navigation():
        dp.click("form.filters button")
    t = dp.locator("table.log").inner_text()
    check("부서장 화면: 아래 부서 사람까지 (hong.gd·kim.cs·park.hn), 다른 본부(lee.yh)는 안 보임", all(u in t for u in ("hong.gd", "kim.cs", "park.hn")) and "lee.yh" not in t, t[:400])
    e2e.help_ok(dp, "부서장 화면")
    with dp.expect_navigation():
        dp.click("a:text-is('hong.gd')")
    t = dp.locator("#detail").inner_text()
    check("사람별 이력: 성공·실패·접속 시간, IP 가림", "로그인 성공" in t and "로그인 실패" in t and "1시간 30분" in t and "203.***.***.9" in t and "203.0.113.9" not in t, t[:500])
    dp.screenshot(path=SHOTS + "/52_dept_view.png", full_page=True)
    r = dp.goto(base + "/dept?u=lee.yh&m=" + month)
    check("맡지 않은 사람은 주소로 넣어도 안 보임", dp.locator("#detail").count() == 0 and "lee.yh" not in dp.locator("main").inner_text())
    with dp.expect_navigation():
        dp.click("form.logout button")
    check("부서장 화면 로그아웃", "로그아웃했습니다" in notes(dp))
    with db() as c:
        acc = c.execute("SELECT * FROM events WHERE kind='access' AND action='부서장 열람' ORDER BY id DESC").fetchone()
        wl = [r["action"] for r in c.execute("SELECT action FROM events WHERE kind='web' AND action LIKE '부서장 화면%'")]
    check("부서장 열람이 기록에 남음 (부서장·대상·가림)", acc and json.loads(acc["detail"])["role"] == "부서장" and acc["actor"] == "park.hn", dict(acc) if acc else None)
    check("부서장 화면 로그인·실패·로그아웃 기록", {"부서장 화면 로그인", "부서장 화면 로그인 실패", "부서장 화면 로그아웃"} <= set(wl), wl)
    go(page, base, "/admin/logs/web?cat=dept", "기록 > 관리 웹(부서장 화면)")
    check("관리 웹 기록: 부서장 화면 분류", "부서장 화면 로그인" in page.content())
    # 같은 계정으로 계속 틀리면 잠시 막음
    for _ in range(5):
        dp.goto(base + "/dept")
        dp.fill("input[name=username]", "nobody.zz")
        dp.fill("input[name=password]", "x")
        dp.fill("input[name=otp]", "123456")
        with dp.expect_navigation():
            dp.click("form button[type=submit]")
    dp.fill("input[name=username]", "nobody.zz")
    dp.fill("input[name=password]", "x")
    with dp.expect_navigation():
        dp.click("form button[type=submit]")
    check("15분에 5번 넘게 틀리면 잠시 막힘", "잠시 막았습니다" in notes(dp), notes(dp))

    # ---- 기록 · 점검 ------------------------------------------------------------------------
    print("\n[기록·점검]")
    go(page, base, "/admin/logs/changes?kind=%EC%A1%B0%EC%A7%81%EB%8F%84", "변경 이력(조직도)")
    t = page.locator("table.log").inner_text()
    check("변경 이력: 조직도 분류 (부서 만들기·옮김·부서장·파일)", all(k in t for k in ("부서 만들기", "부서 옮김", "부서장 지정", "조직도 파일로 바꿈", "서버 계정 설명 맞춤")), t[:800])
    subprocess.run(["usermod", "-c", "Changed By Hand", "kim.cs"], check=True)
    go(page, base, "/admin/settings/check", "점검")
    with page.expect_navigation(timeout=120000):
        page.click("form[action='/admin/settings/check/run'] button")
    t = page.locator("#diag-result").inner_text()
    check("점검: 서버 계정 설명이 웹과 다르면 문제로 표시", "서버 계정 설명" in t and "다른 계정 1개" in t, t[t.find("서버 계정 설명"):][:200])
    ch_ = subprocess.run(["python3", "-I", harness.APP + "/bin/vpn-otp-ctl", "apply"], env=harness.ENV, capture_output=True, text=True)
    check("vpn-otp-ctl apply 가 웹 값으로 되돌림", "계정 설명" in ch_.stdout and gecos("kim.cs") == "김철수,인사총무팀", (ch_.stdout[-300:], ch_.stderr[-300:], gecos("kim.cs")))
    go(page, base, "/admin/org", "조직도(마지막)", shot="53_org_final")
    page.click(".content h1 .help-btn")
    page.wait_for_timeout(400)
    page.screenshot(path=SHOTS + "/54_org_help.png")
    page.keyboard.press("Escape")


def main():
    os.makedirs(SHOTS, exist_ok=True)
    info = harness.start()
    base = info["base"]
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
                page.screenshot(path=SHOTS + "/_crash_org.png", full_page=True)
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
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
