"""Vyhodnotenie synchronizmu dvoch pohonov zo zaznamov vzoriek sendera a receivera (sample_log_path).

Vzorky s rovnakym k vznikli na oboch doskach v tom istom okamihu mriezky CLOCK_REALTIME (PTP). Pre kazde
spolocne k sa porovna skutocna poloha motora 2 s polohou motora 1 prepocitanou cez zarovnanie receivera:

    e_sync = theta2 - (off_local + direction * ratio * (theta1 - off_remote))

Ide o skutocny rozdiel poloh motorov v tom istom case, nie o chybu z pohladu regulatora receivera
(ten porovnava s extrapolovanou polohou z paketu).
"""
import csv
import math

RUN = 1


def load(path):
    """CSV vzoriek -> dict k -> riadok (hodnoty ako float, k a t_ns ako int)."""
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            k = int(r["k"])
            row = {n: float(v) for n, v in r.items() if n not in ("k", "t_ns")}
            row["t_ns"] = int(r["t_ns"])
            out[k] = row
    return out


def _stats(v):
    if not v:
        return {"n": 0}
    a = sorted(abs(x) for x in v)
    return {"n": len(v), "mean": sum(v) / len(v), "rms": math.sqrt(sum(x * x for x in v) / len(v)),
            "p95": a[min(len(a) - 1, int(0.95 * len(a)))], "max": a[-1]}


def _gaps(ks):
    return sum(b - a - 1 for a, b in zip(ks, ks[1:]) if b > a + 1)


def _speed_rpm(ks, theta, period_s, window):
    """Rychlost z polohy cez okno `window` vzoriek (centrovane), ot/min; None na okrajoch."""
    h = window // 2
    idx = {k: i for i, k in enumerate(ks)}
    out = []
    for i, k in enumerate(ks):
        a, b = idx.get(k - h), idx.get(k + h)
        out.append(None if a is None or b is None else (theta[b] - theta[a]) / (2 * h * period_s) / 6.0)
    return out


def analyze(tx_path, rx_path, direction=1, ratio=1.0, speed_window_s=0.05):
    tx, rx = load(tx_path), load(rx_path)
    ktx, krx = sorted(tx), sorted(rx)
    common = sorted(set(tx) & set(rx))
    if len(common) < 2:
        raise ValueError("zaznamy nemaju spolocne vzorky (bezal sender aj receiver so sync_clock a sample_hz?)")
    # perioda vzorky: termin k je v case k * perioda a k je velke (cas od 1970 / perioda), takze
    # t_ns / k = perioda + oneskorenie / k a po zaokruhleni zostane presna perioda
    step = max(1, len(common) // 50)
    cand = sorted(round(tx[k]["t_ns"] / k) for k in common[::step] if k > 0)
    period_ns = cand[len(cand) // 2]
    sign = 1.0 if direction >= 0 else -1.0

    dt_us = [(rx[k]["t_ns"] - tx[k]["t_ns"]) / 1e3 for k in common]
    lag_tx = [(tx[k]["t_ns"] - k * period_ns) / 1e3 for k in ktx]
    lag_rx = [(rx[k]["t_ns"] - k * period_ns) / 1e3 for k in krx]

    run = [k for k in common if int(rx[k]["state"]) == RUN]
    e = {k: rx[k]["theta_deg"] - (rx[k]["off_local"] + sign * ratio * (tx[k]["theta_deg"] - rx[k]["off_remote"]))
         for k in run}

    # useky profilu podla ziadanej rychlosti sendera: ustalene (rpm_ref == rpm_set != 0) a zmeny (rpm_ref != rpm_set)
    seg = {}
    for k in run:
        ref, sp = tx[k]["rpm_ref"], tx[k]["rpm_set"]
        key = f"ustalene {sp:+.0f} ot/min" if ref == sp and sp != 0 else ("zmena rychlosti" if ref != sp else "stoji")
        seg.setdefault(key, []).append(e[k])
    # v ustalenom useku az po 1 s od dosiahnutia rychlosti (dobeh po rampe)
    settle = int(1.0e9 / period_ns)
    steady = {}
    streak = 0
    prev = None
    for k in run:
        ref, sp = tx[k]["rpm_ref"], tx[k]["rpm_set"]
        key = (sp,) if ref == sp and sp != 0 else None
        streak = streak + 1 if key is not None and key == prev else 0
        prev = key
        if key is not None and streak >= settle:
            steady.setdefault(f"ustalene {sp:+.0f} ot/min (po 1 s)", []).append(e[k])

    window = max(2, int(speed_window_s * 1e9 / period_ns))
    th1 = [tx[k]["theta_deg"] for k in run]
    th2 = [rx[k]["theta_deg"] for k in run]
    v1 = _speed_rpm(run, th1, period_ns / 1e9, window)
    v2 = _speed_rpm(run, th2, period_ns / 1e9, window)
    # rychlost motora 2 minus prepocitana rychlost motora 1
    dv = [b - sign * ratio * a for a, b in zip(v1, v2) if a is not None and b is not None]

    return {
        "period_ms": period_ns / 1e6,
        "samples_tx": len(tx), "samples_rx": len(rx), "common": len(common), "run": len(run),
        "missed_tx": _gaps(ktx), "missed_rx": _gaps(krx),
        "sample_dt_us": _stats(dt_us),          # cas vzorky receivera - cas vzorky sendera pre to iste k
        "lag_tx_us": _stats(lag_tx),            # oneskorenie vzorky za terminom mriezky
        "lag_rx_us": _stats(lag_rx),
        "sync_err_deg": _stats(list(e.values())),
        "segments": {k: _stats(v) for k, v in seg.items()},
        "steady": {k: _stats(v) for k, v in steady.items()},
        "speed_diff_rpm": _stats(dv),
        "series": {"k": run, "t_s": [(k - run[0]) * period_ns / 1e9 for k in run] if run else [],
                   "theta1": th1, "theta2": th2, "err": [e[k] for k in run],
                   "v1": v1, "v2": v2, "dt_us": [(rx[k]["t_ns"] - tx[k]["t_ns"]) / 1e3 for k in run]},
    }
