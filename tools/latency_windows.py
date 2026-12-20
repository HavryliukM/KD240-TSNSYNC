#!/usr/bin/env python3
"""Latencia paketov dosky 1 -> doska 2 pred pozadovou zatazou, pocas nej a po nej.

Vstup: log receivera (receiver.log_path, stlpce seq, lat_ms, t_ns) a subor so znackami casu (CLOCK_REALTIME
v ns, hodiny dosiek su synchronizovane cez PTP):
    load_start 1797790000000000000
    load_end   1797790030000000000
Kazdy paket sa pocita raz (prvy riadok s danym seq). Stratene pakety = medzery v seq.

Pouzitie (na PC):
    python tools/latency_windows.py rx_ctrl.csv marks.txt [--plot]
"""
import argparse
import csv
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def load(path):
    rows, seen = [], set()
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            seq = int(r["seq"])
            if seq in seen:
                continue
            seen.add(seq)
            rows.append((int(r["t_ns"]), seq, float(r["lat_ms"])))
    return rows


def marks(path):
    m = {}
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 2:
                m[p[0]] = int(p[1])
    return m["load_start"], m["load_end"]


def pct(xs, q):
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def stats(rows):
    if not rows:
        return None
    lat = [r[2] for r in rows]
    seqs = [r[1] for r in rows]
    lost = (max(seqs) - min(seqs) + 1) - len(seqs)
    return {"n": len(lat), "lost": lost, "min": min(lat), "med": pct(lat, 0.5), "p99": pct(lat, 0.99),
            "p999": pct(lat, 0.999), "max": max(lat), "over1ms": sum(1 for x in lat if x > 1.0)}


def windows(rows, t_start, t_end, settle_s=1.0):
    """Okna: pred zatazou, pocas (bez prvej a poslednej sekundy), po zatazi (od 1 s po konci)."""
    g = int(settle_s * 1e9)
    return {
        "pred": [r for r in rows if r[0] < t_start],
        "pocas": [r for r in rows if t_start + g <= r[0] < t_end - g],
        "po": [r for r in rows if r[0] >= t_end + g],
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ctrl_csv")
    ap.add_argument("marks")
    ap.add_argument("--plot", action="store_true")
    a = ap.parse_args()
    rows = load(a.ctrl_csv)
    t_start, t_end = marks(a.marks)
    print(f"{a.ctrl_csv}: paketov {len(rows)}, zataz {(t_end - t_start) / 1e9:.1f} s")
    print("okno    n      stratene  min    median  p99    p99.9  max [ms]  nad 1 ms")
    for name, w in windows(rows, t_start, t_end).items():
        s = stats(w)
        if s is None:
            print(f"{name:6s} -")
            continue
        print(f"{name:6s} {s['n']:6d} {s['lost']:6d}    {s['min']:.3f}  {s['med']:.3f}   {s['p99']:.3f}  "
              f"{s['p999']:.3f}  {s['max']:.3f}  {s['over1ms']}")
    if a.plot:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        t0 = rows[0][0]
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.plot([(r[0] - t0) / 1e9 for r in rows], [r[2] for r in rows], ".", ms=2, color="tab:blue")
        ax.axvspan((t_start - t0) / 1e9, (t_end - t0) / 1e9, color="tab:orange", alpha=0.15, label="pozadova zataz")
        ax.set_xlabel("cas [s]")
        ax.set_ylabel("jednosmerne oneskorenie [ms]")
        ax.set_yscale("log")
        ax.grid(True, which="both", alpha=0.3)
        ax.legend(loc="upper right")
        ax.set_title(os.path.basename(a.ctrl_csv))
        fig.tight_layout()
        out = os.path.splitext(a.ctrl_csv)[0] + "_lat.png"
        fig.savefig(out, dpi=120)
        print(f"graf: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
