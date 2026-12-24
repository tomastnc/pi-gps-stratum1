#!/bin/bash
# install-tempcomp-lut — fit a residual tempcomp table from chrony's logs,
# add it to the deployed table and install the sum, with rollback.
#
#   sudo ./install-tempcomp-lut.sh                 # fit since the last install
#   sudo ./install-tempcomp-lut.sh --degree 3      # extra args go to `fit`
#   sudo LUT=/etc/chrony/stratum1/chrony.tempcomp ./install-tempcomp-lut.sh
#
# The residual is only valid for data measured under the deployed table,
# so fit_tempcomp.py ignores everything before the table's mtime and
# refuses with less than 24 h of data after it. Run it after the server
# has seen new temperatures (a cold spell, a hot week): the merged table
# then grows at that end.
#
# After install chrony is restarted. Watch `chronyc tracking`: Frequency
# should move towards 0 as the temperature changes. The previous table is
# kept as $LUT.prev.
set -eu

LUT="${LUT:-/etc/chrony/stratum1/chrony.tempcomp}"
LOGDIR="${LOGDIR:-/var/log/chrony}"
HERE="$(cd "$(dirname "$0")" && pwd)"
FIT="${FIT:-$HERE/fit_tempcomp.py}"

RESIDUAL=$(mktemp)
MERGED=$(mktemp)
trap 'rm -f "$RESIDUAL" "$MERGED"' EXIT

python3 "$FIT" fit --logdir "$LOGDIR" --lut "$LUT" "$@" > "$RESIDUAL"
python3 "$FIT" merge "$LUT" "$RESIDUAL" > "$MERGED"

if [[ $(wc -l < "$MERGED") -lt 2 ]]; then
    echo "merged table has fewer than 2 points, not installing" >&2
    exit 1
fi

[[ -f "$LUT" ]] && cp -p "$LUT" "$LUT.prev"
install -m 0644 "$MERGED" "$LUT"
echo "installed $(wc -l < "$LUT") points at $LUT"

systemctl restart chrony
sleep 3
if ! systemctl is-active --quiet chrony; then
    echo "chrony failed to start, rolling back to $LUT.prev" >&2
    [[ -f "$LUT.prev" ]] && mv "$LUT.prev" "$LUT"
    systemctl restart chrony
    exit 1
fi
chronyc tracking | grep -E "Frequency|Residual|Skew"
