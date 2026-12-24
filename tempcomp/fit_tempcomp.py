#!/usr/bin/env python3
"""Fit a chrony tempcomp lookup table from chrony's own logs.

chrony's `tempcomp` directive with a point file applies a frequency
correction looked up from the current temperature. This tool measures how
much frequency error is LEFT while the deployed table is active, and turns
that into a residual table that `merge` adds to the deployed one.

    fit_tempcomp.py fit   [--logdir DIR] [--lut FILE] [--since ...]
    fit_tempcomp.py merge DEPLOYED RESIDUAL

Needs `log tracking tempcomp` in chrony.conf (tracking.log gives the
frequency chrony is steering, tempcomp.log the temperature it read).

Why residuals: the frequency in tracking.log is what chrony still has to
correct on top of the compensation it is already applying. The right
update is therefore merged(T) = deployed(T) + residual(T), never a
replacement. A residual is only valid for data measured under the table
that is deployed now, so `fit` by default ignores everything logged
before the deployed table's mtime. Fitting across an install would add
the same correction twice.

Temperatures are in the unit of the sensor file (millidegrees for
/run/chrony-ambient and /sys/class/thermal), the unit chrony's table uses.
Only Python 3 and NumPy are needed (Raspberry Pi OS: python3-numpy).
"""

from __future__ import annotations

import argparse
import bisect
import glob
import gzip
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np

# Samples per temperature bin before the bin is used in the fit.
MIN_BIN_SAMPLES = 20
# A tracking sample is matched to the nearest temperature within this.
MATCH_SECONDS = 60
# Plausible sensor range in millidegrees (chrony-tempread.sh uses the same
# defaults). Readings outside it, or not finite, are ignored.
TEMP_MIN, TEMP_MAX = -40000.0, 85000.0


def _open(path):
    return gzip.open(path, "rt") if path.endswith(".gz") else open(path)


def _parse_time(date, time):
    # chrony logs in UTC
    return datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc).timestamp()


def read_log(logdir, name, value_columns):
    """Rows (t, values...) from name.log and its rotations, sorted by time.
    Banner and malformed lines are skipped."""
    rows = []
    for path in glob.glob(os.path.join(logdir, name + ".log*")):
        with _open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) <= max(value_columns):
                    continue
                try:
                    t = _parse_time(parts[0], parts[1])
                    rows.append((t, *(float(parts[c]) for c in value_columns)))
                except ValueError:
                    continue
    rows.sort()
    return rows


def pair_samples(tracking, temps, since=0.0):
    """(temperature, frequency ppm) for each tracking sample after `since`
    that has a temperature reading within MATCH_SECONDS."""
    temps = [r for r in temps if math.isfinite(r[1]) and TEMP_MIN <= r[1] <= TEMP_MAX]
    times = [r[0] for r in temps]
    out = []
    for t, freq in tracking:
        if t < since:
            continue
        i = bisect.bisect_left(times, t)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(times) and abs(times[j] - t) <= MATCH_SECONDS:
                if best is None or abs(times[j] - t) < abs(times[best] - t):
                    best = j
        if best is not None and math.isfinite(freq):
            out.append((temps[best][1], freq))
    return out


def bin_medians(pairs, step):
    """Median frequency per temperature bin of width `step`, bins with
    fewer than MIN_BIN_SAMPLES samples dropped. Using bin medians weighs
    every temperature equally, however long the server sat at it."""
    bins = {}
    for temp, freq in pairs:
        bins.setdefault(round(temp / step) * step, []).append(freq)
    return sorted((t, float(np.median(v))) for t, v in bins.items()
                  if len(v) >= MIN_BIN_SAMPLES)


def fit_poly(points, degree="auto"):
    """Polynomial through (temperature, freq) points. With degree "auto"
    the degree (1-3) with the lowest AIC wins."""
    x = np.array([p[0] for p in points], float)
    y = np.array([p[1] for p in points], float)
    degrees = [1, 2, 3] if degree == "auto" else [int(degree)]
    best = None
    for d in degrees:
        if len(x) < d + 2:
            continue
        coef = np.polyfit(x, y, d)
        rss = float(np.sum((np.polyval(coef, x) - y) ** 2))
        aic = len(x) * math.log(max(rss, 1e-30) / len(x)) + 2 * (d + 1)
        if best is None or aic < best[0]:
            best = (aic, d, coef)
    if best is None:
        raise ValueError(f"too few temperature bins ({len(x)}) for the fit")
    return best[1], best[2]


def residual_table(points, degree="auto", step=500):
    """Residual LUT: minus the fitted frequency, on the bin grid that the
    data covers (chrony clamps to the end points outside it)."""
    d, coef = fit_poly(points, degree)
    lo, hi = points[0][0], points[-1][0]
    grid = np.arange(lo, hi + step / 2, step)
    return d, [(int(t), -float(np.polyval(coef, t))) for t in grid]


def read_table(path):
    pts = []
    with open(path) as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#"):
                t, v = s.split()
                pts.append((int(float(t)), float(v)))
    return sorted(pts)


def interp(pts, t):
    """chrony's lookup: linear inside, clamped to the end points outside."""
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
    raise AssertionError("unreachable")


def merge(deployed, residual):
    """deployed + residual on the union of both grids, so the table grows
    at either end when new temperatures have been seen."""
    if not deployed:
        return list(residual)
    grid = sorted({t for t, _ in deployed} | {t for t, _ in residual})
    return [(t, interp(deployed, t) + interp(residual, t)) for t in grid]


def format_table(pts):
    # chrony's point-file parser rejects comment lines: numbers only.
    return "".join(f"{t} {v:+.3f}\n" for t, v in pts)


def _since(arg, lut):
    if arg == "lut":
        return os.stat(lut).st_mtime if os.path.exists(lut) else 0.0
    if arg[-1:] in ("h", "d") and arg[:-1].isdigit():
        hours = int(arg[:-1]) * (24 if arg[-1] == "d" else 1)
        return (datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp()
    return datetime.fromisoformat(arg).replace(tzinfo=timezone.utc).timestamp()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fit a chrony tempcomp lookup table from chrony's own logs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fit", help="print a residual table to stdout")
    f.add_argument("--logdir", default="/var/log/chrony")
    f.add_argument("--lut", default="/etc/chrony/stratum1/chrony.tempcomp",
                   help="deployed table; its mtime is the default --since")
    f.add_argument("--since", default="lut",
                   help="'lut' (default), 7d, 24h or an ISO time (UTC)")
    f.add_argument("--degree", default="auto", choices=["auto", "1", "2", "3"])
    f.add_argument("--step", type=int, default=500, choices=range(100, 5001),
                   metavar="100..5000",
                   help="grid step in sensor units (default 500 = 0.5 °C)")
    f.add_argument("--min-hours", type=float, default=24,
                   help="refuse with less data than this after --since")
    m = sub.add_parser("merge", help="print deployed + residual to stdout")
    m.add_argument("deployed")
    m.add_argument("residual")
    a = ap.parse_args(argv)

    if a.cmd == "merge":
        deployed = read_table(a.deployed) if os.path.exists(a.deployed) else []
        sys.stdout.write(format_table(merge(deployed, read_table(a.residual))))
        return 0

    since = _since(a.since, a.lut)
    tracking = read_log(a.logdir, "tracking", [4])
    temps = read_log(a.logdir, "tempcomp", [2])
    pairs = pair_samples(tracking, temps, since)
    if not pairs:
        print("no tracking samples with a temperature after --since", file=sys.stderr)
        return 1
    first = max(since, tracking[0][0])
    span_h = (tracking[-1][0] - first) / 3600
    if span_h < a.min_hours:
        print(f"only {span_h:.1f} h of data under the deployed table "
              f"(need {a.min_hours:g} h); wait, or lower --min-hours", file=sys.stderr)
        return 1
    points = bin_medians(pairs, a.step)
    try:
        degree, table = residual_table(points, a.degree, a.step)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{len(pairs)} samples over {span_h:.1f} h, {len(points)} bins "
          f"{points[0][0]:g}..{points[-1][0]:g}, degree {degree}; "
          f"residual {min(v for _, v in table):+.3f}..{max(v for _, v in table):+.3f} ppm",
          file=sys.stderr)
    sys.stdout.write(format_table(table))
    return 0


if __name__ == "__main__":
    sys.exit(main())
