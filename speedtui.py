#!/usr/bin/env python3
"""speedtui: speedtest.net in your terminal, powered by iperf3.

Works on Linux, macOS and Windows. Python 3.8+, no pip packages.
Server list: https://iperf3serverlist.net/

  python3 speedtui.py                      start the app
  python3 speedtui.py HOST -p 5201-5210    use your own iperf3 server
  python3 speedtui.py --scale 500 --go     fixed scale, start right away
"""
import argparse
import collections
import concurrent.futures
import csv
import ipaddress
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import textwrap
import threading
import time
import urllib.request
from urllib.parse import urljoin, urlparse

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import select
    import termios
    import tty

VERSION = "2.1.0"           # bump it to ship: CI then publishes a release
REPO = "blutuxyz/speedtui"
UPDATE_URL = "https://github.com/%s/releases/latest/download/speedtui.py" % REPO
VERSION_RE = re.compile(r'^VERSION = "(\d+(?:\.\d+)*)"', re.M)

LIST_URLS = [
    "https://iperf3serverlist.net/api/servers.json",
    "https://export.iperf3serverlist.net/listed_iperf3_servers.json",
]
DATA_DIR = os.path.join(os.path.expanduser("~"), ".speedtui")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
CACHE_FILE = os.path.join(DATA_DIR, "servers.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.csv")

FPS = 30

# Night palette: cool light for data coming in, warm light for data going out.
BG = (11, 16, 24)
PANEL = (22, 31, 44)        # selected rows
LINE = (40, 52, 68)         # hairlines and the empty gauge track
MUTED = (104, 120, 140)
SOFT = (164, 177, 193)
TEXT = (228, 234, 241)
ICE = ((30, 92, 148), (124, 218, 255))      # download: deep to bright
EMBER = ((146, 58, 44), (255, 178, 112))    # upload
SAGE = (128, 206, 160)
AMBER = (236, 196, 104)
ROSE = (238, 114, 114)
THEMES = {"download": ICE, "upload": EMBER}

SCALES = {
    100: [0, 5, 10, 15, 20, 30, 50, 75, 100],
    250: [0, 5, 10, 25, 50, 100, 150, 200, 250],
    500: [0, 5, 10, 50, 100, 200, 300, 400, 500],
    1000: [0, 5, 10, 50, 100, 250, 500, 750, 1000],
    2500: [0, 50, 100, 250, 500, 1000, 1500, 2000, 2500],
    5000: [0, 50, 100, 500, 1000, 2000, 3000, 4000, 5000],
    10000: [0, 50, 100, 500, 1000, 2500, 5000, 7500, 10000],
    25000: [0, 100, 500, 1000, 2500, 5000, 10000, 17500, 25000],
}
SCALE_CHOICES = ["auto"] + sorted(SCALES)
UNITS = {"Mbit/s": 1.0, "MB/s": 0.125}
DURATIONS = ["optimal", 5, 10, 15, 30]
OPTIMAL_MAX = 15        # optimal download: longest run, it usually stops near 5 s
OPTIMAL_UP = (6, 10)    # optimal upload: seconds measured, follows the download
OMIT = 2                # upload seconds iperf3 leaves out while buffers fill
STREAMS = [8, 16, 32, 1]
GRAPHICS = ["smooth", "braille", "blocks"]  # quadrant blocks, braille dots, half blocks

HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
LINE_RE = re.compile(
    r"^\[\s*(SUM|\d+)\]\s+([\d.]+)-\s*([\d.]+)\s+sec\s+.*?([\d.e+]+)\s+Mbits/sec(.*)$"
)


# ====================================================== settings and servers
def load_settings():
    old_console = WINDOWS and not (os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))
    s = {"scale": "auto", "unit": "Mbit/s", "duration": "optimal", "streams": 8,
         "graphics": "blocks" if old_console else "smooth",
         "verify_upload": True, "server": None, "lookup": True, "show_ip": True}
    valid = {"scale": lambda v: v in SCALE_CHOICES, "unit": lambda v: v in UNITS,
             "duration": lambda v: v == "optimal" or (type(v) is int and 1 <= v <= 120),
             "streams": lambda v: type(v) is int and 1 <= v <= 128,
             "graphics": lambda v: v in GRAPHICS, "verify_upload": lambda v: type(v) is bool,
             "lookup": lambda v: type(v) is bool, "show_ip": lambda v: type(v) is bool,
             "server": lambda v: v is None or type(v) is dict}
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("blocks") is True and "graphics" not in saved:
            saved["graphics"] = "blocks"    # setting from older versions
        s.update({k: v for k, v in saved.items() if k in valid and valid[k](v)})
    except (OSError, ValueError, AttributeError):
        pass
    return s


def save_settings(s):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f)
    except OSError:
        pass


def clean(text):
    """Strip control characters from downloaded text before printing it."""
    return "".join(c for c in str(text or "") if c.isprintable())[:40]


def parse_ports(spec):
    first, _, last = str(spec).strip().partition("-")
    first, last = int(first), int(last or first)
    if not 0 < first <= last <= 65535:
        raise ValueError("bad port range")
    return list(range(first, min(last, first + 60) + 1))


def make_server(host, ports="5201", site="", country="", provider="", gbps=0.0):
    return {"host": host, "ports": ports, "site": site, "country": country,
            "provider": provider, "gbps": gbps, "rtt": None, "probed": False}


def parse_list(raw):
    """Understands both export formats of iperf3serverlist.net."""
    servers = []
    for item in raw:
        try:
            field = str(item["IP/HOST"]).split()
            if "-c" in field:
                host = field[field.index("-c") + 1]
                ports = field[field.index("-p") + 1] if "-p" in field else "5201"
            else:
                host = field[0]
                ports = str(item.get("PORT") or "5201")
            if not HOST_RE.match(host):
                continue
            parse_ports(ports)
            speed = re.findall(r"\d+(?:\.\d+)?", str(item.get("GB/S") or ""))
            gbps = math.prod(float(v) for v in speed) if speed else 0.0
            servers.append(make_server(host, ports, clean(item.get("SITE")),
                                       clean(item.get("COUNTRY")),
                                       clean(item.get("PROVIDER")), gbps))
        except (KeyError, ValueError, IndexError, TypeError):
            continue
    return servers


FALLBACK = [
    make_server("speedtest.wobcom.de", "5201", "Wolfsburg", "DE", "WOBCOM", 50),
    make_server("iperf3-vie-at.alwyzon.net", "5201-5210", "Vienna", "AT", "Alwyzon", 200),
    make_server("fra.speedtest.clouvider.net", "5200-5209", "Frankfurt", "DE", "Clouvider", 10),
    make_server("iperf.online.net", "5200-5209", "Paris", "FR", "Scaleway", 100),
    make_server("lg.serverscamp.com", "5201-5205", "Bucharest", "RO", "ServersCamp", 10),
]


def load_servers():
    """Returns (servers, source). Live list, else cached list, else built in."""
    local = os.environ.get("SPEEDTUI_LIST")
    if local:
        with open(local, encoding="utf-8") as f:
            return parse_list(json.load(f)), "local file"
    for url in LIST_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "speedtui/" + VERSION})
            with urllib.request.urlopen(req, timeout=8) as r:
                raw = json.loads(r.read(2_000_000).decode("utf-8"))
            servers = parse_list(raw)
            if servers:
                try:
                    os.makedirs(DATA_DIR, exist_ok=True)
                    with open(CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump(raw, f)
                except OSError:
                    pass
                return servers, "iperf3serverlist.net"
        except Exception:
            continue
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            servers = parse_list(json.load(f))
        if servers:
            return servers, "cached list"
    except (OSError, ValueError):
        pass
    return [dict(s) for s in FALLBACK], "built in list (download failed)"


def tcp_rtt(host, port, timeout=1.5):
    """Time of a TCP handshake in ms (DNS lookup not counted), else None."""
    try:
        family, kind, proto, _, addr = socket.getaddrinfo(
            host, port, socket.AF_INET, socket.SOCK_STREAM)[0]
        with socket.socket(family, kind, proto) as s:
            s.settimeout(timeout)
            start = time.perf_counter()
            s.connect(addr)
            return (time.perf_counter() - start) * 1000
    except OSError:
        return None


def probe(server):
    ports = parse_ports(server["ports"])
    rtt = tcp_rtt(server["host"], ports[-1])
    if rtt is None and len(ports) > 1:
        rtt = tcp_rtt(server["host"], ports[0])
    server["rtt"], server["probed"] = rtt, True


def probe_all(servers, progress=None):
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        jobs = [pool.submit(probe, s) for s in servers]
        for done, _ in enumerate(concurrent.futures.as_completed(jobs), 1):
            if progress:
                progress(done, len(jobs))


def ranked(servers):
    """Reachable servers, best first: low ping, with a bonus for 10G+."""
    alive = [s for s in servers if s["rtt"] is not None]
    return sorted(alive, key=lambda s: s["rtt"] if s["gbps"] >= 10 else s["rtt"] * 1.3 + 5)


def server_name(s):
    place = ", ".join(x for x in (s["site"], s["country"]) if x)
    return " - ".join(x for x in (s["provider"], place) if x) or s["host"]


# ================================================================ measuring
def icmp_ping(host):
    """One ping with the system tool, in ms, else None."""
    cmd = ["ping", "-n", "1", "-w", "1000", "-4", host] if WINDOWS else ["ping", "-c", "1", host]
    if sys.platform.startswith("linux"):
        cmd.insert(1, "-4")
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                             timeout=2, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        if "ttl=" in line.lower():          # works on localized Windows too
            m = re.search(r"[=<]\s*([\d.,]+)\s*ms", line)
            if m:
                return float(m.group(1).replace(",", "."))
    return None


def idle_latency(host, port):
    """Returns (ping, jitter, loss percent or None, method)."""
    times = []
    for i in range(8):
        t = icmp_ping(host)
        if t is not None:
            times.append(t)
        elif i == 1 and not times:
            break                           # ICMP blocked or no ping tool
        time.sleep(0.1)
    loss, method = (100.0 * (8 - len(times)) / 8, "icmp") if times else (None, "tcp")
    if not times:
        for _ in range(5):
            t = tcp_rtt(host, port)
            if t is not None:
                times.append(t)
            time.sleep(0.3)
    if not times:
        return None, None, loss, method
    diffs = [abs(b - a) for a, b in zip(times, times[1:])]
    jitter = sum(diffs) / len(diffs) if diffs else 0.0
    return sorted(times)[len(times) // 2], jitter, loss, method


def iperf_features():
    try:
        text = subprocess.run(["iperf3", "-h"], capture_output=True, text=True,
                              errors="replace", timeout=10)
        text = text.stdout + text.stderr
    except (OSError, subprocess.TimeoutExpired):
        text = ""
    return {f for f in ("--forceflush", "--connect-timeout", "--omit") if f in text}


STALLED = "test stalled or was cut off"
UNSTEADY = "%s is unsteady, measuring longer"


def mean(samples):
    """Time weighted average of (end, seconds, mbit) samples."""
    total = sum(dt for _, dt, _ in samples)
    return sum(dt * v for _, dt, v in samples) / total if total > 0 else None


def steady(samples, since=0.0, spread=0.06, drift=0.015):
    """True once the speed has settled: the means of the last three seconds
    agree within `spread`, and the newest second moved the overall average
    by less than `drift`. Tuned on real runs to Vienna, New York and Tokyo:
    download stops after 5 to 7.5 s, within 3.5% of a full 15 s run."""
    pts = [p for p in samples if p[0] > since + 1e-9 and p[1] > 0]
    if not pts or pts[-1][0] - since < 3.0 - 1e-9:
        return False
    newest = pts[-1][0]
    means = []
    for k in range(3):
        chunk = [p for p in pts if newest - k - 1 + 1e-9 < p[0] <= newest - k + 1e-9]
        if not chunk:
            return False
        means.append(mean(chunk))
    middle = sum(means) / 3
    if middle <= 0 or max(means) - min(means) > spread * middle:
        return False
    total = mean(pts)
    before = mean([p for p in pts if p[0] <= newest - 1 + 1e-9])
    return before is not None and abs(total - before) <= drift * total


def finish(proc):
    """End a run early. iperf3 takes SIGINT as "stop now" and tells the
    server, which is then free for the next run. Windows has no SIGINT for
    a child process: there the server notices the closed connections."""
    def later():
        time.sleep(2)
        if proc.poll() is None:
            proc.kill()
    try:
        if WINDOWS:
            proc.kill()
        else:
            proc.send_signal(signal.SIGINT)
            background(later)
    except OSError:
        pass


class Test:
    """One complete speed test, run in a background thread."""

    def __init__(self, app, server=None):
        self.app = app
        self.manual = server
        self.stop = threading.Event()
        self.proc = None
        self.phase, self.status, self.note = "select", "", ""
        self.server = server
        self.ping = self.jitter = self.loss = None
        self.result = {"download": None, "upload": None}
        self.loaded = {"download": None, "upload": None}
        self.used = {"download": "", "upload": ""}
        self.history = {"download": [], "upload": []}
        self.data_mb = 0.0
        self.live = self.progress = 0.0
        self.stalled = set()                # (host, port) that hung in this test
        self.took = {"download": None, "upload": None}   # seconds each direction ran
        self.slots = None                   # samples expected, for the live graph
        self.samples = []                   # samples of the last run
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def abort(self):
        self.stop.set()
        proc = self.proc
        if proc and proc.poll() is None:
            proc.kill()

    # -- one iperf3 run -----------------------------------------------------
    def iperf(self, host, port, direction, seconds, omit=0, until_steady=False,
              span=(0.0, 1.0)):
        """Returns (mbit or None, loaded ping, error, seconds it ran).

        until_steady: stop as soon as steady() agrees (download only: upload
        needs the receiver's total, which only a complete run delivers).
        omit: seconds iperf3 leaves out at the start (upload buffer fill).
        span: the part of the progress bar this run fills."""
        cfg = self.app.settings
        cmd = ["iperf3", "-4", "-c", host, "-p", str(port), "-P", str(cfg["streams"]),
               "-t", str(seconds), "-i", "0.2", "-f", "m"]
        if omit:
            cmd += ["-O", str(omit)]
        if "--forceflush" in self.app.features:
            cmd.append("--forceflush")
        if "--connect-timeout" in self.app.features:
            cmd += ["--connect-timeout", "4000"]
        if direction == "download":
            cmd.append("-R")
        self.proc = proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, errors="replace")
        if self.stop.is_set():
            proc.kill()

        last = [time.time()]
        pings, running = [], threading.Event()

        def watchdog():                     # public servers like to hang
            while proc.poll() is None:
                if time.time() - last[0] > 9:
                    proc.kill()
                time.sleep(0.5)

        def pinger():                       # latency while the line is busy
            while proc.poll() is None:
                if running.is_set():
                    t = icmp_ping(host)
                    if t is not None:
                        pings.append(t)
                time.sleep(0.5)

        threading.Thread(target=watchdog, daemon=True).start()
        threading.Thread(target=pinger, daemon=True).start()

        warmup = 0.0 if omit else min(2.0, seconds * 0.25)
        recent = collections.deque(maxlen=5)
        self.samples = samples = []
        received = error = stopped = None
        pushed = 0.0                        # upload: Mbit handed to the sockets
        skipped = [0.0, 0.0]                # omitted start: seconds, Mbit
        before = len(self.history[direction])
        self.slots = before + seconds * 5
        fresh = span[0] == 0.0              # a second round keeps showing the last value
        for line in proc.stdout:
            last[0] = time.time()
            if stopped is not None:
                continue                    # stopped early, let it wind down
            if line.startswith("iperf3:") and "error" in line:
                error = line.split("error - ", 1)[-1].strip()
                continue
            m = LINE_RE.match(line.strip())
            if not m or (cfg["streams"] > 1 and m.group(1) != "SUM"):
                continue
            start, end = float(m.group(2)), float(m.group(3))
            mbit, tail = float(m.group(4)), m.group(5)
            if "receiver" in tail:
                received = mbit
                continue
            if "sender" in tail:
                continue
            running.set()
            if not samples and not skipped[0] and self.status.startswith("retrying"):
                self.status = ""            # this try works: drop the old error
            dt = end - start
            self.data_mb += mbit * dt / 8
            if "omitted" in tail:
                # Shown, but not counted: the receiver's total leaves it out too.
                skipped[0] += dt
                skipped[1] += mbit * dt
                if fresh:
                    self.live = skipped[1] / skipped[0] * min(1.0, skipped[0] / 2.0)
                self.progress = span[0] + (span[1] - span[0]) * skipped[0] / (omit + seconds)
                continue
            samples.append((end, dt, mbit))
            if direction == "upload" and end > 0:
                # Our send rate swings wildly while socket buffers fill (500+
                # on a 300 line): show the running average, eased in.
                pushed += mbit * dt
                ease = min(1.0, end / warmup) if warmup and fresh else 1.0
                self.live = pushed / end * ease
            else:
                recent.append(mbit)
                self.live = sum(recent) / len(recent)
            self.history[direction].append(mbit)
            done = min(1.0, (skipped[0] + end) / (omit + seconds))
            if until_steady:
                # Most runs settle soon after the warm up: aim for that, and
                # once it is clearly unsteady, show the way to the full length.
                done = min(1.0, end / min(seconds, max(warmup + 3.5, end * 1.4)))
                self.slots = before + 5 * int(warmup + 4 if end < warmup + 4 else seconds)
                if steady(samples, warmup):
                    stopped, done = end, 1.0
                    finish(proc)
                elif end >= warmup + 6 and not self.status:
                    self.status = UNSTEADY % direction
            self.progress = span[0] + (span[1] - span[0]) * done
        proc.wait()
        proc.stdout.close()
        if self.status == UNSTEADY % direction:
            self.status = ""

        average = mean([p for p in samples if p[0] > warmup + 1e-9])
        covered = samples[-1][0] if samples else 0.0

        # Download samples are measured on our side: average them without the
        # TCP warm up. Upload samples only show what we pushed into buffers,
        # so there the receiver's own total is the number to trust.
        complete = stopped is not None or covered >= seconds * 0.9
        if direction == "download":
            value = average if complete else None
            value = value if value is not None else received
        else:
            value = received
        if value is None and covered >= seconds * 0.6 and average is not None:
            value = average                 # died near the end: keep the data
            self.note = "%s: server cut off early, result is from partial data" % direction
        if value is not None and value <= 0:
            value, error = None, error or "no data got through"
        loaded = sorted(pings)[len(pings) // 2] if pings else None
        took = stopped if stopped is not None else skipped[0] + covered
        return value, loaded, error or STALLED, took

    def once(self, host, port, direction):
        """One measurement of one direction, as long as the duration setting says."""
        duration = self.app.settings["duration"]
        if duration != "optimal":
            value, loaded, error, took = self.iperf(host, port, direction, duration)
        elif direction == "download":
            value, loaded, error, took = self.iperf(host, port, direction, OPTIMAL_MAX,
                                                    until_steady=True)
        else:
            value, loaded, error, took = self.optimal_upload(host, port)
        if value is not None:
            self.took[direction] = took
        return value, loaded, error

    def optimal_upload(self, host, port):
        """Upload can't simply stop early: only the receiver's total is
        trustworthy, and it comes at the end of a complete run. So its length
        follows the download (a line that settled fast is mostly steady both
        ways), and a run that stayed unsteady gets a second, longer round."""
        omit = OMIT if "--omit" in self.app.features else 0
        low, high = OPTIMAL_UP
        down = self.took["download"] or OPTIMAL_MAX
        seconds = int(min(high, max(low, math.ceil(down)))) + (0 if omit else OMIT)
        value, loaded, error, took = self.iperf(host, port, "upload", seconds, omit,
                                                span=(0.0, 0.75))
        if value is None or self.stop.is_set():
            return value, loaded, error, took
        if steady(self.samples, 0.0 if omit else 2.0, spread=0.10, drift=0.03):
            return value, loaded, error, took
        self.status = UNSTEADY % "upload"
        self.stop.wait(1.0)
        more, loaded2, _, took2 = self.iperf(host, port, "upload", high, omit,
                                             span=(0.75, 1.0))
        self.status = ""
        if more is None:
            return value, loaded, error, took
        pings = [p for p in (loaded, loaded2) if p is not None]
        both = (value * seconds + more * high) / (seconds + high)
        return both, (sum(pings) / len(pings) if pings else None), None, took + took2

    # -- one direction with retries -----------------------------------------
    def attempt(self, server, direction, tries):
        ports = parse_ports(server["ports"])
        random.shuffle(ports)               # fewer "server is busy" collisions
        ports.sort(key=lambda p: (server["host"], p) in self.stalled)
        error = "not reachable"
        for i in range(tries):
            if self.stop.is_set():
                break
            self.server = server
            self.phase, self.live, self.progress = direction, 0.0, 0.0
            self.history[direction] = []
            port = ports[i % len(ports)]
            value, loaded, error = self.once(server["host"], port, direction)
            if value is not None:
                return value, loaded, None
            if error == STALLED:            # some public ports always hang
                self.stalled.add((server["host"], port))
            self.status = "retrying: " + error[:56]
            self.stop.wait(1.5)
        return None, None, error

    def measure(self, direction, candidates):
        tries = 4 if self.manual else 2
        error = "no server to test against"
        for server in candidates:
            if self.stop.is_set():
                return False
            value, loaded, error = self.attempt(server, direction, tries)
            if value is not None:
                self.result[direction], self.loaded[direction] = value, loaded
                self.used[direction] = server_name(server)
                self.status, self.live, self.progress = "", value, 1.0
                return server
        self.status = error[:70]
        return False

    def verify_upload(self, first, candidates):
        """An upload far below the download is often the test server's fault."""
        down, up = self.result["download"], self.result["upload"]
        if not self.app.settings["verify_upload"] or up >= down * 0.25:
            return
        if self.manual:
            self.note = "upload looks low: try another server before blaming your line"
            return
        best = (up, self.loaded["upload"], self.used["upload"], self.history["upload"],
                self.took["upload"])
        tested = 1
        for server in [c for c in candidates if c["host"] != first["host"]][:2]:
            if self.stop.is_set() or best[0] >= down * 0.25:
                break
            self.status = "upload looks low, checking a second server"
            value, loaded, _ = self.attempt(server, "upload", 1)
            if value is not None:
                tested += 1
                if value > best[0]:
                    best = (value, loaded, server_name(server), self.history["upload"],
                            self.took["upload"])
        (self.result["upload"], self.loaded["upload"],
         self.used["upload"], self.history["upload"], self.took["upload"]) = best
        self.status, self.live = "", best[0]
        if tested > 1:
            self.note = "upload: best of %d servers (%s)" % (tested, best[2])

    # -- the whole test -----------------------------------------------------
    def run(self):
        try:
            if self.manual:
                candidates = [self.manual]
            else:
                self.status = "loading server list"
                self.app.ensure_servers()
                servers = self.app.servers

                def progress(done, total):
                    self.progress = done / total
                    self.status = "finding the best server  %d/%d" % (done, total)

                probe_all(servers, progress)
                candidates = ranked(servers)[:6]
                if not candidates:
                    raise RuntimeError("no server reachable, check your connection")
            if self.stop.is_set():
                return
            self.server, self.status, self.phase = candidates[0], "", "ping"
            first_port = parse_ports(self.server["ports"])[-1]
            self.ping, self.jitter, self.loss, _ = idle_latency(self.server["host"], first_port)

            good = self.measure("download", candidates)
            if good:
                self.stop.wait(1.0)
                order = [good] + [c for c in candidates if c is not good]
                good_up = self.measure("upload", order)
                if good_up:
                    self.verify_upload(good_up, order)
                    self.server = good
            if self.stop.is_set():
                return
            if self.result["download"] is None:
                self.phase = "error"
            else:
                self.phase = "done"
                self.app.record(self)
        except FileNotFoundError:
            self.status, self.phase = "iperf3 is not installed", "error"
        except Exception as exc:
            self.status, self.phase = str(exc)[:70], "error"


# =============================================================== connection
VPN_WORDS = ("wireguard", "wintun", "tap-windows", "openvpn", "tailscale", "zerotier",
             "vpn", "nordlynx", "fortinet", "anyconnect", "pangp")
VM_WORDS = ("virtio", "vmxnet", "hyper-v network adapter", "xen net", "elastic network",
            "google virtual", "parallels", "virtualbox")
FIBER_WORDS = ("ftth", "fttb", "fttp", "ftto", "fiber", "fibre", "glasfaser", "gpon",
               "xgspon", "fibra")
CABLE_WORDS = ("cable", "kabel", "docsis", "hfc", "coax", "hsd1")
DSL_WORDS = ("dsl", "adsl", "vdsl", "xdsl", "sdsl")
MOBILE_WORDS = ("mobile", "mobil", "lte", "4g", "5g", "3g", "gprs", "umts", "cellular")
SAT_WORDS = ("starlink", "spacex", "viasat", "hughesnet", "oneweb", "skydsl", "eutelsat")
DC_WORDS = ("hetzner", "ovh", "digitalocean", "amazon", "aws", "linode", "akamai", "vultr",
            "contabo", "netcup", "ionos", "scaleway", "leaseweb", "m247", "choopa", "oracle",
            "alibaba", "tencent", "hostinger", "clouvider", "hostkey", "datacamp", "microsoft",
            "google", "datacenter", "hosting", "colo")
WIFI_GEN = {"n": "Wi-Fi 4", "ac": "Wi-Fi 5", "ax": "Wi-Fi 6", "be": "Wi-Fi 7"}
SERVICE_RE = re.compile(r"^urn:[A-Za-z0-9.:\-]+$")
PLAN_TIERS = [1, 2, 4, 6, 8, 10, 16, 20, 25, 30, 40, 50, 60, 75, 100, 150, 175, 200, 250,
              300, 400, 500, 600, 750, 1000, 1200, 1500, 2000, 2500, 4000, 5000, 8000, 10000,
              25000]
PORT_SPEEDS = {10, 100, 1000, 2500, 5000, 10000, 25000}
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def background(fn, *args):
    """Run fn in a daemon thread. Errors are dropped: a traceback would land
    in the middle of the screen."""
    def work():
        try:
            fn(*args)
        except BaseException:
            pass
    threading.Thread(target=work, daemon=True).start()


def safe(fn, *args):
    """Run a detection step: any failure just means "unknown"."""
    try:
        return fn(*args) or {}
    except Exception:
        return {}


def run_quiet(cmd, timeout=6):
    """Output of a helper program, '' if it is missing or fails."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def read_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(65536)
    except OSError:
        return ""


def source_ip(family, target):
    """The local address the system would use to reach target. Sends nothing."""
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect((target, 53))
            return s.getsockname()[0]
    except OSError:
        return None


def words_of(*texts):
    return re.split(r"[^a-z0-9]+", " ".join(t for t in texts if t).lower())


def has_word(tokens, words):
    return any(tok == w or (len(w) >= 4 and tok.startswith(w)) for tok in tokens for w in words)


def windows_link():
    script = ("$r = Find-NetRoute -RemoteIPAddress 1.1.1.1 -ErrorAction SilentlyContinue | "
              "Select-Object -Last 1; if ($r) { $a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex; "
              "[pscustomobject]@{gw=$r.NextHop; desc=$a.InterfaceDescription; "
              "media=\"$($a.MediaType) $($a.PhysicalMediaType)\"; rx=$a.ReceiveLinkSpeed; "
              "tx=$a.TransmitLinkSpeed} | ConvertTo-Json -Compress }")
    out = run_quiet(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 12)
    data = json.loads(out.strip() or "{}")
    desc, media = clean(data.get("desc")), str(data.get("media") or "").lower()
    d = desc.lower()
    if any(w in d for w in VPN_WORDS):
        kind = "vpn"
    elif "ndis" in d or "apple mobile device" in d:
        kind = "tether"
    elif "wireless wan" in media or "mobile broadband" in d or "wwan" in d:
        kind = "cellular"
    elif "802.11" in media or "wi-fi" in d or "wireless" in d:
        kind = "wifi"
    elif any(w in d for w in VM_WORDS):
        kind = "virtual"
    else:
        kind = "ethernet"
    link = {"kind": kind, "device": desc, "gateway": str(data.get("gw") or "")}
    for key in ("rx", "tx"):
        try:
            if float(data.get(key) or 0) > 0:
                link[key] = float(data[key]) / 1e6
        except (TypeError, ValueError):
            pass
    if kind == "wifi":                      # labels are localized, the values are not
        text = run_quiet(["netsh", "wlan", "show", "interfaces"], 5)
        radio = re.search(r"802\.11(ax|ac|be|n)\b", text)
        signal = re.search(r"(\d{1,3})\s*%", text)
        if radio:
            link["radio"] = radio.group(1)
        if signal:
            link["signal"] = min(100, int(signal.group(1)))
    return link


def linux_link():
    best = None
    for line in read_file("/proc/net/route").splitlines()[1:]:
        f = line.split()
        if len(f) > 6 and f[1] == "00000000" and int(f[3], 16) & 2:
            if best is None or int(f[6]) < int(best[6]):
                best = f
    if not best:
        return {}
    iface = best[0]
    gateway = socket.inet_ntoa(struct.pack("<I", int(best[2], 16)))
    base = "/sys/class/net/" + iface
    driver = os.path.basename(os.path.realpath(base + "/device/driver")) \
        if os.path.exists(base + "/device/driver") else ""
    if iface.startswith(("wg", "tun", "tap", "tailscale", "zt", "nordlynx", "proton")):
        kind = "vpn"
    elif iface.startswith("ppp"):
        kind = "ppp"
    elif iface.startswith(("wwan", "wwp", "rmnet", "ccmni")) or driver in (
            "qmi_wwan", "cdc_mbim", "option", "huawei_cdc_ncm"):
        kind = "cellular"
    elif driver in ("rndis_host", "ipheth"):
        kind = "tether"
    elif os.path.exists(base + "/wireless") or os.path.exists(base + "/phy80211"):
        kind = "wifi"
    elif driver in ("virtio_net", "vmxnet3", "xen_netfront", "hv_netvsc", "ena", "gve") \
            or not os.path.exists(base + "/device"):
        kind = "virtual"
    else:
        kind = "ethernet"
    link = {"kind": kind, "device": clean(iface + (" (%s)" % driver if driver else "")),
            "gateway": gateway}
    try:
        speed = int(read_file(base + "/speed").strip() or 0)
        if 0 < speed < 1000000:
            link["rx"] = link["tx"] = float(speed)
    except ValueError:
        pass
    if kind == "wifi":
        for line in read_file("/proc/net/wireless").splitlines():
            if line.strip().startswith(iface + ":"):
                quality = float(line.split()[2].rstrip("."))
                link["signal"] = int(min(100, quality * 100 / 70))
        text = run_quiet(["iw", "dev", iface, "link"], 3)
        rx = re.search(r"rx bitrate:\s*([\d.]+)", text)
        tx = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s(.*)", text)
        if tx:
            link["tx"] = float(tx.group(1))
            link["rx"] = float(rx.group(1)) if rx else link["tx"]
            mode = tx.group(2)
            link["radio"] = ("be" if "EHT" in mode else "ax" if "HE-" in mode
                             else "ac" if "VHT" in mode else "n" if "MCS" in mode else None)
    return link


def mac_link():
    route = run_quiet(["route", "-n", "get", "default"], 3)
    iface = re.search(r"interface:\s*(\S+)", route)
    gateway = re.search(r"gateway:\s*(\S+)", route)
    if not iface:
        return {}
    ports = run_quiet(["networksetup", "-listallhardwareports"], 3)
    port = re.search(r"Hardware Port:\s*([^\n]+)\nDevice:\s*%s\b" % re.escape(iface.group(1)), ports)
    name = port.group(1).lower() if port else ""
    kind = ("wifi" if "wi-fi" in name or "airport" in name else "tether" if "iphone" in name
            else "vpn" if iface.group(1).startswith("utun") else "ethernet")
    return {"kind": kind, "device": clean(iface.group(1)),
            "gateway": gateway.group(1) if gateway else ""}


def local_link():
    if WINDOWS:
        link = windows_link()
    elif sys.platform == "darwin":
        link = mac_link()
    else:
        link = linux_link()
    gateway = link.get("gateway", "")
    if link.get("kind") == "wifi" and gateway == "172.20.10.1":
        link["kind"], link["label"] = "tether", "iPhone hotspot"
    elif link.get("kind") == "wifi" and gateway == "192.168.43.1":
        link["kind"], link["label"] = "tether", "Android hotspot"
    link["ip"] = source_ip(socket.AF_INET, "1.1.1.1")
    return link


def local_get(url, data=None, headers=None, timeout=1.5):
    """HTTP to the router: no proxy, small answers only."""
    req = urllib.request.Request(url, data, dict(headers or {}, **{"User-Agent": "speedtui"}))
    with LOCAL_HTTP.open(req, timeout=timeout) as r:
        return r.read(300_000).decode("utf-8", "replace")


def soap(url, service, action):
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            '<u:%s xmlns:u="%s"/></s:Body></s:Envelope>' % (action, service))
    text = local_get(url, body.encode(), {"Content-Type": 'text/xml; charset="utf-8"',
                                          "SOAPAction": '"%s#%s"' % (service, action)})
    return dict(re.findall(r"<(New\w+)>([^<]*)</", text))


def ssdp_location(gateway, timeout=1.5):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           "MX: 1\r\nST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n")
    end = time.time() + timeout
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(msg.encode(), ("239.255.255.250", 1900))
        while time.time() < end:
            try:
                data, addr = s.recvfrom(2048)
            except OSError:
                break
            m = re.search(r"(?im)^location:\s*(http://\S+)", data.decode("latin-1"))
            if addr[0] == gateway and m and urlparse(m.group(1)).hostname == gateway:
                return m.group(1)
    return None


def router_info(gateway):
    """Model, uplink type and line rates from the router's UPnP (read only)."""
    try:
        if not ipaddress.ip_address(gateway).is_private:
            return {}
    except ValueError:
        return {}
    where, xml = None, ""
    for template in ("http://%s:49000/igddesc.xml", "http://%s:5000/rootDesc.xml",
                     "http://%s:1900/rootDesc.xml"):
        try:
            xml = local_get(template % gateway, timeout=1.0)
            where = template % gateway
            break
        except Exception:
            continue
    if not where:
        where = ssdp_location(gateway)
        xml = local_get(where) if where else ""
    model = re.search(r"<modelName>([^<]+)</modelName>", xml) or \
        re.search(r"<friendlyName>([^<]+)</friendlyName>", xml)
    if not model:
        return {}
    info = {"model": clean(model.group(1))}
    for svc in re.findall(r"<service>(.*?)</service>", xml, re.S):
        kind = re.search(r"<serviceType>\s*([^<\s]+)", svc)
        ctl = re.search(r"<controlURL>\s*([^<\s]+)", svc)
        if not (kind and ctl and SERVICE_RE.match(kind.group(1))):
            continue
        url = urljoin(where, ctl.group(1))
        if urlparse(url).hostname != gateway:
            continue                        # never let the router send us elsewhere
        kind = kind.group(1)
        try:
            if "WANCommonInterfaceConfig" in kind:
                props = soap(url, kind, "GetCommonLinkProperties")
                info["access"] = clean(props.get("NewWANAccessType"))
                for key, name in (("down", "NewLayer1DownstreamMaxBitRate"),
                                  ("up", "NewLayer1UpstreamMaxBitRate")):
                    rate = int(props.get(name) or 0)
                    if rate > 0:
                        info[key] = rate / 1e6
            elif "WANIPConnection" in kind or "WANPPPConnection" in kind:
                ext = soap(url, kind, "GetExternalIPAddress").get("NewExternalIPAddress", "")
                info["external_ip"] = str(ipaddress.ip_address(ext.strip()))
        except Exception:
            continue
    return info


def public_info():
    """Provider, ASN and public IP from ipinfo.io, else ipwho.is."""
    info = None
    for url in ("https://ipinfo.io/json", "https://ipwho.is/"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "speedtui/" + VERSION})
            with urllib.request.urlopen(req, timeout=4) as r:
                d = json.loads(r.read(100_000).decode("utf-8", "replace"))
            if "org" in d:                  # ipinfo: "AS3320 Deutsche Telekom AG"
                m = re.match(r"AS(\d+)\s+(.*)", str(d["org"]))
                asn, org = (m.group(1), m.group(2)) if m else ("", d["org"])
                country = d.get("country")
            else:
                c = d.get("connection") or {}
                asn, org = str(c.get("asn") or ""), c.get("isp") or c.get("org")
                country = d.get("country_code")
            info = {"ip": str(ipaddress.ip_address(str(d.get("ip")).strip())),
                    "asn": asn if asn.isdigit() else "", "org": clean(org),
                    "city": clean(d.get("city")), "country": clean(country)[:2]}
            break
        except Exception:
            continue
    if not info:
        return {}
    box = []

    def lookup():
        try:
            box.append(socket.gethostbyaddr(info["ip"])[0])
        except Exception:
            pass
    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(2)
    if box and HOST_RE.match(box[0]):
        info["hostname"] = box[0][:80]
    return info


class Connection:
    """What we can learn about the line before testing, filled in a thread."""

    def __init__(self, lookup=True):
        self.local, self.router, self.public = {}, {}, {}
        self.ipv6 = None
        self.state = {"local": "checking", "router": "checking",
                      "public": "checking" if lookup else "off"}
        background(self.run, lookup)

    def run(self, lookup):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            public = pool.submit(safe, public_info) if lookup else None
            self.local = safe(local_link)
            self.state["local"] = "done"
            v6 = source_ip(socket.AF_INET6, "2606:4700:4700::1111")
            try:
                self.ipv6 = bool(v6) and ipaddress.ip_address(v6.split("%")[0]).is_global
            except ValueError:
                self.ipv6 = False
            self.router = safe(router_info, self.local.get("gateway", ""))
            self.state["router"] = "done"
            if public:
                self.public = public.result()
                self.state["public"] = "done"

    def lookup_public(self):
        def work():
            self.state["public"] = "checking"
            self.public = safe(public_info)
            self.state["public"] = "done"
        background(work)


def rate_text(mbit):
    if mbit >= 1000:
        return "%g Gbit/s" % round(mbit / 1000, 1)
    return "%g Mbit/s" % round(mbit, 0 if mbit >= 10 else 1)


def link_text(link):
    names = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "cellular": "Mobile modem",
             "tether": "Phone tethering", "vpn": "VPN tunnel", "virtual": "Virtual network card",
             "ppp": "PPP link"}
    if not link.get("kind"):
        return ""
    parts = [link.get("label") or names.get(link["kind"], "Unknown")]
    if link.get("radio") in WIFI_GEN and not link.get("label"):
        parts[0] = "%s (802.11%s)" % (WIFI_GEN[link["radio"]], link["radio"])
    if link.get("rx"):
        parts.append("%s link" % rate_text(link["rx"]))
    if link.get("signal") is not None:
        parts.append("signal %d%%" % link["signal"])
    return ", ".join(parts)


def classify(conn, down=None, up=None):
    """Best guess at the access technology: (label, reason)."""
    local, router, public = conn.local, conn.router, conn.public
    kind = local.get("kind")
    model, access = router.get("model", ""), router.get("access", "").lower()
    tokens = words_of(public.get("hostname"), public.get("org"))
    if kind == "vpn":
        return "Hidden by VPN", "a VPN is in use, so tests show the VPN path"
    if kind == "cellular":
        return "Mobile (LTE/5G)", "this device uses a mobile broadband modem"
    if kind == "tether":
        return "Mobile (phone)", "connected through " + (local.get("label") or "a phone")
    if has_word(words_of(model), ("lte", "4g", "5g")):
        return "Mobile (LTE/5G)", "your router is a %s" % model
    if has_word(words_of(model, access), ("fiber", "fibre")):
        return "Fiber", "your router is a %s" % model
    if has_word(words_of(model, access), ("cable", "docsis")):
        return "Cable", "your router is a %s" % model
    if "dsl" in access:
        return "DSL", "your router reports a DSL line"
    for words, label in ((SAT_WORDS, "Satellite"), (FIBER_WORDS, "Fiber"), (CABLE_WORDS, "Cable"),
                         (DSL_WORDS, "DSL"), (MOBILE_WORDS, "Mobile (LTE/5G)")):
        if has_word(tokens, words) or (label == "Satellite" and public.get("asn") == "14593"):
            return label, "from your provider's network name"
    if has_word(tokens, DC_WORDS):
        return "Data center", "your provider is a hosting company"
    if kind == "virtual":
        return "Server or virtual machine", "the network card is virtual, the line behind it is hidden"
    if down and up and down >= 30 and up / down >= 0.75:
        return "Fiber (likely)", "upload matches download, which is typical of fiber"
    if access == "ethernet":
        return "Not sure", "your router uses a separate modem (fiber or cable)"
    if down and up and up / down < 0.35:
        return "Not sure", "an asymmetric line: cable, DSL or fiber"
    return "Unknown", "no hints found"


def plan_tier(mbit):
    for tier in PLAN_TIERS:
        if tier >= mbit / 1.1:              # providers often deliver up to 10% more
            return tier
    return int(round(mbit, -2))


def plan(conn, down=None, up=None):
    """The booked bandwidth: (text, reason)."""
    r = conn.router
    if r.get("down") and r.get("up") and not (
            r.get("access", "").lower() == "ethernet"
            and round(r["down"]) in PORT_SPEEDS and round(r["up"]) in PORT_SPEEDS):
        return "%s / %s" % (rate_text(r["down"]).replace(" Mbit/s", ""), rate_text(r["up"])), \
            "reported by your router"
    if down is None:
        if conn.state["router"] == "checking":
            return "", "asking your router"
        return "", "the router does not report it, the test will estimate it"
    td, tu = plan_tier(down), plan_tier(up or 0)
    text = "about %s / %s Mbit/s" % (td, tu) if up else "about %s Mbit/s down" % td
    return text + (", symmetric" if up and td == tu else ""), "estimated from this test"


def limits(conn, down, up):
    """Things on this side that may hold the result back."""
    notes = []
    link, router = conn.local, conn.router
    rate = link.get("rx")
    if link.get("kind") == "wifi" and rate and down and down >= rate * 0.55:
        notes.append("Wi-Fi (%s link) may be the limit: try a cable" % rate_text(rate))
    if link.get("kind") == "ethernet" and rate and down and down >= rate * 0.85:
        notes.append("your %s network port is the limit" % rate_text(rate))
    ext = router.get("external_ip")
    if ext:
        addr = ipaddress.ip_address(ext)
        if addr in ipaddress.ip_network("100.64.0.0/10"):
            notes.append("carrier-grade NAT: no public IPv4 of your own")
        elif addr.is_private:
            notes.append("double NAT: your router sits behind another router")
    return notes


def bloat_grade(test):
    """Extra latency under load and a grade like the common bufferbloat tests."""
    loaded = [v for v in test.loaded.values() if v is not None]
    if test.ping is None or not loaded:
        return None, ""
    extra = max(0.0, max(loaded) - test.ping)
    for limit, grade in ((5, "A+"), (30, "A"), (60, "B"), (200, "C"), (400, "D")):
        if extra < limit:
            return extra, grade
    return extra, "F"


def good_for(test, extra):
    down, up = test.result["download"] or 0, test.result["upload"] or 0
    ping, jitter = test.ping or 999, test.jitter or 0
    uses = []
    if down >= 100:
        uses.append("several 4K streams")
    elif down >= 25:
        uses.append("4K streaming")
    elif down >= 5:
        uses.append("HD streaming")
    if down >= 3 and up >= 3 and ping < 150 and jitter < 30:
        uses.append("video calls")
    if ping < 50 and jitter < 15 and (extra is None or extra < 60):
        uses.append("online gaming")
    if up >= 50:
        uses.append("large uploads")
    return uses


# ================================================================== drawing
class Screen:
    """A grid of (char, fg, bg, bold). bg None means the page background."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.cells = [[(" ", TEXT, None, False)] * w for _ in range(h)]

    def put(self, x, y, ch, fg=TEXT, bg=None, bold=False):
        if 0 <= x < self.w and 0 <= y < self.h:
            self.cells[y][x] = (ch, fg, bg if bg is not None else self.cells[y][x][2], bold)

    def text(self, x, y, s, fg=TEXT, bg=None, bold=False, limit=None):
        s = fit(s, limit) if limit is not None else s
        for i, ch in enumerate(s):
            self.put(x + i, y, ch, fg, bg, bold)
        return x + len(s)

    def right(self, x2, y, s, fg=TEXT, bold=False):
        self.text(x2 - len(s), y, s, fg, bold=bold)

    def center(self, cx, y, s, fg=TEXT, bold=False):
        self.text(cx - len(s) // 2, y, s, fg, bold=bold)

    def fill(self, x, y, w, bg):
        for i in range(w):
            if 0 <= x + i < self.w and 0 <= y < self.h:
                ch, fg, _, bold = self.cells[y][x + i]
                self.cells[y][x + i] = (ch, fg, bg, bold)

    def hline(self, x, y, w, color=LINE, ch="─"):
        self.text(x, y, ch * max(0, w), color)


def fit(s, n):
    s = str(s)
    return s if len(s) <= n else (s[:max(0, n - 1)] + "…" if n > 0 else "")


def wrap(s, width):
    return textwrap.wrap(str(s), max(8, width)) or [""]


def x256(c):
    r, g, b = c
    if max(c) - min(c) < 10:
        return 232 + max(0, min(23, round((r - 8) / 10)))
    return 16 + 36 * round(r / 51) + 6 * round(g / 51) + round(b / 51)


class Terminal:
    """Writes frames, only the lines that changed. Truecolor unless told not to."""

    def __init__(self):
        self.prev = None
        self.truecolor = (os.environ.get("TERM_PROGRAM") != "Apple_Terminal"
                          and os.environ.get("SPEEDTUI_COLORS") != "256")

    def sgr(self, fg, bg, bold):
        if self.truecolor:
            return "\x1b[0;%s38;2;%d;%d;%d;48;2;%d;%d;%dm" % ((("1;" if bold else ""),) + fg + bg)
        return "\x1b[0;%s38;5;%d;48;5;%dm" % ("1;" if bold else "", x256(fg), x256(bg))

    def row(self, cells):
        out, last = [], None
        for ch, fg, bg, bold in cells:
            bg = bg or BG
            if ch == " " and last and last[1] == bg:
                out.append(ch)
                continue
            if (fg, bg, bold) != last:
                last = (fg, bg, bold)
                out.append(self.sgr(*last))
            out.append(ch)
        out.append(self.sgr(TEXT, BG, False) + "\x1b[K")
        return "".join(out)

    def draw(self, screen):
        lines = [self.row(r) for r in screen.cells]
        full = self.prev is None or len(self.prev) != len(lines) or self.width != screen.w
        out = ["\x1b[?2026h"]
        if full:
            out.append(self.sgr(TEXT, BG, False) + "\x1b[2J")
        for y, line in enumerate(lines):
            if full or self.prev[y] != line:
                out.append("\x1b[%d;1H%s" % (y + 1, line))
        out.append("\x1b[?2026l")
        self.prev, self.width = lines, screen.w
        sys.stdout.write("".join(out))
        sys.stdout.flush()


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


class Canvas:
    """Draws in dots, 2 per column and 4 per row (square), and maps them to
    quadrant blocks (smooth), braille dots, or half blocks (works everywhere)."""
    BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
    QUADS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"

    def __init__(self, mode):
        self.mode = mode
        self.mask, self.color = {}, {}

    def dot(self, px, py, color):
        px, py = int(px), int(py)
        key = (px // 2, py // 4)
        if self.mode == "braille":
            bit = self.BRAILLE[py % 4][px % 2]
        elif self.mode == "smooth":
            bit = (1, 2, 4, 8)[(py % 4 >= 2) * 2 + px % 2]
        else:
            bit = 1 if py % 4 < 2 else 2
        self.mask[key] = self.mask.get(key, 0) | bit
        self.color[key] = color

    def blit(self, screen):
        for (x, y), m in self.mask.items():
            ch = (chr(0x2800 + m) if self.mode == "braille" else
                  self.QUADS[m] if self.mode == "smooth" else " ▀▄█"[m])
            screen.put(x, y, ch, self.color[(x, y)])


def bars(screen, x, y, w, h, values, theme, mode, total=None):
    """Bottom aligned bar chart with 8 steps per row and a vertical gradient.
    total = samples expected, so a running test fills from left to right."""
    if not values or w <= 0 or h <= 0:
        return
    total = max(total or len(values), len(values))
    cols = []
    for i in range(w):
        a, b = int(i * total / w), int((i + 1) * total / w)
        chunk = values[a:max(a + 1, b)]
        if not chunk:
            break
        cols.append(sum(chunk) / len(chunk))
    ordered = sorted(values)
    top = (ordered[int(0.95 * (len(ordered) - 1))] * 1.15) or 1   # spikes are clipped
    steps = "▄█" if mode == "blocks" else "▁▂▃▄▅▆▇█"
    n = len(steps)
    for i, v in enumerate(cols):
        level = min(1.0, v / top) * h * n
        for row in range(h):
            part = level - row * n
            if part <= 0:
                break
            ch = "█" if part >= n else steps[max(1, int(round(part))) - 1]
            shade = (row + 1) / h            # fades into the page toward the bottom
            screen.put(x + i, y + h - 1 - row, ch,
                       mix(mix(BG, theme[0], 0.55), theme[1], shade ** 1.5))


GLYPHS = {
    "0": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("####.", "....#", "....#", ".###.", "....#", "....#", "####."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    ".": ("..", "..", "..", "..", "..", "##", "##"),
    "-": ("....", "....", "....", "####", "....", "....", "...."),
    "G": (".####", "#....", "#....", "#..##", "#...#", "#...#", ".###."),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
}


def big_width(text, scale=1):
    glyphs = [GLYPHS[c] for c in text if c in GLYPHS]
    return sum(len(g[0]) * scale for g in glyphs) + scale * max(0, len(glyphs) - 1)


def big(screen, x, y, text, top, bottom, scale=1):
    """Pixel font from half blocks, two pixels per cell, with a vertical gradient."""
    rows = ["" for _ in range(7 * scale)]
    for i, c in enumerate(c for c in text if c in GLYPHS):
        for r in range(7 * scale):
            rows[r] += ("." * scale if i else "") + "".join(p * scale for p in GLYPHS[c][r // scale])
    height = len(rows)
    shade = [mix(top, bottom, p / max(1, height - 1)) for p in range(height + 1)]
    for j in range((height + 1) // 2):
        upper, lower = rows[2 * j], rows[2 * j + 1] if 2 * j + 1 < height else ""
        for i, p in enumerate(upper):
            q = lower[i] if i < len(lower) else "."
            if p == "#" and q == "#":
                screen.put(x + i, y + j, "▀", shade[2 * j], shade[2 * j + 1])
            elif p == "#":
                screen.put(x + i, y + j, "▀", shade[2 * j])
            elif q == "#":
                screen.put(x + i, y + j, "▄", shade[2 * j + 1])
    return (height + 1) // 2


def position(value, ticks):
    """Value to 0..1 on the non linear scale. Above the maximum it stays at 1."""
    n = len(ticks) - 1
    for i in range(n):
        if value <= ticks[i + 1]:
            return (i + max(0.0, value - ticks[i]) / (ticks[i + 1] - ticks[i])) / n
    return 1.0


def auto_scale(peak):
    for top in sorted(SCALES):
        if peak <= top * 1.02:
            return top
    return max(SCALES)


def short(v):
    return "%gk" % (v / 1000) if v >= 1000 else "%g" % v


def number(v):
    if v is None:
        return "-"
    return "%.0f" % v if v >= 1000 else "%.1f" % v if v >= 10 else "%.2f" % v


def hero(v):
    """The big number: fewer digits, they are easier to read at a glance."""
    if v is None:
        return "-"
    return "%.0f" % v if v >= 100 else "%.1f" % v if v >= 10 else "%.2f" % v


SWEEP, START = 260.0, 220.0                 # gauge arc in degrees, open at the bottom
_ARCS = {}


def arc_dots(r, thick):
    """Dot offsets of the arc, sorted along it: [(t 0..1, dx, dy)]."""
    key = (r, thick)
    if key not in _ARCS:
        dots = {}
        steps = int(math.radians(SWEEP) * r * 2.5) + 1
        for k in range(thick):
            for i in range(steps + 1):
                a = math.radians(START - SWEEP * i / steps)
                p = (round((r - k) * math.cos(a)), round(-(r - k) * math.sin(a)))
                dots.setdefault(p, i / steps)
        _ARCS[key] = sorted((t, x, y) for (x, y), t in dots.items())
    return _ARCS[key]


class Gauge:
    """Where a gauge fits in a box, in dots (2 per column, 4 per row)."""

    def __init__(self, x, y, w, h, ticks=True):
        mx, my = (12, 7) if ticks else (2, 2)
        r_h = (h * 4 - my - 4) / 1.68
        r_w = (w * 2 - 2 * mx) / 2
        self.r = int(max(10, min(r_h, r_w, 96)))
        self.thick = max(2, self.r // 11)
        used = (self.r * 1.68 + my + 4) / 4
        self.cx = (x + w // 2) * 2
        self.cy = int((y + max(0, (h - used) / 2)) * 4 + my + self.r)
        self.row = self.cy // 4                 # text row through the centre
        self.inner = (self.r - self.thick) // 2  # usable columns from the centre

    def draw(self, screen, value, ticks, theme, mode, lit=True, labels=True, orbit=None):
        dark, bright = theme
        frac = position(value, ticks)
        on = lit and value > 0.05
        canvas = Canvas(mode)
        dots = arc_dots(self.r, self.thick)
        for t, dx, dy in dots:
            if not on or t > frac:
                color = LINE
                if orbit is not None:       # a slow pulse of light on the idle ring
                    d = (orbit - t) % 1.0
                    if d < 0.14:
                        color = mix(LINE, bright, (1 - d / 0.14) ** 2)
                canvas.dot(self.cx + dx, self.cy + dy, color)
        if on:
            for t, dx, dy in dots:
                if t <= frac:
                    color = mix(dark, bright, 0.15 + 0.85 * (t / frac) ** 1.6)
                    if frac - t < 0.012:
                        color = mix(bright, TEXT, 0.6)
                    canvas.dot(self.cx + dx, self.cy + dy, color)
            a = math.radians(START - SWEEP * frac)
            for k in (1, 2):                # soft glow just outside the head
                for s in range(-3, 4):
                    b = a + s * 0.012
                    rr = self.r + k
                    canvas.dot(self.cx + rr * math.cos(b), self.cy - rr * math.sin(b),
                               mix(BG, bright, 0.55 / k))
        canvas.blit(screen)
        if not labels:
            return
        n = len(ticks) - 1
        for i, v in enumerate(ticks):
            a = math.radians(START - SWEEP * i / n)
            px = self.cx + (self.r + 4) * math.cos(a)
            py = self.cy - (self.r + 4) * math.sin(a)
            label = short(v)
            col, row = int(px / 2), int(py / 4)
            x = col - len(label) if math.cos(a) < -0.3 else col + 1 if math.cos(a) > 0.3 \
                else col - len(label) // 2
            seen = on and i / n <= frac + 1e-9
            screen.text(x, row, label, SOFT if seen else MUTED)


# ===================================================================== app
class Keyboard:
    SEQ = {"\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left",
           "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left",
           "\x1b[5~": "pgup", "\x1b[6~": "pgdn"}
    WIN = {"H": "up", "P": "down", "M": "right", "K": "left", "I": "pgup", "Q": "pgdn"}
    NAMES = {"\r": "enter", "\n": "enter", "\x1b": "esc", "\x7f": "backspace",
             "\x08": "backspace", "\t": "tab", "\x03": "ctrl-c"}

    def __enter__(self):
        if not WINDOWS:
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *exc):
        if not WINDOWS:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def read(self, timeout):
        """All keys pressed within the timeout, as a list of names."""
        if WINDOWS:
            time.sleep(timeout)
            keys = []
            while msvcrt.kbhit():
                c = msvcrt.getwch()
                if c in ("\x00", "\xe0"):
                    keys.append(self.WIN.get(msvcrt.getwch(), ""))
                else:
                    keys.append(self.NAMES.get(c, c))
            return keys
        if not select.select([self.fd], [], [], timeout)[0]:
            return []
        data = os.read(self.fd, 256).decode("utf-8", "replace")
        keys = []
        while data:
            for seq, name in self.SEQ.items():
                if data.startswith(seq):
                    keys.append(name)
                    data = data[len(seq):]
                    break
            else:
                keys.append(self.NAMES.get(data[0], data[0]))
                data = data[1:]
        return keys


def cycle(options, current, step=1):
    i = options.index(current) if current in options else 0
    return options[(i + step) % len(options)]


class Box:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.w, self.h = x, y, w, h

    @property
    def bottom(self):
        return self.y + self.h


def duration_text(v):
    return "optimal length" if v == "optimal" else "%d s each way" % v


def took_text(test):
    took = getattr(test, "took", None) or {}
    parts = ["%s %.1f s" % (name, took[name]) for name in ("download", "upload")
             if took.get(name)]
    return ", ".join(parts).replace(".0 s", " s")


SETTINGS = [  # key, setting, name, help
    ("c", "scale", "Gauge scale", "Auto grows with your speed. A fixed scale never switches."),
    ("u", "unit", "Unit", "Megabits per second, or megabytes like a download dialog."),
    ("t", "duration", "Duration", "Optimal ends once the speed is steady, fixed is easy to compare."),
    ("m", "streams", "Connections", "More fill fast lines. 1 shows what a single download gets."),
    ("v", "verify_upload", "Upload check", "A low upload is retested on up to two more servers."),
    ("g", "graphics", "Graphics", "Smooth looks best. Pick blocks if you see boxes or ?."),
    ("l", "lookup", "Provider lookup", "Asks ipinfo.io for your provider and public IP."),
    ("i", "show_ip", "Show IP", "Hide it before taking a screenshot."),
]


class App:
    def __init__(self, args):
        self.settings = load_settings()
        if args.scale:
            self.settings["scale"] = args.scale
        if args.time:
            self.settings["duration"] = args.time
        if args.parallel:
            self.settings["streams"] = args.parallel
        if args.blocks:
            self.settings["graphics"] = "blocks"
        if args.auto:
            self.settings["server"] = None
        if args.no_lookup:
            self.settings["lookup"] = False
        self.custom = None
        if args.host:
            self.custom = make_server(args.host, args.port, provider="Custom server")
        self.features = iperf_features()
        self.conn = Connection(self.settings["lookup"])
        self.servers, self.source = [], ""
        self.lock = threading.Lock()
        self.view = "home"
        self.test = None
        self.shown = 0.0
        self.top_scale = 100
        self.query, self.cursor, self.sort = "", 0, "ping"
        self.setting_cursor = 0
        self.flash, self.flash_until = "", 0.0
        old = os.environ.get("SPEEDTUI_UPDATED")
        if old and old != VERSION:
            self.say("updated from %s to %s" % (clean(old)[:12], VERSION), 8.0)
        self.running = True
        self.tick = 0
        background(self.ensure_servers)
        if args.go:
            self.start()

    # -- data ---------------------------------------------------------------
    def ensure_servers(self):
        with self.lock:
            if not self.servers:
                self.servers, self.source = load_servers()

    def selected(self):
        """The manually chosen server, or None for auto."""
        if self.custom:
            return self.custom
        s = self.settings["server"]
        try:
            if s and HOST_RE.match(s["host"]) and parse_ports(s["ports"]):
                return dict(make_server(s["host"]), **s)
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def choose(self, server):
        self.custom = None
        keep = ("host", "ports", "site", "country", "provider", "gbps")
        self.settings["server"] = {k: server[k] for k in keep} if server else None
        save_settings(self.settings)

    def record(self, test):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            new = not os.path.exists(HISTORY_FILE)
            with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "ping_ms", "down_mbit", "up_mbit", "server"])
                w.writerow([time.strftime("%Y-%m-%d %H:%M"),
                            "" if test.ping is None else "%.1f" % test.ping,
                            "%.1f" % test.result["download"],
                            "" if test.result["upload"] is None else "%.1f" % test.result["upload"],
                            test.used["download"]])
        except OSError:
            pass

    def start(self):
        if self.test:
            self.test.abort()
        self.test = Test(self, self.selected())
        self.view, self.shown, self.top_scale = "test", 0.0, 100

    def say(self, text, seconds=4.0):
        self.flash, self.flash_until = text, time.time() + seconds

    def ip_text(self, ip):
        return ip if self.settings["show_ip"] else "hidden (press i)"

    # -- the report, shared by the screen and the saved file -----------------
    def report(self, test=None):
        """[(label, value, detail, color)] about the line and the last result."""
        conn = self.conn
        down = up = None
        if test and test.phase == "done":
            down, up = test.result["download"], test.result["upload"]
        rows = []
        plan_text, plan_why = plan(conn, down, up)
        if plan_text and down and conn.router.get("down") and plan_why.startswith("reported"):
            got = "you got %d%% down" % (100 * down / conn.router["down"])
            if up and conn.router.get("up"):
                got += ", %d%% up" % (100 * up / conn.router["up"])
            plan_why += ", " + got
        rows.append(("Plan", plan_text or "not known yet", plan_why, TEXT if plan_text else MUTED))
        if conn.state["router"] == "checking" and conn.state["local"] == "checking":
            rows.append(("Access", "checking", "", MUTED))
        else:
            label, why = classify(conn, down, up)
            rows.append(("Access", label, why, TEXT))
        if test and test.phase == "done":
            extra, grade = bloat_grade(test)
            if grade:
                color = SAGE if grade.startswith("A") else AMBER if grade in "BC" else ROSE
                rows.append(("Under load", "+%.0f ms latency, grade %s" % (extra, grade),
                             "how much slower replies get while the line is full", color))
            uses = good_for(test, extra)
            if uses:
                rows.append(("Good for", ", ".join(uses), "", TEXT))
        pub = conn.public
        if conn.state["public"] == "off":
            rows.append(("Provider", "lookup is off", "press l to turn it on", MUTED))
        elif pub:
            where = ", ".join(x for x in (pub.get("city"), pub.get("country")) if x)
            rows.append(("Provider", pub.get("org") or "unknown",
                         ("AS%s  " % pub["asn"] if pub.get("asn") else "") + where, TEXT))
            rows.append(("Public IP", self.ip_text(pub["ip"]),
                         "IPv6 " + ("available" if conn.ipv6 else "not available"), TEXT))
        else:
            rows.append(("Provider", "checking" if conn.state["public"] == "checking"
                         else "unknown", "", MUTED))
        if conn.router:
            uplink = conn.router.get("access")
            rows.append(("Router", conn.router["model"],
                         "uplink: %s" % uplink if uplink else "", TEXT))
        link = link_text(conn.local)
        if link:
            rows.append(("This device", link, conn.local.get("device", ""), TEXT))
        took = took_text(test) if test and test.phase == "done" else ""
        if took:
            optimal = self.settings["duration"] == "optimal"
            rows.append(("Duration", took, "optimal: stopped once the speed was steady"
                         if optimal else "fixed length", SOFT))
        notes = limits(conn, down, up) + ([test.note] if test and test.note else [])
        if test and test.phase == "done" and test.result["upload"] is None:
            notes.append("upload failed: " + test.status)
        for note in notes:
            rows.append(("Note", note, "", AMBER))
        return rows

    def export(self):
        t = self.test
        if not t or t.phase != "done":
            return
        lines = ["speedtui report, %s" % time.strftime("%Y-%m-%d %H:%M"), ""]
        lines.append("Download   %s Mbit/s" % number(t.result["download"]))
        lines.append("Upload     %s Mbit/s" % number(t.result["upload"]))
        lines.append("Ping       %s ms, jitter %s ms%s" % (
            number(t.ping), number(t.jitter),
            "" if t.loss is None else ", loss %.0f%%" % t.loss))
        for name in ("download", "upload"):
            if t.loaded[name] is not None:
                lines.append("Loaded     %.0f ms during %s" % (t.loaded[name], name))
        lines.append("Server     %s" % t.used["download"])
        lines.append("Data used  %.0f MB, %d connections" % (t.data_mb, self.settings["streams"]))
        took = took_text(t)
        if took:
            lines.append("Duration   %s (%s)" % (took, duration_text(self.settings["duration"])))
        lines.append("")
        for label, value, detail, _ in self.report(t):
            lines.append("%-11s%s" % (label, value))
            if detail:
                lines.append("%-11s%s" % ("", detail))
        name = "speedtui-%s.txt" % time.strftime("%Y%m%d-%H%M%S")
        folder = os.path.join(DATA_DIR, "reports")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.say("Report saved: " + os.path.join(folder, name), 8)
        except OSError as exc:
            self.say("Could not save the report: %s" % exc)

    # -- layout -------------------------------------------------------------
    def frame(self, cols, rows):
        s = Screen(max(1, cols - 1), rows)
        if cols < 60 or rows < 20:
            s.center(s.w // 2, rows // 2, "Make the window at least 60 x 20", SOFT)
            s.center(s.w // 2, rows // 2 + 1, "now %d x %d" % (cols, rows), MUTED)
            return s
        self.ease()
        self.chrome(s)
        body = Box(3, 3, s.w - 6, rows - 6)
        getattr(self, "draw_" + self.view)(s, body)
        return s

    def split(self, body):
        """Two columns when there is room, else None for the right one."""
        if body.w < 96:
            return body, None
        left = int(body.w * 0.55)
        return Box(body.x, body.y, left, body.h), Box(body.x + left + 4, body.y, body.w - left - 4, body.h)

    def chrome(self, s):
        s.text(3, 1, "speedtui", TEXT, bold=True)
        crumbs = {"home": VERSION, "test": "", "servers": "servers", "history": "history",
                  "settings": "settings"}[self.view]
        if crumbs:
            s.text(13, 1, crumbs, MUTED)
        pub = self.conn.public
        if pub:
            right = pub.get("org") or ""
            if self.settings["show_ip"]:
                right += "   " + pub["ip"]
            s.right(s.w - 3, 1, fit(right, s.w - 30), MUTED)
        if self.flash and time.time() < self.flash_until:
            s.text(3, s.h - 2, fit(self.flash, s.w - 6), AMBER)
        self.footer(s, self.keys())

    def footer(self, s, pairs):
        x = 3
        for key, label in pairs:
            need = len(key) + len(label) + 4
            if x + need > s.w - 2:
                break
            s.text(x, s.h - 1, key, TEXT, bold=True)
            s.text(x + len(key) + 1, s.h - 1, label, MUTED)
            x += need

    def keys(self):
        t = self.test
        if self.view == "servers":
            return [("↑↓", "move"), ("enter", "choose"), ("tab", "sort by " + (
                "name" if self.sort == "ping" else "ping")), ("esc", "back")]
        if self.view in ("history",):
            return [("esc", "back")]
        if self.view == "settings":
            return [("↑↓", "move"), ("←→", "change"), ("esc", "back")]
        if self.view == "test" and t.phase not in ("done", "error"):
            return [("esc", "stop"), ("c", "scale"), ("u", "unit")]
        pairs = [("enter", "start" if self.view == "home" else "test again")]
        if self.view == "test" and t.phase == "done":
            pairs.append(("e", "save report"))
        pairs += [("s", "server"), ("o", "settings"), ("h", "history")]
        if self.view == "test":
            pairs.append(("esc", "home"))
        return pairs + [("q", "quit")]

    def rows(self, s, box, y, items, label_w=14):
        """Label and value rows with wrapped detail lines. Returns the next y."""
        for label, value, detail, color in items:
            if y >= box.bottom:
                break
            s.text(box.x, y, label, MUTED)
            for line in wrap(value, box.w - label_w)[:2]:
                if y >= box.bottom:
                    break
                s.text(box.x + label_w, y, line, color)
                y += 1
            if detail:
                for line in wrap(detail, box.w - label_w)[:3]:
                    if y >= box.bottom:
                        break
                    s.text(box.x + label_w, y, line, MUTED)
                    y += 1
            y += 1 if box.h > 22 else 0
        return y

    # -- screens ------------------------------------------------------------
    def draw_home(self, s, body):
        left, right = self.split(body)
        cfg = self.settings
        if right is None:                   # narrow: ring on top, facts below
            left = Box(body.x, body.y, body.w, max(10, body.h - 7))
            right = Box(body.x, left.bottom + 1, body.w, body.bottom - left.bottom - 1)
        g = Gauge(left.x, left.y, left.w, left.h, ticks=False)
        g.draw(s, 0, SCALES[100], ICE, cfg["graphics"], lit=False, labels=False,
               orbit=(self.tick * 0.006) % 1.0)
        pulse = (math.sin(self.tick / 14) + 1) / 2
        if g.inner >= 9:
            scale = 2 if g.inner >= 18 else 1
            h = big(s, g.cx // 2 - big_width("GO", scale) // 2, g.row - 2 * scale, "GO",
                    mix(ICE[1], TEXT, 0.4 + 0.3 * pulse), ICE[0], scale)
            s.center(g.cx // 2, g.row + h, "press enter", MUTED)
        else:
            s.center(g.cx // 2, g.row, "press enter to start", TEXT)

        y = right.y
        if right.h >= 14:
            s.text(right.x, y, "Your connection", SOFT, bold=True)
            y += 2
        rows = self.report()
        if right.h < 14:
            rows = rows[:3]
        y = self.rows(s, right, y, rows)
        chosen = self.selected()
        if chosen:
            server = (server_name(chosen), "%s, ports %s" % (chosen["host"], chosen["ports"]))
        else:
            count = "best of %d servers" % len(self.servers) if self.servers else "loading the list"
            server = ("Automatic", count)
        unit = "auto scale" if cfg["scale"] == "auto" else "0-%s scale" % short(cfg["scale"])
        test = "%s, %d connection%s, %s, %s" % (
            duration_text(cfg["duration"]), cfg["streams"], "" if cfg["streams"] == 1 else "s", unit, cfg["unit"])
        if y + 3 <= right.bottom:
            s.hline(right.x, y, min(right.w, 40))
            y += 2 if right.h > 22 else 1
            self.rows(s, right, y, [("Server", server[0], server[1], TEXT),
                                    ("Test", test, "", SOFT)])

    def draw_test(self, s, body):
        t, cfg = self.test, self.settings
        if t.phase == "done":
            return self.draw_result(s, body)
        factor, unit = UNITS[cfg["unit"]], cfg["unit"]
        left, right = self.split(body)
        if right is None:
            left = Box(body.x, body.y, body.w, body.h - 4)
        gauge_box = Box(left.x, left.y, left.w, left.h - 3)
        phase = t.phase
        direction = phase if phase in THEMES else "download"
        theme = THEMES[direction]
        if cfg["scale"] == "auto":
            peak = max([self.shown] + [v * factor for v in t.result.values() if v])
            self.top_scale = max(self.top_scale, auto_scale(peak))
            top = self.top_scale
        else:
            top = cfg["scale"]              # fixed: never switch, just max out
        g = Gauge(gauge_box.x, gauge_box.y, gauge_box.w, gauge_box.h)
        g.draw(s, self.shown, SCALES[top], theme, cfg["graphics"], lit=phase in THEMES)

        cx = g.cx // 2
        measuring = phase in THEMES
        value = hero(self.shown)
        scale = 2 if g.inner >= big_width(value, 2) // 2 + 3 and g.r >= 60 else 1
        if not measuring:
            label = {"select": "finding the best server", "ping": "measuring latency",
                     "error": "test failed"}.get(phase, phase)
            dots = "." * (self.tick // 8 % 4) if phase != "error" else ""
            s.center(cx, g.row, label + dots.ljust(3), ROSE if phase == "error" else SOFT)
        elif g.inner >= big_width(value, scale) // 2 + 2:
            h = big(s, cx - big_width(value, scale) // 2, g.row - (2 if scale == 1 else 3),
                    value, mix(theme[1], TEXT, 0.5), theme[1], scale)
            s.center(cx, g.row - (4 if scale == 1 else 6), phase, theme[1])
            s.center(cx, g.row - (2 if scale == 1 else 3) + h + 1, unit, MUTED)
        else:
            s.center(cx, g.row - 1, phase, theme[1])
            s.center(cx, g.row, "%s %s" % (value, unit), TEXT, bold=True)
        if self.shown > top and measuring:
            s.center(cx, g.row + int(g.r * 0.62) // 4 + 1, "above the scale", AMBER)

        self.stepper(s, Box(left.x, left.bottom - 2, left.w, 1), t)
        if phase == "error":
            s.text(left.x, left.bottom, fit(t.status or "the test failed", left.w), ROSE)
        elif t.status:
            s.text(left.x, left.bottom, fit(t.status, left.w), AMBER)
        if right is not None:
            self.live_panel(s, right, t, factor, unit)
        else:                               # narrow: one line with the numbers
            items = [("Latency", "-" if t.ping is None else "%.0f ms" % t.ping, TEXT)]
            for name, theme in (("download", ICE), ("upload", EMBER)):
                v = t.result[name] if t.result[name] is not None else (
                    t.live if t.phase == name else None)
                items.append((name.capitalize(), "-" if v is None else "%s %s" % (
                    number(v * factor), unit), theme[1] if v is not None else MUTED))
            x = left.x
            for label, value, color in items:
                s.text(x, left.bottom + 2, label, MUTED)
                x = s.text(x + len(label) + 1, left.bottom + 2, value, color, bold=True) + 4

    def stepper(self, s, box, t):
        steps = [("latency", ("ping",), (SOFT, TEXT)), ("download", ("download",), ICE),
                 ("upload", ("upload",), EMBER)]
        order = ["select", "ping", "download", "upload", "done"]
        now = order.index(t.phase) if t.phase in order else 0
        width = (box.w - sum(len(n) + 3 for n, _, _ in steps)) // 3
        x = box.x
        for name, phases, theme in steps:
            idx = order.index(phases[0])
            done = now > idx or (t.phase == "error" and t.result.get(name) is not None)
            active = now == idx and t.phase != "error"
            dot = "●" if done or active else "○"
            s.text(x, box.y, dot, theme[1] if done or active else MUTED)
            s.text(x + 2, box.y, name, TEXT if active else SOFT if done else MUTED)
            x += len(name) + 3
            fill = width if done else int(width * t.progress) if active and name != "latency" else 0
            if active and name == "latency":
                fill = int(width * ((self.tick % 40) / 40))
            s.text(x, box.y, "━" * fill, theme[1])
            s.text(x + fill, box.y, "─" * (width - fill), LINE)
            x += width + 1

    def live_panel(self, s, box, t, factor, unit):
        y = box.y
        loss = "" if t.loss is None else ", loss %.0f%%" % t.loss
        ping = "-" if t.ping is None else "%.0f ms" % t.ping
        jitter = "" if t.jitter is None else "jitter %.1f ms%s" % (t.jitter, loss)
        s.text(box.x, y, "Latency", MUTED)
        s.text(box.x + 14, y, ping, TEXT, bold=True)
        s.text(box.x + 14, y + 1, jitter, MUTED)
        y += 3
        for name, label, theme in (("download", "Download", ICE), ("upload", "Upload", EMBER)):
            value = t.result[name]
            live = t.phase == name
            shown = value if value is not None else (t.live if live else None)
            s.text(box.x, y, label, MUTED)
            text = "-" if shown is None else "%s %s" % (number(shown * factor), unit)
            s.text(box.x + 14, y, text, theme[1] if value is not None or live else MUTED, bold=True)
            if t.loaded[name] is not None:
                s.right(box.x + box.w, y, "%.0f ms under load" % t.loaded[name], MUTED)
            total = getattr(t, "slots", None) if live else None
            bars(s, box.x + 14, y + 1, box.w - 14, 2, t.history[name], theme,
                 self.settings["graphics"], total)
            y += 4
        server = t.server
        if server and y + 2 < box.bottom:
            s.text(box.x, y, "Server", MUTED)
            s.text(box.x + 14, y, fit(server_name(server), box.w - 14), TEXT)
            s.text(box.x + 14, y + 1, fit(server["host"], box.w - 14), MUTED)
            y += 3
        if t.data_mb and y < box.bottom:
            s.text(box.x, y, "Data used", MUTED)
            s.text(box.x + 14, y, "%.0f MB" % t.data_mb, SOFT)

    def draw_result(self, s, body):
        t, cfg = self.test, self.settings
        factor, unit = UNITS[cfg["unit"]], cfg["unit"]
        left, right = self.split(body)
        if right is None:
            left = Box(body.x, body.y, body.w, min(body.h, 15))
            right = Box(body.x, left.bottom + 1, body.w, body.bottom - left.bottom - 1)
        values = [(n, l, th, t.result[n]) for n, l, th in
                  (("download", "Download", ICE), ("upload", "Upload", EMBER))]
        width = max(big_width(hero(v * factor) if v is not None else "-") for *_, v in values)
        col_w = (left.w - 6) // 2
        side = col_w >= width + 2
        scale = 2 if side and col_w >= 2 * width + 2 and left.h >= 26 else 1
        h_big = (7 * scale + 1) // 2
        spare = left.h - 6 - (h_big + 4) * (1 if side else 2)
        chart_h = max(2, min(3, spare // (1 if side else 2)))
        x, y = left.x, left.y
        end = y
        for name, label, theme, value in values:
            text = hero(value * factor) if value is not None else "-"
            s.text(x, y, label, theme[1] if value is not None else MUTED, bold=True)
            if t.loaded[name] is not None:
                s.right(x + (col_w if side else left.w), y,
                        "%.0f ms under load" % t.loaded[name], MUTED)
            h = big(s, x, y + 2, text, mix(theme[1], TEXT, 0.45),
                    theme[1] if value else LINE, scale)
            s.text(x + big_width(text, scale) + 2, y + 1 + h, unit, MUTED)
            bars(s, x, y + 3 + h, col_w if side else left.w, chart_h, t.history[name],
                 theme, cfg["graphics"])
            end = y + h + chart_h + 4
            if side:
                x += col_w + 6
            else:
                y = end
        y = end
        if y < left.bottom:
            ping = "-" if t.ping is None else "%.0f ms" % t.ping
            extra = [] if t.jitter is None else ["jitter %.1f ms" % t.jitter]
            if t.loss is not None:
                extra.append("loss %.0f%%" % t.loss)
            s.text(left.x, y, "Latency", MUTED)
            s.text(left.x + 9, y, ping, TEXT, bold=True)
            s.text(left.x + 10 + len(ping), y, "  ".join(extra), MUTED)
            if y + 2 < left.bottom:
                s.text(left.x, y + 2, "Server", MUTED)
                s.text(left.x + 9, y + 2, fit(t.used["download"], left.w - 9), SOFT)
                s.text(left.x, y + 3, "Data", MUTED)
                s.text(left.x + 9, y + 3, "%.0f MB used" % t.data_mb, SOFT)
        y = right.y
        if right.h >= 12:
            s.text(right.x, y, "What this means", SOFT, bold=True)
            y += 2
        self.rows(s, right, y, self.report(t))

    def filtered(self):
        words = self.query.lower().split()
        items = [s for s in self.servers if all(
            w in " ".join((s["host"], s["site"], s["country"], s["provider"])).lower() for w in words)]
        # sort by ping only once all are in, so rows do not jump around
        if self.sort == "ping" and all(s["probed"] for s in self.servers):
            items.sort(key=lambda s: (s["rtt"] is None, s["rtt"] or 0))
        else:
            items.sort(key=lambda s: (s["country"], s["site"], s["provider"]))
        return items

    def draw_servers(self, s, body):
        done = sum(1 for x in self.servers if x["probed"])
        total = len(self.servers)
        s.text(body.x, body.y, "Search", MUTED)
        s.text(body.x + 8, body.y, self.query, TEXT, bold=True)
        cursor_on = self.tick // 8 % 2 == 0
        s.text(body.x + 8 + len(self.query), body.y, "▏" if cursor_on else " ", ICE[1])
        state = ("checking ping %d of %d" % (done, total) if done < total
                 else "%d servers from %s" % (total, self.source)) if total else "loading the list"
        s.right(body.x + body.w, body.y, state, MUTED)
        widths = (4, 22, max(14, body.w - 4 - 22 - 12 - 10 - 6), 12, 10)
        heads = ("", "City", "Provider", "Capacity", "Ping")
        y = body.y + 2
        x = body.x + 2
        for wd, head in zip(widths, heads):
            if head == "Ping":
                s.right(x + wd, y, head, MUTED)
            else:
                s.text(x, y, head, MUTED)
            x += wd + 1
        items = self.filtered()
        self.cursor = max(0, min(self.cursor, len(items)))
        rows = [None] + items               # None is the automatic entry
        visible = max(3, body.h - 4)
        first = max(0, min(self.cursor - visible // 2, len(rows) - visible))
        for line, server in enumerate(rows[first:first + visible]):
            i, y = first + line, body.y + 3 + line
            active = i == self.cursor
            if active:
                s.fill(body.x, y, body.w, PANEL)
                s.text(body.x, y, "›", ICE[1], bold=True)
            color = TEXT if active else SOFT
            if server is None:
                s.text(body.x + 2, y, "Automatic: pick the best server for me", color)
                continue
            x = body.x + 2
            rtt = server["rtt"]
            ping = "%.0f ms" % rtt if rtt is not None else "offline" if server["probed"] else "…"
            ping_color = MUTED if rtt is None else SAGE if rtt < 30 else AMBER if rtt < 100 else ROSE
            cells = (server["country"], server["site"] or server["host"], server["provider"],
                     rate_text(server["gbps"] * 1000) if server["gbps"] else "")
            for wd, value in zip(widths, cells):
                s.text(x, y, fit(value, wd), color)
                x += wd + 1
            s.right(x + widths[-1], y, ping, ping_color)
        if not items and self.query:
            s.text(body.x + 2, body.y + 5, "No match. Press enter to use \"%s\" as your own server"
                   % fit(self.query, 30), AMBER)
            s.text(body.x + 2, body.y + 6, "host or host:port, for example iperf.example.com:5201",
                   MUTED)

    def history_rows(self):
        try:
            with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
                return [r for r in list(csv.reader(f))[1:] if len(r) == 5]
        except OSError:
            return []

    def draw_history(self, s, body):
        rows = self.history_rows()
        if not rows:
            s.text(body.x, body.y, "No tests yet. Press esc, then enter to run the first one.", SOFT)
            return
        downs = [float(r[2]) for r in rows if r[2]]
        ups = [float(r[3]) for r in rows if r[3]]
        y = body.y
        if body.h > 16:
            for label, data, theme in (("Download", downs, ICE), ("Upload", ups, EMBER)):
                s.text(body.x, y + 1, label, MUTED)
                width = body.w - 40
                bars(s, body.x + 12, y, width, 2, data[-width:], theme, self.settings["graphics"])
                if data:
                    s.right(body.x + body.w, y + 1, "last %s, best %s Mbit/s" % (
                        number(data[-1]), number(max(data))), SOFT)
                y += 3
            y += 1
        cols = "%-17s %8s %10s %10s   %s"
        s.text(body.x, y, cols % ("When", "Ping ms", "Down", "Up", "Server"), MUTED)
        y += 1
        for r in reversed(rows[-(body.bottom - y):]):
            s.text(body.x, y, fit(cols % tuple(r), body.w), SOFT)
            y += 1
        s.text(body.x, body.bottom, fit("Full log: " + HISTORY_FILE, body.w), MUTED)

    def setting_value(self, key):
        v = self.settings[key]
        if key == "scale":
            return "auto" if v == "auto" else "0 to %s" % short(v)
        if key == "duration":
            return "optimal" if v == "optimal" else duration_text(v)
        if key in ("verify_upload", "lookup", "show_ip"):
            return "on" if v else "off"
        return str(v)

    def draw_settings(self, s, body):
        y = body.y
        for i, (key, setting, name, help_text) in enumerate(SETTINGS):
            if y + 1 >= body.bottom:
                break
            active = i == self.setting_cursor
            if active:
                s.fill(body.x, y, body.w, PANEL)
                s.text(body.x, y, "›", ICE[1], bold=True)
            s.text(body.x + 2, y, key, TEXT if active else MUTED, bold=True)
            s.text(body.x + 5, y, name, TEXT if active else SOFT)
            s.text(body.x + 24, y, self.setting_value(setting), ICE[1] if active else TEXT)
            s.text(body.x + 44, y, fit(help_text, body.w - 44), SOFT if active else MUTED)
            y += 2 if body.h >= 18 else 1

    # -- input --------------------------------------------------------------
    def open_servers(self):
        self.view, self.query, self.cursor = "servers", "", 0

        def work():
            self.ensure_servers()
            for server in self.servers:
                server["probed"] = False
            probe_all(self.servers)

        background(work)

    def change_setting(self, key, step=1):
        cfg = self.settings
        if key == "c":
            cfg["scale"] = cycle(SCALE_CHOICES, cfg["scale"], step)
            self.top_scale = 100
        elif key == "u":
            cfg["unit"] = cycle(list(UNITS), cfg["unit"], step)
            self.top_scale = 100
        elif key == "t":
            cfg["duration"] = cycle(DURATIONS, cfg["duration"], step)
        elif key == "m":
            cfg["streams"] = cycle(STREAMS, cfg["streams"], step)
        elif key == "v":
            cfg["verify_upload"] = not cfg["verify_upload"]
        elif key == "g":
            cfg["graphics"] = cycle(GRAPHICS, cfg["graphics"], step)
        elif key == "l":
            cfg["lookup"] = not cfg["lookup"]
            if cfg["lookup"]:
                self.conn.lookup_public()
            else:
                self.conn.public, self.conn.state["public"] = {}, "off"
        elif key == "i":
            cfg["show_ip"] = not cfg["show_ip"]
        else:
            return False
        save_settings(cfg)
        return True

    def handle(self, key):
        if key == "ctrl-c":
            self.running = False
        elif self.view == "servers":
            items = self.filtered()
            if key == "esc":
                self.view = "home"
            elif key in ("up", "down", "pgup", "pgdn"):
                self.cursor += {"up": -1, "down": 1, "pgup": -15, "pgdn": 15}[key]
                self.cursor = max(0, min(self.cursor, len(items)))
            elif key == "tab":
                self.sort = "name" if self.sort == "ping" else "ping"
            elif key == "backspace":
                self.query, self.cursor = self.query[:-1], 0
            elif key == "enter":
                if not items and self.query:
                    host, _, port = self.query.strip().partition(":")
                    try:
                        if HOST_RE.match(host):
                            parse_ports(port or "5201")
                            self.choose(make_server(host, port or "5201", provider="Custom server"))
                            self.view = "home"
                    except ValueError:
                        self.say("That port is not valid. Use 5201 or 5201-5210.")
                else:
                    server = items[self.cursor - 1] if self.cursor else None
                    self.choose(server)
                    self.say("Server: " + (server_name(server) if server else "automatic"))
                    self.view = "home"
            elif len(key) == 1 and key.isprintable():
                self.query += key
                self.cursor = 1 if self.filtered() else 0
        elif self.view == "history":
            if key in ("esc", "enter", "q", "h"):
                self.view = "home"
        elif self.view == "settings":
            if key in ("esc", "q", "o"):
                self.view = "home"
            elif key in ("up", "down"):
                self.setting_cursor = (self.setting_cursor + (1 if key == "down" else -1)) % len(SETTINGS)
            elif key in ("left", "right", "enter", " "):
                self.change_setting(SETTINGS[self.setting_cursor][0], -1 if key == "left" else 1)
            elif self.change_setting(key):
                self.setting_cursor = [k for k, *_ in SETTINGS].index(key)
        elif self.view == "test" and self.test.phase not in ("done", "error"):
            if key in ("esc", "q"):
                self.test.abort()
                self.view = "home"
            elif key in ("c", "u", "g", "i"):
                self.change_setting(key)
        else:                               # home and a finished test
            if key == "q":
                self.running = False
            elif key in ("enter", " "):
                self.start()
            elif key == "esc":
                self.view = "home"
            elif key == "s":
                self.open_servers()
            elif key == "a":
                self.choose(None)
                self.say("Server: automatic")
            elif key == "h":
                self.view = "history"
            elif key == "o":
                self.view = "settings"
            elif key == "e" and self.view == "test":
                self.export()
            else:
                self.change_setting(key)

    def ease(self):
        if self.view != "test":
            return
        t = self.test
        factor = UNITS[self.settings["unit"]]
        if t.phase in THEMES:
            target = t.live * factor
        elif t.phase == "done":
            last = t.result["upload"] if t.result["upload"] is not None else t.result["download"]
            target = last * factor
        else:
            target = 0.0
        self.shown += (target - self.shown) * (1.0 if t.phase == "done" else 0.16)

    def loop(self):
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        term = Terminal()
        try:
            with Keyboard() as keyboard:
                while self.running:
                    cols, rows = shutil.get_terminal_size()
                    term.draw(self.frame(cols, rows))
                    self.tick += 1
                    busy = self.view == "test" or self.view == "home"
                    for key in keyboard.read(1 / (FPS if busy else 12)):
                        self.handle(key)
        except KeyboardInterrupt:
            pass
        finally:
            if self.test:
                self.test.abort()
            sys.stdout.write("\x1b[0m\x1b[2J\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        t = self.test
        if t and t.result["download"] is not None:
            print("Ping %s ms | Down %s Mbit/s | Up %s Mbit/s | %s" % (
                "-" if t.ping is None else "%.0f" % t.ping, number(t.result["download"]),
                number(t.result["upload"]), t.used["download"]))


# ================================================================== updates
def version_tuple(text):
    return tuple(int(x) for x in text.split("."))


def fetch_update(timeout=4):
    """speedtui.py of the latest GitHub release, as bytes."""
    req = urllib.request.Request(UPDATE_URL, headers={"User-Agent": "speedtui/" + VERSION})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(4_000_000)


def self_update(argv, path=None):
    """Install a newer release over this file and run it in our place.

    Returns when there is nothing to do or anything goes wrong: being
    offline must never stop a speed test. A copy inside a git checkout is
    left alone (that is a development copy, use git pull there)."""
    if os.environ.get("SPEEDTUI_NO_UPDATE") or os.environ.get("SPEEDTUI_UPDATED"):
        return
    path = os.path.realpath(path or __file__)
    folder = os.path.dirname(path)
    if os.path.exists(os.path.join(folder, ".git")):
        return
    if not (os.access(path, os.W_OK) and os.access(folder, os.W_OK)):
        return
    if sys.stdout.isatty():
        print("checking for updates ...", end="\r", flush=True)
    try:
        data = fetch_update()
        text = data.decode("utf-8")
        found = VERSION_RE.search(text)
        if not found or version_tuple(found.group(1)) <= version_tuple(VERSION):
            return
        # A cut off download can still compile, so it must also end with main().
        compile(text, path, "exec")
        if not text.rstrip().endswith("main()"):
            return
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(data)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)               # atomic: never a half written script
    except Exception:                       # offline, GitHub down, odd file: skip
        return
    finally:
        if sys.stdout.isatty():
            print("\r\x1b[K", end="", flush=True)
    print("speedtui updated from %s to %s, restarting" % (VERSION, found.group(1)), flush=True)
    env = dict(os.environ, SPEEDTUI_UPDATED=VERSION)
    cmd = [sys.executable, path] + list(argv)
    if WINDOWS:
        # Windows has no real exec: wait for the new process instead. Ctrl-C
        # belongs to it, so the old one must not die and take it along.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        sys.exit(subprocess.call(cmd, env=env))
    else:
        os.execve(sys.executable, cmd, env)


def seconds_arg(text):
    if text.lower() == "optimal":
        return "optimal"
    if text.isdigit() and 1 <= int(text) <= 120:
        return int(text)
    raise argparse.ArgumentTypeError("use optimal or 1 to 120 seconds")


def main():
    p = argparse.ArgumentParser(description="speedtest.net in your terminal (iperf3)")
    p.add_argument("host", nargs="?", help="your own iperf3 server")
    p.add_argument("-p", "--port", default="5201", help="port or range for HOST")
    p.add_argument("-s", "--scale", type=int, choices=sorted(SCALES), help="fixed gauge maximum")
    p.add_argument("-t", "--time", type=seconds_arg, metavar="optimal|1-120",
                   help="seconds per direction, or optimal (default)")
    p.add_argument("-P", "--parallel", type=int, choices=range(1, 129), metavar="1-128",
                   help="parallel connections")
    p.add_argument("--auto", action="store_true", help="forget the saved server")
    p.add_argument("--blocks", action="store_true", help="simplest graphics, if you see boxes or ?")
    p.add_argument("--no-lookup", action="store_true",
                   help="do not ask ipinfo.io for your provider and public IP")
    p.add_argument("--go", action="store_true", help="start testing immediately")
    p.add_argument("--no-update", action="store_true",
                   help="do not check GitHub for a newer version at start")
    p.add_argument("--version", action="version", version="speedtui " + VERSION)
    args = p.parse_args()
    if not args.no_update:
        self_update(sys.argv[1:])
    if args.host:
        if not HOST_RE.match(args.host):
            p.error("invalid host name (IPv4 or name only)")
        try:
            parse_ports(args.port)
        except ValueError:
            p.error("invalid port, use 5201 or 5201-5210")

    if not shutil.which("iperf3"):
        sys.exit("iperf3 not found.\n  Debian/Ubuntu: sudo apt install iperf3\n"
                 "  Windows:       winget install ar51an.iPerf3   (then open a new terminal)\n"
                 "  macOS:         brew install iperf3")
    if not sys.stdin.isatty():
        sys.exit("run this in an interactive terminal")
    if WINDOWS:
        os.system("")                       # switch on ANSI escape codes
    sys.stdout.reconfigure(encoding="utf-8")
    App(args).loop()


if __name__ == "__main__":
    main()
