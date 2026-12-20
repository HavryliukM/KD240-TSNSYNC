"""Periodicka slucka s absolutnymi terminmi a statistikou jitteru, zaznam vzoriek."""
import csv
import gc
import os
import time
from array import array


# Na KD240 su vsetky prerusenia TSN (ep_mcdma_*) na jadre 0. Proces so SCHED_FIFO 50, ktory na nom
# bezi dlhsie (napr. zapis CSV na konci behu), zdrzi dorucenie casovej znacky odoslaneho ramca a ptp4l
# hlasi "timed out while polling for tx timestamp" (20. 12. 2026: 3 s zataze jadra 0 -> 2 vypadky,
# jadra 1 az 3 -> ziadny).
TSN_IRQ_CPU = 0


def rt_cpus(cpus) -> set:
    """Jadra pre RT proces: vsetky okrem jadra s preruseniami TSN, ak nejake ostane."""
    rest = set(cpus) - {TSN_IRQ_CPU}
    return rest or set(cpus)


def try_realtime(priority: int = 50) -> bool:
    """Skusi SCHED_FIFO (vyzaduje root) a presunie proces mimo jadra TSN. Vrati True ak sa podarilo.

    Volat pred vytvorenim vlakien: nove vlakna zdedia prioritu aj jadra.
    """
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(priority))
    except (PermissionError, AttributeError, OSError):
        return False
    try:
        os.sched_setaffinity(0, rt_cpus(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    return True


def freeze_gc() -> None:
    """Vypne cyklicky garbage collector pred RT sluckou.

    Uplny zber (generacia 2) prechadza vsetky sledovane objekty a cely ten cas drzi GIL, takze stoja
    obe vlakna procesu. Na KD240 trva asi 30 ms a receiver sa pri nom raz za niekolko minut zasekol
    o 50 ms (20. 12. 2026). Objekty z importov a nastavenia presunie do permanentnej generacie
    a zber vypne; slucka cykly nevytvara, pamat uvolnuje pocitanie referencii.
    """
    gc.collect()
    gc.freeze()
    gc.disable()


def sampling(rate_hz: float, sample_hz: float, phase_ms: float = 0.0):
    """Pocet vzoriek na jeden cyklus riadenia a posun riadenia vo vzorkach.

    sample_hz = 0 znamena vzorkovat len s riadenim (1 vzorka na cyklus, bez posunu).
    """
    if not sample_hz:
        return 1, 0
    div = round(float(sample_hz) / float(rate_hz))
    if div < 1 or abs(div * float(rate_hz) - float(sample_hz)) > 1e-6 * float(sample_hz):
        raise ValueError(f"sample_hz {sample_hz} musi byt celym nasobkom rate_hz {rate_hz}")
    phase = round(float(phase_ms) * 1e-3 * float(sample_hz)) % div
    return div, phase


REALIGN_CHECK = 64     # po kolkych terminoch sa kontroluje skok CLOCK_REALTIME


class PeriodicLoop:
    """Periodicka slucka s absolutnymi terminmi.

    k je poradove cislo terminu. So sync_clock su terminy na mriezke CLOCK_REALTIME: termin k je v case
    k * perioda. Pri hodinach zosynchronizovanych cez PTP tak obe dosky vzorkuju v tych istych okamihoch
    a vzorky s rovnakym k sa daju priamo porovnat. Terminy sa planuju v CLOCK_MONOTONIC, ktory jadro
    doladuje rovnakou frekvenciou ako CLOCK_REALTIME; mriezku rozbije len skok realneho casu. Skok (napr.
    phc2sys pri prvej synchronizacii posunie cas dosky 2 bez internetu o desiatky sekund) slucka zisti
    kazdych REALIGN_CHECK terminov a mriezku znova zarovna (realigns). 21. 12. 2026 receiver spusteny pri
    starte dosky pred synchronizaciou vzorkoval 77 s mimo mriezky dosky 1 a dashboard nemal jeho vzorky.
    Pri vynechanych terminoch slucka preskoci na dalsi termin mriezky (k narastie o pocet vynechanych).
    """

    def __init__(self, period_s: float, spin_s: float = 0.0, sync_clock: bool = False):
        self._period = int(round(period_s * 1e9))
        self._spin = int(spin_s * 1e9)
        now = time.monotonic_ns()
        self._next = now
        self.k = 0
        self._sync = bool(sync_clock)
        self._chk = 0
        self._off = 0
        self.realigns = 0
        if sync_clock:
            off = time.time_ns() - time.monotonic_ns()      # CLOCK_REALTIME - CLOCK_MONOTONIC
            self._off = off
            self.k = (now + off) // self._period            # prvy wait() pocka na termin k + 1
            self._next = self.k * self._period - off
        self.n = 0
        self.overruns = 0
        self._sum = 0
        self.max_jitter_ns = 0

    @property
    def period_ns(self) -> int:
        return self._period

    def lag_us(self, t_real_ns: int) -> float:
        """Oneskorenie skutocneho okamihu vzorky (CLOCK_REALTIME) za terminom k na mriezke [us].

        Ma zmysel len so sync_clock; rozdiel tejto hodnoty medzi doskami pre to iste k je casovy
        posun vzoriek (pri PTP hodinach).
        """
        return (t_real_ns - self.k * self._period) / 1e3

    def wait(self) -> int:
        """Pocka na dalsi termin, vrati cas v ns (monotonic)."""
        if self._sync:
            self._chk += 1
            if self._chk >= REALIGN_CHECK:
                self._chk = 0
                off = time.time_ns() - time.monotonic_ns()
                if abs(off - self._off) > self._period // 2:     # skok realneho casu: nova mriezka
                    self._off = off
                    self.k = (time.monotonic_ns() + off) // self._period
                    self._next = self.k * self._period - off
                    self.realigns += 1
        self._next += self._period
        self.k += 1
        now = time.monotonic_ns()
        if now > self._next + self._period:
            missed = (now - self._next) // self._period
            self._next += missed * self._period
            self.k += missed
            self.overruns += 1
        remaining = self._next - now
        if remaining > self._spin:
            time.sleep((remaining - self._spin) / 1e9)
        if self._spin:
            while time.monotonic_ns() < self._next:
                pass
        t = time.monotonic_ns()
        j = max(0, t - self._next)
        self.n += 1
        self._sum += j
        if j > self.max_jitter_ns:
            self.max_jitter_ns = j
        return t

    def stats(self) -> dict:
        return {"cycles": self.n, "overruns": self.overruns, "realigns": self.realigns,
                "mean_jitter_us": (self._sum / self.n / 1e3) if self.n else 0.0,
                "max_jitter_us": self.max_jitter_ns / 1e3}


class SampleLog:
    """Zaznam vzoriek po stlpcoch do vopred alokovanych blokov.

    Bloky su polia (array), takze ich GC neprechadza a pri raste sa nekopiruje cely zaznam
    (pri 2 kHz by realokacia velkeho pola zdrzala slucku). Novy blok ma CHUNK riadkov.
    columns: [(nazov, typecode)], typecode 'q' (int64), 'd' (double), 'b' (int8).
    """

    CHUNK = 8192

    def __init__(self, columns):
        self.names = [n for n, _ in columns]
        self._codes = [c for _, c in columns]
        self._chunks = []
        self._cur = None
        self._i = self.CHUNK
        self.n = 0

    def add(self, *values):
        if self._i == self.CHUNK:
            self._cur = [array(c, [0]) * self.CHUNK for c in self._codes]
            self._chunks.append(self._cur)
            self._i = 0
        i = self._i
        for a, v in zip(self._cur, values):
            a[i] = v
        self._i = i + 1
        self.n += 1

    def rows(self):
        last = len(self._chunks) - 1
        for ci, ch in enumerate(self._chunks):
            for i in range(self.CHUNK if ci < last else self._i):
                yield tuple(a[i] for a in ch)

    def write_csv(self, path):
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(self.names)
            w.writerows(self.rows())
