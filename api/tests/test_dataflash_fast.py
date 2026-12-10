"""The vectorised DataFlash reader gives exactly what pymavlink's message-by-message pass gives (names in first-seen
order, units, times, scaled values) on real ArduPilot logs."""
import pathlib

import numpy as np
import pytest
from pymavlink import DFReader

from app import parsers

REAL = pathlib.Path(__file__).resolve().parents[2] / "testdata" / "real"


def _merged(chunks) -> dict:
    out = {}
    for c in chunks:
        unit, ts, vs = out.setdefault(c.name, (c.unit, [], []))
        assert unit == c.unit
        ts.append(c.t_ns)
        vs.append(c.v)
    return {k: (u, np.concatenate(t), np.concatenate(v)) for k, (u, t, v) in out.items()}


@pytest.mark.parametrize("name", ["ardupilot_plane_20170710.bin", "ardupilot_vtol_pinpoint_f01.bin"])
def test_fast_dataflash_equals_pymavlink(name):
    path = str(REAL / name)
    log = DFReader.DFReader_binary(path)
    try:
        ref = _merged(parsers._df_read(log, 500_000))
    finally:
        log.close()
    log = DFReader.DFReader_binary(path)
    try:
        fast = parsers._df_fast(log)
    finally:
        log.close()
    assert fast is not None, "a clean real log must take the fast path"
    got = _merged(fast)
    assert list(got) == list(ref)
    for k, (unit, t, v) in ref.items():
        assert got[k][0] == unit, k
        assert np.array_equal(got[k][1], t), k
        assert np.array_equal(got[k][2], v, equal_nan=True), k
