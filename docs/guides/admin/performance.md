# Performance

Measured numbers on real data, how they were measured, and how to size a server.

**For:** administrators sizing hardware, and anyone asked "how fast is it?".

## Budgets and results

| Measure | Budget | Result | How measured |
|---|---|---|---|
| Ingest 1 GB of ULog | < 2 min on 8 cores | **85.1 s** | 4 genuine PX4 Flight Review logs (2-hour flights, 4 airframes), 1,249 MB, 285 M samples, uploaded together; worker limited to 8 CPUs; includes writing the min/max rollups (2026-12-02; was 65.3 s before rollups) |
| Ingest one 314 MB ULog | n/a | 24.3 s | Same harness, one file (a single 1 GB file at this rate: about 78 s) |
| Plot query, single user | < 300 ms | p50 39 ms, p95 63 ms | Real 2-hour PX4 flight (47.7 M samples), its 4 densest channels (7.6 M samples), random windows from full run to 0.1 %, 2,000 points |
| Plot queries, many users at once | p95 < 300 ms | **16 users back to back: p95 251 ms, 123 queries/s** (8 users: p95 126 ms); server peaks at about 140 queries/s | See [Capacity](#capacity) (2026-12-10 ramp on a 67.7 M-sample real flight) |
| File to first plot | < 30 s | Seconds for typical flight logs (a 4 MB log parses in about 1.5 s) | Import page |
| Backup / restore drill | n/a | 55 s / 79 s for 1.5 GB raw and 185 M samples | `deploy/backup.py` |

Results are stored with the code: `docs/bench-ulog-1gb.json`, `docs/capacity-results.json`, `docs/restore-drill.json`.

## Reproduce

```sh
python deploy/bench_ulog.py   # downloads the 4 logs once (SHA-256 pinned), then measures
python deploy/capacity.py     # users ramp 8/16/32/64 + plotting during a 1.25 GB import
```

## Capacity

Measured 2026-12-01 with `deploy/capacity.py` on one Docker host (32 CPUs, 12 GB RAM, whole stack on it). Each
simulated user sends plot queries **back to back with no pause**, which is far harsher than a person zooming and
reading a chart. The load runs inside the stack network, so the client is not the limit.

| Users (back to back) | Queries/s | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| 8 | 70 | 102 ms | **208 ms** | 281 ms | 0 |
| 16 | 88 | 165 ms | 340 ms | 457 ms | 0 |
| 32 | 96 | 301 ms | 595 ms | 752 ms | 0 |
| 64 | 89 | 689 ms | 1,076 ms | 1,470 ms | 0 |
| 16 while 1.25 GB of logs import | 57 | 252 ms | 516 ms | 642 ms | 0 |

What this means:

- **The limit is total queries per second, not users.** The server answers about 90 plot queries/s. Beyond about
  70 queries/s, queries queue and p95 passes 300 ms. Nothing fails: it slows down.
- **People are not back-to-back load.** An engineer who zooms or pans every 2 seconds makes about 0.5 queries/s per
  chart panel. 70 queries/s is therefore around 30 people actively zooming 4-channel panels at the same moment, and many
  more signed in.
- **Imports compete with plots.** During a 1.25 GB import, plot latency roughly doubles, and the import took 126 s
  instead of 65 s. On a shared server, schedule bulk imports outside test reviews, or give the worker its own CPU
  limit (`deploy.resources.limits.cpus`).
- **Zoomed-out views are cheap.** ClickHouse keeps per-second and per-100-second min/max summaries (`samples_rollup`,
  computed by the writer from each batch it inserts; no materialized views, which halved insert speed), so a whole-flight view reads summaries, not millions of samples. Windows shorter
  than about 2,000 seconds read raw samples (at most a few hundred thousand rows). The summaries cost about 20 % extra
  disk (205 MiB next to 825 MiB of samples on the reference install; 768 MiB before plain min/max columns with
  delta codecs replaced aggregate states in Dec 2026).
- **Storage per sample:** about 3.9 bytes (16 raw): timestamps Delta + ZSTD(3), values ZSTD(3). DoubleDelta, Gorilla
  and FPC were each measured on 50 M real samples and did not beat this by more than 2 %.
- **Live latency:** a sample pushed over HTTP reaches watching browsers in about 10 ms (1 channel) to 15 ms (200
  channels), median, on one laptop; watchers get it before it is stored. Of that, the API spends about 4 ms (sign-in
  check 1.9, parse + channel lookup 1.7, Redis 0.4); the rest is the Windows-to-Docker network on the test laptop. MAVLink / NMEA feeds stream to the screen every
  20 ms and store every 0.5 s.
- **To carry more:** more CPU cores for ClickHouse (query cost is CPU), or ClickHouse replicas behind the API in the
  Helm deployment. `API_WORKERS` (default 4) sets API processes; raising it alone does not help once ClickHouse is
  busy (16 workers: +3 % on the 2026-12-10 ramp). On the 16-core test laptop the whole stack plus the load generator
  fill the physical cores at about 32 users; CPU time per query then triples (API 13 -> 49 ms, ClickHouse 24 -> 64 ms).
- **Plot responses are binary for the web app** (`Accept: application/x-redline-series`, float64 columns): Python
  formatting floats for JSON was 6 of the ~10 ms API CPU per plot. SDK and other clients get JSON as before.
- **Compression:** nginx gzips JSON, CSV, JS and CSS (level 1): a 20-channel plot as JSON 1.31 -> 0.52 MB, the app
  bundle 760 -> 269 KB. Matters on range links; no effect on LAN latency.

## Running on a 16 GB laptop

The defaults fit the whole stack on a 16 GB laptop next to the engineer's other applications (measured 2026-12-10):

| | Before | Now |
|---|---|---|
| Whole stack, idle | 3.4 GB | **1.7 GB** |
| API (`API_WORKERS`) | 1.8 GB (8 processes, one grown to 744 MB) | **0.42 GB** (4 processes, 0.48 GB under 16-user load) |
| One 300 MB ULog import, peak | 1.34 GB | **1.1 GB** (about 0.3 GB of it is file cache the OS can drop) |
| Imports at once (`INGEST_JOBS`) | 4 | **2** (more queue) |

- API processes no longer load scipy (34 MB) and the Anthropic SDK (55 MB) until a scan or a cloud AI call needs them.
- `MALLOC_ARENA_MAX=2` on the Python services: without it, glibc kept a heap per thread and API processes grew.
- Keycloak heap capped at 512 MB (`KEYCLOAK_HEAP`; Java's default is 70 % of RAM). ClickHouse may use at most half
  the RAM it sees and keeps a 256 MB mark cache (defaults 90 % and 5 GB).
- 4 API processes still keep 16 back-to-back users within the plot budget (p95 298 ms while an AI benchmark ran on
  the same laptop).
- **Docker Desktop:** under Settings > Resources, give the Docker VM 8 GB and half the CPU cores. Windows/macOS
  applications then always keep the rest, whatever an import is doing.
- **Servers:** raise `API_WORKERS` (8+) and `INGEST_JOBS` (4-8) in `deploy/.env`.

## How ingest scales

- **Rust where Python looped** (`api/native`, module `redline_native`, built into the image): ULog message walk and
  payload gather, 300 MB real log read 4.9 -> 1.6-1.9 s, output identical to pyulog. Without the module (a dev
  checkout) the same code runs in Python.
- **Compact inserts:** run and channel ids go to ClickHouse as LowCardinality (dictionary + 1-2 byte index per row)
  instead of 32 bytes of UUID per sample: 31 M real samples 1.7 GB -> 0.67 GB sent, insert preparation 3x faster
  (7.4 -> 22 M rows/s). ClickHouse's own insert work (sort + compress, ~2.3 M rows/s per insert) is now the limit.

- Each import runs in its own process; two imports run in parallel by default (`INGEST_JOBS`). Throughput scales with cores until
  ClickHouse insert bandwidth becomes the limit.
- Within one import, ClickHouse inserts run on 4 threads while the file is still being parsed, and ULog metadata
  comes from the same read as the samples (the file is read once).
- Samples go to ClickHouse as Native (columnar) blocks: 12.5 M rows/s on 4 threads vs 8.4 M for RowBinary (10 M real
  samples, build cost included). ULog data messages are gathered with numpy instead of pyulog's per-message loop
  (same output; unusual files, e.g. with appended data, use pyulog as before).
- Measured 2026-12-10, one real 300 MB PX4 log (67.7 M samples): 22.4 s -> 16.5 s end to end (a 1 GB log ≈ 55 s).
- Memory per import is bounded: the worker flushes every 500,000 samples (about 16 MB).

## Sizing

| Deployment | CPU | RAM | Disk | GPU (AI Analyst) |
|---|---|---|---|---|
| Laptop at the range | 8 cores | 16 GB | 500 GB SSD | 8 GB, optional |
| Program server | 16 cores | 64 GB | 4 TB NVMe | 24–48 GB recommended |
| Org-wide (Kubernetes) | per node 16+ cores | 64–128 GB | ClickHouse and MinIO on dedicated volumes | dedicated inference node |

**Disk.** Raw files are kept forever, and parsed samples are stored in ClickHouse next to them. Measured on a real
lab server: 4.4 GB of raw files produced 7.3 GiB of compressed samples (857 M samples, about 9 bytes each). The samples
table now uses time-series codecs (DoubleDelta for timestamps, Gorilla for values, then ZSTD), measured 41 % smaller
on a real 104 M-sample run (902 to 535 MiB). Plan for **raw size × 2.5**; data written before the upgrade shrinks after
`OPTIMIZE TABLE samples FINAL` (see [Install and operate](install-operate.md#common-operations)).
