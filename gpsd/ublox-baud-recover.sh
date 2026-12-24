#!/bin/bash
# Pre-gpsd recovery: ensure u-blox UART1 is at the expected 115200 baud.
#
# Background:
#   Our u-blox M8 reports `swVersion ROM CORE 3.01` — firmware lives in
#   mask-ROM, no external flash. CFG-CFG `save` persists only to BBR
#   (battery-backed RAM). A long enough power loss drains V_BCKP and
#   the receiver factory-resets, including UART1 back to 9600 baud +
#   NMEA. gpsd then reads garbage at 115200 and chrony's refclocks sit
#   at Reach 0 — the server falls back to stratum 2 via upstream NTP.
#
# What this script does:
#   1. Probe /dev/ttyAMA0 at 115200. If we see NMEA or UBX → exit OK.
#   2. Otherwise probe at 9600. If we see NMEA there, the receiver is
#      in factory state — send CFG-PRT to switch UART1 to 115200 and
#      CFG-CFG save (will land in BBR until next power loss).
#   3. Re-verify at 115200. Exit OK on success.
#
# Runs before gpsd.service via the systemd drop-in
# /etc/systemd/system/gpsd.service.d/ublox-baud-recover.conf.
#
# Install:  /usr/local/bin/ublox-baud-recover.sh

set -u

DEV=/dev/ttyAMA0
TARGET=115200
FACTORY=9600
PROTVER=18
# 5s covers worst case: at 9600 baud the first ~150 bytes after an stty
# speed change are typically bit-sync garbage; a NMEA header still
# arrives well inside 1500 bytes (≈1.6s) but we keep margin for slow
# fix-acquisition states.
READ_SECS=5

log() { logger -t ublox-baud-recover "$*"; echo "ublox-baud-recover: $*"; }

# Returns 0 if the receiver is speaking at $1 baud — either NMEA sentence
# headers ($G..) or u-blox binary UBX framing (0xB5 0x62 sync pairs).
#
# Why UBX must be accepted: gpsd switches the M8 to UBX-only output in
# receiver RAM when it activates the device. That RAM state survives a
# warm reboot (module keeps power, only the Pi restarts), so after any
# reboot without a power loss the port carries pure UBX at 115200 and an
# NMEA-only probe false-negatives — gpsd is then blocked from starting
# even though the receiver is perfectly healthy.
#
# NMEA header format: $ + talker(2 chars, G-prefixed) + sentence(3) + ,
# Example matches: $GNRMC,  $GPGSV,  $GLGSA,  $GAGGA,  $GBRMC,
# `-a` makes grep treat the raw byte stream as text (CR/LF, binary).
speaks_at() {
    local baud=$1 buf=/run/ublox-baud-recover.probe n
    stty -F "$DEV" "$baud" raw -echo -echoe -echok -echoctl -echoke 2>/dev/null || return 2
    LC_ALL=C timeout "$READ_SECS" head -c 2000 "$DEV" > "$buf" 2>/dev/null
    if LC_ALL=C grep -aqE '\$G[A-Z][A-Z0-9]{3},' "$buf"; then
        rm -f "$buf"
        return 0
    fi
    # Require >=2 UBX sync pairs: a single 0xB5 0x62 can appear by chance
    # in 2000 bytes of wrong-baud bit garbage (~3%); two occurrences make
    # a false positive vanishingly unlikely, and real UBX traffic (MON-HW,
    # NAV-CLOCK, TIM-TP at 1 Hz each) yields many pairs per probe window.
    n=$(LC_ALL=C grep -aoF $'\xb5\x62' "$buf" | wc -l)
    rm -f "$buf"
    [[ $n -ge 2 ]]
}

if [[ ! -c $DEV ]]; then
    log "FAIL: $DEV missing — receiver not wired or kernel module not loaded"
    exit 1
fi

if speaks_at "$TARGET"; then
    log "OK: receiver (NMEA or UBX) already streaming at $TARGET baud, no recovery needed"
    exit 0
fi

log "no NMEA/UBX at $TARGET — probing factory $FACTORY"

if ! speaks_at "$FACTORY"; then
    log "FAIL: no NMEA/UBX at $TARGET or $FACTORY — check antenna, GPS fix, UART wiring"
    exit 1
fi

log "receiver responding at $FACTORY — reconfiguring UART1 to $TARGET"

# -s = current serial speed, -S = target speed for the receiver port
if ! ubxtool -f "$DEV" -s "$FACTORY" -S "$TARGET" -P "$PROTVER" -w 1 >/dev/null 2>&1; then
    log "FAIL: ubxtool -S $TARGET returned non-zero"
    exit 1
fi
sleep 1

# SAVE persists to BBR only on this hardware (no flash present), but doing
# it anyway is correct: if the module is ever swapped for a flash-bearing
# variant the save just starts working without code changes.
if ! ubxtool -f "$DEV" -s "$TARGET" -p SAVE -P "$PROTVER" -w 1 >/dev/null 2>&1; then
    log "WARN: CFG-CFG SAVE failed — running config holds for this boot only"
fi

if speaks_at "$TARGET"; then
    log "OK: receiver now streaming at $TARGET"
    exit 0
fi

log "FAIL: reconfigured to $TARGET but no NMEA/UBX on re-verify"
exit 1
