# pi-gps-stratum1

**Hardening and temperature compensation for a Raspberry Pi GPS/PPS stratum-1
NTP server (chrony + gpsd + u-blox M8).**

This repository is an add-on to
[beta-tester/RPi-GPS-PPS-StratumOne](https://github.com/beta-tester/RPi-GPS-PPS-StratumOne),
which sets up the base system: the PPS overlay, gpsd, and chrony's four
refclocks per PPS device (`PPS0`, `GPS0`, `PSM0`, `PST0`). Start there. What
you find here is what a server built that way needed to keep running unattended
for years, and to hold its frequency through the seasons:

- **u-blox baud recovery** after a long power loss factory-resets the receiver
- **gpsd ↔ chrony coupling** so the `PST0` socket refclock survives a chrony restart
- **gpsd LAN listener** as a drop-in that survives package upgrades
- **extra UBX messages** (MON-HW, TIM-TP, NAV-CLOCK, NAV-TIMELS) for monitoring
- **ambient-temperature compensation** with a tool that fits chrony's
  tempcomp table from chrony's own logs and merges it correctly
- smaller things: CPU governor, journald cap, polite upstream NTP servers

Everything here was measured on a **Raspberry Pi 2 Model B** with a u-blox M8
(ROM firmware, no flash) on the UART and PPS on GPIO 18, Raspberry Pi OS 11
(bullseye), **chrony 4.0** and **gpsd 3.22**. It should carry over to other Pi
models; the numbers will not.

```mermaid
flowchart LR
    GPS[u-blox M8] -- "NMEA/UBX, UART 115200" --> gpsd
    GPS -- "PPS, GPIO 18" --> pps["/dev/pps0"]
    pps --> gpsd
    pps -- PPS0 --> chrony
    gpsd -- "SHM 0 / SHM 1 / socket<br>GPS0 / PSM0 / PST0" --> chrony
    temp[ambient sensor] -- chrony-tempread --> amb["/run/chrony-ambient"]
    amb -- tempcomp --> chrony
    chrony -- NTP --> clients[LAN clients]
    chrony -. "tracking.log + tempcomp.log" .-> fit[fit_tempcomp.py]
    fit -. "merged table" .-> chrony
```

## Contents

| Path | Installs to | What it does |
|---|---|---|
| `gpsd/ublox-baud-recover.sh` | `/usr/local/bin/` | Probes the UART before gpsd starts; reconfigures a factory-reset receiver from 9600 to 115200 |
| `gpsd/ublox-baud-recover.service` | `/etc/systemd/system/` | Runs the script once at boot, before `gpsd.service` |
| `systemd/gpsd-ublox-baud-recover.conf` | `/etc/systemd/system/gpsd.service.d/` | gpsd `Requires=` the recovery: it fails loudly instead of silently |
| `systemd/gpsd-chrony-coupling.conf` | `/etc/systemd/system/gpsd.service.d/` | `PartOf=chrony.service`: a chrony restart restarts gpsd too |
| `systemd/gpsd-socket-listen-lan.conf` | `/etc/systemd/system/gpsd.socket.d/` | Optional: gpsd on TCP 2947 for a monitoring host |
| `gpsd/ublox-galileo-fix.sh` | `/usr/local/bin/` | After gpsd init: Galileo on, NMEA 4.10, MON-HW/TIM-TP/NAV-CLOCK/NAV-TIMELS at 1 Hz, interference monitor |
| `gpsd/ublox-galileo-fix.service` | `/etc/systemd/system/` | Oneshot after `gpsd.service` |
| `systemd/cpufreq-performance.service` | `/etc/systemd/system/` | Pins the CPU governor to `performance` (less PPS interrupt jitter) |
| `systemd/journald-size-limit.conf` | `/etc/systemd/journald.conf.d/` | Caps the journal at 200 MB (SD-card wear) |
| `chrony/20-ntp-servers.conf` | `/etc/chrony/stratum1/` | Replaces upstream's pool lines: four named stratum-1 servers, polled politely |
| `tempcomp/chrony-tempread.sh` | `/usr/local/sbin/` | Writes the ambient temperature to `/run/chrony-ambient` (URL or sensor file) |
| `tempcomp/chrony-tempread.{service,timer}` | `/etc/systemd/system/` | Runs it every 30 s |
| `tempcomp/fit_tempcomp.py` | anywhere | Fits a residual table from chrony's logs and merges it into the deployed one |
| `tempcomp/install-tempcomp-lut.sh` | anywhere | fit → merge → install → restart chrony, with rollback |
| `tempcomp/example-lut.txt` | — | The table this server converged to; **specific to one crystal**, for comparison only |

Install the systemd units with `sudo systemctl daemon-reload` and
`sudo systemctl enable <unit>` (`enable --now` for the timer and the CPU
governor). The headers of the files repeat their install commands.

## Changes to the upstream configuration

Apart from the files above, a handful of directives in upstream's files were
changed on this server:

| File (upstream) | Change | Why |
|---|---|---|
| `/etc/default/gpsd` | `--speed 115200`, `USBAUTO="false"` | The receiver runs at 115200 (12× headroom for UBX); no USB GPS |
| `10-refclocks-pps0.conf` | `GPS0` `offset 0.116` | Measured NMEA latency at 115200: ~60 ms firmware + ~55 ms UART. It was 0.125 at 9600 |
| `30-logging.conf` | `log statistics tracking tempcomp` | `rawmeasurements measurements refclocks` wrote ~240 MB/week to the SD card. Add `refclocks` back when debugging PPS jitter |
| `30-logging.conf` | `tempcomp /run/chrony-ambient 30 /etc/chrony/stratum1/chrony.tempcomp` | Ambient instead of SoC temperature, see below |
| `00-maintaining.conf` | `bindcmdaddress <server-ip>` + `cmdallow <lan>/24` (keep `bindcmdaddress 127.0.0.1`) | Optional: lets a monitoring host run read-only `chronyc` commands over UDP 323 |

## Lessons

These are the failures that the files above exist for. Each one cost a
stretch of degraded time before it was understood.

### The receiver forgets its baud rate

A u-blox M8 that reports `ROM CORE` in `UBX-MON-VER` has its firmware in
mask ROM and **no flash**. `CFG-CFG save` is acknowledged even so, but only
lands in battery-backed RAM, kept alive through `V_BCKP` by a small capacitor
or cell on the module. After a long enough power loss the receiver boots in
factory state: **UART1 at 9600 baud, NMEA only**. gpsd keeps reading at
115200, gets garbage, and all four refclocks sit at `Reach 0`. PPS keeps
arriving, because the time pulse needs no configuration, so nothing looks
dead. The server quietly falls back to stratum 2 via the upstream servers.

`ublox-baud-recover.sh` probes the port at 115200 before gpsd starts. It
accepts NMEA headers **or** UBX framing (at least two `0xB5 0x62` pairs),
because gpsd leaves the receiver in UBX-only mode in RAM, and that survives a
warm reboot. Without the UBX check every reboot without a power cut would
block gpsd. If nothing answers at 115200 it tries 9600 and, if the receiver
is there, switches it back with `ubxtool` and saves. gpsd `Requires=` the
service, so a receiver that answers at neither rate stops gpsd outright
instead of degrading silently. If this keeps happening, the backup capacitor
on the module is worn: the script hides the symptom, not the cause.

To check your module: stop gpsd, then
`sudo ubxtool -f /dev/ttyAMA0 -s 115200 -P 18 -p MON-VER`
(`ROM CORE` = no flash, `EXT CORE` or `FIS=` = flash present).

### A chrony restart silences PST0

chronyd creates `/var/run/chrony.pps0.sock` at startup. gpsd holds a socket
to it and keeps sending after chrony restarts, but chrony has replaced the
socket with a new inode, so the datagrams go nowhere and `PST0` stays at
`Reach 0` until gpsd is restarted. `gpsd-chrony-coupling.conf` makes gpsd
`PartOf=chrony.service`, so systemd restarts it with chrony. Side effect:
`systemctl stop chrony` stops gpsd too.

### A package upgrade can close the gpsd port

gpsd is socket-activated, and the activation sockets take precedence over
`--listenany`. The stock `gpsd.socket` listens on loopback only and lives in
`/lib/systemd/system/`, which is **not** a conffile: an edit there is
silently reverted by the next gpsd package upgrade. Configure the listeners in
a drop-in under `/etc/systemd/system/gpsd.socket.d/`. The drop-in must reset
the list with a bare `ListenStream=` first: the wildcard `[::]:2947` cannot
bind while the stock `[::1]:2947` listener exists (`EADDRINUSE`), and then
gpsd refuses to start. gpsd has no authentication, so firewall port 2947.

### A gpsd restart undoes the receiver configuration

`ublox-galileo-fix.service` only runs at boot. After any gpsd restart,
including one caused by the coupling above, Galileo and the extra UBX
messages are gone. Follow up with
`sudo systemctl restart ublox-galileo-fix.service`. The configuration is
deliberately not saved to the receiver: the script is the single source of
truth.

The interference monitor's `jam_state` stays at 0 ("unknown") on M8
firmware in quiet RF conditions; only the numeric `jam_ind` (0–255) is
continuously meaningful. `jam_state 0` does not mean the monitor is off.
`NAV-SIG` needs protocol version 27 or later (M9/F9): on an M8 the
`CFG-MSG` for it is a silent no-op.

### Restarting the stack

The order matters: gpsd must start after chrony has created its socket.

```bash
sudo systemctl stop gpsd.service gpsd.socket
sudo systemctl stop chrony
sudo systemctl start chrony
sudo systemctl start gpsd.socket gpsd.service
sudo systemctl restart ublox-galileo-fix.service
chronyc sources -v
```

## Temperature compensation

A Pi's crystal drifts by a few ppm between a cold and a warm room. chrony
can correct that with `tempcomp` and a table of correction (ppm) per
temperature. Upstream feeds it the SoC temperature, which mostly follows
CPU load. This server reads the **ambient** temperature instead, which is
what the crystal actually follows. The table this server converged to
spans about 8 ppm over −10.5…34 °C (`tempcomp/example-lut.txt`); the cold
end was added by a merge after the first winter frost.

**1. Feed the temperature.** Install `chrony-tempread.sh` with its service
and timer, and give it a source with `sudo systemctl edit chrony-tempread.service`:

```ini
[Service]
Environment=CHRONY_TEMPREAD_FILE=/sys/bus/w1/devices/28-*/temperature
# or: Environment=CHRONY_TEMPREAD_URL=http://sensor.example/ambient-millidegrees
```

The value must be a plain integer in millidegrees Celsius, within
−40000…85000 by default (`CHRONY_TEMPREAD_MIN`/`_MAX`); responses over 64
bytes are refused. A failed, garbled or implausible reading leaves the file
untouched, so chrony keeps the last good value: a bogus temperature would
otherwise steer the clock. Use HTTPS if the sensor is on another host. Then point `tempcomp` in `30-logging.conf` at
`/run/chrony-ambient` (see the table above) and keep `tracking tempcomp` in
the `log` line.

**2. Let it log.** With an empty or flat table, run for at least a day, better
a week with real temperature swings.

**3. Fit and install.**

```bash
sudo ./tempcomp/install-tempcomp-lut.sh
```

`fit_tempcomp.py fit` pairs every `tracking.log` frequency with the nearest
`tempcomp.log` temperature, takes the median per 0.5 °C bin (bins with fewer
than 20 samples are dropped rather than guessed), fits a polynomial (degree
1–3, chosen by AIC) and prints minus that as a table over the measured range.
`merge` adds it to the deployed table on the union of both temperature grids.
The install script keeps the old table as `.prev`, restarts chrony and rolls
back if chrony does not come up.

**4. Repeat** after a cold spell and after a hot week: each run extends the
table at the end where new temperatures were seen.

Three rules this tool enforces, each learned the hard way:

- **A new fit is a residual, not a table.** The frequency in `tracking.log`
  is what is left *after* the deployed table has been applied. Installing a
  fit on its own throws the old table away; the correct update is
  `merged(T) = deployed(T) + residual(T)`.
- **Only data measured under the deployed table counts.** A fit that reaches
  back past the last install contains a correction that is already in the
  table, and merging it applies it twice (on this server: 1.5 ppm off until
  rolled back). `fit` ignores everything before the table's mtime and refuses
  with less than 24 h of data after it.
- **No comments in the table.** chrony 4.0 treats a `#` line in the tempcomp
  point file as a fatal error and does not start.

Outside the table chrony uses the end value, so a table fitted in spring
runs winter nights and summer heat on a constant correction. That is why
the merge grows the grid at both ends.

## Smaller things

- **CPU governor.** Raspberry Pi OS scales the Pi 2 between 600 and 900 MHz;
  each transition adds latency to the PPS interrupt. `cpufreq-performance.service`
  pins it to 900 MHz without a reboot (`force_turbo=1` in `config.txt` does
  the same at firmware level).
- **Journal size.** journald's default cap is 10 % of the file system; on
  a quiet server the journal had grown to 1.3 GB on the SD card.
- **Upstream servers.** While `PSM0` carries `trust` and `prefer`, upstream
  servers are only a sanity check and a stratum-2 fallback (`T` in
  `chronyc selectdata`). `pool pool.ntp.org minpoll 4 maxpoll 4` polls four
  random servers every 16 s, which is more than pool etiquette allows and
  occasionally picks members with tens of ms error. Four named nearby
  stratum-1 servers at `minpoll 6 maxpoll 8` are stable and polite.
- **IPv6.** On a host with only ULA addresses, an upstream server resolved to
  IPv6 sits at `Reach 0`; add `-4` to `DAEMON_OPTS` in `/etc/default/chrony`.
- **`makestep 0.2 -1`** (upstream) steps the clock at any time for errors over
  200 ms, which is what you want on a GPS-disciplined server.

## Tests

```bash
pip install numpy pytest
python -m pytest tests -q
```

The tests run the fit on synthetic chrony logs with a known frequency error,
check the merge against chrony's lookup rules, and run `chrony-tempread.sh`
against a fake sensor file.

## References

- [beta-tester/RPi-GPS-PPS-StratumOne](https://github.com/beta-tester/RPi-GPS-PPS-StratumOne): the base setup this builds on
- [gpsd Time Service HOWTO](https://gpsd.gitlab.io/gpsd/gpsd-time-service-howto.html)
- [chrony documentation](https://chrony-project.org/documentation.html) (`refclock`, `tempcomp`, `log`)
- u-blox M8 Receiver Description and Protocol Specification (UBX-13003221)

## License

[Unlicense](UNLICENSE): public domain. The upstream project is GPL-3.0 and
none of its files are included here.

Written by SA6BJU.
