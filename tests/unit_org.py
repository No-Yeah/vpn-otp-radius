"""조직도 단위 시험: 부서 나무 규칙, 사람 옮기기, 부서장 범위, 파일로 올리기(더하고 고치기·똑같이 맞추기), 서버 계정 설명(GECOS) 맞추기."""
import datetime
import os
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="org-")
os.environ["VPNOTP_ROOT"] = ROOT
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from vpnotp import accounts, hclient, importer, org, store, util  # noqa: E402
from vpnotp.errors import AppError  # noqa: E402

calls = []


def fake_call(cmd, timeout=120, **a):
    calls.append((cmd, a))
    if cmd == "gecos_sync":
        return {"total": len(a["items"]), "changed": [i["user"] for i in a["items"]], "failed": []}
    return {}


hclient.call = fake_call
util.now = lambda: datetime.datetime(2026, 12, 11, 10, 0, 0)
store.init()
res = []


def check(name, cond, detail=""):
    res.append(bool(cond))
    print(("  통과 " if cond else "  실패 ") + name + ("" if cond else "  ← %s" % (detail,)))


def raises(fn, text):
    try:
        fn()
    except AppError as exc:
        return text in exc.message or text in exc.cause
    return False


for u, n in (("hong.gd", "홍길동"), ("kim.cs", "김철수"), ("lee.yh", "이영희"), ("park.hn", "박하나"), ("choi.mj", "최민준")):
    store.x("INSERT INTO accounts(username, name, email, created_at, created_by, pw_initial) VALUES (?,?,?,?,?,0)", (u, n, u + "@example.com", "2026-01-01", "t"))

print("[부서 나무]")
hq = org.create("t", "", "경영지원본부")
hr = org.create("t", "", "인사팀", hq)
pay = org.create("t", "", "급여파트", hr)
sales = org.create("t", "", "영업본부")
check("같은 이름 부서는 못 만듦", raises(lambda: org.create("t", "", "인사팀"), "이미 있는 부서"))
check("쉼표·콜론 들어간 이름 거부 (GECOS 보호)", raises(lambda: org.create("t", "", "영업,1팀"), "쓸 수 없는 글자"))
check("자기 아래 부서 밑으로 옮기기 거부 (돌고 도는 나무)", raises(lambda: org.set_parent("t", "", hq, pay), "아래 부서"))
org.set_parent("t", "", sales, hq)
ids, kids = org.tree()
check("부서 옮기기: 영업본부 → 경영지원본부 아래", org.path(sales, ids) == "경영지원본부 > 영업본부", org.path(sales, ids))
org.set_parent("t", "", sales, None)
check("최상위로 되돌리기", org.get(sales)["parent_id"] is None)
check("아래 부서가 있으면 지우기 거부", raises(lambda: org.delete("t", "", hr), "아래 부서"))
opts = org.options()
check("선택 상자 순서: 나무 순서 + 깊이", [(p, dpt) for _, p, dpt in opts] == [("경영지원본부", 0), ("경영지원본부 > 인사팀", 1),
                                                                    ("경영지원본부 > 인사팀 > 급여파트", 2), ("영업본부", 0)], opts)

print("[사람·부서장]")
calls.clear()
moved = org.move_users("t", "", ["hong.gd", "kim.cs"], hr)
org.move_users("t", "", ["choi.mj"], pay)
org.move_users("t", "", ["lee.yh"], sales)
check("사람 옮기기", moved == ["hong.gd", "kim.cs"] and accounts.get("kim.cs")["dept_id"] == hr)
check("부서장으로 없는 계정은 못 정함", raises(lambda: org.set_head("t", "", hq, "nobody.x"), "없습니다"))
org.set_head("t", "", hq, "park.hn")
org.set_head("t", "", sales, "lee.yh")
sc = org.head_scope("park.hn")
check("부서장 범위: 맡은 부서 + 아래 부서 전부", sc == {hq, hr, pay}, sc)
check("부서장 범위 사람: 홍길동·김철수·최민준", sorted(a["username"] for a in org.members_of(sc)) == ["choi.mj", "hong.gd", "kim.cs"])
check("부서장 아닌 사람은 범위 없음", org.head_scope("kim.cs") == set())
r, err = org.sync_gecos(["hong.gd", "choi.mj"])
items = [c for c in calls if c[0] == "gecos_sync"][-1][1]["items"]
check("서버 계정 설명: '이름,부서' 값으로 도우미 호출", {i["user"]: (i["name"], i["dept"]) for i in items} == {"hong.gd": ("홍길동", "인사팀"), "choi.mj": ("최민준", "급여파트")}, items)
check("GECOS 글자 규칙 (쉼표·콜론 없앰)", org.gecos_text("홍,길:동", "인사=팀") == "홍 길 동,인사 팀" and org.gecos_text("홍길동", "") == "홍길동")
users = org.rename("t", "", hr, "인사총무팀")
check("부서 이름 바꾸면 그 부서 사람 목록을 돌려줌 (서버 설명 다시 맞춤용)", sorted(users) == ["hong.gd", "kim.cs"], users)
org.rename("t", "", hr, "인사팀")
users = org.delete("t", "", pay)
check("부서 지우면 사람은 상위 부서로", users == ["choi.mj"] and accounts.get("choi.mj")["dept_id"] == hr)
ev = store.q("SELECT action FROM events WHERE kind='change' AND json_extract(detail,'$.category')='조직도'")
check("바꾼 것은 변경 이력(조직도)에 남음", {"부서 만들기", "부서 옮김", "부서장 지정", "부서 바꿈", "부서 이름 바꿈", "부서 지움"} <= {e["action"] for e in ev},
      {e["action"] for e in ev})

print("[파일로 올리기]")


def up(rows, mode):
    data = importer.template_txt(org.HEADERS, rows)
    return org.plan(org.parse(importer.read_table("org.txt", data)), mode)


p = up([["경영지원본부", "", "park.hn", ""], ["인사팀", "경영지원본부", "hong.gd", "hong.gd, kim.cs"], ["노무파트", "인사팀", "", "choi.mj"],
        ["영업1팀", "영업본부", "", "lee.yh"]], "add")
check("더하고 고치기: 문제 없음", not p["problems"], p["problems"])
check("새 부서 2개 (노무파트, 영업1팀)", sorted(p["new_depts"]) == ["노무파트", "영업1팀"], p["new_depts"])
check("부서장 바뀜: 인사팀 → hong.gd", ("인사팀", "", "hong.gd") in p["head_changes"], p["head_changes"])
check("사람 옮김: choi.mj → 노무파트, lee.yh → 영업1팀", sorted((u, x) for u, o, x in p["moves"]) == [("choi.mj", "노무파트"), ("lee.yh", "영업1팀")], p["moves"])
check("더하고 고치기는 지우는 부서·빠지는 사람 없음", not p["delete_depts"] and not p["unassign"])
bad = up([["인사팀", "경영지원본부", "ghost.x", "nobody"], ["인사팀", "영업본부", "", ""], ["A팀", "B팀", "", ""], ["B팀", "A팀", "", ""],
          ["영업,2팀", "", "", ""], ["영업본부", "", "", "hong.gd"], ["인사팀", "", "", "hong.gd"]], "add")
txt = " / ".join(t for _, t in bad["problems"])
check("문제 찾기: 없는 부서장·계정, 줄마다 다른 상위, 돌고 도는 부서, 쓸 수 없는 글자, 두 부서에 든 사람",
      all(k in txt for k in ("ghost.x", "nobody", "줄마다 다릅니다", "돌고 돕니다", "쓸 수 없습니다", "두 부서")), txt)
check("문제 줄 번호를 알려 줌", all(ln >= 2 for ln, _ in bad["problems"]), bad["problems"])
x = importer.template_xlsx(["부서명", "상위부서", "팀장", "구성원"], [["영업1팀", "영업본부", "", "lee.yh"]])
pp = org.plan(org.parse(importer.read_table("hr.xlsx", x)), "add")
check("머리글 이름이 조금 달라도 읽음 (부서명·상위부서·팀장·구성원, 엑셀)", "영업1팀" in pp["new_depts"] and not pp["problems"], pp)
bid = org.upload_check(1, "org.txt", importer.template_txt(org.HEADERS, [["경영지원본부", "", "park.hn", ""], ["인사팀", "경영지원본부", "hong.gd", "hong.gd, kim.cs"],
                                                                         ["노무파트", "인사팀", "", "choi.mj"], ["영업1팀", "영업본부", "", "lee.yh"]]), "add")
calls.clear()
summary, r, err = org.upload_apply(bid, {"id": 1, "username": "admin.kim"}, "127.0.0.1")
ids, kids = org.tree()
check("적용: 노무파트(인사팀 아래)·영업1팀(영업본부 아래) 생김", org.path(org.by_name("노무파트")["id"], ids) == "경영지원본부 > 인사팀 > 노무파트" and
      org.path(org.by_name("영업1팀")["id"], ids) == "영업본부 > 영업1팀", summary)
check("적용: 사람·부서장", accounts.get("lee.yh")["dept_id"] == org.by_name("영업1팀")["id"] and org.by_name("인사팀")["head"] == "hong.gd")
check("적용: 부서가 바뀐 사람만 서버 계정 설명 맞춤", sorted(i["user"] for i in calls[-1][1]["items"]) == ["choi.mj", "lee.yh"], calls[-1:])
check("같은 파일은 두 번 적용 못 함", raises(lambda: org.upload_apply(bid, {"id": 1, "username": "admin.kim"}, ""), "이미 적용"))
check("다른 관리자가 올린 것은 못 씀", raises(lambda: org.upload_apply(bid, {"id": 2, "username": "x"}, ""), "없습니다"))
full = up([["본사", "", "park.hn", "park.hn, hong.gd"], ["영업팀", "본사", "lee.yh", "lee.yh"]], "full")
check("똑같이 맞추기: 파일에 없는 부서 지움, 없는 사람은 부서 없음", sorted(full["delete_depts"]) == sorted(["경영지원본부", "인사팀", "노무파트", "영업본부", "영업1팀"]) and
      sorted(u for u, o, x in full["unassign"]) == ["choi.mj", "kim.cs"], (full["delete_depts"], full["unassign"]))
bid = org.upload_check(1, "o.txt", importer.template_txt(org.HEADERS, [["본사", "", "park.hn", "park.hn, hong.gd"], ["영업팀", "본사", "lee.yh", "lee.yh"]]), "full")
org.upload_apply(bid, {"id": 1, "username": "admin.kim"}, "")
check("똑같이 맞추기 적용: 부서 2개만 남음", sorted(d["name"] for d in org.all_depts()) == ["본사", "영업팀"] and accounts.get("kim.cs")["dept_id"] is None,
      [d["name"] for d in org.all_depts()])
exp = org.export_rows()
check("내려받기: 올리기 양식과 같은 칸 (부서, 상위 부서, 부서장, 계정)", ["영업팀", "본사", "lee.yh", "lee.yh"] in exp and ["본사", "", "park.hn", "hong.gd"] in exp, exp)
p2 = org.plan(org.parse(importer.read_table("e.xlsx", importer.template_xlsx(org.HEADERS, exp))), "full")
check("내려받은 파일을 그대로 올리면 바뀌는 것 없음", not any(p2[k] for k in ("new_depts", "parent_changes", "head_changes", "moves", "unassign", "delete_depts", "problems")), p2)

print("[계정과 함께]")
accounts.delete("admin.kim", "lee.yh", "lee.yh", "")
check("계정을 지우면 부서장 지정도 풀림", org.by_name("영업팀")["head"] is None and not accounts.get("lee.yh"))
rows = importer.parse_rows(importer.read_table("a.txt", importer.template_txt(None, [["new.one", "새사람", "new.one@example.com", "신규팀", ""]])))
check("계정 파일로 추가: 부서 칸 읽음", rows[0]["dept"] == "신규팀", rows)

print("\n결과: %d / %d 통과" % (sum(res), len(res)))
sys.exit(0 if all(res) else 1)
