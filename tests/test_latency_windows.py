import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import latency_windows as lw  # noqa: E402


class LatencyWindowTests(unittest.TestCase):
    def test_windows_and_loss(self):
        s = 1_000_000_000
        rows = [(i * s // 10, i, 0.2 if i < 50 or i >= 120 else 1.5) for i in range(200) if i != 80]
        w = lw.windows(rows, 5 * s, 12 * s, settle_s=1.0)
        pred, pocas, po = lw.stats(w["pred"]), lw.stats(w["pocas"]), lw.stats(w["po"])
        self.assertEqual(pred["n"], 50)
        self.assertAlmostEqual(pred["max"], 0.2)
        self.assertEqual(pocas["lost"], 1)            # seq 80 chyba
        self.assertAlmostEqual(pocas["med"], 1.5)
        self.assertEqual(pocas["over1ms"], pocas["n"])
        self.assertEqual(po["n"], 70)


if __name__ == "__main__":
    unittest.main()
