"""'!' 도움말의 '서버에서 바뀌는 곳'. 항목마다 서버의 어느 파일·어느 줄이 바뀌는지 vi 편집기 모양으로 보여 준다.

한 항목 = [{"path": 파일, "lines": [줄...], "note": 설명, "kind": "file" | "db" | "cmd"}]
줄 안의 [[...]] 는 이 동작이 바꾸는 부분(노란색). {max_days} 같은 값은 화면을 그릴 때 지금 설정으로 채운다.
"""
from . import config

SHADOW = "/etc/shadow"
PASSWD = "/etc/passwd"
GROUP = "/etc/group"
OTP = "/var/lib/vpn-otp/otp/<계정>"
DB = "/var/lib/vpn-otp/web/vpn-otp.db"


def f(path, lines, note, kind="file"):
    return {"path": path, "lines": lines, "note": note, "kind": kind}


def cmd(lines, note):
    return f("root 로 실행하는 명령 (vpn-otp-helper)", lines, note, "cmd")


def db(*keys, table="settings", note="관리 웹 설정 DB. 서버 OS 설정 파일은 바꾸지 않습니다"):
    return f(DB, ["%s │ [[%s = {s:%s}]]" % (table, k, k) for k in keys], note, "db")


OTP_FILE = ["[[JBSWY3DPEHPK3PXP… (OTP 시크릿)]]", '" RATE_LIMIT 3 30', '" WINDOW_SIZE 3', '" DISALLOW_REUSE', '" TOTP_AUTH']
SHADOW_NEW = "[[<계정>:$y$j9T$…해시…:<오늘>:0:{max_days}:{warn_days}:::]]"

CREATE = [
    f(PASSWD, ["root:x:0:0:root:/root:/bin/bash", "…", "[[<계정>:x:1001:<vpnotp GID>:<이름>,<부서>:/nonexistent:/usr/sbin/nologin]]"],
      "새 줄. 기본 그룹 vpnotp, 홈 폴더 없음, 쉘 로그인 불가. 5번째 칸은 '이름,부서' (부서가 없으면 이름만) (useradd -c)"),
    f(SHADOW, ["…", SHADOW_NEW],
      "비밀번호 해시 · 마지막 변경일 · 최대 {max_days}일 · {warn_days}일 전 경고 (chpasswd, chage -M {max_days} -W {warn_days})"),
    f(OTP, OTP_FILE, "새 파일. freerad 소유 600 (pam_google_authenticator 가 읽음)"),
]
PW = [
    f(SHADOW, ["…", "<계정>:[[$y$j9T$…새 해시…]]:[[<오늘>]]:0:{max_days}:{warn_days}:::"],
      "2번째 칸 해시와 3번째 칸 마지막 변경일(UTC 날짜 수)이 바뀝니다. 여기서부터 다시 {max_days}일을 셉니다 (chpasswd)"),
    f(GROUP, ["…", "vpnotp-expired:x:<GID>:[[<계정> 빠짐]]"], "기간 지남으로 막혀 있었으면 이 그룹에서 빠져 바로 접속됩니다 (gpasswd -d)"),
]
REISSUE = [f(OTP, OTP_FILE[:1] + ['" RATE_LIMIT 3 30', '" …'], "1번째 줄 OTP 시크릿을 새로 씁니다. 예전 휴대폰 앱의 숫자는 바로 못 씀")]
NOOTP = [f(GROUP, ["…", "vpnotp-nootp:x:<GID>:[[<계정>]]"], "OTP 임시 중지: 넣으면 PAM 이 OTP 줄을 건너뜀, 다시 사용: 뺌 (gpasswd -a / -d)")]
HOLD = [f(GROUP, ["…", "vpnotp-hold:x:<GID>:[[<계정>]]"], "로그인 임시 중지: 넣으면 PAM 이 거부, 다시 허용: 뺌 (gpasswd -a / -d)")]
DELETE = [
    f(PASSWD, ["…", "[[<계정>:x:1001:… 줄 지움]]"], "userdel"),
    f(SHADOW, ["…", "[[<계정>:… 줄 지움]]"], "userdel"),
    f(GROUP, ["vpnotp-nootp:x:<GID>:[[<계정> 빠짐]]", "vpnotp-hold:x:<GID>:[[<계정> 빠짐]]", "vpnotp-expired:x:<GID>:[[<계정> 빠짐]]"], "그룹 줄에서도 빠짐"),
    f(OTP, ["[[파일 지움]]"], "OTP 시크릿 파일 삭제"),
]
PWAGE = [
    f(SHADOW, ["…", "<계정1>:$y$…:20432:0:[[{max_days}]]:[[{warn_days}]]:::", "<계정2>:$y$…:20447:0:[[{max_days}]]:[[{warn_days}]]:::"],
      "모든 VPN 계정의 5번째 칸(최대 사용 일수)·6번째 칸(경고 일수). 1개월 = 30일. 0개월이면 99999(기한 없음). 매일 03:00 에도 다시 맞춤"),
    cmd(["# chage -M {max_days} -W {warn_days} <계정>   (VPN 계정마다, 값이 다를 때만)"], "서버 반영이 실패하면 관리 웹 값도 저장하지 않습니다"),
    f(GROUP, ["…", "vpnotp-expired:x:<GID>:[[<기한 지난 계정>]]"], "기한 지난 계정을 넣어 PAM 에서 바로 거부 (서버 기한과 같은 시각)"),
    db("pw_max_months", "pw_notice_days", note="관리 웹 쪽 원본 값"),
]
IDLE_BLOCK = [f(GROUP, ["…", "vpnotp-hold:x:<GID>:[[<오래 안 쓴 계정>]]"], "'로그인 막기'일 때만. 알림만이면 서버 파일은 바꾸지 않습니다"),
              db("idle_vpn", "idle_vpn_action")]
RADIUS = [
    f(config.RAD_JSON.replace(config.ROOT, ""), ['{ "clients": [', '  { "name": "[[<장비 이름>]]", "ipaddr": "[[<장비 IP>]]", "secret": "[[<비밀키>]]", … }', "] }"],
      "관리 웹이 쓰는 원본 (vpnotpweb 600)"),
    f("{fr}/clients.conf", ["client localhost { … }   ← 원래 있던 내용은 그대로", "# >>> vpn-otp managed >>>",
                             "client vpn_otp_web { ipaddr = 127.0.0.2 … }",
                             "[[client vpn_gw_<장비 이름> {]]", "[[\tipaddr = <장비 IP>]]", '[[\tsecret = "<비밀키>"]]',
                             "[[\trequire_message_authenticator = yes]]", "[[}]]", "# <<< vpn-otp managed <<<"],
      "표시 줄 사이만 새로 씁니다. 사용 중지한 장비는 빠짐"),
    cmd(["# freeradius -XC                     (설정 검사, 실패하면 되돌림)", "# systemctl restart freeradius",
         "# ufw allow proto udp from <장비 IP> to any port 1812:1813 comment vpn-otp-radius   (ufw 가 켜져 있을 때)"],
        "ufw 규칙은 /etc/ufw/user.rules 에 저장됩니다"),
]
ACCESS = [
    db("admin_cidrs", "company_cidrs"),
    cmd(["# ufw allow proto tcp from <허용 대역> to any port {port} comment vpn-otp-web   (ufw 가 켜져 있을 때)",
         "# ufw delete <목록에서 빠진 대역의 규칙 번호>"], "규칙은 /etc/ufw/user.rules 에 저장됩니다. ufw 가 꺼져 있으면 바꾸지 않음"),
]
LOGIN_TEST = [f(OTP, ["JBSWY3DPEHPK3PXP…", '" RATE_LIMIT 3 30 [[<시각>]]', '" WINDOW_SIZE 3', '" DISALLOW_REUSE [[<쓴 30초 칸 번호>]]', '" TOTP_AUTH'],
                "pam_google_authenticator 가 쓴 OTP 칸과 시도 시각을 적습니다 (같은 OTP 는 다시 못 씀). 다른 파일은 바꾸지 않음")]
ADMIN = [f(DB, ["admins │ [[<관리자 계정> │ <이름> │ <메일> │ <권한> │ <상태>]]"],
           "웹 관리자는 DB 에만 있습니다. 리눅스 계정을 만들지 않고 VPN 접속 권한도 없습니다", "db")]
UNMASK = [f(DB, ["sessions │ [[unmask_until = <끝나는 시각>, unmask_reason = <사유>]]", "events   │ [[가림 해제 기록 (고칠 수 없음)]]"],
            "가림 해제는 화면 표시만 바꿉니다. 서버 파일은 바꾸지 않음", "db")]
DIAG = [f(PASSWD + " · " + SHADOW + " · " + OTP, ["[[vpnotp-selftest-xxxxxx 를 만들었다가 바로 지움]]"],
          "임시 계정으로 로그인까지 시험하고 지웁니다. 남는 서버 파일은 없음")]

GECOS = [
    f(PASSWD, ["root:x:0:0:root:/root:/bin/bash", "…", "<계정>:x:1001:<vpnotp GID>:[[<이름>,<부서>]]:/nonexistent:/usr/sbin/nologin"],
      "부서가 바뀐 사람의 5번째 칸(GECOS)을 '이름,부서'로 바꿉니다 (usermod -c, 값이 다를 때만). 매일 03:00 과 vpn-otp-ctl apply 때도 관리 웹 값으로 다시 맞춤"),
    f(DB, ["accounts │ <계정> │ [[dept_id = <부서 번호>]]", "depts    │ <번호> │ <부서 이름> │ parent_id │ head"], "조직도 원본 (관리 웹 DB)", "db"),
]
ORG_ONLY = [f(DB, ["depts │ <번호> │ <부서 이름> │ [[parent_id = <상위 부서 번호>]]"],
              "서버 파일은 바꾸지 않습니다. 서버 계정 설명에는 부서 이름만 들어가므로 상위 부서를 바꿔도 /etc/passwd 는 그대로입니다", "db")]
HEAD = [f(DB, ["depts │ <번호> │ <부서 이름> │ parent_id │ [[head = <부서장 계정>]]"],
          "서버 파일은 바꾸지 않습니다. 부서장 화면(/dept) 로그인 가능 여부와 부서장 메일 받는 사람이 바뀝니다", "db")]
REPORT_SET = [db("report_on", "report_hour", "report_heads", note="관리 웹 설정 DB. 메일만 보내고 서버 OS 설정 파일은 바꾸지 않습니다")]
REPORT_SEND = [f(DB, ["report_sent │ [[<달> │ user │ <계정> │ sent]]", "report_sent │ [[<달> │ head │ <부서장> │ sent]]", "meta        │ [[report_run:<달> = {보냄·실패 수}]]",
                      "events      │ [[mail │ report │ <계정> │ sent]]"],
                 "보낸 결과. 이미 받은 사람은 다시 보내지 않습니다. 서버 OS 파일은 바꾸지 않습니다", "db")]
RESEND = [f(DB, ["events │ [[mail │ report_resend │ <받는 계정> │ sent]]", "events │ [[access │ 접속 이력 재발송 │ <대상>,<받는 사람들> │ 사유]]"],
            "메일 결과와 열람 기록. 서버 OS 파일은 바꾸지 않습니다", "db")]
EXCL = [f(DB, ["accounts │ <계정> │ [[report_exclude = 1]]"], "월간 메일 발송 제외 (0 이면 받음). 서버 파일은 바꾸지 않습니다", "db")]
HOLIDAY = [f(DB, ["holidays      │ [[<날짜> │ <이름> │ 직접 │ off = 0]]", "holidays      │ <날짜> │ <이름> │ 계산 │ [[off = 1 (뺌)]]",
                  "holiday_years │ <해> │ [[계산 | 공식 | 확인]]"], "첫 평일 계산에만 씁니다. 서버 OS 파일은 바꾸지 않습니다", "db")]
HOLIDAY_KEY = [f("/etc/vpn-otp/holiday_api_key", ["[[<공공데이터포털 인증키>]]"], "vpnotpweb 600. 화면·기록에는 값을 남기지 않습니다"),
               db("holiday_api_url")] + HOLIDAY
UNKNOWN_ACK = [f(DB, ["unknown_ack │ [[<이름> │ <숨긴 시각> │ <관리자>]]"], "카드에서만 숨깁니다. 인증 기록(events)은 지우지 않습니다", "db")]
DEPT_LOGIN = [
    f(OTP, ["JBSWY3DPEHPK3PXP… (OTP 시크릿)", '" RATE_LIMIT 3 30', '" WINDOW_SIZE 3', '" DISALLOW_REUSE [[<방금 쓴 OTP 칸>]]', '" TOTP_AUTH'],
      "VPN 접속과 같이 FreeRADIUS → PAM 으로 확인하므로, pam_google_authenticator 가 방금 쓴 OTP 칸을 적어 같은 숫자를 다시 못 쓰게 합니다"),
    f(DB, ["portal_sessions │ [[<세션> │ <계정> │ <IP> │ <시각>]]"], "부서장 화면 세션 (자동 로그아웃 시간은 관리 화면과 같음)", "db"),
]

BK_JSON = "/etc/vpn-otp/backup.json"
BK_SCHED = [
    f(BK_JSON, ['{"sys_on": [[true|false]], "sys_time": "[[{s:backup_sys_time}]]",', ' "sys_keep": [[{s:backup_sys_keep}]], "log_keep_days": [[{s:backup_log_keep}]], "targets": {…}}'],
      "root 600. 도우미가 관리 웹 값으로 다시 씁니다 (웹이 원본, 매일 한 번 되맞춤)"),
    f("/etc/systemd/system/vpn-otp-backup.timer.d/schedule.conf", ["[Timer]", "OnCalendar=", "[[OnCalendar=*-*-* {s:backup_sys_time}:00]]", "Persistent=true"],
      "그다음 systemctl daemon-reload, systemctl enable --now vpn-otp-backup.timer (끄면 disable --now)"),
    f("/etc/systemd/system/vpn-otp-logarchive.timer.d/schedule.conf", ["[Timer]", "OnCalendar=", "OnCalendar=*-*-* 00:00:00", "Persistent=true"],
      "로그 압축은 매일 00:00 고정. 바꿀 수 없음"),
    db("backup_sys_on", "backup_sys_time", "backup_sys_keep", "backup_log_keep"),
]
BK_TARGET = [
    f(BK_JSON, ['"targets": {"backup"|"logs": {[["on": true, "mode": "ssh", "host": "<주소>", "port": 22,]]', '  [["user": "<계정>", "path": "<보관 폴더>", "module": ""]]}}'],
      "root 600. 백업·압축이 끝날 때마다 rsync 로 여기로 보냅니다"),
    f("/etc/vpn-otp/backup_ssh/rsync_password_<대상>", ["[[<rsync 데몬 비밀번호>]]"], "rsync 데몬 방식만. root 600, 화면·기록에는 값을 남기지 않습니다"),
    db("backup_targets"),
]
BK_HOSTKEY = [f("/etc/vpn-otp/backup_ssh/known_hosts_<대상>", ["[[[<주소>]:<포트> ssh-ed25519 AAAAC3Nza…]]"],
                "ssh-keyscan 으로 읽은 상대 서버 호스트 키. rsync·ssh 는 StrictHostKeyChecking=yes 로 이 키만 믿습니다")]
BK_KEY = [f("/etc/vpn-otp/backup_ssh/id_ed25519 · id_ed25519.pub", ["[[ssh-ed25519 AAAAC3Nza… vpn-otp-backup@<서버>]]"],
            "root 600 개인키 + 공개키. 새로 만들면 상대 서버 authorized_keys 도 바꿔야 함")]
BK_RUN = [
    cmd(["systemctl start --no-block vpn-otp-<backup|logarchive>.service", "[[→ /usr/bin/python3 -I /opt/vpn-otp/bin/vpn-otp-helper job <backup|logarchive>]]"],
        "서버에서 따로 돌고, 결과는 /var/lib/vpn-otp/backup/runs.jsonl · state.json 에 남습니다"),
    f("/var/backups/vpn-otp/system/", ["[[vpn-otp-system-<서버>-YYYYMMDD-HHMMSS.tar.gz]]  (root 600)", "[[vpn-otp-system-…tar.gz.sha256]]"],
      "프로그램·설정·DB 사본·OTP·계정 줄·FreeRADIUS/PAM/systemd 설정. 로그 폴더는 빈 폴더만"),
    f("/var/backups/vpn-otp/logs/YYYY/MM/", ["[[vpn-otp-logs-<서버>-YYYY-MM-DD.tar.gz]]  (root 600)", "[[…tar.gz.sha256]]"],
      "그날 로그 전부. 압축이 끝나고 관리 웹이 다 읽은 /var/log/vpn-otp-radius/auth-YYYYMMDD.log · acct-YYYYMMDD.log 원본은 지웁니다"),
]

BK_NOTIFY = [db("backup_notify_on", "backup_notify_to", "backup_notify_emails", "backup_notify_warn", "backup_notify_recover", "backup_hook_on", "backup_hook_format")]
BK_HOOK = [f("/etc/vpn-otp/backup_webhook_url", ["[[https://hooks.example.com/vpn-otp/…]]"], "vpnotpweb 600. 화면·기록에는 scheme://호스트/… 만 남김"),
           f("/etc/vpn-otp/backup_webhook_secret", ["[[<서명 비밀값>]]"], "vpnotpweb 600. 선택")] + BK_NOTIFY
BK_SEND = [cmd(["[[메일: 설정 > 메일의 SMTP 로 보냄 (기록 > 메일 발송, 종류 '백업 알림')]]", "[[웹훅: POST <주소> (Content-Type: application/json, X-Vpnotp-Event, X-Vpnotp-Signature)]]"],
               "서버 파일은 바꾸지 않습니다. 보낸 결과는 알림 화면 '최근 보낸 알림'에 나옵니다")]

SERVER = {
    "sw_bk_notify": BK_NOTIFY, "f_bk_notify_to": BK_NOTIFY, "f_bk_notify_when": BK_NOTIFY, "btn_bk_notify_save": BK_HOOK,
    "sw_bk_hook": BK_HOOK, "f_bk_hook_url": BK_HOOK[:1], "f_bk_hook_format": BK_NOTIFY, "f_bk_hook_secret": BK_HOOK[1:2],
    "btn_bk_test_mail": BK_SEND, "btn_bk_test_hook": BK_SEND,
    # 백업
    "sw_bk_on": BK_SCHED, "f_bk_time": BK_SCHED, "f_bk_keep": BK_SCHED, "f_la_keep": BK_SCHED, "btn_bk_sched": BK_SCHED, "th_bk_cal": BK_SCHED[1:3],
    "sw_bk_target": BK_TARGET, "f_bk_mode": BK_TARGET, "f_bk_host": BK_TARGET, "f_bk_port": BK_TARGET, "f_bk_user": BK_TARGET, "f_bk_path": BK_TARGET,
    "f_bk_module": BK_TARGET, "f_bk_secret": BK_TARGET[1:2], "btn_bk_target_save": BK_TARGET, "btn_bk_hostkey": BK_HOSTKEY,
    "btn_bk_rekey": BK_KEY, "bk_pubkey": BK_KEY, "btn_bk_run": BK_RUN, "btn_la_run": BK_RUN, "f_la_time": BK_SCHED[2:3] + BK_RUN[2:],
    "btn_bk_test": [cmd(["[[rsync --list-only <대상>]]", "[[rsync <시험 파일> <대상> → rsync --delete --include=<시험 파일> --exclude='*' (지움)]]", "[[ssh <대상> df -Pk <폴더>]]"],
                        "상대 서버에 시험 파일을 잠깐 썼다가 지웁니다. 이 서버 파일은 바꾸지 않습니다")],
    # 부서·조직도
    "f_new_dept": GECOS, "f_info_dept": GECOS, "btn_info_save": GECOS, "org_tree": GECOS + ORG_ONLY, "org_people": GECOS, "org_none": GECOS,
    "btn_org_add_go": GECOS, "org_move_sel": GECOS, "f_org_move_to": GECOS, "f_org_name": GECOS, "btn_org_delete": GECOS, "btn_org_apply": GECOS,
    "tile_org_moves": GECOS, "f_org_parent": ORG_ONLY, "org_root": ORG_ONLY, "btn_org_create": ORG_ONLY,
    "f_org_head": HEAD, "btn_org_head": HEAD,
    # 월간 접속 이력
    "sw_report_on": REPORT_SET, "f_report_hour": REPORT_SET, "chk_report_heads": REPORT_SET, "btn_save_report": REPORT_SET,
    "btn_report_now": REPORT_SEND, "btn_report_go": REPORT_SEND, "btn_report_retry": REPORT_SEND, "btn_rs_send": RESEND,
    "btn_excl_add": EXCL, "excl_list": EXCL, "btn_hol_add": HOLIDAY, "th_hol_kind": HOLIDAY, "firsts": HOLIDAY, "hol_bulk": HOLIDAY,
    "btn_hol_confirm": HOLIDAY, "btn_hol_recompute": HOLIDAY, "hol_year": HOLIDAY, "btn_hol_sync": HOLIDAY,
    "f_hol_key": HOLIDAY_KEY, "hol_presync": HOLIDAY + [f(DB, ["meta │ [[holiday_presync:<달>:월말 = {시각·결과}]]", "meta │ [[holiday_presync:<달>:발송 직전:<날짜> = {시각·결과}]]"],
                                                       "언제 맞췄는지. 서버 OS 파일은 바꾸지 않습니다", "db")], "btn_hol_api_save": HOLIDAY_KEY,
    "btn_unknown_ack": UNKNOWN_ACK, "dp_login": DEPT_LOGIN,
    # 계정 관리
    "new_user_btn": CREATE, "btn_create": CREATE, "btn_final": CREATE, "import_btn": CREATE,
    "btn_pw_change": PW, "btn_pw_confirm": PW, "f_dlg_newpw": PW,
    "btn_reissue": REISSUE, "btn_resend": REISSUE,
    "btn_otp_off": NOOTP, "btn_otp_on": NOOTP,
    "btn_login_off": HOLD, "btn_login_on": HOLD, "btn_hold_ok": NOOTP + HOLD,
    "btn_delete": DELETE,
    "btn_login_test": LOGIN_TEST,
    "btn_pw_mail": [f(DB, ["links │ [[<계정> │ reset │ <만료 시각>]]"], "메일 보낼 때는 서버 파일을 바꾸지 않습니다. 사용자가 링크에서 새 비밀번호를 정하면 아래처럼 바뀝니다", "db")] + PW,
    "dt_pw_due": PWAGE[:1], "tile_pw_expired": PWAGE[2:3],
    # 설정 > 일반
    "f_admin_cidrs": ACCESS, "f_company_cidrs": ACCESS, "btn_save_access": ACCESS,
    "f_idle": [db("idle_minutes")], "f_fail_count": [db("fail_count")], "f_fail_hours": [db("fail_hours")],
    "chk_reset_auto": [db("reset_auto")], "f_reset_count": [db("reset_count")], "f_reset_hours": [db("reset_hours")], "f_reset_cool": [db("reset_cool")],
    "btn_save_session": [db("idle_minutes", "fail_count", "fail_hours", "reset_auto", "reset_count", "reset_hours", "reset_cool")],
    "f_initial": [f("/etc/vpn-otp/initial_password", ["[[<초기 비밀번호>]]"], "vpnotpweb 600. 새 계정을 만들 때 /etc/shadow 에 이 값의 해시가 들어갑니다")],
    "f_issuer": [db("issuer")], "f_portal": [db("portal_url")], "f_link_days": [db("link_days")],
    "btn_save_account": [f("/etc/vpn-otp/initial_password", ["[[<초기 비밀번호>]]"], "초기 비밀번호를 넣었을 때만"), db("issuer", "portal_url", "link_days")],
    "h2_pwage": PWAGE, "f_pw_months": PWAGE, "btn_save_pwage": PWAGE,
    "f_pw_notice": [f(SHADOW, ["<계정>:$y$…:20432:0:{max_days}:[[{warn_days}]]:::"], "6번째 칸 경고 일수 = 안내 메일 시작 일수"), db("pw_notice_days")],
    "f_pw_link_days": [db("pw_link_days")], "chk_pw_mail": [db("pw_mail")],
    # 설정 > 메일
    "f_smtp_host": [db("smtp_host")], "f_smtp_port": [db("smtp_port")], "f_smtp_from": [db("smtp_from")], "f_smtp_user": [db("smtp_user")],
    "f_smtp_pw": [f("/etc/vpn-otp/smtp_password", ["[[<SMTP 비밀번호>]]"], "vpnotpweb 600. DB·기록에는 남기지 않음")],
    "chk_smtp_clear": [f("/etc/vpn-otp/smtp_password", ["[[파일 지움]]"], "")],
    "f_domains": [db("mail_domains")], "f_starttls": [db("smtp_security")], "f_tlsverify": [db("smtp_verify")],
    "btn_save_mail": [db("smtp_host", "smtp_port", "smtp_from", "smtp_user", "mail_domains", "smtp_security", "smtp_verify"),
                      f("/etc/vpn-otp/smtp_password", ["[[<SMTP 비밀번호>]]"], "비밀번호 칸에 넣었을 때만")],
    # 설정 > 관리자·권한
    "btn_invite": ADMIN, "btn_invite_ok": ADMIN, "th_adm_actions": ADMIN, "th_adm_role": ADMIN,
    "f_unmask_default": [db("unmask_default")], "f_unmask_max": [db("unmask_max")], "f_req_expire": [db("req_expire")],
    "btn_save_mask_policy": [db("unmask_default", "unmask_max", "req_expire")],
    # 설정 > 개인정보 보호
    "ret_table": [db("ret_access", "ret_mail", "ret_change")], "f_admin_fail": [db("admin_fail")], "f_admin_lock": [db("admin_lock")],
    "f_dl_alert": [db("dl_alert")], "f_syslog": [db("syslog_target")],
    "f_idle_vpn": IDLE_BLOCK, "f_idle_action": IDLE_BLOCK, "f_idle_admin": [db("idle_admin")],
    "f_review_cycle": [db("review_cycle")], "f_review_due": [db("review_due")],
    "https_status": [f("/etc/vpn-otp/tls/cert.pem · key.pem", ["-----BEGIN CERTIFICATE-----", "…"],
                       "관리 웹 HTTPS 인증서. 바꾸려면 두 파일을 바꾸고 systemctl restart vpn-otp-web")],
    "btn_save_priv": [db("ret_access", "ret_mail", "ret_change", "admin_fail", "admin_lock", "dl_alert", "syslog_target", "idle_vpn", "idle_vpn_action",
                         "idle_admin", "review_cycle", "review_due")] + IDLE_BLOCK[:1],
    # 설정 > 점검
    "btn_diag": DIAG,
    # RADIUS 장비
    "btn_json_save": RADIUS, "h2_json": RADIUS, "th_rad_actions": RADIUS,
    # 가림
    "mask_btn": UNMASK, "btn_unmask_go": UNMASK,
}


def resolved(key, settings):
    """{값} 을 지금 설정으로 채운 목록 (없으면 None)."""
    items = SERVER.get(key)
    if not items:
        return None
    from . import accounts
    max_days, warn_days = accounts.shadow_policy(settings)
    vals = {"max_days": max_days or 99999, "warn_days": warn_days if max_days else 7, "fr": config.FR_DIR.replace(config.ROOT, "") or "/etc/freeradius/3.0",
            "port": config.HTTPS_PORT}

    def sub(t):
        import re
        t = re.sub(r"\{s:([a-z_]+)\}", lambda m: _fmt(settings.get(m.group(1))), t)
        for k, v in vals.items():
            t = t.replace("{%s}" % k, str(v))
        return t
    return [{"path": sub(i["path"]), "lines": [sub(x) for x in i["lines"]], "note": sub(i["note"]), "kind": i["kind"]} for i in items]


def _fmt(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, list):
        return ",".join(v) if v else "(비어 있음)"
    if isinstance(v, dict):
        import json
        t = json.dumps(v, ensure_ascii=False)
        return t if len(t) <= 160 else t[:160] + "…"
    return "(비어 있음)" if v in ("", None) else str(v)
