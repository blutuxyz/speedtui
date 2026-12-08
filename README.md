# speedtui

A calm, good looking speed test for your terminal, powered by iperf3.
Python 3.8+, no pip packages. Linux, Windows and macOS.

- A live gauge that fills like a trail of light, big readable numbers.
- Before the test it looks at your connection: provider and AS number, public
  IP, your router and its uplink, Wi-Fi or Ethernet link speed and signal.
- After the test it explains the result: the plan you probably have
  (for example "about 300 / 300 Mbit/s, symmetric"), the likely access type
  (fiber, cable, DSL, mobile, satellite), latency under load with a grade,
  and what the line is good for. Press `e` to save it as a text report.
- Optimal test length (default): a steady line is done in about 15 s, an
  unsteady one is measured longer, up to about 45 s. Fixed lengths
  (5, 10, 15, 30 s) are under `t`.

## Quick start

One command downloads speedtui into your home folder and starts it. You need
Python and iperf3 first, see [Requirements](#requirements).

**Linux and macOS**

```sh
curl -fsSLo ~/speedtui.py https://github.com/blutuxyz/speedtui/releases/latest/download/speedtui.py && python3 ~/speedtui.py
```

**Windows** (PowerShell)

```powershell
iwr -useb https://github.com/blutuxyz/speedtui/releases/latest/download/speedtui.py -OutFile $HOME\speedtui.py; if ($?) { py $HOME\speedtui.py }
```

Next time just run `python3 ~/speedtui.py` (Windows: `py $HOME\speedtui.py`).
There is no need to download it again: it updates itself.

## Requirements

Python 3.8 or newer and iperf3. No pip packages.

| System | Python | iperf3 |
|---|---|---|
| Windows 10 / 11 | `winget install -e --id Python.Python.3.13` | `winget install -e --id ar51an.iPerf3` |
| Debian / Ubuntu | `sudo apt install python3` | `sudo apt install iperf3` |
| Fedora / RHEL | `sudo dnf install python3` | `sudo dnf install iperf3` |
| Arch / Manjaro | `sudo pacman -S python` | `sudo pacman -S iperf3` |
| Alpine | `sudo apk add python3` | `sudo apk add iperf3` |
| macOS | `brew install python` | `brew install iperf3` |

- Check what you have with `python3 --version` (Windows: `py --version`).
  Most Linux systems already come with Python.
- Logged in as root (a typical VPS), leave out `sudo`.
- Debian and Ubuntu ask whether iperf3 should start as a daemon: answer No,
  speedtui only needs the client.
- Windows: open a new terminal after installing iperf3, so it is found.
- macOS without Homebrew: get it from https://brew.sh, or Python from
  https://www.python.org/downloads/.

## Updates

speedtui keeps itself up to date. At every start it asks GitHub for the latest
release (a few hundred milliseconds, 4 s at most when offline). When there is
a newer version it replaces its own file and restarts with the same options.
If anything goes wrong, offline or an odd download, it simply starts the
version you have.

- Turn it off with `--no-update` or `SPEEDTUI_NO_UPDATE=1`.
- A copy inside a git checkout never updates itself, use `git pull` there.
- The file must be writable by you (no update for a root owned copy run as a
  normal user).
- The check is a plain download from github.com, which sees your IP address
  like any visit.

## Run

    python3 speedtui.py                          # app with auto server selection
    python3 speedtui.py HOST -p 5201-5210        # your own iperf3 server
    python3 speedtui.py --scale 500 --go         # fixed scale, start right away
    python3 speedtui.py --no-lookup              # no provider / public IP lookup
    python3 speedtui.py -t 10                    # fixed 10 s each way instead of optimal

On Windows use `py` instead of `python3`. The layout adapts to the window,
from 60 x 20 up to full screen.

## Keys

| Key | |
|---|---|
| `enter` | start a test, or test again |
| `s` / `a` | choose a server / back to automatic |
| `o` | settings (`↑↓` to move, `←→` to change) |
| `e` | save the report of the last test |
| `h` | history |
| `i` | hide or show your IP (for screenshots) |
| `c` `u` `t` `m` `v` `g` `l` | scale, unit, duration, connections, upload check, graphics, provider lookup |
| `esc` / `q` | back, stop a test / quit |

## How the connection report works

Everything is a best guess and the screen says where each answer comes from.

- **Provider, AS number, public IP:** asked from ipinfo.io (ipwho.is as backup).
  These services see your IP address. Turn it off with `l` or `--no-lookup`.
- **Router and uplink:** read from your router over UPnP, on your own network,
  read only. Many routers (FRITZ!Box, OpenWrt, most ISP boxes) answer. Some
  report their line speed, which then becomes the plan.
- **This device:** Wi-Fi standard, link speed and signal, or Ethernet speed,
  from the system (PowerShell / netsh on Windows, `/sys` and `iw` on Linux).
- **Access type:** from the router model and uplink, a mobile modem or phone
  hotspot, the provider's network name, and after the test the shape of the
  result (upload equal to download is typical of fiber).
- **Plan:** from the router if it reports one, otherwise estimated from the
  result and rounded to a common plan size.

## How optimal length works

Download stops as soon as the last three seconds agree within a few percent
and new data no longer moves the average (at the earliest after 5 s, at the
latest after 15 s). Upload can't be cut short, because the trustworthy number
is the server's own total at the end of a run. So it runs longer when the
download took longer, leaves out the first two seconds while buffers fill, and
gets a second round when it was still unsteady. The result shows how long each
direction ran.

## Notes

- Fast links move a lot of data: several GB per test at multi gigabit speeds.
- Public servers are shared, so results vary and some are busy.
- Server list: https://iperf3serverlist.net/
- Settings, history and saved reports are in `~/.speedtui/`.
- Graphics: `smooth` (default) needs a modern terminal (Windows Terminal,
  GNOME, kitty, iTerm2, ...). If you see boxes or `?`, press `g` for braille or
  blocks. Set `SPEEDTUI_COLORS=256` if colors look wrong.

## Tests and releases

    python3 -m unittest discover tests

GitHub Actions runs the tests on Linux and Windows for every push. To ship an
update, raise `VERSION` at the top of `speedtui.py` and push to `main`: when
the tests pass, a release with that version is published and every copy
updates itself on its next start. Pushes without a new `VERSION` are tested
but not shipped.

## License

MIT
