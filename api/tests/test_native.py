"""The Rust hot loops (redline_native, built into the release image) write exactly what the Python code writes.
CSV rows: every numeric value of a real PX4 flight, as the shared export renders them (f"{t:.9f}", repr(v), and
the leading-' guard on cells that start with '-')."""
import pathlib

import numpy as np
import pytest
from pyulog import ULog

from app import share

REAL = pathlib.Path(__file__).resolve().parents[2] / "testdata" / "real"
pytestmark = pytest.mark.skipif(share._rs is None, reason="redline_native not built here (release image / api/native)")


def test_csv_rows_byte_identical_to_python_on_a_real_flight():
    log = ULog(str(REAL / "px4_v6x_hexa_flight.ulg"))
    for d in log.data_list:
        t = (d.data["timestamp"].astype(np.int64) - log.start_timestamp) / 1e6
        for name, v in d.data.items():
            if v.dtype.kind not in "biuf" or name == "timestamp":
                continue
            v = v.astype(np.float64)
            mid = f",{d.name}.{name},,"
            want = "".join(f"{share._num(f'{a:.9f}')}{mid}{share._num(repr(b))}\r\n"
                           for a, b in zip(t.tolist(), v.tolist(), strict=True)).encode()
            assert share._rs.csv_rows(t, v, mid.encode()) == want, f"{d.name}.{name}"


def _tlog_reference(path: str) -> dict:
    """Independent reference: pymavlink's own decoder per frame, MAVLink 1 frames with the v1 module (no extension
    fields), MAVLink 2 frames with the v2 module. {name: (unit, [t_ns], [v])} in first-seen order."""
    from pymavlink.dialects.v10 import all as v10
    from pymavlink.dialects.v20 import all as v20

    b, pos, out = pathlib.Path(path).read_bytes(), 0, {}
    dec = {0xFE: v10.MAVLink(None), 0xFD: v20.MAVLink(None)}
    while pos + 8 < len(b):
        tusec, f = int.from_bytes(b[pos:pos + 8], "big"), b[pos + 8:]
        total = f[1] + (8 if f[0] == 0xFE else 12 + (13 if f[2] & 1 else 0))  # signed: 13-byte signature
        if len(f) < total:
            break
        m = dec[f[0]].decode(bytearray(f[:total]))
        prefix = "" if m.get_srcSystem() == 1 else f"sys{m.get_srcSystem()}."
        for field in m.get_fieldnames():
            v = getattr(m, field)
            if isinstance(v, int | float) and not isinstance(v, bool):
                unit, ts, vs = out.setdefault(f"{prefix}{m.get_type()}.{field}",
                                              (m.fieldunits_by_name.get(field) or "", [], []))
                ts.append(round(tusec * 1.0e-6 * 1e9))
                vs.append(float(v))
        pos += 8 + total
    return out


@pytest.mark.parametrize("name", ["ardupilot_plane_20170710.tlog", "ardusub_bench.tlog"])
def test_tlog_rust_and_pymavlink_paths_decode_every_frame(name, monkeypatch):
    """The plane log switches from MAVLink 1 to 2 mid-flight: every frame must arrive, decoded with its protocol."""
    from pymavlink import mavutil

    from app import parsers

    path = str(REAL / name)
    ref = _tlog_reference(path)
    with monkeypatch.context() as m:
        m.setattr(parsers, "_tlog_fast", lambda *a: None)
        slow = list(parsers.parse_tlog(path))
    fast = parsers._tlog_fast(path, mavutil)
    assert fast is not None, "a clean real tlog must take the Rust path"
    for got in (slow, fast):
        assert [(c.name, c.unit) for c in got] == [(k, u) for k, (u, _t, _v) in ref.items()]
        for c in got:
            _u, t, v = ref[c.name]
            assert np.array_equal(c.t_ns, t) and np.array_equal(c.v, v, equal_nan=True), c.name


def test_candump_frames_same_as_python_can(monkeypatch):
    """Every data frame python-can reads from a real truck's candump log, field for field; decoded channels equal."""
    import can

    from app import parsers

    path, dbc = str(REAL / "kenworth_t660_drive.log"), str(REAL / "j1939_demo.dbc")
    with can.LogReader(path) as r:
        ref = [(m.timestamp, m.arbitration_id, m.is_extended_id, bytes(m.data)) for m in r
               if not (m.is_error_frame or m.is_remote_frame)]
    with parsers._can_frames(path, can) as frames:
        got = [(t, i, e, bytes(d)) for t, i, e, d in frames]
    assert got == ref and len(got) > 100_000
    fast = list(parsers.parse_can(path, dbc))
    monkeypatch.setattr(share, "_rs", None)
    from app import ulogfast

    monkeypatch.setattr(ulogfast, "_rs", None)
    slow = list(parsers.parse_can(path, dbc))
    assert [(c.name, c.unit) for c in fast] == [(c.name, c.unit) for c in slow]
    for a, b in zip(fast, slow, strict=True):
        assert np.array_equal(a.t_ns, b.t_ns) and np.array_equal(a.v, b.v, equal_nan=True), a.name


@pytest.mark.parametrize("name", ["ch10_kc135_d200_opscheck.c10", "ch10_heim_gss100.c10"])
def test_ch10_rust_equals_python_loop(name, monkeypatch):
    """Real Chapter 10 recordings: 1553 raw words, ARINC 429 labels (standard table) and 1553 ICD bit fields
    (unsigned + signed with scale/offset) come out identical, in the same order, from both decoders."""
    from app import icd

    rows = icd.parse_csv("type,name,unit,rt,tr,sa,word,lsb,msb,encoding,scale,offset\n"
                         "1553,w5_low_byte,count,1,R,11,5,0,7,unsigned,1,0\n"
                         "1553,w5_signed_x0.5,unit,1,R,11,5,0,15,signed,0.5,10\n"
                         "1553,first_word,raw,2,R,1,1,,,unsigned,1,0\n")
    path = str(REAL / name)
    fast = list(icd.decode(path, rows))
    from app import ulogfast

    monkeypatch.setattr(ulogfast, "_rs", None)
    slow = list(icd.decode(path, rows))
    assert [(c.name, c.unit) for c in fast] == [(c.name, c.unit) for c in slow] and len(fast) > 50
    for a, b in zip(fast, slow, strict=True):
        assert np.array_equal(a.t_ns, b.t_ns) and np.array_equal(a.v, b.v, equal_nan=True), a.name
