"""Tests for tempcomp/fit_tempcomp.py and tempcomp/chrony-tempread.sh.

Synthetic chrony logs with a known temperature-dependent frequency error;
the fit must recover it and the merge must follow chrony's lookup rules.
"""

import importlib.util
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fit_tempcomp", ROOT / "tempcomp" / "fit_tempcomp.py")
ft = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ft)

START = datetime(2030, 1, 1, tzinfo=timezone.utc)


def write_logs(logdir, hours, freq_of_temp, temp_of_hour, start=START):
    """tracking.log every 8 s and tempcomp.log every 30 s, chrony's layout."""
    tr, tc = [], []
    for s in range(0, int(hours * 3600), 8):
        t = start + timedelta(seconds=s)
        temp = temp_of_hour(s / 3600)
        tr.append(f"{t:%Y-%m-%d %H:%M:%S} PSM0             1  {freq_of_temp(temp):9.3f}"
                  f"      0.010  4.437e-07 N  1  2.871e-07  5.415e-08  1.000e-09  5.075e-06  1.266e-05")
        if s % 30 < 8:
            tc.append(f"{t:%Y-%m-%d %H:%M:%S}  {temp:.4e}  1.5530e+00")
    (logdir / "tracking.log").write_text("\n".join(tr) + "\n")
    (logdir / "tempcomp.log").write_text("\n".join(tc) + "\n")


def sweep(lo, hi, period_h=24):
    """Temperature going lo -> hi -> lo once per period (millidegrees)."""
    def temp(h):
        x = (h % period_h) / period_h
        return lo + (hi - lo) * (1 - abs(2 * x - 1))
    return temp


def run_fit(logdir, *args):
    import io
    import contextlib
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ft.main(["fit", "--logdir", str(logdir), "--lut", str(logdir / "none"), *args])
    return rc, out.getvalue(), err.getvalue()


def test_fit_recovers_a_linear_residual(tmp_path):
    # 0.1 ppm per degree above 10 °C left uncompensated
    write_logs(tmp_path, 72, lambda T: 0.1 * (T - 10000) / 1000, sweep(5000, 15000))
    rc, out, err = run_fit(tmp_path, "--since", START.isoformat(timespec="seconds")[:19])
    assert rc == 0, err
    table = dict((int(t), float(v)) for t, v in (l.split() for l in out.splitlines()))
    assert min(table) == 5000 and max(table) == 15000
    for t, v in table.items():
        assert v == pytest.approx(-0.1 * (t - 10000) / 1000, abs=0.01)


def test_fit_ignores_data_from_before_the_deployed_table(tmp_path):
    # Old data says +1 ppm everywhere, data after the install says 0.
    write_logs(tmp_path, 48, lambda T: 0.0, sweep(5000, 9000), start=START + timedelta(days=3))
    old = tmp_path / "old"
    old.mkdir()
    write_logs(old, 48, lambda T: 1.0, sweep(5000, 9000))
    for name in ("tracking", "tempcomp"):  # rotated logs come first in time
        (tmp_path / f"{name}.log.1").write_text((old / f"{name}.log").read_text())
    lut = tmp_path / "chrony.tempcomp"
    lut.write_text("5000 +0.000\n9000 +0.000\n")
    installed = (START + timedelta(days=3)).timestamp()
    os.utime(lut, (installed, installed))
    rc, out, err = run_fit(tmp_path, "--lut", str(lut))
    assert rc == 0, err
    assert all(abs(float(l.split()[1])) < 0.01 for l in out.splitlines())


def test_fit_refuses_with_too_little_data(tmp_path):
    write_logs(tmp_path, 6, lambda T: 0.0, sweep(5000, 9000, period_h=6))
    rc, out, err = run_fit(tmp_path, "--since", START.isoformat(timespec="seconds")[:19])
    assert rc == 1 and out == "" and "h of data" in err


def test_bins_without_enough_samples_are_not_extrapolated(tmp_path):
    pairs = [(5000, 0.0)] * 50 + [(6000, 0.1)] * 50 + [(9000, 5.0)] * 3
    assert [t for t, _ in ft.bin_medians(pairs, 500)] == [5000, 6000]


def test_merge_adds_on_the_union_grid_with_chrony_clamping():
    deployed = [(5000, 1.0), (10000, 2.0)]
    residual = [(8000, 0.5), (12000, -0.5)]
    merged = dict(ft.merge(deployed, residual))
    assert merged[5000] == pytest.approx(1.0 + 0.5)      # residual clamped low
    assert merged[8000] == pytest.approx(1.6 + 0.5)      # deployed interpolated
    assert merged[10000] == pytest.approx(2.0 + 0.0)     # residual interpolated
    assert merged[12000] == pytest.approx(2.0 - 0.5)     # deployed clamped high


def test_merge_without_a_deployed_table_installs_the_residual():
    assert ft.merge([], [(5000, 0.3)]) == [(5000, 0.3)]


def test_table_has_no_comment_lines(tmp_path):
    # chrony treats a comment line in the point file as a fatal error
    text = ft.format_table([(5000, 0.25), (5500, -0.125)])
    assert text == "5000 +0.250\n5500 -0.125\n"
    p = tmp_path / "t"
    p.write_text("# comment\n" + text)
    assert ft.read_table(str(p)) == [(5000, 0.25), (5500, -0.125)]


SCRIPT = ROOT / "tempcomp" / "chrony-tempread.sh"


def tempread(tmp_path, value):
    src = tmp_path / "sensor"
    src.write_text(value)
    out = tmp_path / "chrony-ambient"
    env = dict(os.environ, CHRONY_TEMPREAD_FILE=str(src), CHRONY_TEMPREAD_OUT=str(out))
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True)
    return out


def test_tempread_writes_an_integer_reading(tmp_path):
    out = tempread(tmp_path, "21437\n")
    assert out.read_text() == "21437"
    assert oct(out.stat().st_mode & 0o777) == "0o644"


def test_tempread_keeps_the_last_value_on_garbage(tmp_path):
    out = tmp_path / "chrony-ambient"
    out.write_text("20000")
    tempread(tmp_path, "unavailable")
    assert out.read_text() == "20000"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["chrony-ambient", "sensor"]


@pytest.mark.parametrize("value", ["999999", "-41000", "85001", "1" * 40])
def test_tempread_rejects_implausible_readings(tmp_path, value):
    out = tmp_path / "chrony-ambient"
    out.write_text("20000")
    tempread(tmp_path, value)
    assert out.read_text() == "20000"


def test_tempread_bounds_a_huge_reading(tmp_path):
    out = tmp_path / "chrony-ambient"
    out.write_text("20000")
    tempread(tmp_path, "2" * 1_000_000)
    assert out.read_text() == "20000"


def test_fit_ignores_implausible_temperatures():
    # 100 s apart, so a dropped reading cannot borrow a neighbour's
    temps = [(0.0, 5000.0), (100.0, float("nan")), (200.0, 9.9e12), (300.0, -50000.0)]
    tracking = [(0.0, 0.1), (100.0, 0.2), (200.0, 0.3), (300.0, 0.4)]
    assert ft.pair_samples(tracking, temps) == [(5000.0, 0.1)]


def serve_once(raw):
    """A one-shot HTTP server that sends `raw` and closes; returns its URL."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def run():
        for _ in range(3):  # the script retries twice
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.recv(4096)
            try:
                conn.sendall(raw)
            except OSError:
                pass  # the client stopped reading: expected for oversized bodies
            conn.close()
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{srv.getsockname()[1]}/"


def tempread_url(tmp_path, raw):
    out = tmp_path / "chrony-ambient"
    out.write_text("20000")
    env = dict(os.environ, CHRONY_TEMPREAD_URL=serve_once(raw), CHRONY_TEMPREAD_OUT=str(out))
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, timeout=60)
    return out.read_text()


def test_tempread_url_accepts_a_good_reading(tmp_path):
    assert tempread_url(tmp_path, b"HTTP/1.0 200 OK\r\nContent-Length: 5\r\n\r\n21437") == "21437"


def test_tempread_url_rejects_a_truncated_body(tmp_path):
    # Content-Length promises 5 bytes, the connection drops after 3: "214"
    # would be a plausible 0.2 °C, so the failed transfer must not count.
    assert tempread_url(tmp_path, b"HTTP/1.0 200 OK\r\nContent-Length: 5\r\n\r\n214") == "20000"


def test_tempread_url_rejects_an_oversized_body_without_length(tmp_path):
    # 8 MB without Content-Length: refused, and never written out in full
    assert tempread_url(tmp_path, b"HTTP/1.0 200 OK\r\n\r\n" + b"1" * 8_000_000) == "20000"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["chrony-ambient"]


def test_tempread_file_rejects_an_oversized_file(tmp_path):
    # 64 bytes of whitespace followed by a reading: never truncated into one
    out = tmp_path / "chrony-ambient"
    out.write_text("20000")
    tempread(tmp_path, " " * 64 + "21437")
    assert out.read_text() == "20000"
