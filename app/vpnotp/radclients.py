"""RADIUS 장비(VPN 장비 = RADIUS 클라이언트) 설정.

원본은 JSON 파일(/etc/vpn-otp/radius_clients.json, 권한 600)이고,
FreeRADIUS 의 clients.conf 관리 블록은 항상 이 파일로부터 만든다.
설치 스크립트와 웹이 같이 쓰므로 표준 라이브러리만 쓴다.

JSON 형식
{
  "clients": [
    {"name": "vpn-gw-01", "ipaddr": "192.0.2.10", "secret": "...", "description": "본사 VPN 장비",
     "enabled": true, "require_message_authenticator": false}
  ]
}
화면에는 비밀키 대신 MASK("********")를 보여 주고, 저장할 때 MASK 면 기존 비밀키를 그대로 쓴다.
"""
import ipaddress
import json
import os
import re
import sys
import tempfile

MASK = "********"
KEYS = ("name", "ipaddr", "secret", "description", "enabled", "require_message_authenticator", "nas_type")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9!#+,./:=?@^_~-]{8,128}$")
NAS_TYPES = ("other", "cisco", "juniper", "fortinet")
RESERVED = ("127.0.0.1", "127.0.0.2")
MARK_BEGIN = "# >>> vpn-otp managed >>>"
MARK_END = "# <<< vpn-otp managed <<<"


def section_name(name):
    return "vpn_gw_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"clients": []}
    if isinstance(data, list):
        data = {"clients": data}
    data.setdefault("clients", [])
    return data


def masked(data):
    """화면용: 비밀키를 가린 JSON 문자열."""
    out = {"clients": []}
    for c in data.get("clients", []):
        d = dict((k, c[k]) for k in KEYS if k in c)
        d["secret"] = MASK if c.get("secret") else ""
        out["clients"].append(d)
    return json.dumps(out, ensure_ascii=False, indent=2)


def _err(errors, where, message, cause, fix=""):
    errors.append({"where": where, "message": message, "cause": cause, "fix": fix})


def parse_and_validate(text, current):
    """편집기 내용 → (정규화된 설정, 오류 목록, 주의 목록). 오류가 있으면 저장하지 않는다."""
    errors, warns = [], []
    try:
        data = json.loads(text)
    except ValueError as exc:
        line = getattr(exc, "lineno", None)
        col = getattr(exc, "colno", None)
        _err(errors, "%d행 %d열" % (line, col) if line else "JSON", "JSON 문법 오류", str(getattr(exc, "msg", exc)),
             "쉼표(,), 따옴표(\"), 중괄호를 확인하세요. 마지막 항목 뒤에는 쉼표를 붙이지 않습니다")
        return None, errors, warns
    if isinstance(data, list):
        data = {"clients": data}
    if not isinstance(data, dict) or not isinstance(data.get("clients"), list):
        _err(errors, "최상위", "형식이 맞지 않습니다", "{\"clients\": [ ... ]} 형태여야 합니다", "예시 형식을 참고하세요")
        return None, errors, warns
    extra = [k for k in data if k != "clients"]
    if extra:
        _err(errors, "최상위", "알 수 없는 항목이 있습니다", ", ".join(extra), "clients 만 쓸 수 있습니다")
    cur_by_name = dict((c.get("name"), c) for c in current.get("clients", []))
    cur_by_ip = dict((c.get("ipaddr"), c) for c in current.get("clients", []))
    names, nets, out = {}, [], []
    for i, c in enumerate(data["clients"], 1):
        where = "%d번째 장비" % i
        if not isinstance(c, dict):
            _err(errors, where, "장비 항목은 { } 객체여야 합니다", "값: %r" % (c,), "")
            continue
        unknown = [k for k in c if k not in KEYS]
        if unknown:
            _err(errors, where, "알 수 없는 항목이 있습니다", ", ".join(unknown),
                 "쓸 수 있는 항목: " + ", ".join(KEYS) + " (오타인지 확인하세요)")
        name = str(c.get("name", "")).strip()
        if name:
            where = "%d번째 장비(%s)" % (i, name)
        if not NAME_RE.match(name):
            _err(errors, where, "name 이 맞지 않습니다", "영문·숫자로 시작하고 1~40자의 영문·숫자·_ . - 만 쓸 수 있습니다 (값: %s)" % (name or "비어 있음"),
                 "예: vpn-gw-01")
        elif name.lower() in names:
            _err(errors, where, "name 이 겹칩니다", "%s 와 같은 이름입니다" % names[name.lower()], "장비마다 다른 이름을 쓰세요")
        else:
            names[name.lower()] = where
        ip = str(c.get("ipaddr", "")).strip()
        try:
            net = ipaddress.ip_network(ip, strict=False)
            if net.prefixlen == 0:
                raise ValueError("all")
            if str(net.network_address) in RESERVED or net.is_loopback:
                _err(errors, where, "ipaddr 를 쓸 수 없습니다", "%s 는 서버 내부(로컬·관리 웹)용 주소입니다" % ip, "VPN 장비가 RADIUS 요청을 보내는 IP 를 넣으세요")
            for other_where, other in nets:
                if net.overlaps(other):
                    _err(errors, where, "ipaddr 가 겹칩니다", "%s 의 %s 와 겹칩니다" % (other_where, other),
                         "장비마다 서로 다른 IP 를 넣으세요")
            nets.append((where, net))
        except ValueError:
            _err(errors, where, "ipaddr 가 맞지 않습니다", "IP 또는 CIDR 형식이 아니거나 모든 IP(/0)입니다 (값: %s)" % (ip or "비어 있음"),
                 "VPN 장비가 RADIUS 요청을 보내는 IP. 예: 192.0.2.10")
        secret = str(c.get("secret", ""))
        if secret == MASK:
            prev = cur_by_name.get(name) or cur_by_ip.get(ip)
            if prev and prev.get("secret"):
                secret = prev["secret"]
            else:
                _err(errors, where, "비밀키가 없습니다", "새 장비(또는 이름·IP 를 모두 바꾼 장비)라 기존 비밀키를 이어받을 수 없습니다",
                     "secret 에 새 비밀키를 넣으세요 (화면의 '무작위 비밀키' 를 써도 됩니다)")
        elif not SECRET_RE.match(secret):
            _err(errors, where, "secret 이 맞지 않습니다", "8~128자, 영문·숫자·일부 특수문자(! # + , - . / : = ? @ ^ _ ~)만 쓸 수 있습니다",
                 "따옴표·공백·$·\\ 는 쓸 수 없습니다")
        elif len(secret) < 16:
            warns.append({"where": where, "message": "비밀키가 짧습니다", "cause": "%d자입니다" % len(secret), "fix": "16자 이상을 권장합니다"})
        desc = str(c.get("description", "") or "")
        if len(desc) > 100 or "\n" in desc:
            _err(errors, where, "description 이 맞지 않습니다", "100자 이하 한 줄이어야 합니다", "")
        for b in ("enabled", "require_message_authenticator"):
            if b in c and not isinstance(c[b], bool):
                _err(errors, where, "%s 는 true 또는 false 여야 합니다" % b, "값: %r" % (c[b],), "따옴표 없이 true / false 로 쓰세요")
        nas_type = c.get("nas_type", "other")
        if nas_type not in NAS_TYPES:
            _err(errors, where, "nas_type 이 맞지 않습니다", "값: %s" % nas_type, "다음 중 하나: " + ", ".join(NAS_TYPES))
        out.append({"name": name, "ipaddr": ip, "secret": secret, "description": desc,
                    "enabled": c.get("enabled", True) is not False, "require_message_authenticator": bool(c.get("require_message_authenticator", False)),
                    "nas_type": nas_type if nas_type in NAS_TYPES else "other"})
    if not errors and not out:
        warns.append({"where": "전체", "message": "등록된 장비가 없습니다", "cause": "저장하면 어떤 VPN 장비도 인증을 요청할 수 없습니다",
                      "fix": "의도한 것이 아니면 장비를 넣으세요"})
    return ({"clients": out} if not errors else None), errors, warns


def diff(old, new):
    """변경 요약(비밀키 값은 넣지 않는다)."""
    o = dict((c["name"], c) for c in old.get("clients", []))
    n = dict((c["name"], c) for c in new.get("clients", []))
    out = []
    for name in sorted(set(n) - set(o)):
        out.append("추가 %s(%s)" % (name, n[name]["ipaddr"]))
    for name in sorted(set(o) - set(n)):
        out.append("삭제 %s(%s)" % (name, o[name]["ipaddr"]))
    for name in sorted(set(o) & set(n)):
        ch = []
        for k, label in (("ipaddr", "IP"), ("description", "설명"), ("enabled", "사용"), ("require_message_authenticator", "Message-Authenticator 필수"),
                         ("nas_type", "nas_type")):
            if o[name].get(k) != n[name].get(k):
                ch.append("%s %s→%s" % (label, o[name].get(k), n[name].get(k)))
        if o[name].get("secret") != n[name].get("secret"):
            ch.append("비밀키 바뀜")
        if ch:
            out.append("변경 %s(%s)" % (name, ", ".join(ch)))
    return out


def save(path, data):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".radius_clients.", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def render_block(data, web_secret, web_source="127.0.0.2", json_path="/etc/vpn-otp/radius_clients.json"):
    lines = [MARK_BEGIN,
             "# 관리 웹 전용 (출발지 %s) - 이 블록은 관리 웹 'RADIUS 장비' 화면이 만듭니다. 직접 고치지 마세요." % web_source,
             "client vpn_otp_web {", "\tipaddr = %s" % web_source, '\tsecret = "%s"' % web_secret,
             "\tshortname = vpn-otp-web", "\tnas_type = other", "}",
             "# VPN 장비 - 원본: %s" % json_path]
    for c in data.get("clients", []):
        if not c.get("enabled", True):
            lines.append("# (사용 중지) %s %s" % (c["name"], c["ipaddr"]))
            continue
        lines += ["client %s {" % section_name(c["name"]), "\tipaddr = %s" % c["ipaddr"], '\tsecret = "%s"' % c["secret"],
                  "\tshortname = %s" % c["name"], "\tnas_type = %s" % c.get("nas_type", "other")]
        if c.get("require_message_authenticator"):
            lines.append("\trequire_message_authenticator = yes")
        lines.append("}")
    lines.append(MARK_END)
    return "\n".join(lines) + "\n"


def apply_block(conf_path, block):
    """clients.conf 의 관리 블록을 바꾼다. (예전 내용) 을 돌려줘 되돌릴 수 있게 한다."""
    try:
        with open(conf_path, encoding="utf-8") as fh:
            old = fh.read()
    except FileNotFoundError:
        old = ""
    pat = re.compile(re.escape(MARK_BEGIN) + r".*?" + re.escape(MARK_END) + r"\n?", re.S)
    new = pat.sub(lambda m: block, old, count=1) if pat.search(old) else (old.rstrip("\n") + "\n" + block if old else block)
    write_conf(conf_path, new)
    return old


def write_conf(conf_path, text):
    st = None
    try:
        st = os.stat(conf_path)
    except FileNotFoundError:
        pass
    d = os.path.dirname(conf_path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".clients.conf.", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    if st:
        os.chmod(tmp, st.st_mode & 0o777)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
    os.replace(tmp, conf_path)


def _main(argv):
    """설치 스크립트용: seed(장비 추가·갱신) / render(clients.conf 반영) / ips(방화벽용 IP 목록)."""
    import argparse
    p = argparse.ArgumentParser(prog="radclients.py")
    p.add_argument("cmd", choices=["seed", "render", "ips"])
    p.add_argument("--json", required=True)
    p.add_argument("--clients-conf")
    p.add_argument("--web-secret-file")
    p.add_argument("--web-source", default="127.0.0.2")
    p.add_argument("--ip", action="append", default=[])
    p.add_argument("--secret-file")
    a = p.parse_args(argv)
    data = load(a.json)
    if a.cmd == "seed":
        secret = open(a.secret_file, encoding="utf-8").readline().strip() if a.secret_file else ""
        by_ip = dict((c["ipaddr"], c) for c in data["clients"])
        n = len(data["clients"])
        for ip in a.ip:
            if ip in by_ip:
                if secret:
                    by_ip[ip]["secret"] = secret
                continue
            n += 1
            data["clients"].append({"name": "vpn-gw-%d" % n, "ipaddr": ip, "secret": secret, "description": "설치 스크립트로 등록",
                                    "enabled": True, "require_message_authenticator": False, "nas_type": "other"})
        save(a.json, data)
        print("장비 %d개" % len(data["clients"]))
    elif a.cmd == "render":
        web_secret = open(a.web_secret_file, encoding="utf-8").readline().strip()
        apply_block(a.clients_conf, render_block(data, web_secret, a.web_source, a.json))
        print("clients.conf 반영: 장비 %d개" % sum(1 for c in data["clients"] if c.get("enabled", True)))
    else:
        for c in data["clients"]:
            if c.get("enabled", True):
                print(c["ipaddr"])
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
