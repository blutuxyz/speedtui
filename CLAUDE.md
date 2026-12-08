# speedtui

Terminal speed test that should feel like speedtest.net, built on iperf3.

## Requirements from the owner
- Real terminal UI with a speedtest.net style gauge, not a speedtest-cli clone.
- Must work on Linux and Windows.
- Servers from https://iperf3serverlist.net/, with manual and auto selection.
- Selectable gauge scale. A fixed scale never switches, it stays maxed out.
- Upload must be reliable.

## Current state
- Everything is in `speedtui.py`, standard library only.
- Tests: `python3 -m unittest discover tests` (uses a fake iperf3).
- Main use so far: a VPS in Romania (Debian style, run as root).
- Public repo: https://github.com/blutuxyz/speedtui (MIT). Files must stay LF
  (.gitattributes). Test data uses documentation IPs (203.0.113.x), never the
  owner's real IP, provider or town.
- Shipping: bump VERSION in speedtui.py and push to main. The workflow tests
  on Linux and Windows, then publishes release vVERSION with speedtui.py as
  the asset. Pushes without a new VERSION are not shipped.

## Self update
- main() calls self_update() before anything else (unless --no-update or
  SPEEDTUI_NO_UPDATE). It downloads releases/latest/download/speedtui.py and
  installs it only if VERSION is higher (numeric compare), it compiles and it
  ends with main(). Written to speedtui.py.new, then os.replace (atomic).
- Restart: os.execve on Linux/macOS. Windows has no real exec, so the old
  process waits on the new one with SIGINT ignored (Ctrl-C belongs to the
  child). SPEEDTUI_UPDATED=old version stops a second check and makes the app
  say "updated from X to Y".
- Skipped for a copy in a git checkout (the dev folder) and when the file or
  folder is not writable. Every failure falls back to the current version.

## Design decisions
- Download = client side average after warm up. Upload = receiver total.
- A run that dies after 60% keeps its partial data and says so.
- Duration "optimal" (default): download runs up to 15 s and stops once
  steady() agrees (last 3 s within 6%, newest second moves the average < 1.5%).
  Upload is never cut short (the receiver total needs a complete run): it runs
  6-10 s depending on how long the download took, with iperf3 -O 2 to leave
  out the buffer fill, and gets a second 10 s round if it was unsteady (the two
  receiver totals are combined by time). Thresholds were tuned on recorded
  runs to Vienna, New York and Tokyo; don't loosen them without re-checking,
  looser rules stopped upload 6% too high.
- Auto mode checks an upload below 25% of download on up to two more servers.
- Never open extra connections to the iperf3 port while a test is running.
- The server list is untrusted input: hosts and ports are validated, text is
  stripped of control characters. Keep it that way.
- Same for everything the connection report reads: router UPnP XML, ipinfo /
  ipwho.is JSON, reverse DNS. Text goes through clean(), IPs through
  ipaddress, and router requests never leave the gateway host (no proxy,
  control URLs on other hosts are ignored). Only private gateways are asked.
- Connection detection runs once at start in background threads. Lookups that
  reveal the user's IP to a third party can be turned off (`l`, --no-lookup).
- Every guess in the report says where it came from; estimates say "about" or
  "likely". Don't present a guess as a fact.
- Background threads go through background(): a traceback would wreck the screen.
- UI design: one memorable element (the light-trail gauge), everything else
  quiet. Cool ICE = download, warm EMBER = upload. Sentence case, no all caps.
  Colors live in the palette constants at the top of speedtui.py.
- Graphics modes: smooth (quadrant blocks, default), braille, blocks (half
  blocks for old consoles). Canvas works in square dots (2 per column, 4 per
  row) and maps them to the mode.
- Terminal only rewrites lines that changed (less flicker over SSH).

## Verified (2026-12-07, Windows 11, iperf3 3.22.1, ~300 Mbit/s line)
- Both list URLs parse fully (147/147). Real tests against Vienna, Frankfurt,
  Bucharest, Paris (ports 30001-30009), New York and Tokyo, auto and manual,
  8 and 1 connections.
- The TUI runs in a Windows terminal: rendering, a full test, Ctrl-C exit.
- All tests run on Windows too (the fake iperf3 is started with python there).
- Known server quirks: fra.speedtest.clouvider.net port 5200 accepts and then
  hangs (watchdog kills it after 9 s); single port servers such as
  speedtest.iway.ch are often busy.


## Verified after the UI redesign (2026-12-08)
- Windows Terminal (screenshots): home, live download/upload, result with the
  report, narrow 84x28 layout. Real detection: provider/ASN via ipinfo,
  FRITZ!Box 7530 via UPnP (uplink Ethernet, no line rates), Wi-Fi 5 link and
  signal. A 300/300 fiber line was reported as "about 300 / 300, symmetric,
  Fiber (likely)".
- Linux (WSL Ubuntu): all tests, link detection from /proc and /sys, and the
  app in a pseudo terminal with real key presses (settings change, quit).
- tests/test_ui.py draws every screen at 60x20 to 220x60 in all graphics modes.

## Verified for optimal duration (2026-12-08)
- Real runs: Vienna stops at 5.0 s download, 16 s total, same result as a full
  run (296/296). Tokyo and New York ran the full 15 s when the speed wobbled,
  New York's upload got its second round (47 s total).
- A single port server is free right after the early stop (download killed on
  port 5203, upload on 5203 a second later worked, twice).
- Linux (WSL) tests pass, there the early stop sends SIGINT. Not tried against
  a real server on Linux yet.

## Verified for self update (2026-12-08)
- CI green on ubuntu 3.11/3.13 and windows 3.8/3.11/3.13; release v2.1.0
  published by the workflow.
- A 2.0.0 copy outside git updated itself from the real release on Windows
  (file byte identical, app restarted showing "updated from 2.0.0 to 2.1.0")
  and on Linux/WSL (execve, file mode 755 kept).
- Not tried: Ctrl-C inside the restarted app on Windows (parent waits with
  SIGINT ignored), and the Romanian VPS updating itself.

## Not verified yet
- Keys on Windows (msvcrt path, unchanged code, only simulated).
- macOS link detection (mac_link) has never run.
- Mobile/cellular, phone hotspot, DSL and cable detection only tested with
  made up data. Windows SSDP replies are dropped by the firewall, so routers
  without a known description URL are not found there.
- The Romanian VPS with the new version (including optimal mode at multi
  gigabit speeds).

## Ideas for next steps
- Split into a package (ui, measure, servers) and add pyproject.toml.
- GitHub Actions running the tests on Linux and Windows.
- Choose a license and check that the name is free before publishing.
