"""SQLite 저장소: 설정, 웹 관리자, VPN 계정 부가 정보, 링크, 기록(추가만 되는 해시 사슬)."""
import hashlib
import json
import os
import queue
import socket
import ssl
import threading

from . import config, util

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY, username TEXT UNIQUE, name TEXT, email TEXT, role TEXT,
  pw_hash TEXT, totp TEXT, totp_used INTEGER DEFAULT 0, status TEXT, fail_count INTEGER DEFAULT 0, locked_until TEXT,
  last_login TEXT, last_ip TEXT, created_at TEXT, created_by TEXT, pw_changed_at TEXT);
CREATE TABLE IF NOT EXISTS admin_links(token_hash TEXT PRIMARY KEY, admin_id INTEGER, kind TEXT, created TEXT,
  expires TEXT, used_at TEXT, totp_pending TEXT);
CREATE TABLE IF NOT EXISTS sessions(sid_hash TEXT PRIMARY KEY, admin_id INTEGER, csrf TEXT, created TEXT, last_seen TEXT,
  ip TEXT, ua TEXT, ended TEXT, end_reason TEXT, unmask_from TEXT, unmask_until TEXT, unmask_reason TEXT);
CREATE TABLE IF NOT EXISTS accounts(username TEXT PRIMARY KEY, name TEXT, email TEXT, memo TEXT, created_at TEXT,
  created_by TEXT, pw_initial INTEGER DEFAULT 1, pw_changed_at TEXT, pw_changed_by TEXT, otp_issued_at TEXT,
  otp_hold_until TEXT, otp_hold_reason TEXT, login_hold_until TEXT, login_hold_reason TEXT, fail_streak INTEGER DEFAULT 0,
  last_fail_at TEXT, last_success_at TEXT, last_reset_mail_at TEXT, last_mail_at TEXT, last_mail_kind TEXT,
  last_mail_result TEXT, last_mail_cause TEXT, last_test_at TEXT, last_test_ok INTEGER, last_test_note TEXT,
  pw_expired INTEGER DEFAULT 0, pw_expired_at TEXT, pw_notice_at TEXT, pw_expire_mail_at TEXT,
  idle_blocked INTEGER DEFAULT 0, idle_reset_at TEXT, idle_mail_at TEXT, dept_id INTEGER, report_exclude INTEGER DEFAULT 0,
  first_vpn_at TEXT);
CREATE TABLE IF NOT EXISTS depts(id INTEGER PRIMARY KEY, name TEXT UNIQUE, parent_id INTEGER, head TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS holidays(day TEXT PRIMARY KEY, name TEXT, source TEXT, off INTEGER DEFAULT 0, changed_by TEXT, changed_at TEXT);
CREATE TABLE IF NOT EXISTS holiday_years(year INTEGER PRIMARY KEY, status TEXT, updated_at TEXT, updated_by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS report_sent(month TEXT, kind TEXT, username TEXT, sent_at TEXT, result TEXT, cause TEXT,
  PRIMARY KEY(month, kind, username));
CREATE TABLE IF NOT EXISTS unknown_ack(username TEXT PRIMARY KEY, acked_at TEXT, acked_by TEXT);
CREATE TABLE IF NOT EXISTS portal_sessions(sid_hash TEXT PRIMARY KEY, username TEXT, csrf TEXT, created TEXT, last_seen TEXT, ip TEXT,
  ended TEXT, end_reason TEXT);
CREATE TABLE IF NOT EXISTS org_imports(id TEXT PRIMARY KEY, admin_id INTEGER, filename TEXT, created TEXT, mode TEXT, plan TEXT, done TEXT);
CREATE TABLE IF NOT EXISTS links(token_hash TEXT PRIMARY KEY, username TEXT, kind TEXT, created TEXT, expires TEXT,
  used_at TEXT, state TEXT, otp_fail INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS unmask_requests(id INTEGER PRIMARY KEY, admin_id INTEGER, reason TEXT, minutes INTEGER,
  status TEXT, created TEXT, handled_by INTEGER, handled_at TEXT, reject_reason TEXT, ip TEXT);
CREATE TABLE IF NOT EXISTS vpn_sessions(id INTEGER PRIMARY KEY, session_id TEXT, username TEXT, nas_ip TEXT, client_ip TEXT,
  framed_ip TEXT, started TEXT, last_update TEXT, stopped TEXT, duration INTEGER, cause TEXT, closed_by TEXT,
  UNIQUE(session_id, nas_ip, username));
CREATE TABLE IF NOT EXISTS imports(id TEXT PRIMARY KEY, admin_id INTEGER, filename TEXT, created TEXT, rows TEXT,
  done TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, period TEXT, admin TEXT, ts TEXT, result TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS ingest(path TEXT PRIMARY KEY, inode INTEGER, pos INTEGER);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, actor TEXT, ip TEXT,
  target TEXT, action TEXT, result TEXT, detail TEXT, sid TEXT, prev TEXT, hash TEXT);
CREATE INDEX IF NOT EXISTS ev_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS ev_target ON events(target);
CREATE INDEX IF NOT EXISTS ev_actor ON events(actor);
CREATE TABLE IF NOT EXISTS anchors(day TEXT PRIMARY KEY, last_id INTEGER, hash TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS gate(v INTEGER);
CREATE TRIGGER IF NOT EXISTS ev_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS ev_no_delete BEFORE DELETE ON events WHEN (SELECT COALESCE(MAX(v), 0) FROM gate) != 1
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""

DEFAULTS = {
    "admin_cidrs": [], "company_cidrs": [],
    "idle_minutes": 30, "fail_count": 5, "fail_hours": 24,
    "reset_auto": True, "reset_count": 5, "reset_hours": 24, "reset_cool": 24,
    "issuer": "VPN OTP", "portal_url": "", "link_days": 7,
    "smtp_host": "", "smtp_port": 25, "smtp_security": "starttls", "smtp_verify": True, "smtp_from": "",
    "smtp_user": "", "mail_domains": [],
    "radius_clients": {"clients": []},
    "unmask_default": 30, "unmask_max": 60, "req_expire": 30,
    "ret_access": 2, "ret_mail": 2, "ret_change": 2,
    "admin_fail": 5, "admin_lock": 15, "dl_alert": 1000,
    "syslog_target": "", "idle_vpn": 90, "idle_vpn_action": "notify", "idle_admin": 60,
    "review_cycle": "매월", "review_due": 10,
    "stale_hours": 24,
    "pw_max_months": 3, "pw_mail": True, "pw_notice_days": 14, "pw_link_days": 7,
    "report_on": False, "report_hour": 9, "report_heads": True, "report_since": "",
    "holiday_api_url": "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo",
    # 백업 (실제 실행은 root 도우미 + systemd 타이머. 여기 값이 원본이고 /etc/vpn-otp/backup.json 으로 내려감)
    "backup_sys_on": True, "backup_sys_time": "01:30", "backup_sys_keep": 14, "backup_log_keep": 60,
    # 백업 알림: 새 문제마다 한 번, 풀리면 한 번. 받는 사람 admins = 관리자 권한 전원, custom = backup_notify_emails
    "backup_notify_on": True, "backup_notify_to": "admins", "backup_notify_emails": [], "backup_notify_warn": False, "backup_notify_recover": True,
    "backup_hook_on": False, "backup_hook_format": "json",
    "backup_targets": {"backup": {"on": False, "mode": "ssh", "host": "", "port": 22, "user": "", "path": "", "module": ""},
                       "logs": {"on": False, "mode": "ssh", "host": "", "port": 22, "user": "", "path": "", "module": ""}},
}
RET_FIXED_ADMIN_YEARS = 3   # 관리자·권한 변경 기록(권한 부여·변경·말소)

_local = threading.local()
_append_lock = threading.Lock()


def conn():
    c = getattr(_local, "c", None)
    if c is None:
        import sqlite3
        c = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=30000")
        _local.c = c
    return c


def init():
    os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)
    c = conn()
    c.executescript(SCHEMA)
    if not c.execute("SELECT 1 FROM gate").fetchone():
        c.execute("INSERT INTO gate(v) VALUES (0)")
    _migrate(c)
    if get_meta("chain_start") is None:
        set_meta("chain_start", "0" * 64)


ADDED_COLUMNS = {"accounts": [("pw_expired", "INTEGER DEFAULT 0"), ("pw_expired_at", "TEXT"), ("pw_notice_at", "TEXT"),
                              ("pw_expire_mail_at", "TEXT"), ("idle_blocked", "INTEGER DEFAULT 0"), ("idle_reset_at", "TEXT"),
                              ("idle_mail_at", "TEXT"), ("dept_id", "INTEGER"), ("report_exclude", "INTEGER DEFAULT 0"),
                              ("first_vpn_at", "TEXT")]}


def _migrate(c):
    """앞 버전 DB 에 없는 칸을 더한다 (지우거나 바꾸지는 않음)."""
    added = set()
    for table, cols in ADDED_COLUMNS.items():
        have = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % table)}
        for name, decl in cols:
            if name not in have:
                c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))
                added.add(name)
    if "first_vpn_at" in added:
        # 앞 버전에서 올린 경우: 남아 있는 VPN 인증·접속 기록에서 처음 시도한 때를 채운다
        c.execute("UPDATE accounts SET first_vpn_at=(SELECT MIN(t) FROM ("
                  "SELECT MIN(ts) t FROM events WHERE kind='auth' AND actor=accounts.username AND json_extract(detail,'$.src')='vpn' "
                  "UNION ALL SELECT MIN(started) FROM vpn_sessions WHERE username=accounts.username))")
    from . import holidays
    holidays.migrate()   # 앞 버전 구분 바꾸기 + 올해·내년 공휴일이 없으면 계산해 넣기


def q(sql, args=()):
    return conn().execute(sql, args).fetchall()


def q1(sql, args=()):
    return conn().execute(sql, args).fetchone()


def x(sql, args=()):
    cur = conn().execute(sql, args)
    return cur.lastrowid


def get_meta(k):
    r = q1("SELECT v FROM meta WHERE k=?", (k,))
    return r["v"] if r else None


def set_meta(k, v):
    x("INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def setting(k):
    r = q1("SELECT v FROM settings WHERE k=?", (k,))
    if r is None:
        d = DEFAULTS.get(k)
        return json.loads(json.dumps(d)) if d is not None else None
    return json.loads(r["v"])


def settings_all():
    out = json.loads(json.dumps(DEFAULTS))
    for r in q("SELECT k, v FROM settings"):
        out[r["k"]] = json.loads(r["v"])
    return out


def set_setting(k, v):
    x("INSERT INTO settings(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v, ensure_ascii=False)))


# ---- 기록 (추가만 되는 해시 사슬) ------------------------------------------------
def _digest(prev, row):
    body = json.dumps([row["ts"], row["kind"], row["actor"], row["ip"], row["target"], row["action"], row["result"],
                       row["detail"], row["sid"]], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((prev + body).encode()).hexdigest()


def request_sid(v=""):
    """웹 요청을 처리하는 동안 남기는 기록에 관리자 세션 번호를 붙인다 (관리 웹 기록 묶음용)."""
    _local.sid = v or ""


def log(kind, action, actor="", ip="", target="", result="ok", detail=None, sid="", when=None):
    sid = sid or getattr(_local, "sid", "")
    row = {"ts": when or util.ts(), "kind": kind, "actor": actor or "", "ip": ip or "", "target": target or "",
           "action": action, "result": result or "", "detail": json.dumps(detail or {}, ensure_ascii=False), "sid": sid or ""}
    with _append_lock:
        c = conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            last = c.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else (get_meta("chain_start") or "0" * 64)
            h = _digest(prev, row)
            cur = c.execute("INSERT INTO events(ts, kind, actor, ip, target, action, result, detail, sid, prev, hash) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (row["ts"], kind, row["actor"], row["ip"], row["target"],
                                                                 action, row["result"], row["detail"], row["sid"], prev, h))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    syslog_send(dict(row, id=cur.lastrowid, hash=h))
    return cur.lastrowid


def verify_chain():
    """(정상 여부, 처음 어긋난 기록 번호 또는 None, 확인한 개수)"""
    prev = get_meta("chain_start") or "0" * 64
    n = 0
    for r in conn().execute("SELECT * FROM events ORDER BY id"):
        n += 1
        if r["prev"] != prev or _digest(prev, r) != r["hash"]:
            return False, r["id"], n
        prev = r["hash"]
    return True, None, n


def anchor_today():
    day = util.now().strftime("%Y-%m-%d")
    last = q1("SELECT id, hash FROM events ORDER BY id DESC LIMIT 1")
    if last:
        x("INSERT INTO anchors(day, last_id, hash, created) VALUES (?,?,?,?) ON CONFLICT(day) DO UPDATE SET "
          "last_id=excluded.last_id, hash=excluded.hash, created=excluded.created", (day, last["id"], last["hash"], util.ts()))


def purge_before(cutoffs):
    """보관 기간 지난 기록 지우기. cutoffs: [(조건 SQL, 인자, 이름)] → {이름: 지운 수}. 사슬 시작값을 새로 맞춘다."""
    counts = {}
    with _append_lock:
        c = conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("UPDATE gate SET v=1")
            for cond, args, name in cutoffs:
                cur = c.execute("DELETE FROM events WHERE " + cond, args)
                counts[name] = counts.get(name, 0) + cur.rowcount
            c.execute("UPDATE gate SET v=0")
            first = c.execute("SELECT prev FROM events ORDER BY id LIMIT 1").fetchone()
            if first:
                c.execute("INSERT INTO meta(k, v) VALUES ('chain_start', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (first["prev"],))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    return counts


# ---- 기록 사본 (syslog) -------------------------------------------------------------
_sq = queue.Queue(maxsize=10000)
_sthread = None
_sstate = {"ok": None, "error": "", "sent": 0}


def syslog_state():
    return dict(_sstate)


def syslog_send(row):
    try:
        target = setting("syslog_target")
    except Exception:
        target = ""
    if not target:
        return
    global _sthread
    if _sthread is None:
        _sthread = threading.Thread(target=_syslog_loop, daemon=True)
        _sthread.start()
    try:
        _sq.put_nowait((target, row))
    except queue.Full:
        _sstate.update(ok=False, error="보낼 기록이 너무 많이 밀렸습니다")


def _syslog_loop():
    sock, cur = None, None
    while True:
        target, row = _sq.get()
        msg = "<110>1 %s %s vpn-otp - - - %s" % (row["ts"].replace(" ", "T"), socket.gethostname(),
                                                  json.dumps(row, ensure_ascii=False))
        data = msg.encode()
        try:
            proto, _, rest = target.partition("://")
            if not rest:
                proto, rest = "udp", target
            host, _, port = rest.rpartition(":")
            port = int(port or 514)
            if proto == "udp":
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.sendto(data, (host, port))
                s.close()
            else:
                if sock is None or cur != target:
                    raw = socket.create_connection((host, port), timeout=5)
                    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if proto == "tls" else raw
                    cur = target
                sock.sendall(b"%d %s" % (len(data), data))
            _sstate.update(ok=True, error="", sent=_sstate["sent"] + 1)
        except Exception as exc:  # 사본 전송 실패는 기록 자체를 막지 않는다
            _sstate.update(ok=False, error="%s: %s" % (type(exc).__name__, exc))
            sock = None
