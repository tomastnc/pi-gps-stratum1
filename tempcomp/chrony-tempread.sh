#!/bin/bash
# chrony-tempread — write the AMBIENT temperature, in millidegrees Celsius,
# atomically to /run/chrony-ambient for chrony's tempcomp directive:
#
#   tempcomp /run/chrony-ambient 30 /etc/chrony/stratum1/chrony.tempcomp
#
# Why ambient and not the SoC sensor: the crystal follows the room, while
# the SoC temperature mostly follows CPU load. See README, "Temperature
# compensation".
#
# Source (set one, e.g. with `systemctl edit chrony-tempread.service`):
#   CHRONY_TEMPREAD_URL   HTTP(S) URL that returns a plain integer in
#                         millidegrees (a home-automation sensor, a small
#                         web service next to a thermometer, ...)
#   CHRONY_TEMPREAD_FILE  local file with a plain integer in millidegrees,
#                         e.g. a 1-Wire DS18B20:
#                         /sys/bus/w1/devices/28-*/temperature
#
# If the source is unreachable, or returns anything but an integer within
# MIN..MAX millidegrees (default -40000..85000, the range of common
# sensors), the file is left untouched and chrony keeps the last good
# value: a bogus reading would otherwise steer the clock frequency.
# Prefer an HTTPS URL when the sensor is on another host. Runs as root
# (writes to /run).
set -euo pipefail

OUT="${CHRONY_TEMPREAD_OUT:-/run/chrony-ambient}"
MIN="${CHRONY_TEMPREAD_MIN:--40000}"
MAX="${CHRONY_TEMPREAD_MAX:-85000}"
TMP=$(mktemp --tmpdir="$(dirname "$OUT")" chrony-ambient.XXXXXX)
trap 'rm -f "$TMP" "$TMP.v"' EXIT

if [[ -n "${CHRONY_TEMPREAD_URL:-}" ]]; then
    # head bounds what is written to /run (RAM) while it arrives; with
    # pipefail curl's own failure still decides, so a body cut off
    # mid-transfer ("214" of "21437") is never taken as a reading, and an
    # oversized one ends with curl's write error once head has its 65 bytes.
    curl -fsS --retry 2 --retry-delay 1 --max-time 10 --max-filesize 64 \
        "$CHRONY_TEMPREAD_URL" 2>/dev/null | head -c 65 > "$TMP" || exit 0
elif [[ -n "${CHRONY_TEMPREAD_FILE:-}" ]]; then
    # One byte more than allowed, so an oversized file is refused below
    # rather than truncated into something that looks valid.
    # shellcheck disable=SC2086  # allow a glob such as 28-*
    head -c 65 $CHRONY_TEMPREAD_FILE > "$TMP" 2>/dev/null || exit 0
else
    echo "chrony-tempread: set CHRONY_TEMPREAD_URL or CHRONY_TEMPREAD_FILE" >&2
    exit 1
fi

# Guard chrony against a garbled or implausible reading: only swap in the
# new file if the payload is a plain integer within MIN..MAX.
# A reading is a few bytes: refuse the 65th instead of truncating.
(( $(stat -c %s "$TMP") <= 64 )) || exit 0
tr -d '[:space:]' < "$TMP" > "$TMP.v" && mv "$TMP.v" "$TMP"
v=$(cat "$TMP")
[[ $v =~ ^-?[0-9]{1,6}$ ]] || exit 0
n=$((10#${v#-}))            # base 10 even with leading zeros
[[ $v == -* ]] && n=$((-n))
if (( n >= MIN && n <= MAX )); then
    # chrony runs as _chrony and needs read access; mktemp creates 0600.
    chmod 0644 "$TMP"
    mv "$TMP" "$OUT"
fi
