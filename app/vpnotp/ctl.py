"""서버에서 쓰는 관리 명령 vpn-otp-ctl.

  vpn-otp-ctl status                    서비스·주소·계정 수
  vpn-otp-ctl setup-code                최초 관리자 등록 코드 새로 만들기 (관리자가 없을 때)
  vpn-otp-ctl allow-admin <IP/대역>     관리 화면 허용 IP 에 추가 (잠겼을 때)
  vpn-otp-ctl admin-link <관리자계정>    비밀번호·OTP 재등록 링크 만들기 (OTP 를 잃었을 때)
  vpn-otp-ctl unlock-admin <관리자계정>  관리자 로그인 잠금 풀기
  vpn-otp-ctl selftest                  임시 계정으로 VPN 과 같은 경로 로그인 시험
  vpn-otp-ctl diag                      전체 점검 (웹의 설정 > 점검과 같음)
  vpn-otp-ctl verify-log                기록 해시 사슬 확인
  vpn-otp-ctl apply                     RADIUS 장비 설정·방화벽·비밀번호 기한·계정 설명(이름,부서)을 저장된 설정대로 다시 적용
"""
import json
import os
import pwd
import secrets
import subprocess
import sys

from . import config

USAGE = __doc__


def drop_privileges():
    """DB·설정 파일이 root 소유로 바뀌지 않게 웹과 같은 계정(vpnotpweb)으로 바꿔 실행한다."""
    if os.geteuid() != 0:
        return
    try:
        pw = pwd.getpwnam(config.SERVICE_USER)
    except KeyError:
        sys.exit("오류: %s 계정이 없습니다. 원인: 설치가 끝나지 않았습니다. 조치: install.sh 를 다시 실행하세요" % config.SERVICE_USER)
    os.setgroups(os.getgrouplist(pw.pw_name, pw.pw_gid))
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)
    os.environ["HOME"] = "/nonexistent"


def fail(message, cause="", fix=""):
    sys.stderr.write("오류: %s\n" % message)
    if cause:
        sys.stderr.write("  원인: %s\n" % cause)
    if fix:
        sys.stderr.write("  조치: %s\n" % fix)
    return 1


def svc(name):
    r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE.strip())
        return 0
    cmd, args = argv[0], argv[1:]
    states = {n: svc(n) for n in ("freeradius", "vpn-otp-helper", "vpn-otp-web")} if cmd == "status" else {}
    drop_privileges()
    from . import adminsvc, services, store, util
    from .errors import AppError
    store.init()
    try:
        if cmd == "status":
            s = store.settings_all()
            print("vpn-otp %s" % config.VERSION)
            for n, st in states.items():
                print("  %-16s %s" % (n, st))
            print("  관리 화면       https://<서버 IP>%s/admin" % ("" if config.HTTPS_PORT == 443 else ":%d" % config.HTTPS_PORT))
            print("  관리 허용 IP    %s" % (", ".join(s["admin_cidrs"]) or "(없음)"))
            print("  웹 관리자       %d명 (사용 중 %d)" % (store.q1("SELECT COUNT(*) n FROM admins")["n"], adminsvc.count_active()))
            print("  VPN 계정        %d개" % store.q1("SELECT COUNT(*) n FROM accounts")["n"])
            if not adminsvc.any_admin():
                print("  ※ 관리자가 아직 없습니다. 'vpn-otp-ctl setup-code' 로 코드를 만들고 https://<서버 IP>/setup 에서 등록하세요")
            return 0
        if cmd == "setup-code":
            if adminsvc.any_admin():
                return fail("이미 웹 관리자가 있습니다", "최초 관리자 등록 코드는 관리자가 한 명도 없을 때만 씁니다",
                            "관리자가 OTP 를 잃었으면 vpn-otp-ctl admin-link <관리자계정> 을 쓰세요")
            al = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "-".join("".join(secrets.choice(al) for _ in range(4)) for _ in range(3))
            tmp = config.SETUP_CODE_FILE + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(adminsvc.sha(code) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, config.SETUP_CODE_FILE)
            store.log("web", "설치 코드 새로 만듦", actor="서버(vpn-otp-ctl)")
            print("최초 관리자 등록 코드: %s" % code)
            print("관리 허용 IP 에서 https://<서버 IP>/setup 을 열어 이 코드를 넣으세요. 등록하면 코드는 바로 지워집니다.")
            return 0
        if cmd == "allow-admin":
            if len(args) != 1:
                return fail("IP 나 대역을 하나 넣으세요", "", "예: vpn-otp-ctl allow-admin 10.10.5.0/24")
            nets, bad = util.parse_cidrs(args[0])
            if bad or not nets:
                return fail("IP 형식이 맞지 않습니다", args[0], "예: 10.10.5.23 또는 10.10.5.0/24")
            cur = store.setting("admin_cidrs")
            if nets[0] in cur:
                print("이미 들어 있습니다: %s" % nets[0])
                return 0
            store.set_setting("admin_cidrs", cur + nets)
            store.log("change", "설정 변경", actor="서버(vpn-otp-ctl)", target="접속 허용 IP",
                      detail={"category": "설정", "diff": "관리 화면 허용 IP 추가 %s" % nets[0]})
            from . import hclient
            try:
                hclient.call("fw_sync", cidrs=sorted(set(cur + nets + store.setting("company_cidrs"))))
            except AppError as exc:
                print("주의: 방화벽에는 반영하지 못했습니다 (%s). 'ufw allow from %s to any port 443 proto tcp' 로 직접 여세요" % (exc.cause, nets[0]))
            print("추가했습니다: %s (바로 적용)" % nets[0])
            return 0
        if cmd == "admin-link":
            if len(args) != 1:
                return fail("관리자 계정을 넣으세요", "", "예: vpn-otp-ctl admin-link admin.park")
            a = adminsvc.get(username=args[0])
            if not a:
                return fail("그런 관리자가 없습니다", args[0], "vpn-otp-ctl status 로 확인하세요")
            tok = adminsvc._link(a["id"], "invite" if a["status"] == "pending" else "reregister")
            store.log("change", "관리자 재등록 링크", actor="서버(vpn-otp-ctl)", target=a["username"],
                      detail={"category": "관리자·권한", "diff": "서버에서 링크 만듦 (24시간, 1회)"})
            base = adminsvc.base_url() or "https://<서버 IP>"
            print("재등록 링크 (24시간, 1회): %s/invite/%s" % (base, tok))
            print("이 링크를 열면 비밀번호와 OTP 를 새로 등록합니다. 다른 사람에게 보이지 않게 전달하세요.")
            return 0
        if cmd == "unlock-admin":
            if len(args) != 1:
                return fail("관리자 계정을 넣으세요", "", "예: vpn-otp-ctl unlock-admin admin.park")
            a = adminsvc.get(username=args[0])
            if not a:
                return fail("그런 관리자가 없습니다", args[0], "")
            store.x("UPDATE admins SET fail_count=0, locked_until=NULL WHERE id=?", (a["id"],))
            store.log("web", "관리자 잠금 해제", actor="서버(vpn-otp-ctl)", target=a["username"])
            print("잠금을 풀었습니다: %s" % a["username"])
            return 0
        if cmd == "selftest":
            st = services.selftest()
            print("%s  %s" % ({"good": "정상", "bad": "문제"}.get(st[0], st[0]), st[1]))
            if st[0] != "good":
                print("  원인: %s\n  조치: %s" % (st[2], st[3]))
                return 1
            return 0
        if cmd == "diag":
            res = services.run_diag("서버(vpn-otp-ctl)")
            bad = 0
            for i in res["items"]:
                mark = {"good": "정상", "bad": "문제", "warn": "주의", "skip": "건너뜀"}.get(i["state"], i["state"])
                print("[%s] %s: %s" % (mark, i["item"], i["detail"]))
                if i["state"] in ("bad", "warn"):
                    if i.get("cause"):
                        print("        원인: %s" % i["cause"])
                    if i.get("fix"):
                        print("        조치: %s" % i["fix"])
                bad += i["state"] == "bad"
            for a in res["accounts"]:
                print("[%s] 계정 %s: %s (%s)" % ("문제" if a["state"] == "bad" else "주의", util.mask_part(a["user"]), a["item"], a["cause"]))
            return 1 if bad else 0
        if cmd == "init":
            # install.sh 전용: 처음 설치 때 접속 허용 IP·링크 주소 등을 넣는다 (이미 값이 있으면 그대로 둔다, --force 면 덮어씀)
            import argparse
            p = argparse.ArgumentParser(prog="vpn-otp-ctl init")
            p.add_argument("--admin-cidr", action="append", default=[])
            p.add_argument("--company-cidr", action="append", default=[])
            p.add_argument("--portal-url", default="")
            p.add_argument("--mail-domain", action="append", default=[])
            p.add_argument("--force", action="store_true")
            o = p.parse_args(args)
            s = store.settings_all()
            changed = []
            for key, vals in (("admin_cidrs", o.admin_cidr), ("company_cidrs", o.company_cidr)):
                nets, bad = util.parse_cidrs(",".join(vals))
                if bad:
                    return fail("IP 형식이 맞지 않습니다", ", ".join(bad), "예: 10.10.5.0/24")
                if nets and (o.force or not s[key]):
                    store.set_setting(key, nets)
                    changed.append("%s=%s" % (key, ",".join(nets)))
            if o.portal_url and (o.force or not s["portal_url"]):
                store.set_setting("portal_url", o.portal_url.rstrip("/"))
                changed.append("portal_url=%s" % o.portal_url)
            doms = [d.strip().lower() for d in o.mail_domain if d.strip()]
            if doms and (o.force or not s["mail_domains"]):
                store.set_setting("mail_domains", doms)
                changed.append("mail_domains=%s" % ",".join(doms))
            if changed:
                store.log("change", "설치 설정", actor="설치(install.sh)", target="설정", detail={"category": "설정", "diff": " · ".join(changed)})
            print("설정: " + (" · ".join(changed) if changed else "바꾼 값 없음 (기존 설정 유지)"))
            return 0
        if cmd == "apply":
            # FreeRADIUS 장비 설정(clients.conf)과 방화벽 규칙을 저장된 설정대로 다시 맞춘다
            from . import hclient
            r = hclient.call("radius_apply", timeout=150)
            print("FreeRADIUS 장비 설정 적용: VPN 장비 %d대 + 관리 웹" % r.get("clients", 0))
            p_ = services.sync_shadow("서버(vpn-otp-ctl)")
            print("서버 비밀번호 기한(/etc/shadow): VPN 계정 %d개 최대 %s일·경고 %s일 (바꾼 계정 %d개%s)" % (
                p_["total"], p_["max_days"], p_["warn_days"], len(p_["changed"]), ", 실패 %d개" % len(p_["failed"]) if p_["failed"] else ""))
            from . import org
            g_, gerr = org.sync_gecos(None, "서버(vpn-otp-ctl)")
            print("서버 계정 설명(/etc/passwd GECOS 이름,부서): VPN 계정 %d개 (바꾼 계정 %d개%s)" % (
                g_["total"], len(g_["changed"]), ", 실패: " + gerr if gerr else ""))
            from . import backupsvc
            br = backupsvc.push(force=True)
            bt = br.get("timers", {})
            print("백업 일정(systemd): 시스템·설정 백업 %s (%s), 로그 압축 %s (%s)" % (
                (bt.get("backup") or {}).get("calendar") or "-", (bt.get("backup") or {}).get("enabled") or "-",
                (bt.get("logarchive") or {}).get("calendar") or "-", (bt.get("logarchive") or {}).get("enabled") or "-"))
            s = store.settings_all()
            st = hclient.call("fw_sync", cidrs=sorted(set(s["admin_cidrs"] + s["company_cidrs"])), timeout=60)
            print({"active": "방화벽(ufw): 관리 웹 허용 규칙 %d개" % len(st.get("rules", [])), "inactive": "방화벽(ufw): 꺼져 있어 바꾸지 않음",
                   "none": "방화벽(ufw): 없음"}[st["state"]])
            return 0
        if cmd == "verify-log":
            ok, badid, n = store.verify_chain()
            store.set_meta("integrity", json.dumps({"ts": util.ts(), "ok": ok, "bad": badid, "n": n}))
            if ok:
                print("기록 %d건 해시 사슬 모두 일치" % n)
                return 0
            return fail("기록 무결성이 깨졌습니다", "%s번 기록이 고쳐졌거나 그 앞 기록이 지워졌습니다" % badid,
                        "DB 파일을 누가 건드렸는지 확인하고 사본 서버(syslog) 기록과 비교하세요")
    except AppError as exc:
        return fail(exc.message, exc.cause, exc.fix)
    return fail("모르는 명령입니다: %s" % cmd, "", "vpn-otp-ctl help 로 명령을 보세요")


if __name__ == "__main__":
    sys.exit(main())
