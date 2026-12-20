import csv
import os
import tempfile
import time
import unittest

from kd240sync.demo import run_demo
from kd240sync.sync_eval import analyze
from kd240sync.timing import PeriodicLoop, SampleLog, sampling
from kd240sync.receiver import RX_SAMPLE_COLUMNS
from kd240sync.sender import TX_SAMPLE_COLUMNS


class SamplingTests(unittest.TestCase):
    def test_divider_and_phase(self):
        self.assertEqual(sampling(200, 0), (1, 0))
        self.assertEqual(sampling(200, 2000), (10, 0))
        self.assertEqual(sampling(200, 2000, 1.0), (10, 2))
        self.assertEqual(sampling(200, 200, 1.0), (1, 0))     # bez nadvzorkovania sa posun neda
        with self.assertRaises(ValueError):
            sampling(200, 1500)

    def test_sync_clock_grid_on_realtime(self):
        p = 2_000_000
        loop = PeriodicLoop(p / 1e9, sync_clock=True)
        k_prev = None
        for _ in range(5):
            loop.wait()
            lag = time.time_ns() - loop.k * p
            self.assertGreaterEqual(lag, -100_000)             # termin k je v case k * perioda
            self.assertLess(lag, 50_000_000)                   # Windows ma hrube spanie
            if k_prev is not None:
                self.assertGreaterEqual(loop.k, k_prev + 1)
            k_prev = loop.k

    def test_overrun_keeps_grid(self):
        p = 1_000_000
        loop = PeriodicLoop(p / 1e9, sync_clock=True)
        loop.wait()
        k0 = loop.k
        time.sleep(0.02)
        loop.wait()
        self.assertGreaterEqual(loop.k - k0, 19)               # vynechane terminy sa zapocitaju do k
        self.assertEqual(loop.overruns, 1)
        self.assertGreaterEqual(time.time_ns() - loop.k * p, -100_000)


class SampleLogTests(unittest.TestCase):
    def test_roundtrip_over_chunks(self):
        log = SampleLog([("k", "q"), ("x", "d"), ("s", "b")])
        n = SampleLog.CHUNK + 10
        for i in range(n):
            log.add(i, i * 0.25, i % 3)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.csv")
            log.write_csv(path)
            rows = list(csv.DictReader(open(path)))
        self.assertEqual(len(rows), n)
        self.assertEqual(rows[-1], {"k": str(n - 1), "x": str((n - 1) * 0.25), "s": str((n - 1) % 3)})


def _write(path, columns, rows):
    log = SampleLog(columns)
    for r in rows:
        log.add(*r)
    log.write_csv(path)


class SyncEvalTests(unittest.TestCase):
    def test_known_offset_and_error(self):
        p = 500_000                                            # 2 kHz
        k0 = 4_000_000_000_000
        with tempfile.TemporaryDirectory() as d:
            tx, rx = os.path.join(d, "tx.csv"), os.path.join(d, "rx.csv")
            tx_rows, rx_rows = [], []
            for i in range(4000):
                k = k0 + i
                th1 = 0.3 * i                                  # 100 ot/min = 0.3 deg na 0.5 ms
                tx_rows.append((k, k * p + 20_000, th1, 100.0, 0.4, 100.0, 100.0))
                th2 = 50.0 + (th1 - 10.0) + 0.5                # zarovnanie 10 -> 50, motor 2 o 0.5 deg vpredu
                rx_rows.append((k, k * p + 23_000, th2, 100.0, 0.4, th2 - 0.5, 10.0, 50.0, 1))
            _write(tx, TX_SAMPLE_COLUMNS, tx_rows)
            _write(rx, RX_SAMPLE_COLUMNS, rx_rows)
            r = analyze(tx, rx)
        self.assertAlmostEqual(r["period_ms"], 0.5)
        self.assertEqual(r["common"], 4000)
        self.assertAlmostEqual(r["sync_err_deg"]["mean"], 0.5, places=6)
        self.assertAlmostEqual(r["sync_err_deg"]["rms"], 0.5, places=6)
        self.assertAlmostEqual(r["sample_dt_us"]["mean"], 3.0, places=6)
        self.assertAlmostEqual(r["lag_tx_us"]["mean"], 20.0, places=6)
        self.assertAlmostEqual(r["speed_diff_rpm"]["max"], 0.0, places=6)
        self.assertIn("ustalene +100 ot/min (po 1 s)", r["steady"])

    def test_opposite_direction(self):
        p = 500_000
        with tempfile.TemporaryDirectory() as d:
            tx, rx = os.path.join(d, "tx.csv"), os.path.join(d, "rx.csv")
            _write(tx, TX_SAMPLE_COLUMNS, [(k, k * p, 0.3 * k, 100.0, 0.0, 100.0, 100.0) for k in range(100)])
            _write(rx, RX_SAMPLE_COLUMNS,
                   [(k, k * p, 5.0 - 0.3 * k, -100.0, 0.0, 0.0, 0.0, 5.0, 1) for k in range(100)])
            r = analyze(tx, rx, direction=-1)
        self.assertAlmostEqual(r["sync_err_deg"]["max"], 0.0, places=6)


class ReferenceAgeTests(unittest.TestCase):
    def test_age_from_sample_time(self):
        from kd240sync import protocol
        from kd240sync.receiver import reference_age_s
        pkt = protocol.Packet(1, 10_400_000, 0.0, 100.0, protocol.FLAG_VALID, t_sample_ns=10_000_000)
        # vzorka receivera 1 ms po vzorke sendera, paket prisiel pred 0.4 ms
        self.assertAlmostEqual(reference_age_s(11_000_000, pkt, 0.0004, 0.05, True), 0.001)
        # bez synchronizovanych hodin vek od prijatia
        self.assertAlmostEqual(reference_age_s(11_000_000, pkt, 0.0004, 0.05, False), 0.0004)

    def test_fallback_when_sample_time_unusable(self):
        from kd240sync import protocol
        from kd240sync.receiver import reference_age_s
        old = protocol.Packet(1, 5, 0.0, 0.0)                       # bez casu vzorky (napr. web demo)
        self.assertAlmostEqual(reference_age_s(11_000_000, old, 0.0004, 0.05, True), 0.0004)
        future = protocol.Packet(1, 5, 0.0, 0.0, protocol.FLAG_VALID, t_sample_ns=12_000_000)
        self.assertAlmostEqual(reference_age_s(11_000_000, future, 0.0004, 0.05, True), 0.0004)
        stale = protocol.Packet(1, 5, 0.0, 0.0, protocol.FLAG_VALID, t_sample_ns=1_000_000)
        self.assertAlmostEqual(reference_age_s(11_000_000_000, stale, 0.0004, 0.05, True), 0.0004)


class SimulatedSyncTests(unittest.TestCase):
    def test_demo_writes_paired_samples(self):
        with tempfile.TemporaryDirectory() as d:
            tx, rx = os.path.join(d, "tx.csv"), os.path.join(d, "rx.csv")
            over = {"sender": {"sample_hz": 400.0, "sync_clock": True, "sample_log_path": tx},
                    "receiver": {"sample_hz": 400.0, "sync_clock": True, "sample_log_path": rx,
                                 "control_phase_ms": 2.5, "mode": "voltage_pd"}}
            s = run_demo(duration_s=4.0, schedule=[(0.0, 200.0)], overrides=over)
            self.assertEqual(s["receiver"]["fault"], "")
            self.assertGreater(s["sender"]["samples"], 0)
            r = analyze(tx, rx)
        self.assertAlmostEqual(r["period_ms"], 2.5)
        self.assertGreater(r["common"], 0.8 * min(r["samples_tx"], r["samples_rx"]))
        self.assertGreater(r["run"], 0)
        self.assertLess(r["sync_err_deg"]["rms"], 8.0)


if __name__ == "__main__":
    unittest.main()
