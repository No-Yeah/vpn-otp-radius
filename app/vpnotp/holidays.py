"""공휴일 자료 관리 (월간 접속 이력 메일의 '첫 평일' 계산용). 해가 바뀌어도 계속 쓰도록:

1) 자동 계산: 올해·내년 공휴일이 DB 에 없으면 holidays_kr 규칙으로 계산해 넣는다 (매일 확인, 인터넷 필요 없음).
   계산값은 '확인 필요'로 보인다.
2) 공식 자료 연동 (선택): 공공데이터포털 '한국천문연구원 특일 정보' API 인증키를 넣으면 매일 올해·내년 자료를 받아
   계산값을 공식 자료로 바꾸고, 임시공휴일·선거일도 들어온다. 인증키는 /etc/vpn-otp/holiday_api_key (DB 에 넣지 않음).
3) 관리자 확인: 정부 월력요항과 비교한 뒤 '확인함'을 누르면 그 해는 확인됨으로 바뀐다.
4) 알림: 10월부터 내년 자료가 아직 계산값이면 설정 화면·점검에 표시하고, 관리자에게 한 번 메일을 보낸다.
행 구분(source): 계산 | 공식 | 직접(관리자가 넣은 회사 휴무일·임시공휴일·선거일).  해 상태: 계산 | 공식 | 확인
"""
import datetime
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from xml.etree import ElementTree as ET

from . import config, holidays_kr, mailer, store, util
from .errors import AppError

DEFAULT_API = "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo"
KEY_FILE = os.path.join(config.ETC_DIR, "holiday_api_key")
STATUS_LABEL = {"계산": "계산값 · 확인 필요", "공식": "공식 자료 (특일 정보)", "확인": "관리자 확인"}
REMIND_MONTH = 10


# ---- 해 상태 ---------------------------------------------------------------------------
def year_row(y):
    return store.q1("SELECT * FROM holiday_years WHERE year=?", (int(y),))


def _set_year(y, status, by, note):
    store.x("INSERT INTO holiday_years(year, status, updated_at, updated_by, note) VALUES (?,?,?,?,?) ON CONFLICT(year) DO UPDATE SET "
            "status=excluded.status, updated_at=excluded.updated_at, updated_by=excluded.updated_by, note=excluded.note",
            (int(y), status, util.ts(), by, note))


def _insert_computed(y):
    n = 0
    for d, name in holidays_kr.holidays(y):
        cur = store.conn().execute("INSERT OR IGNORE INTO holidays(day, name, source, off, changed_by, changed_at) VALUES (?,?,?,0,?,?)",
                                   (d.isoformat(), name, "계산", "자동 계산", util.ts()))
        n += cur.rowcount
    return n


def ensure_years(now=None):
    """올해와 내년 공휴일이 없으면 계산해 넣는다. 새로 넣은 해 목록을 돌려준다."""
    now = now or util.now()
    added = []
    for y in (now.year, now.year + 1):
        if year_row(y):
            continue
        _insert_computed(y)
        for day, name in holidays_kr.KNOWN_EXTRA:
            if day.startswith("%d-" % y):
                store.x("INSERT OR IGNORE INTO holidays(day, name, source, off, changed_by, changed_at) VALUES (?,?,?,0,?,?)",
                        (day, name, "직접", "설치 자료", util.ts()))
        if y in holidays_kr.CONFIRMED_YEARS:
            _set_year(y, "확인", "설치 자료", holidays_kr.CONFIRMED_YEARS[y])
        else:
            _set_year(y, "계산", "자동 계산", "규칙으로 계산 (선거일·임시공휴일 없음)")
            n = store.q1("SELECT COUNT(*) n FROM holidays WHERE day LIKE ? AND COALESCE(off,0)=0", ("%d-%%" % y,))["n"]
            store.log("change", "공휴일 계산", actor="시스템", target="%d년 공휴일" % y,
                      detail={"category": "설정", "diff": "%d년 공휴일 %d일을 규칙으로 계산해 넣음 (확인 필요: 정부 월력요항과 비교하거나 특일 정보 연동)" % (y, n)})
        added.append(y)
    return added


def migrate():
    """앞 버전(공휴일 표에 '기본'·'회사' 구분)에서 올릴 때 새 구분으로 바꾸고 올해·내년을 채운다."""
    for r in store.q("SELECT * FROM holidays WHERE source IN ('기본','회사')"):
        src = "직접" if r["source"] == "회사" or (r["day"], r["name"]) in holidays_kr.KNOWN_EXTRA else "계산"
        store.x("UPDATE holidays SET source=? WHERE day=?", (src, r["day"]))
    for y in sorted({int(r["y"]) for r in store.q("SELECT DISTINCT substr(day,1,4) y FROM holidays")}):
        if not year_row(y):
            if y in holidays_kr.CONFIRMED_YEARS:
                _set_year(y, "확인", "설치 자료", holidays_kr.CONFIRMED_YEARS[y])
            else:
                _set_year(y, "계산", "앞 버전 자료", "앞 버전 설치 자료 (한국천문연구원 공식 발표 전 자료)")
                _insert_computed(y)
    ensure_years()


def confirm(y, actor, ip):
    r = year_row(y)
    if not r:
        raise AppError("그 해 공휴일 자료가 없습니다", "%s년" % y, "화면을 새로 고치세요")
    n = store.q1("SELECT COUNT(*) n FROM holidays WHERE day LIKE ? AND COALESCE(off,0)=0", ("%d-%%" % int(y),))["n"]
    _set_year(y, "확인", actor, "관리자가 정부 월력요항과 비교해 확인 (쉬는 날 %d일)" % n)
    store.log("change", "공휴일 확인", actor=actor, ip=ip, target="%d년 공휴일" % int(y),
              detail={"category": "설정", "from": STATUS_LABEL.get(r["status"], r["status"]), "to": "관리자 확인 (쉬는 날 %d일)" % n})


def recompute(y, actor, ip, quiet=False):
    """계산값만 다시 만든다 (공식·직접 자료와 '빼기' 표시는 그대로). quiet 면 바뀐 게 있을 때만 기록."""
    y = int(y)
    want = {d.isoformat(): name for d, name in holidays_kr.holidays(y)}
    removed = []
    for r in store.q("SELECT * FROM holidays WHERE day LIKE ? AND source='계산'", ("%d-%%" % y,)):
        if r["day"] not in want:
            store.x("DELETE FROM holidays WHERE day=?", (r["day"],))
            removed.append(r["day"])
    added = _insert_computed(y)
    if quiet and not added and not removed:
        return added, removed
    r = year_row(y)
    if not r or r["status"] != "공식":
        _set_year(y, "계산", actor, "다시 계산 (선거일·임시공휴일 없음)")
    store.log("change", "공휴일 다시 계산", actor=actor, ip=ip, target="%d년 공휴일" % y,
              detail={"category": "설정", "diff": "더함 %d일, 뺌 %d일 (공식·직접 자료는 그대로)" % (added, len(removed))})
    return added, removed


# ---- 공식 자료 (공공데이터포털 특일 정보) --------------------------------------------------------
def api_key():
    try:
        with open(KEY_FILE) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def set_api_key(v):
    if not v:
        try:
            os.remove(KEY_FILE)
        except FileNotFoundError:
            pass
        return
    if any(c in v for c in "\r\n\t ") or len(v) > 400:
        raise AppError("인증키 형식이 맞지 않습니다", "공백·줄바꿈 없이 400자 이하여야 합니다", "공공데이터포털 마이페이지의 '일반 인증키'를 그대로 붙여 넣으세요")
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    tmp = KEY_FILE + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(v + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, KEY_FILE)


def _url(base, key, y, m):
    k = key if "%" in key else urllib.parse.quote(key, safe="")
    return "%s?serviceKey=%s&solYear=%d&solMonth=%02d&numOfRows=100&pageNo=1" % (base, k, y, m)


def _parse(raw):
    if b"<!DOCTYPE" in raw[:4096].upper():
        raise AppError("특일 정보 응답을 읽지 못했습니다", "허용하지 않는 XML 선언(DOCTYPE)", "주소가 맞는지 확인하세요")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        txt = raw[:200].decode("utf-8", "replace")
        raise AppError("특일 정보 응답을 읽지 못했습니다", "XML 이 아닙니다: %s" % txt, "주소가 특일 정보 getRestDeInfo 인지 확인하세요")
    low = {}
    for el in root.iter():
        low.setdefault(el.tag.split("}")[-1].lower(), (el.text or "").strip())
    if "returnauthmsg" in low or "returnreasoncode" in low:
        raise AppError("특일 정보가 요청을 거부했습니다", "%s (코드 %s)" % (low.get("returnauthmsg") or low.get("errmsg") or "-", low.get("returnreasoncode", "-")),
                       "인증키가 '특일 정보' 활용 신청이 승인된 키인지, 하루 요청 한도를 넘지 않았는지 공공데이터포털에서 확인하세요")
    if low.get("resultcode") not in (None, "", "00", "0000"):
        raise AppError("특일 정보가 오류를 돌려줬습니다", "%s %s" % (low.get("resultcode"), low.get("resultmsg", "")), "잠시 뒤 다시 하세요")
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1].lower() != "item":
            continue
        f = {c.tag.split("}")[-1].lower(): (c.text or "").strip() for c in el}
        loc = f.get("locdate", "")
        if f.get("isholiday", "Y").upper() != "Y" or len(loc) != 8 or not loc.isdigit():
            continue
        out.append(("%s-%s-%s" % (loc[:4], loc[4:6], loc[6:]), f.get("datename") or "공휴일"))
    return out


def fetch_year(y, key=None, base=None):
    key = key if key is not None else api_key()
    if not key:
        raise AppError("특일 정보 인증키가 없습니다", "설정 > 월간 접속 이력 > 공휴일에 인증키를 넣지 않았습니다", "공공데이터포털에서 '한국천문연구원_특일 정보' 활용 신청 후 인증키를 넣으세요")
    base = base or store.setting("holiday_api_url") or DEFAULT_API
    out = []
    for m in range(1, 13):
        try:
            with urllib.request.urlopen(_url(base, key, int(y), m), timeout=15) as r:
                raw = r.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            raise AppError("특일 정보 서버가 오류를 돌려줬습니다", "HTTP %s (%d월)" % (exc.code, m), "인증키와 주소를 확인하세요. 계속되면 공공데이터포털 공지를 보세요")
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AppError("특일 정보 서버에 연결하지 못했습니다", "%s (%s)" % (urllib.parse.urlsplit(base).netloc, reason),
                           "이 서버에서 밖(HTTPS 443)으로 나갈 수 있는지, 프록시가 필요하면 /etc/default/vpn-otp 에 https_proxy 를 넣고 "
                           "systemctl restart vpn-otp-web 하세요. 인터넷을 쓸 수 없으면 연동 없이 '확인함'으로 운영하세요")
        out += _parse(raw)
    return sorted(set(out))


def apply_official(y, items, actor="시스템", ip=""):
    """받은 공식 자료로 그 해를 맞춘다. 직접 넣은 날과 '빼기' 표시는 그대로. (더함, 뺌, 이름 바뀜)"""
    y = int(y)
    want = {d: n for d, n in items if d.startswith("%d-" % y)}
    if len(want) < 5:
        return None   # 아직 발표 전이거나 덜 온 자료: 바꾸지 않음
    cur = {r["day"]: r for r in store.q("SELECT * FROM holidays WHERE day LIKE ?", ("%d-%%" % y,))}
    added, removed, renamed = [], [], []
    for d, n in want.items():
        r = cur.get(d)
        if not r:
            store.x("INSERT INTO holidays(day, name, source, off, changed_by, changed_at) VALUES (?,?,?,0,?,?)", (d, n, "공식", "특일 정보", util.ts()))
            added.append("%s %s" % (d[5:], n))
        elif r["source"] != "공식" or r["name"] != n:
            if r["source"] == "계산" and r["name"] != n:
                renamed.append("%s %s→%s" % (d[5:], r["name"], n))
            store.x("UPDATE holidays SET name=?, source='공식', changed_by='특일 정보', changed_at=? WHERE day=?", (n, util.ts(), d))
    for d, r in cur.items():
        if d not in want and r["source"] in ("계산", "공식"):
            store.x("DELETE FROM holidays WHERE day=?", (d,))
            removed.append("%s %s" % (d[5:], r["name"]))
    old = year_row(y)
    _set_year(y, "공식", "특일 정보", "공공데이터포털 특일 정보 %d일 (%s)" % (len(want), util.ts()[:16]))
    if added or removed or renamed or not old or old["status"] != "공식":
        store.log("change", "공휴일 공식 자료로 맞춤", actor=actor, ip=ip, target="%d년 공휴일" % y,
                  detail={"category": "설정", "diff": "특일 정보 %d일 · 더함 %s · 뺌 %s%s" % (
                      len(want), ", ".join(added) or "없음", ", ".join(removed) or "없음", " · 이름 바뀜 " + ", ".join(renamed) if renamed else "")})
    return added, removed, renamed


def sync(actor="시스템", ip="", now=None):
    """올해·내년 공식 자료를 받아 맞춘다. 결과를 meta 에 남기고 돌려준다."""
    now = now or util.now()
    res = {"ts": util.ts(), "ok": True, "years": {}, "error": "", "cause": "", "fix": ""}
    try:
        for y in (now.year, now.year + 1):
            items = fetch_year(y)
            r = apply_official(y, items, actor, ip)
            res["years"][str(y)] = {"n": len(items), "applied": r is not None,
                                    "added": len(r[0]) if r else 0, "removed": len(r[1]) if r else 0}
    except AppError as exc:
        res.update(ok=False, error=exc.message, cause=exc.cause, fix=exc.fix)
    store.set_meta("holiday_sync", json.dumps(res, ensure_ascii=False))
    return res


def last_sync():
    raw = store.get_meta("holiday_sync")
    return json.loads(raw) if raw else None


# ---- 발송 전 동기화 ---------------------------------------------------------------------------
PRESYNC_ACTOR = "자동 (발송 전 동기화)"
PRESYNC_RETRY_MIN = 60


def presync(target, stage, now=None):
    """월간 접속 이력 발송일(첫 평일)을 정하기 전에 공휴일을 새로 맞춘다. 손댈 일 없이 매월 돈다.
    target: 발송할 달 'YYYY-MM', stage: '월말'(전달 말일) | '발송 직전'(발송 시각에 보내기 바로 전)
    1) 올해·내년 자료가 없으면 계산  2) 계산값인 해는 규칙으로 다시 계산  3) 인증키가 있으면 특일 정보로 공식 자료 맞춤"""
    now = now or util.now()
    ensure_years(now)
    for y in (now.year, now.year + 1):
        r = year_row(y)
        if r and r["status"] == "계산":
            recompute(y, PRESYNC_ACTOR, "", quiet=True)
    info = {"ts": util.ts(), "stage": stage, "target": target, "ok": True, "mode": "계산", "error": "", "cause": "", "fix": ""}
    if api_key():
        res = sync(PRESYNC_ACTOR, now=now)
        info.update(mode="공식", ok=res["ok"], error=res.get("error", ""), cause=res.get("cause", ""), fix=res.get("fix", ""),
                    years={y: v["n"] for y, v in res.get("years", {}).items()})
    info["status"] = {str(y): (year_row(y) or {"status": "없음"})["status"] for y in (now.year, now.year + 1)}
    raw = json.dumps(info, ensure_ascii=False)
    store.set_meta("holiday_presync:%s:%s" % (target, stage), raw)
    store.set_meta("holiday_presync_last", raw)
    store.log("change", "발송 전 공휴일 동기화", actor=PRESYNC_ACTOR, target="%s 발송일" % target, result="ok" if info["ok"] else "fail",
              detail={"category": "시스템", "diff": "%s · %s · %s" % (
                  stage, "특일 정보(공식 자료)" if info["mode"] == "공식" else "규칙 계산 (인증키 없음)",
                  ("올해·내년 상태: " + ", ".join("%s년 %s" % (y, STATUS_LABEL.get(v, v)) for y, v in info["status"].items())) if info["ok"]
                  else "실패: %s (%s) → 가지고 있던 자료로 계속" % (info["error"], info["cause"]))})
    return info


def presync_once(target, stage, now=None, key_extra=""):
    """같은 달·단계는 한 번만 (실패하면 1시간 뒤 다시). 했으면 결과, 안 했으면 None"""
    now = now or util.now()
    raw = store.get_meta("holiday_presync:%s:%s%s" % (target, stage, key_extra))
    if raw:
        old = json.loads(raw)
        t = util.parse_ts(old.get("ts"))
        if old.get("ok") or (t and (now - t).total_seconds() < PRESYNC_RETRY_MIN * 60):
            return None
    info = presync(target, stage, now)
    if key_extra:
        store.set_meta("holiday_presync:%s:%s%s" % (target, stage, key_extra), json.dumps(info, ensure_ascii=False))
    return info


def last_presync():
    raw = store.get_meta("holiday_presync_last")
    return json.loads(raw) if raw else None


# ---- 알림 -------------------------------------------------------------------------------
def warnings(now=None):
    """[(수준 warn|bad, 제목, 원인, 조치)]"""
    now = now or util.now()
    out = []
    for y in (now.year, now.year + 1):
        r = year_row(y)
        if not r:
            out.append(("bad", "%d년 공휴일 자료가 없습니다" % y, "아직 계산하지 않았습니다", "화면을 새로 고치거나 서버에서 systemctl restart vpn-otp-web"))
        elif r["status"] == "계산" and (y == now.year or now.month >= REMIND_MONTH):
            out.append(("warn", "%d년 공휴일이 계산값입니다 (확인 필요)" % y,
                        "규칙으로 계산한 값이라 임시공휴일·선거일이 없고, 법이 바뀌면 다를 수 있습니다",
                        "특일 정보 인증키를 한 번 넣으면 매월 발송 전에 공식 자료로 자동으로 맞춥니다 (그 뒤로 손댈 일 없음). "
                        "인증키 없이 쓰려면 정부 월력요항과 비교한 뒤 '확인함'을 누르세요"))
    ls = last_sync()
    if api_key() and ls and not ls["ok"]:
        out.append(("bad", "특일 정보 연동 실패: %s" % ls["error"], ls["cause"], ls["fix"]))
    return out


def remind(now=None):
    """10월부터 내년 자료가 계산값이면 관리자에게 한 번 메일 (09~18시)."""
    now = now or util.now()
    y = now.year + 1
    r = year_row(y)
    if not r or r["status"] != "계산" or now.month < REMIND_MONTH or not (9 <= now.hour < 18) or store.get_meta("holiday_remind:%d" % y):
        return 0
    store.set_meta("holiday_remind:%d" % y, util.ts())
    n = 0
    for a in store.q("SELECT email FROM admins WHERE status='active' AND role='admin'"):
        mailer.send("alert", a["email"], "[VPN OTP] %d년 공휴일 확인 필요" % y,
                    "%d년 공휴일이 아직 규칙으로 계산한 값입니다. 월간 접속 이력 메일의 '첫 평일'을 정하는 데 씁니다.\n\n"
                    "공공데이터포털 특일 정보 인증키를 한 번 넣으면 매월 발송 전에 공식 자료로 자동으로 맞추므로 이 알림이 다시 오지 않습니다.\n"
                    "인증키 없이 쓰려면 관리 화면 > 설정 > 월간 접속 이력 > 공휴일·회사 휴무일에서 한국천문연구원 월력요항과 비교한 뒤 '확인함'을 누르세요.\n" % y,
                    actor="시스템")
        n += 1
    return n


def daily():
    ensure_years()
    if api_key():
        sync()
    remind()
