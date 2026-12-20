"""Periodicka slucka s absolutnymi terminmi a statistikou jitteru."""
import gc
import os
import time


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


class PeriodicLoop:
    def __init__(self, period_s: float, spin_s: float = 0.0):
        self._period = int(period_s * 1e9)
        self._spin = int(spin_s * 1e9)
        self._next = time.monotonic_ns()
        self.n = 0
        self.overruns = 0
        self._sum = 0
        self.max_jitter_ns = 0

    def wait(self) -> int:
        """Pocka na dalsi termin, vrati cas v ns (monotonic)."""
        self._next += self._period
        now = time.monotonic_ns()
        if now > self._next + self._period:
            self.overruns += 1
            self._next = now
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
        return {"cycles": self.n, "overruns": self.overruns,
                "mean_jitter_us": (self._sum / self.n / 1e3) if self.n else 0.0,
                "max_jitter_us": self.max_jitter_ns / 1e3}
