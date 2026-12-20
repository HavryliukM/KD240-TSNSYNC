"""Spojenie telemetrie oboch dosiek podla cisla vzorky k a buffer pre zivy graf a zachytenie.

Sender aj receiver vzorkuju na tej istej mriezke casu (sync_clock, PTP), takze vzorky s rovnakym k
su z toho isteho okamihu. Hub ich spoji do jedneho riadku a vypocita:
    e    = theta2 - d_off - g * theta1      synchronizacna chyba [deg] (len ked doska 2 sleduje, stav RUN)
    skew = lag2 - lag1                      casovy posun vzoriek medzi doskami [us]
Riadky sa uvolnuju s oneskorenim HOLD_S, aby stihli dojst davky z oboch dosiek.

Zivy prud ide do prehliadaca v plnom rozliseni (2 kHz) binarne: kazdy stlpec ako float32 v base64, cisla vzoriek
ako int32 posun od prvej vzorky davky. JSON s tisickami cisel by na doske 1 zbytocne zatazoval jadro 0.
"""
import base64
import math
import threading
from array import array

from kd240sync import telemetry

NAN = float("nan")
# stlpce spojeneho riadku (okrem k)
COLUMNS = ("wref", "w1", "w2", "e", "u1", "u2", "skew", "lat", "st2")
HOLD_S = 0.1
STATE_NAMES = {0: "WAIT", 1: "RUN", 2: "FAULT", 3: "OFF"}


class Ring:
    """Kruhovy buffer stlpcov (array('d')), plne rozlisenie poslednych N vzoriek."""

    def __init__(self, n: int):
        self.n = int(n)
        self.k = array("q", [0]) * self.n
        self.cols = {c: array("d", [NAN]) * self.n for c in COLUMNS}
        self.i = 0
        self.count = 0

    def add(self, k, row):
        i = self.i
        self.k[i] = k
        for c, v in zip(COLUMNS, row):
            self.cols[c][i] = v
        self.i = (i + 1) % self.n
        self.count = min(self.count + 1, self.n)

    def last(self, m: int):
        """Poslednych m riadkov v poradi: (k zoznam, {stlpec: zoznam})."""
        m = max(0, min(int(m), self.count))
        start = (self.i - m) % self.n
        idx = [(start + j) % self.n for j in range(m)]
        return [self.k[j] for j in idx], {c: [a[j] for j in idx] for c, a in self.cols.items()}


class Hub:
    def __init__(self, seconds: float = 30.0, sample_hz: float = 2000.0):
        self.lock = threading.Lock()
        self.sample_hz = float(sample_hz)
        self.ring = Ring(int(seconds * sample_hz))
        self.tx = {}            # k -> zaznam sendera bez k
        self.rx = {}            # k -> zaznam receivera bez k
        self.max_k = None
        self.next_k = None
        self.k0 = None          # k, od ktoreho sa pocita cas t v prehliadaci
        self.g = 1.0
        self.live_k = array("q")
        self.live = {c: array("f") for c in COLUMNS}
        self.rows = 0

    # --- vstup -------------------------------------------------------------------------------
    def add_batch(self, src, records):
        with self.lock:
            d = self.tx if src == telemetry.SRC_TX else self.rx
            for r in records:
                d[r[0]] = r[1:]
            k = records[-1][0] if records else None
            if k is not None and (self.max_k is None or k > self.max_k):
                self.max_k = k

    def set_gain(self, g):
        try:
            g = float(g)
        except (TypeError, ValueError):
            return
        if math.isfinite(g) and g:
            with self.lock:
                self.g = g

    def set_sample_hz(self, hz):
        """Zmena frekvencie vzoriek (iny config) vyprazdni buffer."""
        try:
            hz = float(hz)
        except (TypeError, ValueError):
            return
        if hz > 0 and hz != self.sample_hz:
            with self.lock:
                seconds = self.ring.n / self.sample_hz
                self.sample_hz = hz
                self.ring = Ring(int(seconds * hz))
                self.tx.clear()
                self.rx.clear()
                self.max_k = self.next_k = None

    # --- spajanie ----------------------------------------------------------------------------
    def advance(self):
        """Uvolni hotove riadky do bufferov. Vola sa periodicky (napr. 20 Hz)."""
        with self.lock:
            if self.max_k is None:
                return 0
            hold = int(HOLD_S * self.sample_hz)
            limit = self.max_k - hold
            back = int(2 * self.sample_hz)
            if self.next_k is None or limit - self.next_k > back:
                # prvy beh alebo dlha medzera: zacni najstarsou cakajucou vzorkou, najviac 2 s dozadu
                start = self.next_k if self.next_k is not None else -1
                waiting = [k for d in (self.tx, self.rx) for k in d if k >= start]
                self.next_k = max(limit - back, min(waiting, default=limit))
            if self.k0 is None:
                self.k0 = self.next_k
            g = self.g
            n = 0
            for k in range(self.next_k, limit + 1):
                t1 = self.tx.pop(k, None)
                r2 = self.rx.pop(k, None)
                if t1 is None and r2 is None:
                    continue
                row = merge(t1, r2, g)
                self.ring.add(k, row)
                n += 1
                self.live_k.append(k)
                for c, v in zip(COLUMNS, row):
                    self.live[c].append(v)
            self.next_k = max(self.next_k, limit + 1)
            self.rows += n
            # neskoro dosle vzorky (k < next_k) by v slovnikoch zostali navzdy
            if len(self.tx) > 4 * self.sample_hz or len(self.rx) > 4 * self.sample_hz:
                for d in (self.tx, self.rx):
                    for k in [k for k in d if k < self.next_k]:
                        del d[k]
            return n

    def take_live(self):
        """Nove riadky zivho prudu od posledneho volania alebo None:
        {n, hz, t0 [s od k0], dk: base64 int32 (k - prve k), c: {stlpec: base64 float32, NaN = chyba hodnota}}."""
        with self.lock:
            if not self.live_k:
                return None
            ks = self.live_k
            first = ks[0]
            dk = array("i", (k - first for k in ks))
            out = {"n": len(ks), "hz": self.sample_hz, "t0": round((first - self.k0) / self.sample_hz, 6),
                   "dk": _b64(dk), "c": {c: _b64(self.live[c]) for c in COLUMNS}}
            self.live_k = array("q")
            self.live = {c: array("f") for c in COLUMNS}
            return out

    def capture(self, seconds: float):
        """Plne rozlisenie poslednych 'seconds' sekund pre zachytenie a export CSV."""
        with self.lock:
            m = int(max(0.0, float(seconds)) * self.sample_hz)
            ks, cols = self.ring.last(m)
            dt = 1.0 / self.sample_hz
            k0 = self.k0 or 0
            out = {"sample_hz": self.sample_hz, "t": [round((k - k0) * dt, 4) for k in ks], "k": ks}
            out.update({c: [_r(v) for v in cols[c]] for c in COLUMNS})
            return out


def merge(t1, r2, g):
    """Jeden riadok zo zaznamu sendera t1 a receivera r2 (bez k); chybajuca strana = NaN."""
    if t1 is not None:
        th1, w1, u1, wref, lag1 = t1
    else:
        th1 = w1 = u1 = wref = lag1 = NAN
    if r2 is not None:
        th2, w2, u2, lag2, d_off, lat, st2 = r2
    else:
        th2 = w2 = u2 = lag2 = d_off = lat = NAN
        st2 = NAN
    e = th2 - d_off - g * th1 if (t1 is not None and r2 is not None and st2 == 1) else NAN
    skew = lag2 - lag1 if (t1 is not None and r2 is not None) else NAN
    return (wref, w1, w2, e, u1, u2, skew, lat, st2)


def _b64(a):
    if a.itemsize == 4 and array("i", [1]).tobytes()[0] != 1:     # prehliadac cita little-endian
        a = array(a.typecode, a)
        a.byteswap()
    return base64.b64encode(a.tobytes()).decode("ascii")


def _r(v, nd=4):
    if v != v or v in (math.inf, -math.inf):
        return None
    return round(v, nd)
