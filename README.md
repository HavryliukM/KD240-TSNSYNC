# KD240 TSN Sync

Synchronizácia dvoch motorov cez **TSN (Time-Sensitive Networking)** na doskách **AMD Kria KD240 Drives Starter Kit**.

Motor na doske 1 beží na zadanej rýchlosti. Motor na doske 2 sleduje polohu motora 1 pomocou vlastného polohového regulátora — pohyb je synchronizovaný (elektronický prevod).

```
DOSKA 1 (sender, TSN master)                      DOSKA 2 (receiver, TSN slave)
IP 111.222.0.10                                    IP 111.222.0.20
motor 1: riadený RÝCHLOSŤOU                        motor 2: riadený POLOHOU

enkodér 1 -> uhol -> UDP paket ===== TSN link =====> uhol -> regulátor polohy
                                                      enkodér 2 -> skutočný uhol -^
                                                           |
                                                      moment (prúd) -> motor 2
```

---

## Obsah

- [Ako to funguje](#ako-to-funguje)
- [Štruktúra repozitára](#štruktúra-repozitára)
- [Hardvér a zapojenie](#hardvér-a-zapojenie)
- [Softvérový zásobník](#softvérový-zásobník)
- [Príprava SD karty a dosky od nuly](#príprava-sd-karty-a-dosky-od-nuly)
- [Nahratie kódu na dosky](#nahratie-kódu-na-dosky)
- [Samostatné ovládanie motora (CLI bez dashboardu)](#samostatné-ovládanie-motora-cli-bez-dashboardu)
- [Webový dashboard (ovládanie a osciloskop)](#webový-dashboard-ovládanie-a-osciloskop)
- [Simulácia na PC (bez dosiek)](#simulácia-na-pc-bez-dosiek)
- [Nastavenie TSN siete medzi doskami](#nastavenie-tsn-siete-medzi-doskami)
- [Spustenie na doskách krok za krokom](#spustenie-na-doskách-krok-za-krokom)
- [Príkazy počas behu](#príkazy-počas-behu)
- [Konfigurácia (TOML)](#konfigurácia-toml)
- [Logy a vyhodnotenie](#logy-a-vyhodnotenie)
- [Ladenie regulátora](#ladenie-regulátora)
- [Záťažový test siete](#záťažový-test-siete)
- [Riešenie problémov](#riešenie-problémov)
- [Bezpečnosť](#bezpečnosť)
- [Známe limity](#známe-limity)

---

## Ako to funguje

### Princíp riadenia

1. **Doska 1** (sender) v perióde 200 Hz číta polohu svojho enkodéra, rozvinie ju na viacotáčkový uhol a pošle spolu s rýchlosťou v UDP pakete cez TSN link.
2. **Doska 2** (receiver) paket prijme, extrapoluje uhol o vek paketu pomocou prijatej rýchlosti a porovná ho so svojím enkodérom.
3. **Polohový regulátor** (PD s integrátorom) vypočíta moment (prúd v ampéroch) a zadá ho motoru 2 cez knižnicu AMD.
4. Pri prvom pakete sa zachytia počiatočné uhly oboch motorov — motor 2 sleduje len **relatívny pohyb**, nenastane skok.
5. **Poistky**: timeout 50 ms, príznak STOP, limit chyby polohy → motor 2 sa uvoľní.

### Prečo vlastný polohový regulátor

Knižnica AMD ponúka režimy Speed, Torque a Open Loop. **Polohový režim nie je k dispozícii.** Preto je regulátor polohy súčasťou tohto projektu.

### Protokol paketu

UDP datagram, port 5005, 40 bajtov, little-endian (verzia 3 od 20. 12. 2026; verzia 1 mala 28 bajtov bez `t_sample_ns` a `alpha_rpm_s`):

| Pole | Typ | Popis |
|------|-----|-------|
| `magic` | uint16 | `0x4B54` — ochrana pred cudzími paketmi |
| `version` | uint8 | `3` |
| `flags` | uint8 | bit 0 = VALID, bit 1 = STOP |
| `seq` | uint32 | poradové číslo paketu |
| `t_tx_ns` | uint64 | čas odoslania (CLOCK_REALTIME, ns) |
| `t_sample_ns` | uint64 | čas vzorky, z ktorej je `theta_deg` (CLOCK_REALTIME, ns); 0 = neznámy |
| `theta_deg` | float64 | rozvinutý uhol motora 1 [°] |
| `omega_rpm` | float32 | rýchlosť motora 1 [rpm] |
| `alpha_rpm_s` | float32 | zrýchlenie žiadanej rýchlosti sendera (rampa) [rpm/s] pre priamu väzbu receivera |

---

## Štruktúra repozitára

```
kd240-tsn-sync/
├── README.md                     ← tento súbor
├── PLAN.md                       ← detailný plánovací dokument
├── kd240sync/                    ← Python balík (jadro programu)
│   ├── __main__.py               ← vstupný bod: python3 -m kd240sync ...
│   ├── protocol.py               ← formát UDP paketu (pack/unpack)
│   ├── angle.py                  ← rozvinutie uhla (Unwrapper)
│   ├── controller.py             ← regulátory polohy (TorquePD, SpeedP)
│   ├── timing.py                 ← periodická slučka, jitter štatistika
│   ├── config.py                 ← načítanie TOML konfigurácie
│   ├── net.py                    ← UDP sockety
│   ├── sender.py                 ← hlavná slučka odosielateľa (doska 1)
│   ├── receiver.py               ← hlavná slučka prijímača (doska 2)
│   ├── demo.py                   ← simulácia sender+receiver na jednom PC
│   └── motor/                    ← backendy pre motor
│       ├── base.py               ← abstraktné rozhranie Motor
│       ├── sim.py                ← simulovaný motor (na testovanie)
│       ├── iio_readonly.py       ← čítanie enkodéra cez sysfs (bez riadenia)
│       └── foc_lib.py            ← adaptér na knižnicu AMD (py_foc_motor_ctrl)
├── config/                       ← konfiguračné TOML súbory
│   ├── sim.toml                  ← simulácia na PC
│   ├── board1.toml               ← doska 1, sender so skutočným motorom
│   ├── board2.toml               ← doska 2, receiver so skutočným motorom
│   ├── board1_handturn.toml      ← doska 1, len enkodér (ručné otáčanie)
│   └── board2_netonly.toml       ← doska 2, simulovaný motor (test siete)
├── scripts/                      ← pomocné skripty pre dosky
│   ├── setup_board.sh            ← jednorázové nastavenie dosky
│   ├── check_env.sh              ← diagnostika stavu dosky
│   ├── run_dashboard.sh          ← webový dashboard na doske 1 (ovládanie a osciloskop)
│   ├── run_dashboard_receiver.sh ← receiver dosky 2 s telemetriou pre dashboard
│   ├── run_motor_cli.sh          ← priame ovládanie motora bez dashboardu
│   ├── run_sender.sh             ← spustenie sendera s root a cestami
│   ├── run_receiver.sh           ← spustenie receivera s root a cestami
│   ├── run_position_test.sh      ← skoková odozva polohy na 1 motore, záznam 2 kHz
│   ├── upload_to_board.ps1       ← nahratie projektu z Windows cez PowerShell
│   └── upload_to_board.sh        ← nahratie projektu z Linux/WSL cez rsync/scp
├── web/                          ← webový dashboard: server, spájanie telemetrie (hub.py), UI
│   ├── server.py                 ← HTTP/REST server v čistom Pythone
│   └── static/                   ← frontend (HTML5, glassmorphism CSS, Canvas graf)
├── tools/                        ← diagnostické a pomocné nástroje
│   ├── motor_cli.py              ← samostatné ovládanie motora (CLI / interaktívne)
│   ├── check_encoder.py          ← test čítania enkodéra cez sysfs
│   ├── inspect_motor_lib.py      ← zistenie API motorovej knižnice AMD
│   ├── analyze_log.py            ← vyhodnotenie CSV logu receivera
│   ├── test_position_step.py     ← test polohového servopohonu (skoky, rampy), CSV 2 kHz
│   ├── plot_step_response.py     ← metriky a graf prechodovej charakteristiky (na PC)
│   └── udp_load.py               ← generátor pozadového UDP zaťaženia
├── tests/                        ← automatické testy (unittest)
│   ├── test_basic.py             ← testy protokolu, uhla, regulátora
│   ├── test_sim_loopback.py      ← end-to-end test cez simulované motory
│   └── test_foc_lib.py           ← testy adaptéra pre motorovú knižnicu AMD
└── reference/                    ← stiahnuté oficiálne AMD knižnice z GitHubu
    ├── foc-motor-ctrl/           ← C++ knižnica, Bokeh dashboard, Python bind
    └── tsn-utils/                ← TSN skripty (net_setup.sh, start_ptp.sh, qbv)
```

---

## Hardvér a zapojenie

### Čo potrebuješ

| # | Položka |
|---|---------|
| 2× | Kria KD240 Drives Starter Kit |
| 2× | Motor so snímačom polohy + motorový kit (3-fázový kábel, enkodér, 24 V zdroj pre motor) |
| 2× | 12 V adaptér pre dosku |
| 2× | microSD karta (min. 16 GB) |
| 1× | Ethernetový kábel medzi doskami (TSN link) |
| – | Sieť s DHCP a internetom pre správu (router/switch) |
| – | Notebook na SSH prístup |

### Konektory na doske

| Konektor | Funkcia |
|----------|---------|
| **J12** | 12 V napájanie dosky |
| **J29** | 24 V napájanie motora (DC link) |
| **J32** | 3-fázový motor |
| **J42** | Enkodér (QEI). Prepínač **J44** musí byť v polohe **SE** |
| **J24** | PS Ethernet — bežná sieť (SSH, internet, `apt`, Tailscale) |
| **J25B** | PL Ethernet — TSN link medzi doskami (horný port) |
| **J4** | USB micro-B — sériová konzola |

### Dve nezávislé siete (dôležité!)

Každá doska má **dve** oddelené siete:

1. **Správa** (J24): SSH, `apt`, `git clone`, Tailscale. Nemá s TSN nič spoločné.
2. **TSN link** (J25B): kábel medzi dvoma doskami. Po `net_setup.sh` vznikne VLAN rozhranie `ep.20` s adresami:
   - Doska 1: `111.222.0.10`
   - Doska 2: `111.222.0.20`

---

## Softvérový zásobník

Na každej doske beží:

1. **Ubuntu Server 24.04.2 LTS**, jadro `6.8.0-1015-xilinx` (aarch64)
2. **Firmvér** `kd240-motor-ctrl-qei` — FOC riadenie motora + TSN subsystém v FPGA
3. **IIO ovládače** — `xilinx_adc_hub`, `hls_qei_axi` (enkodér)
4. **Motorová knižnica AMD** — C++ s Python väzbou (pybind11), cesta: `/opt/xilinx/xlnx-app-kd240-foc-motor-ctrl/lib`
5. **Tento program** (`kd240sync`) — Python 3.12, len štandardná knižnica, žiadne `pip` balíky

Pre TSN: `ptp4l` (synchronizácia hodín), `switch_prog`, `qbv_sched`, `tsn_talker/listener`

---

## Príprava SD karty a dosky od nuly

### Krok 1: Zápis obrazu na SD kartu (na notebooku)

1. Stiahni **Ubuntu Server 24.04 pre Kria K24**: https://ubuntu.com/download/amd#kria-k24
2. Zapíš `.img.xz` na microSD pomocou [Raspberry Pi Imager](https://www.raspberrypi.com/software/) → Choose OS → Use custom → vyber `.img.xz`
3. Vlož kartu do dosky, zapoj J24 do siete, 12 V na J12
4. Prihlás sa: používateľ `ubuntu`, heslo zmeníš pri prvom prihlásení

### Krok 2: Nastavenie času (po každom štarte!)

> [!WARNING]
> **Doska si neuchová čas.** Zlý čas spôsobí, že `apt` nainštaluje staré balíky.

```bash
# Nastav aktuálny čas v UTC (na Slovensku −1 h v zime, −2 h v lete)
sudo date --set "2026-10-22 20:00:00"
```

### Krok 3: Inštalácia balíkov (jednorázovo)

Skript `setup_board.sh` urobí všetko automaticky:

```bash
# Najprv nastav čas (krok 2), potom:
scripts/setup_board.sh

# Voliteľne: zmena hostname a inštalácia Tailscale
scripts/setup_board.sh --hostname kria1 --tailscale

# Na druhej doske:
scripts/setup_board.sh --hostname kria2 --tailscale
```

Čo skript robí (ručne by si zadal):

```bash
sudo add-apt-repository --yes ppa:xilinx-apps
sudo add-apt-repository --yes ppa:ubuntu-xilinx/sdk
sudo add-apt-repository --yes ppa:xilinx-apps/xilinx-drivers
sudo add-apt-repository --yes ppa:lely/ppa
sudo apt update

sudo apt install xlnx-firmware-kd240-motor-ctrl-qei
sudo apt install xlnx-app-kd240-foc-motor-ctrl
sudo apt install libiio-utils
sudo apt install xlnx-app-kr260-tsn-examples lldpad ethtool
```

> [!WARNING]
> **Nerob `sudo apt upgrade`** — mohol by sa zmeniť kernel.

### Krok 4: Načítanie firmvéru (po každom štarte)

```bash
sudo xmutil unloadapp
sudo xmutil loadapp kd240-motor-ctrl-qei
# Úspech: "kd240-motor-ctrl-qei: Loaded with slot_handle 0"
```

### Krok 5: Overenie stavu dosky

```bash
scripts/check_env.sh
```

Očakávaný výsledok: firmvér `kd240-motor-ctrl-qei` v slote 0, zariadenia `xilinx_adc_hub` a `hls_qei_axi`, rozhrania `eth1`, `eth2`, `ep`.

### Krok 6: Tailscale (voliteľné, ale odporúčané)

Ak doska a notebook nie sú v tej istej sieti:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up          # otvor odkaz a prihlás sa
tailscale ip -4            # zapíš si adresu 100.x.x.x
```

### Ťahák po každom reštarte dosky

```bash
sudo date --set "RRRR-MM-DD HH:MM:SS"           # 1. čas
sudo xmutil unloadapp                             # 2. firmvér
sudo xmutil loadapp kd240-motor-ctrl-qei
scripts/check_env.sh                              # 3. kontrola
```

---

## Nahratie kódu na dosky

### Varianta A: Cez GitHub

Na každej doske:
```bash
sudo apt install -y git
git clone https://github.com/HavryliukM/KD240-TSNSYNC.git
cd KD240-TSNSYNC
```

Aktualizácia: `git pull`

### Varianta B: Automatické nahratie z Windows (PowerShell)

Z Windows PC v PowerShell v priečinku projektu spusti:
```powershell
.\scripts\upload_to_board.ps1 -BoardIp 192.168.1.50   # alebo Tailscale IP 100.x.y.z
```
Skript vytvorí adresár `/home/ubuntu/kd240-tsn-sync`, nakopíruje všetky potrebné súbory (bez dočasných a `.git`) a automaticky nastaví práva na spustenie (`chmod +x`).

### Varianta C: Z Linuxu / WSL / Git Bash

```bash
./scripts/upload_to_board.sh 192.168.1.50             # alebo Tailscale IP
```

### Varianta D: Manuálne cez SCP

```bash
scp -r kd240-tsn-sync ubuntu@<adresa-dosky>:~
```

> **Obe dosky majú identický kód.** Úlohu (sender/receiver) určuje konfigurácia a spúšťací príkaz.

Program nepotrebuje `pip` ani virtuálne prostredie — používa len štandardnú knižnicu Python 3.12.

---

## Samostatné ovládanie motora (bez dashboardu)

Ak chceš motor na doske otestovať, roztočiť alebo monitorovať **priamo z terminálu bez spúšťania Bokeh dashboardu**, použi pripravený nástroj `tools/motor_cli.py` (resp. skript `scripts/run_motor_cli.sh`).

Nástroj komunikuje priamo s C++ motorovou knižnicou AMD (`py_foc_motor_ctrl`), umožňuje meniť otáčky, moment, monitorovať polohu z enkodéra aj vymazávať chybové stavy.

### 1. Interaktívny režim (najjednoduchšie)

Na doske spusti:
```bash
./scripts/run_motor_cli.sh
```
Zobrazí sa interaktívny prompt `[motor_cli]`:
- `s 500` — roztočí motor na 500 RPM v režime rýchlosti
- `s -300` — roztočí motor opačným smerom na 300 RPM
- `t 0.1` — nastaví momentový režim s malým prúdom 0.1 A
- `m` — spustí živé monitorovanie (uhol, otáčky) — návrat cez `Ctrl+C`
- `c` — vymaže poruchy (`clearFaults`)
- `stop` — uvedie motor do voľnobehu (`kModeOff`)
- `q` — bezpečne zastaví motor a ukončí program

### 2. Priame príkazy z príkazového riadka

```bash
# A) Iba monitorovať polohu a rýchlosť (napr. otáčanie rukou pri vypnutom motore):
./scripts/run_motor_cli.sh --monitor

# B) Krátky test rýchlosti na 5 sekúnd (potom sa sám bezpečne zastaví):
./scripts/run_motor_cli.sh --speed 500 --duration 5

# C) Test momentového riadenia na 3 sekundy s bezpečným malým prúdom:
./scripts/run_motor_cli.sh --torque 0.1 --duration 3

# D) Okamžité núdzové vypnutie motora:
./scripts/run_motor_cli.sh --stop

# E) Vymazanie latched porúch:
./scripts/run_motor_cli.sh --clear-faults
```

> [!NOTE]
> **Test na PC (bez dosky):**  
> Nástroj funguje aj na tvojom počítači v simulovanom režime:
> ```bash
> python3 tools/motor_cli.py --backend sim
> ```

---

## Webový dashboard (ovládanie a osciloskop)

Dashboard ([`web/server.py`](web/server.py), [`web/static/`](web/static/)) ovláda pohon dosky 1 z prehliadača a ako osciloskop zobrazuje, ako presne motor dosky 2 sleduje motor dosky 1. Nemá vlastné riadiace slučky: spúšťa ten istý sender ako príkazový riadok a zobrazuje telemetriu, ktorú sender aj receiver posielajú po UDP. V prehliadači je teda presne to, čo beží pri meraniach. Nepotrebuje žiadne knižnice navyše, stačí štandardná knižnica Pythonu.

```
doska 1                                                 doska 2
┌───────────────────────────────┐    TSN (VLAN 20)     ┌──────────────────────────────┐
│ web.server (jadro 0)          │ ◄─── telemetria ──── │ kd240sync receiver (--rt)    │
│  ├─ sender (--rt, podproces)  │ ─── pakety 500 Hz ─► │  voltage_pd, motor 2         │
│  │   stdin: rpm/set/ping/quit │ ─ reset/enable/set ► │  scripts/run_dashboard_      │
│  └─ telemetria 127.0.0.1:5010 │                      │          receiver.sh         │
└──────────────┬────────────────┘                      └──────────────────────────────┘
               │ HTTP + Server-Sent Events (Tailscale)
            prehliadač
```

### Spustenie

```bash
# doska 2: receiver beží stále, bez paketov je v stave WAIT a motor 2 je uvoľnený
scripts/run_dashboard_receiver.sh

# doska 1: dashboard na Tailscale IP dosky, port 8080
scripts/run_dashboard.sh

# PC bez dosky: oba motory simulované, http://127.0.0.1:8080
python -m web.server --mode demo
```

Adresa je `http://<IP>:8080/?token=<token>`. Token je v súbore `~/.kd240sync_dashboard_token` (práva 600, vytvorí sa pri prvom spustení). Prehliadač ho po prvom otvorení vymení za cookie a token z adresy zmizne.

Pohon sa zapína v dashboarde tlačidlom **Zapnúť pohon**: vtedy sa spustí sender so žiadanou rýchlosťou 0. Motor dosky 2 začne sledovať motor dosky 1 hneď, ako prídu prvé pakety.

### Automatické spustenie po zapnutí dosiek

[`scripts/install_autostart.sh`](scripts/install_autostart.sh) `1|2` nainštaluje služby systemd (raz na každej doske, od 21. 12. 2026 nainštalované na oboch):

| Doska | Služba | Obsah |
|---|---|---|
| 1 a 2 | `kd240-tsn` | `scripts/tsn_up.sh 1|2` (firmvér, TSN, PTP); pri chybe, napr. druhá doska ešte nemá linku, nový pokus o 15 s |
| 1 | `kd240-dashboard` | `scripts/run_dashboard.sh`, najprv počká na Tailscale IP (najviac 90 s) |
| 2 | `kd240-receiver` | `scripts/run_dashboard_receiver.sh` |

**Skok hodín po zapnutí (oprava 21. 12. 2026):** doska 2 nemá internet, takže po zapnutí má zlý systémový čas a `phc2sys` ho po synchronizácii PTP skokom posunie (namerané −77 s). Receiver spustený pred tým skokom mal mriežku vzoriek PTP vypočítanú zo starého času a vzorky dosky 2 sa nespárovali so vzorkami dosky 1. Dashboard vtedy nevidel motor 2 a po zadaní 100 ot/min nastala hneď porucha „skok chyby +50° v jednom cykle“ a „chyba polohy +61°“. Opravy:
- `tsn_up.sh` po spustení `phc2sys` čaká (najviac 120 s, `SYNC_WAIT`), kým servo hlási stav `s2` (zamknuté), inak skončí chybou a systemd to skúsi znova.
- `PeriodicLoop` (`kd240sync/timing.py`) každých 64 cyklov porovná `CLOCK_REALTIME` s monotónnymi hodinami. Pri rozdiele nad pol periódy mriežku znova zarovná a zvýši počítadlo `realigns` (v stave sendera aj receivera).

Po oprave na motoroch: 0 → 100 ot/min s chybou najviac 2°, potom celá postupnosť 100 / 200 / −100 / 0 / 300 / 0 / 400 / −400 / 500 / 100 / 0 bez poruchy a bez straty paketu.

Overené dvoma reštartmi oboch dosiek naraz: asi 2 minúty po zapnutí bežia PTP (slave rms 25 až 34 ns), receiver aj dashboard a dashboard vidí dosku 2. Na doske 1 sa čaká najviac 60 s na jednorazovú synchronizáciu NTP. Žiadna služba motor neroztočí. `scripts/install_autostart.sh off` služby odinštaluje.

Na PC skript [`scripts/open_dashboard.ps1`](scripts/open_dashboard.ps1) počká, kým dashboard odpovedá, a otvorí ho v prehliadači. Adresu s tokenom drží v `%USERPROFILE%\.kd240sync_dashboard_url.txt` a token nevypisuje. Prepínač `-Shortcut` vytvorí ikonu na ploche, `-Restart` reštartuje služby na oboch doskách.

### Ovládanie

- **Žiadaná rýchlosť:** číslo alebo posuvník, odošle sa Enterom alebo tlačidlom Použiť. Rýchle hodnoty (−400 až 500, 0) sa použijú hneď. Zmena ide cez rozbeh senderu, limit je `sender.max_rpm`.
- **Rozbeh pri zmene:** Pomalý 100, Mäkký 250 (predvolený), Stredný 500, Rýchly 1000 ot/min/s. Rozbeh je S-krivka (`RampLimiter` s obmedzením jerku, jerk = 4 × zrýchlenie, plné zrýchlenie po 0,25 s): rýchlosť sa mení plynulo a zrýchlenie v pakete (`alpha_rpm_s`, dopredná väzba `kaff` dosky 2) nemá skoky. 0 → 400 ot/min pri 250 ot/min/s trvá 1,85 s, 400 → −400 asi 3,4 s. Príkaz senderu `ramp <rpm/s> [<jerk>]`, endpoint `POST /api/ramp {"rpm_s": …}`; platí hneď aj pri ďalšom zapnutí.
- **Na nule:** keď žiadaná dobehne na 0 a motor 1 je pod `idle_rpm` (5 ot/min), sender dá 0 V a vynuluje PI. Predtým PI dosky 1 držal −0,2 V a motor 1 sa chvel ±3 ot/min. Karta dosky 1 ukazuje „stojí, 0 V“.
- **Držanie polohy na doske 2:** keď stoja oba motory a chyba je do `hold_deg` (1°) nepretržite `hold_s` (0,15 s), regulátor zmrazí napätie aj integrátor a motor 2 ostane, kde stojí (režim „drží polohu“). Keď chyba prekročí 1,5° alebo sa motor 1 pohne, regulátor pokračuje zo zmrazeného stavu, bez skoku. Bez držania PD(I) pri rozlíšení 1° kmital okolo nuly ±1° (±0,13 V, ~22 Hz).
  - **Oprava 21. 12. 2026:** pôvodné držanie dávalo 0 V a nulovalo integrátor. Pri skutočnej chybe ~1,5° poloha preblikávala medzi 1° a 2°, držanie sa zaplo pri každom 1°, motor 2 v jamke coggingu poskočil (−27 ot/min) a integrátor začínal od nuly. Motor 2 ostával stáť 2 až 4° od cieľa a chyba rástla.
  - **Na motoroch** (zastavenie po 300, 500, −300 a 100 ot/min, |e| 6 a 9 s po zadaní 0): pred opravou 2,0 / 0,0 / 2,0 / 4,0°, po oprave 0,99 / 0,01 / 1,01 / 1,01°, teda v rozlíšení snímača. Motor 2 pri tom drží asi 0,13 V a už neposkakuje.
- **Zapnutie sledovania za behu:** prvých 0,3 s po prechode do RUN posúva receiver zarovnanie tak, aby chyba nepresiahla `catchup_deg` (15°), kým motor 2 nedobehne motor 1 (režim „dobieha motor 1“). Predtým zapnutie pri 400 ot/min skončilo poruchou „chyba polohy +62°“.
- **STOP** (aj kláves **Esc**): okamžite vypne sender a pošle doske 2 príkaz `disable`, takže oba motory sa uvoľnia. Sledovanie sa potom znova zapína tlačidlom na karte dosky 2.
- **Doska 2:** uvoľniť motor 2 alebo zapnúť sledovanie (`disable` / `enable`) a reset poruchy. Žiadny príkaz motor 2 sám neroztočí, riadi sa len podľa paketov zo sendera.
- **Opakované zapnutie:** receiver na doske 2 beží stále. Každý nový sender čísluje pakety od 0, preto receiver paket s nižším číslom berie ako začiatok nového prúdu, ak bol odoslaný neskôr než posledný prijatý (hodiny sendera) alebo ak pakety 0,5 s neprišli. Oneskorený paket starého prúdu ostáva odmietnutý. Do 20. 12. 2026 receiver po prvom STOP všetky ďalšie pakety zahodil ako „mimo poradia“ a motor 2 sa už nerozbehol. Počet spustení sendera je na karte Sieť.

### Doladenie regulátorov

Karta **Doladenie regulátorov** mení zosilnenia za behu, bez reštartu ([`kd240sync/tuning.py`](kd240sync/tuning.py)).

| Doska | Regulátor | Zosilnenia (kľúče ako v TOML) |
|---|---|---|
| 1 | PI rýchlosti, `[speed_pi]` | `kp_v_per_rpm`, `ki_v_per_rpm_s`, `kff_v_per_rpm`, `kfc_v` |
| 2 | PD polohy, `[receiver.voltage_pd]` | `kp_v_per_deg`, `kd_v_per_dps`, `ki_v_per_deg_s`, `kff_v_per_dps`, `kaff_v_per_dps2`, `kfc_v` |

- **Prenos:** doska 1 dostane príkaz `set <kľúč> <hodnota>` na štandardný vstup sendera, doska 2 rovnaký príkaz po UDP (ako `reset` / `enable`). `defaults` vráti hodnoty z konfigurácie.
- **Overenie:** každý kľúč má pevný rozsah (server aj doska ho overia). Kp, Kd a Ki dosky 2 musia navyše prejsť tou istou kontrolou robustnej stability ako pri štarte (`safety.clamp_gains` s modelom Ka_v). Nestabilnú kombináciu doska 2 odmietne a ponechá posledné platné hodnoty; správa navrhne bezpečné hodnoty.
- **Platnosť:** zmena dosky 1 sa pri vypnutom pohone uloží a použije pri ďalšom zapnutí (`--set speed_pi.…`). Zmena dosky 2 platí, kým beží receiver. Natrvalo treba hodnoty prepísať do `config/board1.toml` alebo `config/board2.toml`; karta ich ukáže ako hotový TOML.

### Posledné zmeny

Karta **Posledné zmeny** drží posledných 10 vyhodnotených zmien žiadanej rýchlosti: zmenu a čas, trvanie rampy, ustálenie motora 2, posun motora 2 voči motoru 1 v ms a najväčšiu odchýlku polohy. Červeno je odchýlka nad polovicu limitu a neustálená zmena. Klik na riadok zmenu ukáže v grafe aj v karte Odozva. **CSV** uloží všetky metriky oboch motorov (oneskorenie, nábeh, prekmit, ustálenie) pre prácu.

### Osciloskop

Štyri grafy so spoločnou časovou osou v milisekundách. Vzorky oboch dosiek sa spájajú podľa čísla vzorky `k` na mriežke času PTP, rovnako ako v `tools/sync_compare.py`. Prehliadač dostáva všetky vzorky (2 kHz, teda každých 0,5 ms) a drží posledných 30 s.

| Graf | Obsah |
|---|---|
| Otáčky | žiadaná (po rampe), motor 1, motor 2 [ot/min]; prepínač **Rozdiel** ukáže motor 2 − motor 1, teda či motor 2 rýchlosť dobieha alebo predbieha |
| Odchýlka polohy | θ₂ − θ₁ po zarovnaní [°], alebo prepočítaná na čas [ms] = odchýlka / rýchlosť motora 1 (nad 20 ot/min). Záporná = motor 2 zaostáva. Sivé pásmo ±0,5° je rozlíšenie snímača (knižnica AMD dáva celé stupne). |
| Časovanie | latencia siete (odoslanie na doske 1 → príjem na doske 2) [ms] alebo posun okamihov vzorky doska 2 − doska 1 [µs] |
| Napätie Vq | výstup regulátorov oboch dosiek [V]; čiarkované čiary ±limit (doska 2 1,5 V) ukazujú rezervu regulátora |

- **Čiary limitov:** v grafe napätia ±`voltage_limit_v`, v grafe odchýlky ±`max_error_deg` (60°, pri ňom doska 2 vypne motor), ak je v zobrazenom rozsahu. Napätie blízko limitu znamená, že motor 2 nemá rezervu na dobiehanie.
- **Histogram odchýlky** (karta Synchronizácia): rozdelenie odchýlky polohy za zobrazené okno po 0,5° od −4° do +4° (s krajnými stĺpcami pre väčšie hodnoty) a podiel vzoriek do ±1°. Je to rovnaký pohľad ako v práci pri porovnaní behov.
- **Časová základňa** 100 ms až 10 s. Do 2,5 s je os v ms. Živý obraz ide asi 0,2 s za skutočnosťou (server čaká na dávky z oboch dosiek) rovnomerným tempom, nezávisle od príchodu dávok.
- **Prekresľovať** (predvolené): ako osciloskop, os stojí (0 až šírka okna) a nová stopa sa kreslí zľava doprava cez staršiu, zvislá čiara je miesto zápisu. Pri krátkych oknách (100 až 500 ms) je obraz čitateľný, nič sa neposúva. **Posúvať:** graf plynulo ide doľava, 0 vpravo = teraz, čísla na osi stoja.
- **Vyhladenie** (predvolene 10 ms) je centrovaný kĺzavý priemer, takže nepridáva oneskorenie. Rýchlosť z knižnice AMD má pri 2 kHz šum ±15 ot/min, bez vyhladenia je z nej pás. Žiadaná a latencia sa nevyhladzujú.
- **Odozva na zmenu rýchlosti:** prehliadač sám nájde každú zmenu žiadanej rýchlosti a po ustálení (0,6 s bez zmeny) vyhodnotí pre oba motory:
  - oneskorenie za žiadanou: o koľko ms neskôr motor prešiel 50 % zmeny,
  - nábeh 10 až 90 %, prekmit a čas ustálenia do ±5 % zmeny (aspoň ±5 ot/min),
  - posun motora 2 voči motoru 1 podľa rýchlosti (prechod 50 %) aj podľa polohy (priemer odchýlky / rýchlosť počas zmeny),
  - najväčšiu odchýlku polohy počas zmeny v ° a v ms.

  Rýchlosti sú pri tom vyhladené 10 ms a prechod úrovne musí trvať aspoň 5 ms, aby ho nespustil šum. **Zobraziť v grafe** ukáže zmenu s vyznačenými prechodmi 50 % a pásmom ustálenia, **Zastaviť pri zmene** to urobí pri najbližšej zmene samo.
- **Zastaviť:** obraz sa zastaví (k dispozícii je celých 30 s). Klik položí kurzor A, druhý klik kurzor B a lišta ukáže Δt v ms. Koliesko myši je zoom, ťahanie posúva, dvojklik vráti celé okno.
- Karta **Synchronizácia** počíta z okna (živý obraz aspoň posledné 2 s): RMS a maximum odchýlky polohy zo surových vzoriek, priemerný posun motora 2 v ms, latenciu p50 / p99 / max (jedna hodnota na paket) a posun vzoriek RMS.
- **Export CSV** uloží zobrazené okno v plnom rozlíšení, čas v ms od nuly osi.
- Ak je v okne viac bodov než pixelov, graf kreslí minimum a maximum každého stĺpca pixelov, takže krátke špičky nezmiznú.
- Farby radov sú overené na rozlíšiteľnosť pri poruchách farbocitu. Stavové farby (zelená, oranžová, červená) sú vyhradené pre stav a vždy majú ikonu a text. Svetlá téma sa zapína tlačidlom vedľa STOP.

### Telemetria

Modul [`kd240sync/telemetry.py`](kd240sync/telemetry.py) zapína kľúč `telemetry_addr = "ip:port"` v sekcii `[sender]` alebo `[receiver]`. Dashboard ho nastaví sám cez `--set`.

- **Vzorky:** každá vzorka (2 kHz) sa zapíše do dávky a 20 vzoriek ide jedným datagramom. Server ich do prehliadača posiela binárne (stĺpce float32 v base64), aby na doske 1 nezaťažoval jadro 0 formátovaním tisícov čísel. Latencia sa posiela len pri čerstvých paketoch, inak je prázdna.
  - Sender posiela `k, θ, otáčky, u, žiadaná, posun`.
  - Receiver posiela `k, θ, otáčky, u, posun, d_off, latencia, stav`.
- **Stav:** 4× za sekundu ide stav ako JSON.
- **Bez vplyvu na riadenie:** odoslanie je neblokujúce a chyby siete sa len započítajú.
- **Príkazy pre receiver:** receiver pri odoslaní stavu prečíta až 8 príkazov (`reset`, `enable`, `disable`, `set <kľúč> <hodnota>`, `defaults`), ale len z adresy, kam posiela telemetriu.

Synchronizačná chyba vzorky `k` je `e = θ₂ − d_off − g·θ₁`, kde `g = direction · ratio` a `d_off = off_local − g·off_remote` je posun zo zarovnania pri prechode do RUN.

### Bezpečnosť a obmedzenia

- **Prihlásenie:** všetky požiadavky okrem prihlasovacej stránky vyžadujú cookie s tokenom (HttpOnly, SameSite=Strict, porovnanie v konštantnom čase).
- **Ochrana POST:** POST musí mať `Content-Type: application/json` a `Origin` zhodný s `Host`. Hodnoty sa overujú (rpm musí byť konečné číslo, orezáva sa na `max_rpm`; zosilnenia len zo zoznamu a v pevnom rozsahu).
- **Doladenie a bezpečnosť:** kto má prístup k dashboardu, môže meniť zosilnenia. Rozsahy a kontrola stability zabránia zjavne nestabilným hodnotám, ale nie zlému naladeniu v rámci rozsahu: pri ladení treba mať vypínač 24 V po ruke. Príkazy pre dosku 2 prijíma receiver len z IP adresy dosky 1 a bez overenia obsahu správy kryptograficky; spolieha sa na to, že linka TSN je priame prepojenie dosiek.
- **Hlavičky:** stránka má prísnu Content-Security-Policy bez inline skriptov. Text zo servera ide do stránky len cez `textContent`.
- **Bez TLS:** prevádzka nie je šifrovaná. Dashboard počúva len na Tailscale adrese dosky (šifrovaný tunel), alebo s `HOST=127.0.0.1` cez SSH tunel. Na verejnú sieť nepatrí.
- **Root:** server na doske beží ako root (knižnica motora, SCHED_FIFO pre sender). Sám beží na jadre 0, sender cez `taskset` na jadrách 1 až 3.
- **Watchdog:** sender spustený dashboardom má watchdog 1,5 s. Ak dashboard spadne alebo prestane posielať `ping`, sender zastaví motor. Pri vypnutí dashboardu (Ctrl+C, SIGTERM) sa pohon vypne.
- **Watchdog obsluhy (od 21. 12. 2026):** stránka sa servera pýta každé 2 s (`GET /api/ping`). Keď 15 s (`--operator-timeout`, 0 = vypnuté) nepríde žiadna overená požiadavka, server vypne pohon dosky 1 aj sledovanie dosky 2 a zapíše udalosť „Žiadne spojenie s ovládaním“. Dôvod: počas testu PC stratilo sieť (WinError 10051) a pohon by inak ostal bežať bez obsluhy. Predpoklad: zavretá karta alebo spadnuté PC je výpadok obsluhy; ak treba nechať motory bežať bez otvorenej stránky, treba timeout vypnúť.
- **SSH počas merania:** prihlásenie cez SSH počas merania oneskorí vzorky asi na 1 s (pozri [Synchronizované vzorkovanie](#synchronizované-vzorkovanie-oboch-pohonov)). Dashboard sám vzorkovanie nenarúša, beží mimo jadier RT slučky.
- **Demo na Windows:** Windows nie je RT systém. Slučky vynechávajú cykly a posun vzoriek v deme je stovky µs až ms, preto má demo vyšší limit `overrun_factor`. Zmysluplné časovanie je len na doskách.

Predchádzajúci dashboard (režimy sender, receiver a single s vlastnými slučkami) je v histórii gitu, commit 0194bb5 a starší.

---

## Simulácia na PC (bez dosiek)

Na overenie funkčnosti stačí Python 3.11+ (testované na 3.12):

```bash
# Demo: sender + receiver s dvoma simulovanými motormi cez localhost
python3 -m kd240sync demo --seconds 12

# Automatické testy (14 testov)
python3 -m unittest discover -s tests -t . -v
```

Demo spustí rýchlostnú sekvenciu 300 rpm → −200 rpm → 0 rpm a vypisuje stav raz za sekundu.

---

## Nastavenie TSN siete medzi doskami

> [!IMPORTANT]
> Vyžaduje dve dosky s načítaným firmvérom a ethernetový kábel medzi portami J25B.

### Po každom štarte: `scripts/tsn_up.sh`

Skript urobí kroky 1 až 3 nižšie naraz: načíta firmvér, vypne DHCP NetworkManagera na TSN portoch, spustí `net_setup.sh`, doplní VLAN 20 na port s káblom, vypne NTP a spustí `ptp4l` a `phc2sys` s prioritou SCHED_FIFO 60. Najprv doska 1, potom doska 2:

```bash
scripts/tsn_up.sh 1      # doska 1 (sender, PTP grandmaster, časová základňa)
scripts/tsn_up.sh 2      # doska 2 (receiver, PTP slave, systémový čas z PTP)
```

`phc2sys` na doske 1 nastavuje PTP hodiny podľa systémového času, na doske 2 systémový čas podľa PTP hodín. Obe dosky tak majú rovnaký `CLOCK_REALTIME`, z ktorého receiver počíta jednosmerné oneskorenie (`lat_ms`). Časovou základňou je systémový čas dosky 1: skript ho pred meraním raz zosynchronizuje z NTP (najviac 60 s), potom NTP vypne a vynuluje frekvenčnú korekciu jadra, ktorú po sebe nechal `systemd-timesyncd` (namerané −170 ppm; všetky servá PTP potom bežali na +158 ppm). Ďalej čas dosky 1 beží podľa vlastného kryštálu. Keď TSN nemeriaš, NTP zapneš `sudo timedatectl set-ntp true`.

Prečo nestačí samotný postup od AMD (overené 20. 12. 2026):

- Port J25B je v Linuxe `eth2` (port prepínača `swp2`). `net_setup.sh` pridá do VLAN 20 len `swp0` (ep) a `swp1` (`eth1`), preto cez J25B prejdú len netagované rámce a ping na `ep.20` nefunguje. Skript pridá `swp2` do VLAN 20.
- `start_ptp.sh` spúšťa `ptp4l` napevno na `eth1`. Skript ho spustí na porte s linkou. `eth1` aj `eth2` majú hardvérové časové značky na spoločných hodinách `/dev/ptp1`.
- NetworkManager po načítaní firmvéru skúša DHCP na `ep`, `eth1`, `eth2`. Skript ich zapíše ako nespravované (`/etc/NetworkManager/conf.d/90-tsn-unmanaged.conf`).
- NTP na doske 1 ide cez pomalú sieť: `systemd-timesyncd` mal odchýlku desiatky ms a systémový čas doťahoval o stovky ppm. `phc2sys` to prenášal do PTP hodín a cez PTP na dosku 2, latencia v logu receivera potom kolísala o stovky µs. Preto je NTP počas TSN vypnuté.
- Ovládač TSN občas dodá časovú značku odoslaného rámca neskoro. S limitom 10 ms z AMD konfigurácie port PTP spadol na 16 s do FAULTY. Skript dáva `ptp4l` limit 100 ms a zotavenie po 1 s. Príčinou bol hlavne náš RT proces na jadre 0, kde sú všetky prerušenia TSN: 3 s záťaže jadra 0 pri SCHED_FIFO 50 vyvolali 2 výpadky, jadrá 1 až 3 žiadny. Preto `--rt` presúva sender, receiver aj nástroje na jadrá 1 až 3 (`kd240sync/timing.py`).

Namerané po nastavení: ping cez `ep.20` RTT asi 0,4 ms, PTP slave po ustálení `rms` 5 až 7 ns (max asi 11 ns), oneskorenie linky 303 ns.

### 1. Nastavenie VLAN a IP adries

Doska 1:
```bash
source /usr/bin/net_setup.sh -b1
```

Doska 2:
```bash
source /usr/bin/net_setup.sh -b2
```

> [!WARNING]
> Používaj `source`, nie `bash` — skript končí `return`, nie `exit`.

### 2. Test spojenia

```bash
# Z dosky 1:
ping -c 3 111.222.0.20
```

### 3. Synchronizácia hodín (PTP)

Najprv master (doska 1), potom slave (doska 2):

Doska 1:
```bash
source /usr/bin/start_ptp.sh -m
```

Doska 2:
```bash
source /usr/bin/start_ptp.sh -s
```

Každý skript trvá ~30 s. Úspech: master vypíše "grand master", slave "rms" v logu `~/.local/log/ptplog`.

### 4. Overenie priority paketu

```bash
# Na doske 2:
sudo tcpdump -i ep.20 -e -n udp
```

Vo výpise by mala byť VLAN 20 a priorita `p 4`.

### Kontrolný zoznam TSN

- [ ] Obe dosky majú firmvér, rozhrania `ep`, `eth1`, `eth2`
- [ ] `tsn_up.sh` prebehol na oboch doskách, `ping 111.222.0.20` funguje
- [ ] Slave vypisuje v `~/.local/log/ptplog` `rms` v jednotkách ns
- [ ] `tcpdump` ukazuje VLAN 20 a prioritu 4
- [ ] Po `net_setup.sh` stále funguje enkodér a dashboard
- [ ] Test prenosu s ručným otáčaním beží bez strát

---

## Spustenie na doskách krok za krokom

### Fáza 1: Test prenosu bez riadenia motora

Otáčaj motor na doske 1 rukou — receiver má simulovaný motor, nič sa nehýbe.

Doska 2 (spusti prvú!):
```bash
scripts/run_receiver.sh config/board2_netonly.toml
```

Doska 1:
```bash
scripts/run_sender.sh config/board1_handturn.toml
```

→ Otáčaj hriadeľom rukou a sleduj výpisy receivera. Ukonči `Ctrl+C`.

### Fáza 2: Motor na doske 1, sieť na doske 2

Doska 2 (stále simulovaný motor, spusti prvú):
```bash
scripts/run_receiver.sh config/board2_netonly.toml --rt
```

Doska 1:
```bash
scripts/run_sender.sh config/board1.toml --rt
# V termináli zadaj: rpm 100, rpm 200, rpm -100, stop, quit
```

> 20. 12. 2026, profil 100 → 200 → −100 → 0 ot/min (61 s, vlastný PI na doske 1): 12 186 paketov, 0 stratených,
> jednosmerné oneskorenie medián 0,23 ms, p99 0,41 ms, max 1,1 ms. Rýchlosť z polohy 100,6 / 200,4 / −100,6 ot/min.
> Simulovaný motor na doske 2 sledoval s chybou RMS 0,61°, max 3,2°.

### Fáza 3: Úplný test s oboma motormi

> [!WARNING]
> **Pred štartom skontroluj bezpečnostné podmienky** (pozri sekciu [Bezpečnosť](#bezpečnosť))

Pred štartom:

1. Oba motory upevnené a nezaťažené, ruky mimo rotorov
2. Po ruke máš vypnutie 24 V pri oboch doskách
3. `board2.toml`: `mode = "voltage_pd"`, `voltage_limit_v = 1.5` (asi 620 ot/min, do 21. 12. 2026 1.0 V = asi 400), `max_error_deg = 60`, `timeout_ms = 50`,
   tabuľka coggingu motora dosky 2
4. `board1.toml`: `max_rpm = 500`; receiver s limitom 1,5 V zvládne aj 500 ot/min (s 1,0 V padal na chybe polohy pri 480)
5. TSN sieť a PTP bežia (`scripts/tsn_up.sh` na oboch doskách, `ping 111.222.0.20` OK)

Postup:

```bash
# 1. Doska 2 (receiver) — spusti ako prvý
scripts/run_receiver.sh config/board2.toml --rt
# Stav: WAIT

# 2. Doska 1 (sender)
scripts/run_sender.sh config/board1.toml --rt
# Receiver prejde do RUN (zarovnané), motor 2 stojí

# 3. Na doske 1 zadaj rýchlosť:
rpm 100
# Motor 2 sa má rozbehnúť v rovnakom smere

# 4. Ďalej napr.: rpm 200, rpm -100

# 5. Ukončenie:
stop                   # rýchlosť na 0
quit                   # ukončí sender (pošle STOP receiveru)
# Na doske 2: Ctrl+C
```

> Ak sa motor 2 točí opačne → `stop`, ukonči oba programy, v `board2.toml` zmeň `direction = -1`.

> 20. 12. 2026, oba skutočné motory, profil 100 → 200 → −100 → 0 ot/min (61 s), dva behy:
>
> | | beh 1 | beh 2 |
> |---|---|---|
> | pakety / stratené | 12 185 / 0 | 12 184 / 0 |
> | chyba polohy motora 2, celý beh: RMS / p95 / max | 0,86° / 2,0° / 4,1° | 0,87° / 1,7° / 4,9° |
> | ustálené 100 ot/min: RMS / max | 0,64° / 3,2° | 0,69° / 2,8° |
> | ustálené 200 ot/min: RMS / max | 0,94° / 3,0° | 0,98° / 3,2° |
> | ustálené −100 ot/min: RMS / max | 0,62° / 2,1° | 0,66° / 1,9° |
> | rozbehy a zmeny rýchlosti: RMS / max | 1,97° / 4,0° | 2,12° / 4,9° |
> | jednosmerné oneskorenie: medián / max | 0,14 ms / 1,1 ms | 0,23 ms / 0,64 ms |
>
> Priemerné otáčky oboch motorov sa v ustálených úsekoch zhodujú na 0,1 ot/min, stredná chyba je pod 0,02°, takže
> motor 2 voči motoru 1 neuteká. Žiadny FAULT. V behu 1 spadol PTP na doske 2 pri skončení receivera (zápis CSV na
> jadre 0, pozri `timing.try_realtime`); v behu 2 už RT procesy bežia mimo jadra 0 a PTP nespadol ani raz.

### Synchronizované vzorkovanie oboch pohonov

Obe dosky čítajú polohu a rýchlosť svojho motora každých 0,5 ms (2 kHz) v tých istých okamihoch. Vzorka číslo k padne
na čas k · 0,5 ms hodín CLOCK_REALTIME, ktoré sú cez PTP (`ptp4l` + `phc2sys`) na oboch doskách rovnaké, takže vzorky
s rovnakým k sú z toho istého okamihu a dajú sa priamo porovnať. Riadenie a paket idú každú 10. vzorku (200 Hz),
receiver riadi o `control_phase_ms = 1.0` neskôr než sender posiela, aby mal čerstvý paket. Paket nesie čas vzorky
polohy (`t_sample_ns`) a receiver z neho predpovie polohu motora 1 presne na okamih svojej vzorky (`sample_age`).

Nastavenie je už v `config/board1.toml` a `config/board2.toml` (`sample_hz = 2000`, `sync_clock = true`), záznam
vzoriek zapneš cestou `sample_log_path` v `[sender]` a `[receiver]`. Vyhodnotenie na PC zo záznamov oboch dosiek:

```bash
python tools/sync_compare.py tx_samples.csv rx_samples.csv --plot
```

Nástroj spáruje vzorky podľa k a vypíše rozdiel času vzoriek oboch dosiek, oneskorenie vzoriek za mriežkou, chybu
synchronizmu (poloha motora 2 − poloha motora 1 v tom istom okamihu, po zarovnaní pri štarte) po úsekoch profilu
a rozdiel rýchlostí. Graf uloží do `<rx>_sync.png`.

> 20. 12. 2026, oba skutočné motory, profil 100 → 200 → −100 → 0 ot/min (61 s, ~121 700 párov vzoriek; počas sync1
> a sync2 som sa prihlásil cez SSH, v sync3 nie):
>
> | | sync1: vek od prijatia paketu | sync2: vek od vzorky (`sample_age`) | sync3: + zrýchlenie (`kaff`) |
> |---|---|---|---|
> | rozdiel času vzoriek dosiek: priemer / p95 / max | −6,7 / 22,7 / 561 µs | −5,4 / 20,6 / 494 µs | −5,0 / 18,9 / 497 µs |
> | vynechané vzorky doska 1 / doska 2 | 57 / 38 | 42 / 35 | 31 / 33 |
> | synchronizmus, celý beh: priemer / RMS / max | −0,23° / 1,00° / 5° | +0,02° / 0,86° / 4° | +0,01° / 0,77° / 4° |
> | ustálené 100 ot/min: priemer / RMS | −0,45° / 0,81° | +0,02° / 0,66° | 0,00° / 0,66° |
> | ustálené 200 ot/min: priemer / RMS | −0,85° / 1,30° | 0,00° / 1,03° | 0,00° / 0,99° |
> | ustálené −100 ot/min: priemer / RMS | +0,36° / 0,75° | −0,01° / 0,67° | −0,02° / 0,65° |
> | rozbehy a zmeny rýchlosti: RMS / max | 1,86° / 4° | 1,96° / 4° | **1,23°** / 4° |
> | pakety / stratené | 12 175 / 0 | 12 173 / 0 | 12 176 / 0 |
>
> - V sync1 motor 2 sústavne zaostával o ~0,7 ms (pri 200 ot/min je to 0,85°), hoci regulátor držal priemernú
>   chybu voči svojej referencii na nule (±0,01°). Referencia sa predpovedala len o vek od prijatia paketu
>   (0,3–0,5 ms), chýbal čas sendera od čítania polohy po odoslanie a cesta sieťou. Log receivera to neukáže,
>   odhalilo to až porovnanie vzoriek z toho istého okamihu.
> - V sync2 motor 2 počas rampy 500 ot/min/s (3 000 °/s²) zaostával o 2–3° a po nej prekmitol o +0,7 až +1,4°:
>   chýbalo napätie na zrýchlenie. Sender preto posiela zrýchlenie svojej rampy (`alpha_rpm_s`) a receiver pridá
>   `kaff · a`, kde `kaff = tau · kff = 0,06 s · 0,00037 = 2,2·10⁻⁵ V na °/s²` z modelu motora (bez ladenia).
>   V sync3 je priemerná chyba počas rampy 100 → 200 ot/min −0,5 až +1,4° (predtým až −3,1°). Zostávajú prechody
>   ovplyvnené trením: prechod cez nulovú rýchlosť pri reverze (asi −2,9° na 150 ms) a zastavenie (+3° na chvíľu,
>   potom +1°, čo je na hranici rozlíšenia).
> - **Experiment D, frekvencia riadenia** (oba motory, rovnaký profil, vzorkovanie 2 kHz, `kaff` zapnuté):
>
>   | riadenie a pakety | celý beh: RMS / max | ustálené 100 / 200 / −100 ot/min: RMS | zmeny rýchlosti: RMS |
>   |---|---|---|---|
>   | 100 Hz (Kd znížené kontrolou stability na 0,00078) | 0,99° / 4° | 0,87 / 1,27 / 0,82° | 1,22° |
>   | 200 Hz | 0,79° / 3° | 0,69 / 0,99 / 0,65° | 1,19° |
>   | **500 Hz** | **0,55° / 3°** | **0,48 / 0,57 / 0,48°** | 1,04° |
>
>   Pri 500 Hz je ustálená chyba takmer na hranici kvantovania (0,41°). Vzorky dosky 1 meškajú za mriežkou viac
>   (priemer 76 µs namiesto 38 µs, riadenie každú 4. vzorku), rozdiel času vzoriek dosiek je stále p95 47 µs.
>   0 stratených paketov pri všetkých troch. **Od 20. 12. 2026 majú `board1.toml` a `board2.toml` `rate_hz = 500`.**

> - Knižnica AMD dáva polohu v celých stupňoch. Rozdiel dvoch takto zaokrúhlených polôh má aj pri dokonalom
>   synchronizme RMS asi 0,41° (√(2/12)), takže vlastná chyba sledovania pri 100 ot/min je asi √(0,66² − 0,41²) ≈ 0,5°.
> - Rozdiel rýchlostí z polohy (okno 50 ms) má priemer 0,00 a RMS 3,2 ot/min, čo je krok 1° za 50 ms (3,3 ot/min).
> - Rušenie času vzoriek okolo 9–10 s v oboch behoch spôsobilo prihlásenie cez SSH počas behu. Overené so simulovanými
>   motormi (`reports/data/sshtest_*`): každé SSH prihlásenie dá na doske, kde beží `sshd` (pri `ssh kria2` aj na
>   doske 1 ako prestupnej), asi 1 s s 9 až 14 vzorkami oneskorenými o 0,2–0,5 ms; bez SSH je to 0 až 2 za sekundu.
>   **Merania preto spúšťaj na pozadí (`nohup setsid ...`) a počas behu sa na dosky neprihlasuj**, výsledky si stiahni
>   až po skončení.

---

## Príkazy počas behu

### Terminál sendera (doska 1)

| Príkaz | Účinok |
|--------|--------|
| `rpm 500` | Nastaví rýchlosť na 500 ot/min |
| `rpm -300` | Opačný smer, 300 ot/min |
| `stop` | Rýchlosť na 0 |
| `quit` | Ukončí sender, pošle STOP receiveru |
| `Ctrl+C` | Núdzové ukončenie (zastaví motor) |

### Voľby príkazového riadku

```bash
python3 -m kd240sync sender --config board1.toml --rpm 500 --rt
python3 -m kd240sync receiver --config board2.toml --rt
python3 -m kd240sync demo --seconds 20
```

| Voľba | Význam |
|-------|--------|
| `--config` / `-c` | Cesta ku konfiguračnému TOML |
| `--rpm N` | Počiatočná rýchlosť (len sender) |
| `--rt` | Pokúsi sa o SCHED_FIFO (vyžaduje root) |
| `--seconds N` | Dĺžka dema (len demo) |

> Na doskách spúšťaj cez `scripts/run_sender.sh` / `scripts/run_receiver.sh` — nastavia cesty ku knižnici a `sudo`.

---

## Konfigurácia (TOML)

Všetky kľúče majú predvolené hodnoty. V súbore stačí uviesť zmeny.

### Hotové konfigurácie

| Súbor | Použitie |
|-------|----------|
| `config/sim.toml` | Simulácia na PC |
| `config/board1.toml` | Doska 1, sender so skutočným motorom |
| `config/board2.toml` | Doska 2, receiver so skutočným motorom |
| `config/board1_handturn.toml` | Doska 1, len enkodér (ručné otáčanie) |
| `config/board2_netonly.toml` | Doska 2, simulovaný motor (test siete) |

### Kľúčové nastavenia

```toml
[network]
bind_ip = "111.222.0.10"     # lokálna adresa (ep.20)
peer_ip = "111.222.0.20"     # adresa druhej strany
port = 5005

[motor]
backend = "sim"              # sim | foc_lib | iio_readonly

[sender]
rate_hz = 200
max_rpm = 1000               # bezpečnostný limit
ramp_rpm_s = 500                # max. zrychlenie ziadanej rychlosti [rpm/s], 0 = bez rampy (skok nezhodi sledovanie)
sample_hz = 2000             # synchronizované vzorkovanie (násobok rate_hz), 0 = vzorka len s riadením
sync_clock = true            # mriežka vzoriek na CLOCK_REALTIME (PTP + phc2sys na oboch doskách)
sample_log_path = ""         # záznam všetkých vzoriek pre tools/sync_compare.py

[receiver]
rate_hz = 200
timeout_ms = 50              # výpadok paketov → motor sa uvoľní
direction = 1                # +1 rovnaký smer, -1 opačný
ratio = 1.0                  # elektronický prevod
max_error_deg = 60           # nad touto chybou → FAULT
mode = "voltage_pd"          # voltage_pd (na doske) | torque_pd | speed_p
sample_hz = 2000             # ako v [sender]
sync_clock = true
control_phase_ms = 1.0       # riadenie o 1 ms neskôr než sender posiela (čerstvý paket)
sample_age = true            # vek polohy motora 1 od času jej vzorky (t_sample_ns), nie od prijatia paketu
sample_log_path = ""

[receiver.voltage_pd]        # výstup regulátora je napätie [V] (open-loop Vq knižnice AMD), odladené na doske
kp_v_per_deg = 0.028
kd_v_per_dps = 0.0010
ki_v_per_deg_s = 0.05
kff_v_per_dps = 0.00037      # priama väzba na žiadanú rýchlosť
kaff_v_per_dps2 = 2.2e-5     # priama väzba na zrýchlenie rampy sendera (tau * kff), 0 = vypnuté
voltage_limit_v = 1.5        # asi 450 rpm na V nad mŕtvym pásmom 0.09 V; stojaci motor odoberie asi 0.33 A na 1 V

[receiver.torque_pd]         # na doske nepoužiteľné: kModeTorque knižnice AMD uplatní zmenu momentu len každých 0.5 s
kp_a_per_deg = 0.011         # proporcionálny člen
kd_a_per_dps = 0.00045       # derivačný člen
ki_a_per_deg_s = 0.0         # integrálny člen
torque_limit_a = 0.1         # limit momentu [A]
slew_a_s = 20                # limit rýchlosti zmeny momentu

[safety]                     # dohľad a overenie stability, predvolené hodnoty v kd240sync/config.py
ka_rad_s2_per_a = 2500       # Ka sústavy [rad/s^2 na A]; na reálnom motore odmerať
spike_deg = 45               # skoková zmena chyby za cyklus → FAULT
sat_s = 0.6                  # výstup nasýtený dlhšie → FAULT
max_torque_a = 2.0           # tvrdý strop limitu momentu
```

---

## Logy a vyhodnotenie

### Zapnutie logovania

V TOML nastav cestu:

```toml
[receiver]
log_path = "receiver_log.csv"
```

Log receivera obsahuje: čas, stav, seq, referencia, lokálny uhol, chyba, výstup regulátora, vek paketu, oneskorenie.

### Vyhodnotenie

```bash
python3 tools/analyze_log.py receiver_log.csv
```

Výstup: RMS chyba, maximum, percentily, vek paketu, oneskorenie, rozsah výstupu regulátora.

### Skoková odozva polohy na jednom motore (bez siete)

Na doske (motor voľný, žiadny iný proces s knižnicou AMD):

```bash
./scripts/run_position_test.sh --steps 20:2,0:2 --rt --out step20.csv
./scripts/run_position_test.sh --steps 90:3,0:3 --ramp-dps 180 --rt --out ramp90.csv
```

Profil `cieľ:držanie` je poloha v stupňoch od štartu, `--ramp-dps 0` je skok. Slučka zaznamenáva s periódou 0,5 ms
(`--sample-hz`, predvolene 2000; do 4. 11. 2026 sa merali skoky a rampy pri 1 kHz), regulátor `voltage_pd` beží na 200 Hz ako v receiveri. CSV obsahuje `t_s, ref_deg, theta_deg,
speed_rpm, err_deg, u, read_us` a zapíše sa až po skončení. Na PC (graf potrebuje `pip install matplotlib`):

```bash
python tools/plot_step_response.py step20.csv            # metriky + step20.png
python tools/plot_step_response.py step20.csv --band 2 --show
```

Opakované merania a rýchlosť obnovovania knižnice:

```bash
./scripts/run_position_test.sh --steps 20:3,0:3 --repeat 5 --rt --out s20c.csv     # s20c_1.csv až s20c_5.csv
./scripts/run_position_test.sh --steps 720:1.5,0:1.5 --ramp-dps 1440 --rt --out rate2k.csv
python tools/update_rate.py rate2k.csv
```

### Skoková odozva rýchlosti

```bash
./scripts/run_speed_test.sh --steps 200:2,400:2,0:1.5 --rt --out spd_pi.csv        # vlastný PI cez napätie
./scripts/run_speed_test.sh --mode library --steps 300:2,600:2,0:1.5 --rt --out spd_lib.csv
python tools/plot_step_response.py spd_pi.csv       # na PC: metriky + graf rýchlosti, napätia (a prúdu)
```

> Režim Speed knižnice AMD (4. 11. 2026, `config/anaheim_torque.config`, `SPEED_KP=0.005`): pri žiadaných
> 300 ot/min sa motor ustálil na ~55 ot/min, pri 600 na ~380; rýchlosť sa mení v tikoch po 0,5 s, prúd `i_q`
> zostáva +0,02 až 0,05 A a každú sekundu jedno volanie knižnice trvá ~50 ms. Na reguláciu rýchlosti nepoužiteľný,
> preto predvolený režim nástroja je vlastný PI regulátor (`controller.SpeedPI`, `[speed_pi]` v configu): napätie
> z modelu motora (kff = 1/450 V na ot/min, trenie 0,11 V) plus PI so ziskami z modelu (kp 0,004, ki 0,067).
>
> Vlastný PI na doske (skoky 0 → 200 → 400 → 0 ot/min, 2 kHz, 1 beh): s integráciou len pri chybe do 30 ot/min
> a tabuľkou coggingu (`--cog config/cogging_board1.csv`) nábeh 40 až 42 ms, prekmit 3,2 až 4,9 %, ustálenie do
> ±10 ot/min 58 až 60 ms, trvalá odchýlka 0. Bez tabuľky trvá ustálenie do 2 s (kolísanie od coggingu), bez
> podmienenej integrácie je prekmit 11 až 25 %.
>
> Sender s `mode = "voltage_pi"` na skutočnom motore (`config/board1_loopback.toml`, 200 Hz, 0 / ±200 / 400 / ±500
> ot/min): ustálená odchýlka priemeru do 2 ot/min (režim Speed knižnice: 300 → 55 ot/min), rýchlosť z polohy cez
> 50 ms kolíše o 2 až 5 ot/min; väčšie kolísanie surovej rýchlosti z knižnice (8 až 20 ot/min) je šum jej odhadu.

CSV obsahuje `t_s, ref_rpm, speed_rpm, speed_f, u, theta_deg, raw_deg, i_q, i_d, read_us, dbg_us` (`speed_f` je
rýchlosť pre regulátor, kĺzavý priemer 2 ms; `i_q`/`i_d` len s `--dbg-div N`, jedno čítanie trvá ~0,5 ms).
Časové metriky sa počítajú z rýchlosti vyhladenej kĺzavým priemerom 5 ms, zvlnenie zo surovej rýchlosti.
Strop rýchlosti je predvolene 1,25 × najvyššia rýchlosť profilu + 100 ot/min, napätie najviac 1,5 V (~620 ot/min).

> 4. 11. 2026 pri 2 kHz a ~300 ot/min: rýchlosť z knižnice sa mení v 86 % vzoriek, poloha každých 0,5 až 1 ms
> (rozlíšenie 1°), takže perióda 0,5 ms prináša nové údaje. Jitter priemer 23 µs, max 323 µs, 1 vynechaný cyklus
> zo 7 000.

Metriky na úsek: doba nábehu 10 až 90 %, prekmit, doba ustálenia do pásma max(5 % skoku, 1°), trvalá odchýlka,
RMS chyby. Poloha z knižnice AMD má rozlíšenie 1°, preto pásmo nejde pod 1°.

> Namerané 4. 11. 2026 (skok 20°, `kp 0,028 / kd 0,0010 / ki 0,05`): perióda vzorky 1,000 ms, jitter max 113 µs,
> `motor.read()` 144 µs, nábeh 83 ms, prekmit 20 %, ustálenie 1,3 až 1,6 s, motor dotiahne na cieľ až po 1 až 2 s.
>
> Pomalá rampa cez celú otáčku (`--steps 360:10,0:10 --ramp-dps 45`) ukázala **cogging**: chyba a potrebné napätie sa
> menia s uhlom s periódou asi 30° (12 periód na otáčku), v oboch smeroch na rovnakých miestach. K tomu suché trenie
> asi ±0,13 V. Preto sa motor pri pomalom pohybe zasekáva a skáče (RMS chyby 3,3°, max 8°).

> Skoky s kompenzáciou (`kfc 0,11` + tabuľka coggingu, 4. 11. 2026, porovnanie s behom bez nej):
>
> | | 20° hore | 20° dole | 45° hore | 45° dole |
> |---|---|---|---|---|
> | prekmit | 20 % → 5 % | 15 % → 0 % | 8,9 % → 2,2 % | 0 % → 2,2 % |
> | ustálenie do ±1° | 1 318 → 194 ms | 1 739 → 543 ms | 1 266 → 130 ms | 126 → 122 ms |
> | nábeh 10 až 90 % | 90 → 99 ms | 46 → 232 ms | 269 → 88 ms | 90 → 83 ms |
>
> Motor sa už nezasekáva na 39° pri skoku 45° hore. Skok 20° dole sa po rýchlom pohybe na 3° plazí do cieľa
> (statické trenie pri stojacej referencii, kompenzácia trenia je tam vypnutá).

> Receiver v loopbacku na skutočnom motore (sender simulovaný, žiadaná rýchlosť 0 → 100 → −100 ot/min, 12 416 vzoriek, bez FAULT-u):
> RMS chyby **0,39°** (bez kompenzácie 1,29°), p95 1,0° (2,7°), max 2,7° (9,1°); pri pohybe RMS 0,44° (1,47° pri ladení 29. 10.).

Kompenzácia suchého trenia: `[receiver.voltage_pd] kfc_v` (predvolene 0, vypnutá) pridá k výstupu
`kfc_v · clamp(w_ref / fc_w0_dps, −1, 1)`, teda napätie v smere žiadanej rýchlosti. Na skúšku bez úpravy configu:

```bash
./scripts/run_position_test.sh --steps 360:10,0:10 --ramp-dps 45 --kfc 0.10 --rt --out ramp360_kfc010.csv
```

Stĺpec `raw_deg` v CSV je uhol z knižnice bez rozvinutia. Slúži na overenie, či je cogging viazaný na absolútny
uhol aj po reštarte, čo je podmienka pre tabuľku kompenzácie podľa uhla.

Kompenzácia coggingu: tabuľka napätia podľa absolútneho uhla z rampy cez celú otáčku hore aj dole. Priemer oboch
smerov vyruší trenie, polovica rozdielu je odhad trenia (odporúčané `kfc_v`):

```bash
python tools/build_cogging_table.py ramp360_kfc010.csv --out config/cogging_board1.csv --plot
./scripts/run_position_test.sh --steps 360:10,0:10 --ramp-dps 45 --kfc 0.11 --cog config/cogging_board1.csv --rt --out ramp360_cog.csv
```

V configu: `[receiver.voltage_pd] cogging_table = "config/cogging_boardN.csv"`, `cogging_gain = 1.0` (predvolené
hodnoty v kóde sú vypnuté). Hodnoty sú orezané na polovicu limitu výstupu. Tabuľka patrí jednému konkrétnemu motoru
a platí, len kým knižnica hlási rovnaký absolútny uhol; po reštarte dosky to treba overiť novou rampou a porovnaním tabuliek.

Tabuľky oboch motorov (20. 12. 2026, rampa 360° pri 45°/s, `--kfc 0.10 --cog-gain 0`, aby config nepridal inú tabuľku):

| | doska 1, `cogging_board1.csv` | doska 2, `cogging_board2.csv` |
|---|---|---|
| trenie (odporúčané `kfc_v`) | 0,156 V | 0,114 V |
| cogging | −0,176 až +0,148 V | −0,160 až +0,208 V |
| rampa bez tabuľky: RMS / p95 / max | 2,65° / 5,3° / 7,5° | 2,96° / 5,7° / 8,4° |
| rampa s vlastnou tabuľkou: RMS / p95 / max | 0,85° / 1,6° / 3,3° (`kfc 0,156`) | 0,75° / 1,3° / 3,0° (`kfc 0,11`) |

Motor, na ktorom sa v októbri a novembri ladilo (Ka, `voltage_pd`, `voltage_pi`, tabuľka zo 4. 11.), je od 20. 12. 2026
pripojený k doske 2. Jeho dnešná tabuľka sa s novembrovou zhoduje (korelácia 0,998), kým motor dosky 1 má s ňou koreláciu
−0,03 a novembrová tabuľka mu chybu rampy zhoršila na RMS 3,52°. Novembrová tabuľka zostala v histórii gitu ako
`config/cogging_board1.csv` pred 20. 12. 2026.

```bash
./scripts/run_position_test.sh --steps 360:10,0:10 --ramp-dps 45 --kfc 0.10 --cog-gain 0 --rt --out ramp360.csv
python tools/build_cogging_table.py ramp360.csv --out config/cogging_board1.csv --plot      # na doske 2: cogging_board2.csv
./scripts/run_position_test.sh --steps 360:10,0:10 --ramp-dps 45 --kfc 0.156 --cog config/cogging_board1.csv --rt --out ramp360_cog.csv
```

---

## Ladenie regulátora

### 1. Zistenie zosilnenia momentu

Automaticky (nezaťažený motor, krátke momentové pulzy v oboch smeroch, lineárna regresia rýchlosti):

```bash
./scripts/run_measure_ka.sh                 # reálny motor (sudo)
python3 tools/measure_ka.py --backend sim   # skúška bez dosky
```

Nástroj meria pri dvoch prúdoch (predvolene 0,25 A a 0,125 A, oba smery) a Ka počíta z rozdielu zrýchlení, `Ka = (alfa_hi - alfa_lo) / (I_hi - I_lo)`, takže trenie sa odčíta. Jednoprúdová hodnota `alfa / I` (ktorá trenie obsahuje) sa vypíše na porovnanie; v simulácii je o 9 % nižšia, rozdielová metóda trafí 2500 s odchýlkou menšou než 1 %. Nižší prúd sa nastaví cez `--current-low`, ak sa pri ňom motor netočí. Prúd je obmedzený na 0,5 A, pulz na 0,8 s a preruší sa pri 1500 rpm. Motor musí byť nezaťažený. Ručne v dashboarde: Mode Torque, 0.3 A, sleduj sklon rýchlosti:

```
Ka = alfa / I     [rad/s² na 1 A]
```

V simulácii: `Ka ≈ 2500`. Nameranú hodnotu zapíš do `[safety] ka_rad_s2_per_a`, overenie stability zosilnení sa podľa nej prepočíta.

> [!IMPORTANT]
> **Na doske merať s `--lib-config config/anaheim_torque.config`.** Predvolený config knižnice AMD (`anaheim.config`) štartuje režim Torque s momentom 0,3 A (`RST_TORQUE`, `TOR_SP`) a mení ho rampou len 0,05 A za tik. Bez tohto prepínača vychádza `Ka` nezmyselné (aj záporné). Naša kópia má `RST_TORQUE=0`, `TOR_SP=0`, `TORQUE_RRATE=50`:
> ```bash
> ./scripts/run_measure_ka.sh --lib-config config/anaheim_torque.config
> ```
> Nameraná hodnota na doske 1: **Ka ≈ 1177 rad/s² na A** (5 meraní, rozptyl asi 1 %).

> [!WARNING]
> **Režim Torque knižnice AMD sa pre riadenie polohy nehodí.** Zmenu momentu v ňom uplatní len každých asi 0,5 s (namerané cez skutočný prúd `i_q` v `tools/measure_delay.py`), takže po zmene znamienka motor pol sekundy zrýchľuje ďalej a regulátor sa rozkmitá. Receiver preto používa `mode = "voltage_pd"` (open-loop napätie Vq), ktoré reaguje do desiatok ms. Diagnostika: `./scripts/run_measure_delay.sh --lib-config config/anaheim_torque.config --profile=0.1:0.15,-0.1:0.3` (príklady krokov: `0.1:0.15` moment [A], `v100:0.3` rýchlosť [rpm], `q0.5:0.3` napätie [V]).

### 2. Výpočet zosilnení

Zvoľ `wn` (rad/s) a `zeta` (napr. 0.8):

```
kp_a_per_deg = (wn² / Ka) / 57.3
kd_a_per_dps = (2·zeta·wn / Ka) / 57.3
```

Obmedzenie: `wn × T < 0.2` (pri 200 Hz → `wn < 40 rad/s`).

### 3. Postup na skutočnom motore

1. Začni s `kd=0`, `ki=0`, `torque_limit_a=0.1`, malé `kp`
2. Motor 1 nezapínaj, hýb ním rukou → sleduj odozvu motora 2
3. Zvyšuj `kp`, kým motor nezačne kmitať, pridaj `kd`
4. Po rozbehu pridaj malé `ki` na odstránenie trvalej chyby
5. Až potom zvyšuj `torque_limit_a`

---

## Záťažový test siete

Generátor pozadovej UDP prevádzky (`tools/udp_load.py`) slúži na overenie, ako sa synchronizácia správa pri zaťaženej sieti.

Doska 2 (sink):
```bash
python3 tools/udp_load.py --sink --port 6000
```

Doska 1 (záťaž):
```bash
python3 tools/udp_load.py 111.222.0.20 --mbit 300 --seconds 60 --priority 1
```

`--priority 0` dá záťaži PCP 4 ako riadiacim paketom (mapa `egress-qos-map {0:4}` na `ep.20`), `--priority 1` PCP 0
(best effort). Vyhodnotenie latencie a strát pred záťažou, počas nej a po nej (log receivera s `log_path`, značky
`load_start` / `load_end` v ns CLOCK_REALTIME):

```bash
python tools/latency_windows.py rx_ctrl.csv marks.txt --plot
```

Qbv na výstupnom porte `eth2` dosky 1 (cyklus 1 ms zarovnaný na sekundu PTP, 500 µs len ST, 500 µs len BE):
`sudo qbv_sched -c eth2 config/qbv_eth2_board1.cfg`, kontrola `qbv_sched -g eth2`, vypnutie `sudo qbv_sched eth2 off`.

> 20. 12. 2026, simulované motory na oboch doskách (100 ot/min, synchronizované vzorkovanie), riadiace pakety
> 200 Hz s PCP 4, pozadová záťaž z dosky 1 počas 30 s (Python generátor, 1 400 B). Hodnoty počas záťaže
> (bez prvej a poslednej sekundy):
>
> | beh | záťaž | stratené riadiace pakety | najdlhší výpadok | latencia: medián / p99 |
> |---|---|---|---|---|
> | L0 | žiadna | 0 % | 5 ms | 0,23 / 0,41 ms |
> | R050 | 50 Mbit/s, PCP 0 (best effort) | 8 % | 10 ms | 0,12 / 0,33 ms |
> | R100 | 100 Mbit/s, PCP 0 | 10 % | 15 ms | 0,13 / 0,42 ms |
> | R200 | 200 Mbit/s, PCP 0 | 30 % | 35 ms | 0,14 / 0,41 ms |
> | L1 (3 opakovania) | ~280 Mbit/s, PCP 0 | 37 až 47 % | 55 až 70 ms | 0,15 / 0,37 ms |
> | LF | ~270 Mbit/s, PCP 0, na cudziu MAC: na doske 2 ide na nezapojený `eth1`, nie do koncového bodu | **0 %** | 5 ms | 0,23 / 0,39 ms |
> | L2 | ~270 Mbit/s, PCP 4 (rovnaká trieda ako riadenie) | 0 % | 5 ms | 0,12 / 0,30 ms |
> | L1Qbv | ~275 Mbit/s, PCP 0, Qbv na `eth2` dosky 1 | 6 % | 15 ms | 1,15 / 1,30 ms |
>
> - **Riadiace pakety sa strácajú pri príjme v koncovom bode dosky 2**, keď doň súčasne prichádza best-effort
>   prevádzka: rámce PCP 0 idú do kanála MCDMA `rxq0`, riadiace (PCP 4) do `rxq1` a tie chýbajú už v ovládači
>   (socket aj fronta jadra 0 zahodených). Rovnaká záťaž, ktorá koncový bod dosky 2 obíde (LF), ani záťaž v kanáli
>   `rxq1` (L2) straty nespôsobí, takže výstup dosky 1, oba prepínače aj linka sú v poriadku. Straty sú už pri
>   50 Mbit/s. Pravdepodobne sa pri spracovaní kanála best effort zastaví spoločný prúd MCDMA (koncový bod je
>   store-and-forward) a prichádzajúce ST rámce sa nezmestia. Veľkosť kruhov ovládač meniť nedovolí (`ethtool -g`).
> - Pri ~280 Mbit/s sú výpadky 55 až 70 ms dlhšie než `timeout_ms = 50`, takže sa skutočný motor dosky 2 uvoľní.
>   **Do koncového bodu prijímajúcej dosky preto počas riadenia nesmie ísť best-effort prevádzka**, alebo musí mať
>   PCP 4. Qbv na výstupe dosky 1 straty zmenší (best effort prichádza len v polovici cyklu), ale za cenu latencie ~1,1 ms.
> - **Oprava (v `scripts/tsn_up.sh 1`):** doska 1 posiela do VLAN 20 všetko s PCP 4
>   (`ip link set ep.20 type vlan egress-qos-map 0:4 1:4 ... 7:4`). Overené so skutočnými motormi, profil
>   100 → 200 → −100 → 0 ot/min, záťaž ~268 Mbit/s so `SO_PRIORITY 1` počas 30 s:
>
>   | | M1: bez opravy | M2: s opravou |
>   |---|---|---|
>   | stratené riadiace pakety počas záťaže | 2 306 (41 %) | 6 (0,1 %, ako bez záťaže) |
>   | uvoľnenie motora 2 (výpadok > 50 ms) | 2× (vzájomný uhol sa posunul o −0,6°) | 0× |
>   | synchronizmus, celý beh: RMS / max | 0,90° / 4,6° | 0,83° / 5,0° |
>   | ustálené 100 / 200 / −100 ot/min: RMS | 0,70 / 1,22 / 0,73° | 0,64 / 1,02 / 0,66° |
>
>   S opravou je synchronizmus pod záťažou rovnaký ako bez nej (sync3: 0,77°, ustálené 0,66 / 0,99 / 0,65°).
>   Nevýhoda: na doske 1 sa prevádzka do VLAN 20 už nerozlišuje podľa priority, čo pri dvoch uzloch nevadí.
> - Nepomohlo: druhý TX DMA kanál na doske 1 (`tc ... flower vlan_prio 4 action skbedit queue_mapping 1`; ovládač
>   inak posiela všetko cez `txq0`, čo zodpovedá chybe opravenej v ovládači AMD 2026.2 pre rámce s VLAN značkou
>   v dátach) ani záznamy v CAM prepínačov.
> - Latencia: keď jadro 0 dosky 2 spracúva záťaž, medián je 0,12 ms, keď spí (L0, LF), 0,23 ms. Druhá úroveň latencie
>   je teda prebúdzanie jadra.

---

## Riešenie problémov

| Problém | Riešenie |
|---------|----------|
| `Unable to locate package` | Skontroluj čas (`date`), pridaj PPA (krok 3), `apt update` |
| `Depends: motor-control-iio-modules` | Chýba `ppa:xilinx-apps/xilinx-drivers` |
| `xmutil loadapp: Load Error: -1` | Najprv `sudo xmutil unloadapp` |
| Po reštarte nefunguje motor | Načítaj firmvér (po reštarte je predvolený) |
| `iio_attr: not found` | `sudo apt install libiio-utils` |
| Dashboard z notebooku nejde | Over, či je `--allow-websocket-origin` nastavené pre všetky adresy |
| `net_setup.sh` hlási chybu | Skontroluj, či je načítaný firmvér |
| `start_ptp.sh` — linka nie je hore | Kábel nie je v správnom porte |
| `ping 111.222.0.20` zlyháva | Over `ip -d addr show ep.20`, `net_setup.sh` cez `source` |
| Receiver ostáva WAIT | Pakety nechodia — over adresy, port, `tcpdump -i ep.20 -n udp port 5005` |
| Receiver: FAULT | Chyba polohy > `max_error_deg` — zlý smer, ratio, alebo slabý moment. Treba reštart |
| Veľký jitter | Použi `--rt`, vypni log, zastav dashboard |
| Import knižnice zlyhá | Spúšťaj cez `scripts/run_*.sh` (nastavia `PYTHONPATH` a `LD_LIBRARY_PATH`) |

---

## Bezpečnosť

> [!CAUTION]
> **Motor je skutočné zariadenie s napätím 24 V a rotujúcimi časťami.**

- Prvé testy s motormi **upevnenými a nezaťaženými**, ruky mimo rotorov
- Maj po ruke spôsob **okamžitého odpojenia 24 V**
- Káble nezapájaj ani neodpájaj pod napätím
- Prvé pokusy s **malým momentom** (`torque_limit_a = 0.1`) a malým limitom chyby (`max_error_deg = 60`)
- Skontroluj smer s malým momentom. **Zlý smer pri spätnej väzbe spôsobí rozbeh namiesto tlmenia!**
- Softvérové poistky: limit momentu, watchdog, STOP, limit chyby polohy → všetky vedú k `motor.stop()`
- **Dohľad nad regulátorom** (`kd240sync/safety.py`, sekcia `[safety]`): v každom cykle kontroluje nečíselné hodnoty, chybu polohy, skokovú zmenu chyby (`spike_deg`), dlho nasýtený výstup (`sat_s`), kmitanie, prekročenie rýchlosti (`overspeed_factor` × `sender.max_rpm`) a výpadok slučky (`overrun_factor`). Pri akejkoľvek anomálii zastaví motor a prejde do FAULT.
- **Zosilnenia sa overujú pred použitím.** Kp, Kd a Ki z TOML prejdú testom stability na modeli sústavy (dvojitý integrátor so ziskom `Ka`, oneskorenie 1 vzorka, prúdová slučka) pre `Ka` v rozsahu 0,5 až 2 násobok nominálnej hodnoty. Nestabilné hodnoty sa automaticky znížia a vypíše sa upozornenie `[safety]` (v dashboarde ako udalosť). Limit momentu, slew a limit chyby majú tvrdé stropy (`max_torque_a`, `max_slew_a_s`, `max_error_cap_deg`).
- Záruka platí pre model. **`safety.ka_rad_s2_per_a` treba odmerať na reálnom motore** (sekcia Ladenie regulátora), do vtedy je to odhad zo simulácie.
- Pri `SIGKILL` alebo páde sa softvérové poistky neuplatnia → **spoliehaj na fyzické odpojenie 24 V**
- **Nepoužívaj režim Open Loop** (priame Vd/Vq) — motor sa môže nekontrolovane rozbehnúť

---

## Známe limity

- Python nie je real-time — jitter slučiek treba zmerať na doske
- Parametre regulátora pochádzajú zo simulácie, nie z merania
- Predpokladá sa relatívna poloha (inkrementálny enkodér)
- Protokol nie je zabezpečený (izolovaný link)
- Jednosmerné oneskorenie v logu je platné len pri synchronizovaných hodinách

---

## Licencia

Licencia zatiaľ nie je určená.
