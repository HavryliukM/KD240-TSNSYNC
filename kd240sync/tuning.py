"""Zmena zosilneni regulatorov pocas behu (doladenie z dashboardu).

Prikaz ma tvar 'set <kluc> <hodnota>' alebo 'defaults' (navrat na hodnoty z konfiguracie). Kluce su rovnake
ako v TOML (speed_pi.* pre sender, receiver.voltage_pd.* pre receiver), aby sa naladene hodnoty dali priamo
prepisat do konfiguracie. Povolene su len kluce zo zoznamu a hodnoty v pevnom rozsahu; zosilnenia polohoveho
PD regulatora navyse musia prejst tou istou kontrolou robustnej stability ako pri starte (safety.clamp_gains).
Zmena sa neprijme, ak by kontrola zosilnenia znizila: regulator ostane na poslednych platnych hodnotach.
"""
import math

from . import safety
from .config import Cfg

# kluc v TOML -> (atribut regulatora, min, max)
TX_GAINS = {
    "kp_v_per_rpm": ("kp", 0.0, 0.012),        # prechod slucky ~ 450 * kp / tau, 0.012 -> ~90 rad/s
    "ki_v_per_rpm_s": ("ki", 0.0, 0.3),
    "kff_v_per_rpm": ("kff", 0.0, 0.004),
    "kfc_v": ("kfc", 0.0, 0.3),
}
RX_GAINS = {
    "kp_v_per_deg": ("kp", 0.0, 0.1),          # ~3,5x nominal; model by unesol viac, kvantovanie 1 deg nie
    "kd_v_per_dps": ("kd", 0.0, 0.01),
    "ki_v_per_deg_s": ("ki", 0.0, 0.2),
    "kff_v_per_dps": ("kff", 0.0, 0.001),
    "kfc_v": ("kfc", 0.0, 0.3),
    "kaff_v_per_dps2": ("kaff", 0.0, 1e-4),
}


class TuneError(ValueError):
    pass


def parse(cmd: str):
    """'set kp_v_per_deg 0.03' -> ('set', 'kp_v_per_deg', 0.03); 'defaults' -> ('defaults', None, None)."""
    parts = cmd.split()
    if parts == ["defaults"]:
        return "defaults", None, None
    if len(parts) != 3 or parts[0] != "set":
        raise TuneError("prikaz: set <kluc> <hodnota> | defaults")
    try:
        value = float(parts[2])
    except ValueError:
        raise TuneError(f"{parts[2]!r} nie je cislo") from None
    if not math.isfinite(value):
        raise TuneError("hodnota musi byt konecne cislo")
    return "set", parts[1], value


def _check(table, key, value):
    if key not in table:
        raise TuneError(f"neznamy kluc {key!r} (povolene: {', '.join(table)})")
    attr, lo, hi = table[key]
    if not lo <= value <= hi:
        raise TuneError(f"{key} mimo rozsahu {lo:g} az {hi:g}")
    return attr


def gains(ctrl, table) -> dict:
    """Aktualne zosilnenia regulatora pod klucmi z TOML (pre stav v dashboarde)."""
    return {key: float(getattr(ctrl, attr)) for key, (attr, _, _) in table.items()}


def apply_tx(pi, key, value):
    """Sender (SpeedPI). Vrati spravu pre log."""
    attr = _check(TX_GAINS, key, value)
    if attr == "kfc":
        value = min(value, 0.5 * pi.limit)
    setattr(pi, attr, value)
    if attr == "ki" and value == 0.0:
        pi.integ = 0.0
    return f"{key} = {value:g}"


def defaults_tx(pi, sp):
    """Navrat na hodnoty z konfiguracie (cfg.speed_pi)."""
    pi.kp, pi.ki, pi.kff, pi.kfc = (float(sp.kp_v_per_rpm), float(sp.ki_v_per_rpm_s),
                                    float(sp.kff_v_per_rpm), float(sp.kfc_v))
    return "zosilnenia z konfiguracie"


def apply_rx(ctrl, key, value, rate_hz, max_error_deg, sc):
    """Receiver (TorquePD vo voltage_pd). kp, kd, ki prejdu kontrolou stability s modelom Ka_v."""
    attr = _check(RX_GAINS, key, value)
    if attr in ("kp", "kd", "ki"):
        cand = {"kp": ctrl.kp, "kd": ctrl.kd, "ki": ctrl.ki}
        cand[attr] = value
        sv = Cfg(dict(sc))
        sv["ka_rad_s2_per_a"] = float(sc.ka_v_rad_s2_per_v)
        r, _ = safety.clamp_gains(cand["kp"], cand["kd"], cand["ki"], ctrl.limit, ctrl.slew,
                                  max_error_deg, 1.0 / float(rate_hz), sv)
        if any(abs(r[k] - cand[k]) > 1e-12 * max(1.0, abs(cand[k])) for k in ("kp", "kd", "ki")):
            raise TuneError(f"{key} = {value:g} je mimo stabilnej oblasti "
                            f"(bezpecne napr. Kp={r['kp']:.4f}, Kd={r['kd']:.5f}, Ki={r['ki']:.4f})")
    if attr == "kfc":
        value = min(value, 0.5 * ctrl.limit)
    setattr(ctrl, attr, value)
    if attr == "ki" and value == 0.0:
        ctrl.integ = 0.0
    return f"{key} = {value:g}"


def defaults_rx(ctrl, fresh):
    """fresh = regulator nove postaveny z konfiguracie (receiver.make_controller)."""
    for attr in ("kp", "kd", "ki", "kff", "kfc", "kaff"):
        setattr(ctrl, attr, getattr(fresh, attr))
    return "zosilnenia z konfiguracie"
