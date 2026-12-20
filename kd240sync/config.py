"""Nacitanie konfiguracie z TOML (Python 3.11+ ma tomllib v standardnej kniznici)."""
import copy
import tomllib

DEFAULTS = {
    "network": {
        "bind_ip": "127.0.0.1",   # lokalna adresa (na doske: ep.20, napr. 111.222.0.10)
        "peer_ip": "127.0.0.1",   # sender: adresa receivera
        "port": 5005,
        "so_priority": -1,        # -1 = nenastavovat (master mapuje prioritu 0 -> PCP 4)
    },
    "motor": {
        "backend": "sim",         # sim | foc_lib | iio_readonly
        "foc_lib": {"module": "",
                    "config_path": ""},   # config kniznice AMD (anaheim.config), "" = predvoleny /etc/motor-control/config
        "sim": {"J": 2e-5, "kt": 0.05, "b": 1e-5, "coulomb": 5e-4,
                "tau_speed": 0.05, "accel_limit_rpm_s": 20000.0,
                "counts_per_rev": 4096},
    },
    "safety": {
        # Model sustavy pre overenie stability zosilneni (Ka = kt/J, rad/s^2 na 1 A).
        # V simulacii 2500; na realnom motore ODMERAT (README, Ladenie regulatora).
        "ka_rad_s2_per_a": 2500.0,
        "ka_lo": 0.5,             # zosilnenia musia byt stabilne pre Ka v [lo, hi] * Ka
        "ka_hi": 2.0,
        # Napatovy rezim (voltage_pd): Ka_v = Kv / tau = 47 rad/s na V / 0.06 s (namerane na doske 29. 10. 2026);
        # pri overeni stability sa ignoruje vlastne tlmenie motora, takze je to konzervativne.
        "ka_v_rad_s2_per_v": 783.0,
        "tau_i_s": 0.002,         # odhad casovej konstanty prudovej slucky
        "max_torque_a": 2.0,      # tvrdy strop limitu momentu, ktory sa da nastavit
        "max_slew_a_s": 1000.0,
        "max_error_cap_deg": 180.0,
        "spike_deg": 45.0,        # skokova zmena chyby za jeden cyklus -> FAULT
        "sat_s": 0.6,             # vystup nasyteny dlhsie nez toto pri chybe > 5 deg -> FAULT
        "osc_amp_deg": 4.0,       # kmitanie: aspon osc_flips zmien znamienka za 1 s
        "osc_flips": 14,
        "overrun_factor": 20.0,   # vypadok cyklu dlhsi nez N periodam -> FAULT
        "overspeed_factor": 1.25, # nad sender.max_rpm * faktor -> FAULT
        # rychlost z kniznice obcas skoci na nezmysel pri stojacom motore (695 rpm / 2 ms, 93 rpm / 9 ms,
        # 40 rpm / 55 ms): skok nad accel*dt + margin + rel*|v| plati, az ked ho do confirm_s potvrdi pohyb
        # polohy (safety.SpeedGuard); bez pohybu sa ignoruje najviac max_hold_s
        "speed_glitch_accel_rpm_s": 20000.0,
        "speed_glitch_margin_rpm": 15.0,
        "speed_glitch_confirm_s": 0.004,
        "speed_glitch_max_hold_s": 0.5,
        "speed_glitch_rel": 0.1,
    },
    "sender": {
        "mode": "library",        # library | voltage_pi (na doske voltage_pi, rezim Speed kniznice je nepresny)
        "rate_hz": 200.0,
        "initial_rpm": 0.0,
        "max_rpm": 2000.0,
        "ramp_rpm_s": 500.0,      # max. zrychlenie ziadanej rychlosti, 0 = bez rampy
        "ramp_jerk_rpm_s2": 0.0,  # max. zmena zrychlenia (S-krivka), 0 = linearna rampa
        # voltage_pi: pod touto rychlostou pri ziadanej 0 (rampa dobehla) vystup 0 V a PI sa vynuluje, 0 = vypnute
        "idle_rpm": 0.0,
        "min_rpm_warn": 250.0,    # pod tuto rychlost sa motor nemusi rozbehnut
        "spin_us": 0,
        "log_path": "",
        # Synchronizovane vzorkovanie (poziadavka veduceho 3. 11. 2026): poloha a rychlost motora sa citaju
        # s frekvenciou sample_hz (celociselny nasobok rate_hz, 0 = len s riadenim) a s sync_clock na mriezke
        # CLOCK_REALTIME, ktora je pri PTP rovnaka na oboch doskach. Vzorky idu do sample_log_path (CSV).
        "sample_hz": 0.0,
        "sync_clock": False,
        "sample_log_path": "",
        # Telemetria pre webovy dashboard (kd240sync/telemetry.py): "ip:port", "" = vypnute
        "telemetry_addr": "",
    },
    "speed_pi": {
        # Vlastny regulator rychlosti cez napatie (controller.SpeedPI), lebo rezim Speed kniznice AMD ma
        # trvalu odchylku 50 az 80 % a meni sa v tikoch po 0,5 s (namerane 4. 11. 2026). Zisky z modelu motora.
        "kp_v_per_rpm": 0.004,
        "ki_v_per_rpm_s": 0.067,      # kp / tau (tau = 0,06 s)
        "kff_v_per_rpm": 0.00222,     # 1 / (450 ot/min na V)
        "kfc_v": 0.11,                # suche trenie
        "fc_w0_rpm": 20.0,
        "i_limit_v": 0.5,
        "i_band_rpm": 30.0,           # integrator len pri chybe do tejto hodnoty (inak prekmit 15 az 25 %)
        "voltage_limit_v": 1.5,       # strop adaptera kniznice (FocLibMotor.MAX_VOLTAGE_V), ~620 ot/min
        "slew_v_s": 100.0,
        "speed_filter_s": 0.002,      # klzavy priemer rychlosti pre regulator (odhad v kniznici sumi)
        "cogging_table": "",          # volitelne ta ista tabulka ako pri polohe (config/cogging_board1.csv)
    },
    "receiver": {
        "rate_hz": 200.0,
        "timeout_ms": 50.0,
        "direction": 1,           # +1 rovnaky smer, -1 opacny
        "ratio": 1.0,             # prevod (elektronicky prevod)
        "max_error_deg": 90.0,    # nad touto chybou -> FAULT a motor sa uvolni
        # Dobiehanie po zapnuti (WAIT -> RUN): kym chyba neostane catchup_s pod catchup_deg, zarovnanie
        # sa posuva tak, aby chyba nepresiahla catchup_deg. Motor 2 sa rozbehne za motorom 1 bez poruchy
        # 'chyba polohy' (20. 12. 2026: zapnutie pri 400 ot/min -> +62 deg). 0 = vypnute.
        "catchup_deg": 0.0,
        "catchup_s": 0.3,
        "mode": "torque_pd",      # torque_pd | voltage_pd | speed_p (na doske pouzi voltage_pd, pozri IMPROVMENTS.md)
        "spin_us": 0,
        "log_path": "",
        "status_period_s": 1.0,
        "sample_hz": 0.0,         # ako v [sender]
        "sync_clock": False,
        "sample_log_path": "",
        # Pri sync_clock riadi receiver o tolko neskor nez sender posiela (na mriezke vzoriek), aby pouzil
        # cerstvy paket: jednosmerne oneskorenie je ~0.1 az 0.4 ms (20. 12. 2026). Bez sample_hz sa nepouzije.
        "control_phase_ms": 1.0,
        # Pri sync_clock pocita vek polohy motora 1 od casu jej vzorky (paket t_sample_ns), nie od prijatia
        # paketu: predpoved referencie potom zahrna aj cas sendera od citania po odoslanie a cestu sietou.
        # 20. 12. 2026 vek od prijatia chybal ~0,6 ms a motor 2 o tolko zaostaval (0,45 deg pri 100 ot/min).
        "sample_age": True,
        # Telemetria pre webovy dashboard ako v [sender]; dashboard moze poslat prikaz reset/enable/disable
        "telemetry_addr": "",
        # Zosilnenia musia prejst overenim stability v kd240sync/safety.py (inak sa znizia).
        # Kp = moment [A] na stupen chyby; Kd = tlmenie na rychlostnu chybu
        # Na realnej doske zacni s kp 0.011 a kd 0.00045
        "torque_pd": {"kp_a_per_deg": 0.022, "kd_a_per_dps": 0.00045,
                      "ki_a_per_deg_s": 0.02, "i_limit_a": 0.15,
                      "deadband_deg": 0.1,      # ~1 impulz enkodera; 0 = vypnute
                      "torque_limit_a": 1.5, "slew_a_s": 500.0},
        # Vystup v voltoch (open-loop Vq). Pociatocne zosilnenia z modelu motora 29. 10. 2026 (Kv = 47 rad/s
        # na V, tau = 0.06 s, mrtve pasmo 0.09 V): wn = 25 rad/s, tlmenie 0.8 (kp 0.014, kd 0.0005); odladene
        # na skutocnom motore na kp 0.028, kd 0.0010. kff = 1 / (Kv v deg/s na V).
        "voltage_pd": {"kp_v_per_deg": 0.028, "kd_v_per_dps": 0.0010,
                       "ki_v_per_deg_s": 0.05, "kff_v_per_dps": 0.00037,
                       "i_limit_v": 0.3, "deadband_deg": 0.1,
                       "voltage_limit_v": 1.0, "slew_v_s": 100.0,
                       # kompenzacia sucheho trenia v smere ziadanej rychlosti [V], 0 = vypnute;
                       # namerane 4. 11. 2026 pri 7.5 rpm asi 0.13 V. Plny ucinok od fc_w0_dps [deg/s].
                       "kfc_v": 0.0, "fc_w0_dps": 10.0,
                       # priama vazba na zrychlenie rampy sendera (paket alpha_rpm_s) [V na deg/s^2], 0 = vypnute;
                       # z modelu motora tau * kff = 0.06 s * 0.00037 = 2.2e-5
                       "kaff_v_per_dps2": 0.0,
                       # drzanie pri stati (TorquePD): oba motory stoja (|w| <= hold_dps, bez zrychlenia) a chyba
                       # je do hold_deg aspon hold_s -> napatie a integrator sa zmrazia; koniec pri chybe nad
                       # 1.5 * hold_deg. 0 = vypnute
                       "hold_deg": 0.0, "hold_dps": 30.0, "hold_s": 0.15,
                       # tabulka coggingu (tools/build_cogging_table.py), "" = vypnute; gain na postupne zapnutie
                       "cogging_table": "", "cogging_gain": 1.0},
        "speed_p": {"kp_rpm_per_deg": 5.0, "max_rpm": 1500.0},
    },
}


class Cfg(dict):
    """dict s pristupom cez bodku: cfg.receiver.rate_hz"""

    def __getattr__(self, k):
        try:
            v = self[k]
        except KeyError as e:
            raise AttributeError(k) from e
        return Cfg(v) if isinstance(v, dict) else v


def _merge(base, extra):
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=None, overrides=None) -> Cfg:
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        with open(path, "rb") as f:
            _merge(cfg, tomllib.load(f))
    if overrides:
        _merge(cfg, overrides)
    return Cfg(cfg)
