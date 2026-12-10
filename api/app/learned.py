"""Learned normal: what this asset's healthy runs look like, learned from the runs themselves - no channel names,
no fault lists, no cause rules. Works on any source (drone, rocket, truck, ship, satellite) that REDline ingests.

1. Every run becomes per-second features: each channel's mean, spread and rate of change, plus, for fast channels
   (>= 100 Hz), its energy in 8 equal frequency bands up to Nyquist.
2. Context is dropped from the data, not from a list: features whose level differs between earlier runs far more
   than inside a run (place, day, heading), or that only drift slowly (temperatures, position, battery).
3. The rest is modelled jointly (robust z-scores -> PCA): a healthy second is explained by how all channels
   normally move together. What the model cannot explain is the residual.
4. Each feature's yardstick is learned by leaving one earlier run out at a time: how badly a *held-out healthy*
   run is predicted. A feature is abnormal in a new run when it is off for a larger share of seconds than it ever
   was in a held-out healthy run.
5. Abnormal features that are off in the same seconds are one finding (a relationship break): several channels
   leaving their normal together is evidence; a single channel is noted at low severity.

Measured on UAV-FD (real hexarotor, Zenodo 7648996): 6 healthy flights -> 0 findings (each held out in turn);
10 % chipped blade on any of the 6 motors -> 6 of 6 found (vibration + control effort + gyro spectrum together);
5 % chip -> not found yet (single scattered channels only).
"""

import numpy as np

W = 1_000_000_000  # 1 s windows
BANDS = 8
MIN_HISTORY = 3  # leave-one-out needs >= 2 runs per fit
CONFIDENT = 5  # runs of history before a learned finding can be critical
MAX_SECONDS = 4 * 3600  # ponytail: longer runs are scored on their first 4 h; chunk if multi-hour tests matter


def features(series: dict[str, tuple], t0: int) -> tuple[list[str], np.ndarray]:
    """series: name -> (t_ns sorted, v). Returns (feature names, seconds x features float32)."""
    cols, arrs = [], []
    nb = 0
    seen_msgs: set[str] = set()
    for name, (t, v, *_) in series.items():
        ok = np.isfinite(v) & (t >= t0)
        t, v = t[ok], v[ok].astype(np.float64)
        if len(v) < 50:
            continue
        k = ((t - t0) // W).astype(np.int64)
        keep = k < MAX_SECONDS
        t, v, k = t[keep], v[keep], k[keep]
        if not len(v):
            continue
        n = int(k.max()) + 1
        nb = max(nb, n)
        cnt = np.bincount(k, minlength=n).astype(float)
        ref = v[0]  # subtract before squaring: keeps precision for large offsets (longitude, epoch counters)
        s1, s2 = np.bincount(k, v - ref, n), np.bincount(k, (v - ref) ** 2, n)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = s1 / cnt
            std = np.sqrt(np.maximum(s2 / cnt - mean ** 2, 0))
        mean[cnt == 0] = np.nan
        std[cnt < 2] = np.nan
        cols += [f"{name}|m", f"{name}|s", f"{name}|d"]
        arrs += [mean + ref, std, np.diff(mean, prepend=np.nan)]
        msg = name.rsplit(".", 1)[0]  # message rate, once per message (all its fields share it): injected or
        if msg not in seen_msgs:  # lost messages change it before any value does
            seen_msgs.add(msg)
            cols.append(f"{msg}|n")
            arrs.append(cnt)
        dt = float(np.median(np.diff(t))) if len(t) > 2 else 0.0
        if 0 < dt <= 10_000_000 and len(v) > 400:  # >= 100 Hz: spectrum per ~1 s segment
            # the measured rate jitters between runs (382 vs 376 Hz); segment length and band labels use the rate
            # rounded to 2 significant figures so the same sensor gets the same features in every run
            # ponytail: a rate right at a rounding boundary can still split; key by sensor + nominal rate if it does
            rate = float(f"{1e9 / dt:.2g}")
            N = int(rate)
            m = len(v) // N
            seg = v[:m * N].reshape(m, N)
            seg = seg - seg.mean(1, keepdims=True)
            P = np.abs(np.fft.rfft(seg * np.hanning(N), axis=1)) ** 2
            edges = np.linspace(1, P.shape[1], BANDS + 1).astype(int)
            hz = np.arange(P.shape[1]) * rate / N
            kk = k[:m * N:N]
            for j in range(BANDS):
                a = np.full(n, np.nan)
                a[kk] = np.log10(P[:, edges[j]:edges[j + 1]].sum(1) + 1e-12)
                cols.append(f"{name}~{hz[edges[j]]:.0f}-{hz[min(edges[j + 1], len(hz) - 1)]:.0f}Hz")
                arrs.append(a)
    X = np.full((nb, len(cols)), np.nan, np.float32)
    for j, a in enumerate(arrs):
        X[:len(a), j] = a
    return cols, X


def channel_of(col: str) -> str:
    return col.split("~")[0] if "~" in col else col.rsplit("|", 1)[0]


def _align(cols: list[str], run: tuple[list[str], np.ndarray]) -> np.ndarray:
    idx = {c: j for j, c in enumerate(run[0])}
    X = np.full((len(run[1]), len(cols)), np.nan, np.float32)
    for j, c in enumerate(cols):
        if c in idx:
            X[:, j] = run[1][:, idx[c]]
    return X


def _smooth(x: np.ndarray, L: int = 31) -> float:
    """Share of the variance a 30 s moving average explains (1 = drifts slowly or constant)."""
    x = x[np.isfinite(x)]
    if len(x) < 2 * L:
        return 1.0
    inner = x[L:-L]
    var = float(np.var(inner))
    if var < 1e-18:
        return 1.0
    ma = np.convolve(x, np.ones(L) / L, "same")[L:-L]
    return 1 - float(np.var(inner - ma)) / var


def quartiles(X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(np.nanpercentile 25, np.nanmedian, np.nanpercentile 75) along axis 0, bit for bit, from one sort. numpy falls
    back to a per-column Python loop whenever a column holds NaN: 170 s of a 250 s scan with 10 baseline runs."""
    S = np.sort(X, 0)  # NaN sorts last
    n = (~np.isnan(X)).sum(0)
    last = np.maximum(n - 1, 0)

    def at(i):
        return np.take_along_axis(S, i[None], 0)[0]

    def q(p):  # numpy 'linear': lerp in the data's own dtype, numpy's own _lerp form
        pos = p * last
        lo = np.floor(pos).astype(int)
        a, b = at(lo), at(np.minimum(lo + 1, last))
        t, d = (pos - lo).astype(X.dtype), b - a
        return np.where(n > 0, np.where(t >= 0.5, b - d * (1 - t), a + d * t), np.nan)

    med = np.where(n > 0, np.mean([at(last // 2), at(n // 2)], 0, dtype=X.dtype), np.nan)  # mean of middle two
    return q(0.25), med, q(0.75)


def fit(runs: list[tuple[list[str], np.ndarray]]) -> dict:
    cols = sorted(set.intersection(*[set(r[0]) for r in runs]))
    Xs = [_align(cols, r) for r in runs]
    with np.errstate(all="ignore"):
        X = np.vstack(Xs)
        q1, med, q3 = quartiles(X)
        iqr = q3 - q1
        per_run = [quartiles(x) for x in Xs]
        within = quartiles(np.array([r[2] - r[0] for r in per_run]))[1]
        between = np.nanstd([r[1] for r in per_run], 0)
    slow = np.array([c.endswith("|m") and np.median([_smooth(x[:, j]) for x in Xs]) > 0.8 for j, c in enumerate(cols)],
                    dtype=bool)
    keep = np.nan_to_num(iqr) > 1e-9
    # context: a level that moves between healthy runs far more than inside one (place, day, payload) is not
    # evidence by itself. Each feature is judged by its partners, which absorb most context, so the cut is loose.
    keep &= ~(np.nan_to_num(between) > CONTEXT * np.maximum(np.nan_to_num(within), 1e-12)) & ~slow
    cols = [c for c, k in zip(cols, keep, strict=True) if k]
    med, sc = med[keep], iqr[keep] / 1.349
    Z = np.clip(np.nan_to_num((X[:, keep] - med) / sc), -10, 10).astype(np.float32)
    idx, B = _relations(Z, cols)
    return {"cols": cols, "med": med, "sc": sc, "idx": idx, "B": B}


CONTEXT = 2.0
PARTNERS = 5


def _relations(Z: np.ndarray, cols: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Each feature's PARTNERS most correlated features on OTHER channels, and ridge weights predicting it from them:
    what this product's parts do together (command -> actuator, pressure -> thrust, speed -> wheel rpm), learned."""
    F = Z.shape[1]
    sd = Z.std(0)
    Zn = (Z - Z.mean(0)) / np.where(sd > 0, sd, 1)
    C = np.abs(Zn.T @ Zn) / max(len(Z), 1)
    ch = np.array([channel_of(c) for c in cols])
    C[ch[:, None] == ch[None, :]] = -1  # never predict a channel from itself
    P = min(PARTNERS, max(F - 1, 1))
    idx = np.argsort(-C, 1)[:, :P]
    B = np.zeros((F, P), np.float32)
    lam = 0.05 * len(Z)
    for j in range(F):
        A = Z[:, idx[j]]
        B[j] = np.linalg.solve(A.T @ A + lam * np.eye(P), A.T @ Z[:, j])
    return idx, B


def resid(model: dict, run: tuple[list[str], np.ndarray]) -> np.ndarray:
    X = _align(model["cols"], run)
    with np.errstate(all="ignore"):
        Z = np.clip(np.nan_to_num((X - model["med"]) / model["sc"]), -10, 10).astype(np.float32)
    out = np.empty_like(Z)
    for i in range(0, len(Z), 2000):  # bounded memory: rows x features x partners
        z = Z[i:i + 2000]
        out[i:i + 2000] = z - np.einsum("tfp,fp->tf", z[:, model["idx"]], model["B"])
    return out


def prepare(history: list[tuple[list[str], np.ndarray]]) -> dict:
    """Learn the normal once: model + each feature's yardstick (leave-one-out) + the most channels a healthy second
    ever had jumping at once. Reused for every new run and, live, for every new second."""
    loo = [fit([h for j, h in enumerate(history) if j != i]) for i in range(len(history))]
    R = [resid(m, history[i]) for i, m in enumerate(loo)]
    pool: dict[str, list] = {}
    for m, r in zip(loo, R, strict=True):
        for j, c in enumerate(m["cols"]):
            pool.setdefault(c, []).append(np.abs(r[:, j]))
    scale = {c: float(np.percentile(np.concatenate(v), 99)) + 1e-6 for c, v in pool.items()}
    tol: dict[str, float] = {}
    for m, r in zip(loo, R, strict=True):
        frac = (np.abs(r) / np.array([scale[c] for c in m["cols"]]) > 1.5).mean(0)
        for c, f in zip(m["cols"], frac, strict=True):
            tol[c] = max(tol.get(c, 0.0), float(f))
    healthy_max = max((int(_strong(np.abs(r) / np.array([scale[c] for c in m["cols"]]), m["cols"]).max(initial=0))
                       for m, r in zip(loo, R, strict=True)), default=0)
    return {"model": fit(history), "scale": scale, "tol": tol, "healthy_max": healthy_max, "history": len(history)}


def live_seconds(prep: dict, run: tuple[list[str], np.ndarray]) -> list[dict]:
    """Seconds of a (partial, live) run where more channels jump far than in any healthy second; strongest first."""
    model = prep["model"]
    z = np.abs(resid(model, run)) / np.array([prep["scale"].get(c, np.inf) for c in model["cols"]])
    k = _strong(z, model["cols"])
    out = []
    for t in np.flatnonzero(k > prep["healthy_max"]):
        order = [j for j in np.argsort(-z[t]) if z[t, j] > STRONG]
        out.append({"t": int(t), "channels": list(dict.fromkeys(channel_of(model["cols"][j]) for j in order)),
                    "top": [(channel_of(model["cols"][j]), float(z[t, j])) for j in order[:5]]})
    return out


def assess(history: list[tuple[list[str], np.ndarray]], run: tuple[list[str], np.ndarray],
           prep: dict | None = None) -> dict:
    """history: earlier healthy-enough runs of the same asset (features). Returns findings + what was learned."""
    if len(history) < MIN_HISTORY:
        return {"findings": [], "learned": {"history": len(history), "needs": MIN_HISTORY}}
    prep = prep or prepare(history)
    scale, tol, healthy_max, model = prep["scale"], prep["tol"], prep["healthy_max"], prep["model"]
    r = resid(model, run)
    S = np.array([scale.get(c, np.inf) for c in model["cols"]])
    z = np.abs(r) / S
    M = z > 1.5
    frac = M.mean(0)
    hit = [j for j, c in enumerate(model["cols"]) if c in tol and frac[j] > tol[c] + 0.1]
    # a level that only drifts slowly in this run (a bias, position, temperature) is this run's condition, not a
    # change in behaviour: its rate of change (|d) is still judged
    X = _align(model["cols"], run)
    hit = [j for j in hit if not (model["cols"][j].endswith("|m") and _smooth(X[:, j].astype(np.float64)) > 0.8)]
    findings = []
    left = sorted(hit, key=lambda j: -frac[j])
    while left:  # features off in the same seconds (Jaccard >= 0.3) are one relationship break
        seed = left[0]
        grp = [j for j in left if (M[:, seed] & M[:, j]).sum() >= 0.3 * (M[:, seed] | M[:, j]).sum()]
        left = [j for j in left if j not in grp]
        chans = list(dict.fromkeys(channel_of(model["cols"][j]) for j in grp))
        both = M[:, grp].sum(1) >= min(2, len(grp))
        t = float(np.argmax(both)) if both.any() else None
        parts = []
        for j in grp[:6]:
            c = model["cols"][j]
            sign = np.sign(np.nanmedian(r[M[:, j], j])) if M[:, j].any() else 0
            what = {"|m": "level", "|s": "fluctuation", "|d": "rate of change", "|n": "message rate"}.get(
                c[-2:], "energy " + c.split("~")[-1])
            follows = ", ".join(dict.fromkeys(channel_of(model["cols"][p]) for p in model["idx"][j][:2]))
            parts.append(f"{channel_of(c)} {what} {'higher' if sign > 0 else 'lower'} than its partners predict "
                         f"({follows}; off {frac[j]:.0%} of the run, healthy max {tol[c]:.0%})")
        order = _onsets(M, grp, model["cols"])
        if len(order) > 1:  # which channel broke first: the likely origin; the rest follow it
            parts.insert(0, "first to break: " + ", then ".join(
                f"{ch} (t={t0:.0f} s)" for ch, t0 in order[:4]))
        n = len(chans)
        findings.append({
            # critical only once the normal rests on >= 5 runs: with 3-4, a new site or payload still looks new
            "kind": "learned", "severity": "info" if n < 2 else "critical" if n >= 3 and len(history) >= CONFIDENT
            else "warning",
            "channel": chans[0], "channels": chans[:50], "t": t, "score": float(frac[grp].sum()),
            "text": (f"{n} channel{'s' * (n > 1)} left this asset's learned normal together"
                     f"{f' from t={t:.0f} s' if t is not None else ''}, never seen in {len(history)} earlier runs: "
                     if n > 1 else f"{chans[0]} outside this asset's learned normal "
                     f"(not seen in {len(history)} earlier runs): ") + "; ".join(parts)})
    # transient: seconds where more channels jump far (> STRONG x their healthy residual) than in ANY second of any
    # held-out healthy run. Catches what is too short to move a run-level share: an injected CAN message, a shock,
    # a seconds-long dropout of a relationship. The same per-second score drives live alerts.
    k = _strong(z, model["cols"])
    sec = np.flatnonzero(k > healthy_max)
    for ep in np.split(sec, np.flatnonzero(np.diff(sec) > 2) + 1) if len(sec) else []:
        a, b = int(ep[0]), int(ep[-1])
        peak = z[a:b + 1].max(0)
        order = [j for j in np.argsort(-peak) if peak[j] > STRONG]
        chans = list(dict.fromkeys(channel_of(model["cols"][j]) for j in order))
        n = len(chans)
        findings.append({
            "kind": "transient", "severity": "critical" if len(history) >= CONFIDENT and n >= 3 else "warning",
            "channel": chans[0], "channels": chans[:50], "t": float(a), "score": float(k[a:b + 1].max()),
            "peak": float(peak.max()),
            "text": f"t={a}-{b + 1} s: {n} channels jumped together beyond any second of {len(history)} earlier runs "
                    f"(healthy max {healthy_max} at once): "
                    + ", ".join(f"{channel_of(model['cols'][j])} {peak[j]:.0f}x" for j in order[:6])})
    return {"findings": findings, "learned": {"history": len(history), "features": len(model["cols"]),
                                              "transient_max": healthy_max}}


def _onsets(M: np.ndarray, grp: list[int], cols: list[str]) -> list[tuple[str, float]]:
    """Each channel's first second of a sustained (>= 2 s) abnormal stretch, earliest first."""
    first: dict[str, float] = {}
    for j in grp:
        run2 = M[:-1, j] & M[1:, j]
        if run2.any():
            ch = channel_of(cols[j])
            first[ch] = min(first.get(ch, np.inf), float(np.argmax(run2)))
    return sorted(first.items(), key=lambda x: x[1])


STRONG = 3.0  # x the 99th-percentile healthy residual


def _strong(z: np.ndarray, cols: list[str]) -> np.ndarray:
    """Per second: number of distinct channels with a feature beyond STRONG."""
    ch = np.array([hash(channel_of(c)) for c in cols])
    out = np.zeros(len(z), int)
    for t in np.flatnonzero((z > STRONG).any(1)):
        out[t] = len(set(ch[z[t] > STRONG]))
    return out


RECUR = 2  # same channels broke together in >= this many recent runs -> a known recurring event, not a new fault


def _size(f: dict) -> float:
    return f.get("peak") or f.get("score") or 0.0


def signature(findings: list[dict]) -> list[tuple[set[str], float]]:
    """(channels, size) of a run's learned/transient findings (including ones already marked recurring)."""
    return [(set(f["channels"]), _size(f)) for f in findings if f.get("kind") in ("learned", "transient")
            and (f.get("severity") != "info" or f.get("recurring"))]


def mark_recurring(findings: list[dict], past: list[list]) -> list[dict]:
    """A finding whose channels broke the same way (Jaccard >= 0.5, at most 2x as hard) in RECUR+ of the recent runs
    is something this asset does routinely (a daily manoeuvre, a mode switch): downgraded to info and labelled, so
    the run can join the normal. The same channels breaking far harder stays a fault.
    ponytail: a real fault repeating at the same size is downgraded on its 3rd run; trends + 'mark normal' cover it."""
    for f in findings:
        if f.get("kind") not in ("learned", "transient") or f["severity"] == "info":
            continue
        s, size = set(f["channels"]), _size(f)
        n = sum(any(len(s & p) / len(s | p) >= 0.5 and size <= 2 * ps for p, ps in sig) for sig in past)
        if n >= RECUR:
            f.update(severity="info", recurring=n,
                     text=f"recurring, seen in {n} of the last {len(past)} runs: {f['text']}")
    return findings


def to_bytes(run: tuple[list[str], np.ndarray]) -> bytes:
    """The same .npz np.savez_compressed writes, at zlib level 1 instead of 6: 1.8 s of every health scan on a
    2-hour flight was compression; np.load reads both."""
    import io
    import zipfile

    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for name, a in (("cols", np.array(run[0])), ("X", run[1])):
            with z.open(f"{name}.npy", "w", force_zip64=True) as f:
                np.lib.format.write_array(f, np.asanyarray(a), allow_pickle=False)
    return b.getvalue()


def from_bytes(data: bytes) -> tuple[list[str], np.ndarray]:
    import io

    z = np.load(io.BytesIO(data), allow_pickle=False)
    return [str(c) for c in z["cols"]], z["X"]
