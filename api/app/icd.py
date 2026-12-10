"""ICDs (interface control documents) for avionics buses, and Chapter 10 → channels.

An ICD row says where a parameter lives on the bus and how to scale it:
  1553:  rt, tr (T/R), sa, word (1-based data word), lsb..msb bits (0–15), unsigned|signed, scale, offset
  429:   label (octal), sdi (blank = any), bnr with range (± full scale, sign at bit 29) | unsigned bits lsb..msb
         (ARINC bit numbers 11–29), scale, offset. 429 values are kept only while SSM says "normal operation".
Without an ICD every 1553 data word and every 429 label still arrives as a raw channel, so nothing on the bus is lost.
The built-in ARINC 429 set below is the public ARINC 429 Part 1 label table (common air data / inertial labels)."""

import csv
import io
import re
import uuid
from collections.abc import Iterator
from typing import Literal

import numpy as np
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ch10
from .access import _can_write, _deny_external, _program
from .auth import Ctx, ctx
from .db import get_db
from .models import Icd

router = APIRouter()


class IcdRow(BaseModel):
    type: Literal["1553", "429"]
    name: str = Field(min_length=1, max_length=120)
    unit: str = Field("", max_length=32)
    rt: int | None = Field(None, ge=0, le=31)
    tr: Literal["T", "R"] | None = None
    sa: int | None = Field(None, ge=0, le=31)
    word: int | None = Field(None, ge=1, le=32)
    label: str | None = Field(None, pattern=r"^[0-3]?[0-7]{1,2}$")  # octal, e.g. 203
    sdi: int | None = Field(None, ge=0, le=3)
    lsb: int | None = None
    msb: int | None = None
    encoding: Literal["unsigned", "signed", "bnr"] = "unsigned"
    scale: float = 1.0
    offset: float = 0.0
    range: float | None = None  # 429 BNR full scale (± range)

    @model_validator(mode="after")
    def _where(self):
        if self.type == "1553" and None in (self.rt, self.tr, self.sa, self.word):
            raise ValueError(f"{self.name}: 1553 rows need rt, tr, sa and word")
        if self.type == "429" and self.label is None:
            raise ValueError(f"{self.name}: 429 rows need an octal label")
        if self.type == "429" and self.encoding == "bnr" and not self.range:
            raise ValueError(f"{self.name}: 429 BNR rows need the label's range")
        return self


def _std(label: str, name: str, unit: str, rng: float) -> dict:
    return {"type": "429", "label": label, "name": name, "unit": unit, "encoding": "bnr", "range": rng}


# ARINC 429 Part 1 label table: BNR air data + inertial reference labels (range = ± full scale of the BNR field)
STANDARD_429 = [_std(*r) for r in (
    ("203", "pressure_altitude", "ft", 131072), ("204", "baro_corrected_altitude", "ft", 131072),
    ("205", "mach", "", 4.096), ("206", "computed_airspeed", "kn", 1024), ("210", "true_airspeed", "kn", 2048),
    ("211", "total_air_temperature", "°C", 512), ("212", "altitude_rate", "ft/min", 32768),
    ("213", "static_air_temperature", "°C", 512), ("310", "latitude", "deg", 180), ("311", "longitude", "deg", 180),
    ("312", "ground_speed", "kn", 4096), ("313", "track_angle_true", "deg", 180), ("314", "true_heading", "deg", 180),
    ("320", "magnetic_heading", "deg", 180), ("324", "pitch_angle", "deg", 180), ("325", "roll_angle", "deg", 180),
    ("361", "inertial_altitude", "ft", 131072), ("365", "inertial_vertical_velocity", "ft/min", 32768))]
COLUMNS = ["type", "name", "unit", "rt", "tr", "sa", "word", "label", "sdi", "lsb", "msb", "encoding", "scale",
           "offset", "range"]


def parse_csv(text: str) -> list[dict]:
    rows = []
    for i, r in enumerate(csv.DictReader(io.StringIO(text)), start=2):
        r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
        clean = {k: v for k, v in r.items() if v != "" and k in COLUMNS}
        try:
            rows.append(IcdRow.model_validate(clean).model_dump(exclude_none=True))
        except ValidationError as e:
            raise ValueError(f"line {i}: {e.errors()[0]['msg']}") from None
    if not rows:
        raise ValueError("ICD has no rows")
    return rows


def _bits(v: int, lsb: int, msb: int, signed: bool) -> int:
    n = msb - lsb + 1
    x = (v >> lsb) & ((1 << n) - 1)
    return x - (1 << n) if signed and x & (1 << (n - 1)) else x


def decode(path: str, icd_rows: list[dict]) -> Iterator:
    """Chapter 10 file → Channel per decoded parameter (ICD) and per raw 1553 word / 429 label."""
    from .parsers import Channel

    clk = ch10.clock(path)
    rtc0, utc0 = (clk[0], int(clk[1].timestamp() * 1e9)) if clk else (None, 0)
    rows = [IcdRow.model_validate(r) for r in [*STANDARD_429, *icd_rows]]
    by_msg: dict[tuple, list[IcdRow]] = {}
    by_label: dict[int, list[IcdRow]] = {}
    for r in rows:
        if r.type == "1553":
            by_msg.setdefault((r.rt, r.tr, r.sa), []).append(r)
        else:
            by_label.setdefault(int(r.label, 8), []).append(r)
    fast = _decode_fast(path, by_msg, by_label)
    if fast is not None:
        rtc_first, chans = fast
        rtc0 = rtc_first if rtc0 is None else rtc0
        base = rtc0 or 0
        for name, unit, rtc, v in chans:
            t = utc0 + (rtc - base) * 100  # RTC ticks are 100 ns
            order = np.argsort(t, kind="stable")
            yield Channel(name, unit, t[order], v[order])
        return
    out: dict[str, tuple[list, list, str]] = {}

    def add(name, unit, rtc, v):
        ts, vs, _ = out.setdefault(name, ([], [], unit))
        ts.append(rtc)
        vs.append(v)

    for _ch, dt, _f, prtc, body in ch10.packets(path):
        rtc0 = prtc if rtc0 is None else rtc0
        if dt == ch10.MS1553_F1:
            for m in ch10.ms1553(body, prtc):
                if m["error"] or not m["words"]:
                    continue  # bus errors: the words are not trustworthy
                key = f"1553.RT{m['rt']:02d}{m['tr']}.SA{m['sa']:02d}"
                for i, w in enumerate(m["words"], start=1):
                    add(f"{key}.w{i:02d}", "raw", m["rtc"], w)
                for r in by_msg.get((m["rt"], m["tr"], m["sa"]), []):
                    if r.word <= len(m["words"]):
                        msb = 15 if r.msb is None else r.msb
                        x = _bits(m["words"][r.word - 1], r.lsb or 0, msb, r.encoding == "signed")
                        add(f"{key}.{r.name}", r.unit, m["rtc"], x * r.scale + r.offset)
        elif dt == ch10.ARINC429_F0:
            for w in ch10.arinc429(body, prtc):
                if w["pe"]:
                    continue  # parity error
                key = f"429.L{w['label']:03o}.sdi{w['sdi']}"
                add(f"{key}.raw", "raw", w["rtc"], w["data"])
                if w["ssm"] != 3:
                    continue  # failure warning / no computed data / functional test: not a measurement
                for r in by_label.get(w["label"], []):
                    if r.sdi is not None and r.sdi != w["sdi"]:
                        continue
                    if r.encoding == "bnr":
                        d = w["data"]
                        x = (d - (1 << 19) if d & (1 << 18) else d) * r.range / 2 ** 18
                    else:  # ARINC bits 11..29 are data bits 0..18
                        x = _bits(w["data"], (r.lsb or 11) - 11, (r.msb or 29) - 11, r.encoding == "signed")
                    add(f"{key}.{r.name}", r.unit, w["rtc"], x * r.scale + r.offset)
    base = rtc0 or 0
    for name, (rtc, v, unit) in out.items():
        t = utc0 + (np.asarray(rtc, dtype=np.int64) - base) * 100  # RTC ticks are 100 ns
        order = np.argsort(t, kind="stable")
        yield Channel(name, unit, t[order], np.asarray(v, dtype=np.float64)[order])


def _decode_fast(path: str, by_msg: dict, by_label: dict) -> tuple | None:
    """decode()'s channels from redline_native's 1553 / 429 arrays: every channel built in one numpy pass instead
    of a Python call per bus word. Same names, units, first-seen order and float operations as the loop below.
    None (-> the loop) without the Rust module, or when two ICD rows would write the same channel."""
    from .ulogfast import _rs

    if _rs is None:
        return None
    for rows in [*by_msg.values(), *by_label.values()]:
        if len({r.name for r in rows}) < len(rows) or any(r.name.startswith("w") and r.name[1:].isdigit()
                                                         or r.name == "raw" for r in rows):
            return None  # duplicate names merge per word in the loop: keep its exact behaviour
        if any(r.type == "1553" and (15 if r.msb is None else r.msb) < (r.lsb or 0) for r in rows):
            return None  # the loop raises on these
        if any(r.type == "429" and r.encoding != "bnr" and (r.msb or 29) < (r.lsb or 11) for r in rows):
            return None
    import mmap

    with open(path, "rb") as f:
        try:
            buf = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:  # empty file
            return None
        with buf:
            e = _rs.ch10_events(buf)
    i64 = {k: np.frombuffer(v, np.int64) for k, v in e.items() if k not in ("first_rtc", "words", "a_ssm")}
    words, ssm = np.frombuffer(e["words"], np.uint16).astype(np.int64), np.frombuffer(e["a_ssm"], np.uint8)
    found: list[tuple] = []  # (first seen (seq, position in message), name, unit, rtc, values)

    def bits(v, lsb, msb, signed):
        n = msb - lsb + 1
        x = (v >> lsb) & ((1 << n) - 1)
        return np.where(x & (1 << (n - 1)), x - (1 << n), x) if signed else x

    m_end = i64["m_end"]
    m_start = np.r_[0, m_end[:-1]]
    m_n = m_end - m_start
    for k in dict.fromkeys(i64["m_key"].tolist()):  # first-seen order
        sel = np.flatnonzero(i64["m_key"] == k)
        rt, tr, sa = k >> 6, "T" if k & 32 else "R", k & 31
        key = f"1553.RT{rt:02d}{tr}.SA{sa:02d}"
        n, start, seq, rtc = m_n[sel], m_start[sel], i64["m_seq"][sel], i64["m_rtc"][sel]
        for i in range(1, int(n.max()) + 1):
            s2 = n >= i
            found.append(((int(seq[s2][0]), i), f"{key}.w{i:02d}", "raw", rtc[s2],
                          words[start[s2] + i - 1].astype(np.float64)))
        for j, r in enumerate(by_msg.get((rt, tr, sa), [])):
            s2 = n >= r.word
            if not s2.any():
                continue
            x = bits(words[start[s2] + r.word - 1], r.lsb or 0, 15 if r.msb is None else r.msb, r.encoding == "signed")
            found.append(((int(seq[s2][0]), 100 + j), f"{key}.{r.name}", r.unit, rtc[s2],
                          x.astype(np.float64) * r.scale + r.offset))
    for k in dict.fromkeys(i64["a_lab"].tolist()):
        sel = np.flatnonzero(i64["a_lab"] == k)
        label, sdi = k >> 2, k & 3
        key = f"429.L{label:03o}.sdi{sdi}"
        seq, rtc, data = i64["a_seq"][sel], i64["a_rtc"][sel], i64["a_data"][sel]
        found.append(((int(seq[0]), 0), f"{key}.raw", "raw", rtc, data.astype(np.float64)))
        ok = ssm[sel] == 3  # normal operation only: failure / no data / test words are not measurements
        if not ok.any():
            continue
        for j, r in enumerate(by_label.get(label, [])):
            if r.sdi is not None and r.sdi != sdi:
                continue
            d = data[ok]
            if r.encoding == "bnr":
                x = np.where(d & (1 << 18), d - (1 << 19), d).astype(np.float64) * r.range / 2 ** 18
            else:  # ARINC bits 11..29 are data bits 0..18
                x = bits(d, (r.lsb or 11) - 11, (r.msb or 29) - 11, r.encoding == "signed").astype(np.float64)
            found.append(((int(seq[ok][0]), 100 + j), f"{key}.{r.name}", r.unit, rtc[ok], x * r.scale + r.offset))
    found.sort(key=lambda c: c[0])
    return e["first_rtc"], [(name, unit, rtc, v) for _f, name, unit, rtc, v in found]


def metadata(path: str) -> dict:
    t = ch10.tmats(path)
    info = {}
    for key, pat in (("program", r"G\\PN:([^;]*);"), ("test", r"G\\TA:([^;]*);"), ("recorder", r"R-1\\RI1:([^;]*);"),
                     ("recorder_model", r"R-1\\RI2:([^;]*);"), ("irig106", r"G\\106:([^;]*);")):
        if m := re.search(pat, t):
            info[key] = m.group(1).strip()[:120]
    meta = {"info": info, "events": [], "tmats": t[:20000]}
    if ch10.clock(path):
        meta["utc_offset_ns"] = 0  # times are absolute UTC (IRIG time packets)
    return meta


def _out(i: Icd) -> dict:
    return {"id": i.id, "name": i.name, "rows": i.rows, "created_at": i.created_at}


@router.get("/programs/{program_id}/icds")
def list_icds(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _deny_external(c, role)
    return {"standard_429": STANDARD_429,
            "icds": [_out(i) for i in db.scalars(select(Icd).where(Icd.program_id == p.id).order_by(Icd.name))]}


@router.get("/icd-template.csv")
def template(_c: Ctx = Depends(ctx)):
    """Starter ICD: the standard 429 labels plus a 1553 example row layout to copy."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, COLUMNS)
    w.writeheader()
    for r in STANDARD_429:
        w.writerow(r)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"content-disposition": 'attachment; filename="icd-template.csv"'})


@router.post("/programs/{program_id}/icds", status_code=201)
async def upload_icd(program_id: uuid.UUID, file: UploadFile = File(...), name: str = Form(..., max_length=200),
                     c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_write(c, role)
    try:
        rows = parse_csv((await file.read(5_000_000)).decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(422, f"ICD: {e}") from None
    if db.scalar(select(Icd.id).where(Icd.program_id == p.id, Icd.name == name)):
        raise HTTPException(409, "an ICD with this name exists in the program")
    i = Icd(org_id=c.org.id, program_id=p.id, name=name, rows=rows, created_by=c.user.id)
    db.add(i)
    db.flush()
    c.audit(db, "icd.create", "icd", i.id, name=name, rows=len(rows))
    db.commit()
    return _out(i)


@router.delete("/programs/{program_id}/icds/{icd_id}", status_code=204)
def delete_icd(program_id: uuid.UUID, icd_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_write(c, role)
    i = db.scalar(select(Icd).where(Icd.id == icd_id, Icd.program_id == p.id))
    if i is None:
        raise HTTPException(404, "ICD not found")
    c.audit(db, "icd.delete", "icd", i.id, name=i.name)
    db.delete(i)
    db.commit()
