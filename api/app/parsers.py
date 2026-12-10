"""File → channels. Each parser yields Channel(name, unit, t_ns int64[], v float64[])."""

import csv
import dataclasses
import itertools
import mmap
import os
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import numpy as np


class Channel(NamedTuple):
    name: str
    unit: str
    t_ns: np.ndarray
    v: np.ndarray


FORMATS = {".csv": "csv", ".ulg": "ulog", ".tlog": "tlog", ".log": "candump", ".blf": "blf", ".nmea": "nmea",
           ".txt": "nmea", ".mp4": "gopro", ".eng": "rasp",
           ".ch10": "ch10", ".c10": "ch10", ".ts": "mpegts", ".mpg": "mpegts", ".m2ts": "mpegts",
           ".cnv": "cnv", ".xtf": "xtf", ".n2k": "n2k", ".mcap": "ros2", ".db3": "ros2", ".mat": "mat",
           ".oem": "oem", ".tle": "tle", ".3le": "tle", ".tdms": "tdms"}
NEEDS_DBC = {"candump", "blf"}
_UNIT = re.compile(r"^\s*(.*?)\s*[\[(]\s*([^\])]*)\s*[\])]\s*$")  # "alt [m]" or "alt (m)"


def split_unit(label: str) -> tuple[str, str]:
    """"alt [m]" / "alt (m)" -> ("alt", "m"). A bracket holding only a number is an index, not a unit:
    "gyro_rad[0]" (PX4 ulog2csv, arrays) and "reg(40001)" stay whole, or their axes would merge into one channel."""
    m = _UNIT.match(label)
    if not m or not m.group(1):
        return label.strip(), ""
    unit = m.group(2).strip()
    if unit and not re.search(r"[^\d\s.,+-]", unit):
        return label.strip(), ""
    return m.group(1), unit


def sniff(head: bytes) -> str | None:
    """Format from the first bytes: ULog magic, MAVLink tlog (8-byte µs timestamp then 0xFE/0xFD), IRIG 106 Ch10
    sync 0xEB25, Triton XTF (0x7B + 0xFACE), NMEA 0183 ($/!…*hh), NMEA 2000, Sea-Bird CNV, CSV."""
    from .maritime_parsers import looks_like_cnv, looks_like_n2k, looks_like_xtf
    from .nmea import looks_like_nmea

    if head.startswith(b"\x89MCAP0\r\n"):  # ROS 2 bag, MCAP storage
        return "ros2"
    if head.startswith((b"MATLAB 5.0 MAT-file", b"MATLAB 7.3 MAT-file")):
        return "mat"
    if head[:4] == b"TDSm":  # NI TDMS segment lead-in
        return "tdms"
    if head.startswith(b"ULog\x01\x12\x35"):
        return "ulog"
    if len(head) > 9 and head[0] == 0 and head[8] in (0xFE, 0xFD):
        return "tlog"
    if head[:3] == b"\xa3\x95\x80":  # ArduPilot DataFlash: first record is the FMT message that describes FMT
        return "dataflash"
    if len(head) >= 3 * 188 and all(head[k * 188] == 0x47 for k in range(3)):  # MPEG-2 TS (STANAG 4609)
        return "mpegts"
    if len(head) >= 12 and head[4:8] == b"ftyp":  # MP4: GoPro camera with GPMF telemetry (the video plays too)
        return "gopro"
    if head[:2] == b"\x25\xeb":  # Ch10 packet sync 0xEB25, little-endian
        return "ch10"
    if looks_like_xtf(head):
        return "xtf"
    from .space import looks_like_oem, looks_like_tle

    if looks_like_oem(head):
        return "oem"
    if looks_like_tle(head):
        return "tle"
    if looks_like_nmea(head):
        return "nmea"
    if looks_like_cnv(head):
        return "cnv"
    if looks_like_n2k(head):
        return "n2k"
    try:
        first = head.split(b"\n", 1)[0].decode("utf-8")  # real headers carry units like "m/s²"
    except UnicodeDecodeError:
        return None
    if "," in first and all(ch.isprintable() or ch in "\t\r" for ch in first):
        return "csv"
    return None


def detect(filename: str, head: bytes = b"") -> str | None:
    """Extension first; .log/.txt and unknown extensions are decided by the first bytes."""
    ext = filename[filename.rfind("."):].lower() if "." in filename else ""
    fmt = FORMATS.get(ext)
    if ext in (".log", ".txt") and head:
        s = sniff(head)
        if s in ("nmea", "n2k"):
            return s
        return "candump" if ext == ".log" else s
    if fmt is None and head:
        return sniff(head)
    if fmt == "gopro" and head and sniff(head) != "gopro":  # a name is not proof: MP4s start with an ftyp box
        return None
    return fmt


def parse(path: str, fmt: str, dbc_path: str | None = None, csv_mapping: dict | None = None,
          icd_rows: list[dict] | None = None) -> Iterator[Channel]:
    if csv_mapping:  # Mapping Wizard / lab template
        from .csvmap import parse_mapped

        return parse_mapped(path, csv_mapping)
    if fmt in NEEDS_DBC:
        return parse_can(path, dbc_path)
    if fmt == "mpegts":
        return parse_klv(path)
    if fmt == "ch10":  # IRIG 106 Chapter 10: 1553 + ARINC 429, decoded with the program's ICDs
        from .icd import decode

        return decode(path, icd_rows or [])
    from .maritime_parsers import parse_cnv, parse_n2k, parse_xtf

    readers = {"csv": parse_csv, "ulog": parse_ulog, "tlog": parse_tlog, "nmea": parse_nmea, "gopro": parse_gopro,
               "rasp": parse_rasp, "cnv": parse_cnv, "xtf": parse_xtf, "n2k": parse_n2k, "ros2": parse_ros2,
               "dataflash": parse_dataflash, "mat": parse_mat}
    if fmt == "tdms":
        from .tdms import parse_tdms

        return parse_tdms(path)
    if fmt in ("oem", "tle"):
        from .space import parse_oem, parse_tle

        return (parse_oem if fmt == "oem" else parse_tle)(path)
    return readers[fmt](path)


def parse_stream(path: str, fmt: str, dbc_path: str | None = None, csv_mapping: dict | None = None,
                 icd_rows: list[dict] | None = None, chunk_rows: int = 500_000,
                 meta: dict | None = None) -> Iterator[Channel]:
    """Bounded-memory streaming parser: yields Channel chunks of at most chunk_rows samples.
    ULog fills `meta` (same as metadata()) from the log it already parsed, saving a second read of the file."""
    if not csv_mapping and fmt == "csv":
        yield from parse_csv_stream(path, chunk_rows=min(chunk_rows, 200_000))
        return
    if not csv_mapping and fmt in NEEDS_DBC:
        yield from parse_can_stream(path, dbc_path, chunk_frames=min(chunk_rows, 200_000))
        return
    if not csv_mapping and fmt == "ulog":
        yield from parse_ulog_stream(path, chunk_rows=chunk_rows, meta=meta)
        return
    for ch in parse(path, fmt, dbc_path, csv_mapping, icd_rows):
        n = len(ch.v)
        if n <= chunk_rows:
            yield ch
        else:
            for i in range(0, n, chunk_rows):
                yield Channel(ch.name, ch.unit, ch.t_ns[i:i + chunk_rows], ch.v[i:i + chunk_rows])


def _rasp(path: str) -> tuple[dict, list[tuple[float, float]]]:
    """RASP .eng (static-fire thrust curve, the format of motor certification data): ';' comments, a header
    `name diameter_mm length_mm delays propellant_kg total_kg mfg`, then `t_s thrust_N` pairs from ignition."""
    head, pts = None, []
    with open(path, encoding="latin-1") as f:
        for line in f:
            line = line.split(";", 1)[0].strip()
            if not line:
                continue
            if head is None:
                head = line.split()
                if len(head) < 7:
                    raise ValueError("RASP header needs: name diameter length delays propellant_kg total_kg mfg")
                continue
            t, v = line.split()[:2]
            pts.append((float(t), float(v)))
    if not pts:
        raise ValueError("no thrust points in .eng file")
    info = {"motor": head[0], "diameter_mm": head[1], "length_mm": head[2], "delays": head[3],
            "propellant_kg": head[4], "total_kg": head[5], "manufacturer": head[6]}
    return info, pts


def parse_rasp(path: str) -> Iterator[Channel]:
    _, pts = _rasp(path)
    if pts[0][0] > 0:
        pts = [(0.0, 0.0), *pts]  # RASP curves start at ignition with zero thrust
    yield Channel("thrust", "N", np.array([round(t * 1e9) for t, _ in pts], dtype=np.int64),
                  np.array([v for _, v in pts], dtype=np.float64))


def parse_klv(path: str) -> Iterator[Channel]:
    """STANAG 4609: MISB ST 0601 metadata from the transport stream, on its own UTC time stamps."""
    from . import klv

    acc: dict[str, tuple[list, list, str]] = {}
    for ls in klv.packets(path):
        if not ls["checksum_ok"] or ls["t_us"] is None:
            continue  # a corrupted local set is not evidence
        for name, (v, unit) in ls["values"].items():
            ts, vs, _ = acc.setdefault(name, ([], [], unit))
            ts.append(ls["t_us"] * 1000)
            vs.append(v)
    if not acc:
        raise ValueError("no checksum-valid MISB ST 0601 metadata in this transport stream")
    for name, (ts, vs, unit) in acc.items():
        yield Channel(name, unit, np.asarray(ts, dtype=np.int64), np.asarray(vs, dtype=np.float64))


def parse_gopro(path: str) -> Iterator[Channel]:
    from . import gpmf

    for name, (t, v, unit) in gpmf.parse(path)["channels"].items():
        yield Channel(name, unit, (np.asarray(t) * 1e9).astype(np.int64), np.asarray(v, dtype=np.float64))


class _Acc:
    """Accumulates (t, v) per channel for record-oriented formats (MAVLink, CAN)."""

    def __init__(self):
        self.data: dict[str, tuple[list[int], list[float]]] = {}
        self.units: dict[str, str] = {}

    def add(self, name: str, unit: str, t_ns: int, v):
        if isinstance(v, bool) or not isinstance(v, int | float):
            return  # strings, arrays, enums-as-text: not plottable samples
        ts, vs = self.data.setdefault(name, ([], []))
        ts.append(t_ns)
        vs.append(float(v))
        self.units.setdefault(name, unit)

    def channels(self) -> Iterator[Channel]:
        for name, (ts, vs) in self.data.items():
            yield Channel(name, self.units[name], np.asarray(ts, dtype=np.int64), np.asarray(vs, dtype=np.float64))


_TIME_SCALE = {"s": 1e9, "ms": 1e6, "us": 1e3, "µs": 1e3, "ns": 1.0}


def _time_scale(label: str, first_cell: str) -> float:
    """ns per unit of the time column. "time [ms]" / "t_us" → by unit; a bare `timestamp` of whole numbers is PX4
    ulog2csv boot µs. ponytail: a unix-seconds integer column named exactly `timestamp` would read as µs; name it
    `time` / `time_s` (or give a unit) for that."""
    name, unit = split_unit(label)
    if unit in _TIME_SCALE:
        return _TIME_SCALE[unit]
    low = name.strip().lower()
    for suffix in ("_ms", "_us", "_ns"):
        if low.endswith(suffix):
            return _TIME_SCALE[suffix[1:]]
    return 1e3 if name.strip() == "timestamp" and first_cell.strip().isdigit() else 1e9


def _time_ns(cell: str, scale: float = 1e9) -> int:
    try:
        return round(float(cell) * scale)  # seconds (relative or unix) unless the column says otherwise
    except ValueError:
        dt = datetime.fromisoformat(cell.replace("Z", "+00:00"))
        return int(dt.timestamp()) * 1_000_000_000 + dt.microsecond * 1000


def _parse_csv_chunk_fallback(lines: list[str], start_lineno: int, ncols: int,
                              scale: float = 1e9) -> tuple[np.ndarray, list[np.ndarray]]:
    t: list[int] = []
    cols: list[list[float]] = [[] for _ in range(ncols - 1)]
    for offset, row in enumerate(csv.reader(lines)):
        if not row:
            continue
        lineno = start_lineno + offset
        try:
            t.append(_time_ns(row[0], scale))
        except ValueError:
            raise ValueError(f"line {lineno}: bad time value {row[0]!r}") from None
        for i, col in enumerate(cols):
            cell = row[i + 1].strip() if i + 1 < len(row) else ""
            try:
                col.append(float(cell) if cell else np.nan)
            except ValueError:
                col.append(np.nan)  # non-numeric cell (e.g. a mode string) — not a plottable sample
    return np.asarray(t, dtype=np.int64), [np.asarray(c, dtype=np.float64) for c in cols]


# Long format (one row per sample): ESA / NASA telemetry, InfluxDB and Kaggle exports. Columns found by name.
_LONG = ({"channel", "channel_id", "name", "parameter", "signal", "tag", "metric", "measurement", "sensor"},
         {"timestamp", "time", "datetime", "t", "ts", "time_s"}, {"value", "val", "reading"})


def _long_cols(header: list[str]) -> tuple[int, int, int] | None:
    low = [h.strip().lower() for h in header]
    idx = [next((i for i, h in enumerate(low) if h in names), None) for names in _LONG]
    return (idx[0], idx[1], idx[2]) if None not in idx and len(set(idx)) == 3 else None


def _parse_csv_long(f, cols: tuple[int, int, int], chunk_rows: int) -> Iterator[Channel]:
    """name / time / value columns -> one Channel per name per chunk, time-ordered (ponytail: groups per chunk, so
    memory stays bounded; a name's chunks are concatenated by the caller). Blank / non-numeric values are skipped."""
    from itertools import islice

    ni, ti, vi = cols
    lineno = 2
    while raw := list(islice(f, chunk_rows)):
        groups: dict[str, tuple[list[int], list[float]]] = {}
        for offset, row in enumerate(csv.reader(raw)):
            if not row:
                continue
            try:
                t = _time_ns(row[ti])
            except (ValueError, IndexError):
                cell = row[ti] if ti < len(row) else ""
                raise ValueError(f"line {lineno + offset}: bad time value {cell!r}") from None
            try:
                v = float(row[vi])
            except (ValueError, IndexError):
                continue  # not a plottable sample
            ts, vs = groups.setdefault(row[ni].strip(), ([], []))
            ts.append(t)
            vs.append(v)
        lineno += len(raw)
        for name, (ts, vs) in groups.items():
            order = np.argsort(np.asarray(ts, dtype=np.int64), kind="stable")
            yield Channel(name, "", np.asarray(ts, dtype=np.int64)[order], np.asarray(vs, dtype=np.float64)[order])


def parse_csv_stream(path: str, chunk_rows: int = 200_000) -> Iterator[Channel]:
    """Streaming CSV reader with bounded memory: yields Channel chunks of <= chunk_rows rows."""
    from itertools import islice

    with open(path, newline="", encoding="utf-8-sig") as f:
        header_line = f.readline()
        if not header_line:
            return
        header = next(csv.reader([header_line]))
        ncols = len(header)
        if ncols < 2:
            return
        if (long_cols := _long_cols(header)) is not None:
            yield from _parse_csv_long(f, long_cols, chunk_rows)
            return
        specs = [split_unit(h) for h in header[1:]]
        lineno = 2
        scale = None
        while True:
            raw_lines = list(islice(f, chunk_rows))
            if not raw_lines:
                break
            nonempty = [ln for ln in raw_lines if ln.strip()]
            if not nonempty:
                lineno += len(raw_lines)
                continue
            if scale is None:
                scale = _time_scale(header[0], next(csv.reader(nonempty[:1]))[0])
            t_ns = None
            cols_arr: list[np.ndarray] | None = None
            joined = "".join(nonempty)
            if '"' not in joined and "'" not in joined:
                try:
                    arr = np.fromstring(joined.replace(",", " "), sep=" ", dtype=np.float64)
                except ValueError:
                    arr = np.empty(0, dtype=np.float64)
                if arr.size == len(nonempty) * ncols:
                    mat = arr.reshape(len(nonempty), ncols)
                    if np.isfinite(mat[:, 0]).all():
                        t_ns = np.rint(mat[:, 0] * scale).astype(np.int64)
                        cols_arr = [mat[:, i + 1] for i in range(ncols - 1)]
            if t_ns is None or cols_arr is None:
                t_ns, cols_arr = _parse_csv_chunk_fallback(raw_lines, lineno, ncols, scale)
            for (name, unit), v in zip(specs, cols_arr, strict=True):
                ok = ~np.isnan(v)
                if ok.any():
                    yield Channel(name, unit, t_ns[ok], v[ok])
            lineno += len(raw_lines)


def parse_csv(path: str) -> Iterator[Channel]:
    """First column = time (seconds or ISO-8601). Other columns = numeric channels; blanks skipped."""
    chunks: dict[str, tuple[str, list[np.ndarray], list[np.ndarray]]] = {}
    for ch in parse_csv_stream(path):
        entry = chunks.get(ch.name)
        if entry is None:
            chunks[ch.name] = (ch.unit, [ch.t_ns], [ch.v])
        else:
            entry[1].append(ch.t_ns)
            entry[2].append(ch.v)
    for name, (unit, ts_list, vs_list) in chunks.items():
        t_ns = ts_list[0] if len(ts_list) == 1 else np.concatenate(ts_list)
        v = vs_list[0] if len(vs_list) == 1 else np.concatenate(vs_list)
        if len(ts_list) > 1 and (t_ns[1:] < t_ns[:-1]).any():  # long-format exports list segments out of order
            order = np.argsort(t_ns, kind="stable")
            t_ns, v = t_ns[order], v[order]
        yield Channel(name, unit, t_ns, v)


# PX4 uORB naming conventions → units (ULog itself carries no units).
_PX4_SUFFIX = [("_m_s2", "m/s²"), ("_m_s", "m/s"), ("_rad_s", "rad/s"), ("_rad", "rad"), ("_deg", "deg"),
               ("_mah", "mAh"), ("_wh", "Wh"), ("_hpa", "hPa"), ("_pa", "Pa"), ("_hz", "Hz"), ("_us", "µs"),
               ("_ms", "ms"), ("_v", "V"), ("_a", "A"), ("_w", "W"), ("_c", "°C"), ("_m", "m"), ("_s", "s"),
               ("_ga", "Ga"), ("_percent", "%")]
_PX4_EXACT = {"x": "m", "y": "m", "z": "m", "vx": "m/s", "vy": "m/s", "vz": "m/s", "ax": "m/s²", "ay": "m/s²",
              "az": "m/s²", "lat": "deg", "lon": "deg", "alt": "m", "alt_ellipsoid": "m", "dist_bottom": "m",
              "roll": "rad", "pitch": "rad", "yaw": "rad", "heading": "rad", "temperature": "°C", "eph": "m",
              "epv": "m", "rollspeed": "rad/s", "pitchspeed": "rad/s", "yawspeed": "rad/s", "ref_lat": "deg",
              "ref_lon": "deg", "ref_alt": "m", "gyro_rad": "rad/s", "baro_alt_meter": "m", "baro_temp_celcius": "°C",
              "delta_z": "m", "delta_vz": "m/s"}


def px4_unit(field: str) -> str:
    base = field.split("[")[0]
    if base in _PX4_EXACT:
        return _PX4_EXACT[base]
    return next((u for suf, u in _PX4_SUFFIX if base.endswith(suf)), "")


_DF_NUM = set("bBhHiIfdqQcCeELM")  # DataFlash format letters that are plain numbers (n N Z are text, a is an array)
_DF_UNITS = {"m/s/s": "m/s²", "degC": "°C", "deglatitude": "deg", "deglongitude": "deg", "degheading": "deg"}


def parse_dataflash(path: str, chunk_rows: int = 500_000) -> Iterator[Channel]:
    """ArduPilot DataFlash (.bin, what Mission Planner downloads): one channel per numeric field per message type and
    instance, named TYPE.Field (instance 0) or TYPE[n].Field (IMU[1], XKF1[1]: second sensor / EKF core). Time = the
    log's own GPS clock (absolute UTC) when it has one. Scaling from the log's FMT/MULT, units from FMTU
    (ArduPilot 3.8+)."""
    from pymavlink import DFReader

    log = DFReader.DFReader_binary(path)
    try:  # the reader memory-maps the file: release it, or Windows cannot delete the worker's temp copy
        fast = _df_fast(log)
    finally:
        log.close()
    if fast is not None:
        yield from fast
        return
    log = DFReader.DFReader_binary(path)  # fresh: the fast path's replay moved the reader's state
    try:
        yield from _df_read(log, chunk_rows)
    finally:
        log.close()


_DF_DTYPE = {"b": "i1", "B": "u1", "h": "<i2", "H": "<u2", "i": "<i4", "I": "<u4", "f": "<f4", "d": "<f8",
             "q": "<i8", "Q": "<u8", "e": "<f2"}


def _df_fast(log) -> list[Channel] | None:
    """_df_read's result, vectorised: message bodies gathered per type (redline_native, numpy fallback) and decoded
    in one go, times from the log's GPS-µs clock (the same float operations). Whatever _df_read takes from the
    reader's changing state (scale factors, units, instance field at each channel's first message) comes from
    replaying exactly the messages that change that state, plus each channel's first message, through pymavlink.
    None (-> _df_read) unless the log is clean: messages back to back, GPS-µs clock, no TimeMS-first types, no
    instance field appearing mid-log."""
    from pymavlink import DFReader

    from .ulogfast import _rs

    if type(log.clock) is not DFReader.DFReaderClock_usec:
        return None
    fmts, data, n = log.formats, log.data_map, log.data_len
    types = [t for t in range(256) if log.offsets[t]]
    if any(t not in fmts for t in types):
        return None
    offs = {t: np.asarray(log.offsets[t], np.int64) for t in types}
    offs = {t: o[o + fmts[t].len <= n] for t, o in offs.items()}  # the reader indexes a cut-short last message too
    types = [t for t in types if len(offs[t])]
    allo = np.concatenate([offs[t] for t in types])
    alll = np.concatenate([np.full(len(offs[t]), fmts[t].len) for t in types])
    o = np.argsort(allo, kind="stable")
    allo, alll = allo[o], alll[o]
    if not len(allo) or allo[0] != 0 or (allo[1:] != allo[:-1] + alll[:-1]).any():
        return None  # garbage or unknown types between messages: the reader resyncs byte by byte
    end = int(allo[-1] + alll[-1])
    tail = bytes(data[end:n])
    if any(tail[i] == log.HEAD1 and tail[i + 1] == log.HEAD2 and tail[i + 2] in fmts
           and end + i + fmts[tail[i + 2]].len <= n for i in range(len(tail) - 2)):
        return None  # a whole message hiding in the trailing bytes would still be read
    if any(fmts[t].columns[:1] == ["TimeMS"] for t in types):
        return None  # the msec rule depends on the running clock: leave it to pymavlink

    def body(t):
        oo, fmt = offs[t], fmts[t]
        if _rs is not None:
            raw = _rs.gather(data, np.ascontiguousarray(oo), 3, fmt.len - 3)
        else:
            raw = np.frombuffer(data, np.uint8)[oo[:, None] + 3 + np.arange(fmt.len - 3)].tobytes()
        names, forms, at = [], [], 0
        import struct as st

        for i, code in enumerate(re.findall(r"\d*[a-zA-Z]", fmt.msg_struct.lstrip("<"))):
            names.append(f"c{i}")
            forms.append(_DF_DTYPE.get(code, f"S{st.calcsize('<' + code)}"))
            at += st.calcsize("<" + code)
        if at != fmt.len - 3:
            return None
        return np.frombuffer(raw, np.dtype({"names": names, "formats": forms}))

    rows = {}
    for t in types:
        r = body(t)
        if r is None:
            return None
        rows[t] = r
    # replay: layout messages + first message of each (type, instance) through pymavlink, in file order
    control = [t for t in types if fmts[t].name in ("FMT", "FMTU", "UNIT", "MULT")]
    final_inst = {t: fmts[t].instance_field for t in types}
    firsts = set()
    for t in types:
        firsts.add(int(offs[t][0]))
        f = fmts[t]
        if f.instance_field is not None:
            j = f.colhash[f.instance_field]
            if f.format[j] not in "bBhHiIM":
                return None
            _, first = np.unique(rows[t][f"c{j}"], return_index=True)
            firsts.update(int(x) for x in offs[t][first])
    entries, order = {}, []
    clk_start = log.clock.timestamp
    for ofs in sorted(firsts | {int(x) for t in control for x in offs[t]}):
        log.offset = ofs
        log.remaining = n - ofs
        m = log._parse_next()
        if m is None or int(ofs) not in firsts:
            continue
        fmt = m.fmt
        if fmt.instance_field != final_inst.get(fmt.type, fmt.instance_field):
            return None
        key = fmt.name
        inst = getattr(m, fmt.instance_field) if fmt.instance_field else 0
        key = key if inst == 0 else f"{key}[{inst}]"
        if key in entries:
            continue
        skip = ("TimeUS", "TimeMS", fmt.instance_field)
        idx = [i for i, c in enumerate(fmt.format) if c in _DF_NUM and fmt.columns[i] not in skip]
        mult = np.array([fmt.msg_mults[i] or 1.0 for i in idx])
        specs = [(fmt.columns[i], _DF_UNITS.get(u := fmt.get_unit(fmt.columns[i]), u)) for i in idx]
        entries[key] = (fmt.type, inst, idx, specs, mult)
        order.append((ofs, key))
    # times: TimeUS-first types from their own column; the rest take the previous message's time
    tb, ts = log.clock.timebase, {}
    for t in types:
        if fmts[t].columns[:1] == ["TimeUS"]:
            ts[t] = tb + rows[t]["c0"].astype(np.float64) * 0.000001
    prev_cache: dict[int, float] = {}

    def prev_time(ofs: int) -> float:
        best_t, best_o = None, -1
        for t in types:
            k = int(np.searchsorted(offs[t], ofs)) - 1
            if k >= 0 and offs[t][k] > best_o:
                best_t, best_o = t, int(offs[t][k])
        if best_t is None:
            return clk_start
        if best_t in ts:
            return float(ts[best_t][int(np.searchsorted(offs[best_t], best_o))])
        if best_o not in prev_cache:
            prev_cache[best_o] = prev_time(best_o)
        return prev_cache[best_o]

    for t in types:
        if t not in ts:
            ts[t] = np.array([prev_time(int(x)) for x in offs[t]], np.float64)
    out = []
    for _ofs, key in sorted(order):
        t, inst, idx, specs, mult = entries[key]
        if not idx:
            continue
        f = fmts[t]
        sel = slice(None)
        if f.instance_field is not None:
            sel = rows[t][f"c{f.colhash[f.instance_field]}"] == inst
        t_ns = np.rint(ts[t][sel] * 1e9).astype(np.int64)
        for (col, unit), i, mu in zip(specs, idx, mult, strict=True):
            out.append(Channel(f"{key}.{col}", unit, t_ns, rows[t][f"c{i}"][sel].astype(np.float64) * mu))
    return out


def _df_read(log, chunk_rows: int) -> Iterator[Channel]:
    cols: dict[str, tuple[list[int], list[tuple[str, str]], np.ndarray, list[list[float]], list[float]]] = {}
    pending = 0
    while (m := log.recv_msg()) is not None:
        fmt = m.fmt
        key = fmt.name
        if fmt.instance_field:
            inst = getattr(m, fmt.instance_field)
            key = key if inst == 0 else f"{key}[{inst}]"
        entry = cols.get(key)
        if entry is None:
            skip = ("TimeUS", "TimeMS", fmt.instance_field)
            idx = [i for i, c in enumerate(fmt.format) if c in _DF_NUM and fmt.columns[i] not in skip]
            mult = np.array([fmt.msg_mults[i] or 1.0 for i in idx])  # scale factors from the log's own FMT/MULT
            specs = [(fmt.columns[i], _DF_UNITS.get(u := fmt.get_unit(fmt.columns[i]), u)) for i in idx]
            entry = cols[key] = (idx, specs, mult, [], [])
        idx, _, _, rows, ts = entry
        if idx:
            el = m._elements
            rows.append([el[i] for i in idx])
            ts.append(m._timestamp)
            pending += 1
        if pending >= chunk_rows:
            yield from _df_flush(cols)
            pending = 0
    yield from _df_flush(cols)


def _df_flush(cols) -> Iterator[Channel]:
    for name, (_, specs, mult, rows, ts) in cols.items():
        if not rows:
            continue
        t_ns = np.rint(np.asarray(ts, dtype=np.float64) * 1e9).astype(np.int64)
        arr = np.asarray(rows, dtype=np.float64) * mult
        for j, (col, unit) in enumerate(specs):
            yield Channel(f"{name}.{col}", unit, t_ns, arr[:, j])
        rows.clear()
        ts.clear()


def dataflash_metadata(path: str) -> dict:
    """Firmware banner, parameter-independent facts and events (MSG text, mode changes, errors)."""
    from pymavlink import DFReader

    events, info = [], {"sys_name": "ArduPilot"}
    with DFReader.DFReader_binary(path) as log:
        events = _df_events(log, events, info)
        utc = log.clock.timebase > 0  # pymavlink anchored the log to a GPS week; else times are seconds since boot
    return {"info": info, "events": events, **({"utc_offset_ns": 0} if utc else {})}


def _df_events(log, events: list, info: dict) -> list:
    while (m := log.recv_match(type=["MSG", "MODE", "ERR"])) is not None and len(events) < 500:
        t_ns = int(m._timestamp * 1e9)
        kind = m.get_type()
        if kind == "MSG":
            text = str(m.Message)
            if text.startswith("Ardu") and "ver_sw" not in info:
                info["ver_sw"], info["vehicle"] = text, text.split()[0]
            events.append({"t_ns": t_ns, "level": "INFO", "text": text[:300]})
        elif kind == "MODE":
            events.append({"t_ns": t_ns, "level": "INFO", "text": f"mode {getattr(m, 'Mode', '?')}"})
        else:
            events.append({"t_ns": t_ns, "level": "ERROR", "text": f"error subsystem {m.Subsys} code {m.ECode}"})
    return events


_MAT_TIME = ("time", "t", "Time", "T", "timestamp", "tout")
_MAT_SKIP = {"LineNo", "TimeUS", "TimeMS"}
_MAT_INST = {"I", "C", "Instance", "Inst", "IMU", "Id"}


def _mat_load(path: str) -> dict:
    from scipy.io import loadmat

    try:
        return loadmat(path, squeeze_me=False)
    except NotImplementedError:  # v7.3 = HDF5
        raise ValueError("MATLAB v7.3 (HDF5) .mat is not supported yet: save with -v7 in MATLAB") from None


def _mat_labels(m: dict, k: str) -> tuple[str, str, list[str]] | None:
    """Mission Planner's DataFlash -> .mat export: matrix X (or X_<instance>) + cell X_label of column names."""
    base, inst = k, ""
    if f"{k}_label" not in m and (mm := re.fullmatch(r"(.+)_(\d+)", k)) and f"{mm.group(1)}_label" in m:
        base, inst = mm.group(1), mm.group(2)
    lab = m.get(f"{base}_label")
    if lab is None:
        return None
    return base, inst, [str(np.asarray(x).ravel()[0]) if np.asarray(x).size else "" for x in lab.ravel()]


def parse_mat(path: str) -> Iterator[Channel]:
    """MATLAB .mat (v4-v7.2). Two shapes: Mission Planner's ArduPilot export (IMU_0 + IMU_label, TimeUS column) ->
    the same names as a .bin import (IMU.AccX, IMU[1].AccX); or workspace vectors + a `time`/`t` vector (seconds).
    ponytail: no Simulink timeseries / struct signals; add with a real file that has them."""
    m = _mat_load(path)
    num = {k: v for k, v in m.items() if not k.startswith("__") and isinstance(v, np.ndarray)
           and v.dtype.kind in "iuf" and v.ndim == 2 and v.size}
    found = False
    for k in sorted(num):
        spec = _mat_labels(m, k)
        if not spec or len(spec[2]) != num[k].shape[1] or not {"TimeUS", "TimeMS"} & set(spec[2]):
            continue
        base, inst, labels = spec
        a = num[k].astype(np.float64)
        tcol = "TimeUS" if "TimeUS" in labels else "TimeMS"
        t_ns = (a[:, labels.index(tcol)] * (1000 if tcol == "TimeUS" else 1_000_000)).astype(np.int64)
        name = base if inst in ("", "0") else f"{base}[{inst}]"
        for j, col in enumerate(labels):
            if col in _MAT_SKIP or (inst and col in _MAT_INST and (a[:, j] == int(inst)).all()):
                continue
            found = True
            yield Channel(f"{name}.{col}", "", t_ns, a[:, j])
    if found:
        return
    tname = next((k for k in _MAT_TIME if k in num and 1 in num[k].shape), None)
    if tname is None:
        raise ValueError("no time base in this .mat: expected a `time`/`t` vector (s) "
                         "or Mission Planner TimeUS columns")
    t = num.pop(tname).ravel().astype(np.float64)
    t_ns = np.rint(t * 1e9).astype(np.int64)
    for k in sorted(num):
        a = num[k]
        a = a.T if a.shape[0] != len(t) and a.shape[1] == len(t) else a
        if a.shape[0] != len(t):
            continue
        for j in range(a.shape[1]):
            yield Channel(k if a.shape[1] == 1 else f"{k}[{j}]", "", t_ns, a[:, j].astype(np.float64))


def mat_metadata(path: str) -> dict:
    m = _mat_load(path)
    out: dict = {"info": {}, "events": []}
    for msg in (m["MSG1"].ravel() if "MSG1" in m else []):  # Mission Planner export: ['MSG', TimeUS, text]
        cells = []
        for x in np.asarray(msg).ravel():
            while isinstance(x, np.ndarray) and x.size:
                x = x.ravel()[0]  # cells nest object arrays: unwrap to the scalar / string
            cells.append(x)
        try:
            t_us, text = int(cells[1]), str(cells[2])
        except (IndexError, TypeError, ValueError):
            continue
        out["events"].append({"t_ns": t_us * 1000, "level": "INFO", "text": text[:300]})
        if text.startswith("Ardu") and "ver_sw" not in out["info"]:
            out["info"].update(sys_name="ArduPilot", ver_sw=text, vehicle=text.split()[0])
    gps = next((m[k] for k in ("GPS_0", "GPS") if k in m), None)
    spec = _mat_labels(m, "GPS_0" if "GPS_0" in m else "GPS") if gps is not None else None
    if spec and {"GWk", "GMS", "TimeUS"} <= set(spec[2]):
        c = {n: spec[2].index(n) for n in ("GWk", "GMS", "TimeUS")}
        ok = gps[gps[:, c["GWk"]] > 0]
        if len(ok):  # GPS week + ms -> UTC (18 leap s since 2017), minus the boot clock at that sample
            g = ok[0].astype(np.float64)
            utc = 315964800 + g[c["GWk"]] * 604800 + g[c["GMS"]] / 1000 - 18
            out["utc_offset_ns"] = int(round(utc * 1e9 - g[c["TimeUS"]] * 1000))
    return out


def parse_ulog(path: str, meta: dict | None = None) -> Iterator[Channel]:
    """PX4 ULog: one channel per numeric field per topic instance. Time = boot-relative µs → ns."""
    from .ulogfast import read

    log = read(path)
    if meta is not None:
        meta.update(_ulog_meta(log))
    topics = log.data_list
    topics.reverse()
    while topics:  # pop: each topic's arrays are freed once its channels are handed on, not at the end of the file
        d = topics.pop()
        topic = d.name if d.multi_id == 0 else f"{d.name}_{d.multi_id}"
        t_ns = d.data["timestamp"].astype(np.int64) * 1000
        for field, values in d.data.items():
            if ("timestamp" in field or field.startswith("_padding") or values.dtype.kind not in "biuf"):
                continue  # timestamp_sample, ref_timestamp…: time bookkeeping, not signals
            yield Channel(f"{topic}.{field}", px4_unit(field), t_ns, values.astype(np.float64))
        yield from _px4_derived(d.name, topic, d.data, t_ns)


def parse_ulog_stream(path: str, chunk_rows: int = 500_000, meta: dict | None = None) -> Iterator[Channel]:
    """Streaming ULog reader: slices oversized topics into <= chunk_rows batches."""
    for ch in parse_ulog(path, meta):
        n = len(ch.v)
        if n <= chunk_rows:
            yield ch
        else:
            for i in range(0, n, chunk_rows):
                yield Channel(ch.name, ch.unit, ch.t_ns[i:i + chunk_rows], ch.v[i:i + chunk_rows])


def _euler_deg(q: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Hamilton quaternion (w, x, y, z) rows → roll, pitch, yaw in degrees (ZYX, PX4 convention)."""
    w, x, y, z = q.T
    roll = np.arctan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y))
    pitch = np.arcsin(np.clip(2 * (w * y - z * x), -1, 1))
    yaw = np.arctan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))
    return np.degrees(roll), np.degrees(pitch), np.degrees(yaw)


def _px4_derived(name: str, topic: str, data: dict, t_ns: np.ndarray) -> Iterator[Channel]:
    """The engineering views PX4 Flight Review plots: attitude and body rates in degrees, estimate vs setpoint.
    Derived from the logged signals; raw fields stay untouched next to them."""
    axes = ("roll", "pitch", "yaw")
    if name in ("vehicle_attitude", "vehicle_attitude_setpoint"):
        k = "q" if "q[0]" in data else "q_d" if "q_d[0]" in data else None
        if k:
            q = np.column_stack([data[f"{k}[{i}]"] for i in range(4)]).astype(np.float64)
            for a, v in zip(axes, _euler_deg(q), strict=True):
                yield Channel(f"{topic}.{a}_deg", "deg", t_ns, v)
        elif "roll_body" in data:  # older PX4 setpoints are Euler already (rad)
            for a in axes:
                yield Channel(f"{topic}.{a}_deg", "deg", t_ns, np.degrees(data[f"{a}_body"].astype(np.float64)))
    elif name == "vehicle_angular_velocity" and "xyz[0]" in data:
        for i, a in enumerate(axes):
            yield Channel(f"{topic}.{a}_rate_deg", "deg/s", t_ns, np.degrees(data[f"xyz[{i}]"].astype(np.float64)))
    elif name == "vehicle_rates_setpoint" and "roll" in data:
        for a in axes:
            yield Channel(f"{topic}.{a}_rate_deg", "deg/s", t_ns, np.degrees(data[a].astype(np.float64)))


NO_DATE = __import__("datetime").date(1970, 1, 1)


def parse_nmea(path: str) -> Iterator[Channel]:
    """NMEA 0183 text (GPS, heading, depth, wind, water temp, transducers) + AIS. Time from the sentences themselves."""
    from .nmea import Parser, first_date

    with open(path, encoding="ascii", errors="replace") as f:
        lines = f.readlines()
    # no RMC/ZDA date anywhere: times of day are still real; anchor them on 1970-01-01 and claim no absolute start
    p, acc = Parser(first_date(lines) or NO_DATE), _Acc()
    for line in lines:
        for name, unit, t, v in p.feed(line):
            acc.add(name, unit, t, v)
    if not acc.data:
        raise ValueError(f"no timed NMEA samples ({p.untimed} untimed, {p.bad} bad checksums): the file needs "
                         "RMC/GGA/GLL/ZDA times or NMEA 4.0 tag blocks")
    return acc.channels()


def _nmea_meta(path: str) -> dict:
    from .nmea import Parser, first_date

    with open(path, encoding="ascii", errors="replace") as f:
        lines = f.readlines()
    day = first_date(lines)
    p = Parser(day or NO_DATE)
    for line in lines:
        p.feed(line)
    meta = {"nmea": {"sentences": p.counts, "bad_checksum": p.bad, "untimed": p.untimed, "date_known": bool(day)},
            "vessels": {str(k): v for k, v in p.vessels.items()}}
    if day:
        meta["utc_offset_ns"] = 0  # NMEA times are UTC already
    return meta


def _csv_meta(path: str) -> dict:
    """Times written with a zone ('2022-06-01T23:42:54Z', '+05:30') are wall-clock: the run has a UTC start. Seconds
    or zone-less datetimes may be since boot or local time, so nothing is claimed."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(itertools.islice(csv.reader(f), 2))
    if len(rows) < 2:
        return {}
    long = _long_cols(rows[0])
    cell = rows[1][long[1] if long else 0].strip() if rows[1] else ""
    try:
        float(cell)
        return {}
    except ValueError:
        pass
    try:
        zoned = datetime.fromisoformat(cell.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return {}
    return {"utc_offset_ns": 0} if zoned else {}


def metadata(path: str, fmt: str, csv_mapping: dict | None = None) -> dict:
    """Vehicle/firmware info, logged events (warnings, errors, mode changes) and UTC offset when known."""
    if csv_mapping:  # wizard-mapped datetimes are converted to UTC epoch at parse time
        return {"utc_offset_ns": 0} if csv_mapping.get("time_format") == "datetime" else {}
    if fmt == "csv":
        return _csv_meta(path)
    if fmt == "nmea":
        return _nmea_meta(path)
    if fmt == "cnv":
        from .maritime_parsers import cnv_metadata

        return cnv_metadata(path)
    if fmt == "xtf":
        from .maritime_parsers import xtf_metadata

        return xtf_metadata(path)
    if fmt == "n2k":
        from .maritime_parsers import n2k_metadata

        return n2k_metadata(path)
    if fmt == "rasp":
        return {"info": _rasp(path)[0], "events": []}
    if fmt == "ros2":
        return ros2_metadata(path)
    if fmt == "dataflash":
        return dataflash_metadata(path)
    if fmt == "mat":
        return mat_metadata(path)
    if fmt == "tdms":
        from .tdms import tdms_metadata

        return tdms_metadata(path)
    if fmt in ("oem", "tle"):
        from .space import space_metadata

        return space_metadata(path, fmt)
    if fmt == "mpegts":
        from . import klv

        sets = list(klv.packets(path))
        text = next((s["text"] for s in sets if s["text"]), {})
        issues = sorted({i for s in sets for i in s["issues"]})
        bad = sum(not s["checksum_ok"] for s in sets)
        return {"info": {k: v[:120] for k, v in text.items()}, "events": [], "utc_offset_ns": 0,
                "klv": {"local_sets": len(sets), "bad_checksum": bad, "issues": issues,
                        "stream_types": [hex(t) for t in klv.stream_types(path)],
                        "video_offset_s": klv.video_offset(path)}}
    if fmt == "ch10":
        from .icd import metadata as ch10_meta

        return ch10_meta(path)
    if fmt == "gopro":  # the MP4 is also the run's video: telemetry t=0 is the first video frame
        from . import gpmf

        g = gpmf.parse(path)
        meta = {"info": {"device": g["device"]} if g["device"] else {}, "events": []}
        if g["utc_start"]:
            meta["utc_offset_ns"] = int(g["utc_start"].timestamp() * 1e9)
        return meta
    if fmt != "ulog":
        return {}
    from .ulogfast import read

    return _ulog_meta(read(path, ["vehicle_gps_position", "sensor_gps"]))  # header, params, messages always read


def _ulog_meta(log) -> dict:
    keep = ("sys_name", "ver_hw", "ver_hw_subtype", "ver_sw", "ver_sw_branch", "ver_sw_release", "sys_os_name",
            "sys_os_ver", "sys_uuid", "sys_mcu", "sys_toolchain", "sys_airframe")
    info = {k: str(v) for k, v in log.msg_info_dict.items() if k in keep}
    msgs = list(log.logged_messages)
    for tagged in getattr(log, "logged_messages_tagged", {}).values():
        msgs.extend(tagged)
    events = sorted(({"t_ns": int(m.timestamp) * 1000, "level": m.log_level_str(), "text": m.message.strip()}
                     for m in msgs), key=lambda e: e["t_ns"])[:500]
    num = (lambda v: v if isinstance(v, int) else round(float(v), 7))  # noqa: E731  float32 noise off, ints exact
    meta = {"info": info, "events": events, "params": len(log.initial_parameters),
            "parameters": {k: num(v) for k, v in log.initial_parameters.items()},  # config tracker: full set at boot
            "param_changes": [{"t_ns": int(t) * 1000, "name": n, "value": num(v)}
                              for t, n, v in log.changed_parameters][:2000]}
    for d in log.data_list:  # GPS gives wall-clock → absolute start time of the log
        u = d.data.get("time_utc_usec") if d.name in ("vehicle_gps_position", "sensor_gps") else None
        if u is not None and (u > 0).any():
            i = int(np.flatnonzero(u > 0)[0])
            meta["utc_offset_ns"] = int(u[i]) * 1000 - int(d.data["timestamp"][i]) * 1000
            break
    return meta


def parse_tlog(path: str) -> Iterator[Channel]:
    """MAVLink .tlog (QGC/MAVProxy): wall-clock µs per packet. Channel = MESSAGE.field (sysN. prefix if not sys 1).
    Each frame is decoded with its own protocol: MAVLink 1 frames carry no extension fields, MAVLink 2 frames do.
    (pymavlink alone picks one protocol from the first frame: a log that starts in v1 and switches lost every v2
    frame.) Clean files decode in Rust; anything needing repair goes through pymavlink's resyncing reader."""
    from pymavlink import mavutil

    if (fast := _tlog_fast(path, mavutil)) is not None:
        return fast
    if "MAVLINK20" not in os.environ:  # the MAVLink 2 module reads both protocols; pymavlink would switch anyway
        os.environ["MAVLINK20"] = "1"
        mavutil.set_dialect(mavutil.current_dialect)
    v1_fields = _mav_tables(mavutil)[2]
    log, acc = mavutil.mavlink_connection(path, robust_parsing=True), _Acc()
    try:
        while (m := log.recv_match()) is not None:
            kind = m.get_type()
            if kind == "BAD_DATA":
                continue
            prefix = "" if m.get_srcSystem() == 1 else f"sys{m.get_srcSystem()}."
            t_ns = round(m._timestamp * 1e9)
            units = getattr(m, "fieldunits_by_name", {})
            fields = m.get_fieldnames()
            if m.get_msgbuf()[0] == 0xFE:  # MAVLink 1 frame: extension fields were not sent (they read as 0)
                fields = fields[:v1_fields.get(m.get_msgId(), len(fields))]
            for field in fields:
                acc.add(f"{prefix}{kind}.{field}", units.get(field) or "", t_ns, getattr(m, field))
    finally:
        log.close()  # pymavlink keeps the file open otherwise (leaks an fd; blocks temp cleanup on Windows)
    return acc.channels()


_MAV: dict[str, tuple] = {}


def _mav_tables(mavutil) -> tuple[dict, dict, dict, dict]:
    """From pymavlink's generated dialect modules: Rust layouts for MAVLink 1 and 2 frames (per msgid: crc_extra,
    payload size, numeric scalar fields as (offset, struct code, channel number)), v1 field counts (v1 fields are a
    prefix of v2's), and per msgid (name, [(field, unit)]) for the channel numbers, in pymavlink's field order."""
    dialect = mavutil.current_dialect
    if dialect not in _MAV:
        import importlib
        import struct as st

        mods = [importlib.import_module(f"pymavlink.dialects.{v}.{dialect}") for v in ("v10", "v20")]
        names, layouts = {}, ({}, {})
        for msgid, cls in mods[1].mavlink_map.items():
            numeric = [f for f, t in zip(cls.fieldnames, cls.fieldtypes, strict=True)
                       if t in ("int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t", "int64_t",
                                "uint64_t", "float", "double", "uint8_t_mavlink_version")]
            names[msgid] = (cls.msgname, [(f, getattr(cls, "fieldunits_by_name", {}).get(f) or "") for f in numeric])
        for mod, out in zip(mods, layouts, strict=True):
            for msgid, cls in mod.mavlink_map.items():
                items = re.findall(r"(\d*)([a-zA-Z])", cls.unpacker.format.lstrip("<"))
                off, where = 0, {}
                for fname, (count, code), alen in zip(cls.ordered_fieldnames, items, cls.array_lengths, strict=True):
                    if not alen and code in "bBhHiIqQfd":  # arrays (lists) and chars (text) are not samples
                        where[fname] = (off, ord(code))
                    off += int(count or 1) * st.calcsize("<" + code)
                chans = [f for f, _u in names[msgid][1]]
                out[msgid] = (cls.crc_extra, cls.unpacker.size,
                              [(*where[f], chans.index(f)) for f in cls.fieldnames if f in where and f in chans])
        v1_fields = {k: len(c.fieldnames) for k, c in mods[0].mavlink_map.items()}
        _MAV[dialect] = (*layouts, v1_fields, names)
    return _MAV[dialect]


def _tlog_fast(path: str, mavutil) -> list[Channel] | None:
    """parse_tlog's result for a clean tlog, decoded by redline_native; None when Rust is absent or the file has
    anything pymavlink would have to resync (bad CRC, unknown message, signing, garbage between frames)."""
    from .ulogfast import _rs

    if _rs is None:
        return None
    v1, v2, _n, names = _mav_tables(mavutil)
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        chans = _rs.tlog_decode(buf, v1, v2)
    if chans is None:
        return None
    out = []
    for sys_id, msgid, fid, t, v in chans:
        kind, (field, unit) = names[msgid][0], names[msgid][1][fid]
        prefix = "" if sys_id == 1 else f"sys{sys_id}."
        out.append(Channel(f"{prefix}{kind}.{field}", unit, np.frombuffer(t, np.int64).copy(),
                           np.frombuffer(v, np.float64).copy()))
    return out


# ROS 2 bags (.mcap / .db3): every numeric field of every message → "<topic>.<field.path>"
ROS_BLOBS = {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage", "sensor_msgs/msg/PointCloud2",
             "nav_msgs/msg/OccupancyGrid", "map_msgs/msg/OccupancyGridUpdate", "nav2_msgs/msg/Costmap"}  # not signals
# REP 103: ROS messages carry SI units by convention; the field path says which quantity it is
ROS_UNITS = (("latitude", "deg"), ("longitude", "deg"), ("altitude", "m"), ("linear_acceleration", "m/s^2"),
             ("angular_velocity", "rad/s"), ("twist.linear", "m/s"), ("twist.angular", "rad/s"),
             ("pose.position", "m"), ("velocity", "m/s"), ("temperature", "degC"), ("fluid_pressure", "Pa"),
             ("voltage", "V"), ("_deg", "deg"))
_ROS_FIELDS: dict[type, list[str]] = {}


def _ros_flat(m, path: str, t_ns: int, acc: "_Acc", quats: set[str]):
    names = _ROS_FIELDS.get(type(m))
    if names is None:  # constants are UPPER_CASE by ROS rule; header = frame id + the time we already use
        names = _ROS_FIELDS[type(m)] = [f.name for f in dataclasses.fields(m)
                                        if not (f.name.isupper() or f.name.startswith("__") or f.name == "header")]
    kind = m.__msgtype__
    if kind in ("builtin_interfaces/msg/Time", "builtin_interfaces/msg/Duration"):
        acc.add(path, "s", t_ns, m.sec + m.nanosec * 1e-9)
        return
    if kind == "geometry_msgs/msg/Quaternion":
        quats.add(path)
    for n in names:
        v, p = getattr(m, n), f"{path}.{n}"
        if hasattr(v, "__msgtype__"):
            _ros_flat(v, p, t_ns, acc, quats)
        elif isinstance(v, np.ndarray):
            if v.dtype.kind in "biuf" and v.size <= 9:  # 3x3 covariances, small fixed vectors; not 6x6 or blobs
                for i, x in enumerate(v.tolist()):
                    acc.add(f"{p}[{i}]", "", t_ns, x)
        elif isinstance(v, bool | int | float):
            acc.add(p, next((u for k, u in ROS_UNITS if k in p), ""), t_ns, int(v) if isinstance(v, bool) else v)


class _RosAcc:
    """_ros_flat's channels, built a batch of one topic's messages at a time: the field plan (which paths are
    numbers, nested messages, small arrays, times) is fixed per message type, so each leaf is pulled for the whole
    batch with one attrgetter pass. Array sizes, bool rules, units and first-seen channel order stay _ros_flat's."""

    def __init__(self):
        self.plans: dict[tuple[type, str], list] = {}
        self.data: dict[str, list] = {}  # name -> [unit, first (gi, leaf, elem), [(gi, t, v) chunks]]

    def _plan(self, m, path: str, quats: set[str]) -> list:
        key = (type(m), path)
        if key not in self.plans:
            leaves: list = []

            def walk(x, p: str, attr: str):
                kind = x.__msgtype__
                if kind in ("builtin_interfaces/msg/Time", "builtin_interfaces/msg/Duration"):
                    leaves.append(("time", p, attr))
                    return
                if kind == "geometry_msgs/msg/Quaternion":
                    leaves.append(("quat", p, attr))
                names = _ROS_FIELDS.get(type(x))
                if names is None:
                    names = _ROS_FIELDS[type(x)] = [f.name for f in dataclasses.fields(x) if not (
                        f.name.isupper() or f.name.startswith("__") or f.name == "header")]
                for n in names:
                    v, q, a = getattr(x, n), f"{p}.{n}", f"{attr}.{n}" if attr else n
                    if hasattr(v, "__msgtype__"):
                        walk(v, q, a)
                    elif isinstance(v, np.ndarray):
                        if v.dtype.kind in "iuf":  # bool arrays: _Acc drops bools
                            leaves.append(("array", q, a))
                    elif isinstance(v, bool | int | float):
                        leaves.append(("scalar", q, a))

            walk(m, path, "")
            self.plans[key] = leaves
        return self.plans[key]

    def _add(self, name: str, unit: str, first: tuple, gi, t, v):
        e = self.data.setdefault(name, [unit, first, []])
        e[1] = min(e[1], first)
        e[2].append((gi, t, v))

    def flush(self, topic: str, gis: list, ts: list, msgs: list, quats: set[str]):
        import operator

        gi, t = np.asarray(gis, np.int64), np.asarray(ts, np.int64)
        for pos, (kind, p, attr) in enumerate(self._plan(msgs[0], topic, quats)):
            get = operator.attrgetter(attr) if attr else (lambda x: x)
            if kind == "quat":
                quats.add(p)
            elif kind == "time":
                vals = np.array([x.sec + x.nanosec * 1e-9 for x in map(get, msgs)], np.float64)
                self._add(p, "s", (int(gi[0]), pos, 0), gi, t, vals)
            elif kind == "scalar":
                unit = next((u for k, u in ROS_UNITS if k in p), "")
                self._add(p, unit, (int(gi[0]), pos, 0), gi, t, np.array([float(x) for x in map(get, msgs)]))
            else:  # small numeric arrays (3x3 covariances, short vectors): one channel per element
                arrs = list(map(get, msgs))
                sizes = np.array([a.size for a in arrs])
                ok = sizes <= 9
                for i in range(int(sizes[ok].max(initial=0))):
                    sel = np.flatnonzero(ok & (sizes > i))
                    vals = np.array([float(arrs[j].flat[i]) for j in sel], np.float64)
                    self._add(f"{p}[{i}]", "", (int(gi[sel[0]]), pos, i), gi[sel], t[sel], vals)

    def channels(self) -> Iterator[Channel]:
        for name, (unit, _first, chunks) in sorted(self.data.items(), key=lambda kv: kv[1][1]):
            gi = np.concatenate([c[0] for c in chunks])
            t = np.concatenate([c[1] for c in chunks])
            v = np.concatenate([c[2] for c in chunks])
            if len(chunks) > 1 and (np.diff(gi) < 0).any():  # same topic from two connections: message order
                o = np.argsort(gi, kind="stable")
                t, v = t[o], v[o]
            yield Channel(name, unit, t, v)


def parse_ros2(path: str) -> Iterator[Channel]:
    """ROS 2 bag, MCAP or SQLite3 (single file). Message types come from the bag's own schemas (custom ones too)
    or the built-in ROS 2 set. Time = header.stamp (sensor time) when the message has one, else the record time.
    Quaternions also get roll/pitch/yaw in degrees beside the raw x/y/z/w."""
    from rosbags.highlevel import AnyReader

    quats: set[str] = set()
    acc = _RosAcc()
    with AnyReader([Path(path)]) as r:
        conns = [c for c in r.connections if c.msgtype not in ROS_BLOBS and c.msgtype in r.typestore.fielddefs]
        batches: dict[int, tuple] = {}
        for gi, (c, t, raw) in enumerate(r.messages(connections=conns) if conns else ()):  # [] = every topic
            m = r.deserialize(raw, c.msgtype)
            s = getattr(getattr(m, "header", None), "stamp", None)
            b = batches.setdefault(c.id, (c.topic, [], [], []))
            b[1].append(gi)
            b[2].append(s.sec * 1_000_000_000 + s.nanosec if s is not None and s.sec > 0 else t)
            b[3].append(m)
            if len(b[3]) >= 20_000:  # bounded memory: flatten this topic's batch
                acc.flush(*batches.pop(c.id), quats)
        for b in batches.values():
            acc.flush(*b, quats)
    chans = {c.name: c for c in acc.channels()}
    yield from chans.values()
    for q in sorted(quats):
        parts = [chans.get(f"{q}.{k}") for k in "wxyz"]
        if all(parts) and len({len(p.v) for p in parts}) == 1:
            for a, v in zip(("roll", "pitch", "yaw"), _euler_deg(np.column_stack([p.v for p in parts])), strict=True):
                yield Channel(f"{q}.{a}_deg", "deg", parts[0].t_ns, v)


def ros2_metadata(path: str) -> dict:
    """Bag facts + events: /rosout log lines and std_msgs/String topics (status / error text)."""
    from rosbags.highlevel import AnyReader

    levels = {10: "DEBUG", 20: "INFO", 30: "WARNING", 40: "ERROR", 50: "CRITICAL"}
    events, last = [], {}
    with AnyReader([Path(path)]) as r:
        text = [c for c in r.connections if c.msgtype in ("rcl_interfaces/msg/Log", "std_msgs/msg/String")]
        for c, t, raw in r.messages(connections=text) if text else ():  # [] would mean "every topic"
            m = r.deserialize(raw, c.msgtype)
            if c.msgtype == "std_msgs/msg/String":
                if last.get(c.topic) != m.data:  # status topics repeat every cycle: keep the changes
                    last[c.topic] = m.data
                    events.append({"t_ns": t, "level": "INFO", "text": f"{c.topic}: {m.data}"[:300]})
            else:
                events.append({"t_ns": t, "level": levels.get(m.level, "INFO"), "text": f"[{m.name}] {m.msg}"[:300]})
            if len(events) >= 500:
                break
        info = {"storage": "mcap" if path.endswith(".mcap") else "sqlite3", "topics": str(len(r.connections)),
                "messages": str(r.message_count), "duration_s": f"{r.duration / 1e9:.1f}"}
        epoch = r.start_time > 10**17  # Unix-epoch ROS time (not sim time from 0): already UTC
    return {"info": info, "events": events, **({"utc_offset_ns": 0} if epoch else {})}


def parse_can_stream(path: str, dbc_path: str | None, chunk_frames: int = 200_000) -> Iterator[Channel]:
    """Bounded-memory CAN decoder: flushes decoded channel batches every chunk_frames."""
    import can
    import cantools

    if not dbc_path:
        raise ValueError("CAN logs need a DBC file to decode signals")
    db, acc = cantools.database.load_file(dbc_path), _Acc()
    by_id = {m.frame_id: m for m in db.messages}
    by_pgn = {j1939_pgn(m.frame_id): m for m in db.messages if m.is_extended_frame}
    first_sa: dict[str, int] = {}
    decoded = 0
    with _can_frames(path, can) as frames:
        for ts, fid, ext, data in frames:
            # exact ID first; J1939 DBCs (SAE/CSS) define a PGN and must match any priority / source address
            msg = by_id.get(fid) or (by_pgn.get(j1939_pgn(fid)) if ext else None)
            if msg is None:
                continue
            try:
                raw = msg.decode(data, decode_choices=False, scaling=False)
            except (ValueError, cantools.database.DecodeError):
                continue  # wrong length / malformed
            j1939 = ext and fid not in by_id
            name = msg.name
            if j1939:  # same PGN from a second ECU → its own channels
                sa = fid & 0xFF
                if first_sa.setdefault(msg.name, sa) != sa:
                    name = f"{msg.name}_sa{sa}"
            t_ns = round(ts * 1e9)
            for sig_name, r in raw.items():
                sig = msg.get_signal_by_name(sig_name)
                if j1939 and sig.length >= 8 and r >= 0xFE << (sig.length - 8):
                    continue  # J1939: 0xFE.. = error indicator, 0xFF.. = not available; never a measurement
                acc.add(f"{name}.{sig_name}", sig.unit or "", t_ns, r * sig.scale + sig.offset)
            decoded += 1
            if chunk_frames and decoded >= chunk_frames:
                yield from acc.channels()
                acc.data.clear()
                decoded = 0
    if acc.data:
        yield from acc.channels()


class _can_frames:
    """(timestamp, id, extended, data) of each data frame (error and remote frames dropped). candump -l text is
    parsed by redline_native exactly as python-can reads it (the reader was 2/3 of a CAN import); anything else, or
    a line python-can would read differently, goes through python-can."""

    def __init__(self, path: str, can):
        self.path, self.can, self.reader = path, can, None

    def __enter__(self):
        from .ulogfast import _rs

        if _rs is not None and self.path.lower().endswith(".log"):
            with open(self.path, "rb") as f:
                got = _rs.candump_frames(f.read())
            if got is not None:
                t, ids, ext, data, end = got
                end = np.frombuffer(end, np.int64).tolist()
                start = [0, *end[:-1]]
                return zip(np.frombuffer(t, np.float64).tolist(), np.frombuffer(ids, np.int64).tolist(),
                           [bool(x) for x in ext], [bytearray(data[a:b]) for a, b in zip(start, end, strict=True)],
                           strict=True)
        self.reader = self.can.LogReader(self.path)
        return ((m.timestamp, m.arbitration_id, m.is_extended_id, m.data) for m in self.reader.__enter__()
                if not (m.is_error_frame or m.is_remote_frame))

    def __exit__(self, *exc):
        if self.reader is not None:
            self.reader.__exit__(*exc)


def parse_can(path: str, dbc_path: str | None) -> Iterator[Channel]:
    """CAN log (candump -l .log or Vector .blf) decoded with a DBC. Channel = Message.Signal, unit from DBC."""
    return parse_can_stream(path, dbc_path, chunk_frames=0)


def j1939_pgn(can_id: int) -> int:
    """29-bit J1939 ID → PGN. PDU1 (PF < 240) is peer-to-peer: the PS byte is a destination, not part of the PGN."""
    pgn = (can_id >> 8) & 0x3FFFF
    return pgn & 0x3FF00 if (pgn >> 8) & 0xFF < 240 else pgn
