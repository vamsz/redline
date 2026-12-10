"""Min/max rollup against a real ClickHouse (skipped where none is reachable, e.g. CI): every bucket a zoomed-out
plot gets from the rollup equals a numpy min/max over the real samples it covers."""

import os
import pathlib
import urllib.request
import uuid

import numpy as np
import pytest

from app import parsers, storage

REAL = pathlib.Path(__file__).resolve().parents[2] / "testdata" / "real"
ENV = pathlib.Path(__file__).resolve().parents[2] / "deploy" / ".env"


def _clickhouse_up() -> bool:
    try:
        urllib.request.urlopen(storage.CLICKHOUSE_URL + "/ping", timeout=1)
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _clickhouse_up(), reason="no ClickHouse reachable")


@pytest.fixture(scope="module")
def run():
    if "CLICKHOUSE_PASSWORD" not in os.environ and ENV.exists():
        for line in ENV.read_text().splitlines():
            if line.startswith("CLICKHOUSE_PASSWORD="):
                os.environ["CLICKHOUSE_PASSWORD"] = line.split("=", 1)[1]
    storage.ch.cache_clear()
    chans = {c.name: c for c in parsers.parse(str(REAL / "px4_v6x_hexa_flight.ulg"), "ulog")}
    pick = [chans[n] for n in ("sensor_combined.accelerometer_m_s2[2]", "vehicle_attitude.roll_deg")]
    rid, ids = uuid.uuid4(), [uuid.uuid4() for _ in pick]
    storage.insert_many(rid, [(i, c.t_ns, c.v) for i, c in zip(ids, pick, strict=True)])
    yield rid, ids, pick
    storage.delete_run_samples(rid)


def _reference(t_ns, v, t0, t1, bucket, ns):
    """Same bucketing as the rollup query, from raw samples: rollup bucket start (clamped to t0) → plot bucket."""
    keep = (t_ns >= (t0 // ns) * ns) & (t_ns < (t1 // ns + 1) * ns)
    t, x = t_ns[keep], v[keep]
    kk = (np.maximum((t // ns) * ns, t0) - t0) // bucket
    out = {}
    for k in np.unique(kk):
        m = kk == k
        out[int(k)] = (int(t[m].min()), float(x[m].min()), float(x[m].max()))
    return out


def test_rollup_buckets_equal_raw_min_max(run):
    rid, ids, pick = run
    t0 = min(int(c.t_ns[0]) for c in pick)
    t1 = max(int(c.t_ns[-1]) for c in pick)
    third = (t1 - t0) // 3
    for a, b, n in ((t0, t1, 60), (t0 + third, t0 + 2 * third, 20)):  # full run, middle third: >= 1 s buckets
        bucket = max(1, (b - a) // n)
        assert bucket >= storage.ROLLUP_NS[0]  # served by the rollup, not raw samples
        ns = max(x for x in storage.ROLLUP_NS if x <= bucket)
        got = storage.downsample(rid, ids, a, b, n)
        for cid, c in zip(ids, pick, strict=True):
            ref = _reference(c.t_ns, c.v, a, b, bucket, ns)
            d = got[str(cid)]
            assert len(d["t_ns"]) == len(ref) <= n + 2
            assert list(zip(d["t_ns"], d["min"], d["max"], strict=True)) == list(ref.values())


def test_zoomed_in_reads_raw_samples(run):
    rid, ids, pick = run
    c = pick[0]
    a = int(c.t_ns[len(c.t_ns) // 2])
    b = a + 1_000_000_000  # 1 s window, 2000 points: 0.5 ms buckets, finer than any rollup level
    d = storage.downsample(rid, [ids[0]], a, b, 2000)[str(ids[0])]
    m = (c.t_ns >= a) & (c.t_ns <= b)
    assert min(d["min"]) == c.v[m].min() and max(d["max"]) == c.v[m].max()
    assert sorted(d["t_ns"]) == d["t_ns"] and d["t_ns"][0] == c.t_ns[m][0]


def test_rollup_rebuilt_for_runs_stored_without_it(run):
    rid, ids, _ = run
    storage.ch().command("DELETE FROM samples_rollup WHERE run_id = {r:UUID}", parameters={"r": rid})
    assert rid in storage.unrolled_runs()
    storage.build_rollup(rid)
    assert rid not in storage.unrolled_runs()


def test_old_aggregate_state_rollup_is_copied_then_dropped(run):
    """An install from before the compact rollup: its samples_minmax (aggregate states) moves over, same plots."""
    rid, ids, pick = run
    c = storage.ch()
    a, b = min(int(x.t_ns[0]) for x in pick), max(int(x.t_ns[-1]) for x in pick)
    before = storage.downsample(rid, ids, a, b, 60)
    c.command("""CREATE TABLE IF NOT EXISTS samples_minmax (run_id UUID, channel_id UUID, level UInt8, k Int64,
                 t AggregateFunction(min, Int64), lo AggregateFunction(min, Float64), hi AggregateFunction(max, Float64)
                 ) ENGINE = AggregatingMergeTree ORDER BY (run_id, channel_id, level, k)""")
    for i, ns in enumerate(storage.ROLLUP_NS):  # the old schema, filled the way the old code filled it
        c.command(f"INSERT INTO samples_minmax SELECT run_id, channel_id, toUInt8({i}), intDiv(ts, {ns}) AS k, "
                  "minState(ts), minState(v), maxState(v) FROM (SELECT run_id, channel_id, "
                  "toUnixTimestamp64Nano(t) AS ts, v FROM samples WHERE run_id = {r:UUID}) "
                  "GROUP BY run_id, channel_id, k",
                  parameters={"r": rid})
    c.command(f"DELETE FROM {storage.ROLLUP} WHERE run_id = {{r:UUID}}", parameters={"r": rid})
    assert rid in storage.unrolled_runs()
    storage.migrate_rollup_v1()
    assert not c.query("EXISTS TABLE samples_minmax").result_rows[0][0]
    assert rid not in storage.unrolled_runs()
    assert storage.downsample(rid, ids, a, b, 60) == before


def test_writer_rollup_equals_clickhouse_group_by(run, monkeypatch):
    """The rollup the writer computes (numpy, per batch) = ClickHouse's own GROUP BY over the stored samples. Small
    batches split buckets across inserts: the partial rows must merge to the same min/max."""
    _, _, pick = run
    rid, ids = uuid.uuid4(), [uuid.uuid4() for _ in pick]
    monkeypatch.setattr(storage, "FLUSH_BATCH_SAMPLES", 7_777)
    storage.insert_many(rid, [(i, c.t_ns, c.v) for i, c in zip(ids, pick, strict=True)])
    q = (f"SELECT channel_id, level, k, min(t), min(lo), max(hi) FROM {storage.ROLLUP} WHERE run_id = {{r:UUID}} "
         "GROUP BY channel_id, level, k ORDER BY channel_id, level, k")
    try:
        mine = storage.ch().query(q, parameters={"r": rid}).result_rows
        storage.ch().command(f"DELETE FROM {storage.ROLLUP} WHERE run_id = {{r:UUID}}", parameters={"r": rid})
        storage.build_rollup(rid)
        assert mine == storage.ch().query(q, parameters={"r": rid}).result_rows
        assert len(mine) > 100
        assert not storage.ch().query("SELECT count() FROM system.tables WHERE database = currentDatabase() "
                                      "AND engine = 'MaterializedView'").result_rows[0][0]
    finally:
        storage.delete_run_samples(rid)


def test_samples_round_trip_bit_exact(run):
    """The RowBinary insert writes ids, ns timestamps and float64 values exactly as parsed."""
    rid, ids, pick = run
    for cid, c in zip(ids, pick, strict=True):
        t, v = storage.fetch_channel(rid, cid)
        np.testing.assert_array_equal(t, c.t_ns)
        np.testing.assert_array_equal(v, c.v)


def test_fetch_channels_returns_every_stored_sample(run):
    """The health scan's bulk read (2-byte channel index per row) gives back exactly what was stored, per channel."""
    rid, ids, pick = run
    got = storage.fetch_channels(rid, list(reversed(ids)))
    assert set(got) == {str(i) for i in ids}
    for cid, c in zip(ids, pick, strict=True):
        t, v = got[str(cid)]
        o = np.argsort(c.t_ns, kind="stable")
        assert np.array_equal(t, c.t_ns[o]) and np.array_equal(v, c.v[o], equal_nan=True)
