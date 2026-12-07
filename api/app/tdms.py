"""NI TDMS (LabVIEW, NI-DAQmx, VeriStand, FlexLogger…): what most NI-based range and static fire DAQs write.

Reader written from NI's published format ("TDMS File Format Internal Structure"): segments with a 28-byte lead-in,
metadata (object list + properties), raw data (contiguous, interleaved or big-endian) and NI-DAQmx raw data with
format-changing scalers. Time comes from NI's waveform properties (wf_start_time + wf_increment); a group without them
uses its own timestamp channel, else the "(N Hz)" rate in the group name that LabVIEW loggers write, else the sample
index (1 s steps, flagged in the run's events).
"""

import mmap
import re
import struct
from collections.abc import Iterator

import numpy as np

from .parsers import Channel

LEAD = b"TDSm"
META, NEWOBJ, RAW, INTERLEAVED, BIGENDIAN, DAQMX = 1 << 1, 1 << 2, 1 << 3, 1 << 5, 1 << 6, 1 << 7
NO_DATA, SAME_INDEX = 0xFFFFFFFF, 0x00000000
DAQMX_FORMAT, DAQMX_DIGITAL = 0x00001269, 0x0000126A
EPOCH_1904 = -2082844800  # LabVIEW timestamps count seconds from 1904-01-01 UTC
NUMERIC = {1: "i1", 2: "i2", 3: "i4", 4: "i8", 5: "u1", 6: "u2", 7: "u4", 8: "u8", 9: "f4", 10: "f8",
           0x19: "f4", 0x1A: "f8", 0x21: "u1"}  # 0x19/0x1A: float with unit, 0x21: boolean
TIMESTAMP, STRING = 0x44, 0x20
DAQMX_TYPES = {0: "u1", 1: "i1", 2: "u2", 3: "i2", 4: "u4", 5: "i4", 6: "u8", 7: "i8", 8: "f4", 9: "f8"}
_RATE = re.compile(r"\(?\s*([\d.]+)\s*Hz\s*\)?", re.I)


def looks_like_tdms(head: bytes) -> bool:
    return head[:4] == LEAD


class _Obj:
    __slots__ = ("path", "props", "index", "parts")

    def __init__(self, path: str):
        self.path, self.props, self.index, self.parts = path, {}, None, []


class _Reader:
    def __init__(self, buf):
        self.b, self.o, self.e = buf, 0, "<"

    def u32(self) -> int:
        v = struct.unpack_from(self.e + "I", self.b, self.o)[0]
        self.o += 4
        return v

    def u64(self) -> int:
        v = struct.unpack_from(self.e + "Q", self.b, self.o)[0]
        self.o += 8
        return v

    def u8(self) -> int:
        self.o += 1
        return self.b[self.o - 1]

    def string(self) -> str:
        n = self.u32()
        self.o += n
        return bytes(self.b[self.o - n:self.o]).decode("utf-8", "replace")

    def value(self, dtype: int):
        if dtype == STRING:
            return self.string()
        if dtype == TIMESTAMP:
            frac, sec = struct.unpack_from(self.e + "Qq", self.b, self.o)
            self.o += 16
            return (sec + EPOCH_1904) * 1_000_000_000 + (frac * 1_000_000_000 >> 64)  # epoch ns
        code = NUMERIC.get(dtype)
        if code is None:
            raise ValueError(f"TDMS property type 0x{dtype:x} not supported")
        dt = np.dtype(self.e + code)
        v = np.frombuffer(self.b, dt, 1, self.o)[0]
        self.o += dt.itemsize
        return v.item()


def _read_index(r: _Reader, head: int):
    if head in (DAQMX_FORMAT, DAQMX_DIGITAL):
        r.u32()  # data type: 0xFFFFFFFF for DAQmx raw
        r.u32()  # dimension
        n = r.u64()
        scalers = []
        for _ in range(r.u32()):
            dtype, buf, offset = r.u32(), r.u32(), r.u32()
            r.u8() if head == DAQMX_DIGITAL else r.u32()  # sample format bitmap
            scalers.append((dtype, buf, offset, r.u32(), head == DAQMX_DIGITAL))
        widths = [r.u32() for _ in range(r.u32())]
        return {"daqmx": True, "n": n, "scalers": scalers, "widths": widths}
    dtype, _dim, n = r.u32(), r.u32(), r.u64()
    if dtype == STRING:
        r.u64()  # total size in bytes
    return {"daqmx": False, "dtype": dtype, "n": n}


def _values(buf, o: int, idx: dict, endian: str, count: int) -> tuple[np.ndarray, int]:
    if idx["dtype"] == TIMESTAMP:
        raw = np.frombuffer(buf, np.dtype([("f", endian + "u8"), ("s", endian + "i8")]), count, o)
        ns = (raw["s"] + EPOCH_1904) * 1_000_000_000 + (raw["f"] >> 34).astype(np.int64) * 1_000_000_000 // (1 << 30)
        return ns, o + 16 * count
    dt = np.dtype(endian + NUMERIC[idx["dtype"]])
    return np.frombuffer(buf, dt, count, o), o + dt.itemsize * count


def _size(idx: dict) -> int:
    if idx["daqmx"]:
        return 0  # DAQmx chunks are sized from the raw buffer widths
    if idx["dtype"] == TIMESTAMP:
        return 16
    return np.dtype(NUMERIC[idx["dtype"]]).itemsize


def _segments(buf, objs: dict[str, _Obj]):
    """Walk every segment; append each object's raw values (or DAQmx raw bytes per scaler) to obj.parts."""
    active: list[_Obj] = []
    pos, size = 0, len(buf)
    while pos + 28 <= size:
        if bytes(buf[pos:pos + 4]) != LEAD:
            raise ValueError(f"not a TDMS segment at byte {pos}")
        toc, _ver, nxt, raw_off = struct.unpack_from("<IIQQ", buf, pos + 4)
        end = size if nxt == 0xFFFFFFFFFFFFFFFF else min(size, pos + 28 + nxt)  # last segment may be cut short
        r = _Reader(buf)
        r.e, r.o = (">" if toc & BIGENDIAN else "<"), pos + 28
        if toc & META:
            if toc & NEWOBJ:
                active = []
            for _ in range(r.u32()):
                path, head = r.string(), r.u32()
                o = objs.setdefault(path, _Obj(path))
                if head == NO_DATA:
                    if o in active:
                        active.remove(o)
                elif head != SAME_INDEX:
                    o.index = _read_index(r, head)
                if head != NO_DATA and o not in active:
                    active.append(o)
                for _ in range(r.u32()):
                    name, dtype = r.string(), r.u32()
                    o.props[name] = r.value(dtype)
        if toc & RAW and active:
            _raw(buf, pos + 28 + raw_off, end, active, toc, r.e)
        if nxt == 0xFFFFFFFFFFFFFFFF:
            break
        pos += 28 + nxt


def _raw(buf, o: int, end: int, active: list[_Obj], toc: int, endian: str):
    data = [a for a in active if a.index and a.index["n"]]
    if not data:
        return
    if any(a.index["daqmx"] for a in data):  # all channels of a DAQmx task share the raw buffers
        widths, n = data[0].index["widths"], data[0].index["n"]
        chunk = sum(widths) * n
        while chunk and o < end:
            m = n if o + chunk <= end else (end - o) // sum(widths)  # cut-short last chunk: the samples it holds
            bufs, p = [], o
            for w in widths:
                bufs.append((p, w))
                p += w * m
            for a in data:
                a.parts.append((bufs, m))
            if m < n:
                break
            o += chunk
        return
    if any(a.index["dtype"] == STRING for a in data):
        return  # ponytail: text channels (rare in DAQ logs) are skipped, not decoded
    if toc & INTERLEAVED:
        n = data[0].index["n"]
        rec = np.dtype([(str(i), np.dtype(endian + NUMERIC[a.index["dtype"]])) for i, a in enumerate(data)])
        count = min(n, (end - o) // rec.itemsize)
        arr = np.frombuffer(buf, rec, count, o)
        for i, a in enumerate(data):
            a.parts.append(arr[str(i)].copy())
        return
    chunk = sum(a.index["n"] * _size(a.index) for a in data)
    while chunk and o < end:
        # a cut-short last chunk (logger stopped mid-write) holds the same number of values of each channel
        n_cut = None if o + chunk <= end else (end - o) // sum(_size(a.index) for a in data)
        for a in data:
            v, o = _values(buf, o, a.index, endian, a.index["n"] if n_cut is None else min(n_cut, a.index["n"]))
            a.parts.append(v.copy())
        if n_cut is not None:
            break


def _daqmx_values(buf, o: _Obj) -> np.ndarray:
    """Raw DAQmx samples of this channel (its first scaler), scaled by the NI_Scale chain in its properties."""
    dtype, bi, offset, _scale_id, digital = o.index["scalers"][0]
    out = []
    for bufs, n in o.parts:
        start, width = bufs[bi]
        fmt = "<" + DAQMX_TYPES.get(dtype, "u1")
        rec = np.dtype({"names": ["v"], "formats": [fmt], "offsets": [0 if digital else offset], "itemsize": width})
        v = np.frombuffer(buf, rec, n, start)["v"]
        out.append(((v >> offset) & 1) if digital else v)
    return _scale(np.concatenate(out).astype(np.float64) if out else np.zeros(0), o.props)


def _scale(raw: np.ndarray, p: dict) -> np.ndarray:
    """NI_Scale[k]: each reads raw data or an earlier scale (Input_Source); the last one is the engineering value."""
    n = int(p.get("NI_Number_Of_Scales", 0))
    if not n or p.get("NI_Scaling_Status") == "scaled":
        return raw

    def at(k: int) -> np.ndarray:
        s = f"NI_Scale[{k}]_"
        kind = p.get(s + "Scale_Type")
        src = int(p.get(s + "Linear_Input_Source", p.get(s + "Polynomial_Input_Source", -1)))
        x = raw if not 0 <= src < k or f"NI_Scale[{src}]_Scale_Type" not in p else at(src)
        if kind == "Linear":
            return x * float(p[s + "Linear_Slope"]) + float(p.get(s + "Linear_Y_Intercept", 0.0))
        if kind == "Polynomial":
            m = int(p[s + "Polynomial_Coefficients_Size"])
            coef = [float(p[f"{s}Polynomial_Coefficients[{j}]"]) for j in range(m)]
            return np.polynomial.polynomial.polyval(x, coef)
        raise ValueError(f"NI scale type {kind!r} not supported")

    return at(n - 1)


def _name(path: str) -> tuple[str, str]:
    parts = re.findall(r"'((?:[^']|'')*)'", path)  # /'group'/'channel', quotes doubled inside names
    parts = [s.replace("''", "'") for s in parts]
    return (parts[0], parts[1]) if len(parts) == 2 else ("", "")


def read(path: str) -> tuple[list[tuple[str, str, np.ndarray, np.ndarray]], dict]:
    """[(name, unit, t_abs_or_rel_ns, values)], info. t is epoch ns when the file says when it was recorded."""
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        objs: dict[str, _Obj] = {}
        _segments(buf, objs)
        groups: dict[str, list[tuple[str, _Obj, np.ndarray]]] = {}
        notes = []
        for o in objs.values():
            g, c = _name(o.path)
            if not c or not o.parts or o.index is None:
                continue
            try:
                v = _daqmx_values(buf, o) if o.index["daqmx"] else np.concatenate(o.parts)
            except ValueError as e:
                notes.append(f"{g}/{c}: {e}")
                continue
            groups.setdefault(g, []).append((c, o, v))
        root = objs.get("/")
        info = {k: str(v)[:120] for k, v in (root.props if root else {}).items() if isinstance(v, (str, int, float))}

    out = []
    for g, chans in groups.items():
        clock = next((v for c, o, v in chans if o.index.get("dtype") == TIMESTAMP), None)
        rate = _RATE.search(g)
        gname = _RATE.sub("", g).strip() or g
        for c, o, v in chans:
            if o.index.get("dtype") == TIMESTAMP:
                continue
            p = o.props
            if "wf_increment" in p:
                t = (float(p.get("wf_start_offset", 0.0)) + np.arange(len(v)) * float(p["wf_increment"])) * 1e9
                t = np.rint(t).astype(np.int64) + int(p.get("wf_start_time", 0) or 0)
            elif clock is not None and len(clock) == len(v):
                t = clock
            elif rate:
                t = np.rint(np.arange(len(v)) * (1e9 / float(rate.group(1)))).astype(np.int64)
            else:
                t = np.arange(len(v), dtype=np.int64) * 1_000_000_000
                notes.append(f"{g}/{c}: no timing in the file, one sample per second assumed")
            unit = str(p.get("unit_string", p.get("NI_UnitDescription", "")) or "")
            out.append((f"{gname}.{c}" if gname else c, unit, t, v.astype(np.float64)))
    return out, {"info": info, "notes": notes}


def parse_tdms(path: str) -> Iterator[Channel]:
    chans, _ = read(path)
    t0 = _origin(chans)
    for name, unit, t, v in chans:
        yield Channel(name, unit, t - t0, v)


def _origin(chans) -> int:
    starts = [int(t[0]) for _, _, t, _ in chans if len(t)]
    return min(starts) if starts and min(starts) > 10**17 else 0  # absolute epoch only if the file is time-stamped


def tdms_metadata(path: str) -> dict:
    chans, extra = read(path)
    t0 = _origin(chans)
    meta = {"info": extra["info"], "events": [{"t": 0.0, "level": "WARNING", "text": n} for n in extra["notes"]]}
    if t0:
        meta["utc_offset_ns"] = t0
    return meta
