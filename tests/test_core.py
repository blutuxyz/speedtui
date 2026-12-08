"""Run: python3 -m unittest discover tests   (Windows: python -m unittest ...)"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import speedtui as u  # noqa: E402


class App:
    def __init__(self, hosts, duration=10):
        self.settings = {"duration": duration, "streams": 8, "verify_upload": True}
        self.features = {"--forceflush", "--omit"}
        self.servers = [u.make_server(h, provider=h, gbps=10) for h in hosts]

    def ensure_servers(self):
        pass

    def record(self, test):
        pass


class Parsing(unittest.TestCase):
    def test_both_list_formats(self):
        items = [{"IP/HOST": "iperf3 -c a.example -p 5200-5209", "GB/S": "2x25"},
                 {"IP/HOST": "b.example", "PORT": "5201", "GB/S": ""},
                 {"IP/HOST": "iperf3 -c -evil -p 1"}]
        got = u.parse_list(items)
        self.assertEqual([s["host"] for s in got], ["a.example", "b.example"])
        self.assertEqual(got[0]["gbps"], 50)

    def test_fixed_scale_stays_maxed(self):
        self.assertEqual(u.position(9999, u.SCALES[500]), 1.0)


def samples(values, seconds):
    """(end, dt, mbit) every 0.2 s; values is a function of the start time."""
    return [(i * 0.2 + 0.2, 0.2, values(i * 0.2)) for i in range(int(seconds / 0.2))]


class Steady(unittest.TestCase):
    def test_flat_line_is_steady_after_three_seconds(self):
        self.assertFalse(u.steady(samples(lambda s: 300, 4.8), since=2.0))
        self.assertTrue(u.steady(samples(lambda s: 300, 5.0), since=2.0))

    def test_noise_within_a_few_percent_is_steady(self):
        self.assertTrue(u.steady(samples(lambda s: 300 + (s * 37) % 9, 6), since=2.0))

    def test_swings_and_slow_climbs_are_not(self):
        self.assertFalse(u.steady(samples(lambda s: 1000 if int(s) % 2 else 600, 15), 2.0))
        self.assertFalse(u.steady(samples(lambda s: 100 + 20 * s, 15), since=2.0))


class Failures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        fake = os.path.join(cls.tmp, "iperf3")
        shutil.copy(os.path.join(HERE, "fake_iperf3.py"), fake)
        os.chmod(fake, 0o755)
        cls.path = os.environ["PATH"]
        os.environ["PATH"] = cls.tmp + os.pathsep + cls.path
        cls.popen = u.subprocess.Popen
        if os.name == "nt":                 # no shebangs: run the fake with python
            def popen(cmd, *args, **kwargs):
                if cmd[0] == "iperf3":
                    cmd = [sys.executable, fake] + cmd[1:]
                return cls.popen(cmd, *args, **kwargs)
            u.subprocess.Popen = popen
        cls.saved = u.idle_latency, u.icmp_ping, u.probe_all
        u.idle_latency = lambda host, port: (30, 0.2, 0, "icmp")
        u.icmp_ping = lambda host: 35.0
        u.probe_all = lambda servers, progress=None: [
            s.update(rtt=float(i), probed=True) for i, s in enumerate(servers)]

    @classmethod
    def tearDownClass(cls):
        os.environ["PATH"] = cls.path
        u.subprocess.Popen = cls.popen
        u.idle_latency, u.icmp_ping, u.probe_all = cls.saved
        shutil.rmtree(cls.tmp)

    def run_test(self, *hosts, duration=10):
        test = u.Test(App(hosts, duration))
        test.thread.join(90)
        return test

    def test_busy_server_is_skipped(self):
        self.assertEqual(self.run_test("busy", "good").result["upload"], 800)

    def test_low_upload_is_checked_elsewhere(self):
        self.assertEqual(self.run_test("lowup", "good").result["upload"], 800)

    def test_late_cutoff_keeps_data(self):
        self.assertAlmostEqual(self.run_test("cut").result["download"], 700, places=6)

    def test_all_busy_is_an_error(self):
        self.assertEqual(self.run_test("busy").phase, "error")

    def test_stalled_port_is_not_used_again(self):
        ports, iperf, shuffle = [], u.Test.iperf, u.random.shuffle
        u.Test.iperf = lambda t, host, port, d, *a, **k: (
            ports.append((d, port)) or iperf(t, host, port, d, *a, **k))
        u.random.shuffle = list.sort        # 5200 first
        try:
            test = u.Test(App([]), u.make_server("stuck", "5200-5201"))
            test.thread.join(90)
        finally:
            u.Test.iperf, u.random.shuffle = iperf, shuffle
        self.assertEqual(ports, [("download", 5200), ("download", 5201), ("upload", 5201)])
        self.assertEqual(test.result["upload"], 800)

    def runs(self, host):
        calls, iperf = [], u.Test.iperf
        u.Test.iperf = lambda t, *a, **k: calls.append(a) or iperf(t, *a, **k)
        try:
            return self.run_test(host, duration="optimal"), calls
        finally:
            u.Test.iperf = iperf

    def test_optimal_stops_early_when_steady(self):
        test, calls = self.runs("steady")
        self.assertEqual(test.result, {"download": 950, "upload": 800})
        self.assertEqual(test.took["download"], 5.0)
        self.assertEqual(len(calls), 2)     # one download, one upload
        self.assertAlmostEqual(test.took["upload"], 6 + u.OMIT)
        self.assertNotIn(1500, test.history["upload"])   # omitted start is left out

    def test_optimal_measures_longer_when_unsteady(self):
        test, calls = self.runs("wobble")
        self.assertAlmostEqual(test.took["download"], u.OPTIMAL_MAX)
        self.assertEqual(len(calls), 3)     # the upload got a second round
        self.assertEqual(test.result["upload"], 700)
        self.assertAlmostEqual(test.took["upload"], 2 * (u.OPTIMAL_UP[1] + u.OMIT))


if __name__ == "__main__":
    unittest.main()
