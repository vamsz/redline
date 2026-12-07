"""NI TDMS import. Real data: an NI PCI-6133 capture (BNC-2110, 2 AI channels at 10 kS/s) written by NI-DAQmx TDMS
logging, i.e. DAQmx raw int16 + NI linear scale (juliancabaleiro/nidaqmx-python-examples, MIT).
Expected values come from npTDMS 1.14.0, an independent reader: SHA-256 of each channel's float64 values."""
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from test_runs import _setup, stores  # noqa: F401

from app import parsers, tdms, worker

TDMS = Path(__file__).resolve().parents[2] / "testdata" / "real" / "ni_pci6133_daqmx.tdms"
NPTDMS = {  # name: (sha256 of float64 LE values, min, max, last)
    "PCI-TDMS.Dev1/ai0": ("0f24908ec91a8db252fbaf6c40c020771e83ecc9cf36e9d66a4f13faeaa889c7",
                          -0.0048828125, 5.006103515625, 0.015869140625),
    "PCI-TDMS.Dev1/ai1": ("0f04324179638399bbcc19a5895fb8326cda6558b87a02884e4edb3acbdb3ae8",
                          -0.01708984375, 4.998779296875, 3.31298828125),
}
START = datetime(2024, 3, 12, 16, 48, 58, 827771, tzinfo=UTC)


def test_detected_by_name_and_bytes():
    assert parsers.detect("rig.tdms") == "tdms"
    assert parsers.detect("rig.bin", TDMS.read_bytes()[:64]) == "tdms"


def test_daqmx_raw_values_match_independent_reader():
    chans = {c.name: c for c in parsers.parse(str(TDMS), "tdms")}
    assert set(chans) == set(NPTDMS)
    for name, (sha, lo, hi, last) in NPTDMS.items():
        c = chans[name]
        assert c.unit == "Volts" and len(c.v) == 303_104
        assert hashlib.sha256(c.v.astype("<f8").tobytes()).hexdigest() == sha
        assert (c.v.min(), c.v.max(), c.v[-1]) == (lo, hi, last)
        assert c.t_ns[0] == 0 and set(np.diff(c.t_ns)) == {100_000}  # 10 kS/s, no drift over 30 s


def test_start_time_from_waveform_properties():
    meta = parsers.metadata(str(TDMS), "tdms")
    assert abs(meta["utc_offset_ns"] - int(START.timestamp() * 1e9)) < 1000
    assert meta["events"] == []


def test_logger_stopped_mid_write(tmp_path):
    """A DAQ PC that lost power: the last segment is cut short. Everything written is kept, nothing invented."""
    cut = tmp_path / "cut.tdms"
    cut.write_bytes(TDMS.read_bytes()[:700_000])
    whole = {n: v for n, _, _, v in tdms.read(str(TDMS))[0]}
    for n, _, _, v in tdms.read(str(cut))[0]:
        assert len(v) == 173_976  # what npTDMS reads from the same bytes
        np.testing.assert_array_equal(v, whole[n][:len(v)])


def test_real_capture_end_to_end(client, as_user, org, stores):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    run = client.post(f"/programs/{pid}/runs", headers=lead, files={"file": (TDMS.name, TDMS.read_bytes())}).json()
    worker.ingest(stores.queued[-1])
    r = client.get(f"/runs/{run['id']}", headers=lead).json()
    assert r["status"] == "ready", r["error"]
    assert r["format"] == "tdms" and {c["name"] for c in r["channels"]} == set(NPTDMS)
    assert 30.2 < r["duration_s"] < 30.4
