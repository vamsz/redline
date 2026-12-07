"""SDK instrument bridge (sdk/redline/instruments.py) into a real push feed. Real data: the NI PCI-6133 capture
(testdata/real/ni_pci6133_daqmx.tdms) plays the DAQ card (blocks) and, read one value at a time, the bench meter (poll).
The SDK's HTTP calls go through the API's test client; everything after /live/{id}/write is the product code."""
import itertools
import sys
import threading
from pathlib import Path

import numpy as np
from test_live import _program, published  # noqa: F401
from test_runs import stores  # noqa: F401

from app import tdms

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk"))
import redline  # noqa: E402
from redline.instruments import blocks, poll, scpi  # noqa: E402

CAPTURE = {n.split(".")[-1]: v for n, _, _, v in tdms.read(str(ROOT / "testdata/real/ni_pci6133_daqmx.tdms"))[0]}


class _Via(redline.Client):
    """The SDK client, talking to the API in-process instead of over HTTP."""

    def __init__(self, tc, headers):
        super().__init__("http://test")
        self.tc, self.h = tc, headers

    def _call(self, method, path, body=None):
        r = self.tc.request(method, path, json=body, headers=self.h)
        assert r.status_code < 300, r.text
        return r.json()


def _channels(client, lead, rid):
    return {c["name"]: c for c in client.get(f"/runs/{rid}", headers=lead).json()["channels"]}


def test_daq_blocks_timed_by_the_card_clock(client, as_user, org, stores, published):  # noqa: F811
    lead, pid = _program(client, as_user, org)
    rl = _Via(client, lead)
    feed = rl.start_live(pid, "push", "PCI-6133 bench")
    ai0, ai1 = CAPTURE["Dev1/ai0"][:20_000], CAPTURE["Dev1/ai1"][:20_000]  # first 2 s at 10 kS/s
    card = (([a.tolist(), b.tolist()]) for a, b in zip(np.split(ai0, 20), np.split(ai1, 20), strict=True))
    with rl.live_stream(feed["id"], flush_s=3600) as s:
        n = blocks(s, lambda: next(card, [[], []]), ["ai0 [V]", "ai1 [V]"], 10_000)
    assert n == 20_000
    ch = _channels(client, lead, feed["id"])
    for name, real in (("ai0", ai0), ("ai1", ai1)):
        c = ch[name]
        assert c["unit"] == "V" and c["sample_count"] == 20_000
        assert (c["v_min"], c["v_max"]) == (real.min(), real.max())
    run = client.get(f"/runs/{feed['id']}", headers=lead).json()
    assert abs(run["duration_s"] - 1.9999) < 1e-6  # 19,999 steps of exactly 100 µs: the card's clock, not the PC's


def test_poll_keeps_logging_when_one_instrument_fails(client, as_user, org, stores, published):  # noqa: F811
    lead, pid = _program(client, as_user, org)
    rl = _Via(client, lead)
    feed = rl.start_live(pid, "push", "Bench meters")
    meter = iter(CAPTURE["Dev1/ai1"][:40].tolist())
    stop = threading.Event()

    class Dmm:  # an SCPI meter: each query returns the next real reading as text, like a real instrument
        def query(self, q):
            assert q == "MEAS:VOLT:DC?"
            v = next(meter, None)
            if v is None:
                stop.set()
                raise TimeoutError("VI_ERROR_TMO")
            return f"{v:+.8E}\n"

    flaky = itertools.cycle([True, False, False])

    def thermocouple():
        if next(flaky):
            raise TimeoutError("no reply on COM3")
        return 21.5

    with rl.live_stream(feed["id"], flush_s=3600) as s:
        res = poll(s, {"dmm.v [V]": scpi(Dmm(), "MEAS:VOLT:DC?"), "tc.temp [°C]": thermocouple}, rate_hz=500, stop=stop)
    ch = _channels(client, lead, feed["id"])
    real = CAPTURE["Dev1/ai1"][:40]
    assert ch["dmm.v"]["sample_count"] == 40 and ch["dmm.v"]["unit"] == "V"
    assert np.isclose(ch["dmm.v"]["v_min"], real.min()) and np.isclose(ch["dmm.v"]["v_max"], real.max())
    assert res["rounds"] == 41 and res["errors"]["dmm.v [V]"] == 1  # the 41st round found the meter silent
    assert res["errors"]["tc.temp [°C]"] == 14 and ch["tc.temp"]["sample_count"] == 27  # every 3rd read failed
    assert "TimeoutError" in res["last_error"]["tc.temp [°C]"]
