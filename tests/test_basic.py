import unittest

from kd240sync import protocol
from kd240sync.angle import Unwrapper
from kd240sync.controller import TorquePD


class ProtocolTests(unittest.TestCase):
    def test_size(self):
        self.assertEqual(protocol.SIZE, 40)

    def test_roundtrip(self):
        p = protocol.Packet(seq=7, t_tx_ns=123456789, theta_deg=1234.5, omega_rpm=-300.25,
                            flags=protocol.FLAG_VALID, t_sample_ns=123000000, alpha_rpm_s=-500.0)
        q = protocol.unpack(protocol.pack(p))
        self.assertEqual(q.seq, 7)
        self.assertEqual(q.t_tx_ns, 123456789)
        self.assertEqual(q.t_sample_ns, 123000000)
        self.assertAlmostEqual(q.alpha_rpm_s, -500.0)
        self.assertAlmostEqual(q.theta_deg, 1234.5)
        self.assertAlmostEqual(q.omega_rpm, -300.25, places=2)
        self.assertFalse(q.stop)

    def test_stop_flag(self):
        p = protocol.Packet(1, 1, 0.0, 0.0, protocol.FLAG_STOP)
        self.assertTrue(protocol.unpack(protocol.pack(p)).stop)

    def test_bad_input(self):
        good = protocol.pack(protocol.Packet(1, 1, 0.0, 0.0))
        with self.assertRaises(protocol.ProtocolError):
            protocol.unpack(good[:-1])
        with self.assertRaises(protocol.ProtocolError):
            protocol.unpack(b"\x00\x00" + good[2:])


class UnwrapTests(unittest.TestCase):
    def test_forward_and_backward(self):
        u = Unwrapper()
        vals = [350.0, 10.0, 30.0, 350.0, 330.0, 10.0]   # +20 +20 -40 -20 +40 (po prvej vzorke)
        out = [u.update(v) for v in vals]
        self.assertAlmostEqual(out[1] - out[0], 20.0)
        self.assertAlmostEqual(out[2] - out[1], 20.0)
        self.assertAlmostEqual(out[3] - out[2], -40.0)
        self.assertAlmostEqual(out[4] - out[3], -20.0)
        self.assertAlmostEqual(out[5] - out[4], 40.0)

    def test_many_turns(self):
        u = Unwrapper()
        total = 0.0
        raw = 0.0
        u.update(raw)
        for _ in range(1000):
            raw = (raw + 37.0) % 360.0
            total += 37.0
            self.assertAlmostEqual(u.update(raw), total, places=6)

    def test_multiturn_input_passes(self):
        # viacotackovy vstup s malymi krokmi sa nema menit
        u = Unwrapper()
        for v in range(300, 700, 20):
            self.assertAlmostEqual(u.update(float(v)), float(v))


class ControllerTests(unittest.TestCase):
    def test_limit_and_slew(self):
        c = TorquePD(kp=1.0, kd=0.0, limit_a=0.3, slew_a_s=10.0)
        out = c.update(100.0, 0.0, 0.01)       # velka chyba, ale slew 10 A/s * 10 ms = 0.1 A
        self.assertAlmostEqual(out, 0.1)
        for _ in range(100):
            out = c.update(100.0, 0.0, 0.01)
        self.assertAlmostEqual(out, 0.3)       # limit
        c.reset()
        self.assertEqual(c.out, 0.0)

    def test_sign(self):
        c = TorquePD(kp=0.01, kd=0.0, limit_a=1.0, slew_a_s=1e6)
        self.assertGreater(c.update(10.0, 0.0, 0.01), 0)
        c.reset()
        self.assertLess(c.update(-10.0, 0.0, 0.01), 0)



class AccelFeedforwardTests(unittest.TestCase):
    def test_kaff_adds_accel_term(self):
        c = TorquePD(0.0, 0.0, limit_a=1.0, slew_a_s=1e6, kaff=2.2e-5)
        self.assertAlmostEqual(c.update(0.0, 0.0, 0.005, 0.0, 0.0, 3000.0), 0.066)
        c0 = TorquePD(0.0, 0.0, limit_a=1.0, slew_a_s=1e6)
        self.assertEqual(c0.update(0.0, 0.0, 0.005, 0.0, 0.0, 3000.0), 0.0)


if __name__ == "__main__":
    unittest.main()


def test_ramp_limiter_limits_acceleration():
    from kd240sync.controller import RampLimiter
    r = RampLimiter(500.0)
    r.set_target(700.0)
    assert r.update(0.1) == 50.0            # 500 rpm/s * 0.1 s
    for _ in range(20):
        r.update(0.1)
    assert r.value == 700.0                 # nepresiahne cielovu hodnotu
    r.jump(0.0)
    assert r.value == r.target == 0.0
    assert RampLimiter(0.0).update(0.1) == 0.0


def test_freeze_gc_disables_collector():
    import gc
    from kd240sync.timing import freeze_gc
    try:
        freeze_gc()
        assert not gc.isenabled()
        assert gc.get_freeze_count() > 0
    finally:
        gc.unfreeze()
        gc.enable()


def test_rt_cpus_skip_tsn_irq_core():
    from kd240sync.timing import rt_cpus
    assert rt_cpus({0, 1, 2, 3}) == {1, 2, 3}
    assert rt_cpus({0}) == {0}
    assert rt_cpus({2, 3}) == {2, 3}
