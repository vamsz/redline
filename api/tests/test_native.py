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
