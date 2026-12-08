"""Connection guesses, settings and the screens, without a network."""
import argparse
import io
import json
import os
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import speedtui as u  # noqa: E402


def conn(local=None, router=None, public=None):
    c = types.SimpleNamespace(local=local or {}, router=router or {}, public=public or {},
                              ipv6=False, lookup_public=lambda: None)
    c.state = {"local": "done", "router": "done", "public": "done"}
    return c


class Guesses(unittest.TestCase):
    def test_router_model_and_access(self):
        self.assertEqual(u.classify(conn(router={"model": "FRITZ!Box 5590 Fiber"}))[0], "Fiber")
        self.assertEqual(u.classify(conn(router={"model": "FRITZ!Box 6660 Cable"}))[0], "Cable")
        self.assertEqual(u.classify(conn(router={"model": "x", "access": "DSL"}))[0], "DSL")
        self.assertEqual(u.classify(conn(router={"model": "FRITZ!Box 6850 5G"}))[0],
                         "Mobile (LTE/5G)")

    def test_device_and_provider_hints(self):
        self.assertEqual(u.classify(conn(local={"kind": "vpn"}))[0], "Hidden by VPN")
        self.assertEqual(u.classify(conn(local={"kind": "tether", "label": "iPhone hotspot"}))[0],
                         "Mobile (phone)")
        self.assertEqual(u.classify(conn(public={"asn": "14593", "org": "x"}))[0], "Satellite")
        self.assertEqual(u.classify(conn(public={"hostname": "a.dyn.kabel-net.de"}))[0], "Cable")
        self.assertEqual(u.classify(conn(public={"org": "Hetzner Online GmbH"}))[0], "Data center")

    def test_symmetric_line_behind_ethernet_router_is_likely_fiber(self):
        c = conn(local={"kind": "wifi"}, router={"model": "FRITZ!Box 7530", "access": "Ethernet"})
        self.assertEqual(u.classify(c)[0], "Not sure")
        self.assertEqual(u.classify(c, 296, 298)[0], "Fiber (likely)")

    def test_plan(self):
        self.assertEqual(u.plan(conn(), 296.7, 303.0)[0], "about 300 / 300 Mbit/s, symmetric")
        self.assertEqual(u.plan(conn(), 240, 41)[0], "about 250 / 40 Mbit/s")
        dsl = conn(router={"access": "DSL", "down": 116.8, "up": 40.0})
        self.assertEqual(u.plan(dsl)[1], "reported by your router")
        port = conn(router={"access": "Ethernet", "down": 1000.0, "up": 1000.0})
        self.assertNotEqual(u.plan(port, 300, 300)[1], "reported by your router")

    def test_limits(self):
        wifi = conn(local={"kind": "wifi", "rx": 300.0})
        self.assertIn("Wi-Fi", u.limits(wifi, 250, 50)[0])
        cgnat = conn(router={"external_ip": "100.70.1.2"})
        self.assertIn("carrier-grade NAT", u.limits(cgnat, 50, 10)[0])

    def test_link_text(self):
        text = u.link_text({"kind": "wifi", "radio": "ax", "rx": 1201.0, "signal": 70})
        self.assertEqual(text, "Wi-Fi 6 (802.11ax), 1.2 Gbit/s link, signal 70%")


class Router(unittest.TestCase):
    DESC = """<root><device><modelName>FRITZ!Box 7530</modelName><serviceList>
      <service><serviceType>urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1</serviceType>
      <controlURL>/igdupnp/control/WANCommonIFC1</controlURL></service>
      <service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
      <controlURL>http://203.0.113.9/steal</controlURL></service>
    </serviceList></device></root>"""

    def setUp(self):
        self.calls = []
        self.saved = u.local_get

        def fake(url, data=None, headers=None, timeout=1.5):
            self.calls.append(url)
            if url.endswith("igddesc.xml"):
                return self.DESC
            if "WANCommonIFC1" in url:
                return ("<NewWANAccessType>Ethernet</NewWANAccessType>"
                        "<NewLayer1DownstreamMaxBitRate>0</NewLayer1DownstreamMaxBitRate>")
            raise OSError("unexpected " + url)
        u.local_get = fake

    def tearDown(self):
        u.local_get = self.saved

    def test_reads_model_and_access_and_stays_on_the_router(self):
        info = u.router_info("192.168.178.1")
        self.assertEqual(info, {"model": "FRITZ!Box 7530", "access": "Ethernet"})
        self.assertFalse(any("203.0.113.9" in c for c in self.calls))

    def test_public_gateway_is_not_asked(self):
        self.assertEqual(u.router_info("8.8.8.8"), {})
        self.assertEqual(self.calls, [])


class Settings(unittest.TestCase):
    def setUp(self):
        self.saved = u.SETTINGS_FILE
        fd, u.SETTINGS_FILE = tempfile.mkstemp(suffix=".json")
        os.close(fd)

    def tearDown(self):
        os.remove(u.SETTINGS_FILE)
        u.SETTINGS_FILE = self.saved

    def write(self, data):
        with open(u.SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_bad_values_are_ignored(self):
        self.write({"streams": "lots", "duration": 0, "scale": 777, "unit": "MB/s"})
        s = u.load_settings()
        self.assertEqual((s["streams"], s["duration"], s["scale"], s["unit"]),
                         (8, "optimal", "auto", "MB/s"))
        self.write({"duration": 15})
        self.assertEqual(u.load_settings()["duration"], 15)

    def test_old_blocks_setting_carries_over(self):
        self.write({"blocks": True})
        self.assertEqual(u.load_settings()["graphics"], "blocks")


class FakeConnection:
    def __init__(self, lookup=True):
        self.local = {"kind": "wifi", "rx": 650.0, "radio": "ac", "signal": 80,
                      "device": "Wi-Fi card"}
        self.router = {"model": "FRITZ!Box 7530", "access": "Ethernet"}
        self.public = {"ip": "203.0.113.47", "asn": "64500", "org": "Example Net",
                       "city": "Springfield", "country": "AT"}
        self.ipv6 = False
        self.state = {"local": "done", "router": "done", "public": "done"}

    def lookup_public(self):
        pass


def finished_test():
    server = u.make_server("iperf.example.net", "5201-5210", "Vienna", "AT", "Example", 10)
    return types.SimpleNamespace(
        phase="done", status="", note="", server=server, ping=12.0, jitter=0.9, loss=0.0,
        result={"download": 296.7, "upload": 303.0}, loaded={"download": 18.0, "upload": 15.0},
        used={"download": "Example - Vienna, AT", "upload": "Example - Vienna, AT"},
        history={"download": [290.0] * 50, "upload": [600.0] + [300.0] * 49},
        data_mb=393.0, live=0.0, progress=1.0, abort=lambda: None,
        took={"download": 5.4, "upload": 8.0})


class Screens(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = (u.Connection, u.load_servers, u.iperf_features, u.DATA_DIR,
                     u.SETTINGS_FILE, u.HISTORY_FILE)
        cls.tmp = tempfile.mkdtemp()
        u.Connection = FakeConnection
        u.iperf_features = lambda: set()
        servers = [u.make_server("s%d.example.net" % i, "5201", "City", "DE", "P", 10)
                   for i in range(30)]
        u.load_servers = lambda: (servers, "test list")
        u.DATA_DIR = cls.tmp
        u.SETTINGS_FILE = os.path.join(cls.tmp, "settings.json")
        u.HISTORY_FILE = os.path.join(cls.tmp, "history.csv")

    @classmethod
    def tearDownClass(cls):
        (u.Connection, u.load_servers, u.iperf_features, u.DATA_DIR,
         u.SETTINGS_FILE, u.HISTORY_FILE) = cls.saved

    def app(self):
        args = argparse.Namespace(scale=None, time=None, parallel=None, blocks=False, auto=False,
                                  no_lookup=False, host=None, port="5201", go=False)
        app = u.App(args)
        app.ensure_servers()
        return app

    def test_every_screen_draws_at_many_sizes(self):
        app = self.app()
        app.record(finished_test())
        for graphics in u.GRAPHICS:
            app.settings["graphics"] = graphics
            for cols, rows in ((60, 20), (80, 24), (100, 30), (124, 36), (220, 60)):
                for phase in ("select", "ping", "download", "upload", "done", "error"):
                    app.view, app.test = "test", finished_test()
                    app.test.phase = phase
                    app.frame(cols, rows)
                for view in ("home", "servers", "history", "settings"):
                    app.view = view
                    app.frame(cols, rows)
        small = app.frame(50, 15)
        self.assertIn("at least 60 x 20", "".join(c[0] for c in small.cells[7]))

    def test_result_shows_report(self):
        app = self.app()
        app.view, app.test = "test", finished_test()
        text = "\n".join("".join(c[0] for c in row) for row in app.frame(124, 36).cells)
        for part in ("about 300 / 300 Mbit/s, symmetric", "Fiber (likely)", "grade A",
                     "FRITZ!Box 7530", "download 5.4 s, upload 8 s"):
            self.assertIn(part, text)

    def test_hide_ip(self):
        app = self.app()
        app.handle("i")
        text = "\n".join("".join(c[0] for c in row) for row in app.frame(124, 36).cells)
        self.assertNotIn("203.0.113.47", text)
        self.assertIn("hidden", text)

    def test_keys(self):
        app = self.app()
        app.handle("o")
        app.handle("down")
        app.handle("right")                 # unit
        self.assertEqual((app.view, app.settings["unit"]), ("settings", "MB/s"))
        self.assertEqual(app.settings["duration"], "optimal")
        app.handle("t")
        self.assertEqual(app.settings["duration"], 5)
        app.handle("esc")
        app.handle("s")
        for ch in "my.host:5300":
            app.handle(ch)
        app.handle("enter")
        self.assertEqual(app.selected()["host"], "my.host")
        self.assertEqual(app.view, "home")

    def test_export_writes_a_report(self):
        app = self.app()
        app.view, app.test = "test", finished_test()
        app.handle("e")
        folder = os.path.join(u.DATA_DIR, "reports")
        files = os.listdir(folder)
        with open(os.path.join(folder, files[-1]), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("Download   296.7 Mbit/s", text)
        self.assertIn("Fiber (likely)", text)


class Output(unittest.TestCase):
    def test_only_changed_lines_are_written(self):
        term, screen = u.Terminal(), u.Screen(40, 10)
        saved, sys.stdout = sys.stdout, io.StringIO()
        try:
            term.draw(screen)
            first = sys.stdout.getvalue()
            sys.stdout = io.StringIO()
            screen.text(1, 3, "changed")
            term.draw(screen)
            second = sys.stdout.getvalue()
        finally:
            sys.stdout = saved
        self.assertEqual(first.count("\x1b[") > 10, True)
        self.assertIn("\x1b[4;1H", second)
        self.assertNotIn("\x1b[5;1H", second)


if __name__ == "__main__":
    unittest.main()
