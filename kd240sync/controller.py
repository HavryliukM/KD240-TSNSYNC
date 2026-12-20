"""Polohove regulatory pre motor 2. Jednotky: stupne, stupne/s, ampery."""


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class TorquePD:
    """Polohovy PD(I) regulator s vystupom = moment (prud v A).

    u = kp*e + kd*(w_ref - w) + kff*w_ref + kaff*a_ref + kfc*clamp(w_ref/fc_w0, -1, 1) + integral(ki*e),
    s limitom a obmedzenim rychlosti zmeny.

    kaff je priama vazba na zrychlenie: pre motor ako clanok 1. radu (napatie -> rychlost, Kv, tau) je
    kaff = tau * kff. Bez nej motor pri rampe zaostava o a_ref * kaff / kp (20. 12. 2026: 2 az 3 deg pri 3000 deg/s^2).

    kfc je kompenzacia suchého trenia v smere ziadanej rychlosti (namerane 4. 11. 2026 asi 0.13 V).
    Linearny prechod do fc_w0 [deg/s] zabrani preklapaniu +-kfc pri w_ref blizko nuly.

    Rovnaka trieda sluzi aj pre napatovy rezim (voltage_pd): jednotky vystupu su potom volty.
    """

    def __init__(self, kp, kd, ki=0.0, limit_a=0.3, slew_a_s=50.0, i_limit_a=0.05, deadband_deg=0.0,
                 kff=0.0, kfc=0.0, fc_w0_dps=10.0, kaff=0.0):
        self.kp, self.kd, self.ki, self.kff = kp, kd, ki, kff
        self.kaff = float(kaff)
        self.kfc, self.fc_w0 = float(kfc), max(1e-6, float(fc_w0_dps))
        self.deadband = float(deadband_deg)
        self.limit, self.slew, self.i_limit = limit_a, slew_a_s, i_limit_a
        self.reset()

    def reset(self):
        self.integ = 0.0
        self.out = 0.0

    def update(self, e_deg, w_err_dps, dt, w_ref_dps=0.0, u_ff=0.0, a_ref_dps2=0.0):
        """u_ff = dalsi dopredny clen vo vystupnych jednotkach (napr. tabulka coggingu podla uhla),
        a_ref_dps2 = ziadane zrychlenie [deg/s^2] pre clen kaff."""
        # mala mrtva zona okolo nuly: kvantovanie enkodera by inak v kluzi vyrabalo
        # trvale mikro-kmity momentu (motor sa 'chvie' na -0.1 rpm)
        e_raw = e_deg
        if self.deadband > 0.0:
            e_deg -= max(-self.deadband, min(self.deadband, e_deg))
            if e_deg == 0.0 and abs(w_err_dps) < 1.0:
                w_err_dps = 0.0
        u = self.kp * e_deg + self.kd * w_err_dps + self.kff * w_ref_dps + self.kaff * a_ref_dps2 + u_ff
        if self.kfc:
            u += self.kfc * _clamp(w_ref_dps / self.fc_w0, -1.0, 1.0)
        if self.ki:
            # integrator pracuje s nezmensenou chybou: P-clen v mrtvej zone je prilis slaby
            # na prekonanie trenia, a prave integrator musi zvysnu odchylku dotiahnut na nulu
            cand = _clamp(self.integ + self.ki * e_raw * dt, -self.i_limit, self.i_limit)
            if abs(u + cand) <= self.limit:   # anti-windup: integruj len mimo saturacie
                self.integ = cand
            u += self.integ
        u = _clamp(u, -self.limit, self.limit)
        step = self.slew * dt
        self.out = _clamp(u, self.out - step, self.out + step)
        return self.out


class SpeedP:
    """Kaskada: polohova chyba -> ziadana rychlost (rpm) pre rychlostnu slucku kniznice."""

    def __init__(self, kp_rpm_per_deg, max_rpm):
        self.kp, self.max_rpm = kp_rpm_per_deg, max_rpm
        self.out = 0.0

    def reset(self):
        self.out = 0.0

    def update(self, e_deg, w_ff_dps, dt):
        rpm = w_ff_dps / 6.0 + self.kp * e_deg
        self.out = _clamp(rpm, -self.max_rpm, self.max_rpm)
        return self.out


class SpeedPI:
    """Regulator rychlosti s vystupom = napatie Vq [V] (open-loop V/f), namiesto rezimu Speed kniznice AMD.

    u = kff*w_ref + kfc*clamp(w_ref/fc_w0, -1, 1) + kp*(w_ref - w) + integral(ki*(w_ref - w)) + u_ff

    Navrh z modelu motora (29. 10. 2026): ustalene otacky ~450 ot/min na V, casova konstanta tau ~0,06 s.
    PI nula kompenzuje pol motora (ki/kp = 1/tau), otvorena slucka je potom integrator s presechom
    wc = 450 * kp / tau; kp = 0,004 V/(ot/min) dava wc ~ 30 rad/s. kff = 1/450 vopred doda napatie pre ziadanu
    rychlost, kfc suche trenie (0,11 V), u_ff napr. tabulku coggingu podla uhla.

    Integrator pracuje len pri chybe do i_band_rpm: dopredny clen uz doda takmer cele napatie, integrator ma
    len doladit zvysok. Pri skoku by inak za ~25 ms nabehu nazbieral ~0,3 V a motor prekmitol o 15 az 25 %
    (namerane 4. 11. 2026); v simulacii pasmo 30 ot/min znizi prekmit z 19 % na 3 %.
    """

    def __init__(self, kp, ki, kff=0.0, kfc=0.0, fc_w0_rpm=20.0, limit_v=1.5, slew_v_s=100.0, i_limit_v=0.5,
                 i_band_rpm=float("inf")):
        self.kp, self.ki, self.kff, self.kfc = kp, ki, kff, kfc
        self.i_band = float(i_band_rpm)
        self.fc_w0 = max(1e-6, float(fc_w0_rpm))
        self.limit, self.slew, self.i_limit = limit_v, slew_v_s, i_limit_v
        self.reset()

    def reset(self):
        self.integ = 0.0
        self.out = 0.0

    def update(self, w_ref_rpm, w_rpm, dt, u_ff=0.0):
        e = w_ref_rpm - w_rpm
        u = self.kff * w_ref_rpm + self.kp * e + u_ff
        if self.kfc:
            u += self.kfc * _clamp(w_ref_rpm / self.fc_w0, -1.0, 1.0)
        if self.ki:
            if abs(e) <= self.i_band:
                cand = _clamp(self.integ + self.ki * e * dt, -self.i_limit, self.i_limit)
                if abs(u + cand) <= self.limit:   # anti-windup: integruj len mimo saturacie
                    self.integ = cand
            u += self.integ
        u = _clamp(u, -self.limit, self.limit)
        step = self.slew * dt
        self.out = _clamp(u, self.out - step, self.out + step)
        return self.out


class RampLimiter:
    """Obmedzuje zrychlenie ziadanej rychlosti [rpm/s], aby skok nezhodil sledovanie."""

    def __init__(self, rate_rpm_s, value=0.0):
        self.rate = float(rate_rpm_s)
        self.target = self.value = float(value)

    def set_target(self, rpm):
        self.target = float(rpm)

    def jump(self, rpm=0.0):
        """Okamzite nastavenie (napr. po STOP), bez rampy."""
        self.target = self.value = float(rpm)

    def update(self, dt):
        if self.rate <= 0:                      # 0 = rampa vypnuta
            self.value = self.target
            return self.value
        step = self.rate * dt
        self.value += max(-step, min(step, self.target - self.value))
        return self.value
