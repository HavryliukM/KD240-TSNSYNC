#!/usr/bin/env python3
"""Synchronizmus dvoch pohonov zo zaznamov vzoriek sendera (doska 1) a receivera (doska 2).

Zaznamy vznikaju so sample_hz, sync_clock = true a sample_log_path v [sender] a [receiver] (README,
Synchronizovane vzorkovanie). Vzorky s rovnakym k su z toho isteho okamihu (PTP).

  python tools/sync_compare.py tx_samples.csv rx_samples.csv
  python tools/sync_compare.py tx_samples.csv rx_samples.csv --plot         # + PNG vedla rx CSV
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from kd240sync.sync_eval import analyze  # noqa: E402


def fmt(st, unit, digits=2):
    if not st.get("n"):
        return "bez dat"
    return (f"n={st['n']:6d}  priemer {st['mean']:+.{digits}f}  RMS {st['rms']:.{digits}f}  "
            f"p95 {st['p95']:.{digits}f}  max {st['max']:.{digits}f} {unit}")


def report(r):
    print(f"perioda vzorky {r['period_ms']:.3f} ms; vzorky sender {r['samples_tx']}, receiver {r['samples_rx']}, "
          f"spolocne {r['common']}, v RUN {r['run']}; vynechane sender {r['missed_tx']}, receiver {r['missed_rx']}")
    print("Vzorkovanie:")
    print(f"  cas vzorky doska 2 - doska 1 (to iste k): {fmt(r['sample_dt_us'], 'us', 1)}")
    print(f"  oneskorenie za mriezkou, doska 1:         {fmt(r['lag_tx_us'], 'us', 1)}")
    print(f"  oneskorenie za mriezkou, doska 2:         {fmt(r['lag_rx_us'], 'us', 1)}")
    print("Synchronizmus polohy (motor 2 - motor 1 v tom istom okamihu):")
    print(f"  cely beh v RUN:  {fmt(r['sync_err_deg'], 'deg')}")
    for k, st in sorted(r["steady"].items()):
        print(f"  {k:30s} {fmt(st, 'deg')}")
    for k, st in sorted(r["segments"].items()):
        if not k.startswith("ustalene"):
            print(f"  {k:30s} {fmt(st, 'deg')}")
    print(f"Rozdiel rychlosti (z polohy, okno 50 ms): {fmt(r['speed_diff_rpm'], 'ot/min')}")


def plot(r, png):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    s = r["series"]
    fig, ax = plt.subplots(3, 1, figsize=(10, 8), sharex=True)
    t = s["t_s"]
    v1 = [float("nan") if v is None else v for v in s["v1"]]
    v2 = [float("nan") if v is None else v for v in s["v2"]]
    ax[0].plot(t, v1, label="motor 1 (doska 1)", lw=1)
    ax[0].plot(t, v2, label="motor 2 (doska 2)", lw=1)
    ax[0].set_ylabel("rychlost [ot/min]")
    ax[0].legend(loc="upper right")
    ax[1].plot(t, s["err"], lw=0.8, color="tab:red")
    ax[1].set_ylabel("motor 2 - motor 1 [deg]")
    ax[1].axhline(0, color="k", lw=0.5)
    ax[2].plot(t, s["dt_us"], lw=0.8, color="tab:gray")
    ax[2].set_ylabel("cas vzorky 2 - 1 [us]")
    ax[2].set_xlabel("cas od zaciatku RUN [s]")
    for a in ax:
        a.grid(alpha=0.3)
    fig.suptitle(f"Synchronizmus pohonov, vzorkovanie {r['period_ms']:.2f} ms: "
                 f"RMS {r['sync_err_deg']['rms']:.2f} deg, max {r['sync_err_deg']['max']:.2f} deg")
    fig.tight_layout()
    fig.savefig(png, dpi=120)
    print(f"graf: {png}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tx_csv", help="zaznam vzoriek sendera (doska 1)")
    p.add_argument("rx_csv", help="zaznam vzoriek receivera (doska 2)")
    p.add_argument("--direction", type=int, default=1, help="receiver.direction (+1 / -1)")
    p.add_argument("--ratio", type=float, default=1.0, help="receiver.ratio")
    p.add_argument("--plot", action="store_true", help="ulozit PNG vedla rx CSV")
    a = p.parse_args()
    r = analyze(a.tx_csv, a.rx_csv, a.direction, a.ratio)
    report(r)
    if a.plot:
        plot(r, os.path.splitext(a.rx_csv)[0] + "_sync.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
