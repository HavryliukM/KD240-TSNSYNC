"""Makky rozbeh (S-krivka), drzanie pri stati a dobiehanie po zapnuti za behu (21. 12. 2026)."""
import socket
import threading
import time
import unittest

from kd240sync import config, motor as motor_mod, net, protocol, receiver
from kd240sync.controller import RampLimiter, TorquePD


class SCurveTests(unittest.TestCase):
    def run_ramp(self, v0, v1, rate=250.0, jerk=1000.0, dt=0.002):
        r = RampLimiter(rate, v0, jerk)
        r.set_target(v1)
        vals = [v0]
        for _ in range(int(20 / dt)):
            vals.append(r.update(dt))
            if vals[-1] == v1 and r.accel == 0.0:
                break
        return r, vals

    def test_reaches_target_without_overshoot(self):
        for v0, v1 in ((0, 400), (400, -400), (300, 0), (0, 10)):
            r, vals = self.run_ramp(v0, v1)
            self.assertEqual(vals[-1], v1)
            lo, hi = min(v0, v1), max(v0, v1)
            self.assertTrue(all(lo - 1e-9 <= v <= hi + 1e-9 for v in vals), (v0, v1))

    def test_acceleration_and_jerk_are_limited(self):
        dt = 0.002
        r, vals = self.run_ramp(0, 400, dt=dt)
        acc = [(b - a) / dt for a, b in zip(vals, vals[1:])]
        self.assertLessEqual(max(abs(a) for a in acc), 250.0 + 1e-6)
        jerk = [abs(b - a) / dt for a, b in zip(acc[:-1], acc[1:-1])]    # posledny krok dorovna presne ciel
        self.assertLessEqual(max(jerk), 1000.0 * 1.01)
        # 400 ot/min pri 250 ot/min/s a nabehu zrychlenia 0,25 s: 1,6 s + 0,25 s
        self.assertAlmostEqual(len(vals) * dt, 1.85, delta=0.05)

    def test_without_jerk_it_is_linear(self):
        r = RampLimiter(500.0)
        r.set_target(100.0)
        self.assertAlmostEqual(r.update(0.1), 50.0)
        self.assertAlmostEqual(r.update(0.1), 100.0)


class HoldTests(unittest.TestCase):
    def test_output_freezes_at_standstill(self):
        c = TorquePD(0.028, 0.001, 0.05, 1.5, 100.0, 0.3, 0.1, kfc=0.11, hold_deg=1.0, hold_dps=30.0)
        for _ in range(50):                         # mimo drzania: integrator nazbiera
            c.update(3.0, 0.0, 0.002, 0.0)
        self.assertGreater(abs(c.out), 0.05)
        self.assertFalse(c.holding)
        for _ in range(74):                         # 0.148 s pokoja: este nedrzi
            c.update(0.6, 0.0, 0.002, 0.0)
        self.assertFalse(c.holding)
        out0 = c.update(0.6, 0.0, 0.002, 0.0)
        integ0 = c.integ
        self.assertTrue(c.holding)                  # po 0.15 s drzi, napatie aj integrator zmrazene
        self.assertGreater(abs(out0), 0.01)         # nie 0 V ako povodne drzanie
        for _ in range(100):
            out = c.update(0.0, 0.0, 0.002, 0.0)
        self.assertEqual(out, out0)
        self.assertEqual(c.integ, integ0)
        c.update(1.4, 0.0, 0.002, 0.0)               # hysterezia: do 1.5 * hold_deg stale drzi
        self.assertTrue(c.holding)
        out = c.update(2.0, 0.0, 0.002, 0.0)
        self.assertFalse(c.holding)
        self.assertLess(abs(out - out0), 0.1)       # pokracuje zo zmrazeneho stavu, bez skoku

    def test_flicker_does_not_reset_integrator(self):
        """Skutocna chyba ~1.5 deg, poloha v celych stupnoch preblikava 1/2: drzanie sa nesmie zapnut
        (21. 12. 2026 to integrator stale nuloval a motor 2 ostal stat 2 az 4 deg od ciela)."""
        c = TorquePD(0.028, 0.001, 0.05, 1.5, 100.0, 0.3, 0.1, hold_deg=1.0, hold_dps=30.0)
        for i in range(500):
            c.update(1.0 if i % 3 else 2.0, 0.0, 0.002, 0.0)
        self.assertFalse(c.holding)
        self.assertGreater(c.integ, 0.05)           # integrator tlaci motor 2 k cielu

    def test_no_hold_while_motor_1_moves(self):
        c = TorquePD(0.028, 0.001, 0.05, 1.5, 100.0, 0.3, 0.1, hold_deg=1.0, hold_dps=30.0)
        c.update(0.2, 0.0, 0.002, 600.0)             # 100 ot/min
        self.assertFalse(c.holding)
        c.update(0.2, 0.0, 0.002, 0.0, a_ref_dps2=1500.0)   # rozbieha sa z nuly
        self.assertFalse(c.holding)

    def test_no_hold_while_motor_2_still_turns(self):
        c = TorquePD(0.028, 0.001, 0.05, 1.5, 100.0, 0.3, 0.1, hold_deg=1.0, hold_dps=30.0)
        c.update(0.5, -120.0, 0.002, 0.0)            # motor 1 stoji, motor 2 sa dotaca 20 ot/min
        self.assertFalse(c.holding)
        for _ in range(75):
            c.update(0.5, -6.0, 0.002, 0.0)          # motor 2 stoji 0.15 s
        self.assertTrue(c.holding)


class CatchupTests(unittest.TestCase):
    """Motor 1 uz bezi 300 ot/min, ked sa zapne sledovanie. Na doske bez dobiehania porucha 'chyba polohy'
    (+62 deg pri 400 ot/min); simulovany motor je silnejsi, chyba vyjde ~40 deg."""

    def run_join(self, catchup_deg, seconds=2.5):
        cfg = config.load(None, {"network": {"port": 0},
                                 "receiver": {"mode": "voltage_pd", "rate_hz": 200.0, "max_error_deg": 60.0,
                                              "catchup_deg": catchup_deg,
                                              "voltage_pd": {"voltage_limit_v": 1.5}}})
        rsock = net.make_receiver_socket(cfg)
        port = rsock.getsockname()[1]
        m = motor_mod.create(cfg)
        stop = threading.Event()
        out = {}
        t = threading.Thread(target=lambda: out.update(receiver.run(cfg, m, rsock, stop, quiet=True)))
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        omega = 300.0
        t0 = time.monotonic()
        seq = 0
        try:
            while time.monotonic() - t0 < seconds:
                theta = omega * 6.0 * (time.monotonic() - t0)
                tx.sendto(protocol.pack(protocol.Packet(seq, time.time_ns(), theta, omega, protocol.FLAG_VALID)),
                          ("127.0.0.1", port))
                seq += 1
                time.sleep(0.004)
        finally:
            stop.set()
            t.join()
            tx.close()
        return out

    def test_join_at_speed_without_catchup_has_large_error(self):
        out = self.run_join(0.0)
        self.assertGreater(out["err_max_deg"], 25.0)

    def test_join_at_speed_with_catchup(self):
        out = self.run_join(15.0)
        self.assertEqual(out["fault"], "")
        self.assertEqual(out["state"], "RUN")
        self.assertLessEqual(out["err_max_deg"], 15.0 + 2.0)


class ClockStepTests(unittest.TestCase):
    """Skok CLOCK_REALTIME (phc2sys pri prvej synchronizacii) nesmie nechat slucku na starej mriezke."""

    def test_loop_realigns_after_realtime_step(self):
        from unittest import mock
        from kd240sync import timing
        real = time.time_ns
        shift = [0]
        with mock.patch.object(timing.time, "time_ns", lambda: real() + shift[0]):
            loop = timing.PeriodicLoop(0.0005, sync_clock=True)
            for _ in range(10):
                loop.wait()
            shift[0] = -77 * 10**9                     # cas skoci o -77 s
            for _ in range(timing.REALIGN_CHECK + 5):
                loop.wait()
            k_grid = (time.time_ns()) // loop.period_ns
        self.assertEqual(loop.realigns, 1)
        self.assertLessEqual(abs(loop.k - k_grid), 3)   # k zodpoveda novemu realnemu casu


if __name__ == "__main__":
    unittest.main()
