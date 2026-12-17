"""설정 > 백업. 한 화면에 하나만 보이게 네 갈래로 나눈다.
  현황        : 한 줄 판정(정상/문제 N건) → 작업별 카드(파일이 저장됐는지·과정이 잘 끝났는지·실패 사유) → 디스크 → 최근 실행
  파일        : 로컬·원격 파일 목록, 검사
  일정·보낼 곳 : systemd 일정·보관, 백업 서버·로그 서버(rsync), 접속 테스트, SSH 키
  알림        : 실패 메일·웹훅
"""
import datetime
import json
import re

from . import backup, backupnotify, backupsvc, hclient, store, util
from .errors import AppError
from .pages_settings import shead, textarea
from .ui import chip, field, h, inp, note, page, sel, table
from .util import e
from .web import redirect, route

BACK = "/admin/settings/backup"
LEVEL = {"ok": ("good", "정상"), "warn": ("warn", "주의"), "fail": ("bad", "실패"), "skip": ("", "건너뜀")}
STEP = {"good": ("good", "통과"), "bad": ("bad", "실패"), "warn": ("warn", "확인 필요"), "skip": ("", "건너뜀")}
TRIG = {"schedule": "자동", "manual": "지금 실행"}
VIEWS = [("status", "현황", "bk_v_status"), ("files", "파일", "bk_v_files"), ("settings", "일정·보낼 곳", "bk_v_settings"), ("notify", "알림", "bk_v_notify")]
WEEK = "월화수목금토일"
# 현황 카드에서 '정상'이면 굳이 보여 주지 않는 단계 (실패·주의면 늘 보여 줌)
QUIET = {"로컬 용량", "백업 서버 접속", "로그 서버 접속", "오래된 로컬 백업 정리", "오래된 로컬 압축 정리", "압축"}
LABEL = {"DB 사본": "DB 사본 뜨기", "로컬 저장": "로컬에 저장", "압축한 원본 지움": "압축한 원본 정리"}
DAY_STEP = re.compile(r"^(\d{4}-\d{2}-\d{2}) 압축$")


def vurl(v, extra=""):
    return "%s?v=%s%s" % (BACK, v, extra)


def _hidden(ctx, back):
    return '%s<input type="hidden" name="back" value="%s">' % (ctx.csrf_input(), e(back))


def _log(ctx, action, target, diff, result="ok"):
    store.log("change", action, actor=ctx.admin["username"], ip=ctx.ip, target=target, result=result, detail={"category": "백업", "diff": diff})


def _info():
    try:
        return hclient.call("backup_info", timeout=90), None
    except AppError as exc:
        return None, exc


def when(ts):
    """'2026-12-11 01:30:05' → '12-11(금) 01:30'"""
    try:
        d = datetime.datetime.strptime((ts or "")[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return ts or "-"
    return "%s(%s) %s" % (d.strftime("%m-%d"), WEEK[d.weekday()], d.strftime("%H:%M"))


def next_when(sd):
    """systemd 'Sat 2026-12-12 01:30:00 KST' → '12-12(토) 01:30'"""
    m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", sd or "")
    return when(m.group(1)) if m else "-"


def seg_nav(ctx, cur, n_bad):
    out = []
    for v, label, key in VIEWS:
        badge = '<span class="bk-badge">%d</span>' % n_bad if v == "status" and n_bad else ""
        out.append('<a href="%s" class="bk-seg%s"%s%s>%s%s</a>' % (
            vurl(v), " is-current" if v == cur else "", ' aria-current="page"' if v == cur else "", h(key, "백업 화면"), e(label), badge))
    return '<nav class="bk-segs" aria-label="백업 화면">%s</nav>' % "".join(out)


# ---- 현황 ------------------------------------------------------------------------------
def verdict(ctx, s, alerts, st, err):
    chans = backupnotify.channels(s)
    ask = ""
    if not store.get_meta("backup_notify_asked"):
        ask = ('<div class="bk-ask"%s><p><b>백업 알림을 따로 정할까요?</b> 지금은 실패하면 <b>%s</b>%s.</p><div class="bk-ask-btns">'
               '<form method="post" action="/admin/settings/backup/notify/ask" class="inline">%s<input type="hidden" name="choice" value="keep">'
               '<button class="btn-quiet btn-sm" type="submit">이대로 둠</button></form>'
               '<a class="btn btn-sm" href="%s">따로 정하기</a></div></div>') % (
            h("bk_ask", "백업 알림"), e(" · ".join(chans) or "알림이 꺼져 있습니다"), "로 알립니다" if chans else "",
            _hidden(ctx, vurl("status")), vurl("notify"))
    notify_line = '<p class="bk-v-notify">알림: %s · <a href="%s">바꾸기</a></p>' % (e(" · ".join(chans) or "꺼짐"), vurl("notify"))
    if err:
        return ('<section class="bk-verdict is-bad"%s><div class="bk-v-icon" aria-hidden="true">!</div><div class="bk-v-body"><h2>백업 상태를 읽지 못했습니다</h2>'
                '<p>%s · 원인: %s · 조치: %s</p>%s</div></section>%s') % (h("bk_verdict", "백업 현황"), e(err.message), e(err.cause), e(err.fix), notify_line, ask)
    if not alerts:
        last_ok = st.get("last_ok") or {}
        sub = " · ".join("%s %s" % (lab, when(last_ok.get(k)) if last_ok.get(k) else "아직 안 돎") for k, lab in (("backup", "마지막 시스템 백업"), ("logarchive", "마지막 로그 압축")))
        return ('<section class="bk-verdict is-good"%s><div class="bk-v-icon" aria-hidden="true">✓</div><div class="bk-v-body"><h2>백업 정상</h2>'
                '<p>%s</p>%s</div></section>%s') % (h("bk_verdict", "백업 현황"), e(sub), notify_line, ask)
    bad = [a for a in alerts if a["level"] == "bad"]
    items = "".join('<li><b>%s</b>%s%s</li>' % (e(a["title"]), '<span>원인: %s</span>' % e(a["cause"]) if a.get("cause") else "",
                                                  '<span>조치: %s</span>' % e(a["fix"]) if a.get("fix") else "") for a in alerts)
    return ('<section class="bk-verdict is-%s"%s><div class="bk-v-icon" aria-hidden="true">!</div><div class="bk-v-body"><h2>백업 %s %d건</h2>'
            '<ul class="bk-v-list">%s</ul>%s</div></section>%s') % (
        "bad" if bad else "warn", h("bk_verdict", "백업 현황"), "문제" if bad else "주의", len(alerts), items, notify_line, ask)


def _short(step):
    """현황 카드용 짧은 설명"""
    d = step.get("detail", "")
    if step["step"] == "로컬 저장":
        parts = d.split(" · ")
        return " · ".join(parts[:2] + ["sha256 기록 · 압축 검사 ok"]) if len(parts) >= 2 else d
    if step["step"] == "압축한 원본 지움":
        return "%d개" % len([x for x in d.split(",") if x.strip()])
    return d


def checklist(run, live_names, extra=()):
    """마지막 실행을 '확인 목록'으로: 파일이 저장됐는지, 과정이 잘 끝났는지, 실패면 왜인지. extra: 지금 파일 상태 줄"""
    steps = run.get("steps") or []
    days = [x for x in steps if DAY_STEP.match(x["step"])]
    rows, days_done = [], False
    for x in steps:
        if DAY_STEP.match(x["step"]):
            if days_done:
                continue
            days_done = True
            dd = [DAY_STEP.match(y["step"]).group(1) for y in days]
            ok = all(y["state"] == "good" for y in days)
            size = sum(f.get("size", 0) for f in run.get("files") or [])
            rows.append(("good" if ok else "bad", "날짜별 압축 %d일" % len(dd),
                         "%s%s · 합계 %s · sha256 기록" % (dd[0][5:], (" ~ " + dd[-1][5:]) if len(dd) > 1 else "", backup.human(size)), "", ""))
            continue
        if x["state"] == "good" and x["step"] in QUIET:
            continue
        cause, fix = x.get("cause", ""), x.get("fix", "")
        if x["step"].endswith("로 보냄") and any(y["step"].endswith(" 접속") and y["state"] == "bad" for y in steps):
            cause = fix = ""   # 접속 단계에서 이미 원인·조치를 보여 줬으면 같은 말을 되풀이하지 않는다
        rows.append((x["state"], LABEL.get(x["step"], x["step"]), _short(x), cause, fix))
    if not rows:   # 할 일이 없던 실행 (예: 새로 압축할 날 없음)도 무엇을 했는지 한 줄은 보여 준다
        rows += [(x["state"], LABEL.get(x["step"], x["step"]), _short(x), "", "") for x in steps if x["step"] in ("압축",)]
    sent = any(x["step"].endswith("보냄") for x in steps)
    rows += [r for r in extra if not (sent and r[1].startswith(("로그 서버", "백업 서버")))]
    gone = [f["name"] for f in run.get("files") or [] if "local" in f.get("where", []) and live_names is not None and f["name"] not in live_names]
    if gone:
        rows.append(("warn", "지금 로컬에 없음", ", ".join(gone[:2]), "실행 뒤 누가 지웠거나 보관 기간·개수가 지나 정리됐습니다", "원격 사본이 있는지 '파일' 화면에서 확인하세요"))
    if not rows and run.get("level") == "fail":
        rows.append(("bad", run.get("message") or "실패", "", run.get("cause", ""), run.get("fix", "")))
    icon = {"good": "✓", "bad": "✗", "warn": "!"}
    return '<ul class="bk-checks">%s</ul>' % "".join(
        '<li class="is-%s"><span class="bk-ci" aria-hidden="true">%s</span><div><b>%s</b>%s%s</div></li>' % (
            state or "skip", icon.get(state, "·"), e(label), ' <span class="muted">%s</span>' % e(detail) if detail else "",
            '<div class="bk-why"><span>원인</span>%s%s</div>' % (e(cause), ('<span>조치</span>%s' % e(fix)) if fix else "") if cause or fix else "")
        for state, label, detail, cause, fix in rows)


def job_card(ctx, s, info, st, kind):
    runs = [r for r in backupsvc.runs(60) if r.get("kind") == kind]
    run = runs[0] if runs else None
    tm = ((info or {}).get("timers") or {}).get(kind) or {}
    running = ((info or {}).get("running") or {}).get(kind)
    off = kind == "backup" and not s.get("backup_sys_on")
    title = backup.KIND_LABEL[kind]
    sched = "매일 %s" % (s.get("backup_sys_time") if kind == "backup" else "00:00 (어제 날짜분)")
    if running:
        badge, lv = chip("warn", "실행 중"), "warn"
    elif run:
        lv, lab = LEVEL.get(run.get("level"), ("", run.get("level") or ""))
        badge = chip(lv, lab)
    else:
        badge, lv = chip("", "아직 안 돎"), ""
    if run:
        meta = "%s · %s · %s초 걸림" % (when(run.get("start")), run.get("actor") if run.get("trigger") == "manual" else TRIG.get(run.get("trigger"), ""),
                                     run.get("seconds", 0))
        local = ((info or {}).get("local") or {}).get("system" if kind == "backup" else "logs", [])
        live = {x["name"] for x in local} if info else None
        body = checklist(run, live, live_rows(s, st, kind, local if info else None))
        more = '<details class="bk-more"><summary>단계 전체 %d개</summary>%s</details>' % (len(run.get("steps") or []), steps_table(run.get("steps") or []))
    else:
        meta, body, more = "아직 돈 적이 없습니다", '<p class="muted bk-empty">첫 실행: %s. 바로 확인하려면 오른쪽 아래 버튼을 누르세요.</p>' % e(next_when(tm.get("next"))), ""
    nxt = "꺼짐 (일정 · 보낼 곳에서 켬)" if off else "다음 실행 %s · %s" % (next_when(tm.get("next")), sched)
    btn = ('<form method="post" action="/admin/settings/backup/run" class="inline">%s<input type="hidden" name="kind" value="%s">'
           '<button class="btn-quiet btn-sm js-once" type="submit"%s%s>%s</button></form>') % (
        _hidden(ctx, vurl("status")), kind, h("btn_bk_run" if kind == "backup" else "btn_la_run", "백업 현황"), " disabled" if running else "",
        "지금 백업" if kind == "backup" else "지금 압축")
    return ('<section class="bk-job%s" id="job-%s"%s><header><h3>%s</h3>%s</header><p class="bk-meta">%s</p>%s%s'
            '<footer><span>%s</span>%s</footer></section>') % (
        " is-" + lv if lv and not running else "", kind, h("bk_job_" + kind, "백업 현황"), e(title), badge, e(meta), body, more, e(nxt), btn)


def live_rows(s, st, kind, local):
    """실행 기록과 별개로 '지금' 파일이 제자리에 있는지"""
    rows = []
    name = "backup" if kind == "backup" else "logs"
    if kind == "logarchive" and local is not None:
        yday = (util.now().date() - datetime.timedelta(days=1)).isoformat()
        f = [x for x in local if x["name"].endswith("-%s.tar.gz" % yday)]
        if f:
            rows.append(("good", "어제(%s) 압축 파일 있음" % yday[5:], "%s · %s" % (f[0]["name"], backup.human(f[0]["size"])), "", ""))
        elif (store.get_meta("backup_since") or "9999")[:10] <= yday:
            rows.append(("bad", "어제(%s) 압축 파일 없음" % yday[5:], "", "00:00 압축이 아직 안 됐거나 실패했습니다", "'지금 압축'을 누르고 결과를 보세요"))
    t = (s.get("backup_targets") or {}).get(name) or {}
    if t.get("on"):
        n = (st.get("pending") or {}).get(name, 0)
        who = backup.TARGET_LABEL[name]
        rows.append(("good", "%s에 모두 있음" % who, "실행 기록 기준 · '파일'에서 직접 확인", "", "") if not n else
                    ("bad", "%s로 못 보낸 파일 %d개" % (who, n), "", "로컬에만 있습니다", "'일정·보낼 곳'에서 접속 테스트로 원인을 고치면 다음 실행 때 다시 보냅니다"))
    return rows


def disk_row(info, st, s):
    sp = (info or {}).get("space") or st.get("disk") or {}
    pct = sp.get("pct") or 0
    use = (info or {}).get("usage") or {}
    loc = (info or {}).get("local") or {"system": [], "logs": []}
    lv = "bad" if pct >= 95 else "warn" if pct >= 90 else ""
    return ('<section class="bk-disk%s"%s><div class="bk-disk-head"><b>백업 디스크</b><code>%s</code></div>'
            '<div class="bk-bar%s" role="img" aria-label="사용 %.0f%%"><span style="width:%.1f%%"></span></div>'
            '<div class="bk-disk-nums"><span><b>%.0f%%</b> 사용 · 남은 공간 %s / 전체 %s</span>'
            '<span class="muted">시스템 백업 %d개 %s · 로그 압축 %d일 %s</span></div></section>') % (
        " is-" + lv if lv else "", h("bk_disk", "백업 현황"), e(backup.load_cfg()["local_dir"].replace(backup.config.ROOT, "")),
        " is-" + lv if lv else "", pct, min(pct, 100), pct, e(backup.human(sp.get("free", 0))), e(backup.human(sp.get("total", 0))),
        len(loc["system"]), e(backup.human(use.get("system", 0))), len(loc["logs"]), e(backup.human(use.get("logs", 0))))


def steps_table(steps, group=""):
    """단계표. 원인·조치가 하나도 없으면 그 칸은 뺀다 (좁은 칸에서 읽기 쉽게)"""
    extra = any(x.get("cause") or x.get("fix") for x in steps)
    rows = []
    for x in steps:
        r = [("", e(x["step"])), ("", chip(*STEP.get(x["state"], ("", x["state"])))), ("", e(x.get("detail", "")))]
        if extra:
            r.append(("", e(" · 조치: ".join(v for v in (x.get("cause", ""), x.get("fix", "")) if v))))
        rows.append(r)
    return table(["단계", "결과", "내용"] + (["원인 · 조치"] if extra else []), rows, cls="mini bk-steps", group=group)


def recent_runs(ctx, n=8):
    items = []
    for r in backupsvc.runs(n):
        kind, label = LEVEL.get(r.get("level"), ("", r.get("level") or ""))
        items.append('<details class="bk-run"><summary><span class="num">%s</span><b>%s</b>%s<span class="muted">%s · %s초</span><span class="bk-run-msg">%s</span></summary>'
                     '<div class="bk-run-body">%s</div></details>' % (
                         e(when(r.get("start"))), e(backup.KIND_LABEL.get(r.get("kind"), r.get("kind", ""))), chip(kind, label),
                         e(r.get("actor") if r.get("trigger") == "manual" else TRIG.get(r.get("trigger"), "")), r.get("seconds", 0),
                         e(r.get("message") or ""), steps_table(r.get("steps") or [])))
    return ('<section class="panel bk-recent"%s><h2 id="runs">최근 실행</h2>%s<p class="muted small">더 지난 기록은 <a href="/admin/logs/changes?kind=%%EB%%B0%%B1%%EC%%97%%85">기록 &gt; 변경 이력 (구분: 백업)</a>에 있습니다.</p></section>') % (
        h("bk_runs", "백업 현황"), '<div class="bk-runs">%s</div>' % "".join(items) if items else '<p class="muted">아직 실행한 적이 없습니다.</p>')


def status_view(ctx, s, info, st, alerts, err):
    return (verdict(ctx, s, alerts, st, err) +
            '<div class="bk-jobs">%s%s</div>' % (job_card(ctx, s, info, st, "backup"), job_card(ctx, s, info, st, "logarchive")) +
            disk_row(info, st, s) + recent_runs(ctx))


def schedule_panel(ctx, s, info):
    tm = (info or {}).get("timers") or {}
    sw = '<label class="switch"%s><input type="checkbox" name="sys_on" value="1"%s><span class="switch-ui" aria-hidden="true"></span><span>시스템·설정 백업 %s</span></label>' % (
        h("sw_bk_on", "일정·보관"), " checked" if s.get("backup_sys_on") else "", "켜짐" if s.get("backup_sys_on") else "꺼짐")
    rows = []
    for kind, unit in (("backup", "vpn-otp-backup.timer"), ("logarchive", "vpn-otp-logarchive.timer")):
        t = tm.get(kind) or {}
        ok = t.get("enabled") == "enabled" and t.get("active") == "active"
        rows.append([("", e(backup.KIND_LABEL[kind])), ("", "<code>%s</code>" % unit), ("", e(t.get("calendar") or "-")),
                     ("", chip("good" if ok else ("" if kind == "backup" and not s.get("backup_sys_on") else "bad"),
                               "%s · %s" % (t.get("enabled") or "없음", t.get("active") or "없음"))),
                     (' class="num small"', e(t.get("next") or "-")), (' class="num small"', e(t.get("last") or "-")),
                     ("", e(t.get("result") or "-"))])
    return ('<section class="panel"><h2 id="schedule">일정·보관</h2><p class="sub">저장하면 서버의 systemd 타이머에 바로 등록됩니다. 아래 표는 화면 값이 아니라 '
            'systemd 에서 다시 읽은 실제 등록 상태입니다. 서버가 그 시각에 꺼져 있었으면 켜진 뒤 바로 돕니다.</p>'
            '<form class="stack form-wide" method="post" action="/admin/settings/backup">%s<input type="hidden" name="section" value="schedule">%s'
            '<div class="row3">%s%s%s</div><div class="row3">%s<div></div><div></div></div>'
            '<div class="actions"><button class="btn" type="submit"%s>일정·보관 저장</button></div></form>%s</section>') % (
        _hidden(ctx, vurl("settings") + "#schedule"), sw,
        field("시스템·설정 백업 시각 (매일)", inp("sys_time", s.get("backup_sys_time") or "01:30", "time", required="required"), "f_bk_time", "일정·보관",
              hint="00:00 은 로그 압축이 도는 시각이라 피하는 게 좋습니다"),
        field("시스템 백업 보관 개수 (로컬)", inp("sys_keep", s.get("backup_sys_keep"), "number", min="1", max="365"), "f_bk_keep", "일정·보관",
              hint="넘으면 오래된 것부터 지움. 백업 서버 쪽은 지우지 않음"),
        field("로그 압축 로컬 보관 일수", inp("log_keep", s.get("backup_log_keep"), "number", min="1", max="3650"), "f_la_keep", "일정·보관",
              hint="로그 서버가 켜져 있으면 보내기 전에는 지우지 않음"),
        field("로그 압축 시각", inp("la_time", "매일 00:00 (어제 날짜분)", readonly="readonly"), "f_la_time", "일정·보관"),
        h("btn_bk_sched", "일정·보관"),
        table(["작업", "systemd 타이머", "등록된 일정", "상태", "다음 실행", "마지막 실행", "마지막 결과"], rows, cls="mini", th_keys={"등록된 일정": "th_bk_cal"}, group="일정·보관"))


def target_panel(ctx, s, info, name):
    t = dict(backup.default_cfg()["targets"][name], **((s.get("backup_targets") or {}).get(name) or {}))
    who = backup.TARGET_LABEL[name]
    what = "시스템·설정 백업" if name == "backup" else "날짜별 로그 압축"
    pinned = ((info or {}).get("pinned") or {}).get(name)
    has_pw = ((info or {}).get("secret") or {}).get(name)
    test = json.loads(store.get_meta("backup_test:" + name) or "null")
    sw = '<label class="switch"%s><input type="checkbox" name="on" value="1"%s><span class="switch-ui" aria-hidden="true"></span><span>%s로 보내기 %s</span></label>' % (
        h("sw_bk_target", who), " checked" if t.get("on") else "", e(who), "켜짐" if t.get("on") else "꺼짐")
    form = ('<form class="stack" method="post" action="/admin/settings/backup">%s<input type="hidden" name="section" value="target"><input type="hidden" name="name" value="%s">%s'
            '<div class="row2">%s%s</div><div class="row2">%s%s</div><div class="row2">%s%s</div>%s'
            '<div class="actions"><button class="btn" type="submit"%s>%s 저장</button></div></form>') % (
        _hidden(ctx, vurl("settings") + "#t-" + name), name, sw,
        field("방식", sel("mode", [("ssh", "SSH · 키 인증 (권장)"), ("daemon", "rsync 데몬 · 비밀번호")], t.get("mode")), "f_bk_mode", who),
        field("주소", inp("host", t.get("host"), placeholder="예: %s.example.com" % ("backup" if name == "backup" else "logs"), maxlength="253"), "f_bk_host", who),
        field("포트", inp("port", t.get("port") or 22, "number", min="1", max="65535"), "f_bk_port", who, hint="SSH 22 · rsync 데몬 873"),
        field("계정", inp("user", t.get("user"), placeholder="예: vpnbackup", maxlength="32", autocomplete="off"), "f_bk_user", who,
              hint="SSH: 상대 서버 리눅스 계정 · 데몬: rsyncd.secrets 계정"),
        field("보관 폴더", inp("path", t.get("path"), placeholder="예: /srv/backup/vpn-otp" if name == "backup" else "예: /srv/logs/vpn-otp", maxlength="200"), "f_bk_path", who,
              hint="SSH: 상대 서버 절대 경로 · 데몬: 모듈 안 하위 폴더(없으면 비움)"),
        field("rsync 모듈 (데몬만)", inp("module", t.get("module"), placeholder="예: vpnotp", maxlength="64"), "f_bk_module", who),
        field("rsync 비밀번호 (데몬만)", inp("password", "", "password", autocomplete="new-password", maxlength="200",
                                             placeholder="설정됨 · 바꿀 때만 입력" if has_pw else "설정 안 됨"), "f_bk_secret", who,
              hint="서버 %s 에 root 600 으로만 저장, 화면·기록에 남기지 않음 · 지우려면 '-' 하나" % backup.pass_file(name).replace(backup.config.ROOT, "")),
        h("btn_bk_target_save", who), e(who))
    act = ('<div class="actions bk-tools">'
           '<form method="post" action="/admin/settings/backup/test" class="inline">%s<input type="hidden" name="name" value="%s">'
           '<button class="btn-quiet js-once" type="submit"%s>접속 테스트</button></form>%s'
           '<a class="btn-quiet" href="%s?v=files&amp;files=%s&amp;remote=1"%s>%s 파일 목록</a></div>') % (
        _hidden(ctx, vurl("settings") + "#t-" + name), name, h("btn_bk_test", who),
        ('<form method="post" action="/admin/settings/backup/hostkey" class="inline">%s<input type="hidden" name="name" value="%s">'
         '<button class="btn-quiet" type="submit"%s>이 호스트 키 믿기</button></form>') % (_hidden(ctx, vurl("settings") + "#t-" + name), name, h("btn_bk_hostkey", who))
        if t.get("mode") != "daemon" and t.get("host") else "",
        BACK, "system" if name == "backup" else "logs", h("btn_bk_remote", who), e(who))
    facts = '<p class="muted small">%s · %s</p>' % (
        "호스트 키: " + ("믿기로 한 키 있음" if pinned else "아직 없음 (접속 테스트 → 지문 확인 → '이 호스트 키 믿기')") if t.get("mode") != "daemon" else "rsync 데몬: 전송이 암호화되지 않습니다. 사내망 전용 구간에서만 쓰세요",
        "rsync 비밀번호 " + ("설정됨" if has_pw else "없음") if t.get("mode") == "daemon" else "SSH 키: 이 화면 아래 '이 서버의 SSH 공개키'")
    res = ""
    if test:
        res = '<h3 class="bk-h3">접속 테스트 결과 <span class="muted small">%s · %s</span></h3>%s' % (
            e(util.short_ts(test.get("ts"))), e(test.get("by", "")), steps_table(test.get("steps", []), who))
    return '<section class="panel" id="t-%s"%s><h2>%s <span class="muted small">%s</span></h2>%s%s%s%s</section>' % (
        name, h("bk_target_" + name, who), e(who), e(what), form, facts, act, res)


def key_panel(ctx, info):
    k = (info or {}).get("key") or {}
    if k.get("error"):
        body = note("bad", "SSH 키를 만들지 못했습니다", k["error"], "서버에 openssh-client 가 있는지 확인하세요 (apt install openssh-client)")
    else:
        body = ('<p class="sub">SSH 방식이면 상대 서버(백업 서버·로그 서버) 계정의 <code>~/.ssh/authorized_keys</code> 에 아래 한 줄을 넣으세요. '
                '개인키(<code>/etc/vpn-otp/backup_ssh/id_ed25519</code>, root 600)는 서버 밖으로 나가지 않습니다.</p>'
                '<pre class="bk-key"><code class="copy"%s>%s</code></pre><p class="muted small">지문 %s · 눌러서 복사</p>'
                '<details class="org-more"><summary>상대 서버에서 이 키로 할 수 있는 일을 보관 폴더로 묶기 (권장)</summary>'
                '<p class="small">rsync 3.2.4 이상이 있는 상대 서버면 authorized_keys 줄 앞에 <code>command="rrsync /srv/backup/vpn-otp",restrict</code> 를 붙이면 '
                '이 키로는 그 폴더 안 rsync 만 됩니다. 이렇게 묶으면 접속 테스트의 \'용량\' 단계는 df 를 못 써서 \'확인 필요\'로 나옵니다.</p></details>'
                '<form method="post" action="/admin/settings/backup/key" class="inline" data-confirm="키를 새로 만들면 상대 서버의 authorized_keys 도 새 줄로 바꿔야 합니다. 계속할까요?">'
                '%s<input type="hidden" name="renew" value="1"><button class="btn-quiet btn-sm" type="submit"%s>키 새로 만들기</button></form>') % (
            h("bk_pubkey", "SSH 키"), e(k.get("public") or ""), e(k.get("fingerprint") or "-"), _hidden(ctx, vurl("settings") + "#key"), h("btn_bk_rekey", "SSH 키"))
    return '<section class="panel"><h2 id="key">이 서버의 SSH 공개키</h2>%s</section>' % body


def files_panel(ctx, s, info, st):
    which = "logs" if ctx.arg("files") == "logs" else "system"
    name = "logs" if which == "logs" else "backup"
    local = ((info or {}).get("local") or {}).get(which, [])
    uploaded = set((st.get("uploaded") or {}).get(name, []))
    on = ((s.get("backup_targets") or {}).get(name) or {}).get("on")
    remote, rerr, df = None, None, None
    if ctx.arg("remote") == "1" and on:
        try:
            r = hclient.call("backup_remote", name=name, timeout=150)
            remote = {}
            for x in r["items"]:
                base = x["name"].rsplit("/", 1)[-1]
                if not x["dir"] and (backup.NAME_SYS if which == "system" else backup.NAME_LOG).match(base):
                    remote[base] = x
            df = r.get("df")
            store.log("web", "백업 원격 목록 확인", actor=ctx.admin["username"], ip=ctx.ip, target=backup.TARGET_LABEL[name],
                      detail={"note": "파일 %d개" % len(remote)})
        except AppError as exc:
            rerr = exc
    names = sorted({x["name"] for x in local} | set(remote or {}), reverse=True)
    lmap = {x["name"]: x for x in local}
    rows = []
    for n in names[:120]:
        lx, rx = lmap.get(n), (remote or {}).get(n)
        if remote is not None:
            rcell = chip("good", "있음 · 크기 같음") if rx and lx and rx["size"] == lx["size"] else chip("bad", "크기 다름") if rx and lx else \
                chip("", "원격에만 있음") if rx else chip("bad", "없음") if on else chip("", "-")
        else:
            rcell = (chip("good", "보냄 (실행 기록)") if n in uploaded else chip("bad", "안 보냄")) if on else chip("", "끔")
        verify = ('<form method="post" action="/admin/settings/backup/verify" class="inline">%s<input type="hidden" name="kind" value="%s"><input type="hidden" name="file" value="%s">'
                  '<button class="btn-quiet btn-sm" type="submit"%s>검사</button></form>') % (_hidden(ctx, vurl("files", "&files=" + which)), which, e(n), h("btn_bk_verify", "파일 목록")) if lx else ""
        x = lx or rx
        rows.append([(' class="id small"', e(n)), (' class="num"', e(backup.human(x["size"]))), (' class="num small"', e((x.get("mtime") or "")[:16])),
                     ("", chip("good", "있음") if lx else chip("", "없음 (보관 기간 지나 지움)")), ("", rcell), ("", verify)])
    tabs_html = '<nav class="tabs" role="tablist" aria-label="파일 종류">%s</nav>' % "".join(
        '<a role="tab" href="%s?v=files&amp;files=%s" aria-selected="%s" class="tab%s">%s</a>' % (BACK, k, "true" if k == which else "false", " is-current" if k == which else "", lab)
        for k, lab in (("system", "시스템·설정 백업"), ("logs", "로그 압축")))
    head = ""
    if rerr:
        head = note("bad", "%s 파일 목록을 가져오지 못했습니다" % backup.TARGET_LABEL[name], rerr.cause, rerr.fix)
    elif remote is not None:
        head = note("ok", "%s에서 실제로 읽은 목록과 비교했습니다 (파일 %d개%s)" % (backup.TARGET_LABEL[name], len(remote),
                    ", 남은 공간 %s / %.0f%% 사용" % (backup.human(df["free"]), df["pct"]) if df else ""))
    elif on:
        head = '<p class="muted small">원격 칸은 실행 기록 기준입니다. <a href="%s?v=files&amp;files=%s&amp;remote=1"%s>%s에서 실제 목록 읽어 비교하기</a></p>' % (
            BACK, which, h("btn_bk_remote", "파일 목록"), e(backup.TARGET_LABEL[name]))
    raw = ""
    if which == "logs":
        rr = [[(' class="id small"', e(x["name"])), ("", e(x["day"] or "옛 이름 (업그레이드 전)")), (' class="num"', e(backup.human(x["size"])))]
              for x in (info or {}).get("raw", [])]
        raw = ('<details class="org-more"%s><summary>서버에 남은 VPN 기록 원본 (압축 전) %d개</summary><p class="small muted">오늘 파일은 FreeRADIUS 가 쓰는 중입니다. '
               '지난 날짜 파일은 압축되고 관리 웹이 다 읽은 뒤 지워집니다.</p>%s</details>') % (h("bk_raw", "파일 목록"), len(rr), table(["파일", "날짜", "크기"], rr, cls="mini"))
    more = '<p class="muted small">최근 120개만 보여 줍니다 (전체 %d개)</p>' % len(names) if len(names) > 120 else ""
    return '<section class="panel"%s><h2 id="files">파일 목록</h2>%s%s%s%s%s</section>' % (
        h("bk_files", "파일 목록"), tabs_html, head,
        table(["파일", "크기", "만든 시각", "로컬", backup.TARGET_LABEL[name], "검사"], rows, cls="mini", th_keys={"검사": "th_bk_verify"}, group="파일 목록"), more, raw)


def notify_panel(ctx, s):
    url = backupnotify.hook_url()
    admins = backupnotify.admin_emails()
    who = ", ".join(ctx.m("mail", a) for a in admins[:3]) + (" 외 %d명" % (len(admins) - 3) if len(admins) > 3 else "")
    custom = s.get("backup_notify_to") == "custom"

    def sw(name, on, label, key):
        return '<label class="switch"%s><input type="checkbox" name="%s" value="1"%s><span class="switch-ui" aria-hidden="true"></span><span>%s</span></label>' % (
            h(key, "백업 알림"), name, " checked" if on else "", e(label))

    def radio(value, label, sub, checked):
        return '<label class="bk-radio"><input type="radio" name="to" value="%s"%s><span><b>%s</b>%s</span></label>' % (
            value, " checked" if checked else "", e(label), '<span class="muted small">%s</span>' % e(sub) if sub else "")

    def check(name, on, label, sub, disabled=False):
        return '<label class="bk-check"><input type="checkbox" name="%s" value="1"%s%s><span>%s<span class="muted small">%s</span></span></label>' % (
            name, " checked" if on else "", " disabled" if disabled else "", e(label), e(sub))
    mail = ('<div class="bk-nblock"><h3>메일</h3>%s<fieldset class="bk-radios"%s><legend>받는 사람</legend>%s%s%s</fieldset></div>') % (
        sw("notify_on", s.get("backup_notify_on"), "메일로 받기", "sw_bk_notify"), h("f_bk_notify_to", "백업 알림"),
        radio("admins", "관리자 권한 전원", "%d명%s" % (len(admins), (" · " + who) if who else " · 관리자 권한 계정에 메일이 없습니다"), not custom),
        radio("custom", "따로 정하기", "백업 담당자만 받을 때", custom),
        '<div class="bk-emails">%s<p class="muted small">한 줄에 하나 (최대 20개). 설정 &gt; 메일의 허용 도메인만 보낼 수 있습니다.</p></div>' % textarea(
            "emails", s.get("backup_notify_emails") or [], 3, "backup-team@example.com"))
    hook = ('<div class="bk-nblock"><h3>웹훅 <span class="muted small">선택</span></h3>%s%s%s%s</div>') % (
        sw("hook_on", s.get("backup_hook_on") and bool(url), "웹훅으로 보내기", "sw_bk_hook"),
        field("주소", inp("hook_url", "", placeholder=("설정됨: %s · 바꿀 때만 입력" % backupnotify.mask_url(url)) if url else "https://hooks.example.com/vpn-otp/…",
                         maxlength="500", autocomplete="off"), "f_bk_hook_url", "백업 알림", hint="화면·기록에는 주소 앞부분만 남깁니다 · 지우려면 '-' 하나"),
        field("보내는 형식", sel("hook_format", [("json", "JSON (문제·원인·조치 전체)"), ("text", "메신저 호환 {\"text\": …}")], s.get("backup_hook_format") or "json"),
              "f_bk_hook_format", "백업 알림"),
        field("서명 비밀값 (선택)", inp("hook_secret", "", "password", autocomplete="new-password", maxlength="200",
                                        placeholder="설정됨 · 바꿀 때만 입력" if backupnotify.hook_secret() else "없음"), "f_bk_hook_secret", "백업 알림",
              hint="넣으면 X-Vpnotp-Signature: sha256=<HMAC> 머리글을 붙입니다 · 지우려면 '-' 하나"))
    when_ = ('<div class="bk-nblock bk-when"%s><h3>알릴 때</h3>%s%s%s</div>') % (
        h("f_bk_notify_when", "백업 알림"),
        check("x_fail", True, "실패하거나 백업이 안 돌 때", " · 항상 (실패, 일정 미등록, 26시간째 없음, 어제 압축 없음, 못 보낸 파일, 디스크 95%)", True),
        check("notify_warn", s.get("backup_notify_warn"), "주의도 알림", " · 원본 남김, 디스크 90%, 오래 도는 작업"),
        check("notify_recover", s.get("backup_notify_recover"), "정상으로 돌아오면 알림", " · 문제가 모두 풀렸을 때 한 번"))
    form = ('<form class="stack" id="bk-nform" method="post" action="/admin/settings/backup/notify">%s<div class="bk-ngrid">%s%s</div>%s</form>') % (
        _hidden(ctx, vurl("notify")), mail, hook, when_)
    # 저장 버튼과 시험 버튼을 한 줄에 (저장 버튼은 form 속성으로 위 폼을 보냄)
    tests = '<div class="bk-nactions"><button class="btn" type="submit" form="bk-nform"%s>알림 저장</button>%s</div>' % (h("btn_bk_notify_save", "백업 알림"), ''.join(('<form method="post" action="/admin/settings/backup/notify/test" class="inline">%s<input type="hidden" name="channel" value="%s">'
                 '<button class="btn-quiet js-once" type="submit"%s>%s</button></form>') % (_hidden(ctx, vurl("notify")), ch, h(key, "백업 알림"), lab)
                for ch, lab, key in (("mail", "시험 메일 보내기", "btn_bk_test_mail"), ("hook", "시험 웹훅 보내기", "btn_bk_test_hook"))))
    hist = backupnotify.history(8)
    rows = [[(' class="num small"', e(when(x["ts"]))), ("", e(x["channel"])), ("", e(ctx.m("mail", x["to"]) if x["channel"] == "메일" else x["to"])),
             ("", e(x["what"])), ("", chip("good", "보냄") if x["ok"] else chip("bad", "못 보냄")), ("", e(x["cause"]))] for x in hist]
    return ('<section class="panel"%s><h2>백업 알림</h2><p class="sub">실패하거나 백업이 안 돌면 알려 줍니다. 같은 문제는 한 번만 보내고, 모두 못 보냈으면 30분 뒤 다시 보냅니다.</p>'
            '%s%s<h3 class="bk-h3">최근 보낸 알림</h3>%s</section>') % (
        h("bk_notify", "백업 알림"), form, tests,
        table(["시각", "곳", "받는 곳", "내용", "결과", "원인"], rows, cls="mini", group="백업 알림") if rows else '<p class="muted">아직 보낸 알림이 없습니다.</p>')


@route("GET", r"/admin/settings/backup")
def backup_page(ctx):
    s = store.settings_all()
    v = ctx.arg("v") if ctx.arg("v") in {x[0] for x in VIEWS} else ("files" if ctx.arg("files") else "status")
    backupsvc.import_runs()
    info, err = (None, None) if v == "notify" else _info()
    st = (info or {}).get("state") or backupsvc.state()
    if info:
        alerts = backupsvc.compute_alerts(st=st, tinfo={"timers": info["timers"]}, s=s)
    else:
        alerts = backupsvc.alerts()
    nerr = backupnotify.last_error()
    if nerr:
        alerts = alerts + [{"level": "warn", "title": "백업 알림을 보내지 못했습니다 (%s)" % nerr["channel"], "cause": nerr["cause"], "fix": nerr["fix"], "key": "notify"}]
    n_bad = len(alerts)
    head = shead(ctx, "backup") + seg_nav(ctx, v, n_bad)
    if v == "status":
        body = status_view(ctx, s, info, st, alerts, err)
    elif v == "files":
        body = (note("bad", "서버에서 백업 상태를 읽지 못했습니다: " + err.message, err.cause, err.fix) if err else "") + files_panel(ctx, s, info, st)
    elif v == "settings":
        body = ((note("bad", "서버에서 백업 상태를 읽지 못했습니다: " + err.message, err.cause, err.fix) if err else "") + schedule_panel(ctx, s, info) +
                '<div class="bk-targets">%s%s</div>' % (target_panel(ctx, s, info, "backup"), target_panel(ctx, s, info, "logs")) + key_panel(ctx, info))
    else:
        body = notify_panel(ctx, s)
    return page(ctx, "설정 · 백업", "settings", head + body, "page_backup")


MAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


@route("POST", r"/admin/settings/backup/notify")
def backup_notify_save(ctx):
    cur = store.settings_all()
    to = "custom" if ctx.arg("to") == "custom" else "admins"
    emails = []
    for x in re.split(r"[\s,;]+", ctx.arg("emails")):
        x = x.strip()
        if x and x.lower() not in [y.lower() for y in emails]:
            emails.append(x)
    bad = [x for x in emails if not MAIL_RE.match(x)]
    if bad:
        raise AppError("메일 주소가 맞지 않습니다", ", ".join(ctx.m("mail", x) for x in bad[:3]), "user@example.com 처럼 한 줄에 하나씩 넣으세요")
    if len(emails) > 20:
        raise AppError("받는 사람이 너무 많습니다", "%d개" % len(emails), "20개 이하로 줄이세요. 여러 사람이면 팀 메일 주소 하나를 쓰세요")
    blocked = [x for x in emails if not util.domain_allowed(x, cur.get("mail_domains"))]
    if blocked:
        raise AppError("메일 허용 도메인이 아닌 주소가 있습니다", ", ".join(ctx.m("mail", x) for x in blocked[:3]),
                       "회사 도메인 주소로 바꾸거나, 맞는 도메인이면 설정 > 메일 > 허용 도메인에 추가하세요")
    on = ctx.arg("notify_on") == "1"
    if on and to == "custom" and not emails:
        raise AppError("받는 사람이 없습니다", "'따로 정하기'를 골랐는데 메일 주소가 비었습니다", "주소를 넣거나 '관리자 권한 전원'을 고르세요")
    if on and to == "admins" and not backupnotify.admin_emails():
        raise AppError("받는 사람이 없습니다", "관리자 권한 계정에 메일 주소가 없습니다", "설정 > 관리자·권한에서 메일을 넣거나 '따로 정하기'를 고르세요")
    url_in, sec_in = ctx.arg("hook_url").strip(), ctx.arg("hook_secret")
    hook_on = ctx.arg("hook_on") == "1"
    new_url = None if not url_in else ("" if url_in == "-" else backupnotify.check_url(url_in))
    if hook_on and not (new_url if new_url is not None else backupnotify.hook_url()):
        raise AppError("웹훅 주소가 없습니다", "'웹훅으로 보내기'를 켰는데 주소가 비었습니다", "받는 쪽에서 만든 웹훅 주소를 넣으세요")
    backupnotify.set_hook(new_url, None if not sec_in else ("" if sec_in == "-" else sec_in))
    new = {"backup_notify_on": on, "backup_notify_to": to, "backup_notify_emails": emails, "backup_notify_warn": ctx.arg("notify_warn") == "1",
           "backup_notify_recover": ctx.arg("notify_recover") == "1", "backup_hook_on": hook_on,
           "backup_hook_format": "text" if ctx.arg("hook_format") == "text" else "json"}
    changed = []
    for k, val in new.items():
        if cur.get(k) != val:
            store.set_setting(k, val)
            changed.append("%s %s → %s" % (k, util.mask_emails(json.dumps(cur.get(k), ensure_ascii=False)), util.mask_emails(json.dumps(val, ensure_ascii=False))))
    if new_url is not None:
        changed.append("웹훅 주소 %s" % ("지움" if not new_url else "→ " + backupnotify.mask_url(new_url)))
    if sec_in:
        changed.append("서명 비밀값 %s (값은 남기지 않음)" % ("지움" if sec_in == "-" else "바꿈"))
    store.set_meta("backup_notify_asked", "1")
    if not (on or hook_on):
        store.set_meta("backup_notified", "{}")
    if changed:
        _log(ctx, "백업 알림 설정 변경", "백업 알림", " · ".join(changed))
    chans = backupnotify.channels()
    return redirect(vurl("notify"), {"kind": "ok", "title": "알림 저장했습니다" if changed else "알림: 바뀐 값이 없습니다",
                                    "fix": "보내는 곳: " + (" · ".join(chans) or "없음 (화면 경고만)") + " · '시험 보내기'로 실제로 오는지 확인하세요"})


@route("POST", r"/admin/settings/backup/notify/test")
def backup_notify_test(ctx):
    ch = "hook" if ctx.arg("channel") == "hook" else "mail"
    sample = [{"level": "bad", "title": "(시험) 시스템·설정 백업 실패", "cause": "알림 시험용 내용입니다", "fix": "할 일 없음", "key": "test"}]
    res = backupnotify.send("test", sample, sample, actor=ctx.admin["username"], ip=ctx.ip, only=ch)
    backupnotify._record(res)
    bad = [r for r in res if r["result"] != "sent"]
    label = "시험 메일" if ch == "mail" else "시험 웹훅"
    if bad:
        b = bad[0]
        return redirect(vurl("notify"), {"kind": "bad", "title": "%s 보내기 실패 (%d곳 중 %d곳)" % (label, len(res), len(bad)),
                                        "cause": "%s%s" % (ctx.m("mail", b["to"]) + ": " if b["to"] and ch == "mail" else "", b["cause"]), "fix": b["fix"]})
    return redirect(vurl("notify"), {"kind": "ok", "title": "%s 보냈습니다 (%d곳)" % (label, len(res)),
                                    "fix": "받는 곳: " + ", ".join(ctx.m("mail", r["to"]) if ch == "mail" else r["to"] for r in res)})


@route("POST", r"/admin/settings/backup/notify/ask")
def backup_notify_ask(ctx):
    store.set_meta("backup_notify_asked", "1")
    _log(ctx, "백업 알림 확인", "백업 알림", "기본값 그대로 둠: " + (" · ".join(backupnotify.channels()) or "꺼짐"))
    return redirect(vurl("status"), {"kind": "ok", "title": "알림은 지금 설정 그대로 둡니다", "fix": "바꾸려면 '알림' 화면에서 언제든 바꿀 수 있습니다"})


def _num(ctx, name, lo, hi, label):
    v = ctx.arg(name).strip()
    try:
        n = int(v)
    except ValueError:
        raise AppError("%s 값이 숫자가 아닙니다" % label, "값: %s" % (v or "비어 있음"), "%d~%d 사이 숫자를 넣으세요" % (lo, hi))
    if not lo <= n <= hi:
        raise AppError("%s 값이 범위를 벗어났습니다" % label, "값: %d" % n, "%d~%d 사이로 넣으세요" % (lo, hi))
    return n


def _apply(ctx, new_settings, what, back):
    """검사 → 서버 반영(도우미) → 성공하면 DB 저장. 서버 반영이 실패하면 DB 도 바꾸지 않는다."""
    cur = store.settings_all()
    trial = dict(cur, **new_settings)
    c = backupsvc.clean(backupsvc.cfg_from_settings(trial))
    r = hclient.call("backup_apply", cfg=c, timeout=90)
    changed = []
    for k, v in new_settings.items():
        if cur.get(k) != v:
            store.set_setting(k, v)
            if k == "backup_targets":
                for n in backup.TARGETS:
                    a, b = (cur.get(k) or {}).get(n) or {}, v.get(n) or {}
                    diff = ["%s %s → %s" % (f, a.get(f, ""), b.get(f, "")) for f in ("on", "mode", "host", "port", "user", "path", "module") if a.get(f) != b.get(f)]
                    if diff:
                        changed.append("%s: %s" % (backup.TARGET_LABEL[n], ", ".join(diff)))
            else:
                changed.append("%s %s → %s" % (k, cur.get(k), v))
    store.set_meta("backup_pushed", backupsvc._hash(c))
    if not store.get_meta("backup_since"):
        store.set_meta("backup_since", util.ts())
    store.set_meta("backup_timers", json.dumps({"ts": util.ts(), "timers": r.get("timers", {})}, ensure_ascii=False))
    if changed:
        _log(ctx, "백업 설정 변경", what, " · ".join(changed))
    t = r.get("timers", {})
    fix = "systemd 등록: 시스템 백업 %s (%s) · 로그 압축 %s (%s)" % (
        (t.get("backup") or {}).get("calendar") or "-", (t.get("backup") or {}).get("enabled") or "-",
        (t.get("logarchive") or {}).get("calendar") or "-", (t.get("logarchive") or {}).get("enabled") or "-")
    return redirect(back, {"kind": "ok", "title": "%s 저장했습니다" % what if changed else "%s: 바뀐 값이 없습니다" % what, "fix": fix})


@route("POST", r"/admin/settings/backup")
def backup_post(ctx):
    sec = ctx.arg("section")
    if sec == "schedule":
        new = {"backup_sys_on": ctx.arg("sys_on") == "1", "backup_sys_time": ctx.arg("sys_time").strip()[:5],
               "backup_sys_keep": _num(ctx, "sys_keep", 1, 365, "시스템 백업 보관 개수"), "backup_log_keep": _num(ctx, "log_keep", 1, 3650, "로그 압축 보관 일수")}
        return _apply(ctx, new, "백업 일정·보관", vurl("settings") + "#schedule")
    if sec == "target":
        name = ctx.arg("name")
        if name not in backup.TARGETS:
            raise AppError("알 수 없는 대상입니다", name, "")
        tg = json.loads(json.dumps(store.setting("backup_targets") or {}))
        mode = "daemon" if ctx.arg("mode") == "daemon" else "ssh"
        port = ctx.arg("port").strip()
        tg[name] = {"on": ctx.arg("on") == "1", "mode": mode, "host": ctx.arg("host").strip(), "user": ctx.arg("user").strip(),
                    "path": ctx.arg("path").strip().rstrip("/") or ("" if mode == "daemon" else ""), "module": ctx.arg("module").strip(),
                    "port": int(port) if port.isdigit() else (873 if mode == "daemon" else 22)}
        if mode == "daemon" and tg[name]["port"] == 22:
            tg[name]["port"] = 873
        pw = ctx.arg("password")
        resp = _apply(ctx, {"backup_targets": tg}, backup.TARGET_LABEL[name], vurl("settings") + "#t-" + name)
        if pw:
            hclient.call("backup_secret", name=name, password="" if pw == "-" else pw, timeout=30)
            _log(ctx, "rsync 비밀번호 " + ("지움" if pw == "-" else "바꿈"), backup.TARGET_LABEL[name], "값은 남기지 않음")
        return resp
    raise AppError("알 수 없는 저장 요청입니다", sec, "화면을 새로 고치세요")


@route("POST", r"/admin/settings/backup/test")
def backup_test(ctx):
    name = ctx.arg("name")
    if name not in backup.TARGETS:
        raise AppError("알 수 없는 대상입니다", name, "")
    r = hclient.call("backup_test", name=name, timeout=200)
    steps = r.get("steps", [])
    store.set_meta("backup_test:" + name, json.dumps({"ts": util.ts(), "by": ctx.admin["username"], "steps": steps}, ensure_ascii=False))
    bad = [x for x in steps if x["state"] == "bad"]
    warn = [x for x in steps if x["state"] == "warn"]
    store.log("web", "백업 접속 테스트", actor=ctx.admin["username"], ip=ctx.ip, target=backup.TARGET_LABEL[name], result="fail" if bad else "ok",
              detail={"steps": [[x["step"], x["state"]] for x in steps]})
    first = (bad or warn or [None])[0]
    if first:
        return redirect(vurl("settings") + "#t-" + name, {"kind": "bad" if bad else "warn", "title": "%s 접속 테스트: %s 단계에서 %s" % (
            backup.TARGET_LABEL[name], first["step"], "실패" if bad else "확인 필요"), "cause": first.get("cause", ""), "fix": first.get("fix", "")})
    return redirect(vurl("settings") + "#t-" + name, {"kind": "ok", "title": "%s 접속 테스트 통과 (%d단계)" % (backup.TARGET_LABEL[name], len(steps)),
                                         "fix": " → ".join(x["step"] for x in steps)})


@route("POST", r"/admin/settings/backup/hostkey")
def backup_hostkey(ctx):
    name = ctx.arg("name")
    if name not in backup.TARGETS:
        raise AppError("알 수 없는 대상입니다", name, "")
    r = hclient.call("backup_hostkey", name=name, act="trust", timeout=60)
    fps = r.get("fingerprints", [])
    _log(ctx, "백업 호스트 키 믿기", backup.TARGET_LABEL[name], " / ".join(fps)[:400])
    return redirect(vurl("settings") + "#t-" + name, {"kind": "ok", "title": "%s 호스트 키를 믿기로 했습니다" % backup.TARGET_LABEL[name],
                                         "fix": "지문: " + " / ".join(fps)[:300] + " · 다시 접속 테스트를 누르세요"})


@route("POST", r"/admin/settings/backup/key")
def backup_key(ctx):
    r = hclient.call("backup_key", renew=ctx.arg("renew") == "1", timeout=60)
    _log(ctx, "백업 SSH 키 새로 만듦", "SSH 키", "지문 %s" % r.get("fingerprint", ""))
    return redirect(vurl("settings") + "#key", {"kind": "warn", "title": "SSH 키를 새로 만들었습니다", "fix": "상대 서버의 authorized_keys 를 새 공개키로 바꾸고 접속 테스트를 하세요"})


@route("POST", r"/admin/settings/backup/run")
def backup_run(ctx):
    kind = ctx.arg("kind")
    if kind not in backup.KIND_LABEL:
        raise AppError("알 수 없는 작업입니다", kind, "")
    hclient.call("backup_start", kind=kind, actor=ctx.admin["username"], timeout=40)
    store.log("web", "백업 지금 실행", actor=ctx.admin["username"], ip=ctx.ip, target=backup.KIND_LABEL[kind])
    return redirect(vurl("status") + "#job-" + kind, {"kind": "ok", "title": "%s을 시작했습니다" % backup.KIND_LABEL[kind],
                                      "fix": "서버에서 따로 돕니다. 1~2분 뒤 이 화면을 새로 고치면 카드에 결과가 나옵니다"})


@route("POST", r"/admin/settings/backup/verify")
def backup_verify(ctx):
    kind = "logs" if ctx.arg("kind") == "logs" else "system"
    r = hclient.call("backup_verify", kind=kind, file=ctx.arg("file"), timeout=300)
    store.log("web", "백업 파일 검사", actor=ctx.admin["username"], ip=ctx.ip, target=ctx.arg("file")[:120], result="ok" if r.get("ok") else "fail")
    back = vurl("files", "&files=" + kind)
    man = r.get("manifest") or {}
    if r.get("ok"):
        return redirect(back, {"kind": "ok", "title": "검사 통과: %s" % ctx.arg("file"), "fix": "sha256 %s… 일치 · 안에 든 항목 %d개 · 만든 시각 %s" % (
            r["sha256"][:16], r.get("members", 0), man.get("created", "-"))})
    return redirect(back, {"kind": "bad", "title": "검사 실패: %s" % ctx.arg("file"),
                           "cause": "sha256 이 .sha256 파일과 다릅니다" if r.get("sha_match") is False else "MANIFEST.json 이 없습니다",
                           "fix": "이 파일은 쓰지 말고 다른 날짜 파일이나 원격 사본을 쓰세요"})
