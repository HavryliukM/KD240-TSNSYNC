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
#  6. spusti phc2sys: na doske 1 (grandmaster) nastavuje PTP hodiny podla systemoveho casu, na doske 2
#     systemovy cas podla PTP hodin. Az potom ma zmysel jednosmerne oneskorenie paketov (lat_ms v logu
#     receivera), ktore porovnava CLOCK_REALTIME oboch dosiek.
#  7. vypne NTP na oboch doskach. Na doske 1 ide NTP cez pomalu siet za dalsim NAT, systemd-timesyncd
#     mal odchylku desiatky ms a systemovy cas doladoval az o stovky ppm; PTP hodiny to cez phc2sys
#     prenasali na dosku 2 (20. 12. 2026). Doska 1 sa pred vypnutim raz zosynchronizuje z NTP a vynuluje
#     frekvencnu korekciu jadra, ktoru po sebe nechal timesyncd. Casovou zakladnou je potom systemovy cas
#     dosky 1 s vlastnym kristalom. Ked TSN nemeras: sudo timedatectl set-ntp true
# ptp4l a phc2sys bezia s SCHED_FIFO 60, nad sender/receiver s --rt (SCHED_FIFO 50).
# Poradie: vzdy najprv doska 1, potom doska 2 (slave pri starte skoci na cas mastra).
# Logy: ~/.local/log/ptplog (slave vypisuje "rms" v ns), ~/.local/log/phc2syslog (offset systemoveho casu).
set -e

# Ovladac TSN obcas doda casovu znacku odoslaneho ramca neskoro: s AMD hodnotou 10 ms port spadol do
# FAULTY na 16 s. Limit 100 ms a zotavenie z chyby po 1 s (fault_reset_interval 0 = 2^0 s).
PTPCOMMON="-m --tx_timestamp_timeout=100 --fault_reset_interval=0"
case "$1" in
  1) NS=-b1; CONF=/usr/bin/ptp4l_master.conf; PTPOPT="$PTPCOMMON"; PEER=111.222.0.20
     PHCOPT="-a -rr" ;;            # systemovy cas je zdroj pre PTP hodiny grandmastra
  # slave skoci namiesto pomaleho dobiehania, ak sa cas mastra zmeni o viac nez 1 ms (napr. restart dosky 1)
  2) NS=-b2; CONF=/usr/bin/ptp4l_slave.conf; PTPOPT="-s $PTPCOMMON --step_threshold=0.001"; PEER=111.222.0.10
     PHCOPT="-a -r" ;;             # len prijima cas; pri vypadku PTP nezacne riadit PTP hodiny systemovym casom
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
# Vsetka prevadzka z dosky 1 do VLAN 20 s PCP 4 (ST): best effort (PCP 0) do koncoveho bodu prijimajucej dosky
# zahadzuje aj riadiace ST ramce, uz od 50 Mbit/s 8 %, pri 280 Mbit/s 37 az 47 % (20. 12. 2026, README "Zatazovy test").
# net_setup.sh -b1 mapuje len prioritu 0; tu aj ostatne.
if [ "$1" = 1 ]; then
  sudo ip link set ep.20 type vlan egress-qos-map 0:4 1:4 2:4 3:4 4:4 5:4 6:4 7:4
fi

echo "== ptp4l a phc2sys na $PORT"
OWNER="${SUDO_USER:-$USER}"
LOGDIR="$(getent passwd "$OWNER" | cut -d: -f6)/.local/log"
sudo -u "$OWNER" mkdir -p "$LOGDIR"
sudo pkill -x phc2sys 2>/dev/null || true
sudo pkill -x ptp4l 2>/dev/null || true
sleep 0.5
if [ "$1" = 1 ] && [ "$(timedatectl show -p NTPSynchronized --value)" != yes ]; then
  # NTP je vypnute z minuleho spustenia: doska 1 sa raz zosynchronizuje, aby casova zakladna bola blizko UTC
  echo "== NTP: jednorazova synchronizacia dosky 1 (najviac 60 s)"
  sudo timedatectl set-ntp true
  for _ in $(seq 1 60); do
    [ "$(timedatectl show -p NTPSynchronized --value)" = yes ] && break
    sleep 1
  done
  if [ "$(timedatectl show -p NTPSynchronized --value)" != yes ]; then
    echo "POZOR: NTP sa nezosynchronizovalo, casova zakladna nebude presne UTC (synchronizacii dosiek to nevadi)"
  fi
fi
sudo timedatectl set-ntp false
if [ "$1" = 1 ]; then
  # timesyncd po sebe necha v jadre frekvencnu korekciu odhadnutu cez pomalu siet (namerane -170 ppm),
  # ktoru by phc2sys preniesol do PTP hodin oboch dosiek. Nula zodpoveda samotnemu kristalu (desiatky ppm).
  # struct timex: modes na 0, freq na 16, status na 40, tick na 88 (64-bit)
  sudo python3 - <<'PYEOF'
import ctypes, os, struct
libc = ctypes.CDLL(None, use_errno=True)
buf = ctypes.create_string_buffer(208)
struct.pack_into("I", buf, 0, 0x0002 | 0x0010 | 0x4000)  # ADJ_FREQUENCY | ADJ_STATUS | ADJ_TICK
struct.pack_into("q", buf, 16, 0)
struct.pack_into("i", buf, 40, 0x0040)                     # STA_UNSYNC: vypne PLL jadra
struct.pack_into("q", buf, 88, 1000000 // os.sysconf("SC_CLK_TCK"))
if libc.adjtimex(buf) < 0:
    raise OSError(ctypes.get_errno(), "adjtimex")
PYEOF
fi
sudo bash -c "nohup chrt -f 60 ptp4l -P -2 -H -i $PORT -f $CONF $PTPOPT > $LOGDIR/ptplog 2>&1 &"
sleep 2
pgrep -x ptp4l >/dev/null || { echo "CHYBA: ptp4l nebezi, pozri $LOGDIR/ptplog"; exit 1; }
# -f: ten isty config ako ptp4l (transportSpecific 1, gPTP), inak ptp4l ignoruje spravy phc2sys
# a phc2sys donekonecna vypisuje "Waiting for ptp4l..."
sudo bash -c "nohup chrt -f 60 phc2sys $PHCOPT -S 0.001 -m -f $CONF > $LOGDIR/phc2syslog 2>&1 &"
sleep 1
pgrep -x phc2sys >/dev/null || { echo "CHYBA: phc2sys nebezi, pozri $LOGDIR/phc2syslog"; exit 1; }
echo "ptp4l a phc2sys bezia, logy $LOGDIR/ptplog a $LOGDIR/phc2syslog"

# Pockaj, kym phc2sys zamkne hodiny (stav s2). Na doske 2 bez internetu prvy krok posunie systemovy cas
# aj o desiatky sekund; program spusteny skor (receiver pri starte dosky) by vzorkoval mimo mriezky
# dosky 1 (21. 12. 2026: -77 s). Sluzby kd240-receiver a kd240-dashboard sa spustia az po tomto skripte.
SYNC_WAIT="${SYNC_WAIT:-120}"
echo "== cakam na synchronizaciu hodin (phc2sys s2, najviac $SYNC_WAIT s)"
for _ in $(seq 1 "$SYNC_WAIT"); do
  grep -q " s2 " "$LOGDIR/phc2syslog" 2>/dev/null && break
  sleep 1
done
if ! grep -q " s2 " "$LOGDIR/phc2syslog" 2>/dev/null; then
  echo "CHYBA: hodiny sa nezosynchronizovali (bezi druha doska a PTP na nej?), pozri $LOGDIR/phc2syslog"
  exit 1
fi
echo "== hodiny zosynchronizovane: $(grep " s2 " "$LOGDIR/phc2syslog" | tail -1)"

if ping -c 3 -i 0.3 -W 1 "$PEER" >/dev/null 2>&1; then
  echo "== ping $PEER OK"
else
  echo "== ping $PEER zatial neodpoveda (druha doska este nema TSN nastavene?)"
fi
