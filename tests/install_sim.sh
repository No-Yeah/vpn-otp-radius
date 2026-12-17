#!/bin/bash
# install.sh / uninstall.sh 를 이 컨테이너에서 실제로 돌려 본다.
# apt-get·freeradius·systemctl 등은 흉내(stub)로 바꾸고, systemctl restart 는 실제로 도우미·웹을 띄운다.
# RADIUS 1812 는 tests/harness.py 의 PAM 흉내 서버가 받는다 → 설치 마지막 자체 시험이 실제로 돈다.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PROJ="$(dirname "$HERE")"
SIM=/srv/instsim
rm -rf "$SIM"; mkdir -p "$SIM/stub"
GA=/usr/lib/x86_64-linux-gnu/security/pam_google_authenticator.so
cleanup_extra() { rm -f "$GA"; pkill -f "bin/vpn-otp-web" ; pkill -f "bin/vpn-otp-helper"; pkill -f "radsim.py"; }

cat >"$SIM/stub/apt-get" <<'EOF'
#!/bin/sh
echo "apt-get $*" >> /srv/instsim/stub.log
EOF
cat >"$SIM/stub/dpkg-query" <<'EOF'
#!/bin/sh
echo "3.2.8+dfsg-1ubuntu1"
EOF
cat >"$SIM/stub/freeradius" <<EOF
#!/bin/sh
echo "freeradius \$*" >> /srv/instsim/stub.log
if [ "${FR_FAIL:-0}" = 1 ]; then echo "/etc/freeradius/3.0/sites-enabled/vpn-otp[12]: Error: Failed to find 'filter_username'"; exit 1; fi
exit 0
EOF
cat >"$SIM/stub/journalctl" <<'EOF'
#!/bin/sh
tail -n 5 /srv/instsim/web.log /srv/instsim/helper.log 2>/dev/null
EOF
cat >"$SIM/stub/ss" <<'EOF'
#!/bin/bash
args="$*"
if [[ "$args" == *-lun* ]]; then printf 'UNCONN 0 0 0.0.0.0:1812 0.0.0.0:*\nUNCONN 0 0 0.0.0.0:1813 0.0.0.0:*\n'; exit 0; fi
port="$(printf '%s' "$args" | sed -n 's/.*sport = :\([0-9]*\).*/\1/p')"
[ -n "$port" ] && python3 -c "import socket,sys;s=socket.socket();s.settimeout(0.3);sys.exit(0 if s.connect_ex(('127.0.0.1',$port))==0 else 1)" && echo "LISTEN 0 5 0.0.0.0:$port 0.0.0.0:* users:((\"python3\",pid=1,fd=3))"
exit 0
EOF
for n in rsync ssh ssh-keygen ssh-keyscan; do
  printf '#!/bin/sh\nNETSTUB_ROOT= NETSTUB_REMOTE=/srv/instsim/remote NETSTUB_LOG=/srv/instsim/stub.log exec python3 %s/netstub.py %s "$@"\n' "$HERE" "$n" > "$SIM/stub/$n"
done
cat >"$SIM/stub/systemctl" <<SYSEOF
#!/bin/bash
# 백업·로그 압축 타이머(show/enable/disable)와 그 서비스 시작은 netstub.py 가 흉내 (일정 파일을 실제로 읽음)
case "\$*" in
  *vpn-otp-backup.*|*vpn-otp-logarchive.*)
    NETSTUB_ROOT= NETSTUB_STATE=/srv/instsim/systemd NETSTUB_APP=/opt/vpn-otp NETSTUB_LOG=/dev/null python3 $HERE/netstub.py systemctl "\$@" ;;
esac
SYSEOF
cat >>"$SIM/stub/systemctl" <<'EOF'
echo "systemctl $*" >> /srv/instsim/stub.log
cmd="$1"; shift
case "$cmd" in
  is-active) echo active ;;
  restart|start)
    for u in "$@"; do
      case "$u" in
        vpn-otp-helper) pkill -f "bin/vpn-otp-helper"; sleep 0.3
          setsid /usr/bin/python3 -I /opt/vpn-otp/bin/vpn-otp-helper >>/srv/instsim/helper.log 2>&1 < /dev/null & ;;
        vpn-otp-web) pkill -f "bin/vpn-otp-web"; sleep 0.3
          setsid runuser -u vpnotpweb -- /usr/bin/python3 -I /opt/vpn-otp/bin/vpn-otp-web >>/srv/instsim/web.log 2>&1 < /dev/null & ;;
      esac
    done ;;
  disable)
    for u in "$@"; do case "$u" in vpn-otp-web) pkill -f "bin/vpn-otp-web" ;; vpn-otp-helper) pkill -f "bin/vpn-otp-helper" ;; esac; done ;;
esac
exit 0
EOF
chmod 755 "$SIM/stub"/*
export PATH="$SIM/stub:$PATH"

# FreeRADIUS 설정 폴더 흉내 (패키지가 만드는 모양)
FR=/etc/freeradius/3.0
rm -rf /etc/freeradius; mkdir -p $FR/sites-available $FR/sites-enabled $FR/mods-available $FR/mods-enabled
printf 'log {\n\tauth_badpass = yes\n\tauth_goodpass = no\n}\n' > $FR/radiusd.conf
printf 'client localhost {\n\tipaddr = 127.0.0.1\n\tsecret = testing123\n}\n' > $FR/clients.conf
echo 'server default { }' > $FR/sites-available/default
echo 'pam { pam_auth = radiusd }' > $FR/mods-available/pam
ln -s ../sites-available/default $FR/sites-enabled/default
id freerad >/dev/null 2>&1 || useradd --system --no-create-home --user-group freerad
getent group shadow >/dev/null || groupadd shadow
chgrp -R freerad /etc/freeradius
mkdir -p "$(dirname $GA)"; : > "$GA"
rm -f /etc/pam.d/radiusd
rm -rf /opt/vpn-otp /etc/vpn-otp /var/lib/vpn-otp /var/log/vpn-otp-radius /var/backups/vpn-otp /etc/default/vpn-otp /usr/local/sbin/vpn-otp-ctl
for u in $(getent group vpnotp | cut -d: -f3 | xargs -r -I{} awk -F: -v g={} '$4==g{print $1}' /etc/passwd); do userdel "$u"; done

# RADIUS 1812 흉내 (설치본 경로를 그대로 읽음)
cat >"$SIM/radsim.py" <<EOF
import os, sys, time, threading
os.environ["T_ROOT"] = ""
sys.path.insert(0, "$HERE")
import harness
harness.ROOT = ""
srv = harness.TRad(("127.0.0.1", 1812), harness.RadHandler)
srv.serve_forever()
EOF
mkdir -p /var/log/freeradius
setsid python3 "$SIM/radsim.py" > "$SIM/radsim.log" 2>&1 < /dev/null &
sleep 0.5

if [ "${FR_FAIL:-0}" = 1 ]; then
  echo "===== FreeRADIUS 설정 검사 실패 → 되돌리기 시험 ====="
  cd "$PROJ"
  sh install.sh -y --force-os --https-port 18444 --admin-cidr 10.1.1.0/24 > "$SIM/installf.out" 2>&1; RCF=$?
  tail -n 12 "$SIM/installf.out"
  FAIL=0
  chk() { if eval "$2"; then echo "  통과 $1"; else echo "  실패 $1"; FAIL=1; fi; }
  chk "실패로 끝남" "[ $RCF != 0 ]"
  chk "원인(검사 오류 문장)·조치 표시" "grep -q 'FreeRADIUS 가 새 설정을 거부했습니다' $SIM/installf.out && grep -q 'filter_username' $SIM/installf.out && grep -q '조치' $SIM/installf.out"
  chk "FreeRADIUS 설정 되돌림 (default 켬, vpn-otp 없음)" "[ -L $FR/sites-enabled/default ] && [ ! -e $FR/sites-enabled/vpn-otp ] && ! grep -q 'vpn-otp managed' $FR/clients.conf"
  chk "PAM 파일도 되돌림 (원래 없었음)" "[ ! -e /etc/pam.d/radiusd ]"
  sh uninstall.sh -y --purge --purge-users > /dev/null 2>&1
  cleanup_extra
  exit $FAIL
fi
echo "===== install.sh (1회차: 새로 설치) ====="
cd "$PROJ"
SSH_CONNECTION="10.20.30.40 51000 10.0.0.5 22" sh install.sh -y --force-os --https-port 18444 --company-cidr 10.20.0.0/16 \
    --mail-domain example.com --vpn-device 192.0.2.77 > "$SIM/install1.out" 2>&1
RC1=$?
cat "$SIM/install1.out"
echo "종료 코드: $RC1"

echo "===== 설치 결과 확인 ====="
chk() { if eval "$2"; then echo "  통과 $1"; else echo "  실패 $1"; FAIL=1; fi; }
FAIL=0
chk "종료 코드 0 (자체 시험 성공)" "[ $RC1 = 0 ]"
chk "설치 코드 출력" "grep -q '설치 코드   [A-Z0-9]\{4\}-' $SIM/install1.out"
chk "설치 코드는 설치 기록에 없음" "! grep -q '설치 코드   [A-Z0-9]' /var/log/vpn-otp-install.log"
chk "VPN 장비 비밀키 출력 + 기록에 없음" "grep -q 'RADIUS 비밀키:' $SIM/install1.out && ! grep -q 'RADIUS 비밀키:' /var/log/vpn-otp-install.log"
chk "프로그램 /opt/vpn-otp (root 소유)" "[ -f /opt/vpn-otp/vpnotp/web.py ] && [ \"\$(stat -c %U /opt/vpn-otp/vpnotp/web.py)\" = root ]"
chk "vpn-otp-ctl 명령" "[ -x /usr/local/sbin/vpn-otp-ctl ]"
chk "/etc/vpn-otp vpnotpweb 700" "[ \"\$(stat -c '%U %a' /etc/vpn-otp)\" = 'vpnotpweb 700' ]"
chk "비밀값 파일 600" "[ \"\$(stat -c %a /etc/vpn-otp/radius_local_secret)\" = 600 ] && [ \"\$(stat -c %a /etc/vpn-otp/tls/key.pem)\" = 600 ]"
chk "OTP 폴더 freerad 700" "[ \"\$(stat -c '%U %a' /var/lib/vpn-otp/otp)\" = 'freerad 700' ]"
chk "DB 폴더 vpnotpweb 700" "[ \"\$(stat -c '%U %a' /var/lib/vpn-otp/web)\" = 'vpnotpweb 700' ]"
chk "기록 폴더 freerad:vpnotpweb 2750" "[ \"\$(stat -c '%U:%G %a' /var/log/vpn-otp-radius)\" = 'freerad:vpnotpweb 2750' ]"
chk "그룹 4개" "getent group vpnotp vpnotp-nootp vpnotp-hold vpnotp-expired | wc -l | grep -q 4"
chk "freerad → shadow 그룹" "id -nG freerad | grep -qw shadow"
chk "PAM 파일 설치 (expired 줄 포함)" "grep -q 'notingroup vpnotp-expired' /etc/pam.d/radiusd"
chk "가상 서버 vpn-otp 켜고 default 끔" "[ -L $FR/sites-enabled/vpn-otp ] && [ ! -e $FR/sites-enabled/default ]"
chk "pam·기록 모듈 켬" "[ -L $FR/mods-enabled/pam ] && [ -L $FR/mods-enabled/vpn-otp-log ]"
chk "auth_badpass = no 로 바꿈" "grep -q 'auth_badpass = no' $FR/radiusd.conf"
chk "clients.conf 관리 블록 + 기존 내용 보존" "grep -q 'client vpn_otp_web' $FR/clients.conf && grep -q 'client vpn_gw_vpn_gw_1' $FR/clients.conf && grep -q 'client localhost' $FR/clients.conf"
chk "백업 original.tar.gz" "[ -f /var/backups/vpn-otp/original.tar.gz ]"
chk "/etc/default/vpn-otp" "grep -q VPNOTP_HTTPS_PORT=18444 /etc/default/vpn-otp"
chk "HTTPS 로 응답 + 허용 IP 밖(127.0.0.1)은 접속 차단 화면" "curl -sk https://127.0.0.1:18444/setup | grep -q '접속 차단'"
chk "HTTP 로는 응답 안 함 (HTTPS 만)" "! curl -s --max-time 3 http://127.0.0.1:18444/setup | grep -q '관리'"
chk "설치 끝 문구에 프로그램 버전" "grep -q '설치 완료: vpn-otp 1.0.0' $SIM/install1.out"
chk "설치 때 넣은 허용 IP (SSH 접속 IP/32)" "vpn-otp-ctl status | grep -q '10.20.30.40/32'"
chk "vpn-otp-ctl status (root → vpnotpweb 로 바꿔 실행)" "vpn-otp-ctl status >/dev/null && [ \"\$(stat -c %U /var/lib/vpn-otp/web/vpn-otp.db)\" = vpnotpweb ]"
chk "vpn-otp-ctl selftest" "vpn-otp-ctl selftest"
chk "DB 의 -wal 파일도 vpnotpweb 소유" "[ ! -e /var/lib/vpn-otp/web/vpn-otp.db-wal ] || [ \"\$(stat -c %U /var/lib/vpn-otp/web/vpn-otp.db-wal)\" = vpnotpweb ]"
chk "자체 시험 임시 계정은 지워짐" "! getent passwd | grep -q vpnotp-selftest"

chk "백업: 서비스·타이머 파일 4개 설치" "[ -f /etc/systemd/system/vpn-otp-backup.service ] && [ -f /etc/systemd/system/vpn-otp-backup.timer ] && [ -f /etc/systemd/system/vpn-otp-logarchive.service ] && [ -f /etc/systemd/system/vpn-otp-logarchive.timer ]"
chk "백업: 타이머 켬 (enable --now)" "grep -q 'systemctl enable --now vpn-otp-logarchive.timer vpn-otp-backup.timer' $SIM/stub.log && [ -f $SIM/systemd/vpn-otp-logarchive.timer ]"
chk "백업: ctl apply 가 관리 웹 값으로 일정 drop-in·backup.json 씀" "grep -qF 'OnCalendar=*-*-* 01:30:00' /etc/systemd/system/vpn-otp-backup.timer.d/schedule.conf && grep -qF 'OnCalendar=*-*-* 00:00:00' /etc/systemd/system/vpn-otp-logarchive.timer.d/schedule.conf && [ \"\$(stat -c '%U %a' /etc/vpn-otp/backup.json)\" = 'root 600' ]"
chk "백업: ctl apply 출력에 systemd 일정" "grep -qF '백업 일정(systemd): 시스템·설정 백업 *-*-* 01:30:00 (enabled)' $SIM/install1.out"
chk "백업: 폴더 권한 (백업 root 700, 상태 755)" "[ \"\$(stat -c '%U %a' /var/backups/vpn-otp/system)\" = 'root 700' ] && [ \"\$(stat -c '%U %a' /var/backups/vpn-otp/logs)\" = 'root 700' ] && [ \"\$(stat -c '%U %a' /var/lib/vpn-otp/backup)\" = 'root 755' ]"
chk "백업: 예전 logrotate 설정 없음" "[ ! -e /etc/logrotate.d/vpn-otp ]"
chk "FreeRADIUS 기록: 날짜별 파일 (auth-%Y%m%d.log)" "grep -q 'vpn-otp-radius/auth-%Y%m%d.log' $FR/mods-available/vpn-otp-log && grep -q 'vpn-otp-radius/acct-%Y%m%d.log' $FR/mods-available/vpn-otp-log"
YD="$(date -d yesterday +%Y-%m-%d)"
chk "로그 압축: 타이머와 같은 명령으로 실제 실행 → 어제 압축 파일" "/usr/bin/python3 -I /opt/vpn-otp/bin/vpn-otp-helper job logarchive >/dev/null && ls /var/backups/vpn-otp/logs/${YD:0:4}/${YD:5:2}/vpn-otp-logs-*-$YD.tar.gz >/dev/null"
chk "시스템 백업: 실제 실행 → tar.gz 안에 설정·DB 사본, 로그 파일은 없음" "/usr/bin/python3 -I /opt/vpn-otp/bin/vpn-otp-helper job backup >/dev/null && f=\$(ls /var/backups/vpn-otp/system/vpn-otp-system-*.tar.gz | head -1) && tar -tzf \$f | grep -q '^etc/vpn-otp/backup.json\$' && tar -tzf \$f | grep -q '^var/lib/vpn-otp/web/vpn-otp.db\$' && ! tar -tzf \$f | grep -q '^var/log/vpn-otp-radius/.'"
chk "백업 실행 뒤에도 DB 폴더에 root 파일 없음" "[ -z \"\$(find /var/lib/vpn-otp/web -user root)\" ]"
chk "공휴일: 올해·내년 자동 계산돼 들어감" "python3 -c \"import sqlite3;c=sqlite3.connect('/var/lib/vpn-otp/web/vpn-otp.db');import sys;sys.exit(0 if c.execute('SELECT COUNT(*) FROM holiday_years').fetchone()[0]==2 else 1)\""
echo 'https_proxy=http://proxy.example.com:3128' >> /etc/default/vpn-otp
echo "===== install.sh (2회차: 다시 실행 = 업그레이드) ====="
sh install.sh -y --force-os --https-port 18444 > "$SIM/install2.out" 2>&1
RC2=$?
tail -n 25 "$SIM/install2.out"
chk "다시 실행해도 성공" "[ $RC2 = 0 ]"
chk "업그레이드: 설정 유지 안내" "grep -q '설정·계정·기록은 그대로' $SIM/install2.out"
chk "업그레이드: 허용 IP 그대로" "vpn-otp-ctl status | grep -q '10.20.30.40/32'"
chk "업그레이드: 관리자가 더한 /etc/default/vpn-otp 줄(https_proxy) 그대로" "grep -q '^https_proxy=http://proxy.example.com:3128' /etc/default/vpn-otp && [ \$(grep -c '^VPNOTP_HTTPS_PORT=' /etc/default/vpn-otp) = 1 ]"
chk "업그레이드: original 백업은 그대로, before 백업 추가" "[ \$(ls /var/backups/vpn-otp/before-*.tar.gz | wc -l) -ge 2 ]"

echo "===== 잘못된 값으로 실행 (원인·조치 출력) ====="
sh install.sh -y --force-os --https-port 18444 --admin-cidr 999.1.1.1/24 > "$SIM/install3.out" 2>&1
RC3=$?
cat "$SIM/install3.out" | tail -n 6
chk "잘못된 IP → 원인·조치와 함께 멈춤" "[ $RC3 != 0 ] && grep -q '원인' $SIM/install3.out && grep -q '조치' $SIM/install3.out"

echo "===== uninstall.sh --purge --purge-users ====="
sh uninstall.sh -y --purge --purge-users > "$SIM/uninstall.out" 2>&1
RCU=$?
cat "$SIM/uninstall.out"
chk "지우기 성공" "[ $RCU = 0 ]"
chk "프로그램·데이터 지움" "[ ! -e /opt/vpn-otp ] && [ ! -e /etc/vpn-otp ] && [ ! -e /var/lib/vpn-otp ] && [ ! -e /usr/local/sbin/vpn-otp-ctl ]"
chk "FreeRADIUS 원래대로 (default 켬, vpn-otp 없음, 관리 블록 없음)" "[ -L $FR/sites-enabled/default ] && [ ! -e $FR/sites-enabled/vpn-otp ] && ! grep -q 'vpn-otp managed' $FR/clients.conf && grep -q 'client localhost' $FR/clients.conf"
chk "PAM 파일 지움 (원래 없었음)" "[ ! -e /etc/pam.d/radiusd ]"
chk "백업 타이머·서비스 파일 지움, 백업 파일은 남김" "[ ! -e /etc/systemd/system/vpn-otp-backup.timer ] && [ ! -e /etc/systemd/system/vpn-otp-logarchive.timer.d ] && ls /var/backups/vpn-otp/system/*.tar.gz >/dev/null"
chk "그룹·관리 웹 계정 지움" "! getent group vpnotp >/dev/null && ! id vpnotpweb >/dev/null 2>&1"
chk "freerad 의 shadow 그룹 뺌" "! id -nG freerad | grep -qw shadow"
cleanup_extra
echo
[ $FAIL = 0 ] && echo "설치 시험: 모두 통과" || echo "설치 시험: 실패 있음"
exit $FAIL
