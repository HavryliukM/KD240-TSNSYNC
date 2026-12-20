#!/bin/bash
# Automaticke spustenie po zapnuti dosky (systemd). Spusti raz na kazdej doske:
#   scripts/install_autostart.sh 1     doska 1: TSN + PTP (master) a webovy dashboard
#   scripts/install_autostart.sh 2     doska 2: TSN + PTP (slave) a receiver pre dashboard
#   scripts/install_autostart.sh off   zrusi automaticke spustenie (sluzby zastavi a odinstaluje)
#
# Sluzby:
#   kd240-tsn.service        scripts/tsn_up.sh 1|2 (firmver, TSN siet, VLAN, ptp4l, phc2sys); pri chybe
#                            (napr. druha doska este nema linku) skusi znova o 15 s
#   kd240-dashboard.service  doska 1: scripts/run_dashboard.sh, pocka na Tailscale IP
#   kd240-receiver.service   doska 2: scripts/run_dashboard_receiver.sh
# Ziadna sluzba motor neroztoci: pohon zapina az tlacidlo v dashboarde, motor 2 sa riadi len s paketmi.
# Stav:  systemctl status kd240-tsn kd240-dashboard kd240-receiver    Logy: journalctl -u kd240-tsn -b
set -e
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWNER="${SUDO_USER:-$USER}"
[ "$OWNER" = root ] && { echo "Spusti ako bezny pouzivatel (napr. ubuntu), sudo si skript vypyta sam."; exit 1; }
HOMEDIR="$(getent passwd "$OWNER" | cut -d: -f6)"
UNITS=/etc/systemd/system

case "$1" in
  1|2) BOARD=$1 ;;
  off)
    sudo systemctl disable --now kd240-dashboard.service kd240-receiver.service kd240-tsn.service 2>/dev/null || true
    sudo rm -f $UNITS/kd240-dashboard.service $UNITS/kd240-receiver.service $UNITS/kd240-tsn.service
    sudo systemctl daemon-reload
    echo "Automaticke spustenie zrusene."
    exit 0 ;;
  *) echo "Pouzitie: $0 1|2|off"; exit 1 ;;
esac
sudo -v

sudo tee $UNITS/kd240-tsn.service >/dev/null <<UNIT
[Unit]
Description=KD240 TSN siet a PTP (doska $BOARD)
After=network.target
StartLimitIntervalSec=0

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=SUDO_USER=$OWNER
ExecStart=/bin/bash $HERE/scripts/tsn_up.sh $BOARD
Restart=on-failure
RestartSec=15
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
UNIT

if [ "$BOARD" = 1 ]; then
  sudo tee $UNITS/kd240-dashboard.service >/dev/null <<UNIT
[Unit]
Description=KD240 webovy dashboard (doska 1)
After=kd240-tsn.service tailscaled.service
Wants=kd240-tsn.service

[Service]
Environment=HOME=$HOMEDIR
WorkingDirectory=$HERE
# dashboard pocuva na Tailscale IP: po zapnuti na nu pocka najviac 90 s
ExecStartPre=/bin/sh -c 'for i in \$(seq 90); do tailscale ip -4 >/dev/null 2>&1 && exit 0; sleep 1; done; exit 0'
ExecStart=/bin/bash $HERE/scripts/run_dashboard.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  SVC="kd240-tsn kd240-dashboard"
else
  sudo tee $UNITS/kd240-receiver.service >/dev/null <<UNIT
[Unit]
Description=KD240 receiver pre dashboard (doska 2)
After=kd240-tsn.service
Wants=kd240-tsn.service

[Service]
Environment=HOME=$HOMEDIR
WorkingDirectory=$HERE
ExecStart=/bin/bash $HERE/scripts/run_dashboard_receiver.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  SVC="kd240-tsn kd240-receiver"
fi

sudo systemctl daemon-reload
for s in $SVC; do sudo systemctl enable "$s.service" >/dev/null; done
echo "Nainstalovane a zapnute pri starte: $SVC"
echo "Spustit hned (zastavi rucne spustene procesy): sudo systemctl restart $SVC"
