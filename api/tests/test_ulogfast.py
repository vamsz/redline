"""The numpy ULog data reader gives exactly what pyulog gives (pyulog's own equality: every topic's data, params,
changed params with their times, logged messages, dropouts) on real PX4 logs; unusual files fall back to pyulog.
Both engines: the Rust hot loops (redline_native, in the release image) and the pure-Python ones."""
import pathlib

import pytest
from pyulog import ULog

from app import ulogfast

REAL = pathlib.Path(__file__).resolve().parents[2] / "testdata" / "real"


@pytest.fixture(params=["python", "rust"], autouse=True)
def engine(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(ulogfast, "_rs", None)
    elif ulogfast._rs is None:
        pytest.skip("redline_native not built here (release image / api/native)")


@pytest.mark.parametrize("name,fast", [("sample.ulg", True), ("px4_v6x_hexa_flight.ulg", True),
                                       ("sample_appended_multiple.ulg", False)])  # appended data: pyulog's path
def test_same_as_pyulog(name, fast):
    ref, got = ULog(str(REAL / name)), ulogfast.read(str(REAL / name))
    assert (type(got) is not ULog) == fast
    assert got == ref
    assert got.last_timestamp == ref.last_timestamp
    assert got.changed_parameters == ref.changed_parameters and got.dropouts == ref.dropouts


def test_filtered_read_same_as_pyulog():
    names = ["vehicle_gps_position", "sensor_gps"]
    assert ulogfast.read(str(REAL / "sample.ulg"), names) == ULog(str(REAL / "sample.ulg"), names)
