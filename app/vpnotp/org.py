"""부서·조직도: 부서 나무, 부서장, 사람 배치, 파일로 올리기, 서버 계정 설명(/etc/passwd GECOS "이름,부서") 맞추기.

부서 이름은 조직도 전체에서 하나뿐이어야 한다 (파일로 올릴 때 이름으로 찾기 때문).
"""
import json
import os
import re

from . import hclient, importer, store, util
from .errors import AppError

NAME_BAD = re.compile(r"[:,=\n\r\t/<>]")
MAX_DEPTS = 1000
MAX_ROWS = 3000


# ---- 읽기 --------------------------------------------------------------------------
def all_depts():
    return store.q("SELECT * FROM depts ORDER BY name")


def get(dept_id):
    try:
        return store.q1("SELECT * FROM depts WHERE id=?", (int(dept_id),))
    except (TypeError, ValueError):
        return None


def by_name(name):
    return store.q1("SELECT * FROM depts WHERE name=?", ((name or "").strip(),))


def tree(depts=None):
    """(id → 행, 상위 id(0=최상위) → [아래 부서 행])"""
    depts = depts if depts is not None else all_depts()
    ids = {d["id"]: d for d in depts}
    kids = {}
    for d in depts:
        p = d["parent_id"] if d["parent_id"] in ids else 0
        kids.setdefault(p, []).append(d)
    return ids, kids


def descendants(dept_id, kids):
    """자신과 아래 부서 전부의 id 집합"""
    out, stack = set(), [dept_id]
    while stack:
        x = stack.pop()
        if x in out:
            continue
        out.add(x)
        stack.extend(k["id"] for k in kids.get(x, []))
    return out


def path(dept_id, ids):
    names, seen = [], set()
    while dept_id in ids and dept_id not in seen:
        seen.add(dept_id)
        names.append(ids[dept_id]["name"])
        dept_id = ids[dept_id]["parent_id"]
    return " > ".join(reversed(names))


def dept_label(a, ids):
    """계정 행 → 부서 이름 (없으면 '')"""
    d = a["dept_id"] if "dept_id" in a.keys() else None
    return ids[d]["name"] if d in ids else ""


def options(ids=None, kids=None):
    """[(id, '상위 > 부서')] 나무 순서대로 (선택 상자용)"""
    if ids is None:
        ids, kids = tree()
    out = []

    def walk(pid, depth):
        for d in kids.get(pid, []):
            out.append((d["id"], path(d["id"], ids), depth))
            walk(d["id"], depth + 1)
    walk(0, 0)
    return out


def member_counts():
    return {r["dept_id"]: r["n"] for r in store.q("SELECT dept_id, COUNT(*) n FROM accounts WHERE dept_id IS NOT NULL GROUP BY dept_id")}


def head_depts(username):
    return [r["id"] for r in store.q("SELECT id FROM depts WHERE head=?", (username,))]


def head_scope(username):
    """부서장이 볼 수 있는 부서 id (맡은 부서 + 아래 부서 전부)"""
    ids, kids = tree()
    out = set()
    for d in head_depts(username):
        out |= descendants(d, kids)
    return out


def members_of(dept_ids):
    if not dept_ids:
        return []
    ph = ",".join("?" * len(dept_ids))
    return store.q("SELECT * FROM accounts WHERE dept_id IN (%s) ORDER BY username" % ph, tuple(dept_ids))


# ---- 확인 --------------------------------------------------------------------------
def check_name(name, exclude_id=None):
    name = (name or "").strip()
    if not (1 <= len(name) <= 40):
        raise AppError("부서 이름을 넣으세요", "1~40자 (값: %s)" % (name or "비어 있음"), "예: 인사팀")
    if NAME_BAD.search(name):
        raise AppError("부서 이름에 쓸 수 없는 글자가 있습니다", "쉼표(,) 콜론(:) 등호(=) 빗금(/) 꺾쇠(<>) 줄바꿈은 쓸 수 없습니다 (값: %s)" % name,
                       "서버 계정 설명(/etc/passwd)에 '이름,부서'로 들어가므로 이 글자를 빼고 넣으세요")
    other = by_name(name)
    if other and other["id"] != exclude_id:
        raise AppError("이미 있는 부서 이름입니다", name, "부서 이름은 조직도 전체에서 하나만 쓸 수 있습니다. 예: '영업1팀(서울)'처럼 구분하세요")
    return name


def _log(actor, ip, action, target, frm=None, to=None, diff=None, subjects=None):
    d = {"category": "조직도"}
    if diff is not None:
        d["diff"] = diff
    else:
        d["from"], d["to"] = frm or "", to or ""
    if subjects:
        d["subjects"] = subjects[:500]
    store.log("change", action, actor=actor, ip=ip, target=target, detail=d)


def _label(dept_id, ids=None):
    if not dept_id:
        return "부서 없음"
    ids = ids if ids is not None else tree()[0]
    return path(dept_id, ids) or "부서 없음"


# ---- 부서 바꾸기 ----------------------------------------------------------------------
def create(actor, ip, name, parent_id=None):
    name = check_name(name)
    if store.q1("SELECT COUNT(*) n FROM depts")["n"] >= MAX_DEPTS:
        raise AppError("부서가 너무 많습니다", "최대 %d개" % MAX_DEPTS, "쓰지 않는 부서를 지우세요")
    pid = None
    if parent_id not in (None, "", "0", 0):
        p = get(parent_id)
        if not p:
            raise AppError("상위 부서가 없습니다", "지워졌거나 잘못된 값입니다", "화면을 새로 고친 뒤 다시 하세요")
        pid = p["id"]
    did = store.x("INSERT INTO depts(name, parent_id, created_at) VALUES (?,?,?)", (name, pid, util.ts()))
    _log(actor, ip, "부서 만들기", "부서 " + name, "없음", _label(did))
    return did


def rename(actor, ip, dept_id, name):
    d = get(dept_id)
    if not d:
        raise AppError("부서가 없습니다", "", "화면을 새로 고치세요")
    name = check_name(name, d["id"])
    if name == d["name"]:
        return []
    store.x("UPDATE depts SET name=? WHERE id=?", (name, d["id"]))
    users = [r["username"] for r in store.q("SELECT username FROM accounts WHERE dept_id=?", (d["id"],))]
    _log(actor, ip, "부서 이름 바꿈", "부서 " + name, d["name"], name, subjects=users)
    return users


def set_parent(actor, ip, dept_id, parent_id):
    d = get(dept_id)
    if not d:
        raise AppError("부서가 없습니다", "", "화면을 새로 고치세요")
    ids, kids = tree()
    pid = None
    if parent_id not in (None, "", "0", 0):
        p = get(parent_id)
        if not p:
            raise AppError("옮길 곳(상위 부서)이 없습니다", "", "화면을 새로 고치세요")
        if p["id"] in descendants(d["id"], kids):
            raise AppError("자기 자신이나 아래 부서 밑으로는 옮길 수 없습니다", "%s → %s" % (d["name"], p["name"]),
                           "먼저 아래 부서를 다른 곳으로 옮기거나 다른 상위 부서를 고르세요")
        pid = p["id"]
    if pid == d["parent_id"]:
        return
    old = _label(d["parent_id"], ids) if d["parent_id"] else "최상위"
    store.x("UPDATE depts SET parent_id=? WHERE id=?", (pid, d["id"]))
    _log(actor, ip, "부서 옮김", "부서 " + d["name"], "상위: " + old, "상위: " + (_label(pid) if pid else "최상위"))


def set_head(actor, ip, dept_id, username):
    d = get(dept_id)
    if not d:
        raise AppError("부서가 없습니다", "", "화면을 새로 고치세요")
    username = (username or "").strip()
    if username and not store.q1("SELECT 1 FROM accounts WHERE username=?", (username,)):
        raise AppError("부서장으로 고른 계정이 없습니다", username, "계정 관리에 있는 VPN 계정만 부서장이 될 수 있습니다")
    if (d["head"] or "") == username:
        return
    store.x("UPDATE depts SET head=? WHERE id=?", (username or None, d["id"]))
    _log(actor, ip, "부서장 지정" if username else "부서장 뺌", "부서 " + d["name"], d["head"] or "없음", username or "없음",
         subjects=[x for x in (d["head"], username) if x])


def delete(actor, ip, dept_id):
    d = get(dept_id)
    if not d:
        raise AppError("부서가 없습니다", "", "화면을 새로 고치세요")
    if store.q1("SELECT 1 FROM depts WHERE parent_id=?", (d["id"],)):
        raise AppError("아래 부서가 있어 지울 수 없습니다", "%s 밑에 부서가 있습니다" % d["name"], "아래 부서를 먼저 다른 곳으로 끌어다 옮기거나 지우세요")
    users = [r["username"] for r in store.q("SELECT username FROM accounts WHERE dept_id=?", (d["id"],))]
    store.x("UPDATE accounts SET dept_id=? WHERE dept_id=?", (d["parent_id"], d["id"]))
    store.x("DELETE FROM depts WHERE id=?", (d["id"],))
    _log(actor, ip, "부서 지움", "부서 " + d["name"], d["name"], "지움 (사람 %d명 → %s)" % (len(users), _label(d["parent_id"]) if d["parent_id"] else "부서 없음"),
         subjects=users)
    return users


def move_users(actor, ip, usernames, dept_id):
    """사람을 부서로 옮긴다 (dept_id 가 None 이면 '부서 없음'). 바뀐 계정 목록을 돌려준다."""
    target = None
    if dept_id not in (None, "", "0", 0, "none"):
        t = get(dept_id)
        if not t:
            raise AppError("옮길 부서가 없습니다", "", "화면을 새로 고치세요")
        target = t["id"]
    ids = tree()[0]
    moved = []
    for u in usernames:
        a = store.q1("SELECT username, dept_id FROM accounts WHERE username=?", (u,))
        if not a:
            raise AppError("없는 계정입니다", u, "화면을 새로 고치세요")
        if a["dept_id"] == target:
            continue
        store.x("UPDATE accounts SET dept_id=? WHERE username=?", (target, u))
        _log(actor, ip, "부서 바꿈", u, _label(a["dept_id"], ids), _label(target, ids))
        moved.append(u)
    return moved


def set_user_dept_by_name(actor, ip, username, dept_name):
    """새 계정·파일로 추가: 부서 이름으로 넣는다. 없으면 최상위에 새로 만든다."""
    dept_name = (dept_name or "").strip()
    if not dept_name:
        return None
    d = by_name(dept_name)
    did = d["id"] if d else create(actor, ip, dept_name, None)
    store.x("UPDATE accounts SET dept_id=? WHERE username=?", (did, username))
    return did


# ---- 서버 계정 설명(GECOS) -------------------------------------------------------------
def gecos_text(name, dept):
    """서버 도우미(helper._gecos)와 같은 규칙: "이름,부서" """
    def clean(v):
        return re.sub(r"[:,=\n\r\t]", " ", v or "").strip()[:60]
    g, d = clean(name), clean(dept)
    return g + ("," + d if d else "")


def gecos_items(usernames=None):
    ids = tree()[0]
    if usernames is None:
        rows = store.q("SELECT username, name, dept_id FROM accounts")
    else:
        usernames = list(usernames)
        if not usernames:
            return []
        rows = store.q("SELECT username, name, dept_id FROM accounts WHERE username IN (%s)" % ",".join("?" * len(usernames)), tuple(usernames))
    return [{"user": r["username"], "name": r["name"] or "", "dept": ids[r["dept_id"]]["name"] if r["dept_id"] in ids else ""} for r in rows]


def sync_gecos(usernames=None, actor="시스템", ip=""):
    """관리 웹의 이름·부서를 서버 /etc/passwd GECOS("이름,부서")에 넣는다. (결과, 오류 문구 또는 '')"""
    items = gecos_items(usernames)
    if not items:
        return {"total": 0, "changed": [], "failed": []}, ""
    try:
        r = hclient.call("gecos_sync", items=items, timeout=120)
    except AppError as exc:
        store.set_meta("job_error", "%s 서버 계정 설명(GECOS) 맞춤 실패: %s %s" % (util.ts(), exc.message, exc.cause))
        return {"total": len(items), "changed": [], "failed": [{"user": "-", "cause": exc.cause}]}, "%s (%s)" % (exc.message, exc.cause)
    if r["changed"] or r["failed"]:
        store.log("change", "서버 계정 설명 맞춤", actor=actor, ip=ip, target="/etc/passwd", result="fail" if r["failed"] else "ok",
                  detail={"category": "조직도", "diff": "VPN 계정 %d개 중 %d개의 GECOS 를 '이름,부서'로 (usermod -c)%s" % (
                      r["total"], len(r["changed"]), ", 실패 %d개" % len(r["failed"]) if r["failed"] else ""), "subjects": r["changed"][:500]})
    return r, ("실패 %d개: %s" % (len(r["failed"]), ", ".join("%s %s" % (f["user"], f["cause"]) for f in r["failed"][:3]))) if r["failed"] else ""


# ---- 파일로 올리기 ----------------------------------------------------------------------
HEADERS = ["부서", "상위 부서", "부서장", "계정"]
ALIASES = {"부서": "dept", "부서명": "dept", "팀": "dept", "팀명": "dept", "dept": "dept", "department": "dept",
           "상위부서": "parent", "상위": "parent", "상위부서명": "parent", "상위조직": "parent", "parent": "parent",
           "부서장": "head", "팀장": "head", "head": "head", "leader": "head", "manager": "head",
           "계정": "users", "아이디": "users", "id": "users", "username": "users", "account": "users", "구성원": "users",
           "사람": "users", "user": "users", "users": "users", "계정목록": "users"}


def parse(table):
    hdr_at = next((i for i, r in enumerate(table) if any((c or "").strip() for c in r)), None)
    if hdr_at is None:
        raise AppError("파일에 내용이 없습니다", "머리글과 부서 줄을 찾지 못했습니다", "양식을 내려받아 채운 뒤 다시 올리세요")
    colmap = {}
    for i, h in enumerate(table[hdr_at]):
        key = ALIASES.get(re.sub(r"[\s_*()（）]", "", (h or "").strip().lower().lstrip("﻿")))
        if key and key not in colmap:
            colmap[key] = i
    if "dept" not in colmap or len(colmap) < 2:
        raise AppError("머리글을 찾지 못했습니다", "첫 줄에 '부서'와 '상위 부서'·'부서장'·'계정' 중 하나 이상이 있어야 합니다 (읽은 첫 줄: %s)" % (
            " | ".join(c for c in table[hdr_at] if c)[:120]), "웹에서 내려받은 양식의 머리글(부서, 상위 부서, 부서장, 계정)을 그대로 두고 채우세요")
    rows = []
    for i in range(hdr_at + 1, len(table)):
        r = table[i]
        if not any((c or "").strip() for c in r):
            continue

        def get(k):
            j = colmap.get(k)
            return (r[j] if j is not None and j < len(r) else "").strip()
        rows.append({"line": i + 1, "dept": get("dept"), "parent": get("parent"), "head": get("head").lower(),
                     "users": [u for u in re.split(r"[\s,;/]+", get("users").lower()) if u]})
    if not rows:
        raise AppError("올릴 부서가 없습니다", "머리글 아래에 채운 줄이 없습니다", "양식의 둘째 줄부터 채우세요")
    if len(rows) > MAX_ROWS:
        raise AppError("줄이 너무 많습니다", "%d줄로 %d줄을 넘습니다" % (len(rows), MAX_ROWS), "파일을 나눠 올리세요")
    return rows


def plan(rows, mode):
    """지금 조직도와 비교한 바뀌는 점. mode: add(파일에 있는 것만 더하고 고침) | full(파일과 똑같이 맞춤)"""
    accts = {r["username"]: r for r in store.q("SELECT username, dept_id FROM accounts")}
    ids, kids = tree()
    cur_by_name = {d["name"]: d for d in ids.values()}
    problems, warns = [], []
    parent, head, assign, first_line = {}, {}, {}, {}
    names = []
    for r in rows:
        n = r["dept"]
        if not n:
            problems.append((r["line"], "부서 칸이 비었습니다"))
            continue
        if NAME_BAD.search(n) or len(n) > 40:
            problems.append((r["line"], "부서 이름 '%s': 40자 이하, 쉼표·콜론·등호·빗금·꺾쇠는 쓸 수 없습니다" % n))
            continue
        if n not in first_line:
            first_line[n] = r["line"]
            names.append(n)
        if r["parent"]:
            if NAME_BAD.search(r["parent"]) or len(r["parent"]) > 40:
                problems.append((r["line"], "상위 부서 이름 '%s': 40자 이하, 쉼표·콜론·등호·빗금·꺾쇠는 쓸 수 없습니다" % r["parent"]))
            elif r["parent"] == n:
                problems.append((r["line"], "'%s' 의 상위 부서가 자기 자신입니다" % n))
            elif n in parent and parent[n] != r["parent"]:
                problems.append((r["line"], "'%s' 의 상위 부서가 줄마다 다릅니다 (%s / %s)" % (n, parent[n], r["parent"])))
            else:
                parent[n] = r["parent"]
        if r["head"]:
            if r["head"] not in accts:
                problems.append((r["line"], "부서장 '%s' 은(는) 계정 관리에 없는 계정입니다" % r["head"]))
            elif n in head and head[n] != r["head"]:
                problems.append((r["line"], "'%s' 의 부서장이 줄마다 다릅니다 (%s / %s)" % (n, head[n], r["head"])))
            else:
                head[n] = r["head"]
        for u in r["users"]:
            if u not in accts:
                problems.append((r["line"], "계정 '%s' 은(는) 계정 관리에 없습니다" % u))
            elif u in assign and assign[u] != n:
                problems.append((r["line"], "계정 '%s' 이(가) 두 부서(%s, %s)에 들어 있습니다" % (u, assign[u], n)))
            else:
                assign[u] = n
    for n, p in parent.items():
        if p not in first_line:
            first_line[p] = first_line[n]
            names.append(p)
            if p not in cur_by_name:
                warns.append((first_line[n], "상위 부서 '%s' 은(는) 파일에 따로 줄이 없어 새로 만듭니다" % p))
    # 최종 모습
    final = {}
    for d in ids.values():
        if mode == "add":
            final[d["name"]] = {"parent": ids[d["parent_id"]]["name"] if d["parent_id"] in ids else None, "head": d["head"]}
    for n in names:
        cur = cur_by_name.get(n)
        base = final.get(n) or {"parent": None, "head": None}
        if mode == "full":
            base = {"parent": None, "head": None}
        elif cur is None:
            base = {"parent": None, "head": None}
        if n in parent:
            base["parent"] = parent[n]
        if n in head:
            base["head"] = head[n]
        final[n] = base
    # 순환 확인
    for n in final:
        seen, x = set(), n
        while x is not None and x in final:
            if x in seen:
                problems.append((first_line.get(n, 0), "부서가 돌고 돕니다: '%s' 의 상위를 따라가면 다시 자기에게 옵니다" % n))
                break
            seen.add(x)
            x = final[x]["parent"]
    if len(final) > MAX_DEPTS:
        problems.append((0, "부서가 %d개로 최대 %d개를 넘습니다" % (len(final), MAX_DEPTS)))
    user_final = {}
    for u, a in accts.items():
        cur = ids[a["dept_id"]]["name"] if a["dept_id"] in ids else None
        if u in assign:
            user_final[u] = assign[u]
        elif mode == "full":
            user_final[u] = None
        else:
            user_final[u] = cur if (cur in final) else None
    # 바뀌는 점
    new_depts = [n for n in names if n not in cur_by_name]
    parent_changes, head_changes, moves, unassign = [], [], [], []
    for n, v in final.items():
        cur = cur_by_name.get(n)
        if cur is None:
            continue
        old_p = ids[cur["parent_id"]]["name"] if cur["parent_id"] in ids else None
        if old_p != v["parent"]:
            parent_changes.append((n, old_p or "최상위", v["parent"] or "최상위"))
        if (cur["head"] or None) != (v["head"] or None):
            head_changes.append((n, cur["head"] or "", v["head"] or ""))
    for n in new_depts:
        if final[n]["head"]:
            head_changes.append((n, "", final[n]["head"]))
    delete_depts = [n for n in cur_by_name if n not in final]
    for u, newd in sorted(user_final.items()):
        cur = ids[accts[u]["dept_id"]]["name"] if accts[u]["dept_id"] in ids else None
        if cur != newd:
            (moves if newd else unassign).append((u, cur or "부서 없음", newd or "부서 없음"))
    # 적용할 것: 더하고 고침이면 파일에 나온 부서·사람만, 똑같이 맞춤이면 전부
    apply_depts = {n: final[n] for n in (names if mode == "add" else final)}
    apply_users = dict(assign) if mode == "add" else dict(user_final)
    return {"mode": mode, "problems": problems, "warns": warns, "new_depts": new_depts, "parent_changes": parent_changes,
            "head_changes": head_changes, "moves": moves, "unassign": unassign, "delete_depts": delete_depts,
            "apply_depts": apply_depts, "apply_users": apply_users, "rows": len(rows)}


def upload_check(admin_id, filename, data, mode):
    if mode not in ("add", "full"):
        mode = "add"
    table = importer.read_table(filename, data)
    p = plan(parse(table), mode)
    bid = util.token(9)
    store.x("INSERT INTO org_imports(id, admin_id, filename, created, mode, plan) VALUES (?,?,?,?,?,?)",
            (bid, admin_id, os.path.basename(filename or "")[:100], util.ts(), mode, json.dumps(p, ensure_ascii=False)))
    return bid


def upload_get(bid, admin_id):
    r = store.q1("SELECT * FROM org_imports WHERE id=? AND admin_id=?", (bid, admin_id))
    if not r:
        return None
    d = dict(r)
    d["plan"] = json.loads(r["plan"])
    return d


def upload_apply(bid, admin, ip):
    b = upload_get(bid, admin["id"])
    if not b:
        raise AppError("올린 조직도가 없습니다", "30분이 지나 지워졌거나 다른 관리자가 올린 것입니다", "파일을 다시 올리세요")
    if b["done"]:
        raise AppError("이미 적용한 조직도입니다", "같은 파일은 두 번 적용할 수 없습니다", "새로 올리세요")
    p = b["plan"]
    if p["problems"]:
        raise AppError("고칠 곳이 있어 적용하지 않았습니다", "문제 %d건" % len(p["problems"]), "파일을 고쳐 다시 올리세요")
    # 적용 대상: 더하고 고치기면 파일에 나온 부서·사람만 (그사이 화면에서 바꾼 다른 것은 그대로), 똑같이 맞추기면 전부
    store.x("UPDATE org_imports SET done=? WHERE id=?", (util.ts(), bid))
    final, users = p["apply_depts"], p["apply_users"]
    ids, _ = tree()
    by = {d["name"]: d["id"] for d in ids.values()}
    for n, v in final.items():
        for x in (n, v["parent"]):
            if x and x not in by:
                by[x] = store.x("INSERT INTO depts(name, parent_id, created_at) VALUES (?,?,?)", (x, None, util.ts()))
    for n, v in final.items():
        head = v["head"] if v["head"] and store.q1("SELECT 1 FROM accounts WHERE username=?", (v["head"],)) else None
        store.x("UPDATE depts SET parent_id=?, head=? WHERE id=?", (by.get(v["parent"]) if v["parent"] else None, head, by[n]))
    changed_users = []
    for u, dn in users.items():
        a = store.q1("SELECT dept_id FROM accounts WHERE username=?", (u,))
        if not a:
            continue
        want = by.get(dn) if dn else None
        if a["dept_id"] != want:
            store.x("UPDATE accounts SET dept_id=? WHERE username=?", (want, u))
            changed_users.append(u)
    removed = []
    for n, did in list(by.items()):
        if p["mode"] == "full" and n not in final:
            store.x("UPDATE accounts SET dept_id=NULL WHERE dept_id=?", (did,))
            store.x("UPDATE depts SET parent_id=NULL WHERE parent_id=?", (did,))
            store.x("DELETE FROM depts WHERE id=?", (did,))
            removed.append(n)
    renamed_scope = set(changed_users)
    summary = "새 부서 %d, 상위 바뀜 %d, 부서장 바뀜 %d, 사람 옮김 %d, 부서 없음으로 %d, 지운 부서 %d (%s)" % (
        len(p["new_depts"]), len(p["parent_changes"]), len(p["head_changes"]), len(p["moves"]), len(p["unassign"]), len(removed),
        "파일과 똑같이 맞춤" if p["mode"] == "full" else "파일에 있는 것만 더하고 고침")
    _log(admin["username"], ip, "조직도 파일로 바꿈", "파일 %s" % (b["filename"] or "-"), diff=summary, subjects=sorted(renamed_scope))
    r, err = sync_gecos(sorted(renamed_scope), admin["username"], ip)
    return summary, r, err


# ---- 내려받기 -------------------------------------------------------------------------
def export_rows():
    ids, kids = tree()
    out = []

    def walk(pid):
        for d in kids.get(pid, []):
            par = ids[d["parent_id"]]["name"] if d["parent_id"] in ids else ""
            users = [r["username"] for r in store.q("SELECT username FROM accounts WHERE dept_id=? ORDER BY username", (d["id"],))]
            if not users:
                out.append([d["name"], par, d["head"] or "", ""])
            for u in users:
                out.append([d["name"], par, d["head"] or "", u])
            walk(d["id"])
    walk(0)
    return out
