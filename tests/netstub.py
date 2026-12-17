"""시험용 흉내: rsync · ssh · ssh-keygen · ssh-keyscan · journalctl · systemctl (이 컨테이너에는 rsync·ssh 가 없고 apt 도 못 씀).

원격 서버는 NETSTUB_REMOTE/<주소>/ 폴더로 흉내 낸다.
  .hostkey          상대 서버 호스트 키 (ssh-keyscan 이 돌려줌, known_hosts 에 이 키가 있어야 접속)
  .authorized_keys  이 안에 우리 공개키가 있어야 SSH 로그인 성공
  .secrets          rsync 데몬 'user:password'
  .fail             있으면 첫 줄 = 종료 코드, 나머지 = stderr 로 내고 실패
  .full             있으면 쓰기 때 'No space left on device'
  fs/<경로>          SSH 보관 폴더 (예: fs/srv/backup)
  modules/<모듈>/    rsync 데몬 모듈
실제 rsync/ssh 의 동작(옵션 해석·오류 문구)은 확인한 범위만 흉내 낸다. 실제 장비 시험은 따로 해야 한다.
"""
import base64
import datetime
import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.environ.get("NETSTUB_ROOT", "")
REMOTE = os.environ.get("NETSTUB_REMOTE", ROOT + "/remote")
LOG = os.environ.get("NETSTUB_LOG", (ROOT or "/srv/instsim") + "/stub.log")


def log(*a):
    try:
        with open(LOG, "a") as fh:
            fh.write(" ".join(a) + "\n")
    except OSError:
        pass


def die(code, msg):
    sys.stderr.write(msg + "\n")
    sys.exit(code)


def host_dir(host):
    return os.path.join(REMOTE, host.strip("[]"))


def check_fail(hd):
    f = os.path.join(hd, ".fail")
    if os.path.exists(f):
        lines = open(f).read().splitlines()
        die(int(lines[0]), "\n".join(lines[1:]))


def ssh_auth(host, port, key, known):
    hd = host_dir(host)
    if not os.path.isdir(hd):
        die(255, "ssh: connect to host %s port %s: Connection refused" % (host, port))
    check_fail(hd)
    hk = open(os.path.join(hd, ".hostkey")).read().split()[-1] if os.path.exists(os.path.join(hd, ".hostkey")) else ""
    kn = open(known).read() if known and os.path.exists(known) else ""
    if hk not in kn or not kn:
        if kn and "[%s]:%s" % (host, port) in kn or (kn and host in kn):
            die(255, "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
                     "Host key verification failed.")
        die(255, "No ED25519 host key is known for [%s]:%s and you have requested strict checking.\nHost key verification failed." % (host, port))
    pub = open(key + ".pub").read().split()[1] if key and os.path.exists(key + ".pub") else "-"
    auth = open(os.path.join(hd, ".authorized_keys")).read() if os.path.exists(os.path.join(hd, ".authorized_keys")) else ""
    if pub not in auth:
        die(255, "vpnbackup@%s: Permission denied (publickey)." % host)
    return hd


def parse_ssh_e(e):
    w = e.split()
    key = known = None
    port = "22"
    for i, x in enumerate(w):
        if x == "-i":
            key = w[i + 1]
        elif x == "-p":
            port = w[i + 1]
        elif x.startswith("UserKnownHostsFile="):
            known = x.split("=", 1)[1]
    return key, port, known


def ls_line(path, name):
    st = os.lstat(path)
    mode = ("d" if os.path.isdir(path) else "-") + "rw-------"
    t = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y/%m/%d %H:%M:%S")
    return "%s %14s %s %s" % (mode, "{:,}".format(st.st_size if not os.path.isdir(path) else 4096), t, name)


def rsync(args):
    o = {"list": False, "r": False, "R": False, "delete": False, "inc": [], "exc": [], "e": None, "pw": None}
    pos = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-e":
            o["e"] = args[i + 1]
            i += 2
            continue
        if a.startswith("--password-file="):
            o["pw"] = a.split("=", 1)[1]
        elif a == "--list-only":
            o["list"] = True
        elif a.startswith("--include="):
            o["inc"].append(a.split("=", 1)[1])
        elif a.startswith("--exclude="):
            o["exc"].append(a.split("=", 1)[1])
        elif a == "--delete":
            o["delete"] = True
        elif a.startswith("--"):
            pass
        elif a.startswith("-") and len(a) > 1:
            for ch in a[1:]:
                if ch in "ar":
                    o["r"] = True
                if ch == "R":
                    o["R"] = True
        else:
            pos.append(a)
        i += 1
    dest = pos.pop()
    log("rsync", " ".join(args))
    m = re.match(r"^rsync://(?:([^@]+)@)?([^:/]+)(?::(\d+))?/([^/]+)(/.*)?$", dest)
    if m:
        user, host, port, module, sub = m.groups()
        hd = host_dir(host)
        if not os.path.isdir(hd):
            die(10, "rsync: failed to connect to %s (%s): Connection refused (111)\nrsync error: error in socket IO (code 10)" % (host, host))
        check_fail(hd)
        mod = os.path.join(hd, "modules", module)
        if not os.path.isdir(mod):
            die(5, "@ERROR: Unknown module '%s'\nrsync error: error starting client-server protocol (code 5)" % module)
        sec = open(os.path.join(hd, ".secrets")).read().strip() if os.path.exists(os.path.join(hd, ".secrets")) else ""
        pw = open(o["pw"]).read().strip() if o["pw"] and os.path.exists(o["pw"]) else ""
        if sec and sec != "%s:%s" % (user, pw):
            die(5, "@ERROR: auth failed on module %s\nrsync error: error starting client-server protocol (code 5)" % module)
        target = os.path.join(mod, (sub or "/").strip("/"))
    else:
        m = re.match(r"^(?:([^@]+)@)?([^:]+):(.*)$", dest)
        if not m:
            die(1, "rsync stub: dest not understood: " + dest)
        user, host, path = m.groups()
        key, port, known = parse_ssh_e(o["e"] or "")
        hd = ssh_auth(host, port, key, known)
        target = os.path.join(hd, "fs", path.strip("/"))
    target = target.rstrip("/")
    if o["list"]:
        if not os.path.isdir(target):
            die(23, 'rsync: [sender] change_dir "%s" failed: No such file or directory (2)\nrsync error: some files/attrs were not transferred (code 23)' % dest)
        out = [ls_line(target, ".")]
        if o["r"]:
            for dp, dns, fns in os.walk(target):
                for n in sorted(dns + fns):
                    p = os.path.join(dp, n)
                    out.append(ls_line(p, os.path.relpath(p, target)))
        else:
            out += [ls_line(os.path.join(target, n), n) for n in sorted(os.listdir(target))]
        print("\n".join(out))
        return 0
    if not os.path.isdir(os.path.dirname(target)):
        die(11, 'rsync: [Receiver] mkdir "%s" failed: No such file or directory (2)\nrsync error: error in file IO (code 11)' % dest)
    if os.path.exists(os.path.join(hd, ".full")):
        die(11, 'rsync: [receiver] write failed on "%s": No space left on device (28)\nrsync error: error in file IO (code 11)' % dest)
    os.makedirs(target, exist_ok=True)

    def wanted(n):
        for p in o["inc"]:
            if fnmatch.fnmatch(n, p):
                return True
        for p in o["exc"]:
            if fnmatch.fnmatch(n, p):
                return False
        return True
    for src in pos:
        if not os.path.exists(src.replace("/./", "/")):
            die(23, 'rsync: [sender] link_stat "%s" failed: No such file or directory (2)' % src)
        if os.path.isdir(src) and src.endswith("/"):
            names = [n for n in os.listdir(src) if wanted(n)]
            for n in names:
                shutil.copy2(os.path.join(src, n), os.path.join(target, n))
            if o["delete"]:
                for n in os.listdir(target):
                    if wanted(n) and n not in names:
                        os.remove(os.path.join(target, n))
            continue
        if o["R"] and "/./" in src:
            rel = src.split("/./", 1)[1]
            dst = os.path.join(target, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src.replace("/./", "/"), dst)
        else:
            shutil.copy2(src, os.path.join(target, os.path.basename(src)))
    return 0


def ssh(args):
    key = known = None
    port = "22"
    i, rest = 0, []
    while i < len(args):
        a = args[i]
        if a in ("-i", "-p", "-o", "-F"):
            if a == "-i":
                key = args[i + 1]
            elif a == "-p":
                port = args[i + 1]
            elif args[i + 1].startswith("UserKnownHostsFile="):
                known = args[i + 1].split("=", 1)[1]
            i += 2
            continue
        rest.append(a)
        i += 1
    log("ssh", " ".join(args))
    user, host = rest[0].split("@", 1)
    hd = ssh_auth(host, port, key, known)
    if rest[1:2] == ["df"]:
        path = os.path.join(hd, "fs", rest[-1].strip("/"))
        if os.path.exists(os.path.join(hd, ".df")):
            print(open(os.path.join(hd, ".df")).read().strip())
            return 0
        r = subprocess.run(["df", "-Pk", path], capture_output=True, text=True)
        sys.stdout.write(r.stdout)
        sys.stderr.write(r.stderr)
        return r.returncode
    die(127, "bash: %s: command not found" % (rest[1] if len(rest) > 1 else ""))


def keygen(args):
    if "-lf" in args:
        f = args[args.index("-lf") + 1]
        for ln in open(f).read().splitlines():
            w = ln.split()
            if len(w) < 2:
                continue
            kb = w[2] if w[0].startswith(("[", "localhost")) or not w[0].startswith("ssh-") else w[1]
            if w[0].startswith("ssh-"):
                kb, cm = w[1], (w[2] if len(w) > 2 else "")
            else:
                kb, cm = w[2], w[0]
            fp = base64.b64encode(hashlib.sha256(kb.encode()).digest()).decode().rstrip("=")
            print("256 SHA256:%s %s (ED25519)" % (fp, cm))
        return 0
    f = args[args.index("-f") + 1]
    cm = args[args.index("-C") + 1] if "-C" in args else ""
    kb = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + os.urandom(36)).decode()
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, b"-----BEGIN OPENSSH PRIVATE KEY-----\nstub\n-----END OPENSSH PRIVATE KEY-----\n")
    os.close(fd)
    with open(f + ".pub", "w") as fh:
        fh.write("ssh-ed25519 %s %s\n" % (kb, cm))
    log("ssh-keygen", " ".join(args))
    return 0


def keyscan(args):
    host = args[-1]
    port = args[args.index("-p") + 1] if "-p" in args else "22"
    hd = host_dir(host)
    log("ssh-keyscan", " ".join(args))
    if not os.path.exists(os.path.join(hd, ".hostkey")):
        return 1
    k = open(os.path.join(hd, ".hostkey")).read().strip()
    print("# %s:%s SSH-2.0-OpenSSH_9.9" % (host, port))
    print("%s %s" % (host if port == "22" else "[%s]:%s" % (host, port), k))
    return 0


def journalctl(args):
    """-u <unit> --since D --until D2 → NETSTUB_ROOT/journal/<unit>.log 에서 그 날짜 줄"""
    unit = args[args.index("-u") + 1].replace(".service", "") if "-u" in args else ""
    since = args[args.index("--since") + 1][:10] if "--since" in args else ""
    p = os.path.join(ROOT, "journal", unit + ".log")
    if os.path.exists(p):
        for ln in open(p):
            if not since or ln.startswith(since):
                sys.stdout.write(ln)
    return 0


def _unit_dir():
    return ROOT + "/etc/systemd/system"


def _calendar(timer):
    cal = ""
    for p in (os.path.join(_unit_dir(), timer), os.path.join(_unit_dir(), timer + ".d", "schedule.conf")):
        if os.path.exists(p):
            for ln in open(p):
                if ln.startswith("OnCalendar="):
                    cal = ln.strip().split("=", 1)[1] or cal
    return cal


def systemctl(args):
    log("systemctl", " ".join(args))
    st = os.environ.get("NETSTUB_STATE") or os.path.join(ROOT, "stub", "systemd")
    os.makedirs(st, exist_ok=True)
    cmd = args[0] if args else ""
    units = [a for a in args[1:] if not a.startswith("-")]
    if cmd == "is-active":
        print("active")
    elif cmd in ("enable", "disable"):
        for u in units:
            f = os.path.join(st, u)
            if cmd == "enable":
                open(f, "w").close()
            elif os.path.exists(f):
                os.remove(f)
    elif cmd == "start":
        for u in units:
            m = re.match(r"vpn-otp-(backup|logarchive)\.service$", u)
            if m:
                app = os.environ.get("NETSTUB_APP", ROOT + "/opt/vpn-otp")
                out = open(os.path.join(ROOT or "/srv/instsim", "job-%s.log" % m.group(1)), "a")
                subprocess.Popen(["python3", "-I", app + "/bin/vpn-otp-helper", "job", m.group(1)], stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    elif cmd == "show":
        u = units[0]
        if u.endswith(".timer"):
            on = os.path.exists(os.path.join(st, u))
            cal = _calendar(u)
            nxt = ""
            m = re.match(r"\*-\*-\* (\d\d):(\d\d)", cal or "")
            if m and on:
                n = datetime.datetime.now()
                t = n.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
                if t <= n:
                    t += datetime.timedelta(days=1)
                nxt = t.strftime("%a %Y-%m-%d %H:%M:%S KST")
            exists = os.path.exists(os.path.join(_unit_dir(), u)) or os.path.exists(os.path.join(_unit_dir(), u + ".d"))
            print("UnitFileState=%s" % (("enabled" if on else "disabled") if exists else ""))
            print("ActiveState=%s" % ("active" if on else "inactive"))
            print("NextElapseUSecRealtime=%s" % nxt)
            print("LastTriggerUSec=")
            print("TimersCalendar={ OnCalendar=%s ; next_elapse=%s }" % (cal, nxt) if cal else "TimersCalendar=")
        else:
            print("ActiveState=inactive\nResult=success\nExecMainStatus=0")
    return 0


if __name__ == "__main__":
    name = sys.argv[1]
    fn = {"rsync": rsync, "ssh": ssh, "ssh-keygen": keygen, "ssh-keyscan": keyscan, "journalctl": journalctl, "systemctl": systemctl}[name]
    sys.exit(fn(sys.argv[2:]) or 0)
