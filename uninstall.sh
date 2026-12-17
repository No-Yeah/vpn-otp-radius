#!/bin/sh
# vpn-otp 지우기 (Ubuntu 26.04)
# 사용: sudo sh uninstall.sh            서비스·프로그램·FreeRADIUS/PAM 연결을 지우고 데이터는 남김
#       sudo sh uninstall.sh --purge    데이터(설정·DB·기록·OTP 시크릿)까지 지움
#       sudo sh uninstall.sh --purge --purge-users   VPN 리눅스 계정(vpnotp 그룹)까지 지움
# 설치한 패키지(freeradius 등)는 지우지 않습니다.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -Euo pipefail

PURGE=0 PURGE_USERS=0 YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --purge) PURGE=1 ;;
    --purge-users) PURGE_USERS=1 ;;
    -y|--yes) YES=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "오류: 모르는 옵션 $1 (조치: sh uninstall.sh --help)" >&2; exit 1 ;;
  esac
  shift
done
[ "$(id -u)" = 0 ] || { echo "오류: root 권한이 필요합니다 (조치: sudo sh uninstall.sh)" >&2; exit 1; }
if [ "$PURGE_USERS" = 1 ] && [ "$PURGE" = 0 ]; then
  echo "오류: --purge-users 는 --purge 와 같이 써야 합니다" >&2; exit 1
fi

BK_DIR=/var/backups/vpn-otp
FR_DIR=""
[ -r /etc/default/vpn-otp ] && FR_DIR="$(sed -n 's/^VPNOTP_FR_DIR=//p' /etc/default/vpn-otp)"
[ -n "$FR_DIR" ] || for d in /etc/freeradius/3.0 /etc/freeradius/3.2 /etc/freeradius; do [ -f "$d/radiusd.conf" ] && { FR_DIR="$d"; break; }; done
NUSERS="$(getent group vpnotp >/dev/null && awk -F: -v g="$(getent group vpnotp | cut -d: -f3)" '$4==g' /etc/passwd | wc -l || echo 0)"

echo "지울 것:"
echo "  - 서비스 vpn-otp-web, vpn-otp-helper, 백업·로그 압축 타이머와 프로그램(/opt/vpn-otp, vpn-otp-ctl)"
echo "  - FreeRADIUS 의 vpn-otp 가상 서버·기록 모듈·장비 블록, /etc/pam.d/radiusd (설치 전 상태로)"
echo "  - SSH 막기 설정, ufw 의 vpn-otp 규칙, AppArmor 허용 줄, logrotate 설정"
if [ "$PURGE" = 1 ]; then
  echo "  - 데이터: /etc/vpn-otp, /var/lib/vpn-otp (관리자·설정·기록 DB, OTP 시크릿), /var/log/vpn-otp-radius"
  [ "$PURGE_USERS" = 1 ] && echo "  - VPN 리눅스 계정 ${NUSERS}개 (vpnotp 그룹)와 그룹 vpnotp, vpnotp-nootp, vpnotp-hold, vpnotp-expired"
  echo "  ※ 되돌릴 수 없습니다. 기록 보관 의무가 있으면 먼저 /var/lib/vpn-otp/web/vpn-otp.db 를 따로 보관하세요."
else
  echo "  (데이터와 VPN 리눅스 계정 ${NUSERS}개는 남깁니다. 지우려면 --purge)"
fi
if [ "$YES" = 0 ]; then
  read -r -p "계속할까요? 'yes' 를 입력하세요: " a || true
  [ "$a" = "yes" ] || { echo "취소했습니다."; exit 0; }
fi

step() { printf '\n== %s\n' "$1"; }
warn() { printf '   주의: %s\n' "$1"; }

step "서비스 멈추기"
systemctl disable --now vpn-otp-backup.timer vpn-otp-logarchive.timer vpn-otp-web vpn-otp-helper >/dev/null 2>&1 || true
rm -f /etc/systemd/system/vpn-otp-web.service /etc/systemd/system/vpn-otp-helper.service
rm -f /etc/systemd/system/vpn-otp-backup.service /etc/systemd/system/vpn-otp-backup.timer \
      /etc/systemd/system/vpn-otp-logarchive.service /etc/systemd/system/vpn-otp-logarchive.timer
rm -rf /etc/systemd/system/vpn-otp-backup.timer.d /etc/systemd/system/vpn-otp-logarchive.timer.d
rm -f /etc/systemd/system/freeradius.service.d/vpn-otp.conf
rmdir /etc/systemd/system/freeradius.service.d 2>/dev/null || true
systemctl daemon-reload

step "FreeRADIUS·PAM 되돌리기"
if [ -n "$FR_DIR" ] && [ -d "$FR_DIR" ]; then
  rm -f "$FR_DIR/sites-enabled/vpn-otp" "$FR_DIR/sites-available/vpn-otp" "$FR_DIR/mods-enabled/vpn-otp-log" "$FR_DIR/mods-available/vpn-otp-log"
  ORIG="$BK_DIR/original.tar.gz"
  had() { [ -f "$ORIG" ] && tar -tzf "$ORIG" 2>/dev/null | grep -q "${FR_DIR#/}/$1\$"; }
  if had "sites-enabled/default" || [ ! -f "$ORIG" ]; then
    ln -sfn ../sites-available/default "$FR_DIR/sites-enabled/default"
  fi
  if [ -f "$ORIG" ] && ! had "mods-enabled/pam"; then rm -f "$FR_DIR/mods-enabled/pam"; fi
  if [ -f "$FR_DIR/clients.conf" ]; then
    sed -i '/^# >>> vpn-otp managed >>>$/,/^# <<< vpn-otp managed <<<$/d' "$FR_DIR/clients.conf"
  fi
  if freeradius -XC >/dev/null 2>&1; then
    systemctl restart freeradius >/dev/null 2>&1 || warn "FreeRADIUS 를 다시 시작하지 못했습니다 (journalctl -u freeradius)"
    echo "   FreeRADIUS 기본 설정으로 되돌림"
  else
    warn "FreeRADIUS 설정 검사가 실패해 멈춰 두었습니다. 원래 설정은 $ORIG 에 있습니다 (tar -tzf 로 확인)"
    systemctl stop freeradius >/dev/null 2>&1 || true
  fi
fi
if [ -f "$BK_DIR/original.tar.gz" ] && tar -tzf "$BK_DIR/original.tar.gz" 2>/dev/null | grep -q '^etc/pam.d/radiusd$'; then
  tar -xzf "$BK_DIR/original.tar.gz" -C / etc/pam.d/radiusd && echo "   /etc/pam.d/radiusd 원래대로"
else
  grep -q "vpn-otp" /etc/pam.d/radiusd 2>/dev/null && rm -f /etc/pam.d/radiusd && echo "   /etc/pam.d/radiusd 지움"
fi
gpasswd -d freerad shadow >/dev/null 2>&1 || true

step "SSH·방화벽·AppArmor·logrotate"
if [ -f /etc/ssh/sshd_config.d/60-vpn-otp.conf ]; then
  rm -f /etc/ssh/sshd_config.d/60-vpn-otp.conf
  sshd -t >/dev/null 2>&1 && { systemctl reload ssh >/dev/null 2>&1 || systemctl reload sshd >/dev/null 2>&1 || true; }
fi
if command -v ufw >/dev/null 2>&1; then
  for tag in vpn-otp-web vpn-otp-radius; do
    for n in $(ufw status numbered 2>/dev/null | sed -n "s/^\[ *\([0-9]*\)\].*$tag.*/\1/p" | sort -rn); do ufw --force delete "$n" >/dev/null 2>&1 || true; done
  done
fi
for f in /etc/apparmor.d/local/*; do
  [ -f "$f" ] && grep -q '# >>> vpn-otp >>>' "$f" && sed -i '/# >>> vpn-otp >>>/,/# <<< vpn-otp <<</d' "$f" && \
    { apparmor_parser -r "/etc/apparmor.d/$(basename "$f")" >/dev/null 2>&1 || true; }
done
rm -f /etc/logrotate.d/vpn-otp

step "프로그램 지우기"
rm -rf /opt/vpn-otp
rm -f /usr/local/sbin/vpn-otp-ctl /etc/default/vpn-otp

if [ "$PURGE" = 1 ]; then
  step "데이터 지우기"
  rm -rf /etc/vpn-otp /var/lib/vpn-otp /var/log/vpn-otp-radius
  if [ "$PURGE_USERS" = 1 ] && getent group vpnotp >/dev/null; then
    gid="$(getent group vpnotp | cut -d: -f3)"
    for u in $(awk -F: -v g="$gid" '$4==g{print $1}' /etc/passwd); do userdel "$u" >/dev/null 2>&1 || warn "$u 를 지우지 못했습니다"; done
    for g in vpnotp-expired vpnotp-hold vpnotp-nootp vpnotp; do groupdel "$g" >/dev/null 2>&1 || true; done
  fi
  id vpnotpweb >/dev/null 2>&1 && userdel vpnotpweb >/dev/null 2>&1 || true
  echo "   지웠습니다"
else
  echo ""
  echo "   데이터는 남겼습니다: /etc/vpn-otp, /var/lib/vpn-otp, /var/log/vpn-otp-radius (다시 install.sh 하면 그대로 씁니다)"
fi
echo ""
echo "끝났습니다. 백업은 $BK_DIR 에 남아 있습니다 (시스템·설정 백업 system/, 날짜별 로그 압축 logs/ 포함. 필요 없으면 직접 지우세요)."
