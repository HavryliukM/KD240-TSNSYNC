"""Doska 2: prijima uhol z dosky 1 a regulatorom polohy ho sleduje vlastnym motorom."""
import csv
import math
import socket
import threading
import time

from . import cogging, protocol, telemetry
from .angle import Unwrapper
from . import safety
from .config import Cfg
from .controller import SpeedP, TorquePD
from .timing import PeriodicLoop, SampleLog, sampling

WAIT, RUN, FAULT, OFF = "WAIT", "RUN", "FAULT", "OFF"
# OFF: dashboard sledovanie vypol (prikaz 'disable'), motor je uvolneny a pakety sa ignoruju
STATE_CODE = {WAIT: 0, RUN: 1, FAULT: 2, OFF: 3}
# stlpce zaznamu vzoriek receivera (sample_log_path); off_* su posuny zo zarovnania pri prechode do RUN:
# synchronizacna chyba = theta_deg - (off_local + direction * ratio * (theta sendera - off_remote))
RX_SAMPLE_COLUMNS = [("k", "q"), ("t_ns", "q"), ("theta_deg", "d"), ("speed_rpm", "d"), ("u", "d"),
                     ("ref_deg", "d"), ("off_remote", "d"), ("off_local", "d"), ("state", "b")]


class RxThread(threading.Thread):
    """Blokujuco prijima pakety a hned po prijati ulozi cas (monotonic i realtime)."""

    def __init__(self, sock, stop_event):
        super().__init__(daemon=True)
        self.sock, self.stop_event = sock, stop_event
        self.lock = threading.Lock()
        self.latest = None          # (Packet, t_rx_mono_ns)
        self.rx = self.lost = self.reordered = self.bad = 0
        self.last_seq = -1
        self.lat_n = 0
        self.lat_sum = 0.0
        self.lat_min = math.inf
        self.lat_max = -math.inf
        self.last_lat_ms = float("nan")

    def run(self):
        while not self.stop_event.is_set():
            try:
                data, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            t_mono = time.monotonic_ns()
            t_real = time.time_ns()
            try:
                p = protocol.unpack(data)
            except protocol.ProtocolError:
                with self.lock:
                    self.bad += 1
                continue
            with self.lock:
                if p.seq <= self.last_seq:
                    self.reordered += 1
                    continue
                if self.last_seq >= 0 and p.seq > self.last_seq + 1:
                    self.lost += p.seq - self.last_seq - 1
                self.last_seq = p.seq
                self.rx += 1
                self.latest = (p, t_mono)
                lat = (t_real - p.t_tx_ns) / 1e6      # ms; ma zmysel len pri synchronizovanych hodinach
                self.last_lat_ms = lat
                self.lat_n += 1
                self.lat_sum += lat
                self.lat_min = min(self.lat_min, lat)
                self.lat_max = max(self.lat_max, lat)

    def snapshot(self):
        with self.lock:
            return self.latest, self.last_lat_ms


def make_controller(rc, sc=None):
    """sc = cfg.safety: ak je zadane, zosilnenia sa obmedzia na stabilny rozsah."""
    if rc.mode == "torque_pd":
        t = rc.torque_pd
        kp, kd, ki = t.kp_a_per_deg, t.kd_a_per_dps, t.ki_a_per_deg_s
        limit, slew = t.torque_limit_a, t.slew_a_s
        if sc is not None:
            v, warns = safety.clamp_gains(kp, kd, ki, limit, slew, rc.max_error_deg,
                                          1.0 / float(rc.rate_hz), sc)
            kp, kd, ki, limit, slew = v["kp"], v["kd"], v["ki"], v["torque_limit_a"], v["slew_a_s"]
            for w in warns:
                print(f"[safety] {w}", flush=True)
        return TorquePD(kp, kd, ki, limit, slew, t.i_limit_a, t.deadband_deg)
    if rc.mode == "voltage_pd":
        v = rc.voltage_pd
        kp, kd, ki = v.kp_v_per_deg, v.kd_v_per_dps, v.ki_v_per_deg_s
        limit, slew = v.voltage_limit_v, v.slew_v_s
        if sc is not None:
            # rovnake overenie stability, len s modelom Ka_v [rad/s^2 na V] namiesto Ka [rad/s^2 na A]
            sv = Cfg(dict(sc))
            sv["ka_rad_s2_per_a"] = float(sc.ka_v_rad_s2_per_v)
            r, warns = safety.clamp_gains(kp, kd, ki, limit, slew, rc.max_error_deg,
                                          1.0 / float(rc.rate_hz), sv)
            kp, kd, ki, limit, slew = r["kp"], r["kd"], r["ki"], r["torque_limit_a"], r["slew_a_s"]
            for w in warns:
                print(f"[safety] {w}", flush=True)
        # trenie nesmie zabrat viac nez polovicu rozsahu vystupu, inak by spatna vazba nemala rezervu
        kfc = max(0.0, min(float(v.kfc_v), 0.5 * limit))
        return TorquePD(kp, kd, ki, limit, slew, v.i_limit_v, v.deadband_deg, kff=v.kff_v_per_dps,
                        kfc=kfc, fc_w0_dps=v.fc_w0_dps, kaff=v.kaff_v_per_dps2)
    if rc.mode == "speed_p":
        s = rc.speed_p
        return SpeedP(s.kp_rpm_per_deg, s.max_rpm)
    raise ValueError(f"neznamy receiver.mode: {rc.mode}")


def make_cogging(rc):
    """Tabulka coggingu pre voltage_pd alebo None. Hodnoty orezane na polovicu limitu vystupu."""
    v = rc.voltage_pd
    if rc.mode != "voltage_pd" or not v.cogging_table:
        return None
    return cogging.load(v.cogging_table, v.cogging_gain, 0.5 * float(v.voltage_limit_v))


def reference_age_s(t_ns: int, pkt, age_rx_s: float, max_age_s: float, use_sample: bool) -> float:
    """Vek polohy motora 1 v okamihu vzorky receivera t_ns (CLOCK_REALTIME).

    S use_sample (synchronizovane hodiny) je to t_ns - pkt.t_sample_ns, teda aj cas sendera od citania polohy
    po odoslanie a cesta sietou. Ak paket cas vzorky nema alebo vek nedava zmysel (hodiny nie su
    synchronizovane), vrati age_rx_s: vek od prijatia paketu (monotonic).
    """
    if use_sample and pkt.t_sample_ns:
        a = (t_ns - pkt.t_sample_ns) / 1e9
        if 0.0 <= a <= max_age_s:
            return a
    return age_rx_s


def run(cfg, motor, sock, stop_event, quiet=False) -> dict:
    rc = cfg.receiver
    period = 1.0 / float(rc.rate_hz)
    dt = period
    # vzorky na cyklus riadenia a posun riadenia vo vzorkach: sender posiela vo vzorke k % div == 0,
    # receiver riadi vo vzorke k % div == phase (pri sync_clock o control_phase_ms neskor, s cerstvym paketom)
    div, phase = sampling(rc.rate_hz, rc.sample_hz, rc.control_phase_ms if rc.sync_clock else 0.0)
    timeout_ns = int(float(rc.timeout_ms) * 1e6)
    sign = 1.0 if int(rc.direction) >= 0 else -1.0
    ratio = float(rc.ratio)
    max_err = float(rc.max_error_deg)
    ctrl = make_controller(rc, cfg.safety)
    cog = make_cogging(rc)
    guard = safety.make_speed_guard(cfg.safety)
    sup = safety.Supervisor(cfg.safety, period, max_err,
                            float(cfg.sender.max_rpm) * float(cfg.safety.overspeed_factor))
    voltage_mode = rc.mode == "voltage_pd"
    torque_mode = rc.mode == "torque_pd" or voltage_mode     # PD regulator s vystupom v A alebo vo V
    unw = Unwrapper()
    loop = PeriodicLoop(period / div, float(rc.spin_us) / 1e6, bool(rc.sync_clock))
    slog = SampleLog(RX_SAMPLE_COLUMNS) if rc.sample_log_path else None
    rx = RxThread(sock, stop_event)
    log = []
    state = WAIT
    off_remote = off_local = 0.0
    out = ref = 0.0
    err_sq = 0.0
    err_n = 0
    err_max = 0.0
    fault_reason = ""
    t0 = time.monotonic()
    last_print = t0

    use_sample = bool(rc.sync_clock) and bool(rc.sample_age)
    max_age_s = timeout_ns / 1e9
    tel = telemetry.TelemetrySender(rc.telemetry_addr, telemetry.SRC_RX) if rc.telemetry_addr else None
    g = sign * ratio
    sync = bool(rc.sync_clock)
    last_tel_ns = 0

    def tel_status():
        tel.status({"src": "rx", "state": state, "fault": fault_reason, "g": g,
                    "rx": rx.rx, "lost": rx.lost, "reordered": rx.reordered, "bad": rx.bad,
                    "overruns": loop.overruns, "max_jitter_us": loop.max_jitter_ns / 1e3,
                    "mode": str(rc.mode), "rate_hz": float(rc.rate_hz), "sample_hz": float(rc.sample_hz),
                    "max_error_deg": max_err, "timeout_ms": float(rc.timeout_ms), "sync_clock": sync,
                    "tel_errors": tel.errors})

    def command(cmd):
        """Prikaz z dashboardu. Ziadny prikaz sam motor neroztoci: RUN nastane len s cerstvymi paketmi."""
        nonlocal state, fault_reason, out
        if cmd == "reset" and state == FAULT:
            state, fault_reason = WAIT, ""
        elif cmd == "disable" and state != OFF:
            motor.stop()
            ctrl.reset()
            out = 0.0
            state = OFF
        elif cmd == "enable" and state == OFF:
            state = WAIT
        else:
            return
        if not quiet:
            print(f"[receiver] prikaz {cmd} -> {state}", flush=True)

    def control(now, t_ns, ms, local):
        """Jeden cyklus riadenia (rate_hz) s poslednym prijatym paketom."""
        nonlocal state, off_remote, off_local, out, ref, err_sq, err_n, err_max, fault_reason, last_print
        snap, lat_ms = rx.snapshot()
        rpm = guard.update(now / 1e9, ms.speed_rpm, local)
        if state in (FAULT, OFF):
            return
        fresh = False
        pkt = None
        age_ns = 0
        if snap is not None:
            pkt, t_rx = snap
            age_ns = now - t_rx
            fresh = (not pkt.stop) and age_ns <= timeout_ns
        if not fresh:
            if state == RUN:
                motor.stop()
                ctrl.reset()
                out = 0.0
                state = WAIT
                if not quiet:
                    print("[receiver] pakety nepridu / STOP -> motor uvolneny", flush=True)
            return
        age_s = reference_age_s(t_ns, pkt, age_ns / 1e9, max_age_s, use_sample)
        remote = pkt.theta_deg + pkt.omega_rpm * 6.0 * age_s   # extrapolacia o vek paketu
        if state == WAIT:
            off_remote, off_local = remote, local                # zarovnanie bez skoku
            ctrl.reset()
            sup.reset()
            state = RUN
            if not quiet:
                print("[receiver] RUN (zarovnane)", flush=True)
        ref = off_local + sign * ratio * (remote - off_remote)
        w_ref = sign * ratio * pkt.omega_rpm * 6.0
        a_ref = sign * ratio * pkt.alpha_rpm_s * 6.0
        err = ref - local
        if torque_mode:
            out = ctrl.update(err, w_ref - rpm * 6.0, dt, w_ref,
                              cog(ms.theta_deg) if cog else 0.0, a_ref)
        else:
            out = ctrl.update(err, w_ref, dt)
        reason = sup.check(now / 1e9, err, out, getattr(ctrl, "limit", 0.0), rpm)
        if reason:
            motor.stop()
            out = 0.0
            state = FAULT
            fault_reason = reason
            if not quiet:
                print(f"[receiver] FAULT: {fault_reason}", flush=True)
            return
        if voltage_mode:
            motor.set_voltage_v(out)
        elif torque_mode:
            motor.set_torque_a(out)
        else:
            motor.set_speed_rpm(out)
        err_sq += err * err
        err_n += 1
        err_max = max(err_max, abs(err))
        if rc.log_path:
            log.append((time.monotonic() - t0, state, pkt.seq, ref, local, err, out,
                        age_s * 1e3, lat_ms, t_ns))
        tnow = time.monotonic()
        if not quiet and tnow - last_print >= float(rc.status_period_s):
            last_print = tnow
            print(f"[receiver] {state} seq={pkt.seq} chyba={err:+.2f} deg "
                  f"vystup={out:+.3f} vek={age_s*1e3:.1f} ms strat={rx.lost}", flush=True)

    motor.open()
    rx.start()
    try:
        while not stop_event.is_set():
            now = loop.wait()
            t_ns = time.time_ns()
            ms = motor.read()
            local = unw.update(ms.theta_deg)
            if (loop.k - phase) % div == 0:
                control(now, t_ns, ms, local)
            if slog is not None:
                slog.add(loop.k, t_ns, local, ms.speed_rpm, out, ref, off_remote, off_local, STATE_CODE[state])
            if tel is not None:
                tel.add(loop.k, local, ms.speed_rpm, out, loop.lag_us(t_ns) if sync else 0.0,
                        off_local - g * off_remote, rx.last_lat_ms, STATE_CODE[state])
                if t_ns - last_tel_ns >= telemetry.STATUS_PERIOD_S * 1e9:
                    last_tel_ns = t_ns
                    cmd = tel.poll_command()
                    if cmd:
                        command(cmd)
                    tel_status()
    finally:
        try:
            motor.stop()
        finally:
            motor.close()
            if tel is not None:
                tel.flush()
                tel_status()
                tel.close()
        if rc.log_path and log:
            with open(rc.log_path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["t_s", "state", "seq", "ref_deg", "local_deg", "err_deg",
                            "output", "age_ms", "lat_ms", "t_ns"])
                w.writerows(log)
        if slog is not None and slog.n:
            slog.write_csv(rc.sample_log_path)
    stats = loop.stats()
    stats.update({
        "state": state, "fault": fault_reason,
        "rx": rx.rx, "lost": rx.lost, "reordered": rx.reordered, "bad": rx.bad,
        "err_rms_deg": math.sqrt(err_sq / err_n) if err_n else float("nan"),
        "err_max_deg": err_max,
        "lat_mean_ms": rx.lat_sum / rx.lat_n if rx.lat_n else float("nan"),
        "lat_min_ms": rx.lat_min if rx.lat_n else float("nan"),
        "lat_max_ms": rx.lat_max if rx.lat_n else float("nan"),
        "speed_glitches": guard.glitches,
        "samples": slog.n if slog is not None else 0,
    })
    return stats
