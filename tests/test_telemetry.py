import base64
import json
import math
import socket
import threading
import time
import unittest
from array import array

from kd240sync import config, motor as motor_mod, net, receiver, telemetry
from kd240sync.__main__ import parse_overrides
from kd240sync.demo import run_demo
from web.hub import COLUMNS, Hub, merge


def udp_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(0.5)
    return s, f"127.0.0.1:{s.getsockname()[1]}"


def drain(sock, seconds):
    out = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        out.append((telemetry.decode(data), addr))
    return out


class TelemetryCodecTests(unittest.TestCase):
    def test_batches_roundtrip(self):
        sock, addr = udp_listener()
        tx = telemetry.TelemetrySender(addr, telemetry.SRC_TX)
        for k in range(25):
            tx.add(1000 + k, 1.5 * k, 100.0, 0.25, 99.0, 3.0)
        tx.flush()
        msgs = [m for m, _ in drain(sock, 0.3)]
        tx.close()
        sock.close()
        self.assertEqual([len(m[2]) for m in msgs], [20, 5])
        recs = msgs[0][2] + msgs[1][2]
        self.assertEqual(recs[3][0], 1003)
        self.assertAlmostEqual(recs[3][1], 4.5)
        self.assertAlmostEqual(recs[24][4], 99.0)

    def test_decode_rejects_garbage(self):
        for bad in (b"", b"\x00\x01", b"x" * 40, telemetry.HDR.pack(telemetry.MAGIC, 1, 1, 3, 0)):
            with self.assertRaises(telemetry.TelemetryError):
                telemetry.decode(bad)
        with self.assertRaises(telemetry.TelemetryError):
            telemetry.decode(telemetry.HDR.pack(telemetry.MAGIC, 1, 9, 0, 0))
        with self.assertRaises(telemetry.TelemetryError):
            telemetry.decode(b"{nie je json")

    def test_status_and_command_only_from_destination(self):
        sock, addr = udp_listener()
        rx = telemetry.TelemetrySender(addr, telemetry.SRC_RX)
        rx.status({"src": "rx", "state": "WAIT", "x": float("nan")})
        (kind, st), src_addr = drain(sock, 0.3)[0]
        self.assertEqual(kind, "status")
        self.assertEqual(st["state"], "WAIT")
        sock.sendto(b"reset\n", src_addr)
        time.sleep(0.05)
        self.assertEqual(rx.poll_command(), "reset")
        self.assertIsNone(rx.poll_command())
        rx.close()
        sock.close()

    def test_parse_addr(self):
        self.assertEqual(telemetry.parse_addr("111.222.0.10:5010"), ("111.222.0.10", 5010))
        for bad in ("5010", ":5010", "host:0", "host:x"):
            with self.assertRaises(ValueError):
                telemetry.parse_addr(bad)

    def test_cli_overrides(self):
        o = parse_overrides(['receiver.log_path=""', "sender.rate_hz=500",
                             "sender.telemetry_addr=127.0.0.1:5010", "receiver.voltage_pd.kaff_v_per_dps2=2.2e-5"])
        self.assertEqual(o["receiver"]["log_path"], "")
        self.assertEqual(o["sender"]["rate_hz"], 500)
        self.assertEqual(o["sender"]["telemetry_addr"], "127.0.0.1:5010")
        self.assertAlmostEqual(o["receiver"]["voltage_pd"]["kaff_v_per_dps2"], 2.2e-5)


class HubTests(unittest.TestCase):
    def test_merge_sync_error_and_skew(self):
        # theta2 = d_off + g*theta1 + 0.5 -> chyba 0.5; posun vzoriek lag2 - lag1
        row = merge((100.0, 50.0, 0.3, 50.0, 4.0), (110.5, 49.0, 0.31, 9.0, 10.0, 0.12, 1), 1.0)
        d = dict(zip(COLUMNS, row))
        self.assertAlmostEqual(d["e"], 0.5)
        self.assertAlmostEqual(d["skew"], 5.0)
        self.assertEqual(d["st2"], 1)
        # bez sledovania (WAIT) chyba neexistuje, chybajuca strana = NaN
        self.assertTrue(math.isnan(dict(zip(COLUMNS, merge((1, 1, 1, 1, 1), (1, 1, 1, 1, 0, 0.1, 0), 1.0)))["e"]))
        self.assertTrue(math.isnan(dict(zip(COLUMNS, merge((1, 1, 1, 1, 1), None, 1.0)))["w2"]))

    def test_advance_live_and_capture(self):
        hub = Hub(seconds=2.0, sample_hz=2000.0)
        hub.set_gain(-1.0)
        k0 = 5_000_000
        tx = [(k0 + i, 0.1 * i, 100.0, 0.3, 100.0, 1.0) for i in range(1000)]
        rx = [(k0 + i, 7.0 - 0.1 * i + 0.25, 100.0, 0.3, 3.0, 7.0, 0.1, 1) for i in range(1000)]
        hub.add_batch(telemetry.SRC_TX, tx)
        hub.add_batch(telemetry.SRC_RX, rx)
        n = hub.advance()
        hold = int(0.1 * 2000)
        self.assertEqual(n, 1000 - hold)
        live = hub.take_live()
        n = 1000 - hold
        self.assertEqual(live["n"], n)                  # plne rozlisenie 2 kHz, binarne
        self.assertEqual(live["hz"], 2000.0)
        self.assertEqual(live["t0"], 0.0)
        dk = array("i", base64.b64decode(live["dk"]))
        self.assertEqual(list(dk), list(range(n)))
        e = array("f", base64.b64decode(live["c"]["e"]))
        skew = array("f", base64.b64decode(live["c"]["skew"]))
        self.assertEqual(len(e), n)
        self.assertTrue(all(abs(v - 0.25) < 1e-4 for v in e))
        self.assertTrue(all(abs(v - 2.0) < 1e-6 for v in skew))
        self.assertIsNone(hub.take_live())
        cap = hub.capture(0.1)
        self.assertEqual(len(cap["t"]), 200)
        self.assertEqual(cap["k"][-1], k0 + 1000 - hold - 1)

    def test_long_gap_jumps_forward(self):
        hub = Hub(seconds=1.0, sample_hz=2000.0)
        hub.add_batch(telemetry.SRC_TX, [(10 + i, 0.0, 0.0, 0.0, 0.0, 0.0) for i in range(400)])
        hub.advance()
        hub.add_batch(telemetry.SRC_TX, [(1_000_000 + i, 0.0, 0.0, 0.0, 0.0, 0.0) for i in range(400)])
        n = hub.advance()
        self.assertLessEqual(n, 400)
        self.assertGreater(n, 0)


class TelemetryIntegrationTests(unittest.TestCase):
    def test_demo_sends_both_sides(self):
        sock, addr = udp_listener()
        result = {}
        t = threading.Thread(target=lambda: result.update(run_demo(
            duration_s=2.0, schedule=[(0.0, 200.0)],
            overrides={"sender": {"telemetry_addr": addr}, "receiver": {"telemetry_addr": addr}})))
        t.start()
        msgs = drain(sock, 2.8)
        t.join()
        sock.close()
        batches = {telemetry.SRC_TX: 0, telemetry.SRC_RX: 0}
        states = {}
        for m, _ in msgs:
            if m[0] == "batch":
                batches[m[1]] += len(m[2])
            else:
                states.setdefault(m[1]["src"], []).append(m[1]["state"])
        self.assertGreater(batches[telemetry.SRC_TX], 200)
        self.assertGreater(batches[telemetry.SRC_RX], 200)
        self.assertIn("RUN", states["tx"])
        self.assertIn("RUN", states["rx"])
        self.assertEqual(states["tx"][-1], "OFF")

    def test_receiver_disable_enable_commands(self):
        tel, addr = udp_listener()
        cfg = config.load(None, {"network": {"port": 0}, "receiver": {"telemetry_addr": addr}})
        rsock = net.make_receiver_socket(cfg)
        m = motor_mod.create(cfg)
        stop = threading.Event()
        t = threading.Thread(target=lambda: receiver.run(cfg, m, rsock, stop, quiet=True))
        t.start()
        try:
            src = None
            for (kind, *rest), a in drain(tel, 0.6):
                if kind == "status":
                    src = a
            self.assertIsNotNone(src)
            tel.sendto(b"disable", src)
            last = [r[0] for (k, *r), _ in drain(tel, 0.8) if k == "status"]
            self.assertEqual(last[-1]["state"], "OFF")
            tel.sendto(b"enable", src)
            last = [r[0] for (k, *r), _ in drain(tel, 0.8) if k == "status"]
            self.assertEqual(last[-1]["state"], "WAIT")
        finally:
            stop.set()
            t.join()
            rsock.close()
            tel.close()


if __name__ == "__main__":
    unittest.main()
