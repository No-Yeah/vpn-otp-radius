"""경로와 상수. 시험할 때는 VPNOTP_ROOT 로 모든 경로 앞에 다른 폴더를 붙일 수 있다."""
import os

ROOT = os.environ.get("VPNOTP_ROOT", "")


def _load_defaults(path="/etc/default/vpn-otp"):
    """install.sh 가 남긴 값(FreeRADIUS 폴더, HTTPS 포트)을 환경변수가 없을 때만 쓴다."""
    if ROOT:
        return
    try:
        with open(path) as fh:
            for line in fh:
                k, sep, v = line.strip().partition("=")
                if sep and k.startswith("VPNOTP_"):
                    os.environ.setdefault(k, v)
    except OSError:
        pass


_load_defaults()


def p(path):
    return ROOT + path if ROOT else path


APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")

ETC_DIR = p("/etc/vpn-otp")
DATA_DIR = p("/var/lib/vpn-otp")
WEB_DATA_DIR = os.path.join(DATA_DIR, "web")      # vpnotpweb 전용 (DB)
DB_PATH = os.path.join(WEB_DATA_DIR, "vpn-otp.db")
OTP_DIR = p("/var/lib/vpn-otp/otp")
RADLOG_DIR = p("/var/log/vpn-otp-radius")
AUTH_LOG = os.path.join(RADLOG_DIR, "auth.log")
ACCT_LOG = os.path.join(RADLOG_DIR, "acct.log")
RUN_DIR = p("/run/vpn-otp")
HELPER_SOCK = os.environ.get("VPNOTP_HELPER_SOCK", os.path.join(RUN_DIR, "helper.sock"))

TLS_CERT = os.path.join(ETC_DIR, "tls", "cert.pem")
TLS_KEY = os.path.join(ETC_DIR, "tls", "key.pem")
INITIAL_PW_FILE = os.path.join(ETC_DIR, "initial_password")
LOCAL_SECRET_FILE = os.path.join(ETC_DIR, "radius_local_secret")
SMTP_PW_FILE = os.path.join(ETC_DIR, "smtp_password")
SETUP_CODE_FILE = os.path.join(ETC_DIR, "setup_code")
RAD_JSON = os.path.join(ETC_DIR, "radius_clients.json")

FR_DIR = os.environ.get("VPNOTP_FR_DIR", p("/etc/freeradius/3.0"))
FR_CLIENTS = os.path.join(FR_DIR, "clients.conf")
PAM_FILE = p("/etc/pam.d/radiusd")
FR_LOG = p("/var/log/freeradius/radius.log")

VPN_GROUP = "vpnotp"          # VPN 계정이 들어가는 리눅스 그룹
NOOTP_GROUP = "vpnotp-nootp"  # OTP 임시 중지
HOLD_GROUP = "vpnotp-hold"    # 로그인 임시 중지
EXPIRED_GROUP = "vpnotp-expired"  # 비밀번호 사용 기간 지남 (접속 막음)
SERVICE_USER = "vpnotpweb"    # 관리 웹이 도는 계정
RADIUS_USER = "freerad"

RADIUS_HOST = os.environ.get("VPNOTP_RADIUS_HOST", "127.0.0.1")
RADIUS_PORT = int(os.environ.get("VPNOTP_RADIUS_PORT", "1812"))
RADIUS_SOURCE = os.environ.get("VPNOTP_RADIUS_SOURCE", "127.0.0.2")  # 관리 웹 전용 RADIUS 클라이언트 주소

HTTPS_PORT = int(os.environ.get("VPNOTP_HTTPS_PORT", "443"))
HTTP_PORT = int(os.environ.get("VPNOTP_HTTP_PORT", "80"))
NO_TLS = os.environ.get("VPNOTP_NO_TLS") == "1"   # 시험용

VERSION = "1.0.0"
