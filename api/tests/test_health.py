"""Automatic run findings on real recordings: true problems found, no false alarms on healthy / parked data."""
import warnings

import numpy as np
import pytest
from test_runs import REAL, _setup, stores  # noqa: F401

from app import health, learned, parsers, worker


def _series(name, fmt):
    acc = {}
    for c in parsers.parse(str(REAL / name), fmt):
        ok = np.isfinite(c.v)
        t, v = c.t_ns[ok], c.v[ok]
        if c.name in acc:
            t, v = np.r_[acc[c.name][0], t], np.r_[acc[c.name][1], v]
        o = np.argsort(t, kind="stable")
        acc[c.name] = (t[o], v[o], c.unit)
    return acc


def _scan(name, fmt, history=()):
    events = parsers.metadata(str(REAL / name), fmt).get("events", [])
    return health.scan(_series(name, fmt), events, list(history))


def test_logged_error_is_a_critical_finding():
    f = _scan("sample.ulg", "ulog")["findings"]
    assert f[0]["severity"] == "critical" and "no barometer found" in f[0]["text"] and "(4x)" in f[0]["text"]


def test_failsafe_and_the_impact_behind_it():
    """Real PX4 hexa flight: PX4 logged a failsafe; gyro + accelerometer spike together at t~459.4 s."""
    f = _scan("px4_v6x_hexa_flight.ulg", "ulog")["findings"]
    assert any(x["kind"] == "event" and "Failsafe activated" in x["text"] for x in f)
    spikes = {x["channel"]: x["t"] for x in f if x["kind"] == "spikes"}
    assert 459.3 < spikes["sensor_combined.gyro_rad[0]"] < 459.6
    assert 459.3 < spikes["sensor_combined.accelerometer_m_s2[1]"] < 459.6
    frozen = [x for x in f if x["kind"] == "stuck" and len(x.get("channels", [])) > 1]
    assert frozen and "froze together" in frozen[0]["text"]  # 12 range-finder estimator channels = one finding


def test_no_false_alarms_on_clean_recordings():
    for name, fmt in [("seabird_sta0860.cnv", "cnv"), ("iss_nasa_jsc.oem", "oem"), ("ardusub_bench.tlog", "tlog"),
                      ("ch10_heim_gss100.c10", "ch10")]:
        assert _scan(name, fmt)["findings"] == [], name


def test_truck_at_rest_and_heading_wrap_are_not_findings():
    chans = {c.name: c for c in parsers.parse(str(REAL / "kenworth_t660_drive.log"), "candump",
                                              str(REAL / "j1939_demo.dbc"))}
    s = {n: (c.t_ns, c.v, c.unit) for n, c in chans.items()}
    assert health.scan(s, [], [])["findings"] == []
    f = _scan("ardupilot_vtol_pinpoint_f01.bin", "dataflash")["findings"]
    assert not [x for x in f if x["kind"] == "disagree" and "Yaw" in x["channel"]]  # 359 vs 1 deg is 2 apart


def _uavfd():
    z = np.load(REAL / "uavfd_features.npz")
    names = sorted({k.split(".")[0] for k in z.files})
    return {n: ([str(c) for c in z[f"{n}.cols"]], z[f"{n}.X"]) for n in names}


def _flags(res):
    return [f for f in res["findings"] if f["severity"] != "info"]


def test_learned_normal_finds_chipped_blades_from_six_healthy_flights():
    """UAV-FD hexarotor: normal learned from its 6 healthy flights, no channel names given. A 10 % chipped blade on
    motor 2 / 5 / 6 shows as channels breaking their usual relationships together, vibration among them."""
    runs = _uavfd()
    healthy = [r for n, r in runs.items() if n.startswith("NO_FAULT")]
    for name in ("FAULT_M2_10", "FAULT_M5_10", "FAULT_M6_10"):
        top = _flags(learned.assess(healthy, runs[name]))
        assert top and top[0]["kind"] == "learned" and len(top[0]["channels"]) >= 2, name
        assert any(c.startswith("VIBE.") for f in top for c in f["channels"]), (name, top[0]["text"])
        assert "never seen in 6 earlier runs" in top[0]["text"] and top[0]["t"] is not None
    m2 = _flags(learned.assess(healthy, runs["FAULT_M2_10"]))[0]
    assert m2["severity"] == "critical" and "VIBE.VibeY level higher" in m2["text"]


def test_learned_normal_on_held_out_healthy_flights():
    """Each healthy flight judged against the other five (what the product sees). Measured: NO_FAULT5 and 6 quiet;
    the others carry real novelty for a 5-flight history (NO_FAULT1 flown at another site, NO_FAULT2's battery
    voltage step on all six ESCs at t~132 s) - each one click from 'mark as normal'. Pinned so it cannot get worse."""
    runs = {n: r for n, r in _uavfd().items() if n.startswith("NO_FAULT")}
    loud = {n for n, r in runs.items() if _flags(learned.assess([x for m, x in runs.items() if m != n], r))}
    assert "NO_FAULT5" not in loud and "NO_FAULT6" not in loud, loud
    assert len(loud) <= 4, loud


def test_finding_names_the_channel_that_broke_first():
    runs = _uavfd()
    top = _flags(learned.assess([r for n, r in runs.items() if n.startswith("NO_FAULT")], runs["FAULT_M2_10"]))[0]
    assert "first to break: VIBE.VibeY" in top["text"] and "than its partners predict" in top["text"], top["text"]


def test_recurring_break_is_known_behaviour_not_a_new_fault():
    """The chipped-blade break, seen in 2 of the last runs, is downgraded to 'recurring' (ESA's daily events);
    once only, or on other channels, it stays a fault."""
    runs = _uavfd()
    healthy = [r for n, r in runs.items() if n.startswith("NO_FAULT")]
    fresh = lambda: learned.assess(healthy, runs["FAULT_M6_10"])["findings"]  # noqa: E731
    sig = learned.signature(fresh())
    assert _flags({"findings": learned.mark_recurring(fresh(), [sig, []])})  # seen once: still a fault
    assert _flags({"findings": learned.mark_recurring(fresh(), [[({"other.x"}, 1e9)], [({"other.y"}, 1e9)]])})
    small = [[(s, size / 5) for s, size in sig]] * 2  # same channels, but they broke 5x softer before
    assert _flags({"findings": learned.mark_recurring(fresh(), small)})
    done = learned.mark_recurring(fresh(), [sig, [], sig])
    assert not _flags({"findings": done})
    f = next(x for x in done if x.get("recurring"))
    assert f["recurring"] == 2 and f["text"].startswith("recurring, seen in 2 of the last 3 runs")
    assert learned.signature(done)  # still counts toward the next run's recurrence


def test_features_from_raw_flight():
    s = _series("uavfd_fault_m4_10.mat", "mat")
    cols, X = learned.features(s, min(int(t[0]) for t, _, _ in s.values() if len(t)))
    ref = _uavfd()["NO_FAULT2"][0]
    assert set(cols) <= set(ref) and X.shape[1] == len(cols)  # same airframe: every feature lines up with history
    assert any("~" in c and c.endswith("Hz") for c in cols)  # spectrum bands of the fast IMU channels
    assert learned.from_bytes(learned.to_bytes((cols, X)))[1].shape == X.shape


def test_learned_normal_needs_three_earlier_runs():
    runs = list(_uavfd().values())
    assert learned.assess(runs[:2], runs[2]) == {"findings": [], "learned": {"history": 2, "needs": 3}}


def test_health_after_ingest_and_via_api(client, as_user, org, stores):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    run = client.post(f"/programs/{pid}/runs", headers=lead,
                      files={"file": ("sample.ulg", (REAL / "sample.ulg").read_bytes())}).json()
    worker.ingest(stores.queued[-1])
    h = client.get(f"/runs/{run['id']}/health", headers=lead).json()
    assert h["total"] >= 1 and "no barometer found" in h["findings"][0]["text"]
    assert h["channels"] > 200 and h["baseline_runs"] == []
    r = client.get(f"/runs/{run['id']}", headers=lead).json()  # finding times = the run's own clock
    ev = next(e for e in r["events"] if "no barometer found" in e["text"])
    assert h["findings"][0]["t"] == pytest.approx(ev["t"], abs=1e-6)
    assert client.get(f"/runs/{run['id']}/health").status_code == 401
    assert h["learned"] == {"history": 0, "needs": 3, "flagged": False,  # first run of this program: nothing learned
                            "feedback": {"confirmed": 0, "dismissed": 0}}
    ok = client.post(f"/runs/{run['id']}/health/normal", headers=lead).json()
    assert ok["learned"]["accepted_by"]
    analyst = as_user(org, "ana", "analyst")
    client.post(f"/programs/{pid}/members", json={"email": f"ana@{org}.in", "role": "analyst"}, headers=lead)
    assert client.post(f"/runs/{run['id']}/health/normal", headers=analyst).status_code == 403


def test_impact_after_failsafe_is_one_incident():
    """PX4 hexa: 28 channels misbehave within 2 s at t~459 s, 18.6 s after the logged failsafe -> one incident."""
    f = _scan("px4_v6x_hexa_flight.ulg", "ulog")["findings"]
    inc = [x for x in f if x["kind"] == "incident" and 458.5 < x["t"] < 460]
    assert inc and inc[0]["severity"] == "critical"
    assert "after logged \"[failsafe] Failsafe activated\"" in inc[0]["text"]
    assert len(inc[0]["channels"]) >= 20


def test_live_scoring_flags_the_fault_seconds_as_they_arrive():
    """Live mode: the normal is prepared once, then each new minute is scored. The 5 % chipped-blade flight (motor 6)
    jumps at t~3-10 s; held-out healthy flights stay silent second by second."""
    runs = _uavfd()
    healthy = {n: r for n, r in runs.items() if n.startswith("NO_FAULT")}
    m6 = runs["FAULT_M6_5"]
    prep = learned.prepare(list(healthy.values()))
    cols, X = m6
    secs = learned.live_seconds(prep, (cols, X[:30]))  # only the first 30 s have arrived
    assert secs and 2 <= secs[0]["t"] <= 10 and len(secs[0]["channels"]) > prep["healthy_max"]
    quiet = learned.prepare([r for n, r in healthy.items() if n != "NO_FAULT5"])
    assert learned.live_seconds(quiet, healthy["NO_FAULT5"]) == []


def test_wear_trend_on_a_real_degrading_airframe():
    """Same hexarotor flown healthy, then with a 5 % and a 10 % chipped blade on motor 6: vibration drifts away from
    its learned healthy self run after run. An all-healthy sequence shows no trend."""
    from app import insights

    u = _uavfd()
    wear = insights.trend_of([u[n] for n in ("NO_FAULT2", "NO_FAULT3", "NO_FAULT4", "NO_FAULT5", "NO_FAULT6",
                                             "FAULT_M6_5", "FAULT_M6_10")])
    assert [t["channel"] for t in wear] == ["VIBE.VibeX"] and wear[0]["latest_x_normal"] > 1
    assert insights.trend_of([u[f"NO_FAULT{k}"] for k in range(1, 7)]) == []


def test_engineer_verdicts_teach_the_engine():
    """Real PX4 hexa flight: what an engineer judged 'normal' is known behaviour on the next run (downgraded, with
    who and why); what they confirmed as a fault makes the same break critical next time."""
    first = _scan("px4_v6x_hexa_flight.ulg", "ulog")["findings"]
    f = next(x for x in first if x["severity"] != "info" and x["kind"] != "event")
    v = {"verdict": "normal", "by": "lead@lab", "note": "props swapped, expected", "at": "2026-12-05T10:00:00",
         "kind": f["kind"], "channels": health._chans(f), "size": learned._size(f), "text": f["text"],
         "run": "flight 1", "run_id": "r1"}
    again = _scan("px4_v6x_hexa_flight.ulg", "ulog")["findings"]  # the same thing shows up on the next run
    assert health.apply_verdicts(again, [v]) >= 1
    same = next(x for x in again if x.get("known"))
    assert same["severity"] == "info"
    assert "known normal (judged by lead@lab on run flight 1: props swapped" in same["text"]
    again = _scan("px4_v6x_hexa_flight.ulg", "ulog")["findings"]
    health.apply_verdicts(again, [{**v, "verdict": "fault", "note": "ESC 3 desync"}])
    hit = next(x for x in again if x.get("known"))
    assert hit["severity"] == "critical"
    assert "matches a confirmed fault" in hit["text"] and "ESC 3 desync" in hit["text"]
    assert health.feedback([v, {**v, "verdict": "fault"}]) == {"confirmed": 1, "dismissed": 1}


def test_verdict_via_api_records_and_reviews(client, as_user, org, stores):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    run = client.post(f"/programs/{pid}/runs", headers=lead,
                      files={"file": ("sample.ulg", (REAL / "sample.ulg").read_bytes())}).json()
    worker.ingest(stores.queued[-1])
    h = client.get(f"/runs/{run['id']}/health", headers=lead).json()
    f = h["findings"][0]
    assert f["fid"] and h["learned"]["feedback"] == {"confirmed": 0, "dismissed": 0}
    url = f"/runs/{run['id']}/health/verdict"
    r = client.post(url, headers=lead, json={"fid": f["fid"], "verdict": "fault", "note": "baro not fitted"}).json()
    assert r["finding"]["verdict"]["verdict"] == "fault" and r["finding"]["verdict"]["finding_id"]
    reg = client.get(f"/programs/{pid}/findings", headers=lead).json()
    assert any(x["title"].startswith("AI finding confirmed:") for x in reg)  # in the engineering record
    assert client.get("/analyst/problems", headers=lead).json()["needs_attention"][0]["reviewed"]
    assert client.post(url, headers=lead, json={"fid": "nope000000", "verdict": "normal"}).status_code == 404
    assert client.post(url, headers=lead, json={"fid": f["fid"], "verdict": "maybe"}).status_code == 422
    assert client.post(url, json={"fid": f["fid"], "verdict": "normal"}).status_code == 401


def test_fast_quantiles_match_numpy_on_real_features():
    """learned.nanq replaces numpy's slow NaN path; on real feature matrices (with their real NaN gaps) it must give
    the very same numbers, so the engine's findings cannot change."""
    runs = [learned.features(s, min(int(t[0]) for t, _, _ in s.values() if len(t)))[1]
            for s in (_series("uavfd_fault_m4_10.mat", "mat"), _series("sample.ulg", "ulog"))]
    for X in runs + [np.vstack([runs[0][:50], np.full((3, runs[0].shape[1]), np.nan)])]:
        assert np.isnan(X).any()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # numpy warns on all-NaN columns; quartiles() returns NaN there silently
            ref = np.nanpercentile(X, 25, 0), np.nanmedian(X, 0), np.nanpercentile(X, 75, 0)
        for got, want in zip(learned.quartiles(X), ref, strict=True):
            np.testing.assert_array_equal(got, want)
