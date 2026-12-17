"""관리 웹 쪽 백업 일: 설정(DB 가 원본) → 서버 도우미로 반영, 실행 기록 가져오기, 경고(모든 관리 화면 맨 위) 만들기.

실제 백업·압축·전송은 root 도우미(backup.py)가 systemd 타이머로 돌린다. 관리 웹은 그 결과 파일
(/var/lib/vpn-otp/backup/state.json, runs.jsonl, 누구나 읽기 가능)을 읽기만 한다.
"""
import datetime
import hashlib
import json
import os

from . import backup, hclient, store, util
from .errors import AppError

WATCH_EVERY = 60          # 경고 다시 계산 (초)
TIMER_EVERY = 600         # systemd 일정·디스크 다시 확인 (초)
OVERDUE_HOURS = 26        # 시스템 백업이 이 시간 넘게 성공이 없으면 경고
ARCHIVE_GRACE_MIN = 60    # 00:00 압축이 끝나기를 기다려 주는 시간 (분)


def cfg_from_settings(s=None):
    s = s or store.settings_all()
    return {"sys_on": bool(s.get("backup_sys_on")), "sys_time": s.get("backup_sys_time") or "01:30",
            "sys_keep": s.get("backup_sys_keep") or 14, "log_keep_days": s.get("backup_log_keep") or 60,
            "targets": s.get("backup_targets") or {}}


def clean(d):
    try:
        return backup.clean_cfg(d)
    except backup.JobError as exc:
        raise AppError(exc.message, exc.cause, exc.fix)


def _hash(c):
    return hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()


def push(force=False):
    """설정 → /etc/vpn-otp/backup.json + systemd 타이머. 바뀐 게 없으면 건너뜀 (force 면 무조건)."""
    c = clean(cfg_from_settings())
    h = _hash(c)
    if not force and store.get_meta("backup_pushed") == h:
        return None
    r = hclient.call("backup_apply", cfg=c, timeout=90)
    store.set_meta("backup_pushed", h)
    if not store.get_meta("backup_since"):
        store.set_meta("backup_since", util.ts())
    store.set_meta("backup_timers", json.dumps({"ts": util.ts(), "timers": r.get("timers", {})}, ensure_ascii=False))
    return r


def state():
    try:
        with open(backup.STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def runs(n=30):
    return backup.recent_runs(n)


# ---- 실행 기록 → 기록 > 변경 이력 (구분: 백업) -------------------------------------------------
def import_runs():
    try:
        st = os.stat(backup.RUNS_FILE)
    except OSError:
        return 0
    sig = "%d:%d:%d" % (st.st_ino, st.st_size, int(st.st_mtime))
    if store.get_meta("backup_runs_sig") == sig:
        return 0
    try:
        seen = set(json.loads(store.get_meta("backup_runs_seen") or "[]"))
    except ValueError:
        seen = set()
    window = backup.recent_runs(500)
    # 작업 두 개가 겹쳐 돌면 늦게 시작한 쪽이 먼저 끝날 수 있어, 순서가 아니라 이미 가져온 id 목록으로 거른다
    new = [r for r in window if r.get("id") and r["id"] not in seen]
    for r in sorted(new, key=lambda x: x.get("end") or ""):
        lv = r.get("level")
        files = r.get("files") or []
        diff = " · ".join(x for x in [
            {"ok": "정상", "warn": "주의", "fail": "실패", "skip": "건너뜀"}.get(lv, lv or ""),
            ("파일 %s" % ", ".join("%s (%s, %s)" % (f["name"], backup.human(f["size"]), "+".join(
                {"local": "로컬", "backup": "백업 서버", "logs": "로그 서버"}.get(w, w) for w in f.get("where", []))) for f in files[:3])) if files else "",
            r.get("message") or "", ("%d초" % r["seconds"]) if r.get("seconds") is not None else ""] if x)
        store.log("change", backup.KIND_LABEL.get(r.get("kind"), r.get("kind", "")), actor=r.get("actor") or "자동 (일정)",
                  target={"backup": "시스템·설정 백업", "logarchive": "로그 압축"}.get(r.get("kind"), ""),
                  result="fail" if lv == "fail" else "ok", when=r.get("end") or None,
                  detail={"category": "백업", "diff": diff, "cause": r.get("cause", ""), "fix": r.get("fix", ""), "run": r.get("id")})
    store.set_meta("backup_runs_seen", json.dumps([r["id"] for r in window if r.get("id")]))
    store.set_meta("backup_runs_sig", sig)
    return len(new)


# ---- 경고 -----------------------------------------------------------------------------
def _ago(ts, now):
    try:
        t = datetime.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return (now - t).total_seconds() / 3600.0


def timers_info():
    try:
        return json.loads(store.get_meta("backup_timers") or "{}")
    except ValueError:
        return {}


def compute_alerts(now=None, st=None, tinfo=None, s=None):
    """[{level, title, cause, fix}] (bad 먼저)"""
    now = now or util.now()
    st = state() if st is None else st
    tinfo = timers_info() if tinfo is None else tinfo
    s = s or store.settings_all()
    out = []

    def add(level, title, cause, fix, key):
        # key: 같은 문제인지 가르는 이름 (알림은 key 마다 한 번만 보냄)
        out.append({"level": level, "title": title, "cause": cause, "fix": fix, "key": key})
    since = store.get_meta("backup_since") or ""
    # 1) systemd 일정
    if tinfo.get("error"):
        add("bad", "백업 일정 상태를 확인하지 못했습니다", tinfo["error"], "서버에서 systemctl status vpn-otp-helper 와 vpn-otp-backup.timer 를 확인하세요", "timer:helper")
    else:
        tm = tinfo.get("timers") or {}
        for kind, need in (("logarchive", True), ("backup", bool(s.get("backup_sys_on")))):
            t = tm.get(kind)
            if not need or t is None:
                continue
            if t.get("enabled") != "enabled" or t.get("active") != "active":
                add("bad", "%s 일정이 systemd 에 등록돼 있지 않습니다" % backup.KIND_LABEL[kind],
                    "vpn-otp-%s.timer: %s / %s%s" % (kind, t.get("enabled") or "없음", t.get("active") or "없음", (" · " + t["error"]) if t.get("error") else ""),
                    "설정 > 백업 > '일정·보관 저장'을 다시 누르거나 서버에서 vpn-otp-ctl apply. 서비스 파일이 없으면 install.sh 를 다시 실행하세요", "timer:" + kind)
    last = st.get("last") or {}
    last_ok = st.get("last_ok") or {}
    # 2) 마지막 실행 결과
    for kind in ("backup", "logarchive"):
        r = last.get(kind)
        if not r:
            continue
        when = util.short_ts(r.get("end") or r.get("start"))
        if r.get("level") == "fail":
            add("bad", "%s 실패 (%s)" % (backup.KIND_LABEL[kind], when), r.get("message") or r.get("cause") or "", r.get("fix") or "설정 > 백업 > 실행 기록을 보세요",
                "fail:%s:%s" % (kind, r.get("id", "")))
        elif r.get("level") == "warn":
            add("warn", "%s 주의 (%s)" % (backup.KIND_LABEL[kind], when), r.get("message") or "", r.get("fix") or "", "warn:%s:%s" % (kind, r.get("id", "")))
    # 3) 시스템 백업이 오래 없음
    if s.get("backup_sys_on"):
        ok_age = _ago(last_ok.get("backup"), now)
        since_age = _ago(since, now)
        if ok_age is None and since_age is not None and since_age > OVERDUE_HOURS:
            add("bad", "시스템·설정 백업이 한 번도 성공하지 않았습니다", "일정 등록 %s 이후 성공 기록 없음" % util.short_ts(since),
                "설정 > 백업 > '지금 백업'으로 돌려 보고 실행 기록의 원인을 확인하세요", "overdue:backup:never")
        elif ok_age is not None and ok_age > OVERDUE_HOURS and (last.get("backup") or {}).get("level") != "fail":
            add("bad", "시스템·설정 백업이 %d시간째 없습니다" % ok_age, "마지막 성공 %s (매일 %s 예정)" % (util.short_ts(last_ok["backup"]), s.get("backup_sys_time")),
                "서버가 그 시각에 꺼져 있었거나 타이머가 멈췄습니다. 서버에서 systemctl list-timers 'vpn-otp-*' 로 확인하세요", "overdue:backup:" + last_ok["backup"])
    # 4) 어제 로그 압축이 없음 (00:00 + 여유 시간이 지난 뒤, 설치 다음 날부터)
    yday = (now.date() - datetime.timedelta(days=1)).isoformat()
    grace = now.hour * 60 + now.minute >= ARCHIVE_GRACE_MIN
    if grace and since and since[:10] <= yday and yday not in (st.get("archived_days") or []) and not (st.get("running") or {}).get("logarchive"):
        lr = last.get("logarchive")
        if not lr or lr.get("level") != "fail":
            add("bad", "어제(%s) 로그 압축 파일이 없습니다" % yday, "마지막 로그 압축 %s" % (util.short_ts(lr.get("end")) if lr else "없음"),
                "서버가 00:00 에 꺼져 있었으면 켜진 뒤 바로 돕니다. 아니면 설정 > 백업 > '지금 압축'을 누르고 결과를 보세요", "missing:" + yday)
    # 5) 못 보낸 파일
    tg = s.get("backup_targets") or {}
    for kind, name in (("backup", "backup"), ("logarchive", "logs")):
        n = (st.get("pending") or {}).get(name, 0)
        if n and (tg.get(name) or {}).get("on") and (last.get(kind) or {}).get("level") != "fail":
            add("bad", "%s로 못 보낸 파일 %d개" % (backup.TARGET_LABEL[name], n), "로컬에만 있고 %s에는 없습니다" % backup.TARGET_LABEL[name],
                "설정 > 백업 > 접속 테스트로 원인을 고치면 다음 실행 때 다시 보냅니다", "pending:" + name)
    # 6) 디스크
    d = st.get("disk") or {}
    if d.get("pct") is not None and d["pct"] >= 90:
        add("bad" if d["pct"] >= 95 else "warn", "백업 디스크 %.0f%% 사용" % d["pct"], "%s 남은 공간 %s (%s 확인)" % (d.get("path", ""), backup.human(d.get("free", 0)), util.short_ts(d.get("checked"))),
            "보관 개수·일수를 줄이거나 디스크를 늘리세요", "disk:" + ("95" if d["pct"] >= 95 else "90"))
    # 7) 너무 오래 도는 작업
    for kind, t0 in (st.get("running") or {}).items():
        age = _ago(t0, now)
        if age is not None and age > 6:
            add("warn", "%s이 %d시간째 돌고 있습니다" % (backup.KIND_LABEL.get(kind, kind), age), "시작 %s" % util.short_ts(t0),
                "서버에서 systemctl status vpn-otp-%s.service 로 확인하세요" % kind, "running:%s:%s" % (kind, t0))
    return sorted(out, key=lambda x: x["level"] != "bad")


def alerts():
    try:
        return json.loads(store.get_meta("backup_alerts") or "{}").get("items", [])
    except ValueError:
        return []


def refresh_timers():
    try:
        r = hclient.call("backup_timers", timeout=40)
        info = {"ts": util.ts(), "timers": r.get("timers", {})}
        if r.get("space"):   # 작업이 없을 때도 디스크 사용률을 10분마다 새로 본다
            store.set_meta("backup_space", json.dumps(dict(r["space"], checked=util.ts())))
    except AppError as exc:
        info = {"ts": util.ts(), "timers": {}, "error": "%s (%s)" % (exc.message, exc.cause)}
    store.set_meta("backup_timers", json.dumps(info, ensure_ascii=False))
    return info


_last_watch = [0.0, 0.0]


def watch(force=False):
    """관리 웹 작업 반복(20초)에서 부름: 설정 반영 확인, 실행 기록 가져오기, 경고 다시 계산"""
    import time
    t = time.time()
    if not force and t - _last_watch[0] < WATCH_EVERY:
        return False
    _last_watch[0] = t
    try:
        push()
    except AppError as exc:
        store.set_meta("backup_push_error", json.dumps({"ts": util.ts(), "message": exc.message, "cause": exc.cause, "fix": exc.fix}, ensure_ascii=False))
    else:
        store.set_meta("backup_push_error", "")
    import_runs()
    if force or t - _last_watch[1] >= TIMER_EVERY:
        _last_watch[1] = t
        refresh_timers()
    st = state()
    sp = store.get_meta("backup_space")
    if sp:
        try:
            spd = json.loads(sp)
            if spd.get("checked", "") > (st.get("disk") or {}).get("checked", ""):
                st["disk"] = spd
        except ValueError:
            pass
    items = compute_alerts(st=st)
    pe = store.get_meta("backup_push_error")
    if pe:
        p = json.loads(pe)
        items.insert(0, {"level": "bad", "title": "백업 설정을 서버에 반영하지 못했습니다: " + p["message"], "cause": p["cause"], "fix": p["fix"], "key": "push"})
    from . import backupnotify
    backupnotify.notify(items)          # 새 문제·정상 복귀를 메일·웹훅으로 (key 마다 한 번)
    ne = backupnotify.last_error()
    if ne:                              # 알림이 안 나가는 것도 화면에는 보여 준다 (이 항목은 알림을 다시 보내지 않음)
        items.append({"level": "warn", "title": "백업 알림을 보내지 못했습니다 (%s)" % ne["channel"], "cause": ne["cause"], "fix": ne["fix"], "key": "notify"})
    store.set_meta("backup_alerts", json.dumps({"ts": util.ts(), "items": items}, ensure_ascii=False))
    return True
