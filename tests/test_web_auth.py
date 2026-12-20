import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

import web.server as ws

TOKEN = "testovaci-token-0123456789abcdef"


class FakeHub:
    def capture(self, s):
        return {"sample_hz": 2000.0, "t": [0.0], "k": [1], **{c: [None] for c in ws.COLUMNS}}


class FakeDash:
    running = True

    def __init__(self):
        self.hub = FakeHub()
        self.calls = []

    def status(self, track=False):
        return {"mode": "demo"}

    def enable(self, on):
        self.calls.append(("enable", on))
        return True, "ok"

    def estop(self):
        self.calls.append(("estop",))
        return True, "stop"

    def setpoint(self, rpm):
        self.calls.append(("rpm", rpm))
        return True, rpm

    def rx_command(self, cmd):
        self.calls.append(("rx", cmd))
        return True, cmd

    def tune(self, board, values, defaults):
        self.calls.append(("tune", board, values, defaults))
        return True, "ok"


class WebAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ws.FAIL_DELAY_S = 0.0
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), ws.Handler)
        cls.httpd.daemon_threads = True
        cls.httpd.dash = FakeDash()
        cls.httpd.token = TOKEN
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def req(self, method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = f"{ws.COOKIE}={TOKEN}"
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def post(self, path, obj, **kw):
        h = {"Content-Type": "application/json", **kw.pop("headers", {})}
        return self.req("POST", path, json.dumps(obj), h, **kw)

    def test_tune_request_checks(self):
        r, _ = self.post("/api/tune", {"board": 3, "set": {"kp_v_per_rpm": 0.005}})
        self.assertEqual(r.status, 400)
        r, _ = self.post("/api/tune", {"board": True, "set": {}})
        self.assertEqual(r.status, 400)
        r, _ = self.post("/api/tune", {"board": 2, "set": [1, 2]})
        self.assertEqual(r.status, 400)
        r, _ = self.post("/api/tune", {"board": 2, "set": {"kp_v_per_deg": 0.03}}, cookie=False)
        self.assertEqual(r.status, 401)
        r, _ = self.post("/api/tune", {"board": 1, "defaults": True})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.httpd.dash.calls[-1], ("tune", 1, {}, True))

    def test_without_cookie_everything_is_closed(self):
        for path in ("/api/status", "/api/stream", "/api/capture", "/static/app.js"):
            self.assertEqual(self.req("GET", path, cookie=False)[0].status, 401, path)
        self.assertEqual(self.req("GET", "/", cookie=False)[0].status, 401)
        self.assertEqual(self.post("/api/setpoint", {"rpm": 100}, cookie=False)[0].status, 401)
        self.assertEqual(self.post("/api/estop", {}, cookie=False)[0].status, 401)
        r, _ = self.req("GET", "/api/status", headers={"Cookie": f"{ws.COOKIE}=zly"}, cookie=False)
        self.assertEqual(r.status, 401)

    def test_token_exchange_sets_strict_cookie(self):
        r, _ = self.req("GET", "/?token=zly", cookie=False)
        self.assertEqual(r.status, 403)
        r, _ = self.req("GET", "/?token=" + TOKEN, cookie=False)
        self.assertEqual(r.status, 303)
        self.assertEqual(r.getheader("Location"), "/")
        ck = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", ck)
        self.assertIn("SameSite=Strict", ck)

    def test_post_checks(self):
        r, _ = self.req("POST", "/api/setpoint", json.dumps({"rpm": 1}), {"Content-Type": "text/plain"})
        self.assertEqual(r.status, 415)
        r, _ = self.post("/api/setpoint", {"rpm": 1}, headers={"Origin": "http://zly.example", "Host": "127.0.0.1"})
        self.assertEqual(r.status, 403)
        for bad in ("100", None, True, float("inf")):
            body = '{"rpm": Infinity}' if bad == float("inf") else json.dumps({"rpm": bad})
            r, _ = self.req("POST", "/api/setpoint", body, {"Content-Type": "application/json"})
            self.assertEqual(r.status, 400, bad)
        r, data = self.post("/api/setpoint", {"rpm": 150})
        self.assertEqual(r.status, 200)
        self.assertIn(("rpm", 150.0), self.httpd.dash.calls)

    def test_static_whitelist_and_headers(self):
        r, _ = self.req("GET", "/static/../server.py")
        self.assertEqual(r.status, 404)
        r, _ = self.req("GET", "/static/app.js")
        self.assertEqual(r.status, 200)
        self.assertIn("script-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")


class DashboardTuneTests(unittest.TestCase):
    """Dashboard.tune: overenie hodnot na serveri a doladenie sendera, ktory prave nebezi."""

    def setUp(self):
        args = ws.argparse.Namespace(mode="demo", config_tx="config/demo_board1.toml",
                                     config_rx="config/demo_board2.toml", tel_port=0)
        self.dash = ws.Dashboard(args)

    def tearDown(self):
        self.dash.tel.close()

    def test_sender_override_waits_for_next_start(self):
        ok, res = self.dash.tune(1, {"kp_v_per_rpm": 0.005}, False)
        self.assertTrue(ok, res)
        self.assertEqual(self.dash.status()["tx"]["gains"]["kp_v_per_rpm"], 0.005)
        for bad in ({"kp_v_per_rpm": 5.0}, {"limit": 1.0}, {"kp_v_per_rpm": float("nan")}, {"kp_v_per_rpm": "1"}, {}):
            ok, _ = self.dash.tune(1, bad, False)
            self.assertFalse(ok, bad)
        ok, _ = self.dash.tune(1, {}, True)
        self.assertTrue(ok)
        self.assertEqual(self.dash.tx_overrides, {})

    def test_receiver_needs_telemetry(self):
        ok, res = self.dash.tune(2, {"kp_v_per_deg": 0.03}, False)
        self.assertFalse(ok)
        self.assertIn("telemetriu", res)


class OperatorWatchdogTests(unittest.TestCase):
    """Bez poziadaviek z prehliadaca dlhsie nez operator_timeout sa pohon vypne (strata siete PC)."""

    def setUp(self):
        args = ws.argparse.Namespace(mode="demo", config_tx="config/demo_board1.toml",
                                     config_rx="config/demo_board2.toml", tel_port=0, operator_timeout=0.2)
        self.dash = ws.Dashboard(args)

    def tearDown(self):
        self.dash.tel.close()

    def test_drive_stops_without_operator(self):
        calls = []
        self.dash.sender.alive = lambda: True
        self.dash.sender.stopping = False
        self.dash.sender.stop = lambda wait=False: calls.append("stop")
        self.dash.operator_seen()
        self.dash._operator_watchdog()
        self.assertEqual(calls, [])
        ws.time.sleep(0.25)
        self.dash._operator_watchdog()
        self.assertEqual(calls, ["stop"])
        self.assertTrue(any("Žiadne spojenie" in e["text"] for e in self.dash.events.since(0)))


if __name__ == "__main__":
    unittest.main()
