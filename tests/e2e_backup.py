"""백업·로그 압축 시험: 설정 > 백업 화면, systemd 일정 등록, 접속 테스트, 실제 백업·압축 실행, 원격(rsync) 보내기, 파일 목록, 대시보드 경고.
rsync·ssh 는 이 컨테이너에 없어 tests/netstub.py 흉내로 돌린다 (원격 서버 = ROOT/remote/<주소>). 실행: python3 e2e_backup.py
"""
import datetime
import fcntl
import gzip
import hashlib
import json
import os
import pwd
import socket
import sqlite3
import sys
import tarfile
import threading
import time
import traceback

os.environ["VPNOTP_INGEST_WAIT"] = "45"
import harness  # noqa: E402  (VPNOTP_* 환경을 먼저 잡음)
import e2e  # noqa: E402
import e2e_org  # noqa: E402
from e2e import CONSOLE, RESULTS, SHOTS, check, go, notes, submit  # noqa: E402

from playwright.sync_api import sync_playwright  # noqa: E402

from vpnotp import backup, backupsvc  # noqa: E402

R = harness.ROOT
SSH_PORT = 18022
HOSTKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHN0dWJob3N0a2V5Zm9yZXhhbXBsZWJhY2t1cA"
TODAY = datetime.date.today()
D1 = (TODAY - datetime.timedelta(days=1)).isoformat()
D2 = (TODAY - datetime.timedelta(days=2)).isoformat()
D3 = (TODAY - datetime.timedelta(days=3)).isoformat()


def listener():
    """원격 서버 포트 흉내 (접속 테스트의 '포트 연결' 단계가 실제로 TCP 연결을 함)"""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", SSH_PORT))
    s.listen(16)

    def loop():
        while True:
            try:
                c, _ = s.accept()
                c.close()
            except OSError:
                return
    threading.Thread(target=loop, daemon=True).start()


HOOK_PORT = 18090
HOOKS = []


def hook_server():
    """웹훅 받는 쪽: /hook 은 200, /fail 은 500"""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            HOOKS.append({"path": self.path, "headers": dict(self.headers), "body": body})
            code = 500 if self.path.startswith("/fail") else 200
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", HOOK_PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def hooks(event):
    return [h for h in HOOKS if h["headers"].get("X-Vpnotp-Event") == event]


def mails(word):
    return [m for m in harness.MAILS if word in m["subject"]]


def remote_setup():
    b = R + "/remote/127.0.0.1"
    os.makedirs(b + "/fs/srv/backup/vpn-otp", exist_ok=True)
    open(b + "/.hostkey", "w").write(HOSTKEY + "\n")
    lg = R + "/remote/localhost"
    os.makedirs(lg + "/modules/vpnotp/vpn-otp", exist_ok=True)
    open(lg + "/.secrets", "w").write("vpnlog:LogPass!2026\n")


# ---- 1. 함수 단위 -------------------------------------------------------------------------
def unit():
    print("== 함수 단위")
    J = backup.JobError
    good = {"sys_on": True, "sys_time": "01:30", "sys_keep": 14, "log_keep_days": 60,
            "targets": {"backup": {"on": True, "mode": "ssh", "host": "backup.example.com", "port": 22, "user": "vpnbackup", "path": "/srv/backup/vpn-otp"},
                        "logs": {"on": True, "mode": "daemon", "host": "192.0.2.10", "port": 873, "user": "vpnlog", "module": "vpnotp", "path": ""}}}
    check("설정 검사: 바른 값 통과", backup.clean_cfg(good)["targets"]["logs"]["module"] == "vpnotp")
    for label, patch, want in (
            ("시각 25:00", {"sys_time": "25:00"}, "백업 시각"),
            ("보관 0개", {"sys_keep": 0}, "범위"),
            ("주소가 -o 로 시작 (옵션 끼워 넣기)", {"targets": dict(good["targets"], backup=dict(good["targets"]["backup"], host="-oProxyCommand=x"))}, "주소"),
            ("폴더에 ..", {"targets": dict(good["targets"], backup=dict(good["targets"]["backup"], path="/srv/../etc"))}, "보관 폴더"),
            ("폴더에 ; (셸 문자)", {"targets": dict(good["targets"], backup=dict(good["targets"]["backup"], path="/srv;rm -rf /"))}, "보관 폴더"),
            ("켰는데 주소 없음", {"targets": dict(good["targets"], backup=dict(good["targets"]["backup"], host=""))}, "주소"),
            ("데몬인데 모듈 없음", {"targets": dict(good["targets"], logs=dict(good["targets"]["logs"], module=""))}, "rsync 모듈")):
        try:
            backup.clean_cfg(dict(good, **patch))
            check("설정 검사 막음: " + label, False, "통과해 버림")
        except J as exc:
            check("설정 검사 막음: " + label, want in exc.message and exc.cause and exc.fix, (exc.message, exc.cause, exc.fix))
    for err, want in (("ssh: connect to host x port 22: Connection refused", "연결을 거부"),
                      ("vpnbackup@x: Permission denied (publickey).", "SSH 키"),
                      ("Host key verification failed.", "호스트 키"),
                      ("@ERROR: auth failed on module vpnotp", "비밀번호"),
                      ("@ERROR: Unknown module 'x'", "모듈"),
                      ("rsync: write failed on x: No space left on device (28)", "가득"),
                      ('rsync: change_dir "/srv/x" failed: No such file or directory (2)', "보관 폴더가 없"),
                      ("ssh: Could not resolve hostname nope.example.com: Name or service not known", "DNS"),
                      ("weird thing happened", "전송 실패")):
        cause, fix = backup.explain(err, "backup")
        check("오류 풀이: %s" % err[:40], want in cause and fix, (cause, fix))
    lst = backup.parse_list("drwx------          4,096 2026/12/10 01:30:00 .\n-rw-------     12,345,678 2026/12/10 01:30:05 vpn-otp-system-h-20261210-013000.tar.gz\n"
                            "drwx------          4,096 2026/12/10 00:00:01 2026/12\n")
    check("rsync 목록 읽기 (쉼표 크기)", len(lst) == 2 and lst[0]["size"] == 12345678 and lst[1]["dir"], lst)
    # FreeRADIUS 서버 기록에서 그날 줄만 (시각 없는 이어진 줄 포함)
    d1 = datetime.date.fromisoformat(D1)
    d2 = datetime.date.fromisoformat(D2)
    fmt = lambda d, hms: d.strftime("%a %b ") + "%2d" % d.day + " %s %d : " % (hms, d.year)
    with open(R + "/var/log/freeradius/radius.log", "w") as fh:
        fh.write(fmt(d2, "23:59:58") + "Info: old\n" + fmt(d1, "00:00:01") + "Info: Ready to process requests\n\tcontinued line\n" +
                 fmt(d1, "12:00:00") + "Auth: (1) Login OK\n" + fmt(TODAY, "00:00:05") + "Info: today\n")
    got = backup.fr_log_day(D1)
    check("FreeRADIUS 서버 기록: 그날 줄만 (이어진 줄 포함)", got.count("\n") == 3 and "old" not in got and "today" not in got and "continued" in got, got)
    # 잠금: 같은 작업이 돌고 있으면 건너뜀
    os.makedirs(backup.STATE_DIR, exist_ok=True)
    lk = open(os.path.join(backup.STATE_DIR, ".backup.lock"), "w")
    fcntl.flock(lk, fcntl.LOCK_EX)
    r = backup.job("backup")
    check("이미 돌고 있으면 두 번째 실행은 건너뜀", r.get("level") == "skip", r)
    check("돌고 있는 작업 알아봄 (지금 실행 막기)", backup._locked("backup"))
    fcntl.flock(lk, fcntl.LOCK_UN)
    lk.close()
    rc = harness.sh("python3", "-I", harness.APP + "/bin/vpn-otp-helper", "job", "nothing", check=False)
    check("vpn-otp-helper job 잘못된 이름 → 사용법·종료 코드 2", rc.returncode == 2 and "사용법" in rc.stderr, (rc.returncode, rc.stderr))


def alerts_unit():
    """경고 계산 (대시보드): 상태 값을 흉내 내서"""
    print("== 경고 계산")
    meta = {"backup_since": "2026-01-01 00:00:00"}
    orig = backupsvc.store.get_meta
    backupsvc.store.get_meta = lambda k: meta.get(k, "")
    try:
        now = datetime.datetime.combine(TODAY, datetime.time(9, 0))
        s = {"backup_sys_on": True, "backup_sys_time": "01:30", "backup_targets": {"backup": {"on": True}, "logs": {"on": True}}}
        ok_t = {"timers": {"backup": {"enabled": "enabled", "active": "active"}, "logarchive": {"enabled": "enabled", "active": "active"}}}
        fresh = (now - datetime.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S")
        base = {"last": {"backup": {"level": "ok", "end": fresh}, "logarchive": {"level": "ok", "end": fresh}},
                "last_ok": {"backup": fresh, "logarchive": fresh}, "archived_days": [D1], "pending": {}, "disk": {"pct": 40, "free": 10 ** 10}}
        check("경고 없음 (모두 정상)", backupsvc.compute_alerts(now, base, ok_t, s) == [], backupsvc.compute_alerts(now, base, ok_t, s))

        def has(st, tinfo, word, level="bad"):
            al = backupsvc.compute_alerts(now, st, tinfo, s)
            return any(word in a["title"] and a["level"] == level and a["fix"] for a in al), al
        cases = [
            ("실패", dict(base, last=dict(base["last"], backup={"level": "fail", "end": fresh, "message": "백업 서버로 보냄: 연결 거부", "fix": "접속 테스트"})), ok_t, "실패"),
            ("타이머 꺼짐", base, {"timers": dict(ok_t["timers"], logarchive={"enabled": "disabled", "active": "inactive"})}, "등록돼 있지 않"),
            ("도우미 응답 없음", base, {"error": "도우미 연결 실패"}, "확인하지 못했"),
            ("26시간 넘게 성공 없음", dict(base, last_ok=dict(base["last_ok"], backup=(now - datetime.timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"))), ok_t, "시간째 없"),
            ("어제 로그 압축 없음", dict(base, archived_days=[D2]), ok_t, "로그 압축 파일이 없"),
            ("못 보낸 파일", dict(base, pending={"logs": 3}), ok_t, "못 보낸 파일 3개"),
            ("디스크 96%", dict(base, disk={"pct": 96, "free": 10 ** 8, "path": "/var/backups"}), ok_t, "디스크 96%"),
        ]
        for label, st, ti, word in cases:
            ok, al = has(st, ti, word)
            check("경고: " + label, ok, al)
        ok, al = has(dict(base, disk={"pct": 91, "free": 10 ** 9}), ok_t, "디스크 91%", "warn")
        check("경고: 디스크 91% 는 주의", ok, al)
        early = datetime.datetime.combine(TODAY, datetime.time(0, 20))
        check("00:20 에는 어제 압축 없음 경고 안 냄 (아직 도는 중일 수 있음)",
              not any("로그 압축 파일" in a["title"] for a in backupsvc.compute_alerts(early, dict(base, archived_days=[D2]), ok_t, s)))
        meta["backup_since"] = now.strftime("%Y-%m-%d 08:00:00")
        check("설치 당일에는 어제 압축 없음·백업 없음 경고 안 냄",
              backupsvc.compute_alerts(now, dict(base, archived_days=[], last_ok={}, last={}), ok_t, s) == [])
    finally:
        backupsvc.store.get_meta = orig


# ---- 2. 화면 ----------------------------------------------------------------------------
def wait_run(kind, before, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for r in backup.recent_runs(10):
            if r.get("kind") == kind and r.get("id") not in before:
                return r
        time.sleep(1)
    return None


def last_id():
    return {r["id"] for r in backup.recent_runs(50)}


def helper_job(kind):
    """systemd 타이머가 부르는 것과 같은 명령 (도우미 환경 그대로)"""
    import subprocess
    return subprocess.run(["python3", "-I", harness.APP + "/bin/vpn-otp-helper", "job", kind], env=harness.ENV, capture_output=True, text=True)


def fill_target(page, name, **v):
    if "v=settings" not in page.url:
        page.goto(page.url.split("/admin/")[0] + "/admin/settings/backup?v=settings")
    f = "#t-%s form[action='/admin/settings/backup']" % name
    on = page.locator(f + " input[name=on]")
    if v.pop("on", True) != on.is_checked():
        page.locator(f + " label.switch").click()
    page.select_option(f + " select[name=mode]", v.pop("mode", "ssh"))
    for k, val in v.items():
        page.fill(f + " input[name=%s]" % k, str(val))
    submit(page, f)


def flash(page):
    return " / ".join(page.locator(".flash, .note").all_inner_texts())


def target_btn(page, name, action):
    with page.expect_navigation():
        page.locator("#t-%s form[action='/admin/settings/backup/%s'] button" % (name, action)).click()


def web(page):
    seen = set()
    for dp, dns, fns in os.walk(R + "/var/lib/vpn-otp/web"):
        for n in fns:
            st = os.stat(os.path.join(dp, n))
            seen.add(pwd.getpwuid(st.st_uid).pw_name)
    return seen


def scenario(br, page, base, info):
    e2e_org.setup(page, base, info)
    B = "/admin/settings/backup"
    go(page, base, B, "설정 > 백업 (현황)", shot="bk_first")
    check("백업 탭 보임", page.locator(".tabs a:has-text('백업')").count() >= 1)
    check("네 갈래 (현황·파일·일정·보낼 곳·알림)", page.locator(".bk-segs a").all_inner_texts() == ["현황", "파일", "일정·보낼 곳", "알림"],
          page.locator(".bk-segs a").all_inner_texts())
    check("현황: 판정 1개 + 작업 카드 2개 + 디스크", page.locator(".bk-verdict").count() == 1 and page.locator(".bk-jobs .bk-job").count() == 2
          and page.locator(".bk-disk").count() == 1)
    check("처음엔 '알림을 따로 정할까요?' 물음", "백업 알림을 따로 정할까요?" in page.locator(".bk-ask").inner_text() and "관리자" in page.locator(".bk-ask").inner_text())
    check("아직 안 돈 작업은 '아직 안 돎'·첫 실행 시각", "아직 안 돎" in page.locator("#job-backup").inner_text() and "첫 실행" in page.locator("#job-backup").inner_text())
    for v, label in (("files", "파일"), ("settings", "일정·보낼 곳"), ("notify", "알림")):
        go(page, base, B + "?v=" + v, "설정 > 백업 > " + label)

    # ---- 일정 저장 → systemd 에 실제 등록 ----
    page.goto(base + B + "?v=settings")
    page.fill("input[name=sys_time]", "02:15")
    page.fill("input[name=sys_keep]", "7")
    page.fill("input[name=log_keep]", "30")
    submit(page, "form[action='/admin/settings/backup']:has(input[value=schedule])")
    n = notes(page)
    check("일정 저장 → systemd 등록 결과 표시", "백업 일정·보관 저장했습니다" in n and "*-*-* 02:15:00 (enabled)" in n and "*-*-* 00:00:00 (enabled)" in n, n)
    drop = open(R + "/etc/systemd/system/vpn-otp-backup.timer.d/schedule.conf").read()
    check("타이머 drop-in 에 실제 시각", "OnCalendar=*-*-* 02:15:00" in drop and "Persistent=true" in drop, drop)
    check("로그 압축 타이머 00:00", "OnCalendar=*-*-* 00:00:00" in open(R + "/etc/systemd/system/vpn-otp-logarchive.timer.d/schedule.conf").read())
    cfg_path = R + "/etc/vpn-otp/backup.json"
    st = os.stat(cfg_path)
    cfg = json.load(open(cfg_path))
    check("backup.json: root 600, 웹 값과 같음", st.st_uid == 0 and oct(st.st_mode & 0o777) == "0o600" and cfg["sys_time"] == "02:15" and cfg["sys_keep"] == 7 and cfg["log_keep_days"] == 30,
          (st.st_uid, oct(st.st_mode), cfg))
    tbl = page.locator("#schedule ~ table, section:has(#schedule) table").first.inner_text()
    check("표: systemd 에서 다시 읽은 일정·상태", "*-*-* 02:15:00" in tbl and "enabled · active" in tbl and "vpn-otp-logarchive.timer" in tbl, tbl)
    check("타이머 켜기 명령 실제로 보냄", "systemctl enable --now vpn-otp-backup.timer" in open(R + "/stub.log").read())
    # 틀린 값
    page.fill("input[name=sys_keep]", "0")
    page.evaluate("document.querySelectorAll('form').forEach(function(f){f.noValidate=true})")   # 브라우저 검사를 건너뛰고 서버 검사를 본다
    submit(page, "form[action='/admin/settings/backup']:has(input[value=schedule])")
    n = notes(page)
    check("틀린 값 → 무엇·원인·조치", "범위" in n and "1~365" in n, n)
    check("틀린 값은 서버에 안 내려감", json.load(open(cfg_path))["sys_keep"] == 7)
    # 끄기 → 타이머 disable
    page.goto(base + B + "?v=settings")
    page.locator("section:has(#schedule) label.switch").click()
    submit(page, "form[action='/admin/settings/backup']:has(input[value=schedule])")
    stopped = "systemctl disable --now vpn-otp-backup.timer" in open(R + "/stub.log").read()
    page.goto(base + B)
    check("끄면 타이머 disable, 현황 카드에 '꺼짐'", stopped and "꺼짐" in page.locator("#job-backup footer").inner_text(), page.locator("#job-backup footer").inner_text())
    page.goto(base + B + "?v=settings")
    page.locator("section:has(#schedule) label.switch").click()
    submit(page, "form[action='/admin/settings/backup']:has(input[value=schedule])")
    check("다시 켜면 enable", "enabled · active" in page.locator("section:has(#schedule) table").inner_text())

    # ---- 백업 서버 (SSH) ----
    fill_target(page, "backup", host="127.0.0.1", port=SSH_PORT, user="vpnbackup", path="/srv/backup/vpn-otp")
    check("백업 서버 저장", "백업 서버 저장했습니다" in notes(page), notes(page))
    target_btn(page, "backup", "test")
    n = notes(page)
    check("접속 테스트: 호스트 키 아직 안 믿음 → 확인 필요", "호스트 키" in n and "확인 필요" in n and "지문" in n, n)
    t = page.locator("#t-backup table").inner_text()
    check("단계표: 이름 확인·포트 통과", "이름 확인" in t and "포트 연결" in t and "127.0.0.1:%d" % SSH_PORT in t, t)
    target_btn(page, "backup", "hostkey")
    n = notes(page)
    check("이 호스트 키 믿기 → 지문 표시", "믿기로 했습니다" in n and "SHA256:" in n, n)
    check("known_hosts root 600", oct(os.stat(R + "/etc/vpn-otp/backup_ssh/known_hosts_backup").st_mode & 0o777) == "0o600")
    target_btn(page, "backup", "test")
    n = notes(page)
    check("공개키 안 넣음 → 로그인 단계 실패, 원인·조치", "로그인" in n and "SSH 키를 받아 주지 않았" in n and "authorized_keys" in n, n)
    pub = page.locator("pre.bk-key code").inner_text().strip()
    check("이 서버 SSH 공개키 보임 (개인키는 안 보임)", pub.startswith("ssh-ed25519 ") and "PRIVATE" not in page.content(), pub[:40])
    open(R + "/remote/127.0.0.1/.authorized_keys", "w").write(pub + "\n")
    target_btn(page, "backup", "test")
    n = notes(page)
    t = page.locator("#t-backup table").inner_text()
    check("접속 테스트 통과 (6단계)", "접속 테스트 통과" in n and "쓰기·지우기" in t and "용량" in t and "남은 공간" in t, (n, t))
    check("시험 파일은 지워짐", not [f for f in os.listdir(R + "/remote/127.0.0.1/fs/srv/backup/vpn-otp") if f.startswith(".vpn-otp-write-test")])
    page.screenshot(path=SHOTS + "/bk_target.png", full_page=True)

    # ---- 로그 서버 (rsync 데몬) ----
    fill_target(page, "logs", mode="daemon", host="localhost", port=SSH_PORT, user="vpnlog", module="vpnotp", path="vpn-otp", password="WrongPass")
    check("로그 서버 저장 (비밀번호는 기록에 안 남음)", "로그 서버 저장했습니다" in notes(page) and "WrongPass" not in page.content())
    pwf = R + "/etc/vpn-otp/backup_ssh/rsync_password_logs"
    check("rsync 비밀번호 파일 root 600", os.path.exists(pwf) and oct(os.stat(pwf).st_mode & 0o777) == "0o600")
    target_btn(page, "logs", "test")
    n = notes(page)
    check("틀린 rsync 비밀번호 → 원인", "rsync 계정·비밀번호가 맞지 않" in n, n)
    fill_target(page, "logs", mode="daemon", host="localhost", port=SSH_PORT, user="vpnlog", module="vpnotp", path="vpn-otp", password="LogPass!2026")
    target_btn(page, "logs", "test")
    n = notes(page)
    check("데몬 접속 테스트: 쓰기까지 통과, 용량은 확인 필요", "용량" in n and "확인 필요" in n, n)

    # ---- 지금 백업 ----
    page.goto(base + B)
    before = last_id()
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/run']:has(input[value=backup]) button").click()
    check("지금 백업 → 시작 알림", "시작했습니다" in notes(page), notes(page))
    r = wait_run("backup", before)
    check("시스템·설정 백업 끝남 (정상)", r and r["level"] == "ok" and r["actor"] == "admin.kim", r and (r["level"], r.get("message"), r.get("steps")))
    sysd = R + "/var/backups/vpn-otp/system"
    files = sorted(f for f in os.listdir(sysd) if f.endswith(".tar.gz"))
    check("로컬 백업 파일 1개 (root 600) + sha256", len(files) == 1 and oct(os.stat(sysd + "/" + files[0]).st_mode & 0o777) == "0o600" and
          os.path.exists(sysd + "/" + files[0] + ".sha256"), files)
    p = sysd + "/" + files[0]
    check("sha256 맞음", open(p + ".sha256").read().split()[0] == hashlib.sha256(open(p, "rb").read()).hexdigest())
    with tarfile.open(p) as tf:
        names = tf.getnames()
        man = json.load(tf.extractfile("MANIFEST.json"))
        dbm = tf.extractfile(_arc("/var/lib/vpn-otp/web/vpn-otp.db")).read()
        radlog = tf.getmember(_arc("/var/log/vpn-otp-radius"))
    check("시스템 백업: 프로그램·설정·OTP·계정·FreeRADIUS·RESTORE 포함",
          all(any(n.startswith(x) or n == x for n in names) for x in (_arc("/opt/vpn-otp/vpnotp/web.py"), _arc("/etc/vpn-otp/backup.json"), _arc("/var/lib/vpn-otp/otp"),
                                                                        "accounts/passwd.vpnotp", "accounts/shadow.vpnotp", "RESTORE.txt", "MANIFEST.json")), names[:30])
    check("로그 폴더는 빈 폴더만 (안의 로그 파일 없음)", radlog.isdir() and not [n for n in names if n.startswith(_arc("/var/log/vpn-otp-radius") + "/")]
          and not [n for n in names if n.endswith(".log") and "/var/log" in "/" + n], [n for n in names if "log" in n][:10])
    check("MANIFEST: 빈 폴더 목록·DB 검사 ok", _strip("/var/log/vpn-otp-radius") in man["empty_dirs"] and man["db"]["integrity"] == "ok", man.get("empty_dirs"))
    tmpdb = R + "/snap-check.db"
    open(tmpdb, "wb").write(dbm)
    c2 = sqlite3.connect(tmpdb)
    check("DB 사본이 열리고 설정이 들어 있음", c2.execute("SELECT v FROM settings WHERE k='backup_sys_time'").fetchone()[0] == '"02:15"')
    c2.close()
    check("DB 폴더에 root 가 만든 파일 없음 (vpnotpweb 계정으로 읽음)", web(page) <= {"vpnotpweb"}, web(page))
    leaked = e2e.db().execute("SELECT COUNT(*) FROM events WHERE detail LIKE '%LogPass%' OR detail LIKE '%WrongPass%'").fetchone()[0]
    check("비밀번호가 기록(DB)에 없음", leaked == 0)
    rf = R + "/remote/127.0.0.1/fs/srv/backup/vpn-otp/" + files[0]
    check("백업 서버로 보냄 (크기 같음 + sha256 도)", os.path.exists(rf) and os.path.getsize(rf) == os.path.getsize(p) and os.path.exists(rf + ".sha256"))
    page.goto(base + B)
    card = page.locator("#job-backup").inner_text()
    check("현황 카드: 정상 · 확인 목록 (DB 사본 → 로컬 저장·sha256 → 백업 서버로 보냄)", "정상" in card and "DB 사본 뜨기" in card and "로컬에 저장" in card and
          "sha256" in card and "백업 서버로 보냄" in card and "크기 확인 ok" in card and "admin.kim" in card, card)
    check("현황 판정: 백업 정상", "백업 정상" in page.locator(".bk-verdict").inner_text(), page.locator(".bk-verdict").inner_text())
    runs = page.locator(".bk-recent").inner_text()
    check("최근 실행에 보임 (관리자 이름)", "시스템·설정 백업" in runs and "admin.kim" in runs, runs[:300])
    page.locator(".bk-run summary").first.click()
    check("최근 실행 펼치면 단계표", page.locator(".bk-run[open] table").count() == 1)
    page.screenshot(path=SHOTS + "/bk_status_ok.png", full_page=True)
    # 원격 목록 비교
    go(page, base, B + "?v=files&files=system&remote=1", "파일 목록 (원격 비교)")
    t = page.locator("section:has(#files) table").first.inner_text()
    check("원격 실제 목록과 비교: 있음 · 크기 같음", "있음 · 크기 같음" in t and files[0] in t and "실제로 읽은 목록" in notes(page), t)
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/verify'] button").first.click()
    check("검사 → sha256 일치", "검사 통과" in notes(page) and "일치" in notes(page), notes(page))

    # ---- 로그 압축 ----
    ymd = lambda d: d.replace("-", "")
    rad = R + "/var/log/vpn-otp-radius/"
    lines = {}
    for d in (D1, D2):
        lines[d] = "".join("%s %02d:00:00\taccept\t%s\tbacktest-%s\tbk.user%d\t\n" % (d, h, harness.NAS_IP, d, h) for h in range(3))
        open(rad + "auth-%s.log" % ymd(d), "w").write(lines[d])
        open(rad + "acct-%s.log" % ymd(d), "w").write("")
    legacy = "%s 09:00:00\taccept\t%s\tbacktest-legacy\tbk.old\t\n" % (D3, harness.NAS_IP)
    open(rad + "auth.log", "a").write(legacy)
    old = time.mktime(datetime.date.fromisoformat(D3).timetuple()) + 3600
    os.utime(rad + "auth.log", (old, old))
    os.makedirs(R + "/journal", exist_ok=True)
    open(R + "/journal/vpn-otp-web.log", "w").write("%sT10:00:00+09:00 host vpn-otp-web[1]: 관리 웹 시험 줄\n" % D1)
    for _ in range(40):
        e2e.ingest(page)
        time.sleep(1)
        cnt = e2e.db().execute("SELECT COUNT(*) FROM events WHERE kind='auth' AND detail LIKE '%backtest-%'").fetchone()[0]
        if cnt >= 7:
            break
    check("관리 웹이 날짜별 파일·옛 파일 모두 읽음 (7줄)", cnt == 7, cnt)
    ev_before = e2e.db().execute("SELECT COUNT(*) FROM events").fetchone()[0]
    page.goto(base + B)
    before = last_id()
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/run']:has(input[value=logarchive]) button").click()
    check("지금 압축 → 현황의 로그 압축 카드로", "#job-logarchive" in page.url and "시작했습니다" in notes(page), page.url)
    r = wait_run("logarchive", before, 180)
    check("로그 압축 끝남", r and r["level"] in ("ok", "warn"), r and (r["level"], r.get("message"), r.get("steps")))
    page.goto(base + B)
    card = page.locator("#job-logarchive").inner_text()
    check("로그 압축 카드: 날짜별 압축 3일 · 원본 정리 · 로그 서버로 보냄", "날짜별 압축 3일" in card and "압축한 원본 정리" in card and "로그 서버로 보냄" in card
          and "sha256" in card, card)
    ld = R + "/var/backups/vpn-otp/logs"
    arch = {d: backup.archive_path(backup.load_cfg(), d) for d in (D1, D2, D3)}
    check("어제·그제·옛 파일의 날까지 날짜별 tar.gz", all(os.path.exists(p) for p in arch.values()), [os.path.exists(p) for p in arch.values()])
    check("YYYY/MM 폴더에", arch[D1].startswith("%s/%s/%s/" % (ld, D1[:4], D1[5:7])))
    with tarfile.open(arch[D1]) as tf:
        names = tf.getnames()
        a1 = tf.extractfile("radius/auth-%s.log" % D1).read().decode()
        man = json.load(tf.extractfile("MANIFEST.json"))
        evs = tf.extractfile("web-history/events-%s.jsonl" % D1).read().decode()
        jr = tf.extractfile("journal/vpn-otp-web-%s.log" % D1).read().decode()
        frl = tf.extractfile("freeradius/radius-%s.log" % D1).read().decode()
    check("압축 안: VPN 인증 원본 그대로", a1 == lines[D1], a1[:200])
    check("압축 안: FreeRADIUS 서버 기록·journal·관리 웹 이력 사본·실행 기록", "Login OK" in frl and "시험 줄" in jr and
          any(n.startswith("jobs/") for n in names) and isinstance(man["counts"], dict), names)
    check("관리 웹 이력 사본은 그날 것만", all(json.loads(l)["ts"].startswith(D1) for l in evs.splitlines()), evs[:200])
    with tarfile.open(arch[D3]) as tf:
        a3 = tf.extractfile("radius/auth-%s.log" % D3).read().decode()
    check("옛 이름 auth.log 에서 그날 줄만 나눠 넣음", a3 == legacy, a3)
    left = sorted(os.listdir(rad))
    today_f = "auth-%s.log" % TODAY.strftime("%Y%m%d")
    check("압축하고 다 읽힌 지난 원본은 지움, 오늘 파일은 남김", today_f in left and not [f for f in left if f.startswith(("auth-", "acct-")) and f != today_f and
          "acct-%s.log" % TODAY.strftime("%Y%m%d") != f] and "auth.log" not in left, left)
    check("관리 웹 이력(DB)은 그대로 (압축 안 함)", e2e.db().execute("SELECT COUNT(*) FROM events").fetchone()[0] >= ev_before)
    check("압축 파일 root 600", oct(os.stat(arch[D1]).st_mode & 0o777) == "0o600")
    rl = R + "/remote/localhost/modules/vpnotp/vpn-otp/%s/%s/%s" % (D1[:4], D1[5:7], os.path.basename(arch[D1]))
    check("로그 서버(rsync 데몬)로 YYYY/MM 째 보냄", os.path.exists(rl) and os.path.getsize(rl) == os.path.getsize(arch[D1]), rl)
    st = backupsvc.state()
    check("상태: 어제 압축됨, 못 보낸 것 0", D1 in st.get("archived_days", []) and st.get("pending", {}).get("logs") == 0, st.get("pending"))
    go(page, base, B + "?v=files&files=logs&remote=1", "파일 목록 (로그, 원격 비교)", shot="bk_files_logs")
    t = page.locator("section:has(#files) table").first.inner_text()
    check("로그 파일 목록: 로컬·원격 3개 다 있음", t.count("있음 · 크기 같음") == 3, t)
    # 두 번 돌려도 같은 날 다시 압축하지 않음
    before = last_id()
    cp = helper_job("logarchive")
    r = wait_run("logarchive", before, 60)
    check("다시 돌리면 '새로 압축할 날 없음' (타이머와 같은 명령, 종료 코드 0)", cp.returncode == 0 and r and r["level"] == "ok" and
          any("새로 압축할 날 없음" in s.get("detail", "") for s in r["steps"]), (cp.returncode, cp.stdout[-300:], r and r["steps"]))

    page.goto(base + B)
    card = page.locator("#job-logarchive").inner_text()
    check("로그 압축 카드: 새로 할 일 없음 + 어제 압축 파일 있음 + 로그 서버에 모두 있음", "새로 압축할 날 없음" in card and "어제(%s) 압축 파일 있음" % D1[5:] in card
          and "로그 서버에 모두 있음" in card, card)

    # ---- 알림 설정 ----
    notify(page, base, B)

    # ---- 실패 → 대시보드 경고·알림 → 고치면 사라짐 ----
    open(R + "/remote/127.0.0.1/.fail", "w").write("255\nssh: connect to host 127.0.0.1 port 18022: Connection refused\n")
    page.goto(base + B)
    before = last_id()
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/run']:has(input[value=backup]) button").click()
    r = wait_run("backup", before)
    check("원격 실패해도 로컬 백업은 만듦 → 실행 결과 실패", r and r["level"] == "fail" and any(s["step"] == "로컬 저장" and s["state"] == "good" for s in r["steps"]),
          r and r["steps"])
    shown = ""
    for _ in range(80):
        page.goto(base + "/admin/accounts")
        if page.locator(".bk-alert").count():
            shown = page.locator(".bk-alert").inner_text()
            break
        time.sleep(1)
    check("대시보드(첫 화면) 맨 위 백업 경고: 무엇·원인·조치", "시스템·설정 백업 실패" in shown and "연결을 거부" in shown and "조치" in shown, shown)
    page.screenshot(path=SHOTS + "/bk_banner.png", full_page=False)
    for _ in range(30):
        if mails("백업 문제") and hooks("backup.problem"):
            break
        time.sleep(1)
    pm = mails("백업 문제")
    check("실패 알림 메일: 지정한 사람에게, 무엇·원인·조치", len(pm) == 1 and pm[0]["to"] == ["backup-team@example.com"] and "시스템·설정 백업 실패" in pm[0]["subject"]
          and "연결을 거부" in pm[0]["body"] and "조치:" in pm[0]["body"] and "/admin/settings/backup" in pm[0]["body"], [(m["to"], m["subject"]) for m in pm])
    ph = hooks("backup.problem")
    hb = json.loads(ph[0]["body"]) if ph else {}
    check("실패 알림 웹훅: JSON (new·open·url)", len(ph) == 1 and hb["new"][0]["title"].startswith("시스템·설정 백업 실패") and "연결을 거부" in hb["new"][0]["cause"]
          and hb["url"].endswith("/admin/settings/backup"), hb)
    page.goto(base + B)
    card = page.locator("#job-backup").inner_text()
    check("현황 카드: 실패 단계 ✗ 와 바로 아래 원인·조치", "실패" in card and "백업 서버로 보냄" in card and "원인" in card and "연결을 거부" in card and "조치" in card, card)
    check("현황 판정: 백업 문제 N건 + 현황 숫자", "백업 문제" in page.locator(".bk-verdict").inner_text() and page.locator(".bk-segs .bk-badge").count() == 1)
    page.screenshot(path=SHOTS + "/bk_status_fail.png", full_page=True)
    go(page, base, "/admin/logs/changes?kind=%EB%B0%B1%EC%97%85", "기록 > 변경 이력 (백업)")
    t = page.locator("table").first.inner_text()
    check("변경 이력(구분: 백업)에 실행 결과·설정 변경", "실패" in t and "로그 압축" in t and "백업 설정 변경" in t, t[:400])
    os.remove(R + "/remote/127.0.0.1/.fail")
    page.goto(base + B)
    before = last_id()
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/run']:has(input[value=backup]) button").click()
    r = wait_run("backup", before)
    check("고친 뒤: 못 보냈던 것까지 보냄", r and r["level"] == "ok" and any("전에 못 보낸 것 1개" in s.get("detail", "") for s in r["steps"]), r and r["steps"])
    gone = False
    for _ in range(80):
        page.goto(base + "/admin/accounts")
        if not page.locator(".bk-alert").count():
            gone = True
            break
        time.sleep(1)
    check("경고 사라짐", gone)
    for _ in range(30):
        if mails("정상으로 돌아옴") and hooks("backup.recovered"):
            break
        time.sleep(1)
    check("정상으로 돌아옴 알림 (메일·웹훅 한 번씩)", len(mails("정상으로 돌아옴")) == 1 and len(hooks("backup.recovered")) == 1)
    check("같은 문제는 한 번만 보냄", len(mails("백업 문제")) == 1 and len(hooks("backup.problem")) == 1)
    # 설정 > 점검에도 백업 항목
    page.goto(base + "/admin/settings/check")
    submit(page, "form[action='/admin/settings/check/run']")
    check("전체 점검에 '백업·로그 압축' 항목", "백업·로그 압축" in page.content())
    go(page, base, B, "설정 > 백업 (마지막)", shot="bk_last")


def notify(page, base, B):
    print("== 알림")
    page.goto(base + B)
    with page.expect_navigation():
        page.locator(".bk-ask form button").click()
    check("'이대로 둠' → 물음 사라짐", page.locator(".bk-ask").count() == 0 and "그대로 둡니다" in notes(page))
    go(page, base, B + "?v=notify", "백업 알림")
    t = page.locator("form[action='/admin/settings/backup/notify']").inner_text()
    check("기본: 메일 켜짐, 관리자 권한 전원 1명 (가림)", page.locator("input[name=notify_on]").is_checked() and "1명" in t and "admin.kim@example.com" not in t, t[:300])
    form = "form[action='/admin/settings/backup/notify']"

    def save(**kv):
        page.evaluate("document.querySelectorAll('form').forEach(function(f){f.noValidate=true})")
        for k, v in kv.items():
            if k == "to":
                page.check("%s input[name=to][value=%s]" % (form, v))
            elif k in ("notify_on", "hook_on", "notify_warn", "notify_recover"):
                (page.check if v else page.uncheck)("%s input[name=%s]" % (form, k), force=True)
            elif k == "hook_format":
                page.select_option("%s select[name=hook_format]" % form, v)
            else:
                page.fill("%s [name=%s]" % (form, k), v)
        with page.expect_navigation():
            page.locator("button[form=bk-nform]").click()
        return notes(page)
    n = save(to="custom", emails="bad@")
    check("틀린 메일 → 무엇·원인·조치", "메일 주소가 맞지 않습니다" in n, n)
    n = save(to="custom", emails="ops@other.test")
    check("허용 도메인 아님 → 막음", "허용 도메인" in n, n)
    n = save(to="custom", emails="")
    check("따로 정하기인데 비었음 → 막음", "받는 사람이 없습니다" in n, n)
    n = save(hook_on=True, hook_url="")
    check("웹훅 켰는데 주소 없음 → 막음", "웹훅 주소가 없습니다" in n, n)
    n = save(hook_on=True, hook_url="ftp://hooks.example.com/x")
    check("웹훅 주소 형식 검사", "웹훅 주소가 맞지 않습니다" in n, n)
    tok = "TOKEN-%d" % os.getpid()
    n = save(to="custom", emails="backup-team@example.com", hook_on=True, hook_url="http://127.0.0.1:%d/hook/%s" % (HOOK_PORT, tok), hook_secret="sig-secret-1",
             hook_format="json", notify_recover=True)
    check("알림 저장 → 보내는 곳 요약", "알림 저장했습니다" in n and "메일 지정한 1명" in n and "웹훅 http://127.0.0.1/…" in n, n)
    uf = R + "/etc/vpn-otp/backup_webhook_url"
    st = os.stat(uf)
    check("웹훅 주소는 서버 파일(vpnotpweb 600)에만", oct(st.st_mode & 0o777) == "0o600" and pwd.getpwuid(st.st_uid).pw_name == "vpnotpweb" and tok in open(uf).read())
    check("화면·기록에 웹훅 토큰·서명 비밀값 안 남음", tok not in page.content() and "sig-secret-1" not in page.content() and
          e2e.db().execute("SELECT COUNT(*) FROM events WHERE detail LIKE ? OR detail LIKE '%sig-secret-1%'", ("%" + tok + "%",)).fetchone()[0] == 0)
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/notify/test']:has(input[value=mail]) button").click()
    n = notes(page)
    tm = mails("백업 알림 시험")
    check("시험 메일 → 지정한 사람에게 감", "시험 메일 보냈습니다" in n and len(tm) == 1 and tm[0]["to"] == ["backup-team@example.com"] and tm[0]["html"], (n, [m["to"] for m in tm]))
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/notify/test']:has(input[value=hook]) button").click()
    n = notes(page)
    th = hooks("backup.test")
    ok_sig = False
    if th:
        import hmac
        body = th[0]["body"]
        ok_sig = th[0]["headers"].get("X-Vpnotp-Signature") == "sha256=" + hmac.new(b"sig-secret-1", body, hashlib.sha256).hexdigest()
    check("시험 웹훅 → JSON, 서명 머리글 맞음", "시험 웹훅 보냈습니다" in n and len(th) == 1 and ok_sig and json.loads(th[0]["body"])["event"] == "backup.test", (n, th[:1]))
    # 메신저 호환 형식
    save(hook_format="text")
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/notify/test']:has(input[value=hook]) button").click()
    tb = json.loads(hooks("backup.test")[-1]["body"])
    check("메신저 호환 형식: {\"text\": …} 하나", list(tb) == ["text"] and "시험" in tb["text"] and "원인" in tb["text"], tb)
    save(hook_format="json")
    # 받는 쪽 오류 → 원인·조치
    save(hook_url="http://127.0.0.1:%d/fail" % HOOK_PORT)
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/notify/test']:has(input[value=hook]) button").click()
    n = notes(page)
    check("받는 쪽 HTTP 500 → 무엇·원인·조치", "시험 웹훅 보내기 실패" in n and "HTTP 500" in n and "조치" in n, n)
    hist = page.locator("section:has(h2:has-text('백업 알림')) table").last.inner_text()
    check("최근 보낸 알림 표 (메일·웹훅, 결과·원인)", "메일" in hist and "웹훅" in hist and "못 보냄" in hist and "HTTP 500" in hist, hist[:400])
    save(hook_url="http://127.0.0.1:%d/hook/%s" % (HOOK_PORT, tok))
    with page.expect_navigation():
        page.locator("form[action='/admin/settings/backup/notify/test']:has(input[value=hook]) button").click()
    check("주소 고치면 다시 보냄", "시험 웹훅 보냈습니다" in notes(page))
    page.screenshot(path=SHOTS + "/bk_notify.png", full_page=True)


def _arc(p):
    return p.lstrip("/")


def _strip(p):
    return p


def main():
    os.makedirs(SHOTS, exist_ok=True)
    listener()
    hook_server()
    info = harness.start()
    remote_setup()
    base = info["base"]
    unit()
    alerts_unit()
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
                page.screenshot(path=SHOTS + "/_crash_bk.png", full_page=True)
            except Exception:
                pass
        br.close()
    harness.stop()
    errs = [l for l in open(harness.ROOT + "/web.log").read().splitlines() if "Traceback" in l or "Error" in l]
    check("관리 웹 서버 오류 기록 없음", not errs, errs[:5])
    herrs = [l for l in open(harness.ROOT + "/helper.log").read().splitlines() if "Traceback" in l]
    check("도우미 오류 기록 없음", not herrs, herrs[:5])
    check("브라우저 콘솔 오류 없음", not CONSOLE, CONSOLE[:5])
    n_ok = sum(1 for r in RESULTS if r[0])
    print("\n결과: %d / %d 통과" % (n_ok, len(RESULTS)))
    for ok, name, d in RESULTS:
        if not ok:
            print("  실패:", name, "|", str(d)[:500])
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
