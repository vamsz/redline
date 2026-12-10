"""Ingest worker: raw file (MinIO) → parse → samples (ClickHouse) + channel catalog (Postgres).

Run: arq app.worker.WorkerSettings
Idempotent: every attempt first clears the run's previous samples/channels.
"""

import asyncio
import logging
import multiprocessing
import os
import tempfile
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool

import numpy as np
from arq import Retry, create_pool, cron
from arq.connections import RedisSettings
from sqlalchemy import delete, func, select

from . import parsers, pipeline, storage
from .db import SessionLocal
from .models import AuditLog, Channel, Icd, Run

log = logging.getLogger(__name__)

REDIS = RedisSettings(host=os.environ.get("REDIS_HOST", "localhost"))
APP_URL = os.environ.get("APP_URL", "http://localhost:3000")
FLUSH_BATCH_SAMPLES = 500_000  # bounded-memory ClickHouse flush threshold (~16 MB per batch)
INSERT_THREADS = 4  # parallel ClickHouse inserts while parsing continues; in flight <= 2x this many batches


ASSET_IDS = ("sys_uuid",)  # board-unique IDs logged by the autopilot (PX4: MCU UUID); model names are not unique


def remux_video(path: str, run: Run) -> dict:
    """TS (H.264) → MP4 by stream copy: no re-encode, every frame as recorded; stored beside the immutable raw TS.
    Video frame 0 sits `offset_s` on the run clock (run t = 0 is the first KLV sample)."""
    import hashlib
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        return {"video_error": "ffmpeg is not installed on this worker"}
    out = path + ".mp4"
    r = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", path, "-map", "0:v:0", "-c", "copy",
                        "-movflags", "+faststart", out], capture_output=True, timeout=1800)
    if r.returncode != 0 or not os.path.exists(out):
        return {"video_error": r.stderr.decode(errors="replace")[-500:] or "remux failed"}
    data_sha = hashlib.sha256(open(out, "rb").read()).hexdigest()
    size = os.path.getsize(out)
    key = f"{run.org_id}/{run.program_id}/{run.id}/derived/{data_sha[:16]}.mp4"
    with open(out, "rb") as f:
        try:
            storage.put_raw(key, f, size, data_sha)
        except Exception:  # noqa: BLE001  same bytes already stored by an earlier parse: objects are immutable
            pass
    off = ((run.meta or {}).get("klv") or {}).get("video_offset_s")
    return {"video": {"key": key, "size": size, "sha256": data_sha, "offset_s": -(off or 0.0),
                      "filename": run.filename.rsplit(".", 1)[0] + ".mp4", "source": "STANAG 4609 (H.264 copy)"}}


def detect_asset(db, run: Run) -> None:
    """Link the run to the asset whose serial is the hardware ID inside the file (unless a user already chose one)."""
    from sqlalchemy import func as f
    from sqlalchemy import select

    from .models import Asset

    if run.asset_id:
        return
    info = (run.meta or {}).get("info", {})
    for key in ASSET_IDS:
        val = str(info.get(key) or "").strip()
        if not val:
            continue
        a = db.scalar(select(Asset).where(Asset.org_id == run.org_id, f.lower(Asset.serial) == val.lower()))
        if a:
            run.asset_id = a.id
            run.meta = {**run.meta, "asset_detected": {"by": key, "value": val, "asset": a.name}}
            return


def ingest(run_id: uuid.UUID) -> None:
    started = time.perf_counter()
    with SessionLocal() as db:
        run = db.get(Run, run_id)
        run.status, run.error = "parsing", ""
        db.commit()
        inserts = ThreadPoolExecutor(INSERT_THREADS)
        try:
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "source" + os.path.splitext(run.filename)[1].lower())  # readers key off ext
                storage.get_raw(run.object_key, path)
                dbc = None
                if run.dbc_key:
                    dbc = os.path.join(d, "decode.dbc")
                    storage.get_raw(run.dbc_key, dbc)
                storage.delete_run_samples(run.id)
                db.execute(delete(Channel).where(Channel.run_id == run.id))
                t0, t1, total = None, None, 0
                channels: dict[str, dict] = {}
                batch, batch_rows = [], 0
                pending = []

                def flush(b):  # overlap: parse the next batch while ClickHouse writes this one
                    pending.append(inserts.submit(storage.insert_many, run.id, b))
                    while len(pending) > 2 * INSERT_THREADS:  # bounded memory
                        pending.pop(0).result()

                meta: dict = {}
                icds = None  # Chapter 10: the program's ICDs at parse time (re-parse after importing a new one)
                if run.format == "ch10":
                    icds = [row for i in db.scalars(select(Icd).where(Icd.program_id == run.program_id))
                            for row in i.rows]
                for c in parsers.parse_stream(path, run.format, dbc, (run.meta or {}).get("csv_mapping"), icds,
                                              chunk_rows=FLUSH_BATCH_SAMPLES, meta=meta):
                    ok = np.isfinite(c.v)
                    t_ns, v = c.t_ns[ok], c.v[ok]
                    name = c.name[:255]
                    if not len(v):
                        continue
                    info = channels.get(name)
                    if info is None:
                        info = {"id": uuid.uuid4(), "unit": c.unit[:32], "count": 0,
                                "v_min": float(v.min()), "v_max": float(v.max()), "v_sum": 0.0}
                        channels[name] = info
                    else:
                        info["v_min"] = min(info["v_min"], float(v.min()))
                        info["v_max"] = max(info["v_max"], float(v.max()))
                    info["count"] += len(v)
                    info["v_sum"] += float(np.sum(v, dtype=np.float64))
                    pos = 0
                    while pos < len(v):
                        take = min(len(v) - pos, FLUSH_BATCH_SAMPLES - batch_rows)
                        batch.append((info["id"], t_ns[pos:pos + take], v[pos:pos + take]))
                        batch_rows += take
                        pos += take
                        if batch_rows >= FLUSH_BATCH_SAMPLES:  # bounded memory, bounded insert payloads
                            flush(batch)
                            batch, batch_rows = [], 0
                    t0 = int(t_ns.min()) if t0 is None else min(t0, int(t_ns.min()))
                    t1 = int(t_ns.max()) if t1 is None else max(t1, int(t_ns.max()))
                    total += len(v)
                if batch:
                    flush(batch)
                with inserts:
                    for f in pending:
                        f.result()  # any failed insert fails the ingest
                for name, info in channels.items():
                    db.add(Channel(id=info["id"], run_id=run.id, name=name, unit=info["unit"],
                                   sample_count=info["count"], v_min=info["v_min"], v_max=info["v_max"],
                                   v_mean=info["v_sum"] / info["count"]))
                seen = set(channels)
                mapping = (run.meta or {}).get("csv_mapping")
                run.meta = {**(run.meta or {}), **(meta or parsers.metadata(path, run.format, mapping))}  # provenance
                detect_asset(db, run)
                if run.format == "mpegts":  # STANAG 4609: make the video playable in any browser
                    run.meta = {**run.meta, **remux_video(path, run)}
            if not seen:
                raise ValueError("no numeric channels found in file")
            run.t_start_ns, run.t_end_ns, run.sample_count, run.status = t0, t1, total, "ready"
            # findings follow in refresh(); until then readers see "scanning", not an empty result or their own scan
            run.meta = {**run.meta, "health": {"pending": time.time(), "findings": [], "total": 0}}
            db.add(AuditLog(org_id=run.org_id, actor_sub="system:worker", action="run.ingested", target_type="run",
                            target_id=str(run.id), detail={"channels": len(seen), "samples": total,
                                                           "seconds": round(time.perf_counter() - started, 2)}))
            db.commit()
        except Exception as e:  # noqa: BLE001
            inserts.shutdown(cancel_futures=True)  # no insert may land after the run is marked failed
            # ponytail: failures are marked, not retried — a bad file stays bad; POST /runs/{id}/reparse retries.
            db.rollback()
            run = db.get(Run, run_id)
            run.status, run.error = "failed", f"{type(e).__name__}: {e}"[:2000]
            from .connections import emit, enqueue_deliveries

            ids = emit(db, run.program_id, "run.failed", {"run_id": str(run.id), "run_name": run.name,
                                                          "error": run.error})
            db.commit()
            enqueue_deliveries(ids)
            return
    refresh(run_id)


def refresh(run_id: uuid.UUID) -> None:
    """Derived channels + limit checks. A failure here never un-readies the run; it's recorded on run.error."""
    with SessionLocal() as db:
        run = db.get(Run, run_id)
        if run is None or run.status != "ready":
            return
        try:
            summary = pipeline.refresh(db, run)
            run.error = "; ".join(f"formula {k}: {v}" for k, v in summary["formula_errors"].items())[:2000]
            db.add(AuditLog(org_id=run.org_id, actor_sub="system:worker", action="run.checked", target_type="run",
                            target_id=str(run.id), detail={k: v for k, v in summary.items() if k != "formula_errors"}))
            ids = _emit_run_events(db, run, summary)
            db.commit()
            from .connections import enqueue_deliveries

            enqueue_deliveries(ids)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            run = db.get(Run, run_id)
            run.error = f"post-processing failed: {type(e).__name__}: {e}"[:2000]
            db.commit()
        try:  # automatic findings (health.py): after checks, so derived channels are scanned too
            from . import health

            summary = health.run_scan(db, run)
            crit = [f for f in summary["findings"] if f["severity"] == "critical"]
            ids = []
            if crit:  # alert the program's webhooks / chat now, not when someone opens the run
                from .connections import emit, enqueue_deliveries

                ids = emit(db, run.program_id, "health.critical", {
                    "run_id": str(run.id), "run_name": run.name, "program_id": str(run.program_id),
                    "count": len(crit), "findings": [f["text"][:300] for f in crit[:5]]})
            db.commit()
            if ids:
                enqueue_deliveries(ids)
        except Exception as e:  # noqa: BLE001 - a scan failure never touches the run's data or status
            db.rollback()
            log.warning("health scan failed for %s: %s", run_id, e)
        try:  # agents review the run once its checks and findings exist
            from . import agents

            ids = agents.on_run_ready(db, db.get(Run, run_id))
            db.commit()
            for i in ids:
                enqueue(i, "run_agent")
        except Exception as e:  # noqa: BLE001 - an agent problem never touches the run
            db.rollback()
            log.warning("agent trigger failed for %s: %s", run_id, e)


def _emit_run_events(db, run: Run, summary: dict) -> list:
    from sqlalchemy import select

    from .connections import emit
    from .models import CheckResult, Limit, TestPoint

    base = {"run_id": str(run.id), "run_name": run.name, "program_id": str(run.program_id),
            "url": f"{APP_URL}/#/runs/{run.id}"}
    n_ch = db.scalar(select(func.count()).select_from(Channel).where(Channel.run_id == run.id))
    ids = emit(db, run.program_id, "run.ready", {**base, "channels": n_ch, "samples": run.sample_count,
                                                  "checks_total": summary["checks"],
                                                  "checks_failed": summary["failed"]})
    if summary["failed"]:
        rows = db.execute(select(CheckResult, Limit, TestPoint).join(Limit, Limit.id == CheckResult.limit_id)
                          .join(TestPoint, TestPoint.id == CheckResult.test_point_id)
                          .where(CheckResult.run_id == run.id, CheckResult.passed.is_(False))).all()
        ids += emit(db, run.program_id, "checks.failed", {**base, "failures": [
            {"test_point": tp.code, "channel": lim.channel, "kind": lim.kind, "detail": cr.detail, "t0": cr.t0,
             "t1": cr.t1} for cr, lim, tp in rows]})
    return ids


# Imports parsed at once. A 300 MB ULog peaks near 1 GB in its process: 2 keeps a 16 GB laptop (whole stack on it)
# responsive; servers raise it (deploy/.env INGEST_JOBS). Further imports queue; light jobs keep their own slots.
INGEST_JOBS = max(1, int(os.environ.get("INGEST_JOBS", "2")))


def _procs() -> ProcessPoolExecutor:
    # spawn, not fork: a forked child would inherit the parent's open Postgres / ClickHouse connections.
    # One ingest per child: a parse's freed memory stays in the process (a 300 MB ULog left a child at 1.5 GB idle);
    # a fresh child (0.6 s start, spawned between jobs) gives it back to the machine.
    return ProcessPoolExecutor(INGEST_JOBS, mp_context=multiprocessing.get_context("spawn"),
                               max_tasks_per_child=1)


async def parse_run(ctx, run_id: str):
    """Each ingest in its own process: parsing is Python + numpy, and threads would share one core (GIL)."""
    try:
        await asyncio.get_running_loop().run_in_executor(ctx["procs"], ingest, uuid.UUID(run_id))
    except BrokenProcessPool:  # a child died (e.g. OOM-killed): fresh pool, and arq retries the job
        ctx["procs"] = _procs()
        raise Retry(defer=5) from None


def backfill_rollups() -> None:
    """Runs stored before the min/max rollup existed (or restored from a backup) get it once, in the background."""
    storage.migrate_rollup_v1()  # first: a copied run is not rebuilt from its samples
    for run_id in storage.unrolled_runs():
        storage.build_rollup(run_id)


async def startup(ctx):
    ctx["procs"] = _procs()
    ctx["backfill"] = asyncio.get_running_loop().run_in_executor(None, backfill_rollups)  # plots work meanwhile


async def shutdown(ctx):
    ctx["procs"].shutdown(cancel_futures=True)


async def coalesced(redis, key: str, work) -> int:
    """Run `work` for one key at a time; a request made while it runs (generation bumped by enqueue) makes the
    holder go round again instead of starting a parallel copy. Returns how many times `work` ran (0 = a holder had
    it). A request always bumps the generation before its job starts, so none is lost: either the holder still sees
    the bump after releasing, or the lock is already free when that request's own job arrives."""
    runs = 0
    # ponytail: 15 min lock expiry frees a run whose worker died mid-refresh; raise it if a refresh ever runs longer
    while await redis.set(f"lock:{key}", "1", nx=True, ex=900):
        try:
            while True:
                gen = await redis.get(f"gen:{key}")
                await work()
                runs += 1
                if await redis.get(f"gen:{key}") == gen:
                    break
        finally:
            await redis.delete(f"lock:{key}")
        if await redis.get(f"gen:{key}") == gen:
            break
    return runs


async def refresh_run(ctx, run_id: str):
    # limit / formula edits arrive in bursts: one refresh per run at a time, never parallel copies of the same run
    await coalesced(ctx["redis"], f"refresh:{run_id}", lambda: asyncio.to_thread(refresh, uuid.UUID(run_id)))


async def deliver_webhook(ctx, delivery_id: str):
    from .connections import deliver_once

    if not await asyncio.to_thread(deliver_once, uuid.UUID(delivery_id)):
        raise Retry(defer=min(600, 5 * 2 ** ctx["job_try"]))  # 10 s, 20 s, 40 s … exponential backoff


async def run_import(ctx, import_id: str):
    from .connections import run_import as go

    await asyncio.to_thread(go, uuid.UUID(import_id))


async def sync_source(ctx, source_id: str):
    from .sources import sync

    await asyncio.to_thread(sync, uuid.UUID(source_id))


async def sources_hourly(ctx):
    from .sources import resync_due

    await asyncio.to_thread(resync_due)


async def run_agent(ctx, agent_run_id: str):
    from .agents import run_agent as go

    await asyncio.to_thread(go, uuid.UUID(agent_run_id))


async def agents_hourly(ctx):
    from .agents import daily_tick

    await asyncio.to_thread(daily_tick)


def enqueue(run_id: uuid.UUID, job: str = "parse_run"):
    async def go():
        pool = await create_pool(REDIS)
        try:
            if job == "refresh_run":
                await pool.incr(f"gen:refresh:{run_id}")
            await pool.enqueue_job(job, str(run_id))
        finally:
            await pool.aclose()

    # ponytail: one short-lived Redis pool per upload; keep a shared pool if uploads/sec ever matters.
    asyncio.run(go())


class WorkerSettings:
    functions = [parse_run, refresh_run, deliver_webhook, run_import, sync_source, run_agent]
    cron_jobs = [cron(agents_hourly, minute=5),  # daily agents: each at its own hour
                 cron(sources_hourly, minute=35)]  # keep connected sources (team context) current
    on_startup, on_shutdown = startup, shutdown
    max_tries = 7
    redis_settings = REDIS
    job_timeout = 3600
    max_jobs = INGEST_JOBS + 4  # waiting imports must not block webhooks, refreshes, syncs
