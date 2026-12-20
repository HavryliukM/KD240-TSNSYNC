"""Receiver po znovuspusteni sendera (dashboard: STOP a znova Zapnut) a doladenie zosilneni za behu."""
import socket
import threading
import time
import unittest

from kd240sync import config, controller, protocol, receiver, tuning
from kd240sync.sender import _tune


def wait_for(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class RxRestartTests(unittest.TestCase):
    def setUp(self):
        self.rs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rs.bind(("127.0.0.1", 0))
        self.rs.settimeout(0.05)
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.stop = threading.Event()
        self.rx = receiver.RxThread(self.rs, self.stop)
        self.rx.start()

    def tearDown(self):
        self.stop.set()
        self.rx.join()
        self.rs.close()
        self.tx.close()

    def send(self, seq, t_tx, flags=protocol.FLAG_VALID):
        p = protocol.Packet(seq, t_tx, 1.0, 0.0, flags)
        self.tx.sendto(protocol.pack(p), self.rs.getsockname())

    def test_new_sender_stream_is_accepted(self):
        t = time.time_ns()
        for i in range(50):
            self.send(i, t + i * 2_000_000)
        for i in range(50, 55):
            self.send(i, t + 120_000_000, protocol.FLAG_STOP)
        self.assertTrue(wait_for(lambda: self.rx.rx == 55))
        self.send(10, t + 20_000_000)                     # oneskoreny paket stareho prudu
        for i in range(20):                               # novy sender cisluje znova od 0
            self.send(i, t + 1_500_000_000 + i * 2_000_000)
        self.assertTrue(wait_for(lambda: self.rx.rx == 75), self.rx.rx)
        snap, _, stream = self.rx.snapshot()
        self.assertEqual(stream, 1)
        self.assertEqual(self.rx.reordered, 1)
        self.assertEqual(self.rx.lost, 0)
        self.assertEqual(snap[0].seq, 19)
        self.assertFalse(snap[0].stop)

    def test_old_packets_stay_rejected(self):
        t = time.time_ns()
        for i in range(10):
            self.send(i, t + i * 2_000_000)
        self.assertTrue(wait_for(lambda: self.rx.rx == 10))
        self.send(3, t + 6_000_000)
        self.send(9, t + 18_000_000)                      # duplikat
        self.assertTrue(wait_for(lambda: self.rx.reordered == 2))
        self.assertEqual(self.rx.snapshot()[2], 0)


class TuningTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(tuning.parse("set kp_v_per_deg 0.03"), ("set", "kp_v_per_deg", 0.03))
        self.assertEqual(tuning.parse("defaults"), ("defaults", None, None))
        for bad in ("set kp", "set kp x", "set kp nan", "set kp inf", "foo", "set a b c d"):
            with self.assertRaises(tuning.TuneError):
                tuning.parse(bad)

    def test_sender_pi(self):
        cfg = config.load("config/board1.toml")
        sp = cfg.speed_pi
        pi = controller.SpeedPI(sp.kp_v_per_rpm, sp.ki_v_per_rpm_s, sp.kff_v_per_rpm, sp.kfc_v, sp.fc_w0_rpm,
                                sp.voltage_limit_v, sp.slew_v_s, sp.i_limit_v, sp.i_band_rpm)
        self.assertEqual(_tune(pi, sp, "set kp_v_per_rpm 0.006"), "kp_v_per_rpm = 0.006")
        self.assertEqual(pi.kp, 0.006)
        self.assertTrue(_tune(pi, sp, "set kp_v_per_rpm 0.5").startswith("chyba"))     # mimo rozsahu
        self.assertTrue(_tune(pi, sp, "set limit 3").startswith("chyba"))              # nie je v zozname
        self.assertEqual(pi.kp, 0.006)
        _tune(pi, sp, "defaults")
        self.assertEqual(pi.kp, float(sp.kp_v_per_rpm))
        self.assertEqual(tuning.gains(pi, tuning.TX_GAINS)["kfc_v"], float(sp.kfc_v))
        self.assertTrue(_tune(None, sp, "set kp_v_per_rpm 0.004").startswith("chyba"))

    def test_receiver_pd_keeps_stability_check(self):
        cfg = config.load("config/board2.toml")
        rc = cfg.receiver
        ctrl = receiver.make_controller(rc, cfg.safety)
        kp0 = ctrl.kp
        msg = tuning.apply_rx(ctrl, "kp_v_per_deg", kp0 * 1.2, rc.rate_hz, rc.max_error_deg, cfg.safety)
        self.assertIn("kp_v_per_deg", msg)
        self.assertAlmostEqual(ctrl.kp, kp0 * 1.2)
        with self.assertRaises(tuning.TuneError) as e:              # Kd nad hranicou tlmenia jednej vzorky
            tuning.apply_rx(ctrl, "kd_v_per_dps", 0.008, rc.rate_hz, rc.max_error_deg, cfg.safety)
        self.assertIn("stabil", str(e.exception))
        with self.assertRaises(tuning.TuneError):                   # mimo povoleneho rozsahu
            tuning.apply_rx(ctrl, "kp_v_per_deg", 0.2, rc.rate_hz, rc.max_error_deg, cfg.safety)
        self.assertAlmostEqual(ctrl.kd, 0.001)
        self.assertAlmostEqual(ctrl.kp, kp0 * 1.2)                  # ostali posledne platne hodnoty
        tuning.apply_rx(ctrl, "kaff_v_per_dps2", 3e-5, rc.rate_hz, rc.max_error_deg, cfg.safety)
        self.assertEqual(ctrl.kaff, 3e-5)
        tuning.defaults_rx(ctrl, receiver.make_controller(rc, cfg.safety))
        self.assertAlmostEqual(ctrl.kp, kp0)


if __name__ == "__main__":
    unittest.main()
