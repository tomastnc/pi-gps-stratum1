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
# If the source is unreachable or returns anything but an integer, the
# file is left untouched and chrony keeps the last good value. Runs as
# root (writes to /run).
set -eu

OUT="${CHRONY_TEMPREAD_OUT:-/run/chrony-ambient}"
TMP=$(mktemp --tmpdir="$(dirname "$OUT")" chrony-ambient.XXXXXX)
trap 'rm -f "$TMP" "$TMP.v"' EXIT

if [[ -n "${CHRONY_TEMPREAD_URL:-}" ]]; then
    curl -fsS --retry 2 --retry-delay 1 --max-time 10 "$CHRONY_TEMPREAD_URL" -o "$TMP" || exit 0
elif [[ -n "${CHRONY_TEMPREAD_FILE:-}" ]]; then
    # shellcheck disable=SC2086  # allow a glob such as 28-*
    cat $CHRONY_TEMPREAD_FILE > "$TMP" 2>/dev/null || exit 0
else
    echo "chrony-tempread: set CHRONY_TEMPREAD_URL or CHRONY_TEMPREAD_FILE" >&2
    exit 1
fi

# Guard chrony against a garbled reading (e.g. a truncated body): only
# swap in the new file if the payload is a plain integer.
tr -d '[:space:]' < "$TMP" > "$TMP.v" && mv "$TMP.v" "$TMP"
if grep -qE '^-?[0-9]+$' "$TMP"; then
    # chrony runs as _chrony and needs read access; mktemp creates 0600.
    chmod 0644 "$TMP"
    mv "$TMP" "$OUT"
fi
