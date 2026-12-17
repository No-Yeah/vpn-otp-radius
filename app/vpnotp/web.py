"""HTTPS 관리 웹 서버 (Python 표준 라이브러리만)."""
import email.parser
import email.policy
import http.server
import json
import mimetypes
import os
import re
import secrets
import socketserver
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
from http import cookies

from . import adminsvc, config, services, store, util
from .errors import AppError

MAX_BODY = 3 * 1024 * 1024
SECURE = "" if config.NO_TLS else "; Secure"
ROUTES = []          # (method, regex, func, area)   area: admin | public | setup | static
_flash = {}
_flash_lock = threading.Lock()
_denied_seen = {}


def route(method, pattern, area="admin"):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn, area))
        return fn
    return deco


class Resp:
    def __init__(self, body=b"", status=200, ctype="text/html; charset=utf-8", headers=None):
        self.body = body.encode() if isinstance(body, str) else body
        self.status, self.ctype, self.headers = status, ctype, list(headers or [])


def redirect(url, flash=None, ctx=None):
    r = Resp(b"", 303, headers=[("Location", url)])
    if flash:
        fid = secrets.token_urlsafe(12)
        with _flash_lock:
            _flash[fid] = (time.time(), flash if isinstance(flash, list) else [flash])
            for k in [k for k, v in _flash.items() if v[0] < time.time() - 300]:
                _flash.pop(k, None)
        r.headers.append(("Set-Cookie", "vf=%s; Path=/; HttpOnly%s; SameSite=Strict" % (fid, SECURE)))
    return r


def err_flash(exc):
    return {"kind": "bad", "title": exc.message, "cause": exc.cause, "fix": exc.fix}


def safe_next(n, default="/admin/accounts"):
    return n if isinstance(n, str) and n.startswith("/") and not n.startswith("//") else default


class Ctx:
    def __init__(self, handler, method):
        self.h = handler
        self.method = method
        u = urllib.parse.urlsplit(handler.path)
        self.path = u.path
        self.path_qs = handler.path if handler.path.startswith("/") else "/"
        self.query = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        self.form, self.files = {}, {}
        ip = handler.client_address[0]
        self.ip = ip[7:] if ip.startswith("::ffff:") else ip
        self.ua = handler.headers.get("User-Agent", "")
        self.cookies = cookies.SimpleCookie()
        try:
            self.cookies.load(handler.headers.get("Cookie", ""))
        except cookies.CookieError:
            pass
        self.admin = self.sess = None
        self.unmasked, self.unmask_left = False, 0
        self.flash = []
        self.set_cookies = []
        fid = self.cookie("vf")
        if fid:
            with _flash_lock:
                v = _flash.pop(fid, None)
            if v:
                self.flash = v[1]
            self.set_cookies.append("vf=; Path=/; Max-Age=0" + SECURE)

    def cookie(self, k):
        m = self.cookies.get(k)
        return m.value if m else ""

    def arg(self, name, default=""):
        v = self.form.get(name) or self.query.get(name)
        return v[0] if v else default

    def args(self, name):
        return self.form.get(name) or []

    def csrf_input(self):
        return '<input type="hidden" name="csrf" value="%s">' % (self.sess["csrf"] if self.sess else self.pre_csrf())

    def pre_csrf(self):
        v = self.cookie("vpc")
        if not v:
            v = secrets.token_urlsafe(18)
            self.set_cookies.append("vpc=%s; Path=/; HttpOnly%s; SameSite=Strict" % (v, SECURE))
            self.cookies["vpc"] = v
        return v

    def m(self, kind, v):
        return v if self.unmasked else util.MASKERS[kind](v)

    def mt(self, text):
        """글 속 메일 주소 가리기"""
        return text if self.unmasked else util.mask_emails(text)

    @property
    def role(self):
        return self.admin["role"] if self.admin else ""

    def parse_body(self):
        n = int(self.h.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise AppError("올린 내용이 너무 큽니다", "최대 %dMB" % (MAX_BODY // 1048576), "파일을 나눠 올리세요")
        data = self.h.rfile.read(n) if n else b""
        ctype = self.h.headers.get("Content-Type", "")
        if ctype.startswith("multipart/form-data"):
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + data)
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                fname = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                if fname is not None:
                    self.files[name] = (fname, payload)
                elif name:
                    self.form.setdefault(name, []).append(payload.decode("utf-8", "replace"))
        else:
            self.form = urllib.parse.parse_qs(data.decode("utf-8", "replace"), keep_blank_values=True)


def _allowed(ctx, area):
    s = store.settings_all()
    if area == "static":
        return True
    if area in ("admin", "setup", "login"):
        return util.ip_in(ctx.ip, s["admin_cidrs"])
    return util.ip_in(ctx.ip, s["company_cidrs"]) or util.ip_in(ctx.ip, s["admin_cidrs"])


def _denied(ctx, area):
    now = time.time()
    key = (ctx.ip, area)
    if now - _denied_seen.get(key, 0) > 60:
        _denied_seen[key] = now
        store.log("web", "접속 차단", ip=ctx.ip, result="fail", detail={"path": ctx.path[:80], "area": area})
    from . import pages_public
    return Resp(pages_public.denied_page(ctx), 403)


SEC_HEADERS = [("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
               ("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"),
               ("Strict-Transport-Security", "max-age=31536000")]


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "vpn-otp"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("VPNOTP_HTTP_LOG"):
            sys.stderr.write("%s %s\n" % (self.client_address[0], fmt % args))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_HEAD(self):
        self._dispatch("GET")

    def _dispatch(self, method):
        try:
            resp = self._handle(method)
        except Exception:
            tb = traceback.format_exc()
            sys.stderr.write(tb)
            store.set_meta("web_error", "%s %s" % (util.ts(), tb[-1500:]))
            from . import pages_public
            resp = Resp(pages_public.error_page(tb.strip().splitlines()[-1]), 500)
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.ctype)
        self.send_header("Content-Length", str(len(resp.body)))
        if resp.ctype.startswith("text/html") or resp.status in (303, 403):
            self.send_header("Cache-Control", "no-store")
        for k, v in SEC_HEADERS:
            self.send_header(k, v)
        for k, v in resp.headers:
            self.send_header(k, v)
        for c in getattr(self, "_cookies", []):
            self.send_header("Set-Cookie", c)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(resp.body)

    def _handle(self, method):
        store.request_sid("")
        ctx = Ctx(self, method)
        self._cookies = ctx.set_cookies
        for m, rx, fn, area in ROUTES:
            mt = rx.match(ctx.path)
            if not mt or m != method:
                continue
            if not _allowed(ctx, area):
                return _denied(ctx, area)
            if method == "POST":
                ctx.parse_body()
            if area == "admin":
                if not adminsvc.any_admin():
                    return redirect("/setup")
                sid = ctx.cookie("vs")
                ctx.sess = adminsvc.session(sid, touch=not (method == "GET" and ctx.arg("poll")))
                if ctx.sess:
                    ctx.admin = adminsvc.get(ctx.sess["admin_id"])
                if ctx.sess:
                    store.request_sid(ctx.sess["sid_hash"][:16])
                if not ctx.admin or ctx.admin["status"] != "active":
                    return redirect("/admin/login?next=" + urllib.parse.quote(ctx.path_qs if method == "GET" else "/admin/accounts"))
                if method == "POST" and not secrets.compare_digest(ctx.arg("csrf"), ctx.sess["csrf"]):
                    return Resp("요청이 만료됐습니다. 화면을 새로 고친 뒤 다시 하세요.", 400, "text/plain; charset=utf-8")
                on, until = services.unmask_window(ctx.sess)
                ctx.unmasked = on
                ctx.unmask_left = int((util.parse_ts(until) - util.now()).total_seconds()) if on else 0
            elif method == "POST" and area in ("public", "setup", "login"):
                if not ctx.cookie("vpc") or not secrets.compare_digest(ctx.arg("csrf"), ctx.cookie("vpc")):
                    return Resp("요청이 만료됐습니다. 화면을 새로 고친 뒤 다시 하세요.", 400, "text/plain; charset=utf-8")
            try:
                r = fn(ctx, *mt.groups())
            except AppError as exc:
                back = ctx.arg("back") or ctx.h.headers.get("Referer", "")
                back = urllib.parse.urlsplit(back)
                back = back.path + ("?" + back.query if back.query else "") if back.path else _get_fallback(ctx.path)
                return redirect(safe_next(back, _get_fallback(ctx.path)), err_flash(exc))
            if isinstance(r, str):
                r = Resp(r)
            return r
        return Resp("없는 주소입니다.", 404, "text/plain; charset=utf-8")


def _get_fallback(path):
    """오류를 보여 줄 화면: 돌아갈 곳(back)이 없으면 이 주소나 그 위 주소 중 열 수 있는 화면"""
    p = path
    while p and p != "/":
        if any(m == "GET" and rx.match(p) for m, rx, fn, area in ROUTES):
            return p
        p = p.rsplit("/", 1)[0]
    return "/admin/accounts"


@route("GET", r"/static/([a-z0-9_.-]+)", "static")
def static(ctx, name):
    path = os.path.join(config.STATIC_DIR, name)
    if not os.path.isfile(path):
        return Resp("없음", 404, "text/plain")
    with open(path, "rb") as fh:
        data = fh.read()
    return Resp(data, 200, (mimetypes.guess_type(name)[0] or "application/octet-stream") + ("; charset=utf-8" if name.endswith((".css", ".js")) else ""),
                headers=[("Cache-Control", "max-age=3600")])


@route("GET", r"/", "static")
def root(ctx):
    return redirect("/admin/accounts")


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        port = "" if config.HTTPS_PORT == 443 else ":%d" % config.HTTPS_PORT
        self.send_response(301)
        self.send_header("Location", "https://%s%s%s" % (host, port, self.path))
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET

    def log_message(self, *a):
        pass


def make_server(port=None, tls=True):
    from . import pages_accounts, pages_backup, pages_dept, pages_logs, pages_org, pages_public, pages_report, pages_settings  # noqa: F401  (경로 등록)
    srv = ThreadingServer(("0.0.0.0", port or config.HTTPS_PORT), Handler)
    if tls and not config.NO_TLS:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(config.TLS_CERT, config.TLS_KEY)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def main():
    store.init()
    services.start_jobs()
    srv = make_server()
    if not config.NO_TLS and config.HTTP_PORT:
        try:
            r = ThreadingServer(("0.0.0.0", config.HTTP_PORT), RedirectHandler)
            threading.Thread(target=r.serve_forever, daemon=True).start()
        except OSError as exc:
            sys.stderr.write("HTTP %d 열기 실패(HTTPS 만 씀): %s\n" % (config.HTTP_PORT, exc))
    print("vpn-otp-web listening on %d" % (config.HTTPS_PORT,), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
