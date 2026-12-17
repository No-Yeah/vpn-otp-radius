"""root 도우미 데몬에 요청 보내기."""
import json
import socket

from . import config
from .errors import AppError


def call(cmd, timeout=120, **args):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(config.HELPER_SOCK)
        s.sendall((json.dumps({"cmd": cmd, "args": args}, ensure_ascii=False) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except (FileNotFoundError, ConnectionRefusedError):
        raise AppError("서버 도우미(vpn-otp-helper)에 연결하지 못했습니다", "도우미 서비스가 꺼져 있습니다",
                       "서버에서 systemctl restart vpn-otp-helper 를 실행하세요")
    except PermissionError:
        raise AppError("서버 도우미에 연결할 권한이 없습니다", "%s 권한이 맞지 않습니다" % config.HELPER_SOCK,
                       "systemctl restart vpn-otp-helper 를 실행하세요")
    except socket.timeout:
        raise AppError("서버 도우미가 응답하지 않습니다", "%d초 안에 답이 없었습니다" % timeout, "journalctl -u vpn-otp-helper 를 확인하세요")
    finally:
        s.close()
    try:
        res = json.loads(buf.decode())
    except ValueError:
        raise AppError("서버 도우미 응답을 읽지 못했습니다", buf[:200].decode("utf-8", "replace"), "journalctl -u vpn-otp-helper 를 확인하세요")
    if not res.get("ok"):
        raise AppError(res.get("message", "실패"), res.get("cause", ""), res.get("fix", ""))
    return res
