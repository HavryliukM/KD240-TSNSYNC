#!/bin/bash
# Nastavi TSN siet a PTP po starte dosky. Spusti na oboch doskach, najprv na doske 1.
#   scripts/tsn_up.sh 1    doska 1 = sender, 111.222.0.10, VLAN 20 s PCP 4, PTP grandmaster
#   scripts/tsn_up.sh 2    doska 2 = receiver, 111.222.0.20, PTP slave
#
# Kroky:
#  1. nacita firmver kd240-motor-ctrl-qei, ak nie je nacitany (vznikne ep, eth1, eth2),
#  2. NetworkManager prestane spravovat TSN porty (inak na nich donekonecna skusa DHCP),
#  3. source /usr/bin/net_setup.sh -b1|-b2 (MAC adresy z EEPROM, ep.20, VLAN 20 na swp0 a swp1),
#  4. ak je kabel v porte eth2 (J25B), prida do VLAN 20 aj swp2: net_setup.sh pridava len
#     swp1 = eth1, takze cez eth2 by presli len netagovane ramce a ep.20 by nefungovalo,
#  5. spusti ptp4l na porte s kablom (start_ptp.sh od AMD ma port napevno eth1),
#  6. spusti phc2sys -a -rr: na doske 1 (grandmaster, cas z NTP) nastavuje PTP hodiny podla systemoveho
#     casu, na doske 2 nastavuje systemovy cas podla PTP hodin. Az potom ma zmysel jednosmerne
#     oneskorenie paketov (lat_ms v logu receivera), ktore porovnava CLOCK_REALTIME oboch dosiek.
# Poradie: vzdy najprv doska 1, potom doska 2 (slave pri starte skoci na cas mastra).
# Logy: ~/.local/log/ptplog (slave vypisuje "rms" v ns), ~/.local/log/phc2syslog (offset systemoveho casu).
set -e

case "$1" in
  1) NS=-b1; CONF=/usr/bin/ptp4l_master.conf; PTPOPT="-m"; PEER=111.222.0.20 ;;
  # slave skoci namiesto pomaleho dobiehania, ak sa cas mastra zmeni o viac nez 1 ms (napr. restart dosky 1)
  2) NS=-b2; CONF=/usr/bin/ptp4l_slave.conf; PTPOPT="-s -m --step_threshold=0.001"; PEER=111.222.0.10 ;;
  *) echo "Pouzitie: $0 1|2   (1 = sender a PTP master, 2 = receiver a PTP slave)"; exit 1 ;;
esac
sudo -v

if ! sudo xmutil listapps | grep -q "kd240-motor-ctrl-qei .*0->0"; then
  echo "== firmver"
  sudo xmutil unloadapp >/dev/null 2>&1 || true
  sudo xmutil loadapp kd240-motor-ctrl-qei
  sleep 3
fi

NMCONF=/etc/NetworkManager/conf.d/90-tsn-unmanaged.conf
if [ ! -f "$NMCONF" ]; then
  printf '[keyfile]\n# TSN porty konfiguruje net_setup.sh, NetworkManager na nich nema skusat DHCP\nunmanaged-devices=interface-name:ep;interface-name:eth1;interface-name:eth2\n' \
    | sudo tee "$NMCONF" >/dev/null
fi
for d in ep eth1 eth2; do sudo nmcli device set "$d" managed no 2>/dev/null || true; done

echo "== net_setup.sh $NS"
sudo bash -c "source /usr/bin/net_setup.sh $NS" | grep -E "inet |Board setup" || true

# mac_setup.sh v net_setup.sh preklopi porty, linka nabieha asi 4 s
PORT=""
for _ in $(seq 1 20); do
  for p in eth1 eth2; do
    if [ "$(cat /sys/class/net/$p/carrier 2>/dev/null)" = 1 ]; then PORT=$p; break 2; fi
  done
  sleep 0.5
done
if [ -z "$PORT" ]; then
  echo "CHYBA: ani eth1, ani eth2 nema linku. Je kabel medzi doskami v J25 a druha doska ma firmver?"
  exit 1
fi
echo "== TSN port: $PORT"
if [ "$PORT" = eth2 ]; then
  sudo switch_prog vlanm -a swp2 -v 20 >/dev/null
fi

echo "== ptp4l a phc2sys na $PORT"
OWNER="${SUDO_USER:-$USER}"
LOGDIR="$(getent passwd "$OWNER" | cut -d: -f6)/.local/log"
sudo -u "$OWNER" mkdir -p "$LOGDIR"
sudo pkill -x phc2sys 2>/dev/null || true
sudo pkill -x ptp4l 2>/dev/null || true
sleep 0.5
if [ "$1" = 2 ]; then
  # systemovy cas dosky 2 riadi phc2sys z PTP, NTP (systemd-timesyncd) by s nim bojoval
  sudo timedatectl set-ntp false
fi
sudo bash -c "nohup ptp4l -P -2 -H -i $PORT -f $CONF $PTPOPT > $LOGDIR/ptplog 2>&1 &"
sleep 2
pgrep -x ptp4l >/dev/null || { echo "CHYBA: ptp4l nebezi, pozri $LOGDIR/ptplog"; exit 1; }
# -f: ten isty config ako ptp4l (transportSpecific 1, gPTP), inak ptp4l ignoruje spravy phc2sys
# a phc2sys donekonecna vypisuje "Waiting for ptp4l..."
sudo bash -c "nohup phc2sys -a -rr -S 0.001 -m -f $CONF > $LOGDIR/phc2syslog 2>&1 &"
sleep 1
pgrep -x phc2sys >/dev/null || { echo "CHYBA: phc2sys nebezi, pozri $LOGDIR/phc2syslog"; exit 1; }
echo "ptp4l a phc2sys bezia, logy $LOGDIR/ptplog a $LOGDIR/phc2syslog"

if ping -c 3 -i 0.3 -W 1 "$PEER" >/dev/null 2>&1; then
  echo "== ping $PEER OK"
else
  echo "== ping $PEER zatial neodpoveda (druha doska este nema TSN nastavene?)"
fi
