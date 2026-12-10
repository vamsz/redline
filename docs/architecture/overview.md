# System overview

How REDline is put together, and what happens to a file from upload to a pass/fail verdict.

## Services

| Service | Technology | Holds |
|---|---|---|
| Web | React + TypeScript (Vite build) behind nginx | The application UI. All assets are vendored; no CDN. |
| API | Python 3.12, FastAPI, SQLAlchemy 2 | REST API, authentication, access control, audit. OpenAPI at `/api/docs`. |
| Worker | arq on Redis, spawned process pool | Ingest jobs: parse, store samples, derived channels, checks, notifications. |
| Live agent | Python, UDP listeners | MAVLink (UDP 14550–14559) and NMEA 0183 (UDP 10110–10119) feeds, auto-discovery. |
| PostgreSQL 16 | | Metadata: orgs, programs, runs, channels, test plans, results, audit log. |
| ClickHouse | | Samples in long format: `run_id, channel_id, t DateTime64(9), v Float64`. |
| MinIO | S3 API, object lock | Raw uploads and video. Immutable; the source of truth. |
| Keycloak | OIDC | Login, SSO, MFA, LDAP / Active Directory. The API only validates JWTs. |
| Redis | | Job queue, live-feed heartbeats, discovery state. |
| Edge agent | Rust, single static binary | Capture and store-and-forward at the range. |
| Model server (optional) | Ollama or vLLM, OpenAI-compatible | Local LLM for the AI Analyst. |

Everything runs from one `docker compose` file on a single host, or from the Helm chart on Kubernetes.

## Data model in one paragraph

An **org** contains **programs**. A program contains **runs** (one test execution, one raw file or one live session),
**test plans** with **test points** and **limits**, **requirements**, **findings**, **workbooks** and **formulas**.
A run has **channels** (named time series with a unit). **Assets** (vehicles, motors, sensors, vessels) are org-wide
and runs link to them. Access is decided per program: role + membership + explicit share grants. Deny by default.

## The import pipeline

```
upload ─► checksum (SHA-256) ─► duplicate?  ── yes ─► return the existing run (idempotent)
                                   │ no
                                   ▼
                        detect format (extension + magic bytes)
                                   ▼
                  store raw file in MinIO (object lock, never modified)
                                   ▼
                     queue ingest job (Redis) ─► worker process
                                   ▼
            parse in a stream, flush 500k-sample batches to ClickHouse
                                   ▼
        channel catalog + stats ─► asset detection ─► time alignment (GPS / UTC)
                                   ▼
          derived channels (program formulas) ─► limit checks (every sample)
                                   ▼
             run ready ─► webhooks / notifications (run.ready, checks.failed)
```

Properties that matter:

- **Raw data is never mutated.** Re-parsing (for example after importing an ICD) reads the stored raw file again and
  replaces the derived samples. The raw object and its checksum do not change.
- **Ingest is idempotent.** Same bytes in the same program return the same run. A concurrent duplicate upload loses a
  unique-constraint race cleanly.
- **Memory is bounded.** Parsers stream; the worker flushes every 500,000 samples (about 16 MB).
- **Parallel uploads use parallel cores.** Each ingest runs in its own process (`INGEST_JOBS`, default 2 for a 16 GB laptop; 4-8 on servers).

## Plot queries

`GET /runs/{id}/data` returns min/max envelopes computed in ClickHouse: the time range is split into `max_points`
buckets (default 2,000) and each bucket returns its minimum and maximum. A spike that lasts one sample is still
visible at any zoom level, and the response size does not depend on how many samples the run has.

## Live data

The live agent listens on UDP. Ports without a feed are watched passively: the agent identifies MAVLink (from
HEARTBEAT: autopilot and vehicle type) or NMEA / AIS traffic and lists it on the Connect page. Starting a feed records
into a run with status `live`; samples go to ClickHouse as they arrive and redline limits are evaluated on each batch.
Browsers receive updates over a WebSocket that authenticates with the bearer token as its first message.

## Security boundaries

- Every query is scoped by org and program in the API; tests cover cross-org isolation.
- The audit log is append-only, enforced by PostgreSQL triggers (no UPDATE, DELETE or TRUNCATE).
- Edge devices sign each request with a registered key; every upload chunk carries its SHA-256.
- The AI Analyst runs tools as the asking user, so it can never read data that user cannot read.

See [the architecture review](review-2026-12.md) for known gaps.
