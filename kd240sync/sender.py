"""Doska 1: riadi rychlost motora a posiela rozvinuty uhol a rychlost doske 2.

sender.mode = "library": rezim Speed kniznice AMD (4. 11. 2026 trvala odchylka 50 az 80 %, zmeny v tikoch po 0,5 s).
sender.mode = "voltage_pi": vlastny regulator rychlosti cez napatie (controller.SpeedPI, sekcia [speed_pi]).
"""
import csv
import queue
import sys
import threading
import time

from . import cogging, protocol, safety, telemetry, tuning
from .angle import Unwrapper
from .controller import RampLimiter, SpeedPI
from .timing import PeriodicLoop, SampleLog, sampling

# rozbeh nastavitelny z dashboardu (prikaz 'ramp'): zrychlenie [rpm/s] a jerk [rpm/s^2];
# bez jerku v prikaze sa pouzije RAMP_JERK_PER_ACCEL * zrychlenie (plne zrychlenie za 0,25 s)
RAMP_LIMITS = (20.0, 2000.0)
RAMP_JERK_MAX = 20000.0
RAMP_JERK_PER_ACCEL = 4.0

# stlpce zaznamu vzoriek sendera (sample_log_path)
TX_SAMPLE_COLUMNS = [("k", "q"), ("t_ns", "q"), ("theta_deg", "d"), ("speed_rpm", "d"), ("u", "d"),
                     ("rpm_ref", "d"), ("rpm_set", "d")]


def stdin_commands(q: "queue.SimpleQueue", stop_event: threading.Event, eof_stop: bool = False):
    """Cita prikazy z terminalu: 'rpm 500', 'stop', 'quit', 'ping' (watchdog dashboardu),
    'set <kluc> <hodnota>' a 'defaults' (doladenie regulatora, kd240sync/tuning.py),
    'ramp <zrychlenie rpm/s> [<jerk rpm/s^2>]' (rozbeh pri zmene rychlosti, RAMP_LIMITS).

    eof_stop: koniec vstupu (napr. padol dashboard, ktory sender spustil) motor zastavi.
    """
    for line in sys.stdin:
        parts = line.split()
        if not parts:
            continue
        cmd = parts[0].lower()
        if cmd == "rpm" and len(parts) == 2:
            try:
                q.put(("rpm", float(parts[1])))
            except ValueError:
                print("rpm vyzaduje cislo")
        elif cmd == "stop":
            q.put(("rpm", 0.0))
        elif cmd == "ramp" and len(parts) in (2, 3):
            try:
                a = float(parts[1])
                j = float(parts[2]) if len(parts) == 3 else RAMP_JERK_PER_ACCEL * a
            except ValueError:
                print("ramp vyzaduje cisla")
                continue
            if not (RAMP_LIMITS[0] <= a <= RAMP_LIMITS[1] and 0.0 <= j <= RAMP_JERK_MAX):
                print(f"ramp: zrychlenie {RAMP_LIMITS[0]:g} az {RAMP_LIMITS[1]:g} rpm/s, jerk 0 az {RAMP_JERK_MAX:g}")
                continue
            q.put(("ramp", (a, j)))
        elif cmd == "ping":
            q.put(("ping", 0.0))
        elif cmd in ("set", "defaults"):
            q.put(("tune", " ".join(p.lower() for p in parts)))
        elif cmd in ("quit", "exit", "q"):
            stop_event.set()
            return
        else:
            print("prikazy: rpm <cislo> | stop | ramp <rpm/s> [<rpm/s^2>] | set <kluc> <hodnota> | defaults | quit")
    if eof_stop:
        print("[sender] koniec vstupu -> stop", flush=True)
        stop_event.set()


def run(cfg, motor, sock, stop_event, commands=None, quiet=False, watchdog_s=0.0) -> dict:
    """watchdog_s > 0: ak do tolko sekund nepride ziadny prikaz (dashboard posiela 'ping'), motor sa zastavi."""
    sc = cfg.sender
    peer = (cfg.network.peer_ip, int(cfg.network.port))
    period = 1.0 / float(sc.rate_hz)
    div, _ = sampling(sc.rate_hz, sc.sample_hz)      # vzorky na cyklus riadenia; sender riadi vo vzorke k % div == 0
    loop = PeriodicLoop(period / div, float(sc.spin_us) / 1e6, bool(sc.sync_clock))
    slog = SampleLog(TX_SAMPLE_COLUMNS) if sc.sample_log_path else None
    unw = Unwrapper()
    log = []
    rpm_set = 0.0
    ramp = RampLimiter(sc.ramp_rpm_s, jerk_rpm_s2=sc.ramp_jerk_rpm_s2)
    idle_rpm = float(sc.idle_rpm)
    idle = False                    # stoji na nule: vystup 0 V, integrator vynulovany (pozri nizsie)
    mode = str(sc.mode)
    if mode not in ("library", "voltage_pi"):
        raise ValueError(f"neznamy sender.mode: {mode}")
    sp = cfg.speed_pi
    pi = None
    cog = None
    if mode == "voltage_pi":
        pi = SpeedPI(sp.kp_v_per_rpm, sp.ki_v_per_rpm_s, sp.kff_v_per_rpm, sp.kfc_v, sp.fc_w0_rpm,
                     sp.voltage_limit_v, sp.slew_v_s, sp.i_limit_v, sp.i_band_rpm)
        if sp.cogging_table:
            cog = cogging.load(sp.cogging_table, 1.0, 0.5 * float(sp.voltage_limit_v))
    guard = safety.make_speed_guard(cfg.safety)
    overspeed = float(sc.max_rpm) * float(cfg.safety.overspeed_factor)
    out = 0.0
    fault = ""
    seq = 0
    t0 = time.monotonic()
    last_print = t0
    tel = telemetry.TelemetrySender(sc.telemetry_addr, telemetry.SRC_TX) if sc.telemetry_addr else None
    sync = bool(sc.sync_clock)
    last_tel = 0.0
    last_cmd = t0
    tune_msg = ""

    def tel_status(state):
        tel.status({"src": "tx", "state": state, "fault": fault, "rpm_set": rpm_set, "rpm_ref": ramp.value,
                    "seq": seq, "overruns": loop.overruns, "realigns": loop.realigns, "max_jitter_us": loop.max_jitter_ns / 1e3,
                    "mode": mode, "rate_hz": float(sc.rate_hz), "sample_hz": float(sc.sample_hz),
                    "max_rpm": float(sc.max_rpm), "ramp_rpm_s": ramp.rate, "ramp_jerk_rpm_s2": ramp.jerk,
                    "idle": idle, "sync_clock": sync,
                    "tel_errors": tel.errors,
                    "gains": tuning.gains(pi, tuning.TX_GAINS) if pi is not None else {},
                    "gain_limits": ({k: [lo, hi] for k, (_, lo, hi) in tuning.TX_GAINS.items()}
                                    if pi is not None else {}),
                    "tune_msg": tune_msg})

    motor.open()
    try:
        initial = float(sc.initial_rpm)
        if initial:
            rpm_set = _clamp_rpm(initial, sc, quiet)
            ramp.set_target(rpm_set)
        while not stop_event.is_set():
            loop.wait()
            t_ns = time.time_ns()
            ms = motor.read()
            theta = unw.update(ms.theta_deg)
            if tel is not None:
                tel.add(loop.k, theta, ms.speed_rpm, out, ramp.value, loop.lag_us(t_ns) if sync else 0.0)
            if loop.k % div:                            # len vzorka, riadenie a paket az v dalsom cykle
                if slog is not None:
                    slog.add(loop.k, t_ns, theta, ms.speed_rpm, out, ramp.value, rpm_set)
                continue
            while commands is not None and not commands.empty():
                kind, val = commands.get()
                last_cmd = time.monotonic()
                if kind == "rpm":
                    rpm_set = _clamp_rpm(val, sc, quiet)
                    ramp.set_target(rpm_set)
                elif kind == "ramp":
                    ramp.rate, ramp.jerk = val
                    print(f"[sender] rozbeh: {ramp.rate:g} rpm/s, jerk {ramp.jerk:g} rpm/s^2", flush=True)
                elif kind == "tune":
                    tune_msg = _tune(pi, sp, val)
                    print(f"[sender] doladenie: {tune_msg}", flush=True)
            if watchdog_s and time.monotonic() - last_cmd > watchdog_s:
                fault = f"watchdog: dashboard {watchdog_s:.1f} s neposlal prikaz"
                if not quiet:
                    print(f"[sender] FAULT: {fault}", flush=True)
                break
            ramp_prev = ramp.value
            if pi is None and ramp.value != ramp.target:
                motor.set_speed_rpm(ramp.update(period))
            rpm = guard.update(time.monotonic(), ms.speed_rpm, theta)
            if abs(rpm) > overspeed:
                fault = f"prekrocena rychlost {rpm:.0f} rpm > {overspeed:.0f} rpm"
                if not quiet:
                    print(f"[sender] FAULT: {fault}", flush=True)
                break                                   # finally: motor.stop() a STOP pakety receiveru
            if pi is not None:
                w_ref = ramp.update(period)
                # Na nule (rampa dobehla, motor takmer stoji) vystup 0 V: motor drzi cogging a trenie.
                # Inak PI pri sumivej rychlosti (+-3 rpm) drzal integrator ~ -0.2 V a motor sa chvel
                # (dashboard 20. 12. 2026). Nova ziadana rychlost stav zrusi.
                if idle_rpm > 0 and w_ref == 0.0 and ramp.target == 0.0 and (idle or abs(rpm) < idle_rpm):
                    if not idle:
                        idle = True
                        pi.reset()
                    out = 0.0
                else:
                    idle = False
                    out = pi.update(w_ref, rpm, period, cog(ms.theta_deg) if cog else 0.0)
                motor.set_voltage_v(out)
            alpha = (ramp.value - ramp_prev) / period                  # zrychlenie rampy [rpm/s]
            pkt = protocol.Packet(seq, time.time_ns(), theta, rpm,     # cas odoslania (lat_ms receivera)
                                  protocol.FLAG_VALID, t_ns, alpha)      # a cas vzorky polohy theta
            sock.sendto(protocol.pack(pkt), peer)
            seq += 1
            if sc.log_path:
                log.append((time.monotonic() - t0, pkt.seq, rpm_set, ramp.value, theta, ms.speed_rpm, out))
            if slog is not None:
                slog.add(loop.k, t_ns, theta, ms.speed_rpm, out, ramp.value, rpm_set)
            now = time.monotonic()
            if tel is not None and now - last_tel >= telemetry.STATUS_PERIOD_S:
                last_tel = now
                tel_status("RUN")
            if not quiet and now - last_print >= 1.0:
                last_print = now
                print(f"[sender] seq={seq} zadane={rpm_set:.0f} rpm "
                      f"nameranych={rpm:.0f} rpm uhol={theta:.1f} deg"
                      + (f" u={out:+.2f} V" if pi is not None else ""), flush=True)
    finally:
        try:
            motor.stop()
        finally:
            for _ in range(5):          # povedz receiveru, ze koncime
                stop_pkt = protocol.Packet(seq, time.time_ns(), 0.0, 0.0, protocol.FLAG_STOP)
                try:
                    sock.sendto(protocol.pack(stop_pkt), peer)
                except OSError:
                    break
                seq += 1
                time.sleep(0.005)
            motor.close()
            if tel is not None:
                tel.flush()
                tel_status("FAULT" if fault else "OFF")
                tel.close()
        if sc.log_path and log:
            with open(sc.log_path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["t_s", "seq", "rpm_set", "rpm_ref", "theta_deg", "speed_rpm", "u"])
                w.writerows(log)
        if slog is not None and slog.n:
            slog.write_csv(sc.sample_log_path)
    stats = loop.stats()
    stats["sent"] = seq
    stats["samples"] = slog.n if slog is not None else 0
    stats["fault"] = fault
    stats["speed_glitches"] = guard.glitches
    return stats


def _tune(pi, sp, cmd):
    try:
        if pi is None:
            raise tuning.TuneError("doladenie len v rezime voltage_pi")
        kind, key, value = tuning.parse(cmd)
        if kind == "defaults":
            return tuning.defaults_tx(pi, sp)
        return tuning.apply_tx(pi, key, value)
    except tuning.TuneError as e:
        return f"chyba: {e}"


def _clamp_rpm(rpm, sc, quiet):
    limit = float(sc.max_rpm)
    if abs(rpm) > limit:
        rpm = limit if rpm > 0 else -limit
        if not quiet:
            print(f"[sender] rychlost obmedzena na {rpm:.0f} rpm (sender.max_rpm)")
    if 0 < abs(rpm) < float(sc.min_rpm_warn) and not quiet:
        print(f"[sender] pozor: pod {sc.min_rpm_warn:.0f} rpm sa motor nemusi rozbehnut")
    return rpm
