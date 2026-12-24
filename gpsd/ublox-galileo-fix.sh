#!/bin/bash
# Post-gpsd-init u-blox configuration for the stratum-1 server.
#
# Originally a workaround for gpsd 3.22 disabling Galileo on M8 receivers
# (hence the filename). Now also enables extra UBX messages that gpsd
# does not activate by default but that we want for RF/health monitoring.
#
# Runs once at boot after gpsd is up. All CFG writes use the 3-byte
# short form of CFG-MSG which sets the rate on the current port (UART1
# via /dev/ttyAMA0) — gpsd reads that port, so the messages flow into
# its raw stream automatically.
#
# Not persisted to flash (no CFG-CFG save) on purpose: this boot-time
# script is the single source of truth for receiver configuration, so
# settings can never drift out of sync with the repo.
#
# Install: /usr/local/bin/ublox-galileo-fix.sh

sleep 10  # wait for gpsd to finish initializing u-blox

UBX="ubxtool --device /dev/ttyAMA0 -P 18"

# Enable Galileo (gpsd 3.22 disables it; fix removable after gpsd >= 3.24).
$UBX -e GALILEO 2>/dev/null

# Set NMEA version to 4.10 so GAGSV (Galileo) sentences are emitted.
$UBX -c '06,17,00,41,00,02,00,00,00,00,00,00,00,01,00,00,00,00,00,00,00,00' 2>/dev/null

# Enable UBX-MON-HW (class 0x0A, id 0x09) at 1 Hz on UART1 — exposes
# jamming indicator, AGC, antenna status/power, noise level. Used by
# the dashboard for RF health monitoring.
$UBX -c '06,01,0a,09,01' 2>/dev/null

# Enable UBX-TIM-TP (class 0x0D, id 0x01) at 1 Hz on UART1 — exposes
# qErr, the PPS edge quantization error in picoseconds. This is the
# single most direct quality metric for our time pulse (separate from
# chrony's estimate, which is downstream). Payload is 16 bytes + 8 UBX
# overhead = 24 B/s at 1 Hz — trivial compared to the 115200 baud
# UART capacity.
$UBX -c '06,01,0d,01,01' 2>/dev/null

# Enable UBX-NAV-CLOCK (class 0x01, id 0x22) at 1 Hz — receiver's
# internal clock bias (clkB, ns) and drift rate (clkD, ns/s) against
# GPS system time, plus its own estimated accuracy (tAcc ns, fAcc ps/s).
# Independent second opinion on time quality that doesn't share chrony's
# own error model. Payload 20B + 8B = 28 B/s.
$UBX -c '06,01,01,22,01' 2>/dev/null

# Enable UBX-NAV-TIMELS (class 0x01, id 0x26) every 10 s — leap-second
# table from the navigation messages. Rarely changes, so 10 s poll is
# plenty. Tells us current TAI-UTC offset + any announced future leap
# event with up to ~6 months of advance warning. Payload 24B + 8B
# = 3.2 B/s average.
$UBX -c '06,01,01,26,0a' 2>/dev/null

# (NAV-SIG was considered here but requires PROTVER >= 27, which is
#  u-blox M9/F9 territory. Our M8 receiver is at PROTVER 18 and does
#  not have NAV-SIG in its firmware — sending CFG-MSG for it was a
#  silent no-op. NAV-SAT from gpsd's JSON output gives us per-satellite
#  data which covers most use cases; per-signal data is only available
#  after a hardware upgrade.)

# Enable UBX-CFG-ITFM (interference monitor). Receiver ACKs this; however
# in practice MON-HW's jammingState field stays at 0 ("unknown") in quiet
# RF environments — M8 firmware only surfaces state 1/2/3 when the CW or
# broadband threshold is actually crossed. The numeric jam_ind field
# (which the dashboard uses) is populated independently of state and does
# not require this command. We keep this enable-with-defaults call so
# that if real jamming occurs, state transitions are captured too.
# Bytes decode: config = 0x2D62ACF3 (enable=1 + default thresholds),
#               config2 = 0x0000A5AE (antSetting=active).
$UBX -c '06,39,f3,ac,62,2d,ae,a5,00,00' 2>/dev/null

logger 'ublox-galileo-fix: Galileo enabled, NMEA 4.10 set, MON-HW streaming @1Hz, ITFM enabled'
