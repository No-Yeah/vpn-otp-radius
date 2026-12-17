"""백업과 로그 압축. 서버 도우미(root)가 돌린다. 일정은 systemd 타이머로 실제 등록한다.

1) 시스템·설정 백업 (하나로 묶음): 프로그램, /etc/vpn-otp, DB 사본, OTP 시크릿, VPN 계정 줄(passwd/shadow/group),
   FreeRADIUS·PAM·systemd·SSH 설정. 로그 폴더는 빈 폴더(이름·권한)만 넣고 안의 로그는 넣지 않는다.
   → 로컬(/var/backups/vpn-otp/system) + 백업 서버(rsync)
2) 로그 압축: 매일 00:00 에 어제 날짜의 로그를 전부 tar.gz 하나로 → 로컬(/var/backups/vpn-otp/logs/YYYY/MM) + 로그 서버(rsync)
   - VPN 인증·접속 기록: FreeRADIUS 가 날짜별 파일(auth-YYYYMMDD.log)로 쓰므로, 관리 웹이 다 읽은 뒤 압축하고 원본은 지운다.
   - FreeRADIUS 서버 기록(radius.log)·systemd journal(관리 웹·도우미·FreeRADIUS·백업)·설치 기록·백업 실행 기록: 그날 줄을 복사해 넣는다
     (원본은 OS 가 정한 보관 규칙 그대로).
   - 관리 웹 이력(DB): 웹 화면이 1~2년치를 바로 보여 줘야 하므로 압축하지 않는다. 그날 이력 사본만 같이 넣는다(DB 는 그대로).
DB 를 읽는 일은 관리 웹 계정(vpnotpweb)으로 따로 돌려, root 가 DB 파일을 건드리지 않게 한다.
"""
import datetime
import fcntl
import grp
import gzip
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

from . import config

CFG_FILE = os.path.join(config.ETC_DIR, "backup.json")
SSH_DIR = os.path.join(config.ETC_DIR, "backup_ssh")
KEY_FILE = os.path.join(SSH_DIR, "id_ed25519")
STATE_DIR = os.path.join(config.DATA_DIR, "backup")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
RUNS_FILE = os.path.join(STATE_DIR, "runs.jsonl")
SYSTEMD_DIR = config.p("/etc/systemd/system")
INSTALL_LOG = config.p("/var/log/vpn-otp-install.log")
JOURNAL_UNITS = ["vpn-otp-web", "vpn-otp-helper", "freeradius", "vpn-otp-backup", "vpn-otp-logarchive"]
TARGETS = ("backup", "logs")
TARGET_LABEL = {"backup": "백업 서버", "logs": "로그 서버"}
KIND_LABEL = {"backup": "시스템·설정 백업", "logarchive": "로그 압축"}
LOG_TIME = "00:00"
NAME_SYS = re.compile(r"^vpn-otp-system-[A-Za-z0-9._-]+-(\d{8})-(\d{6})\.tar\.gz$")
NAME_LOG = re.compile(r"^vpn-otp-logs-[A-Za-z0-9._-]+-(\d{4})-(\d{2})-(\d{2})\.tar\.gz$")
INGEST_WAIT = int(os.environ.get("VPNOTP_INGEST_WAIT", "600"))   # 관리 웹이 어제 기록을 다 읽을 때까지 기다리는 최대 초


def default_cfg():
    t = {"on": False, "mode": "ssh", "host": "", "port": 22, "user": "", "path": "", "module": ""}
    return {"local_dir": config.p("/var/backups/vpn-otp"), "sys_on": True, "sys_time": "01:30", "sys_keep": 14, "log_keep_days": 60,
            "targets": {"backup": dict(t), "logs": dict(t)}}


def load_cfg():
    c = default_cfg()
    try:
        with open(CFG_FILE) as fh:
            d = json.load(fh)
        for k in c:
            if k in d and k != "targets":
                c[k] = d[k]
        for t in TARGETS:
            c["targets"][t].update((d.get("targets") or {}).get(t) or {})
    except (OSError, ValueError):
        pass
    return c


def host_name():
    return re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())[:40] or "server"


def sys_dir(c):
    return os.path.join(c["local_dir"], "system")


def log_dir(c):
    return os.path.join(c["local_dir"], "logs")


def _now():
    return datetime.datetime.now()


def _ts(d=None):
    return (d or _now()).strftime("%Y-%m-%d %H:%M:%S")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024


def run(args, timeout=600, env=None, inp=None):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env, input=inp)
        return r.returncode, r.stdout or "", r.stderr or ""
    except FileNotFoundError:
        return 127, "", "%s 명령이 없습니다" % args[0]
    except subprocess.TimeoutExpired:
        return 124, "", "%s 가 %d초 안에 끝나지 않았습니다" % (args[0], timeout)


class JobError(Exception):
    def __init__(self, message, cause="", fix=""):
        super().__init__(message)
        self.message, self.cause, self.fix = message, cause, fix


# ---- 상태 파일 ---------------------------------------------------------------------------
def _ensure_state_dir():
    os.makedirs(STATE_DIR, exist_ok=True)
    os.chmod(STATE_DIR, 0o755)


def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(st):
    _ensure_state_dir()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE_FILE)


def add_run(rec):
    _ensure_state_dir()
    with open(RUNS_FILE, "a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.chmod(RUNS_FILE, 0o644)
    # 너무 길어지면 최근 2000건만
    try:
        if os.path.getsize(RUNS_FILE) > 4 * 1024 * 1024:
            with open(RUNS_FILE) as fh:
                lines = fh.readlines()[-2000:]
            with open(RUNS_FILE, "w") as fh:
                fh.writelines(lines)
    except OSError:
        pass


def recent_runs(n=50):
    try:
        with open(RUNS_FILE) as fh:
            lines = fh.readlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


# ---- DB 읽기 (관리 웹 계정으로) ------------------------------------------------------------
def _db_child(cmd, *args, timeout=600):
    """DB 를 vpnotpweb 계정으로 연 별도 프로세스에서 읽는다 (root 가 만든 -wal/-shm 파일이 생기지 않게)."""
    code = ("import sys,json;sys.path.insert(0,%r);from vpnotp import backup;"
            "print(json.dumps(backup.child(%r,*%r),ensure_ascii=False))") % (os.path.dirname(config.APP_DIR), cmd, list(args))
    kw = {}
    if os.geteuid() == 0:
        try:
            pw = pwd.getpwnam(config.SERVICE_USER)
            kw = {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": []}
        except KeyError:
            pass
    env = {k: v for k, v in os.environ.items() if k.startswith("VPNOTP_")}
    env["PATH"] = "/usr/bin:/bin"
    try:
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=timeout, env=env, cwd="/", **kw)
    except subprocess.TimeoutExpired:
        raise JobError("관리 웹 DB 를 읽지 못했습니다", "%d초 안에 끝나지 않음" % timeout, "서버 부하를 확인하세요")
    if r.returncode != 0:
        raise JobError("관리 웹 DB 를 읽지 못했습니다", (r.stderr or r.stdout).strip()[-300:], "systemctl status vpn-otp-web 와 DB 파일 권한을 확인하세요")
    return json.loads(r.stdout.strip().splitlines()[-1])


def child(cmd, *args):
    """vpnotpweb 계정으로 도는 쪽"""
    import sqlite3
    db = sqlite3.connect("file:%s?mode=ro" % config.DB_PATH, uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    if cmd == "ingest":
        return {r["path"]: {"inode": r["inode"], "pos": r["pos"]} for r in db.execute("SELECT * FROM ingest")}
    if cmd == "events":
        day, out = args
        nxt = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
        n = 0
        with open(out, "w") as fh:
            for r in db.execute("SELECT * FROM events WHERE ts >= ? AND ts < ? ORDER BY id", (day + " 00:00:00", nxt + " 00:00:00")):
                fh.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
                n += 1
        return {"n": n}
    if cmd == "snapshot":
        out = args[0]
        dst = sqlite3.connect(out)
        db.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        counts = {t: dst.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in ("accounts", "admins", "events", "depts")}
        dst.close()
        return {"integrity": ok, "counts": counts}
    raise ValueError(cmd)


WORK_DIR = os.path.join(STATE_DIR, "work")


def _child_dir(base=None):
    """vpnotpweb 이 쓸 수 있는 임시 폴더 (백업 폴더는 root 700 이라 관리 웹 계정이 못 들어가므로 /var/lib/vpn-otp/backup/work 아래)"""
    _ensure_state_dir()
    os.makedirs(WORK_DIR, exist_ok=True)
    os.chmod(WORK_DIR, 0o711)
    d = tempfile.mkdtemp(prefix="db-", dir=WORK_DIR)
    if os.geteuid() == 0:
        try:
            pw = pwd.getpwnam(config.SERVICE_USER)
            os.chown(d, pw.pw_uid, pw.pw_gid)
        except KeyError:
            pass
    os.chmod(d, 0o700)
    return d


# ---- 원격 (rsync) -----------------------------------------------------------------------
def known_hosts(t):
    return os.path.join(SSH_DIR, "known_hosts_%s" % t)


def pass_file(t):
    return os.path.join(SSH_DIR, "rsync_password_%s" % t)


def rsync_cmd(name, extra):
    """(명령, 원격 주소)"""
    c = load_cfg()["targets"][name]
    path = (c.get("path") or "").rstrip("/")
    if c.get("mode") == "daemon":
        dest = "rsync://%s%s:%d/%s%s/" % (c["user"] + "@" if c.get("user") else "", c["host"], int(c.get("port") or 873), c.get("module") or "",
                                          ("/" + path.lstrip("/")) if path else "")
        cmd = ["rsync", "--contimeout=10", "--timeout=120"] + (["--password-file=" + pass_file(name)] if os.path.exists(pass_file(name)) else [])
    else:
        # -F /dev/null: root 의 ~/.ssh/config 를 읽지 않음 (도우미는 ProtectHome 으로 /root 를 못 봄). 키·호스트 키는 이 서비스 것만 씀
        ssh = ("ssh -F /dev/null -i %s -p %d -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=%s -o ConnectTimeout=10 "
               "-o ServerAliveInterval=15 -o ServerAliveCountMax=4" % (KEY_FILE, int(c.get("port") or 22), known_hosts(name)))
        dest = "%s@%s:%s/" % (c["user"], c["host"], path)
        cmd = ["rsync", "--timeout=120", "-e", ssh]
    return cmd + extra, dest


def explain(err, name):
    """rsync·ssh 오류 문구 → (원인, 조치)"""
    e = err or ""
    who = TARGET_LABEL.get(name, name)
    table = [
        (r"Could not resolve hostname|Name or service not known|Temporary failure in name resolution", "%s 이름을 찾지 못했습니다 (DNS)" % who,
         "주소(호스트)가 맞는지, 이 서버의 DNS 설정을 확인하거나 IP 로 넣으세요"),
        (r"Connection refused", "%s가 연결을 거부했습니다 (포트가 닫힘)" % who, "포트 번호와 상대 서버의 sshd/rsync 서비스가 켜져 있는지 확인하세요"),
        (r"timed out|No route to host|Network is unreachable", "%s에 연결하지 못했습니다 (시간 초과)" % who,
         "두 서버 사이 방화벽에서 이 서버 → 상대 서버 포트가 열려 있는지 확인하세요"),
        (r"Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|No .* host key is known", "%s의 호스트 키가 등록된 키와 다르거나 아직 믿지 않았습니다" % who,
         "접속 테스트에서 지문을 상대 서버 관리자와 확인한 뒤 '이 호스트 키 믿기'를 누르세요. 서버를 새로 만든 게 아니면 가로채기를 의심하세요"),
        (r"Permission denied \(publickey|Permission denied, please try again", "%s가 이 서버의 SSH 키를 받아 주지 않았습니다" % who,
         "아래 '이 서버의 SSH 공개키'를 상대 서버 계정의 ~/.ssh/authorized_keys 에 넣으세요"),
        (r"@ERROR: auth failed", "%s의 rsync 계정·비밀번호가 맞지 않습니다" % who, "상대 서버 rsyncd.secrets 의 계정·비밀번호와 같게 넣으세요"),
        (r"@ERROR: Unknown module", "%s에 그런 rsync 모듈이 없습니다" % who, "상대 서버 rsyncd.conf 의 [모듈 이름]을 넣으세요"),
        (r"rsync: (command )?not found|rsync: not found|bash: rsync", "%s에 rsync 가 없습니다" % who, "상대 서버에 rsync 를 설치하세요 (apt install rsync)"),
        (r"No space left on device|Disk quota exceeded", "%s의 디스크가 가득 찼습니다" % who, "상대 서버의 공간을 늘리거나 오래된 파일을 정리하세요"),
        (r"change_dir .* failed|No such file or directory", "%s에 보관 폴더가 없습니다" % who, "상대 서버에 폴더를 만들고 이 계정에 쓰기 권한을 주세요"),
        (r"Permission denied", "%s의 보관 폴더에 쓸 권한이 없습니다" % who, "상대 서버 폴더의 소유자·권한을 이 계정으로 맞추세요"),
        (r"명령이 없습니다", "이 서버에 rsync 또는 ssh 가 없습니다", "apt install rsync openssh-client"),
    ]
    for rx, cause, fix in table:
        if re.search(rx, e):
            return cause, fix
    tail = " ".join(e.strip().splitlines()[-2:])[:300]
    return "%s 전송 실패: %s" % (who, tail or "원인 문구 없음"), "접속 테스트로 어느 단계에서 막히는지 확인하세요"


LIST_RX = re.compile(r"^([-dlcbps][-rwxsStT]{9})\s+([\d,.]+)\s+(\d{4}/\d{2}/\d{2})\s+(\d{2}:\d{2}:\d{2})\s+(.+)$")


def parse_list(out):
    items = []
    for ln in out.splitlines():
        m = LIST_RX.match(ln.strip())
        if not m:
            continue
        name = m.group(5)
        if name in (".", ".."):
            continue
        items.append({"name": name, "dir": m.group(1)[0] == "d", "size": int(re.sub(r"\D", "", m.group(2)) or 0),
                      "mtime": "%s %s" % (m.group(3).replace("/", "-"), m.group(4))})
    return items


def remote_list(name, sub=""):
    cmd, dest = rsync_cmd(name, ["--list-only", "-r"] if sub == "**" else ["--list-only"])
    code, out, err = run(cmd + [dest + (sub if sub not in ("", "**") else "")], timeout=120)
    if code != 0:
        cause, fix = explain(err, name)
        raise JobError("%s 파일 목록을 가져오지 못했습니다" % TARGET_LABEL[name], cause, fix)
    return parse_list(out)


def upload(name, files, rel_base=None):
    """files 를 원격으로 보낸다. rel_base 가 있으면 그 아래 경로(YYYY/MM)를 그대로 만든다."""
    if rel_base:
        srcs = [os.path.join(rel_base, ".", os.path.relpath(f, rel_base)) for f in files]
        extra = ["-a", "-R", "--chmod=D700,F600"]
    else:
        srcs, extra = files, ["-a", "--chmod=D700,F600"]
    cmd, dest = rsync_cmd(name, extra)
    code, out, err = run(cmd + srcs + [dest], timeout=3600)
    if code != 0:
        cause, fix = explain(err, name)
        raise JobError("%s로 보내지 못했습니다" % TARGET_LABEL[name], cause, fix)
    return True


def remote_df(name):
    """SSH 방식일 때만: 상대 서버 보관 폴더의 남은 공간 (rsync 전용 계정이면 None)"""
    c = load_cfg()["targets"][name]
    if c.get("mode") == "daemon":
        return None
    code, out, err = run(["ssh", "-F", "/dev/null", "-i", KEY_FILE, "-p", str(int(c.get("port") or 22)), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                          "-o", "StrictHostKeyChecking=yes",
                          "-o", "UserKnownHostsFile=" + known_hosts(name), "-o", "ConnectTimeout=10",
                          "%s@%s" % (c["user"], c["host"]), "df", "-Pk", c.get("path") or "."], timeout=60)
    if code != 0:
        return None
    lines = out.strip().splitlines()
    try:
        f = lines[-1].split()
        total, used, avail = int(f[1]) * 1024, int(f[2]) * 1024, int(f[3]) * 1024
        return {"total": total, "used": used, "free": avail, "pct": round(used * 100.0 / total, 1) if total else 0}
    except (IndexError, ValueError):
        return None


def ensure_key():
    os.makedirs(SSH_DIR, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    if not os.path.exists(KEY_FILE):
        code, out, err = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vpn-otp-backup@" + host_name(), "-f", KEY_FILE], timeout=60)
        if code != 0:
            raise JobError("SSH 키를 만들지 못했습니다", (err or out).strip()[:200], "apt install openssh-client")
    with open(KEY_FILE + ".pub") as fh:
        pub = fh.read().strip()
    code, out, err = run(["ssh-keygen", "-lf", KEY_FILE + ".pub"], timeout=30)
    return {"public": pub, "fingerprint": out.strip().split()[1] if code == 0 and len(out.split()) > 1 else ""}


def scan_hostkey(name):
    c = load_cfg()["targets"][name]
    code, out, err = run(["ssh-keyscan", "-T", "8", "-p", str(int(c.get("port") or 22)), "-t", "ed25519,ecdsa,rsa", c["host"]], timeout=40)
    keys = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
    if not keys:
        cause, fix = explain(err or "timed out", name)
        raise JobError("%s의 호스트 키를 읽지 못했습니다" % TARGET_LABEL[name], cause, fix)
    fps = []
    with tempfile.NamedTemporaryFile("w", delete=False) as tf:
        tf.write("\n".join(keys) + "\n")
    try:
        code, out2, _ = run(["ssh-keygen", "-lf", tf.name], timeout=30)
        fps = [ln for ln in out2.splitlines() if ln.strip()]
    finally:
        os.unlink(tf.name)
    return keys, fps


def trust_hostkey(name):
    keys, fps = scan_hostkey(name)
    os.makedirs(SSH_DIR, exist_ok=True)
    with open(known_hosts(name), "w") as fh:
        fh.write("\n".join(keys) + "\n")
    os.chmod(known_hosts(name), 0o600)
    return fps


def pinned(name):
    try:
        return os.path.getsize(known_hosts(name)) > 0
    except OSError:
        return False


def test_target(name):
    """접속 테스트: 이름 확인 → 포트 → (SSH) 호스트 키 → 로그인·목록 → 쓰기·지우기 → 용량. [(단계, 결과, 내용, 원인, 조치)]"""
    c = load_cfg()["targets"][name]
    steps = []

    def add(step, state, detail="", cause="", fix=""):
        steps.append({"step": step, "state": state, "detail": detail, "cause": cause, "fix": fix})
    if not c.get("host"):
        add("설정", "bad", "주소가 없습니다", "%s 주소를 넣지 않았습니다" % TARGET_LABEL[name], "주소·계정·폴더를 넣고 저장하세요")
        return steps
    port = int(c.get("port") or (873 if c.get("mode") == "daemon" else 22))
    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(c["host"], port, proto=socket.IPPROTO_TCP)})
        add("이름 확인", "good", ", ".join(addrs[:3]))
    except socket.gaierror as exc:
        add("이름 확인", "bad", str(exc), "%s 이름을 찾지 못했습니다 (DNS)" % TARGET_LABEL[name], "주소가 맞는지 확인하거나 IP 로 넣으세요")
        return steps
    t0 = time.time()
    try:
        socket.create_connection((c["host"], port), timeout=8).close()
        add("포트 연결", "good", "%s:%d · %d ms" % (c["host"], port, (time.time() - t0) * 1000))
    except OSError as exc:
        cause, fix = explain(str(exc) if "refused" in str(exc) else "timed out", name)
        add("포트 연결", "bad", "%s:%d · %s" % (c["host"], port, exc), cause, fix)
        return steps
    if c.get("mode") != "daemon":
        try:
            keys, fps = scan_hostkey(name)
            cur = open(known_hosts(name)).read() if pinned(name) else ""
            if not cur:
                add("호스트 키", "warn", " / ".join(fps), "아직 이 서버의 호스트 키를 믿지 않았습니다",
                    "지문을 상대 서버 관리자와 확인한 뒤 '이 호스트 키 믿기'를 누르세요 (ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub)")
                return steps
            if not any(k.split()[-1] in cur for k in keys):
                add("호스트 키", "bad", " / ".join(fps), "상대 서버의 호스트 키가 믿기로 한 키와 다릅니다",
                    "서버를 새로 만든 게 맞는지 상대 서버 관리자에게 확인한 뒤 '이 호스트 키 믿기'를 다시 누르세요. 아니면 가로채기를 의심하세요")
                return steps
            add("호스트 키", "good", "믿기로 한 키와 같음 · " + (fps[0] if fps else ""))
        except JobError as exc:
            add("호스트 키", "bad", "", exc.cause, exc.fix)
            return steps
    try:
        items = remote_list(name)
        add("로그인·폴더 열기", "good", "%s 파일·폴더 %d개" % (c.get("path") or "/", len(items)))
    except JobError as exc:
        add("로그인·폴더 열기", "bad", "", exc.cause, exc.fix)
        return steps
    tmpd = tempfile.mkdtemp(prefix="bt-")
    probe = ".vpn-otp-write-test-%d" % os.getpid()
    try:
        with open(os.path.join(tmpd, probe), "w") as fh:
            fh.write("vpn-otp write test %s\n" % _ts())
        upload(name, [os.path.join(tmpd, probe)])
        empty = os.path.join(tmpd, "empty")
        os.mkdir(empty)
        cmd, dest = rsync_cmd(name, ["-r", "--delete", "--include=" + probe, "--exclude=*"])
        code, out, err = run(cmd + [empty + "/", dest], timeout=120)
        add("쓰기·지우기", "good" if code == 0 else "warn", "시험 파일을 올리고 지움" if code == 0 else "올리기는 됐지만 시험 파일을 지우지 못함",
            "" if code == 0 else explain(err, name)[0], "" if code == 0 else "상대 서버 폴더에서 %s 를 지우세요" % probe)
    except JobError as exc:
        add("쓰기", "bad", "", exc.cause, exc.fix)
        return steps
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    df = remote_df(name)
    if df:
        add("용량", "bad" if df["pct"] >= 95 else "warn" if df["pct"] >= 85 else "good",
            "남은 공간 %s / 전체 %s (%.0f%% 사용)" % (human(df["free"]), human(df["total"]), df["pct"]),
            "상대 서버 공간이 얼마 남지 않았습니다" if df["pct"] >= 85 else "", "상대 서버의 오래된 파일을 정리하거나 공간을 늘리세요" if df["pct"] >= 85 else "")
    else:
        add("용량", "warn", "상대 서버 남은 공간을 알 수 없음", "rsync 전용 계정이거나 rsync 데몬이라 df 를 쓸 수 없습니다",
            "상대 서버에서 직접 확인하세요 (보낸 파일 크기 합은 파일 목록에 나옵니다)")
    return steps


# ---- 로컬 공간·목록 ----------------------------------------------------------------------
def local_space(path):
    p = path
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    try:
        u = shutil.disk_usage(p or "/")
    except OSError:
        return None
    return {"total": u.total, "used": u.used, "free": u.free, "pct": round(u.used * 100.0 / u.total, 1) if u.total else 0, "path": p}


def dir_size(path):
    n = 0
    for dp, dn, fn in os.walk(path):
        for f in fn:
            try:
                n += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return n


def local_list(kind):
    c = load_cfg()
    base = sys_dir(c) if kind == "system" else log_dir(c)
    rx = NAME_SYS if kind == "system" else NAME_LOG
    out = []
    for dp, dn, fn in os.walk(base):
        for f in fn:
            if rx.match(f):
                p = os.path.join(dp, f)
                st = os.stat(p)
                out.append({"name": f, "rel": os.path.relpath(p, base), "size": st.st_size, "mtime": _ts(datetime.datetime.fromtimestamp(st.st_mtime)),
                            "sha_ok": os.path.exists(p + ".sha256")})
    return sorted(out, key=lambda x: x["name"], reverse=True)


def verify_local(kind, name):
    """sha256 과 tar 목록을 다시 확인"""
    c = load_cfg()
    base = sys_dir(c) if kind == "system" else log_dir(c)
    for dp, dn, fn in os.walk(base):
        if name in fn:
            p = os.path.join(dp, name)
            want = ""
            try:
                with open(p + ".sha256") as fh:
                    want = fh.read().split()[0]
            except OSError:
                pass
            got = sha256(p)
            with tarfile.open(p, "r:gz") as tf:
                names = tf.getnames()
                man = json.load(tf.extractfile("MANIFEST.json")) if "MANIFEST.json" in names else {}
            return {"ok": (not want or want == got) and bool(man), "sha256": got, "sha_match": (want == got) if want else None, "members": len(names),
                    "manifest": man}
    raise JobError("파일이 없습니다", name, "목록을 새로 고치세요")


# ---- 시스템·설정 백업 ----------------------------------------------------------------------
def _vpn_users():
    try:
        vgid = grp.getgrnam(config.VPN_GROUP).gr_gid
    except KeyError:
        vgid = None
    names = {p.pw_name for p in pwd.getpwall() if vgid is not None and p.pw_gid == vgid}
    names.add(config.SERVICE_USER)
    return names


def account_lines():
    users = _vpn_users()
    groups = {config.VPN_GROUP, config.NOOTP_GROUP, config.HOLD_GROUP, config.EXPIRED_GROUP, config.SERVICE_USER}
    out = {}
    for f, key_groups in (("passwd", False), ("shadow", False), ("group", True), ("gshadow", True)):
        try:
            with open("/etc/" + f) as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        want = groups if key_groups else users
        out[f] = "\n".join(ln for ln in lines if ln.split(":", 1)[0] in want) + "\n"
    return out, len(users) - 1


def system_paths():
    fr = config.FR_DIR
    paths = [("/opt/vpn-otp", True, "프로그램"), ("/etc/vpn-otp", True, "설정·비밀값·인증서·백업 설정"), ("/etc/default/vpn-otp", False, "설치 값"),
             ("/var/lib/vpn-otp/otp", True, "OTP 시크릿")]
    out = [(config.p(a), r, n) for a, r, n in paths]
    out += [(os.path.join(fr, "sites-available", "vpn-otp"), False, "FreeRADIUS 가상 서버"), (os.path.join(fr, "mods-available", "vpn-otp-log"), False, "FreeRADIUS 기록 모듈"),
            (os.path.join(fr, "clients.conf"), False, "FreeRADIUS VPN 장비"), (config.PAM_FILE, False, "PAM (radiusd)")]
    for pat in ("vpn-otp-*.service", "vpn-otp-*.timer"):
        for pth in sorted(_glob(os.path.join(SYSTEMD_DIR, pat))):
            out.append((pth, False, "systemd"))
    for d in sorted(_glob(os.path.join(SYSTEMD_DIR, "vpn-otp-*.timer.d"))):
        out.append((d, True, "systemd 일정"))
    out += [(os.path.join(SYSTEMD_DIR, "freeradius.service.d", "vpn-otp.conf"), False, "systemd (FreeRADIUS)"),
            (config.p("/etc/ssh/sshd_config.d/60-vpn-otp.conf"), False, "SSH 막기"), (config.p("/etc/apparmor.d/local/usr.sbin.freeradius"), False, "AppArmor")]
    return out


def _glob(pat):
    import glob as g
    return g.glob(pat)


def log_skeleton(c):
    """로그 폴더는 빈 폴더(이름·소유자·권한)만"""
    return [config.RADLOG_DIR, os.path.dirname(config.FR_LOG), log_dir(c), STATE_DIR]


RESTORE_TXT = """vpn-otp 시스템·설정 백업 되살리기 (Ubuntu 26.04)

1. 같은 이름·IP 로 새 서버를 만들고 이 파일과 install.sh 가 든 zip 을 올린다.
2. sudo sh install.sh -y        (같은 판으로 설치해 패키지·그룹·서비스를 만든다)
3. sudo systemctl stop vpn-otp-web vpn-otp-helper freeradius
4. sudo tar -xzpf <이 파일> -C / --exclude=MANIFEST.json --exclude=RESTORE.txt --exclude='accounts/*'
5. VPN 계정 줄 넣기: accounts/passwd·shadow·group·gshadow 의 줄을 /etc 의 같은 파일에 넣는다
   (이미 있는 같은 이름의 줄은 지우고 넣는다. vipw / vigr 로 넣으면 안전하다).
6. sudo systemctl start vpn-otp-helper vpn-otp-web freeradius && sudo vpn-otp-ctl apply && sudo vpn-otp-ctl selftest
로그는 이 백업에 없다 (빈 폴더만 있음). 로그는 로그 서버(또는 /var/backups/vpn-otp/logs)의 날짜별 tar.gz 에 있다.
"""


def _add_file(tf, path, arc, manifest, recursive):
    if not os.path.lexists(path):
        manifest["missing"].append(arc)
        return
    if os.path.isdir(path) and not os.path.islink(path):
        tf.add(path, arcname=arc, recursive=False)
        if recursive:
            for nm in sorted(os.listdir(path)):
                if nm in ("__pycache__",) or nm.endswith((".pyc", ".tmp")):
                    continue
                _add_file(tf, os.path.join(path, nm), arc + "/" + nm, manifest, True)
        return
    tf.add(path, arcname=arc, recursive=False)
    if os.path.isfile(path) and not os.path.islink(path):
        st = os.stat(path)
        manifest["files"].append({"path": "/" + arc, "size": st.st_size, "sha256": sha256(path)})


def _arc(path):
    return (path[len(config.ROOT):] if config.ROOT and path.startswith(config.ROOT) else path).lstrip("/")


def _add_bytes(tf, arc, data, manifest, mode=0o600):
    ti = tarfile.TarInfo(arc)
    ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
    tf.addfile(ti, io.BytesIO(data))
    manifest["files"].append({"path": "/" + arc, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})


def preflight(c, need_bytes, kind, steps):
    sp = local_space(c["local_dir"])
    if sp:
        state = "bad" if sp["free"] < need_bytes * 2 + 50 * 1024 * 1024 else "warn" if sp["pct"] >= 90 else "good"
        steps.append({"step": "로컬 용량", "state": state, "detail": "%s 남음 / 전체 %s (%.0f%% 사용) · 이번에 필요한 공간 약 %s" % (
            human(sp["free"]), human(sp["total"]), sp["pct"], human(need_bytes)),
            "cause": "백업 위치 디스크 공간이 모자랍니다" if state == "bad" else "백업 위치 디스크가 90% 넘게 찼습니다" if state == "warn" else "",
            "fix": "오래된 백업을 지우거나(보관 개수·일수 줄이기) 디스크를 늘리세요" if state != "good" else ""})
        if state == "bad":
            raise JobError("로컬 디스크 공간이 모자라 멈췄습니다", "남은 공간 %s, 필요한 공간 약 %s" % (human(sp["free"]), human(need_bytes * 2)),
                           "설정 > 백업에서 보관 개수·일수를 줄이거나 %s 디스크를 늘리세요" % sp["path"])
    return sp


def remote_check(name, steps):
    """작업 전 원격 점검 (빠른 판): 목록 열기 + 용량"""
    t = load_cfg()["targets"][name]
    if not t.get("on"):
        return False
    try:
        remote_list(name)
        df = remote_df(name)
        steps.append({"step": "%s 접속" % TARGET_LABEL[name], "state": "warn" if df and df["pct"] >= 90 else "good",
                      "detail": "%s:%s" % (t["host"], t.get("path") or "/") + (" · 남은 공간 %s (%.0f%% 사용)" % (human(df["free"]), df["pct"]) if df else ""),
                      "cause": "상대 서버 공간이 얼마 남지 않았습니다" if df and df["pct"] >= 90 else "", "fix": "상대 서버 공간을 늘리세요" if df and df["pct"] >= 90 else ""})
        return True
    except JobError as exc:
        steps.append({"step": "%s 접속" % TARGET_LABEL[name], "state": "bad", "detail": t["host"], "cause": exc.cause, "fix": exc.fix})
        return False


def _verify_remote(name, local_paths, recursive=False):
    """올린 파일 크기를 원격 목록과 비교. 다른 파일 이름 목록"""
    remote = {os.path.basename(i["name"]): i["size"] for i in remote_list(name, "**" if recursive else "")}
    return [os.path.basename(p) for p in local_paths if remote.get(os.path.basename(p)) != os.path.getsize(p)]


def backup_job(steps, files):
    c = load_cfg()
    st = load_state()
    out_dir = sys_dir(c)
    os.makedirs(out_dir, exist_ok=True)
    os.chmod(c["local_dir"], 0o700)
    os.chmod(out_dir, 0o700)
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    name = "vpn-otp-system-%s-%s.tar.gz" % (host_name(), stamp)
    tmp_root = tempfile.mkdtemp(prefix=".work-", dir=out_dir)
    cd = None
    try:
        dbsize = os.path.getsize(config.DB_PATH) if os.path.exists(config.DB_PATH) else 0
        preflight(c, dbsize + dir_size(config.p("/opt/vpn-otp")) + 10 * 1024 * 1024, "backup", steps)
        remote_ok = remote_check("backup", steps)
        cd = _child_dir()
        snap = os.path.join(cd, "vpn-otp.db")
        info = _db_child("snapshot", snap)
        if info["integrity"] != "ok":
            raise JobError("DB 사본 검사에서 문제를 찾았습니다", "integrity_check: %s" % info["integrity"], "vpn-otp-ctl verify-log 로 확인하세요")
        steps.append({"step": "DB 사본", "state": "good", "detail": "계정 %(accounts)d · 관리자 %(admins)d · 기록 %(events)d · 부서 %(depts)d (일관된 사본, 검사 ok)" % info["counts"]})
        manifest = {"kind": "vpn-otp 시스템·설정 백업", "version": config.VERSION, "host": host_name(), "created": _ts(), "files": [], "missing": [],
                    "empty_dirs": [], "db": info, "note": "로그 폴더는 빈 폴더만 넣었습니다. 로그는 날짜별 로그 압축 파일에 있습니다."}
        tmp = os.path.join(tmp_root, name)
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tf:
            for path, rec, label in system_paths():
                _add_file(tf, path, _arc(path), manifest, rec)
            _add_file(tf, snap, _arc(config.DB_PATH), manifest, False)
            acc, n_users = account_lines()
            for f, data in acc.items():
                _add_bytes(tf, "accounts/%s.vpnotp" % f, data.encode(), manifest)
            for d in log_skeleton(c):
                if os.path.isdir(d):
                    tf.add(d, arcname=_arc(d), recursive=False)
                    manifest["empty_dirs"].append("/" + _arc(d))
            _add_bytes(tf, "RESTORE.txt", RESTORE_TXT.encode(), manifest, 0o644)
            man = json.dumps(manifest, ensure_ascii=False, indent=1).encode()
            ti = tarfile.TarInfo("MANIFEST.json")
            ti.size, ti.mode, ti.mtime = len(man), 0o644, int(time.time())
            tf.addfile(ti, io.BytesIO(man))
        with tarfile.open(tmp, "r:gz") as tf:
            tf.getnames()
        final = os.path.join(out_dir, name)
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
        digest = sha256(final)
        with open(final + ".sha256", "w") as fh:
            fh.write("%s  %s\n" % (digest, name))
        os.chmod(final + ".sha256", 0o600)
        size = os.path.getsize(final)
        steps.append({"step": "로컬 저장", "state": "good", "detail": "%s · %s · 파일 %d개 · VPN 계정 %d개 · 빈 로그 폴더 %d개 · 압축 검사 ok" % (
            name, human(size), len(manifest["files"]), n_users, len(manifest["empty_dirs"]))})
        files.append({"name": name, "size": size, "sha256": digest, "where": ["local"]})
        keep = int(c.get("sys_keep") or 14)
        olds = sorted([f for f in os.listdir(out_dir) if NAME_SYS.match(f)], reverse=True)[keep:]
        for f in olds:
            for x in (f, f + ".sha256"):
                try:
                    os.remove(os.path.join(out_dir, x))
                except OSError:
                    pass
        if olds:
            steps.append({"step": "오래된 로컬 백업 정리", "state": "good", "detail": "%d개 지움 (최근 %d개 보관)" % (len(olds), keep)})
        uploaded = set(st.get("uploaded", {}).get("backup", []))
        pending = [f for f in sorted(os.listdir(out_dir)) if NAME_SYS.match(f) and f not in uploaded]
        if c["targets"]["backup"].get("on"):
            if remote_ok:
                try:
                    paths = [os.path.join(out_dir, f) for f in pending]
                    upload("backup", paths + [p + ".sha256" for p in paths if os.path.exists(p + ".sha256")])
                    bad = _verify_remote("backup", paths)
                    if bad:
                        raise JobError("백업 서버에 올린 파일 크기가 다릅니다", ", ".join(bad), "접속 테스트 후 다시 실행하세요")
                    uploaded |= set(pending)
                    files[0]["where"].append("backup")
                    steps.append({"step": "백업 서버로 보냄", "state": "good", "detail": "%d개 (이번 것%s) · 크기 확인 ok" % (
                        len(pending), " + 전에 못 보낸 것 %d개" % (len(pending) - 1) if len(pending) > 1 else "")})
                except JobError as exc:
                    steps.append({"step": "백업 서버로 보냄", "state": "bad", "detail": "%d개 못 보냄 (다음 실행 때 다시)" % len(pending), "cause": exc.cause, "fix": exc.fix})
            else:
                steps.append({"step": "백업 서버로 보냄", "state": "bad", "detail": "%d개 못 보냄 (다음 실행 때 다시)" % len(pending),
                              "cause": "백업 서버에 연결하지 못했습니다", "fix": "설정 > 백업 > 접속 테스트로 원인을 확인하세요"})
        have = {f for f in os.listdir(out_dir) if NAME_SYS.match(f)}
        st.setdefault("uploaded", {})["backup"] = sorted(uploaded & have)
        st.setdefault("pending", {})["backup"] = len(have - uploaded) if c["targets"]["backup"].get("on") else 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
        if cd:
            shutil.rmtree(cd, ignore_errors=True)
        save_state(st)


# ---- 로그 압축 ---------------------------------------------------------------------------
FR_TS = re.compile(r"^(?:[A-Z][a-z]{2}) ([A-Z][a-z]{2})\s+(\d{1,2}) (\d{2}):(\d{2}):(\d{2}) (\d{4})")
MON = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def radlog_files(prefix):
    """[(날짜 'YYYY-MM-DD' 또는 None, 경로)]. None 은 옛 이름 파일(auth.log, 예전 logrotate 가 만든 auth.log.1, auth.log.2.gz …)"""
    out = []
    try:
        names = os.listdir(config.RADLOG_DIR)
    except OSError:
        return out
    for n in sorted(names):
        m = re.fullmatch(re.escape(prefix) + r"-(\d{4})(\d{2})(\d{2})\.log", n)
        if m:
            out.append(("%s-%s-%s" % m.groups(), os.path.join(config.RADLOG_DIR, n)))
        elif re.fullmatch(re.escape(prefix) + r"\.log(\.\d+(\.gz)?)?", n):
            out.append((None, os.path.join(config.RADLOG_DIR, n)))
    return out


def _open_text(path):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def _lines_of_day_tsv(path, day):
    """옛 이름 파일에서 그날 줄만 (줄 첫 칸이 'YYYY-MM-DD HH:MM:SS')"""
    try:
        with _open_text(path) as fh:
            return "".join(ln for ln in fh if ln.startswith(day))
    except (OSError, EOFError):
        return ""


def _days_in_tsv(path):
    days = set()
    try:
        with _open_text(path) as fh:
            for ln in fh:
                if re.match(r"\d{4}-\d{2}-\d{2} ", ln):
                    days.add(ln[:10])
    except (OSError, EOFError):
        pass
    return days


def _legacy_done(path):
    """옛 logrotate 가 돌려 놓은 파일(auth.log.1, .gz)은 관리 웹이 이미 읽은 것"""
    return not path.endswith(".log")


def fr_log_day(day):
    """FreeRADIUS 서버 기록(radius.log, 돌려 놓은 .1, .N.gz)에서 그날 줄. 시각 없는 이어진 줄은 앞 줄을 따른다.
    마지막으로 쓴 시각(mtime)이 그날 0시 이후인 파일 중 가장 오래된 것 두 개만 읽는다."""
    d = datetime.date.fromisoformat(day)
    start = time.mktime(d.timetuple())
    cands = []
    for path in _glob(config.FR_LOG + "*"):
        if re.fullmatch(re.escape(config.FR_LOG) + r"(\.\d+(\.gz)?)?", path):
            try:
                mt = os.path.getmtime(path)
            except OSError:
                continue
            if mt >= start:
                cands.append((mt, path))
    chunks = []
    for mt, path in sorted(cands)[:2]:
        keep = False
        try:
            with _open_text(path) as fh:
                for ln in fh:
                    m = FR_TS.match(ln)
                    if m:
                        try:
                            keep = datetime.date(int(m.group(6)), MON[m.group(1)], int(m.group(2))) == d
                        except (KeyError, ValueError):
                            keep = False
                    if keep:
                        chunks.append(ln)
        except (OSError, EOFError):
            continue
    return "".join(chunks)


def journal_day(unit, day):
    nxt = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
    code, out, err = run(["journalctl", "--no-pager", "-q", "-o", "short-iso", "-u", unit + ".service", "--since", day + " 00:00:00",
                          "--until", nxt + " 00:00:00"], timeout=300)
    if code != 0 and not out:
        return None, (err or "").strip()[:200]
    return out, ""


def runs_of_day(day):
    try:
        with open(RUNS_FILE, encoding="utf-8") as fh:
            return "".join(ln for ln in fh if ('"start": "%s' % day) in ln)
    except OSError:
        return ""


def archive_path(c, day):
    return os.path.join(log_dir(c), day[:4], day[5:7], "vpn-otp-logs-%s-%s.tar.gz" % (host_name(), day))


def days_to_archive(c, today):
    """압축할 날: 어제 + 아직 압축하지 않은 날(날짜 파일·옛 파일에 남은 날). 오늘은 아직 안 끝났으므로 빼고, 이미 압축 파일이 있으면 뺀다."""
    days = {(today - datetime.timedelta(days=1)).isoformat()}
    for prefix in ("auth", "acct"):
        for d, path in radlog_files(prefix):
            if d:
                days.add(d)
            else:
                days |= _days_in_tsv(path)
    return sorted(d for d in days if d < today.isoformat() and not os.path.exists(archive_path(c, d)))


def wait_ingested(paths, deadline):
    """관리 웹이 이 파일들을 끝까지 읽었는지 확인하고, 아니면 deadline 까지 5초마다 다시 본다. 다 읽은 경로 집합"""
    while True:
        try:
            ing = _db_child("ingest")
        except JobError:
            ing = {}
        done = set()
        for p in paths:
            try:
                s = os.stat(p)
            except OSError:
                done.add(p)
                continue
            r = ing.get(p)
            if _legacy_done(p) or (r and r["inode"] == s.st_ino and r["pos"] >= s.st_size):
                done.add(p)
        if done >= set(paths) or time.time() >= deadline:
            return done
        time.sleep(5)


def _tar_text(tf, arc, txt, man):
    data = txt.encode("utf-8")
    ti = tarfile.TarInfo(arc)
    ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
    tf.addfile(ti, io.BytesIO(data))
    man["files"].append({"path": arc, "size": len(data), "lines": txt.count("\n"), "sha256": hashlib.sha256(data).hexdigest()})


def archive_day(c, day, tmp_root, steps):
    """그날 로그를 tar.gz 하나로. (경로, 크기, sha256, 줄 수 dict, {원본 경로: 읽은 크기})"""
    members, counts, raw = [], {}, {}
    for prefix in ("auth", "acct"):
        parts = []
        for d, path in radlog_files(prefix):
            if d == day:
                with open(path, "rb") as fh:
                    data = fh.read()
                raw[path] = len(data)
                parts.append(data.decode("utf-8", "replace"))
            elif d is None:
                parts.append(_lines_of_day_tsv(path, day))
        txt = "".join(parts)
        members.append(("radius/%s-%s.log" % (prefix, day), txt))
        counts["VPN %s" % ("인증 기록" if prefix == "auth" else "접속·종료 기록")] = txt.count("\n")
    fr = fr_log_day(day)
    members.append(("freeradius/radius-%s.log" % day, fr))
    counts["FreeRADIUS 서버 기록"] = fr.count("\n")
    jnote = []
    for u in JOURNAL_UNITS:
        out, err = journal_day(u, day)
        if out is None:
            jnote.append("%s: %s" % (u, err or "journal 없음"))
            out = ""
        members.append(("journal/%s-%s.log" % (u, day), out))
        counts["journal %s" % u] = out.count("\n")
    members.append(("jobs/backup-runs-%s.jsonl" % day, runs_of_day(day)))
    counts["백업 실행 기록"] = members[-1][1].count("\n")
    if os.path.exists(INSTALL_LOG) and datetime.date.fromtimestamp(os.path.getmtime(INSTALL_LOG)).isoformat() == day:
        with open(INSTALL_LOG, encoding="utf-8", errors="replace") as fh:
            members.append(("install/vpn-otp-install.log", fh.read()))
        counts["설치 기록"] = members[-1][1].count("\n")
    cd = _child_dir()
    try:
        ev_path = os.path.join(cd, "events.jsonl")
        n_ev = _db_child("events", day, ev_path)["n"]
        with open(ev_path, encoding="utf-8") as fh:
            members.append(("web-history/events-%s.jsonl" % day, fh.read()))
        counts["관리 웹 이력 사본"] = n_ev
    except JobError as exc:
        steps.append({"step": "관리 웹 이력 사본 (%s)" % day, "state": "warn", "detail": "이 날 압축에는 관리 웹 이력 사본이 빠짐", "cause": exc.cause, "fix": exc.fix})
    finally:
        shutil.rmtree(cd, ignore_errors=True)
    man = {"kind": "vpn-otp 로그 (하루)", "day": day, "host": host_name(), "created": _ts(), "version": config.VERSION, "counts": counts,
           "files": [], "journal_note": jnote,
           "note": "관리 웹 이력은 DB 원본을 그대로 두고(웹 화면이 1~2년치를 보여 줌) 그날 사본만 넣었습니다. "
                   "FreeRADIUS 서버 기록·journal 은 원본을 OS 보관 규칙대로 두고 그날 줄을 복사했습니다. "
                   "VPN 인증·접속 기록(radius/)은 날짜별 원본 파일을 넣고 서버에서는 지웠습니다."}
    out = archive_path(c, day)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    for dd in (log_dir(c), os.path.dirname(os.path.dirname(out)), os.path.dirname(out)):
        os.chmod(dd, 0o700)
    tmp = os.path.join(tmp_root, os.path.basename(out))
    with tarfile.open(tmp, "w:gz", compresslevel=9) as tf:
        for arc, txt in members:
            _tar_text(tf, arc, txt, man)
        data = json.dumps(man, ensure_ascii=False, indent=1).encode()
        ti = tarfile.TarInfo("MANIFEST.json")
        ti.size, ti.mode, ti.mtime = len(data), 0o644, int(time.time())
        tf.addfile(ti, io.BytesIO(data))
    with tarfile.open(tmp, "r:gz") as tf:
        tf.getnames()
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    digest = sha256(out)
    with open(out + ".sha256", "w") as fh:
        fh.write("%s  %s\n" % (digest, os.path.basename(out)))
    os.chmod(out + ".sha256", 0o600)
    return out, os.path.getsize(out), digest, counts, raw


def logarchive_job(steps, files, today=None):
    c = load_cfg()
    st = load_state()
    today = today or datetime.date.today()
    tday = today.isoformat()
    base = log_dir(c)
    os.makedirs(base, exist_ok=True)
    os.chmod(c["local_dir"], 0o700)
    os.chmod(base, 0o700)
    tmp_root = tempfile.mkdtemp(prefix=".work-", dir=base)
    try:
        days = days_to_archive(c, today)
        raw_all = [p for pre in ("auth", "acct") for d, p in radlog_files(pre) if d is None or d < tday]
        need = sum(os.path.getsize(p) for p in raw_all if os.path.exists(p)) + 20 * 1024 * 1024
        preflight(c, need, "logarchive", steps)
        remote_ok = remote_check("logs", steps)
        # 관리 웹이 어제까지의 VPN 기록을 다 읽을 때까지 기다린다 (최대 INGEST_WAIT 초). 다 못 읽은 원본은 지우지 않는다.
        done = wait_ingested(raw_all, time.time() + INGEST_WAIT) if raw_all else set()
        read_sizes = {}
        for day in days:
            path, size, digest, counts, raw = archive_day(c, day, tmp_root, steps)
            read_sizes.update(raw)
            files.append({"name": os.path.basename(path), "size": size, "sha256": digest, "where": ["local"], "day": day})
            steps.append({"step": "%s 압축" % day, "state": "good", "detail": "%s · %s · %s" % (
                os.path.basename(path), human(size), ", ".join("%s %d" % (k, v) for k, v in counts.items() if v) or "그날 기록 없음 (빈 압축)")})
        if not days:
            steps.append({"step": "압축", "state": "good", "detail": "새로 압축할 날 없음 (이미 압축됨)"})
        # 원본 정리: 압축 파일이 있고, 관리 웹이 끝까지 읽었고, 압축한 뒤 늘지 않은 날짜 파일만 지운다
        removed, kept = [], []
        for pre in ("auth", "acct"):
            for d, p in radlog_files(pre):
                if d and d < tday and os.path.exists(archive_path(c, d)):
                    grown = p in read_sizes and os.path.getsize(p) != read_sizes[p]
                    (removed if p in done and not grown else kept).append(p)
                elif d is None:
                    left = {x for x in _days_in_tsv(p) if not os.path.exists(archive_path(c, x))}
                    mtime_day = datetime.date.fromtimestamp(os.path.getmtime(p))
                    if not left and p in done and mtime_day < today:
                        removed.append(p)
        really = []
        for p in removed:
            try:
                os.remove(p)
                really.append(p)
            except OSError:
                kept.append(p)
        if really:
            steps.append({"step": "압축한 원본 지움", "state": "good", "detail": ", ".join(os.path.basename(p) for p in really)})
        if kept:
            steps.append({"step": "원본 남김", "state": "warn", "detail": ", ".join(os.path.basename(p) for p in kept),
                          "cause": "관리 웹이 아직 끝까지 읽지 않았거나 압축 뒤에 줄이 늘어 원본을 지우지 않았습니다 (압축 파일은 만들었음)",
                          "fix": "systemctl status vpn-otp-web 를 확인하세요. 다음 실행 때 다시 정리합니다"})
        # 원격 (로그 서버)
        uploaded = set(st.get("uploaded", {}).get("logs", []))
        local = local_list("logs")
        pending = [x for x in local if x["name"] not in uploaded]
        on = c["targets"]["logs"].get("on")
        if on and pending:
            if remote_ok:
                try:
                    paths = [os.path.join(base, x["rel"]) for x in pending]
                    upload("logs", paths + [p + ".sha256" for p in paths if os.path.exists(p + ".sha256")], rel_base=base)
                    bad = _verify_remote("logs", paths, recursive=True)
                    if bad:
                        raise JobError("로그 서버에 올린 파일 크기가 다릅니다", ", ".join(bad[:5]), "접속 테스트 후 다시 실행하세요")
                    uploaded |= {x["name"] for x in pending}
                    for f in files:
                        f["where"].append("logs")
                    steps.append({"step": "로그 서버로 보냄", "state": "good", "detail": "%d개 (%s%s) · 크기 확인 ok" % (
                        len(pending), ", ".join(NAME_LOG.match(x["name"]).group(0)[-21:-7] for x in pending[:3]), " …" if len(pending) > 3 else "")})
                except JobError as exc:
                    steps.append({"step": "로그 서버로 보냄", "state": "bad", "detail": "%d개 못 보냄 (다음 실행 때 다시)" % len(pending), "cause": exc.cause, "fix": exc.fix})
            else:
                steps.append({"step": "로그 서버로 보냄", "state": "bad", "detail": "%d개 못 보냄 (다음 실행 때 다시)" % len(pending),
                              "cause": "로그 서버에 연결하지 못했습니다", "fix": "설정 > 백업 > 접속 테스트로 원인을 확인하세요"})
        # 로컬 보관 기간 (로그 서버가 켜져 있으면 보내기 전에는 지우지 않음)
        keep = int(c.get("log_keep_days") or 60)
        cut = (today - datetime.timedelta(days=keep)).isoformat()
        gone, held = [], []
        for x in local:
            day = "%s-%s-%s" % NAME_LOG.match(x["name"]).groups()
            if day < cut:
                if on and x["name"] not in uploaded:
                    held.append(x["name"])
                    continue
                for y in (x["rel"], x["rel"] + ".sha256"):
                    try:
                        os.remove(os.path.join(base, y))
                    except OSError:
                        pass
                gone.append(day)
        if gone:
            steps.append({"step": "오래된 로컬 압축 정리", "state": "good", "detail": "%d일치 지움 (%d일 보관)" % (len(gone), keep)})
        if held:
            steps.append({"step": "오래된 로컬 압축 남김", "state": "warn", "detail": "%d개" % len(held), "cause": "로그 서버로 아직 못 보낸 파일이라 지우지 않았습니다",
                          "fix": "로그 서버 접속을 고치면 다음 실행 때 보내고 정리합니다"})
        have = {x["name"] for x in local_list("logs")}
        st.setdefault("uploaded", {})["logs"] = sorted(uploaded & have)
        st.setdefault("pending", {})["logs"] = len(have - uploaded) if on else 0
        st["archived_days"] = sorted(set(st.get("archived_days", [])) | {"%s-%s-%s" % NAME_LOG.match(n).groups() for n in have} |
                                     {f["day"] for f in files})[-400:]
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
        save_state(st)


# ---- 실행 (systemd 서비스가 부름) ----------------------------------------------------------
def manual_flag(kind):
    return os.path.join(STATE_DIR, ".manual-%s" % kind)


def job(kind, trigger="schedule", actor=""):
    _ensure_state_dir()
    lock = open(os.path.join(STATE_DIR, ".%s.lock" % kind), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return {"kind": kind, "level": "skip", "message": "이미 돌고 있어 이번 실행은 건너뜀"}
    try:
        flag = manual_flag(kind)
        if os.path.exists(flag):
            try:
                with open(flag) as fh:
                    actor = fh.read().strip()[:64] or actor
            except OSError:
                pass
            os.remove(flag)
            trigger = "manual"
        start_t = _now()
        rec = {"id": start_t.strftime("%Y%m%d%H%M%S%f") + "-" + kind, "kind": kind, "trigger": trigger, "start": _ts(start_t),
               "actor": actor or ("자동 (일정)" if trigger == "schedule" else "")}
        st = load_state()
        st.setdefault("running", {})[kind] = rec["start"]
        save_state(st)
        steps, files = [], []
        try:
            (backup_job if kind == "backup" else logarchive_job)(steps, files)
            bad = [s for s in steps if s["state"] == "bad"]
            warn = [s for s in steps if s["state"] == "warn"]
            rec["level"] = "fail" if bad else "warn" if warn else "ok"
            first = (bad or warn or [None])[0]
            if first:
                rec.update(message=first["step"] + ": " + (first.get("cause") or first.get("detail") or ""), cause=first.get("cause", ""), fix=first.get("fix", ""))
        except JobError as exc:
            rec.update(level="fail", message=exc.message, cause=exc.cause, fix=exc.fix)
        except Exception as exc:  # 예상 못 한 오류도 기록과 대시보드에 남긴다
            rec.update(level="fail", message="%s 중 오류" % KIND_LABEL[kind], cause="%s: %s" % (type(exc).__name__, exc),
                       fix="journalctl -u vpn-otp-%s 를 확인하세요" % kind)
        rec.update(steps=steps, files=files)
        end = _now()
        rec["end"] = _ts(end)
        rec["seconds"] = int((end - start_t).total_seconds())
        add_run(rec)
        st = load_state()
        st.get("running", {}).pop(kind, None)
        st.setdefault("last", {})[kind] = {k: rec.get(k) for k in ("id", "start", "end", "level", "message", "cause", "fix", "trigger", "actor")}
        if rec["level"] != "fail":
            st.setdefault("last_ok", {})[kind] = rec["end"]
        sp = local_space(load_cfg()["local_dir"])
        if sp:
            st["disk"] = dict(sp, checked=rec["end"])
        save_state(st)
        print(json.dumps({k: rec.get(k) for k in ("kind", "level", "message", "cause")}, ensure_ascii=False), flush=True)
        return rec
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def job_cli(argv):
    kind = argv[0] if argv else ""
    if kind not in KIND_LABEL:
        print("사용법: vpn-otp-helper job backup|logarchive", file=sys.stderr)
        return 2
    rec = job(kind)
    return 0 if rec.get("level") in ("ok", "warn", "skip") else 1



# ---- 일정 (systemd 타이머) --------------------------------------------------------------
def timer_dropin(kind):
    return os.path.join(SYSTEMD_DIR, "vpn-otp-%s.timer.d" % kind, "schedule.conf")


def write_schedule(c):
    """시스템 백업 시각·켜기/끄기를 systemd 타이머에 실제로 등록. 로그 압축은 매일 00:00 고정."""
    changed = []
    for kind, on, at in (("backup", c.get("sys_on"), c.get("sys_time") or "01:30"), ("logarchive", True, LOG_TIME)):
        path = timer_dropin(kind)
        want = "# vpn-otp 관리 웹이 쓴 일정 (웹에서 바꾸면 다시 씀)\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* %s:00\nPersistent=true\nAccuracySec=1s\n" % at
        cur = open(path).read() if os.path.exists(path) else ""
        if cur != want:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.chmod(os.path.dirname(path), 0o755)
            with open(path, "w") as fh:
                fh.write(want)
            os.chmod(path, 0o644)
            changed.append(kind)
    msgs = []
    rc, out, err = run(["systemctl", "daemon-reload"], timeout=60)
    if rc != 0:
        msgs.append("daemon-reload: " + (err or out).strip()[:200])
    for kind, on in (("backup", c.get("sys_on")), ("logarchive", True)):
        unit = "vpn-otp-%s.timer" % kind
        rc, out, err = run(["systemctl", "enable", "--now", unit] if on else ["systemctl", "disable", "--now", unit], timeout=60)
        if rc != 0:
            msgs.append("%s: %s" % (unit, (err or out).strip()[:200]))
        elif kind in changed and on:
            run(["systemctl", "restart", unit], timeout=60)
    return changed, msgs


def timers():
    out = {}
    for kind in ("backup", "logarchive"):
        unit = "vpn-otp-%s.timer" % kind
        rc, txt, err = run(["systemctl", "show", unit, "--no-pager", "-p", "UnitFileState", "-p", "ActiveState", "-p", "NextElapseUSecRealtime",
                            "-p", "LastTriggerUSec", "-p", "TimersCalendar"], timeout=30)
        d = {}
        for ln in txt.splitlines():
            k, _, v = ln.partition("=")
            d[k] = v
        rc2, txt2, _ = run(["systemctl", "show", "vpn-otp-%s.service" % kind, "--no-pager", "-p", "ActiveState", "-p", "Result", "-p", "ExecMainStatus"], timeout=30)
        s = dict(ln.partition("=")[::2] for ln in txt2.splitlines() if "=" in ln)
        cal = re.search(r"OnCalendar=([^;]+?)\s*;", d.get("TimersCalendar", ""))
        out[kind] = {"enabled": d.get("UnitFileState", ""), "active": d.get("ActiveState", ""), "next": d.get("NextElapseUSecRealtime", ""),
                     "last": d.get("LastTriggerUSec", ""), "calendar": cal.group(1) if cal else d.get("TimersCalendar", ""),
                     "service": s.get("ActiveState", ""), "result": s.get("Result", ""), "ok": rc == 0, "error": (err or "").strip()[:200]}
    return out


def start(kind, actor=""):
    """'지금 실행': systemd 서비스로 돌린다 (웹·도우미가 기다리지 않음). 누가 눌렀는지는 표시 파일로 넘긴다."""
    if kind not in KIND_LABEL:
        raise JobError("알 수 없는 작업입니다", kind, "")
    if load_state().get("running", {}).get(kind) and _locked(kind):
        raise JobError("%s이 이미 돌고 있습니다" % KIND_LABEL[kind], "시작 %s" % load_state()["running"][kind], "끝난 뒤 다시 누르세요")
    _ensure_state_dir()
    with open(manual_flag(kind), "w") as fh:
        fh.write(actor[:64])
    rc, out, err = run(["systemctl", "start", "--no-block", "vpn-otp-%s.service" % kind], timeout=30)
    if rc != 0:
        try:
            os.remove(manual_flag(kind))
        except OSError:
            pass
        raise JobError("%s을 시작하지 못했습니다" % KIND_LABEL[kind], (err or out).strip()[:200],
                       "systemctl status vpn-otp-%s.service 를 확인하세요. 서비스 파일이 없으면 install.sh 를 다시 실행하세요" % kind)


def _locked(kind):
    try:
        fh = open(os.path.join(STATE_DIR, ".%s.lock" % kind), "a")
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        fh.close()


# ---- 설정 값 검사 (관리 웹과 도우미가 같이 씀) -------------------------------------------------
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$|^\[?[0-9A-Fa-f:.]+\]?$")
RUSER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
RPATH_RE = re.compile(r"^[A-Za-z0-9_./~-]{1,200}$")
RMOD_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def clean_cfg(d):
    """웹에서 받은 값 → 검사한 설정. 틀리면 JobError(무엇, 원인, 조치)"""
    c = default_cfg()
    c["sys_on"] = bool(d.get("sys_on"))
    t = str(d.get("sys_time") or "01:30")
    if not TIME_RE.match(t):
        raise JobError("백업 시각이 맞지 않습니다", "값: %s" % t, "00:00~23:59 사이 HH:MM 으로 넣으세요")
    c["sys_time"] = t
    for k, lo, hi, label in (("sys_keep", 1, 365, "시스템 백업 보관 개수"), ("log_keep_days", 1, 3650, "로그 압축 로컬 보관 일수")):
        try:
            v = int(d.get(k, c[k]))
        except (TypeError, ValueError):
            raise JobError("%s가 숫자가 아닙니다" % label, "값: %s" % d.get(k), "%d~%d 사이 숫자" % (lo, hi))
        if not lo <= v <= hi:
            raise JobError("%s가 범위를 벗어났습니다" % label, "값: %d" % v, "%d~%d 사이로 넣으세요" % (lo, hi))
        c[k] = v
    for name in TARGETS:
        src = (d.get("targets") or {}).get(name) or {}
        t = c["targets"][name]
        who = TARGET_LABEL[name]
        t["on"] = bool(src.get("on"))
        t["mode"] = "daemon" if src.get("mode") == "daemon" else "ssh"
        t["host"] = str(src.get("host") or "").strip()
        t["user"] = str(src.get("user") or "").strip()
        t["path"] = str(src.get("path") or "").strip()
        t["module"] = str(src.get("module") or "").strip()
        try:
            t["port"] = int(src.get("port") or (873 if t["mode"] == "daemon" else 22))
        except (TypeError, ValueError):
            raise JobError("%s 포트가 숫자가 아닙니다" % who, "값: %s" % src.get("port"), "SSH 는 보통 22, rsync 데몬은 873")
        if not 1 <= t["port"] <= 65535:
            raise JobError("%s 포트가 범위를 벗어났습니다" % who, "값: %d" % t["port"], "1~65535")
        if t["host"] and not HOST_RE.match(t["host"]):
            raise JobError("%s 주소가 맞지 않습니다" % who, "값: %s" % t["host"], "예: backup.example.com 또는 192.0.2.10")
        if t["user"] and not RUSER_RE.match(t["user"]):
            raise JobError("%s 계정 이름이 맞지 않습니다" % who, "값: %s" % t["user"], "영문·숫자·._- 만 (예: vpnbackup)")
        if t["path"] and (not RPATH_RE.match(t["path"]) or ".." in t["path"].split("/")):
            raise JobError("%s 보관 폴더가 맞지 않습니다" % who, "값: %s" % t["path"], "영문·숫자·_./- 만, .. 없이 (예: /srv/backup/vpn-otp)")
        if t["module"] and not RMOD_RE.match(t["module"]):
            raise JobError("%s rsync 모듈 이름이 맞지 않습니다" % who, "값: %s" % t["module"], "상대 서버 rsyncd.conf 의 [모듈] 이름 (영문·숫자·._-)")
        if t["on"]:
            need = [("host", "주소")] + ([("user", "계정"), ("path", "보관 폴더")] if t["mode"] == "ssh" else [("module", "rsync 모듈")])
            miss = [lab for k, lab in need if not t[k]]
            if miss:
                raise JobError("%s를 켜려면 이 값이 필요합니다: %s" % (who, ", ".join(miss)), "비어 있음: %s" % ", ".join(miss), "값을 넣고 다시 저장하세요")
    return c


def save_cfg(c):
    os.makedirs(config.ETC_DIR, exist_ok=True)
    tmp = CFG_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(c, fh, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CFG_FILE)


def set_secret(name, password):
    os.makedirs(SSH_DIR, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    if not password:
        try:
            os.remove(pass_file(name))
        except OSError:
            pass
        return False
    fd = os.open(pass_file(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(password + "\n")
    os.chmod(pass_file(name), 0o600)
    return True


def raw_logs():
    """서버에 남아 있는 VPN 기록 원본 (압축 전)"""
    out = []
    for pre in ("auth", "acct"):
        for d, p in radlog_files(pre):
            try:
                out.append({"name": os.path.basename(p), "day": d or "", "size": os.path.getsize(p)})
            except OSError:
                pass
    return out


def info():
    """설정 > 백업 화면에 필요한 것 한 번에"""
    c = load_cfg()
    try:
        key = ensure_key()
    except JobError as exc:
        key = {"public": "", "fingerprint": "", "error": "%s (%s)" % (exc.message, exc.cause)}
    return {"cfg": c, "timers": timers(), "key": key, "pinned": {t: pinned(t) for t in TARGETS},
            "secret": {t: os.path.exists(pass_file(t)) for t in TARGETS}, "state": load_state(),
            "local": {"system": local_list("system"), "logs": local_list("logs")},
            "usage": {"system": dir_size(sys_dir(c)), "logs": dir_size(log_dir(c))}, "space": local_space(c["local_dir"]),
            "raw": raw_logs(), "host": host_name(), "running": {k: _locked(k) for k in KIND_LABEL}}
