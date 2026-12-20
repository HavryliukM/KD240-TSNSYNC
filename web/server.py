#!/usr/bin/env python3
"""Webovy dashboard: ovladanie pohonu a zivy osciloskop synchronizacie dvoch dosiek.

Dashboard nema vlastne riadiace slucky. Spusta ten isty sender ako prikazovy riadok
(python3 -m kd240sync sender, podproces s prikazmi na stdin a watchdogom) a zobrazuje telemetriu,
ktoru sender aj receiver posielaju po UDP (kd240sync/telemetry.py).

Rezimy:
  board  na doske 1: sender so skutocnym motorom (--rt); receiver bezi na doske 2 zvlast
         (scripts/run_dashboard_receiver.sh) a posiela telemetriu na dosku 1
  demo   na PC: sender aj receiver so simulovanymi motormi na localhost

Pouzitie:
  python -m web.server --mode demo                                   # PC, http://127.0.0.1:8080
  sudo ... python3 -m web.server --mode board --host 100.x.y.z       # scripts/run_dashboard.sh

Bezpecnost: pristup chrani nahodny token (subor --token-file, prava 600). Adresa s tokenom
sa vypise pri starte; prehliadac ho vymeni za cookie HttpOnly, SameSite=Strict. POST musi mat
JSON a Origin zhodny s Host. Bez TLS: pouzivaj len v dovery hodnej sieti (Tailscale je sifrovany)
alebo cez SSH tunel. Server na doske bezi ako root (kniznica motora a SCHED_FIFO pre sender).
"""
import argparse
import collections
import hmac
import json
import math
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from kd240sync import config, telemetry, tuning  # noqa: E402
from kd240sync.sender import RAMP_JERK_PER_ACCEL, RAMP_LIMITS  # noqa: E402
from web.hub import COLUMNS, STATE_NAMES, Hub  # noqa: E402

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_FILES = {"app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8",
                "index.html": "text/html; charset=utf-8"}
COOKIE = "kd240_auth"
TICK_S = 0.05
TEL_TIMEOUT_S = 1.5
MAX_BODY = 1024
FAIL_DELAY_S = 0.5
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def now_str():
    return time.strftime("%H:%M:%S")


class Events:
    """Zaznam udalosti pre prehliadac (najnovsie posledne)."""

    def __init__(self, maxlen=300):
        self.lock = threading.Lock()
        self.items = collections.deque(maxlen=maxlen)
        self.next_id = 1

    def add(self, level, text):
        with self.lock:
            self.items.append({"id": self.next_id, "t": now_str(), "level": level, "text": str(text)[:300]})
            self.next_id += 1
        print(f"[{level}] {text}", flush=True)

    def since(self, last_id):
        with self.lock:
            return [e for e in self.items if e["id"] > last_id]


class ManagedProc:
    """Podproces kd240sync (sender alebo receiver v deme) s prikazmi na stdin a citanim vystupu."""

    def __init__(self, name, cmd, events, ping_s=0.0, on_line=None):
        self.name, self.cmd, self.events = name, cmd, events
        self.ping_s = ping_s
        self.on_line = on_line
        self.lock = threading.Lock()
        self.proc = None
        self.stopping = False
        self.last_lines = collections.deque(maxlen=12)

    def alive(self):
        p = self.proc
        return p is not None and p.poll() is None

    def start(self):
        with self.lock:
            if self.alive():
                return False
            self.stopping = False
            self.last_lines.clear()
            self.proc = subprocess.Popen(
                self.cmd, cwd=PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1, encoding="utf-8", errors="replace")
            p = self.proc
        threading.Thread(target=self._reader, args=(p,), daemon=True).start()
        if self.ping_s:
            threading.Thread(target=self._pinger, args=(p,), daemon=True).start()
        return True

    def send(self, line):
        p = self.proc
        if p is None or p.poll() is not None:
            return False
        try:
            with self.lock:
                p.stdin.write(line + "\n")
                p.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def stop(self, wait=True):
        """quit -> (2 s) SIGTERM -> (3 s) SIGKILL. Sender pri quit aj SIGTERM zastavi motor sam."""
        p = self.proc
        if p is None or p.poll() is not None:
            return
        self.stopping = True
        self.send("quit")
        if not wait:
            threading.Thread(target=self._finish_stop, args=(p,), daemon=True).start()
            return
        self._finish_stop(p)

    def _finish_stop(self, p):
        try:
            p.wait(2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        self.events.add("warn", f"{self.name}: neodpovedá na quit, posielam SIGTERM")
        p.terminate()
        try:
            p.wait(3.0)
            return
        except subprocess.TimeoutExpired:
            pass
        p.kill()
        self.events.add("critical", f"{self.name}: proces bol ukončený násilne, motor sa nemusel zastaviť. "
                                    "Skontroluj motor, v prípade potreby vypni 24 V.")

    def _pinger(self, p):
        while p.poll() is None:
            if not self.send("ping"):
                return
            time.sleep(self.ping_s)

    def _reader(self, p):
        for line in p.stdout:
            line = line.rstrip()
            if not line:
                continue
            self.last_lines.append(line)
            if self.on_line:
                self.on_line(line)
        code = p.wait()
        if code not in (0, None) and not self.stopping:
            tail = " | ".join(list(self.last_lines)[-3:])
            self.events.add("critical", f"{self.name}: proces skončil s kódom {code}: {tail}")


class TelemetryServer(threading.Thread):
    """Prijima telemetriu (UDP) od sendera a receivera a posiela prikazy receiveru."""

    def __init__(self, dash, bind, port, allowed):
        super().__init__(daemon=True)
        self.dash = dash
        self.allowed = set(allowed)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind, port))
        self.sock.settimeout(0.5)
        self.rx_addr = None
        self.bad = 0
        self.running = True

    def run(self):
        while self.running:
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if not self.running:
                    return
                continue
            if addr[0] not in self.allowed:
                self.bad += 1
                continue
            try:
                msg = telemetry.decode(data)
            except telemetry.TelemetryError:
                self.bad += 1
                continue
            if msg[0] == "batch":
                src, recs = msg[1], msg[2]
                if src == telemetry.SRC_RX:
                    self.rx_addr = addr
                self.dash.on_batch(src, recs)
            else:
                st = msg[1]
                if st.get("src") == "rx":
                    self.rx_addr = addr
                self.dash.on_status(st)

    def command(self, cmd):
        addr = self.rx_addr
        if addr is None:
            return False
        try:
            self.sock.sendto(cmd.encode("ascii"), addr)
            return True
        except OSError:
            return False

    def close(self):
        self.running = False
        self.sock.close()


class Dashboard:
    def __init__(self, args):
        self.mode = args.mode
        self.events = Events()
        self.cfg_tx = config.load(args.config_tx)
        sc = self.cfg_tx.sender
        self.max_rpm = float(sc.max_rpm)
        self.ramp = float(sc.ramp_rpm_s)                # rozbeh: zmena z dashboardu plati aj pri dalsom zapnuti
        self.ramp_jerk = float(sc.ramp_jerk_rpm_s2)
        self.hub = Hub(seconds=30.0, sample_hz=float(sc.sample_hz) or float(sc.rate_hz))
        self.lock = threading.Lock()
        self.tx_status, self.tx_seen = {}, 0.0
        self.rx_status, self.rx_seen = {}, 0.0
        self.tx_state_prev = self.rx_state_prev = None
        self.rx_catch_prev = False
        self.rpm_cmd = 0.0
        # Poistka operatora: bez ziadnej prihlasenej poziadavky (prehliadac posiela /api/ping kazde 2 s)
        # dlhsie nez operator_timeout s sa pohon vypne ako pri STOP. 21. 12. 2026 PC stratilo siet pocas
        # merania a pohon by inak bezal dalej na poslednej rychlosti. 0 = vypnute.
        self.op_timeout = float(getattr(args, "operator_timeout", 15.0))
        self.last_op = time.monotonic()
        tel_target = f"127.0.0.1:{args.tel_port}"
        allowed = {"127.0.0.1"}
        if self.mode == "board":
            allowed.add(str(self.cfg_tx.network.peer_ip))
        self.tel = TelemetryServer(self, "0.0.0.0" if self.mode == "board" else "127.0.0.1",
                                   args.tel_port, allowed)

        py = sys.executable
        common = ["--set", 'sender.log_path=""', "--set", 'sender.sample_log_path=""',
                  "--set", f'sender.telemetry_addr="{tel_target}"']
        tx_cmd = [py, "-u", "-m", "kd240sync", "sender", "--config", args.config_tx,
                  "--watchdog", "1.5"] + common
        if self.mode == "board":
            tx_cmd.append("--rt")
            ts = shutil.which("taskset")
            if ts and hasattr(os, "sched_getaffinity"):
                tx_cmd = [ts, "-c", f"0-{os.cpu_count() - 1}"] + tx_cmd    # server je na jadre 0, sender nie
        self.tx_cmd = tx_cmd
        # doladenie sendera z dashboardu: plati pre beziaci sender a posiela sa aj pri dalsom zapnuti
        # (--set speed_pi.kluc=hodnota), kym sa nevrati na hodnoty z konfiguracie
        self.tx_overrides = {}
        self.tx_tune_msg = ""
        self.rx_tune_n = None
        self.sender = ManagedProc("Doska 1 (sender)", tx_cmd, self.events, ping_s=0.3,
                                  on_line=self._sender_line)
        self.receiver = None
        if self.mode == "demo":
            rx_cmd = [py, "-u", "-m", "kd240sync", "receiver", "--config", args.config_rx, "--eof-stop",
                      "--set", 'receiver.log_path=""', "--set", 'receiver.sample_log_path=""',
                      "--set", f'receiver.telemetry_addr="{tel_target}"']
            self.receiver = ManagedProc("Doska 2 (receiver, simulacia)", rx_cmd, self.events,
                                        on_line=self._receiver_line)

        self.cond = threading.Condition()
        self.msgs = collections.deque(maxlen=40)
        self.msg_seq = 0
        self.ev_last = 0
        self.running = True

    # --- zivotny cyklus ----------------------------------------------------------------------
    def start(self):
        self.tel.start()
        if self.receiver:
            self.receiver.start()
        threading.Thread(target=self._ticker, daemon=True).start()
        self.events.add("info", "Dashboard spustený, režim " + ("doska (reálne motory)" if self.mode == "board" else "demo (simulácia)"))

    def shutdown(self):
        self.running = False
        self.sender.stop(wait=True)
        if self.receiver:
            self.receiver.stop(wait=True)
        self.tel.close()

    # --- vstup z telemetrie ------------------------------------------------------------------
    def on_batch(self, src, recs):
        self.hub.add_batch(src, recs)

    def on_status(self, st):
        now = time.monotonic()
        with self.lock:
            if st.get("src") == "tx":
                self.tx_status, self.tx_seen = st, now
                self.hub.set_sample_hz(st.get("sample_hz") or st.get("rate_hz"))
            elif st.get("src") == "rx":
                self.rx_status, self.rx_seen = st, now
                self.hub.set_gain(st.get("g"))

    def _sender_line(self, line):
        if "seq=" in line or line.startswith("statistiky") or line.startswith("sender: prikazy"):
            return
        if "FAULT" in line:
            return                                  # porucha ide do udalosti zo stavu telemetrie
        line = line.replace("[sender] ", "")
        if line.startswith("doladenie:"):
            msg = line[len("doladenie:"):].strip()
            with self.lock:
                self.tx_tune_msg = msg
            self.events.add("warn" if msg.startswith("chyba") else "info", "Doska 1: doladenie " + msg)
            return
        if "Traceback" in line or "Error" in line:
            self.events.add("critical", "Doska 1: " + line)
        elif "[safety]" in line or "obmedzena" in line or "pozor" in line or "nepodarilo" in line:
            self.events.add("warn", "Doska 1: " + line)
        elif line.startswith("realtime") or line.startswith("[sender]"):
            self.events.add("info", "Doska 1: " + line)

    def _receiver_line(self, line):
        if "Traceback" in line or "Error" in line:
            self.events.add("critical", "Doska 2: " + line)
        elif "[safety]" in line:
            self.events.add("warn", "Doska 2: " + line)

    # --- prikazy -----------------------------------------------------------------------------
    def enable(self, on):
        if on:
            if self.sender.alive():
                return True, "už beží"
            self.rpm_cmd = 0.0
            sets = []
            for k, v in sorted(self.tx_overrides.items()):
                sets += ["--set", f"speed_pi.{k}={v!r}"]
            sets += ["--set", f"sender.ramp_rpm_s={self.ramp!r}", "--set", f"sender.ramp_jerk_rpm_s2={self.ramp_jerk!r}"]
            self.sender.cmd = self.tx_cmd + sets
            self.sender.start()
            self.events.add("info", "Doska 1: zapínam pohon")
            return True, "zapína sa"
        if not self.sender.alive():
            return True, "už je vypnutý"
        self.sender.stop(wait=False)
        self.events.add("info", "Doska 1: vypínam pohon, motor sa uvoľní")
        return True, "vypina sa"

    def operator_seen(self):
        self.last_op = time.monotonic()

    def _operator_watchdog(self):
        if self.op_timeout <= 0 or not self.sender.alive() or self.sender.stopping:
            return
        gone = time.monotonic() - self.last_op
        if gone > self.op_timeout:
            self.sender.stop(wait=False)
            sent = self.tel.command("disable")
            self.events.add("critical", f"Žiadne spojenie s ovládaním {gone:.0f} s: pohon dosky 1 vypnutý"
                            + (", motor dosky 2 uvoľnený" if sent else ""))

    def estop(self):
        self.sender.stop(wait=False)
        sent = self.tel.command("disable")
        self.events.add("critical", "STOP: pohon dosky 1 vypnutý" + (", motor dosky 2 uvoľnený" if sent else ""))
        return True, "stop"

    def setpoint(self, rpm):
        if not self.sender.alive():
            return False, "Pohon je vypnutý, najprv ho zapni."
        rpm = max(-self.max_rpm, min(self.max_rpm, rpm))
        if not self.sender.send(f"rpm {rpm:g}"):
            return False, "Sender neprijal príkaz."
        self.rpm_cmd = rpm
        self.events.add("info", f"Žiadaná rýchlosť {rpm:g} ot/min")
        return True, rpm

    def set_ramp(self, rpm_s):
        """Rozbeh pri zmene rychlosti [rpm/s]; jerk (S-krivka) = RAMP_JERK_PER_ACCEL * zrychlenie."""
        lo, hi = RAMP_LIMITS
        if not lo <= rpm_s <= hi:
            return False, f"Rozbeh musí byť {lo:g} až {hi:g} ot/min/s."
        self.ramp, self.ramp_jerk = float(rpm_s), RAMP_JERK_PER_ACCEL * float(rpm_s)
        if self.sender.alive() and not self.sender.send(f"ramp {self.ramp!r} {self.ramp_jerk!r}"):
            return False, "Sender neprijal príkaz."
        self.events.add("info", f"Rozbeh {self.ramp:g} ot/min/s (S-krivka)")
        return True, self.ramp

    def rx_command(self, cmd):
        if cmd not in ("reset", "enable", "disable"):
            return False, "Neznámy príkaz."
        if not self.tel.command(cmd):
            return False, "Doska 2 neposiela telemetriu, príkaz sa nedá doručiť."
        text = {"reset": "reset poruchy", "enable": "zapnúť sledovanie", "disable": "uvoľniť motor 2"}[cmd]
        self.events.add("info", f"Doska 2: {text}")
        return True, cmd

    def tune(self, board, values, defaults):
        """Doladenie zosilneni. board 1 = PI rychlosti sendera, 2 = PD polohy receivera.
        values = {kluc: hodnota} (kluce ako v TOML), overene uz tu aj znova v procese."""
        table = tuning.TX_GAINS if board == 1 else tuning.RX_GAINS
        if not defaults:
            if not values or len(values) > len(table):
                return False, "Žiadne hodnoty na zmenu."
            for k, v in values.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                    return False, f"{k}: hodnota musí byť konečné číslo."
                try:
                    tuning._check(table, k, float(v))
                except tuning.TuneError as e:
                    return False, str(e)
        cmds = ["defaults"] if defaults else [f"set {k} {float(v)!r}" for k, v in values.items()]
        if board == 1:
            if defaults:
                self.tx_overrides.clear()
            else:
                self.tx_overrides.update({k: float(v) for k, v in values.items()})
            if self.sender.alive():
                for c in cmds:
                    self.sender.send(c)
                return True, "odoslané do dosky 1"
            self.events.add("info", "Doska 1: doladenie sa použije pri zapnutí pohonu ("
                            + ("hodnoty z konfigurácie" if defaults else
                               ", ".join(f"{k} = {float(v):g}" for k, v in values.items())) + ")")
            return True, "uložené pre ďalšie zapnutie"
        for c in cmds:
            if not self.tel.command(c):
                return False, "Doska 2 neposiela telemetriu, príkaz sa nedá doručiť."
        return True, "odoslané do dosky 2"

    def _tx_gains(self, tx, alive):
        if alive and tx.get("gains"):
            return tx["gains"]
        sp = self.cfg_tx.speed_pi
        g = {k: float(sp[k]) for k in tuning.TX_GAINS}
        g.update(self.tx_overrides)
        return g

    # --- stav --------------------------------------------------------------------------------
    def status(self, track=False):
        """track: zapisuj zmeny stavu do udalosti (len ticker, aby sa udalosti neopakovali)."""
        now = time.monotonic()
        with self.lock:
            tx, rx = dict(self.tx_status), dict(self.rx_status)
            tx_age, rx_age = now - self.tx_seen, now - self.rx_seen
        alive = self.sender.alive()
        if not alive:
            tx_state = "FAULT" if tx.get("state") == "FAULT" and tx_age < 30 else "OFF"
        elif self.sender.stopping:
            tx_state = "STOPPING"
        elif tx_age < TEL_TIMEOUT_S and tx.get("state") == "RUN":
            tx_state = "RUN"
        else:
            tx_state = "STARTING"
        rx_state = rx.get("state", "OFFLINE") if rx_age < TEL_TIMEOUT_S else "OFFLINE"
        if track:
            self._transitions(tx_state, tx, rx_state, rx)
        tx_limits = {k: [lo, hi] for k, (_, lo, hi) in tuning.TX_GAINS.items()}
        tx_tunable = str(self.cfg_tx.sender.mode) == "voltage_pi"
        return {
            "mode": self.mode,
            "limits": {"max_rpm": self.max_rpm, "ramp_rpm_s": self.ramp, "ramp_jerk_rpm_s2": self.ramp_jerk,
                       "ramp_range": list(RAMP_LIMITS)},
            "tx": {"state": tx_state, "fault": tx.get("fault", ""), "rpm_set": tx.get("rpm_set", 0.0) if alive else 0.0,
                   "rpm_ref": tx.get("rpm_ref"), "overruns": tx.get("overruns"), "idle": bool(tx.get("idle")),
                   "u_limit": float(self.cfg_tx.speed_pi.voltage_limit_v) if tx_tunable else None,
                   "max_jitter_us": tx.get("max_jitter_us"), "rate_hz": tx.get("rate_hz"),
                   "sample_hz": tx.get("sample_hz"), "ctrl": tx.get("mode"),
                   "gains": self._tx_gains(tx, alive) if tx_tunable else {},
                   "gain_limits": tx_limits if tx_tunable else {},
                   "overrides": dict(self.tx_overrides), "tune_msg": self.tx_tune_msg},
            "rx": {"state": rx_state, "fault": rx.get("fault", ""), "rx": rx.get("rx"), "lost": rx.get("lost"),
                   "reordered": rx.get("reordered"), "overruns": rx.get("overruns"),
                   "max_jitter_us": rx.get("max_jitter_us"), "rate_hz": rx.get("rate_hz"),
                   "max_error_deg": rx.get("max_error_deg"), "ctrl": rx.get("mode"), "g": rx.get("g"),
                   "restarts": rx.get("restarts"), "catching": bool(rx.get("catching")),
                   "holding": bool(rx.get("holding")), "u_limit": rx.get("u_limit"),
                   "gains": (rx.get("gains") or {}) if rx_state != "OFFLINE" else {},
                   "gain_limits": rx.get("gain_limits") or {}, "tune_msg": rx.get("tune_msg", "")},
        }

    def _transitions(self, tx_state, tx, rx_state, rx):
        if tx_state != self.tx_state_prev:
            if tx_state == "RUN":
                self.events.add("good", "Doska 1: pohon beží")
            elif tx_state == "FAULT":
                self.events.add("critical", "Doska 1: porucha: " + (tx.get("fault") or "neznáma"))
            elif tx_state == "OFF" and self.tx_state_prev not in (None, "OFF"):
                self.events.add("info", "Doska 1: pohon vypnutý")
            self.tx_state_prev = tx_state
        if rx_state != self.rx_state_prev:
            msg = {"RUN": ("good", "Doska 2: sleduje motor 1"),
                   "WAIT": ("info", "Doska 2: čaká na pakety, motor 2 je uvoľnený"),
                   "OFF": ("info", "Doska 2: sledovanie vypnuté, motor 2 je uvoľnený"),
                   "FAULT": ("critical", "Doska 2: porucha: " + (rx.get("fault") or "neznáma")),
                   "OFFLINE": ("warn", "Doska 2: neposiela telemetriu")}.get(rx_state)
            if msg and not (rx_state == "OFFLINE" and self.rx_state_prev is None):
                self.events.add(*msg)
            self.rx_state_prev = rx_state
        c = bool(rx.get("catching")) and rx_state == "RUN"
        if c != self.rx_catch_prev:
            if c:
                self.events.add("info", "Doska 2: dobieha motor 1 (chyba obmedzená, zarovnanie sa posúva)")
            elif self.rx_catch_prev and rx_state == "RUN":
                self.events.add("good", "Doska 2: dobehla motor 1, sleduje polohu")
            self.rx_catch_prev = c
        n = rx.get("tune_n")
        if n is not None and n != self.rx_tune_n:
            if self.rx_tune_n is not None and n > self.rx_tune_n and rx.get("tune_msg"):
                m = rx["tune_msg"]
                self.events.add("warn" if "chyba" in m else "info", "Doska 2: doladenie " + m)
            self.rx_tune_n = n

    # --- vysielanie do prehliadacov ----------------------------------------------------------
    def _ticker(self):
        while self.running:
            t0 = time.monotonic()
            try:
                self._operator_watchdog()
                self.hub.advance()
                data = self.hub.take_live()
                st = self.status(track=True)
                ev = self.events.since(self.ev_last)
                if ev:
                    self.ev_last = ev[-1]["id"]
                msg = json.dumps({"data": data, "status": st, "events": ev}, separators=(",", ":"),
                                 allow_nan=False).encode()
                with self.cond:
                    self.msg_seq += 1
                    self.msgs.append((self.msg_seq, msg))
                    self.cond.notify_all()
            except Exception as e:      # ticker nesmie spadnut, inak prehliadac stratil obraz
                print(f"[ticker] chyba: {e!r}", flush=True)
            time.sleep(max(0.0, TICK_S - (time.monotonic() - t0)))

    def initial_message(self):
        return json.dumps({"hello": True, "status": self.status(), "events": self.events.since(0),
                           "columns": list(COLUMNS), "states": STATE_NAMES},
                          separators=(",", ":"), allow_nan=False).encode()


# --- HTTP ---------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "kd240dash/2"
    protocol_version = "HTTP/1.1"

    @property
    def dash(self) -> Dashboard:
        return self.server.dash

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "/api/stream" in msg or "/static/" in msg:
            return
        # token z URL sa nesmie dostat do logu
        sys.stderr.write(f"{self.address_string()} {msg.split('?')[0]}\n")

    # autentifikacia
    def _authed(self):
        token = self.server.token
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, val = part.strip().partition("=")
            if name == COOKIE:
                if hmac.compare_digest(val.encode(), token.encode()):
                    return True
                time.sleep(FAIL_DELAY_S)       # spomalenie hadania tokenu
        return False

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return origin.split("://", 1)[-1] == self.headers.get("Host", "")

    def _headers(self, status, ctype, length=None, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, status, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, allow_nan=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self._headers(status, ctype, len(body), {"Cache-Control": "no-store", **(extra or {})})
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if path == "/" and "token" in parse_qs(url.query):
            tok = parse_qs(url.query)["token"][0]
            if hmac.compare_digest(tok.encode(), self.server.token.encode()):
                cookie = f"{COOKIE}={self.server.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000"
                self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
            else:
                time.sleep(FAIL_DELAY_S)
                self._send(403, LOCKED_PAGE, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "text/plain")
            return
        if not self._authed():
            if path == "/":
                self._send(401, LOCKED_PAGE, "text/html; charset=utf-8")
            else:
                self._send(401, {"ok": False, "error": "chyba prihlasenie"})
            return
        getattr(self.dash, "operator_seen", lambda: None)()
        if path == "/":
            self._static("index.html")
        elif path.startswith("/static/"):
            self._static(path[len("/static/"):])
        elif path == "/api/stream":
            self._stream()
        elif path == "/api/status":
            self._send(200, self.dash.status())
        elif path == "/api/ping":
            self._send(200, {"ok": True})
        elif path in ("/api/capture", "/api/capture.csv"):
            try:
                s = float(parse_qs(url.query).get("s", ["10"])[0])
            except ValueError:
                s = 10.0
            s = s if math.isfinite(s) else 10.0
            cap = self.dash.hub.capture(max(0.5, min(30.0, s)))
            if path.endswith(".csv"):
                self._send(200, capture_csv(cap), "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="kd240_zaznam_{time.strftime("%Y%m%d_%H%M%S")}.csv"'})
            else:
                self._send(200, cap)
        else:
            self._send(404, {"ok": False, "error": "nenajdene"})

    def _static(self, name):
        ctype = STATIC_FILES.get(name)
        if ctype is None:
            self._send(404, {"ok": False, "error": "nenajdene"})
            return
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            body = f.read()
        self._send(200, body, ctype)

    def _stream(self):
        self.close_connection = True
        self._headers(200, "text/event-stream; charset=utf-8", None,
                      {"Cache-Control": "no-store", "Connection": "close", "X-Accel-Buffering": "no"})
        dash = self.dash
        try:
            self.wfile.write(b"data: " + dash.initial_message() + b"\n\n")
            self.wfile.flush()
            with dash.cond:
                last = dash.msg_seq
            while dash.running:
                with dash.cond:
                    dash.cond.wait_for(lambda: dash.msg_seq > last or not dash.running, timeout=2.0)
                    pending = [(s, m) for s, m in dash.msgs if s > last]
                if not pending:
                    self.wfile.write(b": keepalive\n\n")
                for s, m in pending:
                    self.wfile.write(b"data: " + m + b"\n\n")
                    last = s
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_POST(self):
        if not self._authed():
            self._send(401, {"ok": False, "error": "chyba prihlasenie"})
            return
        if not self._origin_ok():
            self._send(403, {"ok": False, "error": "zly Origin"})
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._send(415, {"ok": False, "error": "ocakava sa application/json"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 <= n <= MAX_BODY:
                raise ValueError("prilis velke telo")
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("telo musi byt objekt")
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "Neplatný JSON."})
            return
        dash = self.dash
        getattr(dash, "operator_seen", lambda: None)()
        path = urlparse(self.path).path
        try:
            if path == "/api/enable":
                ok, res = dash.enable(bool(body.get("on")))
            elif path == "/api/setpoint":
                rpm = body.get("rpm")
                if isinstance(rpm, bool) or not isinstance(rpm, (int, float)) or not math.isfinite(rpm):
                    raise ValueError("rpm musí byť konečné číslo")
                ok, res = dash.setpoint(float(rpm))
            elif path == "/api/ramp":
                v = body.get("rpm_s")
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                    raise ValueError("rpm_s musí byť konečné číslo")
                ok, res = dash.set_ramp(float(v))
            elif path == "/api/estop":
                ok, res = dash.estop()
            elif path == "/api/rx":
                ok, res = dash.rx_command(str(body.get("cmd", "")))
            elif path == "/api/tune":
                board = body.get("board")
                if board not in (1, 2) or isinstance(board, bool):
                    raise ValueError("board musí byť 1 alebo 2")
                values = body.get("set") or {}
                if not isinstance(values, dict):
                    raise ValueError("set musí byť objekt")
                ok, res = dash.tune(board, values, bool(body.get("defaults")))
            else:
                self._send(404, {"ok": False, "error": "nenajdene"})
                return
        except ValueError as e:
            self._send(400, {"ok": False, "error": str(e)})
            return
        self._send(200 if ok else 409, {"ok": ok, "result" if ok else "error": res})


LOCKED_PAGE = """<!doctype html><html lang="sk"><meta charset="utf-8"><title>KD240 TSN Sync</title>
<body style="font-family:system-ui,sans-serif;background:#0b0b0b;color:#efefef;display:grid;place-items:center;height:100vh;margin:0">
<div style="max-width:30rem;line-height:1.5"><h1 style="font-size:1.25rem">Pristup nie je povoleny</h1>
<p>Otvor adresu s tokenom, ktoru vypisal server pri starte (subor s tokenom je na doske).</p></div></body></html>"""


def capture_csv(cap):
    cols = ["t", "k"] + list(COLUMNS)
    names = {"t": "t_s", "k": "k", "wref": "rpm_ref", "w1": "speed1_rpm", "w2": "speed2_rpm", "e": "sync_err_deg",
             "u1": "u1_v", "u2": "u2_v", "skew": "sample_skew_us", "lat": "lat_ms", "st2": "state2"}
    lines = [",".join(names[c] for c in cols)]
    for i in range(len(cap["t"])):
        lines.append(",".join("" if cap[c][i] is None else str(cap[c][i]) for c in cols))
    return ("\n".join(lines) + "\n").encode()


def load_token(path):
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="ascii") as f:
            tok = f.read().strip()
        if len(tok) >= 20:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(tok + "\n")
    return tok


def main(argv=None):
    ap = argparse.ArgumentParser(description="KD240 TSN Sync: webovy dashboard (ovladanie a osciloskop)")
    ap.add_argument("--mode", choices=["board", "demo"], default="demo")
    ap.add_argument("--config-tx", default=None, help="config sendera (predvolene board1.toml / demo_board1.toml)")
    ap.add_argument("--config-rx", default="config/demo_board2.toml", help="config receivera v deme")
    ap.add_argument("--host", default="127.0.0.1", help="adresa HTTP servera (na doske Tailscale IP)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--tel-port", type=int, default=5010, help="UDP port telemetrie")
    ap.add_argument("--token-file", default="~/.kd240sync_dashboard_token")
    ap.add_argument("--operator-timeout", type=float, default=15.0, metavar="S",
                    help="vypni pohon, ak S sekund nepride ziadna poziadavka z prehliadaca (0 = vypnute)")
    args = ap.parse_args(argv)
    if args.config_tx is None:
        args.config_tx = "config/board1.toml" if args.mode == "board" else "config/demo_board1.toml"
    os.chdir(PROJECT_ROOT)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")    # diakritika v udalostiach na konzole Windows
        except (AttributeError, ValueError):
            pass

    if args.mode == "board" and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, {0})     # server mimo jadier RT slucky (sender ide cez taskset na 1 az 3)
        except OSError:
            pass
    token = load_token(args.token_file)
    dash = Dashboard(args)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    httpd.dash = dash
    httpd.token = token
    dash.start()
    print(f"Dashboard: http://{args.host}:{args.port}/  (token je v subore {args.token_file})", flush=True)

    def bye(*_):
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, bye)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        dash.shutdown()
        httpd.server_close()
        print("Dashboard ukonceny, pohon vypnuty", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
