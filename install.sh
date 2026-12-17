#!/bin/sh
# VPN OTP 인증 서버 설치 (Ubuntu 26.04 LTS 기준)
#   FreeRADIUS + PAM(google-authenticator) 으로 VPN 장비의 로그인(비밀번호+OTP)을 확인하고,
#   HTTPS 관리 웹(계정·기록·RADIUS 장비·설정)을 띄운다.
#
# 사용:  sudo sh install.sh                     (물어보며 설치)
#        sudo sh install.sh -y --admin-cidr 10.10.5.0/24 --company-cidr 10.10.0.0/16
# 여러 번 실행해도 됩니다. 이미 설치돼 있으면 프로그램만 새로 깔고 설정·계정·기록은 그대로 둡니다.
if [ -z "${BASH_VERSION:-}" ]; then
  if command -v bash >/dev/null 2>&1; then exec bash "$0" "$@"; fi
  echo "오류: bash 가 없습니다. 조치: apt-get install bash 후 다시 실행하세요" >&2
  exit 1
fi
set -Eeuo pipefail
umask 022

VPNOTP_VERSION="1.0.0"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG=/var/log/vpn-otp-install.log
BK_DIR=/var/backups/vpn-otp
APP=/opt/vpn-otp
ETC=/etc/vpn-otp
DATA=/var/lib/vpn-otp
RADLOG=/var/log/vpn-otp-radius
SVC_USER=vpnotpweb

ADMIN_CIDRS=() COMPANY_CIDRS=() MAIL_DOMAINS=() VPN_DEVICES=()
PORTAL_URL="" YES=0 NO_UFW=0 NO_SSHD=0 FORCE_OS=0 HTTPS_PORT=443 INIT_PW=""

usage() {
  cat <<'EOF'
사용: sudo sh install.sh [옵션]
  --admin-cidr IP/대역       관리 화면에 들어올 수 있는 대역 (여러 번 가능). 기본: 지금 SSH 로 접속한 IP
  --company-cidr IP/대역     메일의 비밀번호 변경 링크를 열 수 있는 자사 대역 (여러 번 가능)
  --portal-url URL           메일 링크 앞부분. 기본: https://<서버 IP>/password
  --mail-domain 도메인       메일 허용 도메인 (여러 번 가능, 예: example.com, *.example.com)
  --vpn-device IP            VPN 장비(RADIUS 클라이언트) IP 를 미리 등록 (비밀키는 자동 생성해 마지막에 보여 줌)
  --https-port 포트          관리 웹 HTTPS 포트 (기본 443)
  --no-ufw                   서버 방화벽(ufw) 규칙을 건드리지 않음
  --no-sshd                  VPN 계정의 SSH 로그인 막기 설정을 넣지 않음
  --force-os                 Ubuntu 26.04 가 아니어도 설치 (시험용)
  -y, --yes                  묻지 않고 기본값으로 설치
  -h, --help                 이 도움말
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --admin-cidr) ADMIN_CIDRS+=("${2:?--admin-cidr 뒤에 값이 필요합니다}"); shift 2 ;;
    --company-cidr) COMPANY_CIDRS+=("${2:?--company-cidr 뒤에 값이 필요합니다}"); shift 2 ;;
    --portal-url) PORTAL_URL="${2:?--portal-url 뒤에 값이 필요합니다}"; shift 2 ;;
    --mail-domain) MAIL_DOMAINS+=("${2:?--mail-domain 뒤에 값이 필요합니다}"); shift 2 ;;
    --vpn-device) VPN_DEVICES+=("${2:?--vpn-device 뒤에 값이 필요합니다}"); shift 2 ;;
    --https-port) HTTPS_PORT="${2:?--https-port 뒤에 값이 필요합니다}"; shift 2 ;;
    --no-ufw) NO_UFW=1; shift ;;
    --no-sshd) NO_SSHD=1; shift ;;
    --force-os) FORCE_OS=1; shift ;;
    -y|--yes) YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "오류: 모르는 옵션 $1" >&2; echo "  조치: sh install.sh --help 로 옵션을 확인하세요" >&2; exit 1 ;;
  esac
done

# ---- 출력 · 오류 ----------------------------------------------------------------------
STEP="준비"
FIX=""
say()  { printf '%s\n' "$*"; printf '%s %s\n' "$(date '+%F %T')" "$*" >>"$LOG" 2>/dev/null || true; }
step() { STEP="$1"; FIX="${2:-}"; say ""; say "== $1"; }
ok()   { say "   정상: $*"; }
warn() { say "   주의: $*"; }
die() {
  {
    printf '\n오류: %s\n' "$1"
    [ -n "${2:-}" ] && printf '  원인: %s\n' "$2"
    [ -n "${3:-}" ] && printf '  조치: %s\n' "$3"
    printf '  설치 기록: %s (여러 번 실행해도 되니, 고친 뒤 install.sh 를 다시 실행하세요)\n' "$LOG"
  } >&2
  printf '%s 오류: %s / 원인: %s / 조치: %s\n' "$(date '+%F %T')" "$1" "${2:-}" "${3:-}" >>"$LOG" 2>/dev/null || true
  exit 1
}
on_err() {
  local rc=$? line=$1 cmd=$2
  trap - ERR
  echo "---- 설치 기록 마지막 부분 ($LOG) ----" >&2
  tail -n 15 "$LOG" >&2 2>/dev/null || true
  die "'$STEP' 단계에서 멈췄습니다 (줄 $line, 종료 코드 $rc)" "실행한 명령: $cmd" "${FIX:-위 출력의 오류 문장을 확인하세요}"
}
trap 'on_err $LINENO "$BASH_COMMAND"' ERR
q() { "$@" >>"$LOG" 2>&1; }   # 출력이 많은 명령은 설치 기록에만 남긴다

ask() {   # ask 변수 "질문" "기본값"
  local __v="$1" __q="$2" __d="${3:-}" __a=""
  if [ "$YES" = 1 ] || [ ! -t 0 ]; then printf -v "$__v" '%s' "$__d"; return; fi
  read -r -p "   $__q${__d:+ [$__d]}: " __a || true
  printf -v "$__v" '%s' "${__a:-$__d}"
}

# ---- 1. 확인 -----------------------------------------------------------------------
[ "$(id -u)" = 0 ] || { echo "오류: root 권한이 필요합니다" >&2; echo "  조치: sudo sh install.sh" >&2; exit 1; }
mkdir -p "$(dirname "$LOG")"; touch "$LOG"; chmod 600 "$LOG"
say "vpn-otp $VPNOTP_VERSION 설치 ($(date '+%F %T'))"

step "운영체제 확인"
[ -r /etc/os-release ] || die "운영체제를 확인하지 못했습니다" "/etc/os-release 가 없습니다" "Ubuntu 26.04 에서 실행하세요"
OS_ID="$(. /etc/os-release; echo "${ID:-}")"; OS_VER="$(. /etc/os-release; echo "${VERSION_ID:-}")"; OS_NAME="$(. /etc/os-release; echo "${PRETTY_NAME:-}")"
if [ "$OS_ID" != "ubuntu" ]; then
  [ "$FORCE_OS" = 1 ] || die "Ubuntu 가 아닙니다 (${OS_NAME:-알 수 없음})" "이 설치 스크립트는 Ubuntu 26.04 용입니다" "Ubuntu 26.04 서버에서 실행하세요 (시험이면 --force-os)"
  warn "Ubuntu 가 아니지만 --force-os 로 계속합니다"
elif [ "$OS_VER" != "26.04" ]; then
  [ "$FORCE_OS" = 1 ] || die "Ubuntu ${OS_VER:-?} 입니다" "Ubuntu 26.04 기준으로 만들고 시험했습니다" "26.04 에 설치하세요. 다른 버전에서 시험하려면 --force-os 를 붙이세요"
  warn "Ubuntu $OS_VER 에서 --force-os 로 계속합니다"
else
  ok "$OS_NAME"
fi
case "$(uname -m)" in x86_64|aarch64) ok "CPU $(uname -m)" ;; *) warn "시험하지 않은 CPU 입니다: $(uname -m)" ;; esac
[[ "$HTTPS_PORT" =~ ^[0-9]+$ ]] && [ "$HTTPS_PORT" -ge 1 ] && [ "$HTTPS_PORT" -le 65535 ] || die "--https-port 값이 맞지 않습니다" "$HTTPS_PORT" "1~65535 사이 숫자"
for f in app/vpnotp/web.py app/bin/vpn-otp-web conf/pam-radiusd conf/freeradius/site-vpn-otp; do
  [ -f "$HERE/$f" ] || die "설치 파일이 빠져 있습니다: $f" "압축을 덜 풀었거나 파일이 지워졌습니다" "zip 을 다시 풀고 그 폴더에서 sh install.sh 를 실행하세요"
done

UPGRADE=0
[ -d "$APP/vpnotp" ] && UPGRADE=1
[ "$UPGRADE" = 1 ] && say "   이미 설치돼 있습니다: 프로그램만 새로 깔고 설정·계정·기록은 그대로 둡니다"

# (정보를 얻는 명령은 실패해도 설치를 멈추지 않게 '|| true' 를 붙인다)
# 192.0.2.1 은 문서용 주소: 실제로 보내지 않고, 밖으로 나갈 때 쓰는 이 서버 IP 만 경로표에서 찾는다
SERVER_IP="$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1 || true)"
[ -n "$SERVER_IP" ] || SERVER_IP="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -m 1 . || true)"
[ -n "$SERVER_IP" ] || SERVER_IP="127.0.0.1"
ok "서버 IP $SERVER_IP"
PORT_PART=""
if [ "$HTTPS_PORT" != 443 ]; then PORT_PART=":$HTTPS_PORT"; fi

# 443 을 다른 프로그램이 쓰는지
if ss -ltnpH "sport = :$HTTPS_PORT" 2>/dev/null | grep -v 'python3' | grep -q .; then
  who="$(ss -ltnpH "sport = :$HTTPS_PORT" 2>/dev/null | sed -n 's/.*users:((\"\([^\"]*\)\".*/\1/p' | head -1 || true)"
  die "포트 $HTTPS_PORT 를 다른 프로그램(${who:-알 수 없음})이 쓰고 있습니다" "관리 웹이 같은 포트를 열 수 없습니다" \
      "그 프로그램을 멈추거나, --https-port 8443 처럼 다른 포트를 고르세요"
fi

# ---- 2. 물어보기 ---------------------------------------------------------------------
step "설치 값 정하기"
SSH_IP="${SSH_CONNECTION:-${SSH_CLIENT:-}}"; SSH_IP="${SSH_IP%% *}"
[ -n "$SSH_IP" ] || SSH_IP="$(who -m 2>/dev/null | sed -n 's/.*(\([0-9a-fA-F:.]*\)).*/\1/p' | head -1 || true)"
if [ "${#ADMIN_CIDRS[@]}" = 0 ] && [ "$UPGRADE" = 0 ]; then
  dflt=""
  [ -n "$SSH_IP" ] && dflt="$SSH_IP/32"
  ask a "관리 화면에 들어올 IP 또는 대역 (예: 10.10.5.0/24, 쉼표로 여러 개)" "$dflt"
  [ -n "$a" ] || die "관리 화면 허용 IP 를 정하지 못했습니다" "SSH 접속 IP 를 알 수 없고 입력도 없습니다" "--admin-cidr 10.10.5.0/24 처럼 넣어 다시 실행하세요"
  IFS=',' read -r -a ADMIN_CIDRS <<<"${a// /}"
fi
if [ "${#COMPANY_CIDRS[@]}" = 0 ] && [ "$UPGRADE" = 0 ]; then
  ask c "메일의 비밀번호 변경 링크를 열 자사 대역 (비우면 관리 대역만)" ""
  [ -n "$c" ] && IFS=',' read -r -a COMPANY_CIDRS <<<"${c// /}"
fi
if [ -z "$PORTAL_URL" ] && [ "$UPGRADE" = 0 ]; then
  ask PORTAL_URL "메일 링크 주소 (사용자가 사내망에서 여는 주소)" "https://$SERVER_IP$PORT_PART/password"
fi
if [ "${#MAIL_DOMAINS[@]}" = 0 ] && [ "$UPGRADE" = 0 ]; then
  ask m "회사 메일 도메인 (허용 도메인, 쉼표로 여러 개, 나중에 웹에서도 정함)" ""
  [ -n "$m" ] && IFS=',' read -r -a MAIL_DOMAINS <<<"${m// /}"
fi
if [ "$UPGRADE" = 0 ] && [ "$YES" = 0 ] && [ -t 0 ]; then
  say "   새 VPN 계정에 넣을 초기 비밀번호를 정하세요 (메일로는 보내지 않습니다. 비우면 나중에 웹 설정 > 일반에서 정함)"
  read -r -s -p "   초기 비밀번호: " INIT_PW || true; echo
  if [ -n "$INIT_PW" ]; then
    read -r -s -p "   한 번 더: " p2 || true; echo
    [ "$INIT_PW" = "$p2" ] || die "초기 비밀번호 확인이 다릅니다" "두 번 넣은 값이 다릅니다" "다시 실행하세요"
  fi
fi
for c in "${ADMIN_CIDRS[@]}" "${COMPANY_CIDRS[@]}" "${VPN_DEVICES[@]}"; do
  python3 -I -c 'import ipaddress,sys; n=ipaddress.ip_network(sys.argv[1], strict=False); sys.exit(0 if n.prefixlen else 1)' "$c" 2>/dev/null \
    || die "IP 형식이 맞지 않습니다: $c" "IP 또는 CIDR(예: 10.10.5.0/24)이어야 하고 모든 IP(0.0.0.0/0)는 안 됩니다" "값을 고쳐 다시 실행하세요"
done
ok "관리 허용: ${ADMIN_CIDRS[*]:-(기존 설정 유지)}  링크 허용: ${COMPANY_CIDRS[*]:-(관리 대역만)}"

# ---- 3. 패키지 ---------------------------------------------------------------------
step "패키지 설치 (FreeRADIUS, PAM OTP, qrencode, chrony)" \
     "apt 저장소 연결(인터넷 또는 사내 미러)을 확인하고 'apt-get update' 를 직접 실행해 오류를 보세요. 다른 apt 작업이 돌고 있으면 끝난 뒤 다시 실행하세요"
export DEBIAN_FRONTEND=noninteractive
APT_OPTS=(-o DPkg::Lock::Timeout=300 -q)
q apt-get "${APT_OPTS[@]}" update
q apt-get "${APT_OPTS[@]}" install -y freeradius freeradius-utils libpam-google-authenticator qrencode python3 openssl chrony ca-certificates iproute2 rsync openssh-client
PYV="$(python3 -I -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
python3 -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || die "Python $PYV 은 너무 오래됐습니다" "3.10 이상이 필요합니다" "Ubuntu 26.04 의 python3 를 쓰세요"
ok "freeradius $(dpkg-query -W -f='${Version}' freeradius), python $PYV"
q systemctl enable --now chrony || warn "chrony 를 켜지 못했습니다 (서버 시간이 틀리면 OTP 가 모두 실패합니다)"

FR_DIR=""
for d in /etc/freeradius/3.0 /etc/freeradius/3.2 /etc/freeradius; do
  if [ -f "$d/radiusd.conf" ]; then FR_DIR="$d"; break; fi
done
[ -n "$FR_DIR" ] || die "FreeRADIUS 설정 폴더를 찾지 못했습니다" "/etc/freeradius/*/radiusd.conf 가 없습니다" "apt-get install --reinstall freeradius 후 다시 실행하세요"
id freerad >/dev/null 2>&1 || die "freerad 계정이 없습니다" "freeradius 패키지 설치가 덜 끝났습니다" "apt-get install --reinstall freeradius"
GA_SO="$(ls /usr/lib/*/security/pam_google_authenticator.so /lib/*/security/pam_google_authenticator.so 2>/dev/null | head -1 || true)"
[ -n "$GA_SO" ] || die "pam_google_authenticator.so 를 찾지 못했습니다" "libpam-google-authenticator 설치가 덜 끝났습니다" "apt-get install --reinstall libpam-google-authenticator"
ok "FreeRADIUS 설정 폴더 $FR_DIR"

# ---- 4. 백업 -----------------------------------------------------------------------
step "기존 설정 백업" "디스크 공간($BK_DIR)을 확인하세요"
install -d -m 700 "$BK_DIR"
TS="$(date +%Y%m%d-%H%M%S)"
if [ ! -f "$BK_DIR/original.tar.gz" ]; then
  tar --ignore-failed-read -czf "$BK_DIR/original.tar.gz" -C / "${FR_DIR#/}" etc/pam.d/radiusd >>"$LOG" 2>&1 || true
  ok "처음 상태 $BK_DIR/original.tar.gz (지울 때 uninstall.sh 가 이것으로 되돌립니다)"
fi
tar --ignore-failed-read -czf "$BK_DIR/before-$TS.tar.gz" -C / "${FR_DIR#/}" etc/pam.d/radiusd >>"$LOG" 2>&1 || true
ok "이번 설치 전 상태 $BK_DIR/before-$TS.tar.gz"

restore_fr() {
  warn "FreeRADIUS 설정을 설치 전 상태로 되돌립니다"
  rm -rf "${FR_DIR:?}.vpnotp-failed"; mv "$FR_DIR" "$FR_DIR.vpnotp-failed" || true
  tar -xzf "$BK_DIR/before-$TS.tar.gz" -C / >>"$LOG" 2>&1 || true
  if ! tar -tzf "$BK_DIR/before-$TS.tar.gz" 2>/dev/null | grep -q '^etc/pam.d/radiusd$'; then rm -f /etc/pam.d/radiusd; fi
  q systemctl restart freeradius || true
}

# ---- 5. 계정·폴더·프로그램 --------------------------------------------------------------
step "계정·폴더 만들기"
for g in vpnotp vpnotp-nootp vpnotp-hold vpnotp-expired; do getent group "$g" >/dev/null || q groupadd --system "$g"; done
id "$SVC_USER" >/dev/null 2>&1 || q useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --user-group "$SVC_USER"
q usermod -aG shadow freerad
install -d -m 755 -o root -g root "$APP" "$APP/bin" "$DATA"
install -d -m 700 -o freerad -g freerad "$DATA/otp"
install -d -m 700 -o "$SVC_USER" -g "$SVC_USER" "$DATA/web" "$ETC" "$ETC/tls"
install -d -m 2750 -o freerad -g "$SVC_USER" "$RADLOG"
# VPN 기록은 FreeRADIUS 가 날짜별 파일(auth-YYYYMMDD.log)로 만든다. 업그레이드 전 auth.log 는 로그 압축이 날짜별로 나눠 넣고 지운다.
install -d -m 755 -o root -g root "$DATA/backup"          # 백업 실행 상태 (관리 웹이 읽음)
install -d -m 700 -o root -g root "$BK_DIR/system" "$BK_DIR/logs"
ok "VPN 계정 그룹 vpnotp, 관리 웹 계정 $SVC_USER, freerad → shadow 그룹"

step "프로그램 복사 ($APP)"
rm -rf "$APP/vpnotp.new"
cp -r "$HERE/app/vpnotp" "$APP/vpnotp.new"
find "$APP/vpnotp.new" -name '__pycache__' -prune -exec rm -rf {} +
chown -R root:root "$APP/vpnotp.new"; chmod -R u=rwX,go=rX "$APP/vpnotp.new"
rm -rf "$APP/vpnotp.old"; [ -d "$APP/vpnotp" ] && mv "$APP/vpnotp" "$APP/vpnotp.old"
mv "$APP/vpnotp.new" "$APP/vpnotp"
install -m 755 "$HERE"/app/bin/vpn-otp-* "$APP/bin/"
q python3 -I -m compileall -q "$APP/vpnotp" || true
ln -sfn "$APP/bin/vpn-otp-ctl" /usr/local/sbin/vpn-otp-ctl
# 관리자가 더한 줄(예: https_proxy=… 특일 정보 연동용)은 남기고 설치가 쓰는 두 줄만 새로 쓴다
{ printf 'VPNOTP_FR_DIR=%s\nVPNOTP_HTTPS_PORT=%s\n' "$FR_DIR" "$HTTPS_PORT"
  [ -f /etc/default/vpn-otp ] && grep -vE '^VPNOTP_(FR_DIR|HTTPS_PORT)=' /etc/default/vpn-otp || true; } >/etc/default/vpn-otp.new
mv /etc/default/vpn-otp.new /etc/default/vpn-otp
ok "vpn-otp-ctl 명령 설치 (/usr/local/sbin)"

# ---- 6. 비밀값·인증서 ----------------------------------------------------------------
step "비밀값·HTTPS 인증서" "openssl 이 동작하는지 확인하세요"
gen() { python3 -I -c 'import secrets,string,sys;a=string.ascii_letters+string.digits;print("".join(secrets.choice(a) for _ in range(int(sys.argv[1]))))' "$1"; }
own600() { chown "$SVC_USER:$SVC_USER" "$1"; chmod 600 "$1"; }
if [ ! -s "$ETC/radius_local_secret" ]; then gen 32 >"$ETC/radius_local_secret"; fi
own600 "$ETC/radius_local_secret"
[ -f "$ETC/radius_clients.json" ] || printf '{\n  "clients": []\n}\n' >"$ETC/radius_clients.json"
own600 "$ETC/radius_clients.json"
NEW_DEV_SECRET=""
if [ "${#VPN_DEVICES[@]}" -gt 0 ]; then
  NEW_DEV_SECRET="$(gen 24)"
  tmpf="$(mktemp)"; printf '%s\n' "$NEW_DEV_SECRET" >"$tmpf"
  args=(); for d in "${VPN_DEVICES[@]}"; do args+=(--ip "$d"); done
  q python3 -I "$APP/vpnotp/radclients.py" seed --json "$ETC/radius_clients.json" --secret-file "$tmpf" "${args[@]}"
  rm -f "$tmpf"; own600 "$ETC/radius_clients.json"
  ok "VPN 장비 ${VPN_DEVICES[*]} 등록"
fi
if [ -n "$INIT_PW" ]; then
  probs="$(VPNOTP_PW="$INIT_PW" python3 -I -c 'import os,sys;sys.path.insert(0,"'"$APP"'");from vpnotp import util;print(" / ".join(util.password_problems(os.environ["VPNOTP_PW"])))')"
  if [ -n "$probs" ]; then warn "초기 비밀번호를 쓰지 않았습니다: $probs (웹 설정 > 일반에서 정하세요)"
  else printf '%s\n' "$INIT_PW" >"$ETC/initial_password"; own600 "$ETC/initial_password"; ok "초기 비밀번호 저장"; fi
  INIT_PW=""
fi
if [ ! -s "$ETC/tls/cert.pem" ] || [ ! -s "$ETC/tls/key.pem" ]; then
  hn="$(hostname -s 2>/dev/null || echo vpn-otp)"
  q openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
      -subj "/CN=$SERVER_IP" -addext "subjectAltName=IP:$SERVER_IP,DNS:$hn" \
      -keyout "$ETC/tls/key.pem" -out "$ETC/tls/cert.pem"
  ok "자체 서명 인증서 만듦 (825일). 회사 인증서가 있으면 $ETC/tls/cert.pem, key.pem 을 바꾸고 vpn-otp-web 을 다시 시작하세요"
else
  ok "기존 인증서 유지"
fi
chown -R "$SVC_USER:$SVC_USER" "$ETC/tls"; chmod 600 "$ETC/tls/key.pem"; chmod 644 "$ETC/tls/cert.pem"

# ---- 7. FreeRADIUS · PAM -------------------------------------------------------------
step "FreeRADIUS·PAM 설정" "설정 검사 오류 문장을 확인하세요. 서버에서 'freeradius -XC' 로 자세히 볼 수 있습니다"
install -m 640 -o root -g freerad "$HERE/conf/freeradius/site-vpn-otp" "$FR_DIR/sites-available/vpn-otp"
ln -sfn ../sites-available/vpn-otp "$FR_DIR/sites-enabled/vpn-otp"
if [ -e "$FR_DIR/sites-enabled/default" ]; then rm -f "$FR_DIR/sites-enabled/default"; ok "기본 가상 서버(default) 끔 (1812/1813 은 vpn-otp 가상 서버가 받음)"; fi
install -m 640 -o root -g freerad "$HERE/conf/freeradius/mod-vpn-otp-log" "$FR_DIR/mods-available/vpn-otp-log"
ln -sfn ../mods-available/vpn-otp-log "$FR_DIR/mods-enabled/vpn-otp-log"
[ -f "$FR_DIR/mods-available/pam" ] || die "FreeRADIUS pam 모듈 설정이 없습니다" "$FR_DIR/mods-available/pam 이 없습니다" "apt-get install --reinstall freeradius"
ln -sfn ../mods-available/pam "$FR_DIR/mods-enabled/pam"
sed -i -E 's/^([[:space:]]*auth_(bad|good)pass[[:space:]]*=[[:space:]]*)yes/\1no/' "$FR_DIR/radiusd.conf"
q python3 -I "$APP/vpnotp/radclients.py" render --json "$ETC/radius_clients.json" --clients-conf "$FR_DIR/clients.conf" \
     --web-secret-file "$ETC/radius_local_secret" --web-source 127.0.0.2
install -m 644 -o root -g root "$HERE/conf/pam-radiusd" /etc/pam.d/radiusd
install -d -m 755 /etc/systemd/system/freeradius.service.d
install -m 644 "$HERE/conf/systemd/freeradius-vpn-otp.conf" /etc/systemd/system/freeradius.service.d/vpn-otp.conf
rm -f /etc/logrotate.d/vpn-otp   # 예전 판의 주간 logrotate 는 쓰지 않음 (매일 00:00 로그 압축이 대신함)

# AppArmor: freeradius 프로필이 있으면 vpn-otp 폴더 허용을 local 파일에 넣는다
if [ -d /etc/apparmor.d ] && command -v apparmor_parser >/dev/null 2>&1; then
  prof="$(grep -lsE '^[[:space:]]*(profile[[:space:]]+[^[:space:]]*freeradius|/usr/sbin/freeradius[[:space:]])' /etc/apparmor.d/* 2>/dev/null | head -1 || true)"
  if [ -n "$prof" ]; then
    name="$(basename "$prof")"; loc="/etc/apparmor.d/local/$name"
    install -d -m 755 /etc/apparmor.d/local; touch "$loc"
    sed -i '/# >>> vpn-otp >>>/,/# <<< vpn-otp <<</d' "$loc"
    cat >>"$loc" <<'EOF'
# >>> vpn-otp >>>
/etc/shadow r,
/etc/pam.d/radiusd r,
/var/lib/vpn-otp/ r,
/var/lib/vpn-otp/otp/ rw,
/var/lib/vpn-otp/otp/** rwk,
/var/log/vpn-otp-radius/ r,
/var/log/vpn-otp-radius/* rw,
# <<< vpn-otp <<<
EOF
    if grep -q "local/$name" "$prof"; then
      q apparmor_parser -r "$prof" && ok "AppArmor 프로필 $name 에 vpn-otp 경로 허용" || warn "AppArmor 프로필을 다시 읽지 못했습니다 (자체 시험 결과를 확인하세요)"
    else
      warn "AppArmor 프로필 $name 이 local 파일을 읽지 않습니다. 자체 시험이 실패하면 $prof 에 vpn-otp 경로를 허용하세요"
    fi
  fi
fi

q systemctl daemon-reload
if ! freeradius -XC >>"$LOG" 2>&1; then
  errs="$(freeradius -XC 2>&1 | grep -iE 'error|fail' | tail -n 3 | tr '\n' ' ' || true)"
  restore_fr
  die "FreeRADIUS 가 새 설정을 거부했습니다" "${errs:-freeradius -XC 실패}" "위 오류 문장을 확인하세요. 설정은 설치 전으로 되돌렸습니다"
fi
ok "FreeRADIUS 설정 검사 통과"
q systemctl enable freeradius
if ! q systemctl restart freeradius; then
  restore_fr
  die "FreeRADIUS 를 다시 시작하지 못했습니다" "$(journalctl -u freeradius -n 5 --no-pager 2>/dev/null | tail -n 3 | tr '\n' ' ' || true)" "journalctl -u freeradius 를 확인하세요. 설정은 설치 전으로 되돌렸습니다"
fi
ok "FreeRADIUS 실행 중 (UDP 1812 인증, 1813 접속 기록)"

# ---- 8. SSH 막기 ---------------------------------------------------------------------
if [ "$NO_SSHD" = 0 ] && command -v sshd >/dev/null 2>&1 && [ -d /etc/ssh/sshd_config.d ]; then
  step "VPN 계정 SSH 로그인 막기"
  install -m 644 "$HERE/conf/sshd-vpn-otp.conf" /etc/ssh/sshd_config.d/60-vpn-otp.conf
  if sshd -t >>"$LOG" 2>&1; then
    q systemctl reload ssh 2>/dev/null || q systemctl reload sshd 2>/dev/null || true
    ok "DenyGroups vpnotp (/etc/ssh/sshd_config.d/60-vpn-otp.conf)"
  else
    rm -f /etc/ssh/sshd_config.d/60-vpn-otp.conf
    warn "sshd 설정 검사에 실패해 넣지 않았습니다 ('sshd -t' 로 기존 설정 오류를 확인하세요)"
  fi
fi

# ---- 9. 서비스 ---------------------------------------------------------------------
step "관리 웹 서비스 시작" "journalctl -u vpn-otp-helper -u vpn-otp-web 으로 오류를 확인하세요"
install -m 644 "$HERE/conf/systemd/vpn-otp-helper.service" /etc/systemd/system/vpn-otp-helper.service
install -m 644 "$HERE/conf/systemd/vpn-otp-web.service" /etc/systemd/system/vpn-otp-web.service
for u in vpn-otp-backup.service vpn-otp-backup.timer vpn-otp-logarchive.service vpn-otp-logarchive.timer; do
  install -m 644 "$HERE/conf/systemd/$u" "/etc/systemd/system/$u"
done
q systemctl daemon-reload
q systemctl enable vpn-otp-helper vpn-otp-web
q systemctl enable --now vpn-otp-logarchive.timer vpn-otp-backup.timer || warn "백업·로그 압축 타이머를 켜지 못했습니다 (systemctl status vpn-otp-logarchive.timer). 관리 웹 설정 > 백업에서 다시 저장하세요"
ok "백업 일정 등록: 로그 압축 매일 00:00, 시스템·설정 백업 매일 01:30 (설정 > 백업에서 바꿈)"
q systemctl restart vpn-otp-helper
for i in $(seq 1 20); do [ -S /run/vpn-otp/helper.sock ] && break; sleep 0.5; done
[ -S /run/vpn-otp/helper.sock ] || die "서버 도우미(vpn-otp-helper)가 시작되지 않았습니다" "$(journalctl -u vpn-otp-helper -n 5 --no-pager 2>/dev/null | tail -n 2 | tr '\n' ' ' || true)" "journalctl -u vpn-otp-helper 를 확인하세요"
ok "vpn-otp-helper 실행 중"

init_args=()
for c in "${ADMIN_CIDRS[@]}"; do init_args+=(--admin-cidr "$c"); done
for c in "${COMPANY_CIDRS[@]}"; do init_args+=(--company-cidr "$c"); done
for d in "${MAIL_DOMAINS[@]}"; do init_args+=(--mail-domain "$d"); done
[ -n "$PORTAL_URL" ] && init_args+=(--portal-url "$PORTAL_URL")
FIX="vpn-otp-ctl status 로 상태를 보고, /var/lib/vpn-otp/web 권한(vpnotpweb 700)을 확인하세요"
/usr/local/sbin/vpn-otp-ctl init "${init_args[@]}" | sed 's/^/   /' | tee -a "$LOG"
if [ "$NO_UFW" = 0 ]; then
  /usr/local/sbin/vpn-otp-ctl apply 2>&1 | sed 's/^/   /' | tee -a "$LOG" || warn "RADIUS 장비·방화벽 적용 중 문제가 있었습니다 (vpn-otp-ctl apply 로 다시 시도)"
  if ufw status 2>/dev/null | grep -q "Status: active"; then
    ok "ufw 켜짐: 관리 웹(${HTTPS_PORT}/tcp)은 허용 대역에서만, RADIUS(1812-1813/udp)는 등록한 VPN 장비에서만 받습니다"
  else
    warn "서버 방화벽(ufw)이 꺼져 있습니다. 켜지 않고 두었으니, 서버 앞 방화벽에서 ${HTTPS_PORT}/tcp 와 1812-1813/udp 를 필요한 곳에만 여세요"
  fi
fi
q systemctl restart vpn-otp-web
for i in $(seq 1 30); do ss -ltnH "sport = :$HTTPS_PORT" 2>/dev/null | grep -q . && break; sleep 0.5; done
ss -ltnH "sport = :$HTTPS_PORT" 2>/dev/null | grep -q . || die "관리 웹이 포트 $HTTPS_PORT 를 열지 못했습니다" \
  "$(journalctl -u vpn-otp-web -n 5 --no-pager 2>/dev/null | tail -n 2 | tr '\n' ' ' || true)" "journalctl -u vpn-otp-web 을 확인하세요"
ok "vpn-otp-web 실행 중 (https://$SERVER_IP$PORT_PART/admin)"

# ---- 10. 자체 시험 -------------------------------------------------------------------
step "자체 시험: 임시 계정을 만들어 VPN 과 같은 경로(RADIUS → PAM → OTP)로 로그인해 보고 지웁니다"
trap - ERR
set +e
ST_OUT="$(/usr/local/sbin/vpn-otp-ctl selftest 2>&1)"; ST_RC=$?
set -e
printf '%s\n' "$ST_OUT" | sed 's/^/   /' | tee -a "$LOG"
trap 'on_err $LINENO "$BASH_COMMAND"' ERR

SETUP_CODE=""
if CODE_OUT="$(/usr/local/sbin/vpn-otp-ctl setup-code 2>/dev/null)"; then
  SETUP_CODE="$(printf '%s\n' "$CODE_OUT" | sed -n 's/^최초 관리자 등록 코드: //p' || true)"
fi

URL="https://$SERVER_IP$PORT_PART"
say ""
say "=================================================================="
if [ "$ST_RC" = 0 ]; then say " 설치 완료: vpn-otp $VPNOTP_VERSION"; else say " 설치는 끝났지만 자체 시험이 실패했습니다 (위 원인·조치 참고)"; fi
say "=================================================================="
say " 관리 화면   $URL/admin"
if [ -n "$SETUP_CODE" ]; then
  say " 첫 관리자   $URL/setup  에서 등록하세요"
  # 설치 코드는 설치 기록 파일에 남기지 않는다
  printf ' 설치 코드   %s   (등록하면 바로 지워집니다. 잃어버리면 vpn-otp-ctl setup-code)\n' "$SETUP_CODE"
fi
if [ -n "$NEW_DEV_SECRET" ]; then
  printf ' VPN 장비    %s 의 RADIUS 비밀키: %s\n' "${VPN_DEVICES[*]}" "$NEW_DEV_SECRET"
  say "             VPN 장비에도 같은 비밀키를 넣으세요 (나중에 웹 RADIUS 장비 > 비밀키 보기로 다시 볼 수 있음)"
fi
say ""
say " 다음 할 일"
say "  1. 관리 허용 IP 의 PC 에서 위 주소를 열어 첫 관리자 등록 (자체 서명 인증서라 브라우저 경고가 나옵니다)"
say "  2. 설정 > 메일: SMTP 서버와 메일 허용 도메인"
say "  3. 설정 > 일반: 초기 비밀번호 (설치 때 넣지 않았다면), 메일 링크 주소 확인"
say "  4. RADIUS 장비: VPN 장비의 IP·비밀키 등록 → 장비에도 같은 값, 인증 포트 1812 / Accounting 1813"
say "  5. 설정 > 점검: 전체 점검 실행"
say ""
say " 서버 명령: vpn-otp-ctl status | diag | selftest | allow-admin <IP> | admin-link <관리자>"
say " 설치 기록: $LOG   백업: $BK_DIR"
[ "$ST_RC" = 0 ] || exit 2
exit 0
