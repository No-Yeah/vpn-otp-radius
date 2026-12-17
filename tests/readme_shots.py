"""README 화면 사진 만들기: 시험 서버에 가상 데이터(example.com, 가상 이름)를 채우고 주요 화면을 찍어 docs/images 에 둔다.
실행: sudo python3 readme_shots.py   (rsync·ssh 는 tests/netstub.py 흉내)
"""
import os
import sys
import time

import e2e_backup as eb  # noqa: F401  (환경 변수·원격 흉내 준비)
import e2e
import e2e_org
import harness
from e2e import code_for, ingest, otp_secret, submit

from playwright.sync_api import sync_playwright
from PIL import Image

OUT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "docs", "images"))
VIEW = {"width": 1280, "height": 800}
PW = "Init!Pass2026"
DEPTS = [("경영지원본부", None), ("인사팀", "경영지원본부"), ("재무팀", "경영지원본부"), ("영업본부", None), ("영업1팀", "영업본부"),
         ("영업2팀", "영업본부"), ("개발본부", None), ("플랫폼팀", "개발본부"), ("보안팀", "개발본부")]
USERS = [("hong.gd", "홍길동", "　인사팀"), ("kim.cs", "김철수", "　재무팀"), ("park.hn", "박하나", "경영지원본부"), ("lee.yh", "이영희", "　영업1팀"),
         ("choi.mj", "최민준", "　영업2팀"), ("oh.nr", "오나래", "영업본부"), ("han.gr", "한가람", "　플랫폼팀"), ("seo.hn", "서하늘", "　보안팀"),
         ("lim.sb", "임새봄", "개발본부"), ("kang.bd", "강바다", None)]
HEADS = {"경영지원본부": "park.hn", "영업본부": "oh.nr", "개발본부": "lim.sb"}


def save(page, name, full=False, clip=None):
    """2배율로 찍고 256색으로 줄여 저장 (README 무게를 줄임)"""
    p = os.path.join(OUT, name + ".png")
    page.screenshot(path=p, full_page=full, clip=clip)
    im = Image.open(p).convert("RGB")
    im.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(p, optimize=False)
    print("  찍음", name, "%d KB" % (os.path.getsize(p) // 1024), flush=True)


def tidy(page):
    """찍기 전에 알림(flash)을 치운다"""
    page.evaluate("document.querySelectorAll('.flash, .flashes').forEach(function(n){n.remove()})")


def data(page, base, dev):
    for name, parent in DEPTS:
        e2e_org.new_dept(page, base, name, parent)
    for u, n, d in USERS:
        e2e_org.new_account(page, base, u, n, d)
    page.goto(base + "/admin/org")
    for dept, head in HEADS.items():
        with page.expect_navigation():
            page.click(".org-row a:text-is('%s')" % dept)
        page.select_option(".org-form select[name=head]", head)
        submit(page, ".org-form:has(select[name=head])")
    # VPN 접속: 접속 중 4명, 끝난 접속 2명, 실패, 등록 안 된 계정 시도
    calls = ["203.0.113.%d" % i for i in (11, 24, 37, 52, 68, 81, 95)]
    for i, (u, _, _) in enumerate(USERS[:7]):
        harness.nas_send("auth", u, PW + code_for(otp_secret(u), u), secret=dev, calling=calls[i])
        harness.nas_send("acct", u, secret=dev, status=1, sess="S-%d" % i, framed="10.8.0.%d" % (10 + i), calling=calls[i])
    for i in (4, 5):
        harness.nas_send("acct", USERS[i][0], secret=dev, status=2, sess="S-%d" % i, framed="10.8.0.%d" % (10 + i), calling=calls[i], stime=3 * 3600 + 600 * i, cause=1)
    harness.nas_send("auth", "lee.yh", PW + "000000", secret=dev, calling=calls[3])
    for i in range(4):
        harness.nas_send("auth", "admin", "guess%d" % i + "123456", secret=dev, calling="198.51.100.7")
    for i in range(2):
        harness.nas_send("auth", "test01", "x%d" % i + "123456", secret=dev, calling="198.51.100.23")
    page.goto(base + "/admin/accounts")
    ingest(page)
    time.sleep(1)
    ingest(page)


def backup(page, base):
    B = "/admin/settings/backup"
    eb.fill_target(page, "backup", host="127.0.0.1", port=eb.SSH_PORT, user="vpnbackup", path="/srv/backup/vpn-otp")
    eb.target_btn(page, "backup", "hostkey")
    pub = page.locator("pre.bk-key code").inner_text().strip()
    open(harness.ROOT + "/remote/127.0.0.1/.authorized_keys", "w").write(pub + "\n")
    eb.fill_target(page, "logs", mode="daemon", host="localhost", port=eb.SSH_PORT, user="vpnlog", module="vpnotp", path="vpn-otp", password="LogPass!2026")
    page.goto(base + B)
    with page.expect_navigation():
        page.locator(".bk-ask form button").click()
    for kind in ("backup", "logarchive"):
        before = eb.last_id()
        page.goto(base + B)
        with page.expect_navigation():
            page.locator("form[action='/admin/settings/backup/run']:has(input[value=%s]) button" % kind).click()
        r = eb.wait_run(kind, before, 180)
        print("  %s: %s" % (kind, r and r["level"]), flush=True)


def main():
    os.makedirs(OUT, exist_ok=True)
    eb.listener()
    info = harness.start()
    eb.remote_setup()
    base = info["base"]
    with sync_playwright() as pw_:
        br = pw_.chromium.launch()
        ctx = br.new_context(viewport=VIEW, device_scale_factor=2)
        page = ctx.new_page()
        dev = e2e_org.setup(page, base, info)
        print("== 가상 데이터", flush=True)
        data(page, base, dev)
        print("== 백업 실행", flush=True)
        backup(page, base)
        print("== 찍기", flush=True)

        page.goto(base + "/admin/accounts")
        tidy(page)
        save(page, "accounts")

        page.goto(base + "/admin/org")
        with page.expect_navigation():
            page.click(".org-row a:text-is('경영지원본부')")
        tidy(page)
        save(page, "org")

        page.goto(base + "/admin/logs/sessions")
        tidy(page)
        save(page, "logs")

        page.goto(base + "/admin/settings/backup")
        tidy(page)
        save(page, "backup", full=True)

        page.goto(base + "/admin/settings/report")
        page.check("#pick-resend input[name=subject][value='hong.gd']")
        page.select_option("select[name=month]", time.strftime("%Y-%m"))
        with page.expect_navigation():
            page.click("button[formaction='/admin/settings/report/preview']")
        tidy(page)
        save(page, "report")

        page.goto(base + "/admin/accounts")
        page.click(".content h1 .help-btn")
        page.wait_for_timeout(500)
        save(page, "help")
        page.keyboard.press("Escape")
        # 도움말 카드 하나 크게: 웹 설정 하나가 서버의 어느 파일을 바꾸는지 (vi 모양)
        page.goto(base + "/admin/settings/general")
        page.click(".content h1 .help-btn")
        page.wait_for_timeout(500)
        card = page.locator(".help-card li", has_text="chage -M").first
        card.scroll_into_view_if_needed()
        p = os.path.join(OUT, "help-server.png")
        card.screenshot(path=p)
        Image.open(p).convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(p)
        print("  찍음 help-server %d KB" % (os.path.getsize(p) // 1024), flush=True)
        page.keyboard.press("Escape")

        # 오류 화면 예: RADIUS 장비 설정이 틀리면 무엇·원인·조치
        page.goto(base + "/admin/radius")
        page.fill("#radius-json", '{"clients": [{"name": "vpn-gw-02", "ipaddr": "192.0.2.300", "secret": "short"}]}')
        with page.expect_navigation():
            page.click("button[name=mode][value=save]")
        save(page, "error")

        # 부서장 화면
        dctx = br.new_context(viewport=VIEW, device_scale_factor=2)
        dp = dctx.new_page()
        dp.goto(base + "/dept")
        dp.fill("input[name=username]", "park.hn")
        dp.fill("input[name=password]", PW)
        dp.fill("input[name=otp]", code_for(otp_secret("park.hn"), "park.hn"))
        with dp.expect_navigation():
            dp.click("form button[type=submit]")
        if dp.locator("select[name=m]").count():
            dp.select_option("select[name=m]", time.strftime("%Y-%m"))
            with dp.expect_navigation():
                dp.click("form.filters button")
            with dp.expect_navigation():
                dp.click("a:text-is('hong.gd')")
        tidy(dp)
        dp.evaluate("window.scrollTo(0, 0)")
        save(dp, "dept", full=True)

        # 사용자 화면 (휴대폰): 메일 링크로 비밀번호 바꾸기
        m = e2e.mails_to("kang.bd@example.com")[-1]
        link = e2e.link_in(m, "password")
        mctx = br.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
        mp = mctx.new_page()
        mp.goto(link)
        save(mp, "password-mobile")
        br.close()
    harness.stop()
    print("끝:", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
