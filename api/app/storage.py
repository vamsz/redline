"""MinIO (raw files, immutable) + ClickHouse (samples, long format)."""

import logging
import os
import uuid
from functools import cache

import clickhouse_connect
import numpy as np
from minio import Minio
from minio.error import S3Error
from minio.sseconfig import Rule, SSEConfig

log = logging.getLogger("redline.storage")

MINIO_URL = os.environ.get("MINIO_URL", "http://localhost:9000")
RAW_BUCKET = "raw"
CLICKHOUSE_URL = os.environ.get("CLICKHOUSE_URL", "http://localhost:8123")


@cache
def minio() -> Minio:
    host = MINIO_URL.split("://", 1)[1]
    m = Minio(host, os.environ.get("MINIO_ROOT_USER", ""), os.environ.get("MINIO_ROOT_PASSWORD", ""),
              secure=MINIO_URL.startswith("https"))
    if not m.bucket_exists(RAW_BUCKET):
        m.make_bucket(RAW_BUCKET, object_lock=True)  # object lock ⇒ versioned; raw uploads can't be overwritten
    encrypt_bucket(m, RAW_BUCKET)
    return m


def encrypt_bucket(m: Minio, bucket: str) -> bool:
    """Default server-side encryption (SSE-S3 with the MinIO KMS key) for every new object in the bucket.
    Needs MINIO_KMS_SECRET_KEY (or KES) on the MinIO server; without it objects stay plaintext and we say so."""
    try:
        if m.get_bucket_encryption(bucket) is None:
            m.set_bucket_encryption(bucket, SSEConfig(Rule.new_sse_s3_rule()))
        return True
    except S3Error as e:
        log.warning("bucket %r is NOT encrypted at rest (%s): set MINIO_KMS_SECRET_KEY on MinIO", bucket, e.code)
        return False


@cache
def ch():
    host, port = CLICKHOUSE_URL.split("://", 1)[1].split(":")
    c = clickhouse_connect.get_client(host=host, port=int(port), username=os.environ.get("CLICKHOUSE_USER", "redline"),
                                      password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
                                      autogenerate_session_id=False)  # shared by worker/live threads: no session lock
    c.command(f"""CREATE TABLE IF NOT EXISTS samples (
                   run_id UUID, channel_id UUID, t DateTime64(9) CODEC({T_CODEC}), v Float64 CODEC({V_CODEC})
                 ) ENGINE = MergeTree ORDER BY (run_id, channel_id, t)""")
    _ensure_codecs(c)
    _ensure_rollup(c)
    return c


# Min/max rollup: a zoomed-out plot reads pre-aggregated buckets instead of scanning every sample. Filled by the writer
# itself (_flush_many: numpy over the batch it already holds), not materialized views: the views halved insert speed
# (5 M real samples: 4.9 -> 10.2 M rows/s without). Partial rows of one bucket merge exactly (min/max), so the envelope
# is the same as from raw samples.
# Measured on a real 47 M-sample PX4 run: full-run plots of the 4 densest channels read 7.5 M rows without it.
ROLLUP_NS = (1_000_000_000, 100_000_000_000)  # 1 s, 100 s: at most one row per channel-second (a finer level
# would store about one row per sample for the many channels logged at <= 100 Hz)


ROLLUP = "samples_rollup"


def _ensure_rollup(c):
    # Plain min/max columns (SimpleAggregateFunction) with time-series codecs, not aggregate states: same envelope,
    # and k/t (increasing per channel) delta-encode. Measured on 5 M real rollup rows: 12.0 -> 5.5 bytes per row.
    c.command(f"""CREATE TABLE IF NOT EXISTS {ROLLUP} (
                   run_id UUID, channel_id UUID, level UInt8, k Int64 CODEC(Delta(8), ZSTD(3)),
                   t SimpleAggregateFunction(min, Int64) CODEC(Delta(8), ZSTD(3)),
                   lo SimpleAggregateFunction(min, Float64) CODEC(ZSTD(3)),
                   hi SimpleAggregateFunction(max, Float64) CODEC(ZSTD(3))
                 ) ENGINE = AggregatingMergeTree ORDER BY (run_id, channel_id, level, k)""")
    for i in range(len(ROLLUP_NS)):  # installs from before 2026-12-10 filled it with views
        c.command(f"DROP VIEW IF EXISTS {ROLLUP}_{i}")


def _rollup_select(level: int, ns: int, where: str) -> str:
    return (f"SELECT run_id, channel_id, toUInt8({level}) AS level, intDiv(ts, {ns}) AS k, "
            "min(ts) AS t, min(v) AS lo, max(v) AS hi "
            f"FROM (SELECT run_id, channel_id, toUnixTimestamp64Nano(t) AS ts, v FROM samples {where}) "
            "GROUP BY run_id, channel_id, k")


def migrate_rollup_v1() -> None:
    """Installs from before 2026-12: copy the old aggregate-state rollup (samples_minmax) into ROLLUP, then drop it.
    Worker only (one process). Until a run is copied its plots read raw samples, as for any run without a rollup."""
    c = ch()
    if not c.query("EXISTS TABLE samples_minmax").result_rows[0][0]:
        return
    c.command(f"INSERT INTO {ROLLUP} SELECT run_id, channel_id, level, k, finalizeAggregation(t), "
              "finalizeAggregation(lo), finalizeAggregation(hi) FROM samples_minmax",
              settings={"max_threads": 2})  # re-copying after a crash only repeats rows: min/max merge them away
    for i in range(len(ROLLUP_NS)):
        c.command(f"DROP VIEW IF EXISTS samples_minmax_{i}")
    c.command("DROP TABLE IF EXISTS samples_minmax")


def unrolled_runs() -> list[uuid.UUID]:
    """Runs with samples but no rollup (stored before it existed, or restored from a backup)."""
    return [r[0] for r in ch().query("SELECT DISTINCT run_id FROM samples WHERE run_id NOT IN "
                                     f"(SELECT DISTINCT run_id FROM {ROLLUP})").result_rows]


def build_rollup(run_id: uuid.UUID):
    """Fill one run's rollup from its samples. Safe to repeat: min/max states merge to the same result."""
    for i, ns in enumerate(ROLLUP_NS):
        ch().command(f"INSERT INTO {ROLLUP} {_rollup_select(i, ns, 'WHERE run_id = {r:UUID}')}",
                     parameters={"r": run_id},  # background: leave cores and memory to users
                     settings={"max_threads": 2, "max_bytes_before_external_group_by": 1_000_000_000})


# Time-series codecs. Real sensor clocks jitter, which defeats DoubleDelta; plain Delta + ZSTD(3) stores the jitter
# compactly. Measured on 28.8 M real samples (avionics bench, multirotor, sea trials), bits per sample:
# t 20.6 (DoubleDelta,ZSTD1) -> 13.8, v 12.6 (Gorilla,ZSTD1) -> 12.0; table -22 %, same insert time (ZSTD(6): -3 % more,
# merges 2x slower). Existing parts keep their old codec until merged or OPTIMIZEd.
T_CODEC, V_CODEC = "Delta(8), ZSTD(3)", "ZSTD(3)"


def _ensure_codecs(c):
    """Tables created with older codecs: switch the columns (metadata only; new parts use the codecs)."""
    have = dict(c.query("SELECT name, compression_codec FROM system.columns WHERE database = currentDatabase() "
                        "AND table = 'samples' AND name IN ('t', 'v')").result_rows)
    for col, typ, codec in (("t", "DateTime64(9)", T_CODEC), ("v", "Float64", V_CODEC)):
        if have.get(col) != f"CODEC({codec})":
            c.command(f"ALTER TABLE samples MODIFY COLUMN {col} {typ} CODEC({codec})")


def put_raw(key: str, fileobj, size: int, sha256: str):
    minio().put_object(RAW_BUCKET, key, fileobj, size, metadata={"sha256": sha256}, part_size=64 * 1024 * 1024)


def get_raw(key: str, path: str):
    minio().fget_object(RAW_BUCKET, key, path)


def purge_runs(run_ids: list[uuid.UUID], raw_keys: list[str], raw_prefixes: list[str], derived_keys: list[str]) -> int:
    """Admin delete: the runs' samples + rollups (ClickHouse mutation, async: space returns as parts are rewritten),
    every version of their raw objects (the raw bucket is versioned by object lock) and derived files.
    Returns how many raw object versions were removed."""
    for i in range(0, len(run_ids), 500):
        for table in ("samples", ROLLUP):
            ch().command(f"ALTER TABLE {table} DELETE WHERE run_id IN {{ids:Array(UUID)}}",
                         parameters={"ids": [str(r) for r in run_ids[i:i + 500]]})
    m, n = minio(), 0
    for key, recursive in [(k, False) for k in raw_keys] + [(p, True) for p in raw_prefixes]:
        for o in m.list_objects(RAW_BUCKET, prefix=key, recursive=recursive, include_version=True):
            if recursive or o.object_name == key:
                m.remove_object(RAW_BUCKET, o.object_name, version_id=o.version_id)
                n += 1
    for k in derived_keys:
        m.remove_object(DERIVED_BUCKET, k)  # absent key: S3 delete is a no-op
    return n


def delete_run_samples(run_id: uuid.UUID):
    """Re-ingest starts clean. A first ingest has nothing to delete, and a lightweight DELETE costs 1-6 s on a large
    table even when nothing matches, so check first (primary-key lookup, milliseconds)."""
    for table in ("samples", ROLLUP):
        if ch().query(f"SELECT 1 FROM {table} WHERE run_id = {{r:UUID}} LIMIT 1", parameters={"r": run_id}).result_rows:
            ch().command(f"DELETE FROM {table} WHERE run_id = {{r:UUID}}", parameters={"r": run_id})


def insert_samples(run_id: uuid.UUID, channel_id: uuid.UUID, t_ns: np.ndarray, v: np.ndarray):
    insert_many(run_id, [(channel_id, t_ns, v)])


def _ch_uuid(u: uuid.UUID) -> bytes:
    """ClickHouse RowBinary UUID = two little-endian UInt64 (high half first)."""
    b = u.bytes
    return b[7::-1] + b[15:7:-1]


FLUSH_BATCH_SAMPLES = 500_000


def _flush_many(run_id: uuid.UUID, items: list[tuple[uuid.UUID, np.ndarray, np.ndarray]], n: int):
    """ClickHouse Native (columnar) blocks: t and v go over as the parsed arrays, concatenated, with no per-row packing
    or INSERT ... SELECT conversion. Measured on 10 M real ULog samples, 4 threads, build included: RowBinary 8.4 ->
    Native 12.5 M rows/s. Rollup first: if the samples insert then fails, the ingest fails and a reparse clears both."""
    items = [x for x in items if len(x[1])]
    if not items:
        return
    lens = np.array([len(x[1]) for x in items])
    chans = b"".join(_ch_uuid(x[0]) for x in items)
    c = np.repeat(np.arange(len(items), dtype=np.uint32), lens)  # row -> index into chans
    t = np.concatenate([x[1] for x in items]).astype("<i8", copy=False)
    v = np.concatenate([x[2] for x in items]).astype("<f8", copy=False)
    r = _ch_uuid(run_id)
    rc, level, k, rt, lo, hi = _rollup(c, t, v, np.r_[0, np.cumsum(lens)[:-1]])
    _native(ROLLUP, len(k), [("run_id", LC_UUID, _lc(r, np.zeros(len(k), np.uint8))),
                             ("channel_id", LC_UUID, _lc(chans, rc)), ("level", "UInt8", level), ("k", "Int64", k),
                             ("t", "SimpleAggregateFunction(min, Int64)", rt),
                             ("lo", "SimpleAggregateFunction(min, Float64)", lo),
                             ("hi", "SimpleAggregateFunction(max, Float64)", hi)],
            {"optimize_on_insert": 0})  # rows are pre-merged per batch; plot queries GROUP BY anyway
    _native("samples", len(t), [("run_id", LC_UUID, _lc(r, np.zeros(len(t), np.uint8))),
                                ("channel_id", LC_UUID, _lc(chans, c)), ("t", "DateTime64(9)", t), ("v", "Float64", v)])


# The UUID columns go over as LowCardinality (dictionary + 1-2 byte index per row; ClickHouse converts on insert):
# a sample row is 48 -> ~19 bytes on the wire, and ClickHouse parses that much less.
LC_UUID = "LowCardinality(UUID)"


def _lc(keys: bytes, idx: np.ndarray) -> bytes:
    """Native LowCardinality column: version 1, flags (index width | new dictionary | additional keys), dictionary
    of 16-byte UUIDs, then one index per row (the layout clickhouse-connect writes)."""
    n = len(keys) // 16
    w = 0 if n <= 1 << 8 else 1 if n <= 1 << 16 else 2
    return (np.array([1, (1 << 9) | (1 << 10) | w, n], "<u8").tobytes() + keys
            + np.array([len(idx)], "<u8").tobytes() + idx.astype(("<u1", "<u2", "<u4")[w], copy=False).tobytes())


def _native(table: str, rows: int, cols: list[tuple[str, str, bytes | np.ndarray]], settings: dict | None = None):
    """One Native block: column count, row count, then per column its name, type and raw little-endian values
    (UUID = two little-endian UInt64, DateTime64(9) = Int64 ns)."""
    def s(x: str) -> bytes:
        return _varint(len(x)) + x.encode()

    parts = [_varint(len(cols)), _varint(rows)]
    for name, typ, data in cols:
        parts += [s(name), s(typ), data if isinstance(data, bytes) else data.tobytes()]
    ch().raw_insert(table, None, b"".join(parts), settings=settings, fmt="Native")


def _varint(x: int) -> bytes:
    out = bytearray()
    while True:
        out.append((x & 0x7F) | (0x80 if x > 0x7F else 0))
        x >>= 7
        if not x:
            return bytes(out)


def _rollup(c: np.ndarray, t: np.ndarray, v: np.ndarray, seg: np.ndarray) -> list[np.ndarray]:
    """One min/max row per run of consecutive samples in the same channel and bucket (= what the old views wrote:
    unsorted times only give more partial rows, which merge). Coarser levels come from the 1 s rows (5x fewer).
    Returns channel, level, k, t, lo, hi columns."""
    new = np.zeros(len(t), bool)
    new[seg] = True  # a channel starts
    k, x, out = _intdiv(t, ROLLUP_NS[0]), (t, v, v), []
    for level, ns in enumerate(ROLLUP_NS):
        if level:
            k = _intdiv(k, ns // ROLLUP_NS[level - 1])
        cut = new.copy()
        cut[1:] |= k[1:] != k[:-1]
        at = np.flatnonzero(cut)
        x = (np.minimum.reduceat(x[0], at), np.fmin.reduceat(x[1], at), np.fmax.reduceat(x[2], at))
        c, k, new = c[at], k[at], new[at]
        out.append((c, np.full(len(at), level, np.uint8), k, *x))
    return [np.concatenate(col) for col in zip(*out, strict=True)]


def _intdiv(a: np.ndarray, d: int) -> np.ndarray:
    """ClickHouse intDiv: truncates toward zero (numpy // floors)."""
    return a // d if not len(a) or a.min() >= 0 else np.abs(a) // d * np.sign(a)


def insert_many(run_id: uuid.UUID, items: list[tuple[uuid.UUID, np.ndarray, np.ndarray]]):
    """Many channels in bounded RowBinary batches (real PX4 logs have 2,000+ channels; 1 GB logs stream)."""
    chunk: list[tuple[uuid.UUID, np.ndarray, np.ndarray]] = []
    chunk_n = 0
    for cid, t, v in items:
        pos = 0
        while pos < len(t):
            take = min(len(t) - pos, FLUSH_BATCH_SAMPLES - chunk_n)
            chunk.append((cid, t[pos:pos + take], v[pos:pos + take]))
            chunk_n += take
            pos += take
            if chunk_n >= FLUSH_BATCH_SAMPLES:
                _flush_many(run_id, chunk, chunk_n)
                chunk, chunk_n = [], 0
    if chunk_n:
        _flush_many(run_id, chunk, chunk_n)


def fetch_channel(run_id: uuid.UUID, channel_id: uuid.UUID) -> tuple[np.ndarray, np.ndarray]:
    """Every sample of one channel, as numpy (packed RowBinary → zero-copy frombuffer)."""
    raw = ch().raw_query(
        "SELECT toUnixTimestamp64Nano(t), v FROM samples WHERE run_id = {r:UUID} AND channel_id = {c:UUID} "
        "ORDER BY t FORMAT RowBinary", parameters={"r": run_id, "c": channel_id})
    rec = np.frombuffer(raw, dtype=[("t", "<i8"), ("v", "<f8")])
    return rec["t"].copy(), rec["v"].copy()


def fetch_window(run_id: uuid.UUID, t0_ns: int, t1_ns: int) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Every channel's samples in [t0, t1) in one query (live scoring of the latest minute)."""
    raw = ch().raw_query(
        "SELECT channel_id, toUnixTimestamp64Nano(t), v FROM samples WHERE run_id = {r:UUID} "
        "AND t >= fromUnixTimestamp64Nano({a:Int64}) AND t < fromUnixTimestamp64Nano({b:Int64}) "
        "ORDER BY channel_id, t FORMAT RowBinary", parameters={"r": run_id, "a": t0_ns, "b": t1_ns})
    return _by_channel(raw)


def fetch_channels(run_id: uuid.UUID, channel_ids: list[uuid.UUID]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Every sample of several channels in one query (a run's health scan reads hundreds: one round trip each
    cost more than the analysis). Keyed by str(channel_id)."""
    if not channel_ids:
        return {}
    ids = list(channel_ids)
    # a 2-byte channel index per row, not the 16-byte UUID: 32 -> 18 bytes per sample to send, copy and split
    # (a health scan reads up to 60 M samples)
    raw = ch().raw_query(
        "SELECT transform(channel_id, {c:Array(UUID)}, {k:Array(UInt16)}, toUInt16(0)), toUnixTimestamp64Nano(t), v "
        "FROM samples WHERE run_id = {r:UUID} AND channel_id IN {c:Array(UUID)} ORDER BY channel_id, t "
        "FORMAT RowBinary",  # transform: hash lookup (indexOf scanned the list for every row)
        parameters={"r": run_id, "c": ids, "k": list(range(1, len(ids) + 1))})
    rec = np.frombuffer(raw, dtype=[("c", "<u2"), ("t", "<i8"), ("v", "<f8")])
    out = {}
    if len(rec):
        cut = np.flatnonzero(np.diff(rec["c"])) + 1
        for part in np.split(rec, cut):
            out[str(ids[int(part["c"][0]) - 1])] = (part["t"].copy(), part["v"].copy())
    return out


def _by_channel(raw: bytes) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    rec = np.frombuffer(raw, dtype=[("c", "V16"), ("t", "<i8"), ("v", "<f8")])
    out = {}
    if len(rec):
        cut = np.flatnonzero(rec["c"][1:] != rec["c"][:-1]) + 1
        for part in np.split(rec, cut):
            b = part["c"][0].tobytes()  # RowBinary UUID: two little-endian halves (see _ch_uuid; its own inverse)
            out[str(uuid.UUID(bytes=b[7::-1] + b[15:7:-1]))] = (part["t"].copy(), part["v"].copy())
    return out


def delete_channel_samples(run_id: uuid.UUID, channel_ids: list[uuid.UUID]):
    if channel_ids:
        for table in ("samples", ROLLUP):
            ch().command(f"DELETE FROM {table} WHERE run_id = {{r:UUID}} AND channel_id IN {{c:Array(UUID)}}",
                         parameters={"r": run_id, "c": channel_ids})


def downsample(run_id: uuid.UUID, channel_ids: list[uuid.UUID], t0_ns: int, t1_ns: int, max_points: int) -> dict:
    """Min/max per time bucket → at most ~max_points buckets per channel, any zoom level.

    Zoomed out, buckets come from the coarsest rollup level finer than the bucket (bucket edges shift by less than
    one bucket; min/max are exact). Channels without rollup rows, and zoomed-in views, read raw samples."""
    bucket = max(1, (t1_ns - t0_ns) // max_points)
    out: dict[str, dict] = {str(c): {"t_ns": [], "min": [], "max": []} for c in channel_ids}
    level = max((i for i, ns in enumerate(ROLLUP_NS) if ns <= bucket), default=None)
    raw_ids = list(channel_ids)
    if level is not None:
        ns = ROLLUP_NS[level]
        _fill(out, channel_ids, ch().query(
            """SELECT indexOf({c:Array(UUID)}, channel_id) AS ci,
                      intDiv(greatest(k * {ns:Int64}, {t0:Int64}) - {t0:Int64}, {b:Int64}) AS kk,
                      min(t), min(lo), max(hi)
               FROM samples_rollup
               WHERE run_id = {r:UUID} AND channel_id IN {c:Array(UUID)} AND level = {lv:UInt8}
                 AND k >= intDiv({t0:Int64}, {ns:Int64}) AND k <= intDiv({t1:Int64}, {ns:Int64})
               GROUP BY ci, kk ORDER BY ci, kk""",
            parameters={"r": run_id, "c": channel_ids, "t0": t0_ns, "t1": t1_ns, "b": bucket, "ns": ns,
                        "lv": level}))
        raw_ids = [c for c in channel_ids if not out[str(c)]["t_ns"]]
    if raw_ids:
        _fill(out, raw_ids, _downsample_raw(run_id, raw_ids, t0_ns, t1_ns, bucket))
    return out


def _fill(out: dict, channel_ids: list[uuid.UUID], result):
    """Columns (1-based channel index, bucket, t, min, max), sorted by channel: split per channel without
    building a Python object per row (a plot is ~8,000 rows; per-row UUIDs cost more than the query)."""
    cols = result.result_columns
    if not cols or not len(cols[0]):
        return
    ci = np.asarray(cols[0])
    cuts = np.searchsorted(ci, np.arange(1, len(channel_ids) + 2))
    t, lo, hi = np.asarray(cols[2]), np.asarray(cols[3]), np.asarray(cols[4])
    for j, cid in enumerate(channel_ids):
        a, b = cuts[j], cuts[j + 1]
        if b > a:
            out[str(cid)] = {"t_ns": t[a:b].tolist(), "min": lo[a:b].tolist(), "max": hi[a:b].tolist()}


def _downsample_raw(run_id: uuid.UUID, channel_ids: list[uuid.UUID], t0_ns: int, t1_ns: int, bucket: int):
    return ch().query(
        """SELECT indexOf({c:Array(UUID)}, channel_id) AS ci,
                  intDiv(toUnixTimestamp64Nano(t) - {t0:Int64}, {b:Int64}) AS k,
                  min(toUnixTimestamp64Nano(t)), min(v), max(v)
           FROM samples
           WHERE run_id = {r:UUID} AND channel_id IN {c:Array(UUID)}
             AND t >= fromUnixTimestamp64Nano({t0:Int64}) AND t <= fromUnixTimestamp64Nano({t1:Int64})
           GROUP BY ci, k ORDER BY ci, k""",
        parameters={"r": run_id, "c": channel_ids, "t0": t0_ns, "t1": t1_ns, "b": bucket})


def window_stats(run_id: uuid.UUID, t_end_ns: int, base_s: float, recent_s: float) -> dict:
    """Per channel: baseline [end-base-recent, end-recent) count + quartiles, recent [end-recent, end] count + median.
    One aggregation over every channel of the run (see watch.py; numpy reference: watch.window_stats_np)."""
    r0, b0 = t_end_ns - int(recent_s * 1e9), t_end_ns - int((base_s + recent_s) * 1e9)
    rows = ch().query(
        """SELECT channel_id,
                  countIf(t < fromUnixTimestamp64Nano({r0:Int64})),
                  quantilesExactIf(0.25, 0.5, 0.75)(v, t < fromUnixTimestamp64Nano({r0:Int64})),
                  countIf(t >= fromUnixTimestamp64Nano({r0:Int64})),
                  quantileExactIf(0.5)(v, t >= fromUnixTimestamp64Nano({r0:Int64}))
           FROM samples
           WHERE run_id = {r:UUID} AND t >= fromUnixTimestamp64Nano({b0:Int64})
             AND t <= fromUnixTimestamp64Nano({t1:Int64})
           GROUP BY channel_id""",
        parameters={"r": run_id, "r0": r0, "b0": b0, "t1": t_end_ns}).result_rows
    return {str(cid): (nb, *(q if nb else (float("nan"),) * 3), nr, r50 if nr else float("nan"))
            for cid, nb, q, nr, r50 in rows}


def values_at(run_id: uuid.UUID, channel_ids: list[uuid.UUID], t_ns: int, lookback_ns: int) -> dict:
    """Latest sample of each channel at or before t (within lookback): the value table / playback readout."""
    rows = ch().query(
        """SELECT channel_id, argMax(v, t), toUnixTimestamp64Nano(max(t))
           FROM samples
           WHERE run_id = {r:UUID} AND channel_id IN {c:Array(UUID)}
             AND t <= fromUnixTimestamp64Nano({t:Int64}) AND t >= fromUnixTimestamp64Nano({t0:Int64})
           GROUP BY channel_id""",
        parameters={"r": run_id, "c": channel_ids, "t": t_ns, "t0": t_ns - lookback_ns}).result_rows
    return {str(cid): (v, int(ts)) for cid, v, ts in rows}


STAGING_BUCKET = "staging"  # resumable-upload chunks (mutable, deleted after assembly); raw stays immutable


DERIVED_BUCKET = "derived"  # recomputable from raw (learned-normal features per run); never the source of truth


@cache
def _bucket(name: str):
    m = minio()
    if not m.bucket_exists(name):
        m.make_bucket(name)
    encrypt_bucket(m, name)
    return m


def _staging():
    return _bucket(STAGING_BUCKET)


def put_chunk(key: str, data: bytes, bucket: str = STAGING_BUCKET):
    import io

    _bucket(bucket).put_object(bucket, key, io.BytesIO(data), len(data))


def put_derived(key: str, data: bytes):
    put_chunk(key, data, DERIVED_BUCKET)


def get_derived(key: str) -> bytes | None:
    try:
        return get_chunk(key, DERIVED_BUCKET)
    except S3Error as e:
        if e.code == "NoSuchKey":
            return None
        raise


def get_chunk(key: str, bucket: str = STAGING_BUCKET) -> bytes:
    r = _bucket(bucket).get_object(bucket, key)
    try:
        return r.read()
    finally:
        r.close()
        r.release_conn()


def delete_chunks(prefix: str):
    m = _staging()
    for o in m.list_objects(STAGING_BUCKET, prefix=prefix, recursive=True):
        m.remove_object(STAGING_BUCKET, o.object_name)
